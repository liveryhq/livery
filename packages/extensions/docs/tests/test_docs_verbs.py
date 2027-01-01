"""The site's verbs: build, serve and publish, the builder and deploy tools faked.

The refusals first: no workspace, no built site, a builder that exits
non-zero, a container build or push that fails, an ssh step that
fails. Then what each verb does when its tools answer: the preview and
the workspace build, the serve, and the publish through each seam.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.footman as footman
import livery.tools as tools
from extensions_docs_host import (
    _bind_docs_sdk_host as _bind_docs_sdk_host,
)
from livery.extensions.docs import _overrides, _site
from livery.extensions.docs._packages_page import LANDING, MOUNT
from livery.footman import Failed
from livery.workshop import PhaseContext
from livery.workshop._steps import StepRecord, register_step
from livery.workshop_sdk import Guidance, RegistryTarget, RunContext

_FAILURES = (SystemExit, Failed)


def _workspace(tmp_path: Path, *, docs_table: str = "", packages: bool = True) -> Path:
    """A workspace listing docs, its member core with an index page and a changelog."""
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "index.md").write_text("# Home\n\nThe home page's prose.\n")
    (root / "workshop.toml").write_text(
        f'[workspace]\nextensions = ["docs", "python"]\n{docs_table}'
    )
    (root / "pyproject.toml").write_text('[project]\nname = "acme-home"\n')
    if packages:
        core = root / "packages" / "core"
        (core / "src" / "acme" / "core").mkdir(parents=True)
        (core / "src" / "acme" / "core" / "__init__.py").write_text("")
        (core / "pyproject.toml").write_text('[project]\nname = "acme-core"\n')
        (core / "docs").mkdir()
        (core / "docs" / "index.md").write_text("# core\n\nThe core manual.\n")
        (core / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0]\n\n- first\n")
    return root


def _mount(root: Path) -> None:
    """Mount what *root* lists, so each phase's steps register as a verb finds them."""
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        mount_extensions(root)


#: One human-audience fragment of the development section.
_FRAGMENT = Guidance(
    name="tone", extension="", section="voice", text="# Tone\n\nSay it plainly.\n"
)


