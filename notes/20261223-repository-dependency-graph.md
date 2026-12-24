# The repository dependency graph

Status: active

A design note. It records what Willem ruled in the session of 2026-12-21 to
2026-12-23, what was measured, and the graph that was proposed. Nothing here is
approved to build. Every proposal that is not ruled is marked as one.

The session started from two red example pull requests (example-python #6,
example-native #5). The cause was one fault among several. Willem's conclusion on
2026-12-22: "a few bugfixes is not going to cut it. the whole system is a bit of a
mess, on top of the invariant i had in my head not being true."

## The brief (Willem, 2026-12-22)

The dependency graph that describes a livery repository must be:

- easy to describe;
- easy and quick to verify;
- at package level and at file level;
- expressive enough to build any optimisation on, so as little work as possible is
  done;
- implementable in Rust later, for speed;
- efficient at intersecting a bundle of paths with nodes, and at splitting the paths
  into those inside the graph and those outside it;
- not specific to Python;
- sympathetic to every method of generating and evaluating read-sets, if it does not
  contain them.

"We are not constrained by how things currently work. all that matters is the
designing the best tool for serving livery available. No constraints".

## The goal and its test (Willem, 2026-12-23)

"My goal is to write a polyglot mono repo manager that generates CI automatically
that would perform faster or more efficiently than what 80% of projects use now out
of the box". The test he named: "If we can show we can run uv's CI with less
minutes than uv can on the same hardware, we're onto a winner". His question the
same day: "with an advanced enough rust extension, can we do better than astral
does on uv by exploiting per test unit selection?"

What uv's CI spends is measured under "Where uv's CI minutes go". Livery has not
run uv's CI, so nothing here says the test passes.

## Measured state

Measured on `origin/main` at `75919c444c`, on 2026-12-22 and 2026-12-23. The
read-sets come from `refs/workshop/proved/main/test-ubuntu-latest-3-14`. Main has
two Ubuntu legs, and `fm ci.narrowing` reports the other one,
`test-ubuntu-latest-3-11`, by default. The replay was run on all four legs.

### Size

- 49 packages plus the root. 2,449 tracked files.
- 208 `[[depends]]` edges: 140 runtime, 65 test, 2 tool, 1 build.
- 306 test files have a recorded read-set, in the 7 packages with
  `[tests] selection = "on"`: workshop 144, footman 71, workflow 27, coverage 22,
  pytest 16, git 16, workshop-e2e 10. The repository has 521 test files in 46
  packages, so 215 test files have no read-set.

### What the edge kind decides today

`kind` decides which manifest section holds the requirement. Every edge counts the
same for the cycle check (`_cycles`), for the dependents closure that narrows
(`dependents_closure`), for release order and for the floor bump. Counting a test
edge as a source edge costs work: one source change per package selects 473 suites
today and 440 when a test edge leaves from the tests alone. 8 of 49 packages differ.

### A dependency can be declared in two places

A sibling dependency is declared as a `[[depends]]` edge in `workshop.toml`, or as
an optional extra in `pyproject.toml`. The Python extension's `references` answer
counts a sibling that any extra names as accounted for, "and no `[[depends]]` edge
follows" (`_extra_distributions` in
`packages/extensions/python/src/livery/extensions/python/_backend.py`).

65 test-extra requirements on a sibling have an edge. 8 have none:

| Package | Sibling in its `test` extra | Files under `tests/` that name it | Reached by the graph today |
| --- | --- | --- | --- |
| footman | toolroom | 4 of 78 | no |
| footman | toolroom-env | 0 of 78 | no |
| forge | footman | 3 of 41 | no |
| forge | toolroom | 2 of 41 | no |
| git | footman | 4 of 18 | no |
| toolroom | footman | 4 of 11 | no |
| toolroom-env | footman | 1 of 23 | no |
| toolroom-registry | strongroom | 5 of 17 | yes, through another edge |

The counts are text matches on the module name. Where read-sets exist they agree.
The 4 git test files that name footman are the 4 that read footman source beyond
the plugin file every test loads. Of footman's 71 recorded test files, 4 name
toolroom and 1 reads its source. No recorded test file reads one of these siblings
without naming it.

A footman change therefore reruns no test in git, forge, toolroom or toolroom-env
by the graph, and 12 test files there import footman. Declared as edges, the eight
make `footman -> toolroom -> footman` a cycle under the current check. With a test
edge leaving from the package's tests, the same eight make no cycle. Both were
computed. "Footman depends on nothing" is true of its source and false of its tests.

### What the tests read

Against today's graph, of the file reads in the 306 read-sets:

- 28,473 are in the reader's package or one it depends on.
- 5,002 are in a package the reader does not depend on. 292 test files have one.
- 290 test files read the pytest observer, 87 read the workshop guard, and all 306
  read `footman_pytest/_plugin.py`. Those three run in every test process.
- 136 test files read more than that: workshop 97, workflow 14, coverage 10, git 5,
  workshop-e2e 5, footman 3, pytest 2.
- Of workshop's 97, 72 import extension Python source, 61 call
  `skip_unless_installed`, 39 read 35 or more packages, and 14 refer to the
  repository root.

A read-set also lists the paths a test looked for and did not find (`absent`), and
the directories it listed (`dirs`). More of those are outside reach than of the
files:

- 2,263 of the 4,036 `absent` entries (56.1%) and 1,519 of the 2,595 `dirs` entries
  (58.5%) are outside the reader's reach. 99.7% and 93.0% of them are in another
  package's source.
- They have one cause. The extension loader looks in every extension for
  `extension.toml` (626 entries) and for the directories `content/for`,
  `content/root` and `content/package` (991 entries). It is the cause contract 6
  names for the workshop tests.
- All 22 coverage test files and all 16 pytest test files read
  `packages/extensions/workflow/workshop.toml`. Neither package has an edge to
  workflow. `_dependency_closure` in the pytest extension's `_layout.py` follows
  every `[[depends]]` edge of every kind, and both packages reach workflow through
  the test edge of the python extension. It is a third place where a test edge
  counts as a source edge.
- 8 pytest test files and 1 workshop test file read the root `.gitignore`, and the
  same 8 list the repository root. The reader is `_gitignore_dir_names` in
  `_proved.py`. Those tests run the observer, the runner and the layout plugin on
  the checkout itself, not on data of their own (contract 6).

### What a footman change costs with read-sets

26 of the last 400 commits on main changed a footman source file. For those:

- a median of 285 of the 306 recorded test files read a changed file, because 8
  core files are each read by 265 to 287 of them;
- a median of 3 of git's 16 test files read a changed file. 24 of the 26 reran at
  most 4. 2 reran all 16: they changed `footman_pytest/_plugin.py`.

### Test-only changes

Of 1,504 package changes in the last 400 commits, 164 (10.9%) touched only `tests/`.

### Where the selected share goes

Measured 2026-12-23. The read-sets of the 306 test files were applied to the last
400 first-parent commits of main, 2026-11-18 to 2026-12-21, 25 of them release
commits. A commit selects a test file when it changed a file that test file read.
The figures are shares of test files, not of time.

A commit selects 48.7% of the 306 on average. 77 commits select 90% or more, and 46
select none. With no read-set, today's package rules select 70.4% of the same 306.

48.7% is a lower bound. A read-set of today names today's files, and 127 of the 400
commits change a path that is gone from today's tree, so that path selects nothing.
The same replay with that gap closed three ways:

| How a path that is gone today selects | Mean share | Commits at 90% or more |
| --- | --- | --- |
| it selects nothing (the figures of this section) | 48.7% | 77 |
| by today's package rule | 56.0% | 108 |
| it selects every test file | 60.6% | 166 |
| the 273 commits whose paths all exist today, alone | 42.2% | 39 |

The true figure for the 400 commits is between 48.7% and 60.6%. 56.0% is the
closest estimate, because a deleted file did belong to a package. Directories
created or removed, 375 of them, change nothing in the first row.

The leg makes no difference. `test-ubuntu-latest-3-11` (305 test files) gives
48.6%, and the macOS and Windows legs (306 each) give 48.7%. The three brackets
are 56.0% to 56.1% and 60.5% to 60.6%.

`notes/20261012-what-a-change-affects.md` measured 26.5%. It counted the 60 of 200
commits that changed Python files alone, at the grain of a coverage context,
weighted by test time. Here the 129 commits that change `.py` files alone select
33.0% (a median of 64 test files), and the other 271 select 56.2%. Most of the gap
between 26.5% and 48.7% is which commits are counted, not a regression.

The 48.7 points of the lower bound, with each selected test file shared between
the changed paths that selected it:

| Changed path | Points |
| --- | --- |
| workshop source, its `__init__.py` and `contract.toml` aside | 15.0 |
| source of another package | 7.5 |
| a package's `__init__.py` | 6.7 |
| root `workshop.toml` | 4.3 |
| another test file or a test helper | 2.7 |
| the other files every test reads | 2.5 |
| a package's `workshop.toml` | 2.4 |
| workshop's `contract.toml` | 2.0 |
| footman source, its `__init__.py` aside | 1.8 |
| `pytest.toml` | 1.8 |
| a `pyproject.toml` | 1.7 |
| the changed test file itself | 0.2 |
| everything else | 0.1 |

What the code does, read on `origin/main`:

- Every test process parses the whole root `workshop.toml` for one key,
  `[workspace] package-roots` (`_raw_package_roots` in the pytest extension's
  `_layout.py`). The file changed in 35 of the 400 commits. That key changed in
  none of them.
- The runner adds the owning package's whole `workshop.toml` and `pyproject.toml`
  to every test file's read-set (`runner_config_reads` in the pytest extension's
  `_runner.py`). `_layout.py` reads each dependency's `workshop.toml` for its
  `[[depends]]` paths. A package `workshop.toml` was modified 360 times. The set of
  edges changed in 25 of them. Only floors changed in 210. `[tests] selection`
  changed in 74, in 4 commits.
