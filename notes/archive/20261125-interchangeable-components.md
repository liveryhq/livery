# The destination: one way of working over replaceable tools

Status: proposed, second draft, awaiting Willem's ruling. Every word in it is
open. Written 2026-11-25 and reworded 2026-11-26, against `origin/main` at
`1cbf4a2d6`.

This note is a model. It names the parts and says what each part may import.
It maps no existing code onto the model, and it plans nothing. Willem,
2026-11-25: "Once that is stable, we can look at how we map what we have no
onto that, and make a plan that includes proved-changes from the start."

## Why (Willem, 2026-11-25)

> Part of why I'm doing this, is because I want deeply institutionalise my
> way of working so that I can be fully focused on the problem I'm trying to
> solve, and not have to spend time thinking or checking about plumbing,
> language, style or testing.
>
> So if perforce or juijutsu is the prevailing method of working in 10 or 20
> years, or a new ai native form of source control, I want to be able to
> continue working my way.
>
> I think designing and proving, even if in a limited way, that that holds
> up with git and perforce, would really prove that, rather than finding out
> in 5 years that I'm made a wrong turn somewhere

## The model in one picture

```text
a way of working    Willem's is one: his conventions, his rules, his choices
      |
      |  is built on
      v
the core            the acts, the engine, the records
      |
      |  calls five components
      v
component           backends, one per tool
source control      git, Perforce
the store           git refs, Perforce
the forge           GitHub, GitLab, Gitea, Swarm
issues              GitHub, GitLab, Gitea, Jira
the runner          a forge's own runner, Jenkins, CircleCI, Horde
```

A way of working is built on the core and is not part of it. The core is
what every workspace needs. The core and the extensions call components and
never a tool. A workspace lists the backends it uses in
`workshop.toml`, as it lists extensions today. Replacing a tool replaces its
backends and changes nothing in the core or in an extension.

## Words

| Word | Meaning |
| --- | --- |
| component | A part that can be replaced. There are five: source control, the store, the forge, issues, the runner. Willem's word |
| backend | One tool's version of a component. git and Perforce are source control backends. Jenkins is a runner backend. One tool can be the backend of several components: GitHub is a forge backend, an issues backend and a runner backend, and a workspace lists each one apart |
| way of working | What one person or team chooses to do with the core: which extensions and backends, which conventions, which rules. Willem's is one, and another team can build a different one on the same core. Willem's phrase |

A part of a component has the most common word for it, with each tool's own
word beside it: a revision is a commit in git and a changelist in Perforce.

The packages of one source control tool are named for it: the git packages,
the Perforce packages.

Not chosen: "need", "answer" and "family", the first draft's words, which
Willem found too abstract. "implementation", which is longer than "backend"
and says the same.

## The rules

1. The core and the extensions call the components. They never import a
   backend, and they never pass a tool's own arguments.
2. Only a workspace's `workshop.toml` names a backend.
3. A backend imports a lower backend of its own tool, and no other backend.
   `livery-git-store` imports `livery-git`. A git package never imports a
   Perforce package. A backend for a tool that is neither, such as Jenkins,
   Jira or Artifactory, imports no source control backend.
4. What two backends of one component both need is written once, in the
   component.
5. Each component has two backends that work. Each is a real tool, and both
   pass the same conformance suite. A component with one backend is a guess.
6. What a backend cannot do it declines by name and never imitates. This is
   the ethos page's rule for forges, applied to every component.

## What follows from the rules

- **Each backend becomes thin.** `livery.git`'s store module is 1,695 lines.
  Part of it is git: read a ref, push with a lease. Part of it is not: the
  row's schema, the window, the janitor's rules. A Perforce store needs the
  second part too and may not import the git one (rule 3), so that part moves
  into the store component (rule 4).
- **A revision is text to everything but source control.** A Jenkins backend
  cannot check out the source. It hands the process the revision the run is
  about, and source control fetches it. The runner, the forge and the store
  pass a revision on and never read it.
- **What one server does across two components moves into the core.**
  Branch protection names the runner's job, and a forge lands an armed change
  request when its own runner is green. Both work because GitHub sells the
  rules, the change request and the runner as one. With Jenkins as the runner,
  the core carries the verdict from the runner to the forge.
- **The core closes the issue, and an issue's id is text.** Today
  `fm submit` writes `Closes #N` into the change request's text, and the
  forge closes the issue when the change lands. Jira reads no such line. So
  the core closes the issue after the change request lands. An issue's
  id is a number today, and Jira's is `LIV-123`.