class _Zensical:
    """The site builder's stand-in: records each call and answers with *code*.

    A build that answers 0 leaves a site, an ``index.html`` under
    ``site/`` in the directory it ran in, as the builder does.
    """

    def __init__(self, code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[tuple[str, Path, dict[str, object]]] = []
        self._cwd = Path()

    def opts(self, **options: object) -> _Zensical:
        """The builder run from the directory *options* names."""
        cwd = options["cwd"]
        assert isinstance(cwd, Path)
        self._cwd = cwd
        return self

    def build(self, **flags: object) -> SimpleNamespace:
        """Record the build; leave a site when it answers 0."""
        self.calls.append(("build", self._cwd, flags))
        if self.code == 0:
            (self._cwd / "site").mkdir(exist_ok=True)
            (self._cwd / "site" / "index.html").write_text("<h1>site</h1>\n")
        return SimpleNamespace(code=self.code, stdout=self.stdout, stderr=self.stderr)

    def serve(self, **flags: object) -> None:
        """Record the serve."""
        self.calls.append(("serve", self._cwd, flags))


@pytest.fixture
def zensical(monkeypatch: pytest.MonkeyPatch) -> _Zensical:
    """The builder faked where the verbs read it, and no CI run around them."""
    fake = _Zensical()
    monkeypatch.setattr(tools, "zensical", fake)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    # The development section reads no fragment unless a test gives it one.
    monkeypatch.setattr(_site, "human_guidance", lambda root: ())
    return fake


def _tool(
    answers: dict[str, int], seen: list[tuple[str, ...]]
) -> Callable[..., Callable[..., SimpleNamespace]]:
    """A deploy tool's ``opts``: each call recorded, its code from *answers*.

    The code is the one *answers* holds for the call's first argument,
    0 when it holds none.
    """

    def opts(**options: object) -> Callable[..., SimpleNamespace]:
        del options

        def run(*args: str) -> SimpleNamespace:
            seen.append(args)
            return SimpleNamespace(
                code=answers.get(args[0], 0),
                stdout=f"the {args[0]} output\n",
                stderr="",
            )

        return run

    return opts


# The refusals first.


def test_a_docs_verb_outside_a_workspace_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(
        _FAILURES, match=r"no workspace: no workshop\.toml above the working directory"
    ):
        _site.docs_publish()


def test_the_publish_refuses_before_any_step_without_a_built_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    ran: list[str] = []

    def draw(ctx: PhaseContext) -> None:
        ran.append(ctx.step)

    register_step(StepRecord("draw", "deploy", draw, extension="acme.draw"))
    monkeypatch.chdir(root)
    with pytest.raises(
        _FAILURES, match=r"no built site at .*: run `docs\.build` first"
    ):
        _site.docs_publish()
    assert ran == []


def test_a_failed_preview_build_refuses_with_the_builders_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zensical: _Zensical
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    zensical.code, zensical.stderr = 1, "Error: a page is missing\n"
    with pytest.raises(
        _FAILURES, match=r"zensical build exited 1:\nError: a page is missing"
    ):
        _site.docs_build(package="core")


def test_a_failed_strict_build_refuses_before_the_agent_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zensical: _Zensical
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    zensical.code, zensical.stdout = 1, "Error: a link resolves nothing\n"
    with pytest.raises(
        _FAILURES, match=r"zensical build exited 1:\nError: a link resolves nothing"
    ):
        _site.docs_build()
    assert not (root / "site" / "llms.txt").exists()


def test_a_container_publish_refuses_a_failed_build_and_teaches_a_denied_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._registries.resolve_registries",
        lambda at, kind: (RegistryTarget(kind=kind, url="registry.acme.example/team"),),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.forge_repository", lambda at: "Acme/Home"
    )
    answers = {"build": 1}
    seen: list[tuple[str, ...]] = []
    read: list[str] = []
    recorded = _tool(answers, seen)

    def opts(**options: object) -> Callable[..., SimpleNamespace]:
        run = recorded(**options)

        def docker(*args: str) -> SimpleNamespace:
            if args[0] == "build":
                # The Dockerfile the build reads, while the build runs.
                read.append(Path(args[2]).read_text())
            return run(*args)

        return docker

    monkeypatch.setattr(tools, "docker", SimpleNamespace(opts=opts))
    image = "registry.acme.example/team/acme/home-docs:latest"
    # The refusal first: a failed build pushes nothing, and its Dockerfile
    # is gone with it.
    with pytest.raises(_FAILURES, match=r"docker build exited 1:\nthe build output"):
        _site._publish_container(root)
    assert [args[0] for args in seen] == ["build"]
    assert not Path(seen[0][2]).exists()
    answers.update(build=0, push=1)
    with pytest.raises(
        _FAILURES, match=r"wants `docker login registry\.acme\.example` first"
    ):
        _site._publish_container(root)
    assert seen[-1] == ("push", image)
    assert not Path(seen[-2][2]).exists()
    answers.update(push=0)
    _site._publish_container(root)
    build, push = seen[-2:]
    assert build[:2] == ("build", "-f") and build[3:] == ("-t", image, ".")
    assert push == ("push", image)
    assert read == ["FROM nginx:1.27-alpine\nCOPY site /usr/share/nginx/html\n"] * 3
    # Each publish takes its Dockerfile with it, refused or pushed.
    assert not any(Path(args[2]).exists() for args in seen if args[0] == "build")