- The 25 release commits select 68.5% on average. They change `__version__` in
  `__init__.py` (124 modifications, each touching only lines that hold
  `__version__`), floors in `[[depends]]` (185 modifications, no edge added or
  removed), and versions and floors in `pyproject.toml` (227 modifications).
- `pytest.toml` listed every package's tests directory until 2026-12-15. 14 of its
  16 changes in the window were that list. The layout plugin derives the list since.
- `packages/workshop/src/livery/workshop/__init__.py` has the export table for 432
  names in 1,673 lines. It changed in 68 commits, and 221 test files read it. A bare
  `import livery.workshop` loads that one file, so the cost is the file's own
  changes.
- 10 files are read by all 306. 62 commits changed one of them. In 41 of the 62,
  the only such file was the root `workshop.toml` or `pytest.toml`.
- 18 workshop files are read by 206 test files. They are the import closure of the
  five modules the workshop's test guard resets together (`MOUNT_MODULES` in
  `workshop_guard/_guard.py`). The guard imports all five after a test loaded one.
- A workshop source file changed in 241 of the 400 commits. Those commits select
  66.2% on average. The other 159 select 22.1%.
- The pytest observer runs inside every test process, so a change to it selects
  nearly every test file. 12 commits changed it between 2026-12-03 and
  2026-12-18, the first adding 523 lines, and none in the three days after. That
  is the cost of building the recorder, not a steady rate.

The share of a package's own test files that a commit selects:

| Package | Test files | Mean | Commits selecting all | Commits selecting none |
| --- | --- | --- | --- | --- |
| workshop | 144 | 61.4% | 145 | 56 |
| footman | 71 | 20.5% | 79 | 260 |
| workflow | 27 | 59.7% | 166 | 112 |
| coverage | 22 | 53.8% | 90 | 135 |
| pytest | 16 | 51.4% | 91 | 81 |
| git | 16 | 23.0% | 80 | 256 |
| workshop-e2e | 10 | 61.7% | 197 | 97 |

Footman source changed in 26 commits, and every footman test file was selected in
79.

Upper bounds. Each row leaves the named changes out of the replay. No reader was
changed.

| Left out | Mean share | Commits at 90% or more |
| --- | --- | --- |
| nothing | 48.7% | 77 |
| the root `workshop.toml` | 45.8% | 54 |
| every `workshop.toml` | 44.6% | 51 |
| every release commit | 44.4% | 71 |
| every `workshop.toml`, `pyproject.toml`, `__init__.py`, `pytest.toml` and workshop's `contract.toml` | 36.4% | 30 |
| the same, and every read outside the reader's reach | 35.0% | 30 |
| the same, and the 18 workshop files | 31.6% | 29 |
| Python edits that change only comments or layout (10 of 3,748) | 48.7% | 77 |
| those, and edits that change only docstrings (81 more) | 48.2% | 76 |

At package grain over all 521 test files, a commit selects 68.3% with today's
rules, 64.0% when a test edge leaves from the tests, and 79.2% when the whole reach
of the test runner is added to that. For the 215 test files with no read-set the
three figures are 65.2%, 60.5% and 78.6%.

### The sync test and the drift check

`test_the_monorepo_is_in_sync` in
`packages/workshop/tests/test_workshop_sync_workspace_invariants.py` calls
`sync_workspace` on the repository twice. It asserts that the second call reports
nothing, and that no tracked file changed. The gate's `drift.check` (`drift_check`
in `_templates.py`) renders the files and compares them, and writes nothing.

The two share one claim, that the committed files are what a sync writes, and
reach it through different code. The test alone checks that a second sync does
nothing. The test on a mock repository that contract 7 asks for has to keep that
check.

### Three Rust workspaces

Measured 2026-12-23, after Willem's correction (contract 15). This repository has
2 Rust files, both templates, so every figure above is that of one Python
repository. Three public Rust workspaces were replayed the same way: the last 400
first-parent commits of each, with today's crates, edges and test targets from
`cargo metadata --no-deps`. They are samples, chosen before any result was seen.
A tree-sitter parser split each changed file.

Where the tests are:

| | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| Window | 2026-06-26 to 12-22 | 2026-12-01 to 12-23 | 2026-08-02 to 12-21 |
| Crates | 9 | 91 | 47 |
| Test binaries that hold a test function | 7 | 88 | 41 |
| Test functions | 766 | 6,178 | 8,075 |
| inline in a source file | 569 (74%) | 1,790 (29%) | 5,229 (65%) |
| in a test module under `src/` | 12 (2%) | 16 (0%) | 2,737 (34%) |
| under `tests/`, `benches/` or `examples/` | 185 (24%) | 4,372 (71%) | 109 (1%) |
| Source files with an inline test item | 105 of 195 | 218 of 662 | 400 of 849 |

The Rust extension's category table counts all of `src/` as source. In
rust-analyzer that is 7,966 of 8,075 test functions.

What an edit under `src/` changed:

| | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| Modified `.rs` files under `src/` | 350 | 982 | 1,335 |
| only test code | 40 (11.4%) | 94 (9.6%) | 246 (18.4%) |
| of those, in a test module by declaration | 7 | 7 | 170 |
| only comments | 0 | 19 (1.9%) | 7 (0.5%) |
| only doc comments | 7 (2.0%) | 27 (2.7%) | 16 (1.2%) |
| only function bodies | 54 (15.4%) | 222 (22.6%) | 395 (29.6%) |
| not parsed | 0 | 0 | 38 (2.8%) |
| Times a crate changed under `src/` | 151 | 647 | 644 |
| all of it test code | 9 (6.0%) | 49 (7.6%) | 85 (13.2%) |

The comparable figure in this repository's Python is 10 of 3,748 files for
comments and layout, and 81 for docstrings.

The mean share of test functions a commit selects, with the test binary as the
unit. Each row adds one rule to the row above it.

| Rules | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| a change in a crate selects it and its dependents; `Cargo.lock` and the root `Cargo.toml` are files | 70.1% | 68.9% | 67.2% |
| `Cargo.lock` is read by locked package | 65.8% | 67.2% | 65.6% |
| parts by directory, and a test edge leaves from the tests | 63.8% | 65.5% | 64.0% |
| manifests are read by key, and a version stamp selects only a crate that reads its version | 59.7% | 65.1% | 63.6% |
| test code is split from other code by content | 59.2% | 64.5% | 62.9% |
| a comment-only edit selects nothing, a doc-only edit the crate | 58.8% | 59.7% | 61.4% |

The split alone, added to the third row, gives 63.3%, 65.1% and 63.3%. A name rule
for test files under `src/` gives 63.8%, 65.5% and 63.9%.