- **A workspace can mix tools.** Rule 3 limits what a backend imports. It
  does not limit what a workspace lists. Perforce for source control with the
  store on git refs is allowed, and so is GitHub for change requests with
  Jira for issues.

## The components

The right-hand columns show that each part has two different backends. The
Perforce column is from Perforce's command reference and from what I know of
Perforce. None of it has been run against a server.

### Source control

| Part | What is asked of it | git | Perforce |
| --- | --- | --- | --- |
| a revision | An identity for one state of the source, and for the content of one file | a commit's id, a tree's id, a blob's id | a changelist on a path, a file revision's digest |
| the changed files | Which files differ between two revisions, and the text that describes the change | a diff, ancestry, a commit message | a changelist's files and description |
| a branch | A line of work kept apart from the others until it lands | a branch and a worktree | a stream or a workspace, a shelved changelist |
| the server | Bring its revisions here, and send mine there | fetch and push | sync and submit |
| a tag | A lasting name for one revision, as a release has | an annotated tag | a label |

### The store

| Part | What is asked of it | git | Perforce |
| --- | --- | --- | --- |
| the store | Rows that every desk and every run reads. A write that fails when another writer was first. A write replaces what was there: the store keeps no earlier version, and rows can be removed. Some rows that stay on one machine | refs under `refs/workshop/`. Each ref is one commit with no parent, replaced by a push that names the commit it read | not settled, open item 11 |

A plain depot path fails the third sentence: every write is a changelist, and
Perforce keeps a changelist for good. git gave this for free, so the first
draft did not state it. Willem saw it on 2026-11-25.

### The forge

A forge is several services that GitHub, GitLab and Gitea sell as one. Issues
are a component of their own, below. The other three are parts of the forge
in this draft (open item 3).

| Part | What is asked of it | GitHub, GitLab, Gitea | Elsewhere |
| --- | --- | --- | --- |
| a change request | Propose a change, read where it stands, land it | a pull request, a merge request | a Swarm review |
| the rules | Who may land what, and which verdicts a change needs | branch protection | Perforce's protections |
| releases and a registry | Publish a release's files and notes. A package index | built in, and PyPI | Artifactory |

### Issues

Willem, 2026-11-26: "it should be possible to use a different issue provider
from github".

| Part | What is asked of it | GitHub, GitLab, Gitea | Elsewhere |
| --- | --- | --- | --- |
| issues | The shared list of work: file an issue, read it, comment on it, close it | built in | Jira |

### The runner

| Part | What is asked of it | Today | Elsewhere |
| --- | --- | --- | --- |
| the runner | Run tasks at triggers, on machines. Tell a process which run and which leg it is in, and whether the run is trusted | each forge's own runner | CircleCI, Jenkins, Horde |

## What has no backend: the core

The core is what every workspace needs, whatever tools it lists. No backend
replaces it, and it is what the model protects. Willem, 2026-11-26: "The core
basically ends up being the interface to the actions everybody needs, no
matter how they work", and "the engine is something everybody needs. I
didn't mean an interface in the pure sense of the word".

- **The acts.** Check, start, submit, land, release, file an issue. The
  core says what each act is, and a backend does a step of it. Submit, for
  example: run the gate, send the branch, open the change request, follow
  the run, land, close the issue. Sending the branch is git's or Perforce's.
  Closing the issue is GitHub's or Jira's. The acts are not a way of
  working. A way of working uses them and sets their rules (open item 12).
- **The engine.** It reads contracts, composes extensions, and runs phases,
  steps and queries.
- **The records.** Which units are proved on which revision, and what a run
  measured. They use a revision and the store, and no tool's own words.

That gives one test for any piece of code:

| Who needs it | Where it lives |
| --- | --- |
| every workspace, whatever its tools | the core |
| a workspace that uses one tool for a component | that tool's backend |
| a workspace that uses one language or one checker | an extension |
| one person or team, by choice | a way of working, built on the core |

The languages and their tools already work this way. The `python` extension
declares a query (`python.test.runner`), the `pytest` extension answers it,
and neither imports the other.

## Words another note already rules

`notes/20261023-core-vocabulary.md` is a design record of 2026-10-23 with
Willem's rulings of 2026-10-21 to 2026-10-23. The first two drafts of this
note were written without it. It covers the forge, CI, publishing and the
way of working. It does not cover source control or the store.