def test_an_ssh_publish_refuses_a_failed_step_and_ships_once_the_host_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    monkeypatch.setenv("DOCS_HOST", "docs.acme.example")
    monkeypatch.setenv("DOCS_USER", "deploy")
    monkeypatch.setenv("DOCS_ROOT", "/srv/docs")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.forge_repository", lambda at: "acme/home"
    )
    destination, target = "deploy@docs.acme.example", "/srv/docs/acme/home"
    staging, old = f"{target}.staging", f"{target}.old"
    ssh_codes: list[int] = [255]
    prepared: list[tuple[str, ...]] = []

    def ssh_opts(**_options: object) -> Callable[..., SimpleNamespace]:
        def invoke(*args: str) -> SimpleNamespace:
            prepared.append(args)
            return SimpleNamespace(code=ssh_codes.pop(0) if ssh_codes else 0)

        return invoke

    monkeypatch.setattr(tools, "ssh", SimpleNamespace(opts=ssh_opts))
    shipped: list[str] = []
    code = {"ship": 0}

    def ship(command: str, **options: object) -> int:
        shipped.append(command)
        assert options["shell"] is True and options["cwd"] == root
        return code["ship"]

    monkeypatch.setattr(footman, "run", ship)
    with pytest.raises(
        _FAILURES, match=rf"preparing {destination}:{target} exited 255"
    ):
        _site._publish_ssh(root)
    assert shipped == []
    ssh_codes[:] = [0]
    code["ship"] = 2
    with pytest.raises(_FAILURES, match="shipping the site exited 2"):
        _site._publish_ssh(root)
    # Swap failure refuses after staging without reporting a deploy.
    ssh_codes[:] = [0, 3]
    code["ship"] = 0
    with pytest.raises(_FAILURES, match=rf"activating {destination}:{target} exited 3"):
        _site._publish_ssh(root)
    # Full publish stages, preserves existing tools/objects, and swaps atomically.
    prepared.clear()
    shipped.clear()
    ssh_codes[:] = [0, 0]
    _site._publish_ssh(root)
    assert prepared[0] == (destination, f"rm -rf {staging} && mkdir -p {staging}")
    command = shipped[-1]
    assert command.startswith("bash -o pipefail -c ")
    assert (
        f'tar -cf - -C site . | ssh {destination} "tar -xf - -C {staging}"' in command
    )
    assert prepared[1] == (
        destination,
        f"if [ -d {target}/tools/objects ] && [ -d {staging}/tools/objects ]; then"
        f" cp -rn {target}/tools/objects/. {staging}/tools/objects/; fi"
        f" && rm -rf {old}"
        f" && ( [ ! -e {target} ] || mv {target} {old} )"
        f" && mv {staging} {target}"
        f" && rm -rf {old}",
    )


# Then what each verb does.


@pytest.mark.parametrize(
    ("extra", "published"),
    [
        (
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n',
            [],
        ),
        (
            '[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\nenabled = false\n',
            [],
        ),
        ("", []),
        (
            '[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "docs-ssh"\n',
            ["ssh"],
        ),
        (
            '[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "docs-container"\n',
            ["container"],
        ),
    ],
)
def test_the_publish_goes_through_the_seam_the_contract_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: str,
    published: list[str],
) -> None:
    if 'provider = "pages"' in extra:
        from extensions_docs_workspace import skip_unless_installed

        skip_unless_installed("pages")
    root = _workspace(tmp_path, docs_table="")
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["docs", "pages", "python"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        f"{extra}",
        encoding="utf-8",
    )
    (root / "site").mkdir()
    (root / "site" / "index.html").write_text("<h1>site</h1>\n")
    calls: list[str] = []
    monkeypatch.setattr(
        _site, "_publish_container", lambda at: calls.append("container")
    )
    monkeypatch.setattr(_site, "_publish_ssh", lambda at: calls.append("ssh"))
    monkeypatch.chdir(root)
    _site.docs_publish()
    assert calls == published