A crate that reads its own version is compiled differently after a version stamp,
so a stamp on it is a source change. A text search for the usual ways to read it
(`CARGO_PKG_VERSION`, `crate_version!`, clap's `version` attribute) finds 2 of 9
crates in nextest (`cargo-nextest`, `nextest-runner`), 4 of 91 in uv (`uv`,
`uv-keyring`, `uv-test`, `uv-version`) and 2 of 47 in rust-analyzer. A macro of
another crate can read the version too, so the search finds the fewest readers
there can be. None of the three uses a build dependency that reads it for the
crate (vergen, built, shadow-rs). An earlier version of this note counted every
stamp as selecting nothing, which gave 55.4%, 64.3% and 63.6% in the fourth row.
The exact list is in each crate's dep-info after a build. No build of the three
was run here, because a build runs their build scripts and those of every
dependency on this machine.

Commits that select 90% or more of the test binaries:

| Rules | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| the first row | 186 | 67 | 40 |
| `Cargo.lock` by locked package | 148 | 24 | 23 |
| and manifests by key | 72 | 8 | 5 |

The number of the 400 commits in which a rule changes what is selected, and the
share of test functions in those commits before and after:

| Rule | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| `Cargo.lock` by locked package | 38: 100% to 55.1% | 48: 100% to 85.2% | 18: 100% to 64.1% |
| manifests by key, version stamps | 75: 100% to 78.2% | 16: 100% to 88.5% | 21: 90.6% to 83.8% |
| test code split by content | 9: 90.9% to 69.1% | 3: 78.7% to 0.4% | 7: 51.6% to 11.4% |
| comment-only and doc-only edits | 4: 95.3% to 58.4% | 27: 80.9% to 13.0% | 11: 86.5% to 31.8% |

What the replay shows:

- Reading a file by key (rule 1) and stamping a release where no test reads it
  (rule 2) hold in Rust. They cut the commits that rerun nearly everything by 61%,
  88% and 88%. nextest changed `Cargo.lock` in 168 of 400 commits and the root
  `Cargo.toml` in 136, and 125 of those 136 changed only `[workspace.dependencies]`
  entries. 636 of uv's 713 member `Cargo.toml` changes are version stamps.
- The split of test code changes little on merged history: 9, 3 and 7 commits, and
  0.5 to 0.7 points. A test-only change to a crate is 6% to 13% of its changes,
  and it lands in a commit that also changes other code. Where it applies alone,
  it cuts most of the run. Pushes to a pull request were then checked for uv
  ("Where uv's CI minutes go"): 3 of 36 later pushes to a pull request with Rust
  changes touched test paths alone.
- A name rule finds the test modules by declaration that follow the names: 157 of
  the 170 changed ones in rust-analyzer, 2 of nextest's 8 at HEAD. It finds no
  inline test.
- Comments are not free. 15 commits in uv add one comment to one source file, and
  each selects every dependent. The compiler agrees with that: the line number of
  a panic is compiled in.
- A comment reworded in place is free in two of three positions. Compiled on
  2026-12-23 with debug information on and off: a comment on a line of its own, or
  after the code on its line, leaves every object file of the library and of its
  dependent the same. A comment written before code on the same line moves that
  code's column, and an object file changes: the dependent's for a generic or
  inline function, the library's for a plain one. 4 of uv's 19 comment-only edits
  reword a comment in place. So the rule is about position, not about comments:
  an edit is free when every code token keeps its line and its column.
- With every rule, a commit still selects 59% to 61% of the test functions. A test
  binary reads every file of its crate, and most test functions are in binaries
  near the top of the graph. A file narrows nothing inside a crate.

Checks on the splitter: of 184 edits it called test-only with every other token
in place, the changed lines of 179 are all inside test items. Two of the other 5
were read: a blank line before a new test module, and a comment reworded in place.

What the replay covers and what it leaves out:

- It locates every past change. In each of the three workspaces, 0 of the 400
  commits change a Rust file or a manifest that lies in no crate of today.
  Today's edges and test targets are applied to the earlier commits.
- It counts test functions, not time and not compile work. Time needs a run of
  each project's tests, which was not done here for the reason given above.
- It covers merged commits. uv squashes a pull request into one commit, so a push
  inside a pull request is not in it. The pushes of uv were checked from its run
  records instead (below).
- It leaves out doctests. nextest does not run them: its documentation says "run
  doctests in a separate step with `cargo test --doc`", and its own CI has that
  step. uv's and rust-analyzer's workflows have none.
- A function that carries several `#[test_case]` lines is counted once.

### A cargo build directory in a fresh checkout

Run on 2026-12-23 with cargo 1.97.1. A workspace of four crates was built. Its
build directory was saved with its file times, the checkout was deleted and cloned
again, and the build directory was put back, as a CI cache does. `core_lib` has
plain source and one crates.io dependency. `gen_a` and `gen_b` each have a build
script that reads a data file. `app` depends on all three.

| Build after the restore | Compiled again |
| --- | --- |
| Default cargo | all 4 workspace crates; the crates.io crate is reused |
| Checksum freshness | `gen_a`, `gen_b`, `app`; `core_lib` is reused |
| Checksum freshness, checkout at another path | the same 3 |
| Checksum freshness, and file times restored where content matches | nothing |
| Default cargo, and file times restored where content matches | nothing |
| Directory written without the flag, built with it | everything, crates.io too |
| Directory written with the flag, built without it | everything, crates.io too |

- Default cargo compares file times. A fresh checkout writes every file with the
  current time, so every crate of the workspace is compiled again.
- Checksum freshness compares the content of the files the last build read. It
  does not cover a build script. Cargo's page: "For the time being files ingested
  by build script will continue to use mtimes, even when `checksum-freshness` is
  enabled." A crate with a build script is compiled again, and so is every crate
  that depends on it.
- A build script that names its inputs is judged by the times of those files. One
  that names none is judged by a value computed from the times of the package's
  files: with every time set to one old date it still ran again, and with the
  exact earlier times it did not.
- Restoring the earlier time of each file whose content hash matches, and leaving
  the others alone, compiled nothing on the same commit and gave the correct
  binary on a commit with three changed files.
- That restore needs no unstable flag. With default cargo and `RUSTC_BOOTSTRAP`
  unset, it compiled nothing on the same commit, all four crates on the commit
  that changes three files, and the two build-script crates and `app` when only
  their data files changed. Each binary was correct. That is more reuse than
  checksum freshness alone gives, which compiles a build-script crate and its
  dependents every time.
- A changed file has to get a time later than the saved build. With every file of
  the checkout set to the year 2000, as on a machine whose clock is behind, and
  the changed files left at that time, default cargo called `core_lib` and `gen_a`
  fresh and the binary printed `41 7 9`. The correct output is `42 8 9`. With the
  changed files set later than the build, it printed `42 8 9`.
- File times set without a content check give a wrong build. With the data file of
  `gen_a` changed from 7 to 8 and every time set to the year 2000, the binary
  printed 7. Default cargo with the same step also printed the old `core_lib`.
- Every build that shares one build directory has to agree on the flag. Each
  switch compiles everything.
- Cargo records the files a build read, and no path it looked for and did not
  find. With `util/mod.rs` added beside `util.rs`, cargo called the crate fresh in
  both modes and exited 0. A build from an empty directory fails with E0761. A
  reused build can be green where a clean build is red. This is the `absent` entry
  of a read-set, and cargo has none.
- A flag cargo does not know fails before any compile, with a message that begins
  "unknown `-Z` flag specified" and exit 101. Without `RUSTC_BOOTSTRAP=1` stable
  cargo refuses every `-Z` flag, exit 101.

How much of a workspace sits above a build script, from `cargo metadata`, and how
often a commit adds or deletes a file:

| | nextest | uv | rust-analyzer |
| --- | --- | --- | --- |
| Workspace packages | 9 | 91 | 47 |
| With a build script | 2 | 3 | 4 |
| With one, or depending on one, in a test build | 3 | 22 | 4 |
| Commits of 400 that add or delete a file | 39 | 33 | 31 |

uv's three are `uv`, `uv-cli` and `uv-python-managed`. `uv` is the crate with the
12 integration test binaries.

What uv does, read in its workflows at `1bd308f`, its cache action at `a1219d2`
and its pull requests:

- It keeps the workspace's own crates in the cache and turns on checksum
  freshness in every job that restores it. Pull request 20448: "The Linux Rust
  cache currently removes workspace crates before saving, so a restored test build
  still recompiles uv." Measured there on 16 cores, five paired runs: the compile
  after a restore went from 68.7 s to 54.6 s and the job from 265.0 s to 249.2 s.
  The cache grew from 454 MiB to 652 MiB.
- For packages with a build script, a script of 386 lines saves the content hash,
  mode and time of every tracked file and the entry list of each directory. After
  a restore it sets the saved time on each file that matches, and removes the
  build-script output of each package with a file that differs.
- It takes one digest of every path in the checkout. When a file is added or
  deleted, or changes kind, it removes the fingerprint of every workspace crate,
  and all of them are compiled again. That closes the E0761 case, at the cost of
  the whole workspace cache on such a commit.
- It prunes the cache with a third unstable feature, `-Z mtime-on-use`, which
  marks the build output a job used.
- `-Z panic-abort-tests`, with a profile that sets `panic = "abort"`. Cargo's
  page: "Without this flag Cargo will compile tests, and everything they depend
  on, with `-Cpanic=unwind`". Pull request 20441 measured the cold compile at
  154.8 s before and 129.7 s after, and rewrote tests that caught a panic. In the
  run here, a library that a test and a binary both need was compiled twice
  without the flag and once with it, and a failing test left the others running.
- It first installed a pinned nightly. Six days later pull request 20601 moved to
  the stable compiler with `RUSTC_BOOTSTRAP=1`, because nightly "leaves development
  and release builds on different compilers". The release workflow sets neither
  the variable nor a `-Z` flag, and one job builds uv on its oldest supported
  compiler without them.
- Its CI runs on machines its organisation pays for: Depot for Linux, with 16
  cores for the test job, Namespace for macOS and Windows, and GitHub's larger
  runners for the small jobs. A fork gets the free `ubuntu-latest`. Depot's page
  on Astral quotes "pay less for the performance that we were getting from the
  larger GitHub runners". uv selects no tests at that cost, and its timings do
  not describe a repository on free runners.

The Rust project's position, from its pages: `RUSTC_BOOTSTRAP` "opts you out of
the normal stability/backwards compatibility guarantee of stable", and "we
strongly discourage using this feature". The tracking issue for checksum freshness
has been open since 2024-06-25. Its first unresolved item is "How should we handle
checksums for files processed by build scripts?", and how the feature becomes
stable is not decided.

The same page says why the variable stays. Removing it "is extremely disruptive
for several major projects that we very much want to keep using the latest stable
toolchain version, such as Firefox, Rust for Linux, and Chromium", and "We
continue to allow `RUSTC_BOOTSTRAP` until we can come up with an alternative that
does not disrupt our largest constituents." It also names the limit a build system
can set: "Build systems can limit the features they enable with
`-Z allow-features=feature1,feature2`."

### Who sets `RUSTC_BOOTSTRAP`, and for what

Fetched on 2026-12-23 from GitHub, after Willem asked whether many projects use
the variable. Two samples of repositories whose main language is Rust: the 300
with the most stars (10,670 and up), and 296 with 50 to 2,000 stars (median 179),
the most recently updated of the 12,963 pushed after 2026-09-23. For each, only
CI and build settings were fetched: `.github/`, `.cargo/`, `.config/`, `ci/`,
`.ci/`, `.circleci/`, `.buildkite/`, `scripts/`, `xtask/` and the files of the top
directory. A use elsewhere in a tree is not counted. The counts are text patterns
over those files. 289 and 286 of them run Rust tools in a workflow or action file,
and those are the bases.

| | 300 most-starred | 296 mid-sized |
| --- | --- | --- |
| Names the variable in a CI file | 18 of 289 (6.2%) | 6 of 286 (2.1%) |
| Names it in any fetched file | 25 (8.7%) | 18 (6.3%) |
| Selects a nightly compiler in CI, or pins one | 121 (41.9%) | 81 (28.3%) |
| Neither a nightly nor the variable in CI | 162 (56.1%) | 202 (70.6%) |

- A second source agrees at a larger scale. Sourcegraph's public index has 9,794
  repositories whose workflow files run cargo. Three searches for the variable in
  workflow files returned 48 (cut off at 40 s), 73 and 51 repositories, 79 in
  their union. Each complete search reported one backend missing. That is under
  1%.
- A project that needs an unstable feature usually installs a nightly compiler.
  Over both samples 202 select one and 24 set the variable in CI.
- What the 25 use it for, from reading every use. Five build faster with it: uv
  and ruff (checksum freshness), surrealdb, jcode and horizon (the compiler's
  parallel front end). Eight build the standard library from source, for a target
  or a smaller binary: deno, bun, zed, uutils, wgpu, EasyTier, diesel and
  Microsoft's edit. The rest: documentation flags (wgpu, diem), coverage (slint,
  rust-analyzer, ironclaw), sanitizers and fuzzing (diesel, uutils), named crates
  with unstable language features (servo), a lint tool on the compiler's own
  crates (turso), a pinned compiler commit (rust-analyzer), other cargo flags
  (fuel-core, rerun, wgpu), and smaller release binaries (parcel). flow and Rocket
  set it for a whole build or test script, and the lines read do not say why. One
  of the 25 is the compiler's own repository.
