//! The missing chunks and recipes of one file, fetched from sources and saved together.
//!
//! [`ObjectEngine::get`] saves each object it fetches by itself, which takes a lease, the seal
//! lock and an index update, and makes a file. A large file has thousands of chunks, so a
//! checkout fetches them here first and then reads them from this store. Most of them come in
//! a few requests through [`fetch_together`]; the rest is asked for one by one.

use std::collections::HashSet;

use crate::digest::DIGEST_SIZE;
use crate::error::Result;
use crate::fetched_group::{MAX_GROUP_LEN, Wanted, fetch_together};
use crate::objects::{MAX_RECIPE_DEPTH, ObjectEngine};
use crate::pack_stage::{PackStage, encode_entry};
use crate::recipe::{Recipe, RecipeSegment};
use crate::views::check_recipe_size;

struct FetchedParts<'a> {
    engine: &'a ObjectEngine,
    /// What is fetched and not saved yet: at most one pack.
    stage: PackStage,
    /// The recipes below the first one that were read.
    walked: HashSet<[u8; DIGEST_SIZE]>,
    can_save: bool,
}

/// Fetch every object that `recipe` names and that is missing here.
///
/// When saving fails, this stops without an error, and the caller's reads fetch what they
/// need: a full disk does not fail a read.
///
/// # Errors
///
/// Fails when no source has an object, or when its length is not the recorded one. What was
/// fetched before that is saved.
pub(crate) fn fetch_missing_parts(engine: &ObjectEngine, recipe: &Recipe) -> Result<()> {
    if engine.sources().is_empty() {
        return Ok(());
    }
    // The workers of a checkout come here at the same time, so each sends one request at once.
    fetch_parts_together(engine, Wanted::new(), std::slice::from_ref(recipe), 1);
    let mut parts = FetchedParts {
        engine,
        stage: PackStage::new(engine, &engine.random_hex_id(16)),
        walked: HashSet::new(),
        can_save: engine.tier().capabilities().conditional_put,
    };
    let fetched = parts.fetch_below(recipe, 0);
    parts.save();
    fetched
}

/// Fetch `wanted` and everything that `recipes` and the recipes below them name, in few
/// requests. What this cannot fetch is left to the reads, which report it.
///
/// The recipes of a level are saved before the chunks they name, so a sweep that finds a
/// chunk also finds the recipe that keeps it.
pub(crate) fn fetch_parts_together(
    engine: &ObjectEngine,
    wanted: Wanted,
    recipes: &[Recipe],
    max_workers: usize,
) {
    fetch_level(engine, wanted, recipes, max_workers, 0, &mut HashSet::new());
}

fn fetch_level(
    engine: &ObjectEngine,
    mut wanted: Wanted,
    recipes: &[Recipe],
    max_workers: usize,
    depth: usize,
    walked: &mut HashSet<[u8; DIGEST_SIZE]>,
) {
    let max_len = engine.max_pack_entry_bytes();
    let mut spans = Vec::new();
    for part in recipes.iter().flat_map(Recipe::segments) {
        let Some(digest) = part.referenced_digest() else {
            continue;
        };
        wanted.insert(*digest, max_len);
        if matches!(part, RecipeSegment::Span { .. }) && walked.insert(*digest) {
            spans.push(*digest);
        }
    }
    fetch_together(engine, wanted, max_workers);
    if depth >= MAX_RECIPE_DEPTH {
        return;
    }
    // A large file has many recipes, so only some of them are in memory at a time.
    let mut below = Vec::new();
    let mut parts = 0;
    for (index, digest) in spans.iter().enumerate() {
        if let Ok(raw) = engine.get_local(digest)
            && let Ok(recipe) = Recipe::decode(&raw)
        {
            parts += recipe.segments().len();
            below.push(recipe);
        }
        if parts >= MAX_GROUP_LEN || index + 1 == spans.len() {
            fetch_level(
                engine,
                Wanted::new(),
                &below,
                max_workers,
                depth + 1,
                walked,
            );
            below.clear();
            parts = 0;
        }
    }
}

impl FetchedParts<'_> {
    fn fetch_below(&mut self, recipe: &Recipe, depth: usize) -> Result<()> {
        for segment in recipe.segments() {
            // The caller refuses a recipe that nests too deep when it reads it.
            if !self.can_save || depth > MAX_RECIPE_DEPTH {
                break;
            }
            match segment {
                RecipeSegment::Chunk { digest, size } => {
                    if let Some(data) = self.fetch(digest)? {
                        check_recipe_size("object", digest, data.len() as u64, *size)?;
                    }
                }
                RecipeSegment::Slice { digest, .. } => {
                    self.fetch(digest)?;
                }
                RecipeSegment::Span { digest, .. } if self.walked.insert(*digest) => {
                    let data = match self.fetch(digest)? {
                        Some(data) => data,
                        None => self.engine.get_local(digest)?,
                    };
                    self.fetch_below(&Recipe::decode(&data)?, depth + 1)?;
                }
                RecipeSegment::Span { .. }
                | RecipeSegment::Hole { .. }
                | RecipeSegment::Literal { .. } => {}
            }
        }
        Ok(())
    }

    /// Fetch `digest`, or return `None` when it is here or was erased.
    ///
    /// A recipe is staged before what it names, and everything staged is saved at once. So a
    /// sweep that finds a chunk here also finds the recipe that keeps it.
    fn fetch(&mut self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<Vec<u8>>> {
        let engine = self.engine;
        let is_staged = self.stage.kind_hint(digest).is_some();
        if is_staged || engine.has_local(digest) || engine.is_erased(digest) {
            return Ok(None);
        }
        let (data, kind_hint) = engine.fetch_from_sources(digest, None)?;
        if data.len() as u64 > engine.max_pack_entry_bytes() {
            self.save();
            let saved = engine.persist_fetched_object(digest, &data, kind_hint);
            self.can_save &= saved.is_ok();
            return Ok(Some(data));
        }
        let entry = encode_entry(engine.policy(), *digest, &data, kind_hint)?;
        if !self.stage.has_room_for(entry.payload().len() as u64) {
            self.save();
        }
        self.stage.add(entry)?;
        Ok(Some(data))
    }

    fn save(&mut self) {
        if self.can_save && !self.stage.is_empty() {
            self.can_save &= self.engine.persist_fetched_stage(&mut self.stage).is_ok();
        }
    }
}