def test_a_preview_build_runs_the_builder_in_the_preview_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zensical: _Zensical
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    _site.docs_build(package="core")
    preview = root / _site.PREVIEW / "core"
    config = preview / "zensical.toml"
    assert zensical.calls == [
        ("build", preview, {"clean": True, "config_file": str(config)})
    ]
    assert (preview / "docs" / "packages" / "core" / "index.md").is_file()
    # The preview is never the site: the workspace has none.
    assert not (root / "site").exists()


def test_the_workspace_build_writes_the_site_its_pages_and_the_agent_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    zensical: _Zensical,
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    monkeypatch.setattr(_site, "human_guidance", lambda root: (_FRAGMENT,))
    monkeypatch.setattr(
        "livery.workshop._ci_context.ci_run",
        lambda: RunContext(
            forge="github", run_id="1", event="pull_request", ref="refs/heads/main"
        ),
    )
    zensical.stdout = "Build finished in 0.10s\n"
    (root / ".cache").mkdir()
    (root / ".cache" / "stale").write_text("x")
    _site.docs_build()
    assert zensical.calls == [("build", root, {"clean": False, "strict": True})]
    assert not (root / ".cache").exists()
    assert (root / _site.ZENSICAL_CACHE_DIR / "stale").is_file()
    assert not (root / ".docs-build").exists()
    assert (root / _site.BUILD_DIR / "core.digest").is_file()
    # The development section and the release view are written before it.
    assert (root / "docs" / "development" / "voice.md").is_file()
    assert "No release tags" in (root / _site.RELEASES / "index.md").read_text()
    index = (root / "site" / "llms.txt").read_text()
    assert "- [Voice](/development/voice/)" in index
    assert (root / "site" / "llms-full.txt").is_file()
    # In CI the builder's own lines are the evidence a run leaves.
    assert "    Build finished in 0.10s\n" in capsys.readouterr().out


def test_a_workspace_without_packages_builds_without_a_packages_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    zensical: _Zensical,
) -> None:
    root = _workspace(tmp_path, packages=False)
    # No listed extension ships site assets.
    monkeypatch.setattr(_overrides, "shipped_content", lambda start=None: ())
    _mount(root)
    monkeypatch.chdir(root)
    _site.docs_build()
    assert [call[0] for call in zensical.calls] == ["build"]
    # No package: no landing page, no staged assets, no section nav.
    assert not (root / MOUNT / LANDING).exists()
    assert not (root / "docs" / "_extensions").exists()
    assert (root / "site" / "llms.txt").is_file()


def test_the_serve_runs_the_builder_live_on_the_preview_or_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zensical: _Zensical
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    _site.docs_serve(package="core")
    preview = root / _site.PREVIEW / "core"
    assert zensical.calls == [
        ("serve", preview, {"config_file": str(preview / "zensical.toml")})
    ]
    zensical.calls.clear()
    _site.docs_serve()
    assert zensical.calls == [("serve", root, {})]
    # The workspace's serve carries the release view the nav points at.
    assert (root / _site.RELEASES / "index.md").is_file()


def test_docs_build_persists_and_restores_zensical_cache_and_full_wipes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zensical: _Zensical
) -> None:
    root = _workspace(tmp_path)
    _mount(root)
    monkeypatch.chdir(root)
    stored = root / _site.ZENSICAL_CACHE_DIR
    stored.mkdir(parents=True)
    (stored / "entry").write_text("warm")

    seen_live_before_build: list[bool] = []
    orig_build = zensical.build

    def _spy(**kwargs: object) -> SimpleNamespace:
        seen_live_before_build.append((root / ".cache" / "entry").is_file())
        return orig_build(**kwargs)

    monkeypatch.setattr(zensical, "build", _spy)
    _site.docs_build()
    assert seen_live_before_build == [True]
    assert zensical.calls == [("build", root, {"clean": False, "strict": True})]
    assert not (root / ".cache").exists()
    assert (stored / "entry").read_text() == "warm"

    zensical.calls.clear()
    seen_live_before_build.clear()
    _site.docs_build(full=True)
    assert seen_live_before_build == [False]
    assert zensical.calls == [("build", root, {"clean": True, "strict": True})]
    assert not stored.exists()