- What the 18 mid-sized ones use it for: the parallel front end in four (slean,
  `astral-app/astral`, ox-content, and signex as advice to developers), per-test
  times from libtest in the test process alone in three, seven other uses (the
  standard library, sanitizers, a tool on the compiler's crates, a doctest step),
  and four that only unset it, refuse it or list it in a cache key.
- The flags that make a build faster, over both samples (575 repositories). The
  parallel front end is named in the CI and build files of 16, through a nightly
  or the variable. Checksum freshness is set in 4: uv, ruff, encore and
  `astral-app/astral`. `-Z panic-abort-tests` is passed in 2: uv and tokio. An
  empty `-Zallow-features=` is in 1: slean.
- rustc 1.100.0 describes `-Z threads` as "use `--jobs-frontend` instead", and
  refuses `--jobs-frontend` without `-Z unstable-options`. The parallel front end
  has an option of its own and is still unstable at that version.
- Reasons the projects give. wgpu: "By using RUSTC_BOOTSTRAP=1, we get access to
  all the nice nightly features without needing to go through the hassle of
  maintaining a nightly toolchain." deno: "keeping Deno's pinned stable compiler
  plus this narrow opt-in is preferable to moving release builds to a separate
  nightly toolchain." jcode's release script refuses it: "RUSTC_BOOTSTRAP is not a
  substitute for the pinned managed compiler".

### What the variable changes in a dependency

Run on 2026-12-23. A program that depends on anyhow, thiserror and proc-macro2 was
built six ways: on rustc 1.97.1 on this machine, and on rustc 1.100.0 in a
container with the versions in uv's lock (anyhow 1.0.104, thiserror 2.0.21,
proc-macro2 1.0.107). Both gave the same result.

| Build | Result |
| --- | --- |
| Stable, variable unset | the reference |
| `RUSTC_BOOTSTRAP=1` | three crates get an extra `--cfg` (below) |
| That, and `RUSTFLAGS=-Zallow-features=` | the flags of the stable build |
| That, and `-Z checksum-freshness` | the flags of the stable build, exit 0 |
| The variable, and cargo's `-Z allow-features=checksum-freshness` | exit 101 |
| `RUSTC_BOOTSTRAP=probe_app`, the crate-list form | the flags of the stable build |

- With the variable set to 1, anyhow and thiserror are compiled with
  `--cfg error_generic_member_access` and proc-macro2 with
  `--cfg proc_macro_span`. Each has a build script that compiles a small file to
  test for an unstable feature. With the variable the test passes, and the crate
  turns on code that uses the feature. A build with the variable and a build
  without it compile different code in these crates.
- uv's lock has all three. Its CI sets the variable and its release workflow does
  not. uv's tests run those crates on code that its release does not contain.
- An empty allow-list in the compiler flags closes this. The build scripts pass
  cargo's compiler flags on to their test compile, so the test fails and the crate
  stays on its stable code. Cargo's own `-Z` flags still work.
- Cargo's own `-Z allow-features` does not close it. Cargo gives the list to each
  compile and not to a build script's test. The script turns the feature on, and
  the compile of anyhow then stops with E0725.
- The crate-list form keeps dependencies on stable code as well, and cargo then
  refuses its own flags: "the `-Z` flag is only accepted on the nightly channel of
  Cargo", exit 101. It serves a flag of the compiler and not a flag of cargo.
- The `RUSTFLAGS` variable replaces the flags in `.cargo/config.toml`. Cargo's
  page: "There are four mutually exclusive sources of extra flags. They are
  checked in order, with the first one being used". An extension that adds a flag
  has to add it to the source the repository already uses.
- Not built: a build with `--target`, where cargo's page says host builds "will
  not receive the args", so a proc-macro2 built for the host would keep the
  unstable code. And a crate that reads the variable without a test compile: under
  the empty list it would turn the feature on and fail to compile, which is a red
  build and not a silent change.

### What Rust repositories do in CI today

The same two samples and the same kind of count. This is what a Rust project has
before livery, so it is the level the goal is measured against.

| | 289 most-starred | 286 mid-sized |
| --- | --- | --- |
| A build cache (a Rust cache action, `actions/cache` on cargo paths, sccache) | 243 (84.1%) | 251 (87.8%) |
| sccache | 72 (24.9%) | 49 (17.1%) |
| Cancels a run that a newer push replaced | 198 (68.5%) | 223 (78.0%) |
| A path filter on a Rust workflow, or a changed-files action | 166 (57.4%) | 177 (61.9%) |
| nextest | 103 (35.6%) | 90 (31.5%) |
| A faster linker named (mold, lld, wild) | 84 (29.1%) | 79 (27.6%) |
| Incremental compilation turned off | 109 (37.7%) | 106 (37.1%) |
| Debug information reduced by a variable or flag | 77 (26.6%) | 102 (35.7%) |
| A merge queue trigger | 52 (18.0%) | 39 (13.6%) |
| A third-party runner | 40 (13.8%) | 8 (2.8%) |
| Windows in a Rust workflow | 248 (85.8%) | 220 (76.9%) |
| macOS in a Rust workflow | 242 (83.7%) | 225 (78.7%) |
| Job definitions in Rust workflows, median (quartiles) | 15 (7, 32) | 15 (8, 31) |

- Checked by hand: 30 lines behind a first, looser nightly count, of which about 5
  were not a compiler choice, so the patterns were tightened to the figures above.
  And 20 path filters, all 20 under a trigger. The other rows are literal names
  and were not sampled.
- A row counts a setting that appears in any workflow of the repository. It does
  not say the setting is used on a pull request, or that it works.
- A job definition is one `runs-on:` line. A matrix makes several jobs from one
  line, so a run has more jobs than this.
- The mid-sized sample is repositories updated recently. One that nobody has
  touched for a year is not in it.

What follows for the goal and for a build guide:

- The level to beat is not an empty workflow. Most active Rust projects already
  have a build cache, cancel replaced runs and filter by path.
