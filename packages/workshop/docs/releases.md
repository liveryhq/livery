# Releases

The train: push a tag shaped `packages/<pkg>/v<semver>` and only
that package releases. Tags are immutable and pushed alone.

`fm release.prepare <path>` without a version derives the next one
from the conventional commits under the package's paths since its
last release tag. The version rules are footman's: after 1.0 a break
bumps major, a feature minor, everything else patch; before 1.0 a
feature bumps minor with breaks riding along. A package with nothing
unreleased is refused rather than given a new number.

The entry the commits earn is written by the release notes'
provider, the one answer to the base's `release-notes` query: the
changelog extension, `livery-extensions-changelog`, answers it and
writes each package's `CHANGELOG.md` with
[git-cliff](https://git-cliff.org/). A workspace that lists no
extension answering releases without notes, and the train says so
where it would have written them.

`fm release.prepare` stamps the version into the three places that
must agree, and `fm release.check-tag` refuses the tag when they do
not, or when a dependency floor names an unreleased version; the
release wave runs the same check for every member before anything
uploads.

An entry is written for review, never for trust: read it before the
tag, and edit what a reader needs said differently.

The train builds each member on the build phase's isolated side, in
the `release` configuration, then runs its test phase on the isolated
side once per resolution the release proves: the built wheel in a
fresh environment, its own tests run against the installed copy.
Three resolutions exist. `floor` puts every direct dependency at its
declared floor, so a floor lying about compatibility fails there;
`latest` resolves the newest each allows, the world a fresh consumer
gets; `head` installs at the versions the workspace's `uv.lock` pins,
read as it stands. The legs run in that order, the floor first. Each
leg finds a sibling's unpublished wheel only in the co-released set's
`dist/` directories, and reports what it resolved for each sibling.
The toolchain the tests need comes from the lock, minus whatever the
leg resolved, so the floor leg proves the floor and the latest leg
proves the newest. A toolchain tool that needs another version of a
dependency the member declares is refused by name.

`[release] prove` lists the resolutions: the workspace's
`workshop.toml` sets the list for every member, and a package's own
`workshop.toml` replaces it for that package. Without a list anywhere
a release proves `floor` and `latest`.

```toml
[release]
prove = ["head"]
```

A list from a contract is named with its file when the legs run. A
word other than the three, or one listed twice, is refused when the
contract is read. A sibling released in the same wave counts at its
new version: its floor in every co-released member rises to that
version first. The stamp phase raises it, given the members released
together as its `floors`. Each extension's stamp step raises the
floors in its own manifests: python's in `pyproject.toml`, conan's in
the recipe's `name/[>=x]` range, nanobind's in both. The base raises
the `floor` of each `[[depends]]` edge in the member's `workshop.toml`.
A member released alone moves no floor. A release that fails restores
every file the phase reported, with each member's version files,
contract and changelog. The dev act raises its set's floors through
the same phase, for the build alone.

After a release, `fm release.verify <member>` runs the member's verify
phase: the newest released version the index serves, installed alone
into a plain environment beside the tests checked out at its release
tag, imported from site-packages. A red verification fails, and inside
CI, or with `--report`, files the marker issue through the forge or
comments on the one already open. The scheduled trigger runs it when the
contract schedules it under `[[ci.tasks]]`.

The wave runs at the release squash with the squash's own workshop:
the checkout, the wheel, the receipt and the driver are all the
squash's, so a re-run does what the first run did. When the driver
itself was the fault, a re-dispatch names a released workshop to run
in its place, `fm workflow.release <package> --workshop=<version>`,
and the job installs that release over the workshop the checkout
synced; the checkout, the ref and the wheel stay the squash's. A
later release never strands an earlier died wave: the recovery
consults every recent release squash on the base and re-dispatches
the oldest with an uncut receipt for a package of the requested set,
naming any other set's uncut squash for its own recovery. A dispatch
with no set named takes the oldest uncut squash overall. The wave is
sent only to a release squash, recognised by the `Changelog-At` line the
pull request body becomes at the merge (historical release squashes
already on the base carrying the legacy `Mined-At` line are still
accepted on read): a checkout standing on a
release branch, whose last stamp commit carries no such line, is
refused with the squash on the base named, so a wave that would
refuse is never sent. The release act itself returns to the branch
it started from once its pull request is opened, and its local copy
of the reserved branch goes; the pull request holds the branch on
the remote, and a re-run resumes from there. Armed, the act then
follows the pull request to its squash and the wave to its verdict,
the way `fm submit --armed` follows a feature pull request, and ends
with the wave's exit; unarmed, it returns at once.

A release pull request merges only while its base has not moved
under the set. The gate job's last step, `workflow.release.check-fresh`,
reads the release's manifest, which names the members and the commit
the prepare mined at, and refuses the pull request when the base has
gained a commit under a member's directory since then: merged, that
squash would ship code its changelog does not cover, and its publish
would refuse it where nothing can change it. A move elsewhere in the
repository is no reason to wait. An armed release then re-derives in
place: it prepares again from the moved base and force-pushes the
branch, so the same pull request carries the new stamps, entries and
mining point, and follows it again. A member the base did not move,
in a set whose versions all stay the same, keeps its legs' verdict,
so only the moved members build and test again. A base that keeps
moving under the set stops the act after three prepares, naming the
commits; an unarmed release re-derives when `fm workflow.release
<set>` runs again.

When no released workshop can drive a died wave (its own workshop
was the fault, and releasing a fixed one needs the packages that
wave was to publish), `fm workflow.release <set> --abandon` gives
the wave up: a new release of the set prepares over it and takes
over its uncut receipts. From then on the abandoned squash is
pending for nothing a later release squash names.

Authors are credited by asking the forge, which a private repository
answers only for a caller it can authenticate. Set the forge's token
variable (`GITHUB_TOKEN`, `GITEA_TOKEN`, `GITLAB_TOKEN`) and the
names appear; without one the entry is written without them and says
so. CI already carries the variable, so a release run credits
authors whether the repository is public or private.

Each member publishes to the registry of the one ecosystem its
extensions release it to, the ecosystem their answer to the
`distributions` query names: python answers it for a python package,
and conan for a recipe that names a reference, while a consumer's
recipe, requirements alone, answers nothing. The wave reads what the
registry serves through the probe the same extension answers to the
`registry` query: python's reads the simple index the ladder below
resolves, with its credential, and conan's reads the conan target. A
member whose extensions release it to no registry, or to more than
one, refuses the wave before anything uploads, naming the member. A
member that lists no extension releases to no registry, and refuses
the same way.

Where the built wheel goes depends on the forge kind the workspace
renders:

- github: PyPI, with a token when the repository has a `PYPI_TOKEN`
  secret and trusted publishing otherwise. Trusted publishing stores
  no token, the workflow's identity is the credential, but a new
  name publishes only after a pending publisher is registered for it
  on PyPI by hand; an account-scoped token in `PYPI_TOKEN` creates
  the project on the first upload instead. The local publish verb
  reads the same `UV_PUBLISH_TOKEN` through the env cascade
  (`fm env.set UV_PUBLISH_TOKEN --scope=shared`). With nothing
  declared, reads
  come from PyPI's simple index and uploads go to its upload endpoint;
  a `[registries.python]` declaration that names only a read index
  refuses to publish, because an upload endpoint is never defaulted
  from a read address.
- gitea and gitlab: `uv publish` with the `UV_PUBLISH_TOKEN` secret
  to the registry the contract's `[registries]` table names for the
  kind, else the forge's own package registry.

A member that lists the conan extension, a distribution of its own,
`livery-extensions-conan`, resolves the same ladder for its own kind:
the `[registries.conan]` declaration first, then a conan registry the
forge hosts, and on a forge that hosts none, the forge's releases,
where each host's saved cache is attached to the member's own release.
Its page describes the three routes, the saved caches and their
restore.

A member that lists the nanobind extension, a distribution of its own,
`livery-extensions-nanobind`, builds its platform wheels in a wheels
job the extension adds to the release workflow, before the wave: one
leg per runner label the member names. Each leg also creates and saves
every conan package of the release, and proves each floor a member
declares on one. Its page describes the job, the key that names the
labels, and what each leg builds.

Which members a job builds before the wave is the workspace's
`job-built-members` answer, which nanobind gives. In CI the wave
publishes what the run collected into those members' `dist/` and
builds every other member itself; a job-built member whose `dist/`
holds nothing refuses the wave, naming the job. A build refuses a
wheel whose tag says the wrong thing: python's build refuses a wheel
tagged for a platform, and nanobind's a pure one, so no wheel reaches
the wave with a tag that contradicts what built it.

Not covered today: a non-PyPI default index for the github kind when
`[[registries.python]]` is omitted.

## Verified release assets (`store = "releases"`)

Any package kind can publish to forge releases — either as its sole
store or alongside an HTTP package registry — by declaring a
`store = "releases"` entry under `[[registries.<kind>]]`:

```toml
[[registries.python]]
url = "https://pypi.org/simple/"
publish = "https://upload.pypi.org/legacy/"

[[registries.python]]
store = "releases"
```

Every writable target in `[[registries.<kind>]]` receives the member's
artifacts and must serve the released version before the wave stamps the
receipt tag. A read-only consumer can also point at a foreign
repository's releases by adding `repository = "owner/repo"`.

### Bound manifest and write-once immutability

Every `store = "releases"` upload attaches a canonical
`livery-release-manifest.json` **very last** as the atomic completion
seal:

```json
{
  "schema": 1,
  "algorithm": "sha256",
  "binding": {
    "repository": "owner/repo",
    "tag": "packages/foo/v1.2.3",
    "package": "foo",
    "version": "1.2.3",
    "commit": "<40-char sha>"
  },
  "assets": {
    "foo-1.2.3-py3-none-any.whl": "sha256:<hex>",
    "foo-1.2.3.tar.gz": "sha256:<hex>"
  }
}
```

- **Digest grammar.** All digests use `livery.strongroom` (`sha256` is
  always written; unregistered algorithms refuse loudly). On forges that
  omit `Asset.digest` (such as Gitea and GitLab), restore still verifies
  every downloaded file against the manifest digest and states explicitly
  that the forge reported no digest.
- **Write-once uploads.** Uploads compare SHA-256 digests from the
  in-memory buffer before sending bytes: an already-attached asset or
  signature with matching bytes is walked past, while differing bytes or
  a differing sealed manifest refuse loudly rather than mutating a
  published release tag.
- **Upload order.** Artifacts upload first, signature sidecars next
  (computed over the in-memory manifest bytes), and
  `livery-release-manifest.json` last so an interrupted wave never reads
  as served.

### Signing release manifests (`[release] sign`)

Signing is opt-in and configured at root `[release] sign` in
`workshop.toml` (`"none"` by default, `"ssh"`, `"sigstore"`, or
`"both"`):

```toml
[release]
sign = "ssh"
```

- **Key-based SSHSIG (`sign = "ssh"` or `"both"`).** Works on GitHub,
  Gitea, GitLab, and local lodges. Delegates signing and verification to
  OpenSSH `ssh-keygen -Y sign` / `ssh-keygen -Y verify` in namespace
  `livery-release`, attaching `livery-release-manifest.json.ssh.sig`
  before the manifest seal. The publisher reads `RELEASE_SIGNING_KEY`
  (inline PEM private key or key file path) as a redacted `Secret`,
  writes inline keys to an owner-only temporary file, and deletes it on
  exit. In CI, `fm sync` maps `RELEASE_SIGNING_KEY` only into the Tier 1
  isolated `publish` job.
- **Opt-in keyless Sigstore OIDC (`sign = "sigstore"` or `"both"`).**
  Available on OIDC-capable CI hosts (GitHub Actions and GitLab CI;
  refused on Gitea Actions). Delegates signing and offline verification
  to the official `sigstore` library behind the optional
  `livery-workshop[sigstore]` extra, attaching
  `livery-release-manifest.json.sigstore.json`. `fm sync` adds
  `id-token: write` (GitHub Actions), `id_tokens.SIGSTORE_ID_TOKEN`
  (GitLab CI), and the `[sigstore]` extra to the Tier 1 isolated
  `publish` job only when `[release] sign` includes `"sigstore"`.

> **Privacy notice for private repositories:** Keyless Sigstore records
> every signing certificate in the public Rekor transparency log, which
> publicly discloses the repository name, tag ref, and workflow path.
> Because of this disclosure, keyless Sigstore is never inferred as a
> default; private repositories should use `sign = "ssh"` unless public
> transparency-log entries are acceptable.

### Consumer verification policies

Consumers declare verification requirements directly on each
`store = "releases"` entry under `[[registries.<kind>]]`:

```toml
# Key-based SSHSIG verification (all forges and lodges)
[[registries.python]]
store = "releases"
repository = "acme/widgets"
verify-scheme = "ssh"
verify-signers = "keys/allowed_signers"
verify-principal = "release@acme.example"

# Keyless Sigstore offline verification (requires livery-workshop[sigstore])
[[registries.conan]]
store = "releases"
repository = "acme/native-widgets"
verify-scheme = "sigstore"
verify-issuer = "https://token.actions.githubusercontent.com"
verify-workflow = "acme/native-widgets/.github/workflows/release.yml"
```

- **Verify before trusting.** Restore verifies the manifest signature
  before parsing manifest JSON or checking asset digests.
- **Local trust anchors only.** For `verify-scheme = "ssh"`, the
  `allowed_signers` file is read strictly from `verify-signers` (or git's
  `gpg.ssh.allowedSignersFile` fallback), never from assets attached to
  the release.
- **No silent downgrade.** A `verify-scheme = "sigstore"` policy refuses
  a release carrying only an SSH signature; any policy refuses an
  unsigned manifest.
- **Integrity-only default.** When a `store = "releases"` entry declares
  no `verify-scheme`, restore verifies manifest digests and prints an
  explicit `integrity only (no verification policy declared)` line.