def test_mount_stamps_external_digests_and_snippets_and_llms_strips_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.docs._config import digesters
    from livery.extensions.docs._llms import llms_files

    root = _workspace(tmp_path)
    snippet = root / "packages" / "core" / "sample.txt"
    snippet.write_text("v1\n")
    docs = root / "packages" / "core" / "docs"
    (docs / "guide.md").write_text(
        '# Guide\n\n--8<-- "packages/core/sample.txt:part"\n'
        '--8<-- "packages/core/missing.txt"\n'
    )
    (docs / "api.md").write_text("# API\n\n::: core\n")
    (docs / "nav.toml").write_text(
        'nav = [\n    { "Home" = "index.md" },\n    { "Guide" = "guide.md" },\n'
        '    { "API" = "api.md" },\n]\n'
    )
    state = {"tag": "a"}
    monkeypatch.setattr(
        _site,
        "page_digesters",
        lambda _r, _p: (lambda _pkg, text: state["tag"] if ":::" in text else "",),
    )
    assert _site.mount_package_docs(root) == ["core"]
    guide_mounted = root / MOUNT / "core" / "guide.md"
    api_mounted = root / MOUNT / "core" / "api.md"
    index_mounted = root / MOUNT / "core" / "index.md"
    assert "<!-- livery-docs-digest:" in guide_mounted.read_text()
    assert "<!-- livery-docs-digest:" in api_mounted.read_text()
    assert "<!-- livery-docs-digest:" not in index_mounted.read_text()
    assert _site.mount_package_docs(root) == []

    # Changing either the external digester or the snippet triggers remount.
    state["tag"] = "b"
    assert _site.mount_package_docs(root) == ["core"]
    snippet.write_text("v2\n")
    assert _site.mount_package_docs(root) == ["core"]

    # llms-full strips the cache stamp comment.
    _index_txt, full_txt = llms_files(root)
    assert "livery-docs-digest" not in full_txt

    # digesters rule validates callable answers.
    fn = lambda _r, _p: lambda _pkg, _t: ""  # noqa: E731
    assert digesters({"ext": fn}, None) == (fn,)
    with pytest.raises(ValueError, match="digester factory"):
        digesters({"ext": "not-callable"}, None)


def test_content_addressed_zensical_cache_is_mtime_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib
    import os
    import sys

    root = tmp_path / "ws"
    root.mkdir()
    tpl_in = root / "overrides" / "main.html"
    tpl_in.parent.mkdir()
    tpl_in.write_text("<html/>")
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir()
    tpl_theme = theme_dir / "base.html"
    tpl_theme.write_text("<base/>")
    other = tmp_path / "outside.html"
    other.write_text("<out/>")
    snip = root / "snip.md"
    snip.write_text("hello")
    watched = root / "watch.txt"
    watched.write_text("w")

    fake_zc = SimpleNamespace(
        _list_sources=lambda _c, _f: {("a.py", 1)},
        _list_templates=lambda _c: [
            (str(tpl_in), int(os.path.getmtime(tpl_in))),
            (str(tpl_theme), int(os.path.getmtime(tpl_theme))),
            (str(other), int(os.path.getmtime(other))),
        ],
        _list_snippet_files=lambda _c, _f: {(str(snip), int(os.path.getmtime(snip)))},
        _list_watch_files=lambda _c, _f: {
            (str(watched), int(os.path.getmtime(watched)))
        },
    )
    monkeypatch.setattr(importlib, "import_module", lambda _name: fake_zc)

    cfg = {"theme_dirs": [str(theme_dir)]}
    with _site._content_addressed_zensical_cache(root):
        assert fake_zc._list_sources(cfg, "zensical.toml") == set()
        t1 = fake_zc._list_templates(cfg)
        s1 = fake_zc._list_snippet_files(cfg, "zensical.toml")
        w1 = fake_zc._list_watch_files(cfg, "zensical.toml")
        # Bump mtimes without changing bytes: hashes must stay identical.
        future = os.path.getmtime(tpl_in) + 500
        for p in (tpl_in, tpl_theme, other, snip, watched):
            os.utime(p, (future, future))
        assert fake_zc._list_templates(cfg) == t1
        assert fake_zc._list_snippet_files(cfg, "zensical.toml") == s1
        assert fake_zc._list_watch_files(cfg, "zensical.toml") == w1
        # Changing content moves the hash.
        tpl_in.write_text("<html>changed</html>")
        assert fake_zc._list_templates(cfg) != t1
    # Original hooks restored on exit.
    assert fake_zc._list_sources(cfg, "zensical.toml") == {("a.py", 1)}

    # Missing zensical module is a clean no-op.
    def _missing(_name: str) -> object:
        raise ImportError("no zensical")

    monkeypatch.setattr(importlib, "import_module", _missing)
    with _site._content_addressed_zensical_cache(root):
        assert sys.modules is not None