- The reuse uv takes from checksum freshness needs no unstable flag. Stable cargo
  gives it once file times are restored by content ("A cargo build directory in a
  fresh checkout").
- Two gains still need the variable. `-Z panic-abort-tests`: uv measured a cold
  compile at 154.8 s before and 129.7 s after, and tests that catch a panic have
  to be rewritten. The parallel front end: not measured here. signex's page for
  contributors gives 221 s to 194 s for a clean build on 16 threads, and horizon's
  configuration gives 30 s to 10 s for clippy on one large crate. Those are their
  figures.
- If the variable is set, an empty `-Zallow-features=` belongs with it, so that
  tests and release compile the same dependency code.

### Where uv's CI minutes go

Fetched on 2026-12-23 from the public run records of `astral-sh/uv`: the 100
newest pull request runs of its `CI` workflow (29 hours) and its 30 newest runs on
main (49 hours). The job records of 20 complete pull request runs, 5 cancelled
ones and 10 main runs were read. A job's time is its end minus its start. It is
not a bill: the records carry none.

Job time per run:

| Run | Runs read | Jobs that ran | Job time | Wall clock |
| --- | --- | --- | --- | --- |
| pull request, benchmarks ran | 11 | 56 | 97.7 min | 19.2 min |
| pull request, no benchmarks | 9 | 53 | 63.3 min | 7.4 min |
| pull request, cancelled | 5 | 52 | 60.3 min | 6.1 min |
| main | 10 | 122 | 162.9 min | 19.3 min |

Minutes per run, by what the jobs do:

| Jobs | Pull request with benchmarks | Without | Main |
| --- | --- | --- | --- |
| benchmarks | 31.9 | 0 | 32.5 |
| 11 development binaries | 16.2 | 16.0 | 17.4 |
| `cargo test` on Linux and three Windows shards, macOS on main | 14.3 | 14.9 | 19.3 |
| two automated reviews | 11.5 | 7.7 | 0 |
| lint | 8.2 | 8.3 | 8.5 |
| `cargo publish` dry run | 6.0 | 6.4 | 6.0 |
| other checks, docs, the plan job | 6.0 | 6.2 | 6.0 |
| smoke and ecosystem tests | 3.6 | 3.9 | 3.7 |
| system, integration, launcher and publish tests | 0 | 0 | 69.4 |

Inside the test jobs, as medians of the 20 runs:

- The Linux job, on 16 cores, takes 227 s. Its `Cargo test` step, which compiles
  and runs, takes 138 s. Installing a secret service takes 30 s.
- A Windows shard, also on 16 cores, takes 201 to 220 s. Its `Cargo test` step
  takes 160, 143 and 143 s in the three shards, and its cache restore 43 s.
- The steps that compile and run the tests are therefore 584 s: 9.7 minutes of a
  pull request run, 10% of a run with benchmarks and 15% of one without. uv
  measured the compile after a cache restore at 55 s of the Linux step (its pull
  request 20448). Test execution is what is left. It is the most that selecting
  tests can save.

What uv's own plan step decides, read in `plan.yml` at `1bd308f`. It compares the
whole pull request with its base on every push. Tests and development binaries
run when any file outside the docs changed. Benchmarks run when a Rust file
outside the test paths changed. On main everything runs whatever changed, and the
macOS, integration and system tests are added. The last 400 merged commits by
those rules:

| Change | Commits | What uv runs |
| --- | --- | --- |
| Rust source, a manifest or the lock | 320 (80.0%) | everything |
| a code file and no Rust input | 57 (14.2%) | tests and binaries, benchmarks in 5 |
| Rust test paths alone | 12 (3.0%) | tests and binaries |
| docs alone | 11 (2.8%) | neither |

43 of the 57 change a workflow file.

The pushes. The 100 pull request runs belong to 36 pull requests, and 38 of them
were cancelled. 64 are a later run of a pull request that already had one in the
window. In 7 of the 64 the commit is the same as in the run before. In 33 the push
changed Rust source again, in 3 it changed test paths alone, and in 21 it changed
a workflow or a script in a pull request with no Rust change. The median time
between a run and the run before it is 10 minutes. A few pull requests hold most
of the later runs: one has 12 runs and two have 9.

The merges. Of the 11 merges in those 29 hours, 7 could be matched to a pushed
commit by their tree. In 3 the merged tree is the tree the last pull request run
tested, so the run on main repeats it. In 4 main had moved first.

The shape of the jobs:

- A pull request run has 55 jobs, and 33 of them take under one minute. 23.2 of
  its 82.2 minutes (28%) are setup steps: runner start, checkout, toolchain, cache
  restore and post steps.
- 38 of the 55 run on GitHub's larger runners. GitHub's pricing page: "GitHub
  rounds the minutes and partial minutes each job uses up to the nearest whole
  minute", and "Larger runners are billed for public repositories." Those 38 jobs
  use 25.4 minutes and round up to 51.6. The 28 of them under one minute use 8.5
  minutes and round up to 28.2.
- Depot runs the Linux test job, the benchmarks and the publish check. Its page:
  "tracked by the second, with no one-minute minimum".

The same measures on livery's own repository, from `fm ci.profile` over 7 green
pull request runs of 2026-12-21. The work differs (a Python repository on free
standard runners), so only the shape of the jobs compares:

| | uv | livery |
| --- | --- | --- |
| Jobs in a pull request run | 55 | 10 |
| of them under one minute | 33 | 1 |
| Job time | 82.2 min | 50.7 min |
| Setup steps | 23.2 min (28%) | 7.0 min (14%) |
| Each job rounded up to a whole minute | 41% more | 10% more |

A livery test leg spends a median of 52 s before its test step starts: checkout,
two caches and entering the workspace. Each run also has a plan job of 47 s and a
gate job of 143 s. uv's Linux test job spends 89 s outside its test step, 30 s of
that on the secret service.

What follows for the goal:

- Selecting tests can save at most the test execution inside 9.7 minutes. On uv
  it is the smallest item measured here.
- The crate graph narrows little on uv. 80% of merged changes touch Rust source,
  the `uv` crate depends on 87 of the other 90 workspace crates, and the benchmark
  job builds its binary. For those changes the graph and uv's hand-written rules
  give the same answer: everything.
- The larger items are the benchmarks (a third of a run), the setup and the
  rounding of many short jobs, the 38 cancelled runs in 100, a run on main that
  repeats a tested tree (3 of 7), and a change with no Rust input that runs the
  Rust jobs (14% of merged changes).
- One rule could narrow a Rust source change: selection by the functions a test or
  a benchmark ran. Such a record can be made on stable Rust ("How the languages
  fit"). Whether it narrows uv is not measured. Each of uv's integration tests
  runs the whole `uv` binary, and measuring it means building and running uv's
  tests with coverage counters.
- uv is not the 80% of the goal. Its plan step has 21 outputs written by hand, it
  maintains its own cache action, and it pays for 16-core machines. What uv built
  by hand is what a generator has to produce for a project that has none of it.

### This Mac beside a large Linux runner

Willem, 2026-12-23: "I'd expect our Mac to be competitive with a large Linux runner
performance wise". He meant the Mac running arm64, its own architecture, beside
the Linux runners as they are. Measured the same day. It holds.

The two machines:

- This Mac is an Apple M3 Max: 10 performance cores, 4 efficiency cores, 36 GiB of
  memory. Docker runs Linux on it in one virtual machine, set to 14 CPUs and
  8,092 MiB.
- uv's largest Linux runner is `depot-ubuntu-24.04-16`. Depot's runner page gives
  it 16 CPUs and 64 GB at $0.048 a minute. Depot's changelog of 2025-12-17: "All
  Depot x86 GitHub Actions runners now use the latest `m8a` instance family". On
  AWS that family is an AMD EPYC 9R45 with one thread per core, so the runner has
  16 cores.

No public timing of that runner was found. The reference is the runner benchmark
RunsOn publishes at `runs-on.com/benchmarks`: 102 runners of 11 providers, each
row the median of 9 runs, the CPU tests last run on 2026-12-17 and the Rust build
on 2026-12-19, harness `runs-on-demo/benchmark-public` at `2f0f89e`. It has no
row above 12 CPUs. It has none for Depot, and says Depot's terms forbid
benchmarking. Depot's published terms of service, effective 2025-06-27, have no
clause that names benchmarks or comparisons. The table has the `m8a` family at 2,
4 and 8 CPUs, and Linux in a virtual machine on an Apple M4 Pro.

The harness's own commands ran on this Mac in an Ubuntu 26.04 container with no
mounts: `sysbench cpu` for 20 s, `7z b`, and the Rust workload. The workload is a
cold build of `aome510/spotify-player` at `7dc9d17` with Rust 1.98.1:
`cargo test`, then `cargo clippy` with the project's features and without them.
A figure for the Mac is the median of three runs.

| Machine | CPUs | 7-Zip | `cargo test` | `cargo clippy` | Without features |
| --- | --- | --- | --- | --- | --- |
| This Mac, arm64 Linux | 14 | 115,403 | 27.1 s | 11.4 s | 5.4 s |
| Apple M4 Pro, WarpBuild | 12 | 113,996 | 28 s | 10 s | 4 s |
| AWS `m8azn.3xlarge` | 12 | 119,899 | 26 s | 12 s | 5 s |
| AWS `m8a.2xlarge` | 8 | 74,253 | 38 s | 16 s | 6 s |
| AWS `m8a.xlarge` | 4 | 38,544 | 62 s | 27 s | 7 s |
| AWS `m8a.large` | 2 | 19,641 | 104 s | 48 s | 9 s |
| GitHub larger runner | 8 | 36,610 | 64 s | 29 s | 9 s |
| GitHub standard runner | 4 | 15,289 | 137 s | 65 s | 13 s |

How to read it:

- A published `cargo test` time includes the crate download, in a data centre. On
  this Mac the download was timed apart, and the table has the time without it.
  The download took 18.8 s for 521 MB, and the phase with the download inside it
  took 43.9 s. The two clippy phases download nothing, so they compare without
  that difference: 16.8 s on the Mac, 14 and 17 s on the two 12-CPU rows, 22 s
  on the 8-CPU `m8a`, 38 s on GitHub's 8-CPU larger runner and 78 s on its
  standard runner.
- The 16-CPU `m8a` is an estimate. Inside the family, twice the CPUs gives 1.96
  and 1.93 times the 7-Zip score, 0.60 and 0.61 times the test phase, and 0.56
  and 0.59 times the first clippy phase. One more doubling gives about 143,000,
  23 s and 9.5 s. The 12-CPU `m8azn`, whose cores are 12% faster on one thread,
  takes 26 s and 12 s. So on this build uv's runner would be a little faster
  than the Mac: about a tenth on the clippy phases, 15 s against 16.8 s. The
  test phases compare no closer than the download allows. When every core is
  busy the runner would do about 24% more work a second.
- `sysbench` compares machines of one architecture only. The Mac scores 12,936
  events a second on one thread and 126,676 on 14. The M4 Pro row scores 14,823
  and 137,124.
- The Mac was in use. The load average was 4 to 11 when a run started, and one
  system process took 1.7 cores. After the runs 73% of its memory was free and
  8.5 GB of its 10 GB of swap was in use. Other work can only slow a run, so an
  idle Mac is at least this fast. The samples of a phase that downloads nothing
  differ by 0.7 s at most.

What differs from uv's runners:

- Architecture. Linux jobs are 76.1% of the job time of a uv pull request, and
  74.4 points of that are on x86-64 runners. On this Mac they run as arm64.
- Windows. 21.3% of that job time is Windows, which a Linux container cannot run.
- Memory. Docker's 8,092 MiB is a setting. This build reached 6.8 GiB of the
  virtual machine's 7.65 GiB, file cache included. uv's runner has 64 GB and the
  Mac 36 GiB.

What follows for the goal's test. A time measured on this Mac is a fair guide to
a large Linux runner: on this build the Mac is between the two 12-CPU rows and
about a tenth behind the estimate for uv's 16-core runner. The test itself
compares two CI designs on one machine, so the machine's speed does not enter the
result. It decides how long the test takes to run. A job's time compares only
when the job has a fixed share of the machine, so the jobs run one after another,
or each with a set number of CPUs.

A caution for any timing in a local container. An x86-64 image runs here through
Apple's translator, Rosetta, with one warning line and no failure, and the local
`ubuntu:26.04` tag is such an image. Translated, the three phases take 91.6, 48.5
and 18.8 s, which is 3.4, 4.3 and 3.5 times the times above. The 7-Zip score, at
98,921, does not show it. Print `uname -m` in a container before it is timed.

### Confirmed faults

Found while verifying. No issue is filed for any of them (see Open 8).

1. A pinned graph scope discards a unit that the leg's read-set check woke.
   Reproduced.
2. An empty affected set becomes `full`.
3. A change to a Linux-only package boots every runner.
4. Without `affected-legs`, a pull request that touches only platform-neutral
   packages boots two runners that run nothing.
5. `gate` fails on a `labeled` run that does not widen. This is the fault behind the
   two red example pull requests.
6. A change to the test runner is pinned to 3 packages while the fingerprint of
   every test unit moves. Computed, not run through the planner.
7. Every shard of every leg recomputes work the plan job already did.

## Ground-truth contracts (do not violate)

These are Willem's rulings. A design that breaks one stops for him.

1. **One way to do each thing.** 2026-12-22: "one of the biggest guidelines in this
   project has been 'one way to do things', and it sure seems like we failed here."
2. **A few small primitives, each tested alone.** 2026-12-21: "things are too
   entangled for my liking. this should be composed around a few small well tested
   primitives."
3. **Reads are observed, package edges are declared.** The 2026-11-22 ruling stands:
   "Nothing is declared by hand that a machine can observe." Package edges are
   declared because they decide what may depend on what.
4. **A finer grain narrows inside the coarser and never widens past it.** Contract 5
   of `notes/20261012-what-a-change-affects.md`.
5. **A test reads only its package and what that package depends on.** 2026-12-22:
   "a test reads a file in different package, and there is no dependency on that
   package, it is an error. we can lint that." No test reads `.vscode/` settings.
6. **A package's tests use data committed in that package's tests.** 2026-12-22, on
   workshop tests that load every extension: "It should have dummy extension data
   comitted permanently inside the package's tests".
7. **A test writes nothing in the checkout.** 2026-12-23. No tracked file, no
   ignored path and no untracked file: "not untracked either. It's bad hygiene". The
   runner's own caches are the exception. A property of the whole repository is
   tested on a minimal mock repository, not on its own repository.
   `test_the_monorepo_is_in_sync` should not exist.
8. **No red verdict lands on a change that did not cause it.** 2026-12-21: "the
   misattribution is not acceptable." Runner rotation was rejected on this ground.
9. **A main merge repeats nothing its pull request proved.** 2026-12-21: a main merge
   does what a pull request does, skips what is done, and reduces to building,
   publishing and deploying. This is not true today.
10. **The plan computes, the legs execute.** 2026-12-21: "all the data is there
    already, and we throw it out and fetch it again for each shard of each leg?"
11. **Not specific to Python, to git or to one test runner.** Rust is judged under
    nextest alone (2026-12-23).
12. **Every assumption is verified.** 2026-12-21: "Please verify assumptions. This
    needs to be rock solid."
13. **An extra that names a workspace member is read from the manifest, not written
    again.** 2026-12-23: "we should be able extract that info? affecting only the
    tests that uses that extra. It's just another case of the footman plugin
    scenario". A change to the sibling reruns only the tests that use it.
14. **The layout and the rules of a repository are judged by the work they let a
    change skip.** 2026-12-23: "we are where are because we did not consider the
    repository layout and semantics to be sympathetic to the work skipping checks."
15. **A capability is judged for every repository the design serves, not by this
    repository's numbers.** 2026-12-23, on "measured, not worth building" for a
    splitter of test code: "We literally JUST started rust support in the first
    place, so there barely is any in the repo. We're designing this to work in very
    different repos as well, maybe rust only ones!" The reading taken here: a
    figure from one repository orders the work in that repository, and removes no
    capability from the design.

## The runner model (Willem, 2026-12-21)

- One runner list in the root contract.
- A package is tested on every listed platform by default.
- A package overrides that in its own `workshop.toml`: specific platforms, or any.
  No label is involved.
- "Any" runs on one platform on a pull request, Linux when it is listed, and on every
  platform in the audit. The platform is fixed per workspace and never rotated.
- A package pinned to specific platforms runs only on those, the audit included.
- The planner picks the cheapest way to run what is owed.
- `affected-legs` off does not turn off per-package narrowing.
- `[ci] pull-request-runners`, the `ci:every-runner` label and the `labeled` trigger
  have no place in this model. Willem on removing them: "it removes a lot complexity
  and hard to understand errors for very little gain imho."
- Rejected: a second workflow for labelled events ("that just moves the waste").

The existing `[ci] platform-neutral = true`, per-package `[ci] runners` and
`[[ci.test-routes]]` (compiled-first CI plan, 2026-12-19) already say most of this.
What changes is the removal of the pull request runner list and its label.

## The graph (proposed, not ruled)

### Six sentences

1. A repository is a list of files.
2. A node owns directories and files. A file belongs to the node with the longest
   owned path above it. A path marked outside belongs to no node.
3. An edge from A to B says: work on A may read B's files. There is no cycle.
4. A node's reach is its own files plus the reach of every node it has an edge to.
5. A read-set is the list of files one piece of work read.
6. A piece of work writes no file in the list.

One function, `locate(path)`, gives the owning node. One rule: every path in a
read-set locates to a node inside the reach of the node the work belongs to.

### The parts of a package

A package is several nodes, called parts:

| Part | Owns | Who may point at it |
| --- | --- | --- |
| `source` | `src/` | any package with an edge to this one |
| `tests` | `tests/` | nobody |
| `docs` | `docs/`, `README.md`, `CHANGELOG.md` | nobody |
| `examples` | `examples/` | nobody |
| the package | every other file in its directory | parts of this package, and packages below it |

The root is a package at the empty path. A package may change what a part owns in
its `workshop.toml`. A pinned library or tool is a node whose content is its locked
version.

### Where an edge comes from

- A written `[[depends]]` edge. A `test` edge leaves from `tests`. Every other kind
  leaves from `source`. Both point at the other package's `source`.
- Inside a package: `tests`, `docs` and `examples` read `source`.
- The enclosing directory: a node reads the loose files of each package above it, as
  git's cone mode includes them.
- The tool that runs a step: an in-repository package or a pinned version.

### Operations

`locate`, `partition(bundle, nodes)`, `reach` and its reverse `readers`, `digest`,
`hits(bundle)` and `inside(read-set, node)`. A bundle entry is a path with added,
changed or removed. A step may filter the files inside its reach, for example by
suffix.

Selection has two steps. `partition` plus `readers` answers for work that has no
read-set. `hits` then narrows inside that answer and never widens it.

### Checks

Static: no path is owned twice, every edge names a node, there is no cycle, each
manifest agrees with the edges in both directions, and a package's platforms are a
subset of those of what it depends on.

Observed: every read is inside reach, no file in the list was written, and an edge
that no read used is reported.

### What the prototype showed

A prototype of 141 lines, standard library only, over this repository:

- 250 nodes and 607 edges (249 enclosing, 150 inner, 208 declared), no cycle.
- All 2,449 files partitioned in 0.8 ms in Python.
- `locate` costs the same per path at any size. Timed on 2026-12-23 on made-up
  listings of 50, 1,000 and 10,000 packages, with 2,700 to 1,000,200 files: 193 to
  306 ns per path in Python, and 31 to 62 ns in a Rust version of the same loop
  (a hash lookup for each directory above the path). The largest listing, all
  1,000,200 files, is partitioned in 207 ms in Python and 42 ms in Rust, and a
  bundle of 10,000 paths in 3.1 ms and 0.6 ms. `reach`, `hits` and `digest` were
  not timed at that size.
- Files by part: source 641, tests 898, docs 336, package files 488, outside 86.
- Of 33,597 recorded file reads, the declared, inner and enclosing edges cover
  27,627. With the edge to the tool that runs the step they cover 28,938. The other
  4,659 are in 170 test files, and 136 test files are inside reach.
- The 306 newest read-sets take 4,769,444 bytes as stored. As path numbers with one
  digest per set they take 44,183 bytes plus a path table of 66,472 bytes.

### How the languages fit

**Python.** Tests are in `tests/`. The read-set comes from the pytest observer.

**Rust under nextest.** Run with cargo-nextest 0.9.154 and rustc 1.97.1:

- Nextest keeps no record of earlier runs. Every saving comes from the arguments.
- `-p` narrows the build. `-E` narrows only the run.
- The unit is the test binary: one per crate for unit tests, one per file under
  `tests/`. `cargo metadata` lists them without building. One test can be selected
  by name.
- Each test is one process, told its binary and test name in its environment. A
  runner command can be put in front of every test process.
- A record of the functions each test ran can be made on stable Rust. Run on
  2026-12-23 on a workspace of two crates built with `-C instrument-coverage`,
  each of its 6 tests in a process of its own with its own `LLVM_PROFILE_FILE`:
  the tests ran 2, 4, 7, 7, 3 and 8 functions. The record names private
  functions, closures and each instance of a generic. A test that starts the
  built binary got a second profile from that process, and its list has the
  binary's `main`. By that record an edit to the body of one library function
  selects 2 of the 6 tests, another selects 1, and a third selects 4.
- That record answers for an edit inside a function body. A change outside one (a
  type, a constant, a trait implementation, a macro) names no function, and
  selects by crate. This is reasoning, not a run. What the counters cost on a
  real workspace was not measured.
- No recorder of the files a Rust test opens while it runs exists.
- The dep-info of a build lists the files compiled. It is a read-set the compiler
  writes. It does not cover files a test opens while it runs.
- With unit tests inline in `src/lib.rs`, cargo compiles the dependent crate again
  after a test is added. With `#[cfg(test)] mod tests;` and `src/tests.rs`, the
  library build does not read `tests.rs`, nothing is compiled for the dependent,
  and the library's bytes are the same.
- What an inline test edit changes in the build, run on 2026-12-23 with debug
  information on and off. The library archive holds object files and two metadata
  members. After an edit to the trailing `#[cfg(test)]` module, the library's 2
  object files are byte-identical. So are the 3 object files of a crate that
  depends on it, which compile a generic and an inline function of the library.
  `lib.rmeta` is identical when the edit keeps the file's line layout and differs
  when the module grows (244 of 2,656 bytes in one run). What those bytes hold was
  not determined. `lib.rmeta-link` lists the object members under a name that
  changes on every build.
- A comment that moves code down changes an object file of the library and 2 of
  the 3 of the dependent, with debug information off as well. The line number of a
  panic is compiled in.
- The dep-info of a crate that reads its version has the line
  `# env-dep:CARGO_PKG_VERSION=0.1.0`. A crate that does not read it has no such
  line. A version stamp on a crate still makes cargo compile the crate and its
  dependent again.
- Cargo decides that a crate is fresh by modification time. A touch that changes
  no byte compiles the crate and its dependent again. With `-Z checksum-freshness`
  the same touch compiles nothing, and an edit to one inline test still compiles
  both. Run on 2026-12-23 with cargo 1.97.1 and `RUSTC_BOOTSTRAP=1`. The flag is
  unstable. Willem ruled on 2026-12-23 that CI may use it as uv does. What that
  takes is measured under "A cargo build directory in a fresh checkout".
- uv, read at `1bd308f`, selects no tests. When code changed, its CI runs
  `cargo nextest run --workspace` with that flag, with `-Z panic-abort-tests`,
  with a profile at `opt-level = 1` and no debug information, and with a build
  cache keyed on the root `Cargo.toml`. Its 12 integration binaries hold 92 to 712
  test functions each.
- uv pins stable `1.100.0` and sets `RUSTC_BOOTSTRAP=1` in six workflows: test,
  lint, docs, generated files, bench and dev binaries. One crate pins a nightly
  compiler: the Windows launcher, which is outside the workspace, builds the
  standard library from source, and has its six built files committed.
- Both Rust templates write the inline form, and the Rust category table counts all
  of `src/` as source.
- `cargo nextest archive` followed by `--partition` runs compiled nothing.

**Go.** Run with go 1.26.1: `go list` reports source files and test files apart by
name, a change to a test file leaves the dependent cached, and the tool reruns a
test when a file it opened changed.

### Tests beside or inline (proposed)

- A part may own files by name pattern as well as by directory. That covers
  `tests.rs`, `_test.go` and `*.test.ts`.
- The pattern is checked by contract 5: the library build's dep-info lists no file
  the tests part owns.
- A source file may belong to two parts, split by content. An extension that knows
  the language gives the file two digests: its test code, and everything else as
  the source part sees it. It is the source-file case of rule 1 below. Without it a
  Rust package has almost no tests part: 98.7% of rust-analyzer's test functions
  are under `src/`, and 74% of nextest's are inline in a source file.
- The rule that was replayed. An item is test code when it is at module level and
  carries `#[cfg(test)]`, `#[cfg(all(test, ...))]` or `#[test]`, when no attribute
  macro is written before that attribute or on a module around it, when every
  other token keeps its line and column, and when the crate has no build script.
  A file is test code when its parent declares it under `#[cfg(test)]`.
- A mistake of the splitter is a wrong green. Build output can check it: the
  object files of the library and of its dependents are the same before and after
  (the Rust facts above). The check compiles what the split skipped, so it fits a
  nightly proof and not every run.
- Until a splitter exists, an inline test counts as source, which is sound and
  costs reruns.
- An earlier version of this note said build output cannot confirm the splitter's
  claim, because the library's bytes differ. That was wrong. The archive differs
  in its metadata members and the object files do not.

## Layout and reading rules for skipped work (proposed, not ruled)

A commit reruns the readers of every file it changed. The share stays low when a
file with many readers changes rarely, and a file that changes often has few
readers. "Where the selected share goes" lists where this repository does the
opposite.

1. **A read names the piece of a file that was read, when that is known.** The
   read-set entry is a file and a piece, and the digest is that piece's. A piece is
   a key of a TOML file, a locked package of a lock file, or the test code or the
   other code of a source file. An extension that knows the file type names the
   pieces. `digest` gets a second argument. A reader that is not ours keeps the
   whole file. Two readers of ours take the whole file today: `_raw_package_roots`
   and `runner_config_reads`. Three readers already name a piece: a read-set's
   `dists` are the distributions a test imported, by version, not `uv.lock`; its
   `native_tool_versions` are the pinned tools it ran, not `toolroom.lock`; and the
   Rust extension's `cargo_lock_affected` gives a `Cargo.lock` change to the
   members whose locked closure moved.
2. **A release writes nothing a test reads.** The version leaves `__init__.py`.
   Floors and versions in `workshop.toml` and `pyproject.toml` stop counting under
   rule 1.
3. **No list that grows with the repository is in a file every test reads.** Done
   for `pytest.toml` on 2026-12-15. The root `[workspace] extensions` list stops
   counting under rule 1. The export table in a package's `__init__.py` and
   workshop's `contract.toml` remain.
4. **The files every test process loads are a short list, pinned by a test.** They
   are a part of their own, owned by name (`*_pytest/`, `workshop_guard/`), and the
   edge to the test runner points at that part alone. A new entry is a decision.
5. **The ratio is reported.** `fm ci.narrowing` prints the readers of each file. It
   does not print how often a file changes, or the share a commit selects. Each
   repository has its own order of rules (below), so the replay that produced
   these figures is something a repository runs on itself.

Rules 1 to 3 are bounded by the 36.4% row. Rule 4 has no row of its own.

Every figure in this section is this repository's, and this repository is Python.
The order of the rules is its order, not the design's. In the three Rust
workspaces the order differs from this one and from each other: reading
`Cargo.lock` by locked package changes the selection in 38, 48 and 18 of 400
commits, reading the manifests by key in 75, 16 and 21, comment-only and doc-only
edits in 4, 27 and 11, and the split of test code in 9, 3 and 7.

A splitter for comments and docstrings measured 0.0 and 0.5 points here. That
figure does not judge the splitter (contract 15). Python keeps tests in their own
files, so it is the language where a splitter of test code has the least to do.
The same holds for two more findings of this repository. Its packages import
lazily, and another Python repository's may not. The 18 workshop files that 206
tests read are a fact about the workshop's test guard.

No rule here reaches the largest row. A workshop source file changes in 60% of
commits, and 219 of the 306 test files are in packages that depend on workshop.
Inside workshop the read-sets narrow little: all 144 of its test files are selected
in 145 of the 400 commits. Three things lower that row. Code leaves the core. Tests
run on dummy data of their own (contract 6). An item becomes smaller than a test
file, which the 2026-10-11 ruling defers.

## Phases

None. Phases are written after the open decisions are ruled.

## Temporary, replaced by

Nothing is scaffolded.

## Decision record

- 2026-12-21, Willem: no second workflow for labelled events.
- 2026-12-21, Willem: no design where a pull request goes red for another change's
  fault. Runner rotation rejected.
- 2026-12-21, Willem: the runner model above. The override is in the package's own
  `workshop.toml`, "this has nothing to do with labels". "Any" defaults to Linux.
- 2026-12-21, Willem: `affected-legs` off must not disable per-package narrowing.
- 2026-12-21, Willem: a main merge should repeat nothing the pull request proved.
- 2026-12-21, Willem: the plan should do the planning once and hand it down.
- 2026-12-21, Willem: compose around a few small, well tested primitives.
- 2026-12-22, Willem: one way to do things.
- 2026-12-22, Willem: a test reading a file in another package with no dependency on
  it is an error, and it is lintable.
- 2026-12-22, Willem: a package's tests use dummy data committed in its own tests.
- 2026-12-22, Willem: a few bug fixes will not do. The brief above.
- 2026-12-22, Willem: the 2026-11-22 ruling on observed reads still holds. No test
  reads `.vscode/` settings. The list of paths outside the graph is a decision.
- 2026-12-23, Willem: a test never modifies repository files.
- 2026-12-23, Willem: a footman change reruns the tests of a footman plugin, without
  widening to every test of that package. A package per plugin is too much.
- 2026-12-23, Willem: Rust is judged under nextest. `cargo test` is not considered.
- 2026-12-23, Willem: a test writes no ignored or untracked path in the checkout
  either. "It's bad hygiene". The runner's own caches are the exception.
- 2026-12-23, Willem: an extra that names a workspace member is extracted, not
  written again, and affects only the tests that use it.
- 2026-12-23, Willem: layout and rules are to be judged by the share of work a
  change skips. He asked what can change. The rules proposed in answer are not
  ruled.
- 2026-12-23, Willem: "measured, not worth building" was "a huge mistake", for "not
  considering the audience". The figures were this repository's Python, and the
  design serves other repositories and languages, Rust-only ones included. The
  verdict is withdrawn for the splitter of test code, for lazy package imports and
  for the 18 workshop files. Three Rust workspaces were measured the same day.
- 2026-12-23, Willem, on whether Rust CI may use an unstable cargo feature on the
  pinned stable compiler as uv does (Open 19): "If it's good enough for uv...". My
  reading: allowed in CI and in development builds, never in a release build. What
  uv does is three parts, measured under "A cargo build directory in a fresh
  checkout". Contract 5 of the Rust plan still says "zero `-Z` flags". That note
  is not edited.
- 2026-12-23, Willem: a list of unchecked points "often makes me think 'why not?
  That seems like its needed for correct answer?'" A check a conclusion depends on
  is run before the conclusion is written. The last section says, for each entry,
  why it is there.
- 2026-12-23, Willem: the goal and its test (the section near the top). "If we can
  show we can run uv's CI with less minutes than uv can on the same hardware,
  we're onto a winner".
- 2026-12-23, Willem, asked: can an advanced enough Rust extension do better than
  Astral does on uv by selecting single tests? Measured the same day: the steps
  that compile and run uv's tests are 9.7 minutes of a pull request run of 63 to
  98 minutes, so selecting tests alone cannot decide it. No ruling followed.
- 2026-12-23, Willem: "I think we need a per language build optimisation guide."
  He asked whether many projects set `RUSTC_BOOTSTRAP`, which "seems like a cheap
  win in the grand scheme of things". Measured the same day over 575 Rust
  repositories: 24 name it in a CI file and 43 in any file fetched, 9 of them to
  build faster. The reuse uv takes from checksum freshness is there on stable
  cargo once file times are restored by content. The variable changes the code
  three common crates compile, and an empty `-Zallow-features=` undoes that. No
  ruling followed. What the guide is, is Open 26.
- 2026-12-23, Willem, asked whether to build uv in a container with each build
  setting on and off: "No that doesn't help us much." Not started. He added: "I'd
  expect our Mac to be competitive with a large Linux runner performance wise".
  Measured the same day, under "This Mac beside a large Linux runner". As arm64
  Linux the Mac takes 16.8 s for the two clippy phases of a public benchmark's
  Rust build, where the two rows with the shortest whole build, both 12-CPU,
  take 14 and 17 s. As x86-64 Linux, which is what uv's runners are, it is
  translated and takes 3.4 to 4.3 times as long. No ruling followed.
- 2026-12-23, Willem, on the line above: "I obviously meant to the mac in arm, not
  x86 via rosetta compared to the linux runners...". His expectation is about the
  Mac running arm64, and for that it holds. The translated figures are a caution
  for local timing and no part of the verdict.

## Open

Owner of each: Willem.

1. Does a part own files by location, with a name pattern per part as the one
   addition?
2. Does a file no part names belong to the nearest package above it?
3. Ruled in part on 2026-12-23: an extra that names a workspace member is read from
   the manifest (contract 13). Still open: 65 test edges are in `workshop.toml` and
   in the extra, and 8 are in the extra alone. Which of the two is the one place?
   And what narrows to the tests that use an extra in a package with no read-set?
4. Is a file the smallest thing in the graph?
5. Does the read check run on every run that writes a read-set? The 2026-10-13
   ruling runs proofs on the nightly.
6. Ruled on 2026-12-23: contract 7 covers tracked, ignored and untracked paths.
   Still open: which directories are the runner's own caches.
7. Do the Rust templates write `tests.rs` beside the source? Does a lint report or
   refuse a `#[test]` in a source file?
8. Are the seven confirmed faults filed as issues?
9. What happens to the two red example pull requests, and to the stash in the
   `fix-labeled-run-gate-skip` worktree?
10. In which order is the work done?
11. Does a read-set entry name a piece of a file (rule 1)? Does that cover the test
    code of a source file, with the splitter each language's extension supplies?
12. Where does the release train write a version, so that no test reads it (rule 2)?
13. Is the export table in a package's `__init__.py` read by key, or left as it is?
    The row is 6.7 points, 2.6 of them version stamps.
14. Does a test pin the list of files every test process loads (rule 4)?
15. Does `fm ci.narrowing` report how often a file changes and the share a commit
    selects (rule 5)? Does it replay a repository's own history under each rule, as
    the scratch scripts did for four repositories?
16. Is a comment-only edit that moves code a source change? The compiler says yes:
    an object file changes when a code token's line or column changes, and stays
    the same when none does (compiled 2026-12-23). May a repository state that its
    tests read no line number, and skip those reruns, with a full run as the
    proof?
17. What narrows inside a Rust crate? A test binary reads every file of its crate.
    A grain below the binary needs what each test ran. Coverage counters give
    that record on stable Rust (run on a small workspace, "How the languages
    fit"). Its effect on a real workspace is not measured (Open 23).
18. Is the splitter's proof (the object files are the same) a nightly proof?
19. Ruled on 2026-12-23: unstable cargo features on the pinned stable compiler are
    allowed in CI, as uv uses them. Still open: which features the new wording of
    the Rust plan's contract 5 names, and whether `-Z panic-abort-tests` is one of
    them, given that a test that catches a panic has to be rewritten. Who restores
    the file times of build-script packages. Whether a file added or deleted drops
    every workspace crate from the cache, as uv does, or only a crate that could
    have read the new path. Measured later the same day: the reuse needs no
    unstable flag (Open 27), so what the ruling still decides is narrower. Does
    generated CI set the variable at all by default, for `-Z panic-abort-tests`
    or the parallel front end? Is an empty `-Zallow-features=` always set with
    it? Does contract 5 of the Rust plan then stay as written for the default?
20. Do release order and the floor bump follow a test edge? Today every edge
    counts the same for both. With a test edge that leaves from the tests, the
    eight extras without an edge stop being a cycle for the cycle check, and the
    release train still has to order two packages whose tests need each other.
21. Is the test of the goal built: a fork of uv that runs uv's own workflows and
    the generated ones on the same runners, for the same pushes? Which runners,
    and who pays for them? What counts as minutes: job time, or minutes as each
    provider bills them? Measured on 2026-12-23 ("This Mac beside a large Linux
    runner"): this Mac, running arm64, builds as fast as the 12-CPU runners of
    a public benchmark. It can be the one machine for the Linux and the macOS
    jobs, at no cost a minute. It cannot run the Windows jobs (21.3% of a pull
    request's job time), and Docker's memory is set to 8 GB. RunsOn says
    Depot's terms forbid benchmarking, and Depot's published terms have no such
    clause, so a figure published from Depot's runners needs that settled first.
22. Is the unit that is selected a test alone, or a benchmark and a build as well?
    On uv the benchmarks are a third of a run and the tests a seventh.
23. Does a Rust read-set name the functions a test ran, from coverage counters?
    It is the one rule here that could narrow a change to Rust source. Its cost
    and its effect on a real workspace are not measured.
24. How many jobs does the generated CI have? On uv, 28% of job time is setup, and
    28 jobs under one minute are billed as 28 minutes for 8.5 minutes of work.
    Fewer jobs cost less and finish later.
25. Does a change to the recorder rerun every test? It runs in every test process,
    and 12 changes to it selected nearly everything.
26. What is the build guide for each language (Willem, 2026-12-23)? Proposed and
    not ruled: one page per language extension. Each setting has what it does,
    what it saves as measured, what it costs, whether generated CI turns it on by
    default, and how a repository turns it off. A setting that is on by default
    serves the goal. A setting a person has to apply by hand does not. Open with
    it: where each measurement comes from, since each needs a real project built
    with the setting and without it. Willem declined a build of uv for them on
    2026-12-23. Also open: whether the guide is the reasoning behind each
    extension's defaults, which is my reading, or a document for users.
27. Does the Rust extension restore file times by content on stable cargo, and
    leave checksum freshness out? In the measured case it reuses more and needs
    no unstable flag. It needs a saved record of content and time per cache, and
    the rule that a changed file gets a time later than the build.

## What is not checked, and why

A check that a conclusion above depends on was run before the conclusion was
written. What is left is in two lists. An entry says why it is there and what it
would change.

Cannot be checked from the session that wrote this note:

- Time-weighted figures for this repository, and livery's own runner minutes by
  label. The store has a `durations/<leg>` series and a metrics series, and
  reading either needs the SSH key. The agent held none (`ssh-add -l`: "The agent
  has no identities"), and `fm ci.footprint` exits 1 on it. Every Python figure
  here counts test files. A few slow test files could move the 48.7% to 60.6%
  range either way.
- What uv pays for its runners. The amount is private to Astral. No conclusion
  here uses it.
- How Namespace bills a job. Its pages were not read. It changes the rounding of 6
  of uv's 55 jobs.
- The benchmark's Rust build on a 16-CPU `m8a`, the hardware of uv's largest Linux
  runner. It needs an AWS or a Depot account, and the session had neither. The
  estimate under "This Mac beside a large Linux runner" rests on the published
  rows for that family at 2, 4 and 8 CPUs.

Can be checked, and was not. Each entry says what the check needs:

- Whether selection by function narrows uv's tests and benchmarks. It needs uv
  built and its tests run with coverage counters. That runs the build scripts
  and tests of uv and of the 739 packages in its lock, for hours, and belongs in
  a container. Willem's question of 2026-12-23 turns on this check. It was not
  started without his word.
- Compile time and test time in the three Rust workspaces, and the exact list of
  crates that read their version. Both need the same builds.
- A run of livery's CI on a Rust repository. None exists. The comparison of job
  shapes above is between uv and a Python repository.
- A planner run for a footman change. `fm graph.affected` reads a branch, so the
  check needs a commit on a branch in a checkout with an environment. The claim
  that the graph reruns no test in git, forge, toolroom or toolroom-env rests on
  the declared edges and on the code of `dependents_closure`, both read.
- Which tests write under the checkout. The observer does not keep whether a file
  was opened for writing. The check needs that field and one CI run. The main
  checkout holds 194 ignored paths, among them 97 `__pycache__`, 39 `dist`, 32
  `_generated` and 3 `.ruff_cache`. That list is what everything that ran there
  wrote, not what a test wrote.
- `reach`, `hits` and `digest` at 10,000 packages. `locate` alone was timed.
- The Rust replay with the edges and test targets each past commit had. It uses
  today's.
- A longer window of uv's runs. The figures are from 29 hours of pull request
  runs and 49 hours of main, and the anonymous API gives 60 requests an hour.
  The merges matched to a tested tree are 7.
- C and C++, which this repository's extensions build, Go beyond its file
  naming, Zig and TypeScript. Nothing was replayed for them.
- What each build setting saves on a real project: the parallel front end,
  `-Z panic-abort-tests`, a faster linker, less debug information. The figures
  above for the first two are uv's and two other projects' own. Each needs the
  same container builds as the first entry of this list. Willem declined that
  build for uv on 2026-12-23: "that doesn't help us much".
- The file-time restore on Linux and Windows, and through a CI cache action. It
  ran on macOS with a copy that keeps file times. An archive that keeps whole
  seconds would make cargo compile more and never less. It needs one CI run on
  each system.
- A build script that names a directory as its input. uv's script saves the entry
  list of each directory for that case. The four-crate workspace has none.
- A use of `RUSTC_BOOTSTRAP` outside the directories fetched, on a branch other
  than the default one, or in a repository that is not on GitHub. The survey reads
  CI and build settings at the top of the default branch.

Not checks, but work that does not exist yet: a recorder of the files a Rust test
opens while it runs, tracing of native tools, and a static answer for which tests
use an extra in a package with no read-set (Open 3).