| This note says | That note says | Ruled there |
| --- | --- | --- |
| backend | backend | the word is used for github, gitlab, gitea |
| the forge | repository host: "the repository, review, protection, releases, site hosting" | one of two kinds of backend in `livery.forge` |
| the runner | CI host: "how runs start, are written, get secrets and run" | 2026-10-22: "a CI-host backend axis inside `livery.forge`" |
| issues | work tracking | 2026-10-22: optional, an extension; its verbs exist only where it is listed |
| a registry, a site host | a destination: "a site to a host, a package to an index, a binary to a forge release, an image to a registry" | 2026-10-22: pages is an extension, and another site host must be easy |
| a way of working | a workflow: "a named composition of building blocks, shipped as an extension" | proposed, among its rulings to reopen |

Two words collide. "Runner" is also a machine there (`runners =
["ubuntu-latest", ...]`). "Workflow" is also a file on a forge. Which set of
words this note keeps is open item 1.

## The backends we know

"In code" is what the repository has at `eea997acb`. "Wanted" has Willem's
word behind it. "Possible" is named and not planned.

| Component | In code | Wanted | Possible |
| --- | --- | --- | --- |
| source control | git | Perforce, as the proof (2026-11-25) | Jujutsu, "a new ai native form of source control" |
| the store | git refs on the server, git refs in the checkout | Perforce | |
| the forge | GitHub, GitLab, Gitea | Swarm, with Perforce | Gerrit (2026-10-22) |
| the runner | GitHub Actions, GitLab CI, Gitea Actions | | Jenkins (2026-10-22), CircleCI (2026-11-25), Horde (mine) |
| issues | GitHub, GitLab, Gitea | "a different issue provider", not named | Jira (mine) |
| a site, as a destination | pages on GitHub and GitLab, a container image on Gitea | "something other than pages on github" | Netlify, a bucket, SSH |
| a package index, as a destination | python: pypi.org, or the forge's own on Gitea. conan and container: a forge's registry | a crate registry (the Rust plan's phase 11) | Artifactory (mine) |
| a forge release, as a destination | GitHub, GitLab, Gitea | | |
| the agent | Claude Code, as the `claude` extension | | Codex, Cursor, Copilot, Zed, Gemini CLI: footman's docs give each the same text to read |

The forge library has four more parts this note had not listed: the
repository itself (create it and set it up), schedules, CI secrets, and
pages. By the 2026-10-23 record, schedules and CI secrets are the runner's,
and pages is a destination.

No component has a backend in code from a tool that is not git or a git
forge.

## Languages and their tools

These are extensions, not components. A language's tools already replace one
another through queries.

| Language | State | Build and packages | Format | Lint | Types | Tests | Coverage | API pages |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| python | in code | uv | ruff | ruff | basedpyright, mypy, pyrefly, ty | pytest | coverage.py | mkdocstrings |
| C++ | in code | cmake, conan. Compilers: msvc, apple-clang, clang, gcc | clang-format | clang-tidy | the compiler | ctest | llvm-cov, and dotnet-coverage on Windows | doxygen, planned |
| C++ in python | in code | nanobind | | | | | | |
| rust | "Rust must be supported" (2026-10-06). Plan written, its coverage format built | cargo | rustfmt | clippy, rustdoc | the compiler | cargo-nextest, `cargo test --doc` | llvm-cov | rustdoc |
| rust in python | ruled 2026-10-13 | maturin | | | | | | |
| go | "definitely" wanted (2026-10-01). Nothing designed | | | | | | | gomarkdoc, named once |
| c, zig, jai, swift | "would not want to rule out" (2026-10-01) | | | | | | | |
| java | not planned, and nothing may rule it out | gradle or maven, named | | | | | | |
| unreal | an extension is planned and its name is held. Not a language: an engine build on its own machines | | | | | | | |

Extensions for no one language: `docs` (zensical), `changelog` (git-cliff),
`coverage`, `claude`, `lfs`. Planned: `housekeeping`.

Three extensions use git today and would need a Perforce backend or a
decline: `lfs` (Git LFS), `changelog` (git-cliff reads git's history), and
`coverage` (it imports two names of `livery.git`).

## Projected packages

Package count is no cost: "I don't care about package count for now"
(Willem, 2026-11-25). The 27 packages that exist are not repeated here
unless this model changes them.

| Package | State | What it is |
| --- | --- | --- |
| `livery-workshop` | exists, gets smaller | the core |
| `livery-git` | exists, gets smaller | source control on git. The store module leaves it |
| `livery-git-store` | new, Willem's name | the store on git refs |
| `livery-git-forge` | new name for `livery-forge`, Willem's | GitHub, GitLab, Gitea. By the 2026-10-22 ruling their CI hosts are in it too |
| `livery-perforce` | new, Willem's name | source control on Perforce |
| `livery-perforce-store` | new, Willem's name | the store on Perforce |
| `livery-perforce-forge` | new, Willem's name | Swarm |
| `livery-jujutsu` | name mine, possible | source control on Jujutsu |
| `livery-jenkins`, `livery-circleci` | names mine, possible | a runner that is not a forge's |
| `livery-jira` | name mine, possible | issues that are not a forge's |
| the work-tracking extension | planned 2026-10-23, no name | issues as an extension a workspace lists |
| the pages extension | ruled 2026-10-22, no name | a site sent to a forge's pages |
| a workflow extension | planned 2026-10-23, no name | Willem's way of working |
| `livery-lodge` | planned, name held on PyPI | local forge containers, `fm lodge.*` |
| `livery-extensions-housekeeping` | planned, name held | |
| `livery-extensions-doxygen` | planned, name held | C++ API pages |
| `livery-extensions-unreal` | planned, name held | |
| `rust`, `cargo`, `rustfmt`, `clippy`, `nextest`, `maturin` extensions | the Rust plan, its open item 2 not ruled | six extensions, or fewer |
| a go extension | wanted, no name | |
| `livery-cbor` | named 2026-09-25, not in this repository | the codec strongroom uses |

Not placed: the package each component's own code is in (open item 2), and
where a forge's own issues backend is (open item 3).

### The 19 extensions

The model moves no extension. `livery.extensions.pytest` stays an extension
that a workspace lists as `pytest`. Whether the 19 are renamed is in "Package
names" below. An extension is for a language or a checker. A backend is for a
tool of one of the five components. Whether a backend is also an extension is
open item 13.

What changes for an extension is where the names it imports come from.
Measured at `eea997acb`:

| What the extension does today | Extensions | What the model changes |
| --- | --- | --- |
| imports composing names of the core, or nothing | basedpyright, clang-format, clang-tidy, claude, cmake, cpp, mkdocstrings, mypy, pyrefly, ruff, ty | nothing |
| reaches a component through the core's names | docs, nanobind, pytest | the names stay the core's. Some lose a tool's word |
| imports `livery.git` or `livery.forge` itself | changelog, conan, coverage, python | each import becomes a call to the component (rule 1) |
| runs a tool that is git's | lfs, changelog | a Perforce backend, or a decline (rule 6) |

pytest as the example: it imports 19 names of `livery.workshop`. 11 compose.
8 are about shards, runs and timings, and three of those reach a component:
`ci_run` reads the runner's variables, `read_durations` reads rows of the
store, and `checkout_time` is "the committer time of HEAD's commit". pytest
imports no git and no forge. In the model it calls the same three through
the core, and `checkout_time` is named for a revision.

### Package names

Nothing on PyPI changes before the names are ruled: "I want to stop messing
on public pypi, so I want to get this right before we make any changes"
(Willem, 2026-11-26). Nothing in this section is ruled.

Willem proposed two things on 2026-11-26. First, to drop `extensions` from
the name: "It hardly adds anything now everything is an extension". Then, to
put `workshop` in its place: "perhaps we should use livery.workshop.pytest
then, so it's clear workshop is required".

The rule that follows from the second: a package that needs the workshop is
`livery-workshop-<name>`, imported as `livery.workshop.<name>`. A package
that works without the workshop has the bare name.

| Today | By the rule | Note |
| --- | --- | --- |
| `livery-extensions-<name>`, the 19 | `livery-workshop-<name>`, imported as `livery.workshop.<name>` | `livery-workshop-docs` and `livery-workshop-python` say what they are. `livery-docs` and `livery-python` would not |
| `livery-extensions-unreal`, `-housekeeping`, `-doxygen`, held and not released | `livery-workshop-unreal`, `-housekeeping`, `-doxygen` | |
| `livery-workshop` | `livery-workshop`, the core | its import path changes, see below |
| `livery-footman`, `livery-toolroom`, `livery-toolroom-store`, `livery-toolroom-bench`, `livery-strongroom`, `livery-cbor` | the same | each works without the workshop |
| `livery-git`, `livery-forge` | not decided | a library that works alone keeps the bare name. A backend that needs the workshop takes the word. Which one each package is depends on open item 2 |
| `livery-git-store`, `livery-git-forge`, `livery-perforce`, `livery-perforce-store`, `livery-perforce-forge`, Willem's names of 2026-11-25 | not decided | by the rule a backend that needs the workshop is `livery-workshop-git-store` |
| `livery-lodge` | not decided | |

What reads the name today:

- Nothing finds an extension by its package name. The `workshop.extensions`
  entry point does: `pytest = "livery.extensions.pytest"`.
- The convention of 2026-10-05 turns a listed `ruff` into
  `livery-extensions-ruff` before anything is installed.
- The lint `layering.base-imports-no-extension` knows an extension by the
  import path `livery.extensions`.

What the import path needs. `livery.workshop` is one package today, and its
`__init__.py` has the core's 113 public names. Willem ruled on 2026-10-06:
"The shared namespaces (`livery`, `livery.toolroom`, `livery.extensions`)
keep no `__init__.py`", because "no distribution installs into another's
root". So `livery.workshop` becomes a shared namespace, the way
`livery.toolroom` is one: `livery-toolroom` installs `livery.toolroom.tools`
and `livery-toolroom-store` installs `livery.toolroom.store` beside it. The
core then needs a module name under `livery.workshop`. This note's word
gives `livery.workshop.core`. That name is mine.

Measured at `eea997acb`:

- 629 lines import from the workshop's root: 274 outside the workshop
  package and 355 inside it.
- 595 lines import from `livery.extensions`.
- 203 toml and markdown files outside `notes/` name `livery.workshop`, and
  144 files outside `notes/` name `livery-extensions-`.
- Every adopter's `tasks.py` has `plugin("livery.workshop")`.

A cheaper form renames the packages alone: `livery-workshop-pytest` on PyPI,
still imported as `livery.extensions.pytest`. No import line changes. It does
not cover the import path, so one thing has two names, and it breaks the
convention of 2026-10-04 that an import path follows its package name.

PyPI, checked on 2026-11-26:

- The `livery` organisation exists and has no projects. The 27 published
  projects are outside it.
- An organisation owns its projects and reserves no prefix. PEP 752, which
  lets an organisation reserve one, was accepted on 2026-06-29. PyPI gives
  no such grant yet: its FAQ says "organizations accounts do not support
  namespaces", and PEP 755, PyPI's own process, was withdrawn on 2026-10-02.
- The release token creates a project on its first upload. On 2026-10-08
  that stopped at four new projects in one day. 19 new names are five days
  of releases, or one day through pending publishers, three at a time.
- PyPI's documentation does not say how a project comes to be owned by an
  organisation. It says a token is for a whole account or for one project,
  and names no token for an organisation. It says a pending publisher is
  made "from your account settings" and does not say that its owner can be
  an organisation. So a release with the account's token is not known to
  put anything in the organisation.
- Not checked: whether the limit is still four, whether a project created
  inside the organisation counts the same, and who owns the bare name
  `livery`.

Publishing to TestPyPI first. Willem, 2026-11-26: "we should test pypi for
publishing for a while until I'm happy with how it's structured". Not ruled.

- The release publishes where the workspace declares: `[registries.python]`
  in `workshop.toml` with `url` and `publish`, or `PYTHON_REGISTRY_URL` and
  `PYTHON_PUBLISH_INDEX` in the environment, which win
  (`packages/workshop/src/livery/workshop/_registries.py`). The token is
  the `PYPI_TOKEN` secret on GitHub. No code changes.
- TestPyPI has its own database, so its accounts, projects and tokens are
  its own. The `livery` organisation of pypi.org is not there.
- Its guide says the database "may be periodically pruned, so it is not
  unusual for user accounts to be deleted".
- Names there are owned apart from pypi.org's. The guide warns that a
  package there can be "unrelated to packages with the same name on PyPI",
  and against reading both indexes in one install.
- Willem, 2026-11-26: "we should only use test pypi for our packages". The
  code does not do that today. A declared python registry is read first for
  every package, in two places:
  - The root `pyproject.toml` gets `[[tool.uv.index]]` with the registry's
    address, and the template says "reads resolve here first, the ecosystem
    default fills the rest"
    (`packages/workshop/src/livery/workshop/content/root/pyproject.toml.jinja`).
    uv takes a package from the first index that has it.
  - `fm release.verify` installs with `--index <registry>` and names
    `pytest` and `pytest-xdist` in the same command
    (`packages/extensions/python/src/livery/extensions/python/_verify.py`).

  This is correct for Gitea's and GitLab's own indexes, which have our
  packages alone. On TestPyPI a stranger's `pytest` would be taken. uv can
  limit an index to named packages: `explicit = true` on the index, and each
  of our packages pinned to it in `[tool.uv.sources]`. `uv pip install` has
  no such pin, so the verify step needs another way. Nothing is built.
- Willem, 2026-11-26: "I want secure publishing and installing from test
  pypi as an option during development". Filed as #1879, not started. Two
  more facts from the code:
  - `fm workflow.release` on a branch outside the main family already
    publishes development versions to the index `PYTHON_PUBLISH_INDEX`
    names, and never to pypi.org
    (`packages/workshop/src/livery/workshop/_dev_release.py`). Its versions
    have a local segment, `1.2.3.dev4+feat.x.gabc1234.20260901`. PyPI and
    TestPyPI refuse an upload with a local segment. That is from my memory
    of PyPI's upload rules, not read on 2026-11-26.
  - On GitHub the secret `PYPI_TOKEN` goes to the publish step whatever the
    declared index is (`_ci_generate.py`). A workspace that declares
    TestPyPI and keeps the secret would send the pypi.org token to TestPyPI.
- Not found in the documentation: whether TestPyPI has organisations, and
  whether one needs approval there.

Removing a project from PyPI. Willem, 2026-11-26: "Still don't want to
pollute pypi either. Can we delete projects permanently?" From PyPI's
documentation, read on 2026-11-26:

- An owner can delete a project, a release or a file, at any time. "Deletion
  of a project, release or file on PyPI is permanent and irreversible,
  without exception."
- "Deletion of a project makes it uninstallable, and releases the project
  name for use by any other PyPI user."
- "PyPI does not allow for a filename to be reused, even once a project has
  been deleted and recreated." A file name is the project name, the version
  and the distribution type, so a deleted version cannot be uploaded again.
- Archiving is the other way: "a status notice, not deletion". The project
  stays, its releases still install, and no new file can be uploaded. PyPI
  recommends it over deleting. Yanking hides a release from an installer
  unless the version is asked for with `==`.
- PyPI's name policy (PEP 541) calls a project invalid when it "is name
  squatting (package has no functionality or is empty)", and says such a
  project will be removed. The placeholders of 2026-10-09 are empty. Four of
  them have had no real release: `livery-extensions-unreal`,
  `livery-extensions-housekeeping`, `livery-extensions-doxygen` and
  `livery-lodge`.

## What the code says today

This is not the mapping. It is five facts that say the model can be reached
from here, measured at `eea997acb` on 2026-11-25.

- No extension imports a private name of the core. Three extensions import
  another extension, each with a declared `requires`.
- Every git call goes through `livery.git`: 101 names at 614 places, in 50
  of the core's 100 modules. The names are git's words, such as `head_sha`.
  58 of the uses are `git.run`, which passes git's own arguments.
- `livery.git` imports no forge, and `livery.forge` imports no git. The
  forge's protocol is in git's words all the same: a pull request has a
  `head`, a `base` and a `sha`.
- The forge library already keeps the forge's parts apart (`PullRequests`,
  `Issues`, `Releases`, `Registry`) and asks a server what it can do. The
  runner is joined to the forge: `Checks` has the forge's `status` beside
  the runner's `runs`, `jobs`, `job_log`, `rerun`, `cancel_run` and
  `dispatch`.
- Inside the core no direction holds. The part that composes extensions
  imports CI at 57 places, and CI imports it back at 40.

## What the proof is

Two working backends for each component, on the workshop's own gate. For
source control and the store that is git and Perforce. For the runner it is a
forge's own runner and one that is not a forge's. For issues it is a forge's
own issues and a tool that is not a forge.

A first proof can be small, and it has to be on a part where git is used
most. The smallest one I can state:

1. `fm check` proves a revision in one Perforce workspace and writes rows.
2. A second workspace at the same revision reads the rows and runs nothing.
3. One file changes, and only the units that read it run.

It proves a revision, the changed files, the server and the store. It does
not prove a branch, a change request, the rules or a release.

## What this changes in earlier rulings

Each is Willem's to rule. None is changed by this draft.

- `notes/20261017-shard-the-check-legs.md`: "CI's weight in the core is the
  design, not a debt: no extraction into extensions." Willem reopened it on
  2026-11-25.
- `docs/ethos.md`, "Every forge": the same promise would hold for source
  control and the runner. "forge is one interface to GitHub, Gitea and
  GitLab" becomes the git packages' forge backend.
- `notes/20261122-proved-changes.md`, 2026-11-24: one set of `fm pr` verbs
  in the core. The verbs stay the same with and without a queue. They would
  belong to the forge component and not to the core.
- `notes/20260930-empty-shell-plan.md`, "What the base keeps", and
  `notes/20261002-extensions-plan.md`: the base owns "the issue and submit
  family, the workflow engine and the release train's phases".
- `notes/20261006-workshop-destination.md` stays. Its engine and its public
  API are the core of this model.

## Decision record

- 2026-11-24, Willem, on the core: "it feels like the core needs to
  simultaneously be thinned out to be more of a shell and compositor , but
  also gain another concept to facilitate cross extension collaboration and
  separation. It almost feel like there a set of extension point a an
  intermediate mo missing, that causes leakage".
- 2026-11-25, Willem, on CI as an extension: "I suppose for cleanlyness and
  expression of intent, making CI an actual extensions is not unreasonable.
  Is CI still the proper name though, because that is not what it does on
  its own, it's more the building blocks right?"
- 2026-11-25, Willem, on its name: "it's more a forge extension", and "I
  think it works better as well for having a different ci runner like
  CircleCI or jenkins in the future".
- 2026-11-25, Willem, on the packages: "Would it help define boundaries if
  we had livery-git livery-git-store livery-git-forge so we model it as if
  we could replace the forge and underlying scm with another one if we
  wanted to."
- 2026-11-25, Willem, on git as the limit: "perforce would not have that
  concept, so in our current model we couldn't replace git with perforce."
- 2026-11-25, Willem, on the size of it: "this is going to be a redesign
  for the ages, but it's the right thing to do I think".
- 2026-11-25, Willem, on this note: "I think the destination should be
  written down now, and iterated upon, with the wording agreed. The basic
  modelling of the various interchangable components."
- 2026-11-25, Willem, on a depot path as the store: "doesn't this differ
  from git by the fact it will be part of history forever that way, and in
  the git case it will only current state (which is what we want)".
- 2026-11-26, Willem, on the first draft's words: "the wording is way to
  abstract. A family is the answers belonging to one tool?"
- 2026-11-26, Willem, on "component", "backend" and the common words: "maybe
  a change request instead of a pull request? But much better already".
- 2026-11-26, Willem, ruling that issues are their own component: "yes, i
  think it should be possible to use a different issue provider from
  github".
- 2026-11-26, Willem, on "backend" against "provider": "no I like backend".
- 2026-11-26, Willem, on the core: "The core basically ends up being the
  interface to the actions everybody needs, no matter how they work right?"
  and, after I said the engine and the records are more than an interface:
  "yes, the engine is something everybody needs. I didn't mean an interface
  in the pure sense of the word (although usually I do)".
- 2026-11-26, Willem, after I wrote that the acts are the way of working:
  "the workshop core is not my way of working, I will build that on top of
  it".
- 2026-11-26, Willem, on the backends and the packages: "based on all the
  languages and tools we support and know we want to support, fille these
  tables out. And make a list of projected package names".
- 2026-11-26, Willem, on the extensions' package names: "Should we remove
  the extensions part from the package name? It hardly adds anything now
  everything is an extension", and after I said the name would no longer
  say that the workshop is needed: "And perhaps we should use
  livery.workshop.pytest then, so it's clear workshop is required."
- 2026-11-26, Willem, on PyPI: "We are no longer using trusted publishing
  but a token based method. I don't think we have to claim the one by one",
  and "I want to stop messing on public pypi, so I want to get this right
  before we make any changes".
- 2026-11-26, Willem, on TestPyPI: "Whatever we do I think we should test
  pypi for publishing for a while until I'm happy with how it's structured",
  and on what resolves from it: "we should only use test pypi for our
  packages", and "I want secure publishing and installing from test pypi as
  an option during development" (#1879).
- 2026-11-26, mine: in the tables, Horde, Jira and Artifactory are my
  examples, and so are the package names marked "name mine". The first two
  drafts were written without `notes/20261023-core-vocabulary.md`.
- 2026-11-26, mine: the five parts of source control, the forge's three
  parts, the runner apart from the forge, the six rules and what follows
  from them. Proposed, not ruled.

## Open

1. **The words.** "backend" is settled. Whether "the forge", "the runner"
   and "issues" keep these names or take the 2026-10-23 record's:
   repository host, CI host, work tracking. Also open: "component", and the
   parts' names: a revision,
   the changed files, a branch, the server, a tag, a change request, the
   rules. "Change request" is Willem's "maybe". The verbs are `fm pr` and
   the forge library's protocol is `PullRequests` today. Whether they follow
   the word is for the mapping.
2. **Where a component's own code lives.** In the core, in one package for
   all of them, or in one package each. Rule 4 puts shared code there, and the
   conformance suite with it. The test in "What has no backend" points at the
   core, since every workspace needs the store's window and its janitor. That
   is my reading of Willem's sentence and not his ruling.
3. **Whether the forge's other parts follow issues.** Issues are ruled
   their own component. Two questions are left.
   - The rules, and releases and a registry. The rules guard the landing of
     a change request, so they are on the change request's server. A
     registry is another tool already: the python packages publish to PyPI.
   - Where a forge's own issues backend lives. GitHub's issues need no git,
     and `livery-git-forge` is a git package. A Perforce workspace that
     lists GitHub's issues would install the git packages with it.
4. **Whether the store is a component of its own.** The package names say
   yes. It could also be a sixth part of source control. A workspace can put
   Perforce's rows on git refs only when it is its own component.
5. **Jujutsu.** It keeps its commits in git's storage, so it can use git's
   backend for a revision and for the store. It differs for a branch, since
   it has no checked-out branch.
6. **The runner's backends.** A forge's own runner ships with the forge.
   Its backend is either in the git packages, where it may import
   `livery-git`, or a package of its own, where rule 3 says it may not.
   Willem ruled on 2026-10-22 that the CI hosts are a second kind of
   backend inside `livery.forge`. That fits a forge's own runner. Whether
   Jenkins is also inside that package, or one of its own, is not ruled.
7. **What is proved on Perforce first.** The records, as in "What the proof
   is", or the way a change is proposed and lands.
8. **A workspace that lists no backend for a component.** The core's acts
   are for every workspace, and submit needs a forge. What an act does in a
   workspace with no forge, no runner or no issues. And whether the gate
   runs in a directory under no source control, where nothing gives a
   revision its identity.
9. **Who a process acts as.** The run, the author and the admin are roles
   on a forge today. Each backend needs to say what they are there.
10. **footman, toolroom and strongroom.** This note does not cover them.
    The ethos page says each is useful alone, and none of them imports
    `livery.git`. footman finds a repository's root by a marker, and its
    list already holds `.git`, `.jj`, `.hg` and `.svn`
    (`packages/footman/src/livery/footman/_paths.py:35`).
11. **The store on Perforce.** Three candidates, none run on a server:
    - A depot file of type `+S`. Perforce keeps only the newest revision's
      content and removes older content at each submit. Each write is still
      a changelist, and I believe its record stays.
    - `p4 key`, a name and a value in a table on the server. `--from old
      --to new` changes the value only when it is still `old`, the same
      guard as git's lease. That form cannot create a key. The reference
      does not say whether a change is logged, or how large a value can be.
    - Rows on git refs beside a Perforce source, which needs a git server.
12. **What a way of working is made of, and where the core ends.** Two
    questions.
    - Its form. The 2026-10-23 record proposes one: a workflow extension,
      composed from nine building blocks (branch rules, routes, what is
      verified, the release trigger, the version source, the release
      record, how automated changes are sent, review, work tracking).
      Willem's own moves out of the core into one. That is among the
      record's rulings to reopen and is not ruled.
    - The line. Some of today's core is a choice and not something every
      workspace needs: the commit convention, the branch name
      `<kind>/<number>-<slug>`, that a landed change closes its issue, the
      order of an act's steps. Which of these the core fixes and which a way
      of working sets.
13. **Package names.** Nothing on PyPI changes before these are ruled. The
    facts are in "Package names".
    - Whether a backend is an extension: one sort of package that a
      workspace lists, found by one entry point. Willem said "everything is
      an extension" inside a question. It is not written here as a ruling.
    - Whether the word is `workshop`, and whether the import path follows
      it. If it does, `livery.workshop` becomes a shared namespace.
    - The core's module name under `livery.workshop`.
    - Which of `livery-git`, `livery-forge` and the five backend names of
      2026-11-25 take the word.
    - The packages with no name yet: a way of working, work tracking, pages,
      the runner's backends, rust and go.
    - What happens to the 19 old projects on PyPI and the placeholders:
      deleted, which frees each name for anyone, or archived, which keeps
      the name and leaves the project visible. And whether the published
      projects move into the `livery` organisation.
    - Whether releases go to TestPyPI until the structure is settled, and
      what the consumers of the published packages install meanwhile.