def test_docs_publish_fast_exits_when_legs_plan_skips_docs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """docs.publish skips deploy steps and site check when plan/<run_id> skips docs."""
    from livery.workshop_sdk import NarrowedPlan, VerifiedPlan

    root = _workspace(tmp_path)
    ran: list[str] = []

    def draw(ctx: PhaseContext) -> None:
        ran.append(ctx.step)

    register_step(StepRecord("draw", "deploy", draw, extension="acme.draw"))
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "livery.workshop._ci_context.ci_run",
        lambda: RunContext(
            forge="github",
            run_id="777",
            event="push",
            ref="refs/heads/main",
            head_sha="a" * 40,
        ),
    )
    monkeypatch.setattr("livery.workshop._proved.head_tree_id", lambda _r: "t" * 40)
    monkeypatch.setattr(
        "livery.workshop._proved.is_superseded_batch_member",
        lambda _r, **_kw: (None, False),
    )

    # 1. VerifiedPlan with skip_docs=True matching HEAD tree fast-exits cleanly.
    monkeypatch.setattr(
        "livery.workshop._shard.read_verified_plan",
        lambda _r, _rid: (
            VerifiedPlan(tree="t" * 40, branch="main", run="776", skip_docs=True),
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan", lambda _r, _rid: (None, "")
    )
    _site.docs_publish()
    assert ran == []
    assert "skipping publish" in capsys.readouterr().out

    # 2. NarrowedPlan with skip_docs=True matching HEAD tree also fast-exits cleanly.
    monkeypatch.setattr(
        "livery.workshop._shard.read_verified_plan", lambda _r, _rid: (None, "")
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan",
        lambda _r, _rid: (
            NarrowedPlan(
                tier="merge",
                tree="t" * 40,
                skip_check=True,
                skip_docs=True,
            ),
            "",
        ),
    )
    _site.docs_publish()
    assert ran == []
    assert "skipping publish" in capsys.readouterr().out

    # 3. VerifiedPlan with skip_docs=False does NOT skip and still demands built site.
    monkeypatch.setattr(
        "livery.workshop._shard.read_verified_plan",
        lambda _r, _rid: (
            VerifiedPlan(tree="t" * 40, branch="main", run="776", skip_docs=False),
            "",
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_narrowed_plan", lambda _r, _rid: (None, "")
    )
    with pytest.raises(_FAILURES, match=r"no built site at"):
        _site.docs_publish()
    assert ran == []

    # 4. Empty head_tree_id falls through cleanly without skipping publish.
    monkeypatch.setattr("livery.workshop._proved.head_tree_id", lambda _r: "")
    with pytest.raises(_FAILURES, match=r"no built site at"):
        _site.docs_publish()
    assert ran == []
