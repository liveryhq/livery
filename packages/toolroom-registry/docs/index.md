# toolroom bench

The bench is where toolroom's typed tool handles are made and kept
current. It enumerates each tool's releases at its forge or index,
installs a release in a throwaway to read its help on the platform,
writes what each version accepted into the tool's record,
`records/<tool>.jsonl`, as that version's surface, generates the checked-in
stubs of `livery.toolroom.tools` from the records, and renders the
per-tool reference pages of toolroom's docs.

A new version is checked before its pull request merges. The refresh
stages every host's artifact through the store, from whichever machine
runs it, and runs nine structural checks against the version before:
the declared root is in the archive, every entry point is a file,
every path directory and every shim target is there, every env value
naming a path points at something present, no entry point and no host
the previous version had is gone, every exclusion pattern matches
something, and no executable sits in a path directory without an
annotation. The paths each host gained and lost are the pull request's
summary, and the refresh arms its pull request only when every change
is an addition and every check passed; `fm toolroom.verify <tool>` runs
the same checks by hand. A tool read from a forge tier, node from
its own release index at nodejs.org, and the .NET SDK from
Microsoft's release metadata, gets its artifacts from
the same refresh: for each new version, the release's asset for each
host is downloaded once, hashed, landed in the store the checks stage
from, and written on the version line; a host the release has no
asset for is left absent. A package from npm has no artifacts: its
record names the runtime it runs on, node unless it says bun, and
the store installs it through that runtime. `fm toolroom.artifacts <tool>`
records a version already read, which is how a tool moves from a
package index to its own release. The executable checks need a matching host:
the bench declares a point, `tool-hosts`, that runs fortnightly on the
six runners the host keys map to, and its task, `fm toolroom.verify-host`,
installs every downloaded tool at its newest version with a build for
the host, runs its entry point, and extracts its surface, which must
describe the tool. The gate keeps its three runners.

A record is the store's: `livery.toolroom.env` reads and validates
it, and the bench adds to it and publishes it. Each version's surface is carried one
verb at a time, inherited forward from the version read before it, and
the record keeps beside it who read the version and which options a
platform that read it did not find. A stub renders the union of every
version read, so a flag the tool has dropped stays completable and its
docstring says when it went; the standing claims, since, until and
which platform lacks an option, are derived at render time from those
observations and never written down.

A consumer of the handles installs `livery-toolroom` alone. A
workspace that keeps the handles current names the bench as an extension,
and its verbs mount under `fm toolroom.*`:

- `fm toolroom.refresh` observes what is new on this platform and folds
  it into the records; with `--submit` it commits what moved on the
  day's branch, `chore/tools-refresh-<date>`, and opens the pull
  request, armed when every change only added to a surface. When
  origin already holds the day's branch, from a refresh on another
  machine, the refresh says the day's refresh is already submitted
  when that branch holds every file it wrote, and otherwise stops,
  naming the files that differ, for a person to merge or close that
  pull request first. The checkout never moves onto that branch, and
  a refresh submits only from the history of origin's default branch:
  on another branch it submits nothing and says so.
- `fm toolroom.gather`, `fm toolroom.assemble` and `fm toolroom.observe` are
  the refresh's halves, for a matrix that observes on several
  machines and assembles once.
- `fm toolroom.prime` reads older releases below a record's floor.
- `fm toolroom.audit`, `fm toolroom.list` and `fm toolroom.spec` read the
  tools and the records back.
- `fm toolroom.convert` converts download-only tool definitions from
  mise and aqua registries (`aqua`, `github`, `gitlab`, `http`,
  `packslip`) into download-only records, refusing plugin (`asdf`,
  `vfox`), script, and language-installer backends.
- `fm toolroom.index.build` materialises every record into the index, a
  strongroom store served as static files with a pointer document
  naming each tool's current tree, each version's surface one blob;
  `.github/workflows/tools-publish.yml` builds it unprivileged and
  publishes it signed to `https://tools.livery.sh` on Cloudflare R2.
- `fm toolroom.index.keygen` and `fm toolroom.index.delegate` manage the
  rotating online CI signing key and root-signed `keys.json` delegation.
- `fm toolroom.docs` writes the per-tool pages into toolroom's docs
  tree, with the stubs they point at rendered beside them; toolroom
  declares it as its docs generator.

A stub is a rendering of a record, and the store renders it from a
version's own surface: a workspace renders the versions it locks with
the workshop's `fm toolroom.restub`, the docs pages render the union of
every version read, and nothing, the index included, holds a stub.

The bench depends on `livery-toolroom`, `livery-toolroom-env` and
`livery-footman` and loads only through footman's plugin entry.

## The index

The index is one strongroom store, `objects/<algorithm>/<fanout>/<rest>`
beside `refs/` and the manifest, which any static host serves, plus
`pointer.json`, optional `keys.json`, and `THIRD-PARTY-LICENSES`. Per
tool the build lands two separate content-addressed objects:

- **Core blob (`index/<tool>`):** one canonical JSON blob holding the
  tool axis, every version's metadata (`date`, `published-at`,
  `yanked`, `provenance`), and every host's resolved `Deployment`.
  One HTTP GET per tool supplies `toolroom lock` and `toolroom create`.
- **Surface tree (`surfaces/<tool>`, optional):** one strongroom tree
  holding `<version>/observation` and `<version>/surface` blobs for
  observed versions. Omitted for download-only records and fetched only
  when generating typed Python stubs.

Published versions are immutable: `fm toolroom.index.build` compares
against an existing index (or `--previous`) and refuses any mutation of
an already-published `(tool, version, host)` SHA-256 digest.

## Supply-chain verification and isolated signing

Vendor provenance verification runs on the registry side at ingestion
time against each record's `verify` trust anchor (`attestation`,
`cosign`, `minisign`, `checksum`, or `pin-on-first-sight`) and
`allowed-origins` URL prefix list. Releases failing origin pinning or
verification are refused, named, and omitted from the saved record and
built index. Upstream-maintained records polled by the registry are
parsed under strict byte and line limits and always judged against the
registry's pinned `allowed-origins` and `verify` rules.

`fm toolroom.audit --supply-chain` and `toolroom audit` report each
tool's verification method and upstream lag.

Publishing separates build from signing (Tier 1 isolation):

1. The build job runs `fm toolroom.index.build --into=dist/tools-index`
   (comparing against `--previous=https://tools.livery.sh` once live to
   enforce digest immutability) with no signing credentials and uploads
   the built directory as a workflow artifact.
2. The isolated `publish` job in the protected `tools-publish`
   environment downloads the artifact and runs
   `python3 -I -m livery.toolroom.registry._publish_entry` using the
   rotating online Ed25519 pointer key (`TOOLROOM_SIGNING_SEED`),
   verifying against `DEFAULT_INDEX_KEYS` + `keys.json` before syncing
   incrementally to Cloudflare R2 (`objects/*` first, `keys.json` and
   `pointer.json` strictly last).
