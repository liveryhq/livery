"""Inheritable SPDX license and toolchain version reconciliation and validation.

Manages ``[workspace] license`` (overridable per subtree or package via
``license``) and ``[toolchain.<ext>] <ext>-version`` (overridable per subtree
or package via ``[<ext>] <ext>-version``) across:

- license text files (``LICENSE`` for single licenses, ``LICENSE-MIT`` and
  ``LICENSE-APACHE`` for ``MIT OR Apache-2.0`` / ``Apache-2.0 OR MIT``);
- the runtime project manifest's ``[project]`` ``license`` and
  ``license-files``;
- declared extension TOML manifests' ``[package]`` ``license`` and
  ``<ext>-version``.

When neither ``license`` nor any ``<ext>-version`` is declared anywhere in the
contract cascade, existing files and minimal synthetic fixtures are left
untouched for full backwards compatibility.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery.workshop._contract import effective_package_contract, load_contract
from livery.workshop._shipped_files import PROJECT_FILE
from livery.workshop._toml import TOMLDecodeError, open_toml

if TYPE_CHECKING:
    from livery.workshop._packages import Package

#: Default SPDX license expression when no contract declares ``license``.
DEFAULT_LICENSE = "MIT"

#: Dual MIT/Apache-2.0 SPDX expressions that ship both license files.
DUAL_MIT_APACHE: frozenset[str] = frozenset({"MIT OR Apache-2.0", "Apache-2.0 OR MIT"})

#: Managed SPDX expressions whose text files workshop renders and reconciles.
MANAGED_LICENSES: frozenset[str] = frozenset(
    {"MIT", "Apache-2.0", "MIT OR Apache-2.0", "Apache-2.0 OR MIT"}
)

#: Standard filenames for dual MIT/Apache-2.0 licensing.
DUAL_LICENSE_FILES: tuple[str, str] = ("LICENSE-MIT", "LICENSE-APACHE")

#: All license filenames recognized by workshop.
ALL_LICENSE_FILES: tuple[str, ...] = ("LICENSE", *DUAL_LICENSE_FILES)

_TABLE_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_KEY_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*=")

_APACHE_2_0_BODY = """\
                                 Apache License
                           Version 2.0, January 2004
                        http://www.apache.org/licenses/

   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

   1. Definitions.

      "License" shall mean the terms and conditions for use, reproduction,
      and distribution as defined by Sections 1 through 9 of this document.

      "Licensor" shall mean the copyright owner or entity authorized by
      the copyright owner that is granting the License.

      "Legal Entity" shall mean the union of the acting entity and all
      other entities that control, are controlled by, or are under common
      control with that entity. For the purposes of this definition,
      "control" means (i) the power, direct or indirect, to cause the
      direction or management of such entity, whether by contract or
      otherwise, or (ii) ownership of fifty percent (50%) or more of the
      outstanding shares, or (iii) beneficial ownership of such entity.

      "You" (or "Your") shall mean an individual or Legal Entity
      exercising permissions granted by this License.

      "Source" form shall mean the preferred form for making modifications,
      including but not limited to software source code, documentation
      source, and configuration files.

      "Object" form shall mean any form resulting from mechanical
      transformation or translation of a Source form, including but
      not limited to compiled object code, generated documentation,
      and conversions to other media types.

      "Work" shall mean the work of authorship, whether in Source or
      Object form, made available under the License, as indicated by a
      copyright notice that is included in or attached to the work
      (an example is provided in the Appendix below).

      "Derivative Works" shall mean any work, whether in Source or Object
      form, that is based on (or derived from) the Work and for which the
      editorial revisions, annotations, elaborations, or other modifications
      represent, as a whole, an original work of authorship. For the purposes
      of this License, Derivative Works shall not include works that remain
      separable from, or merely link (or bind by name) to the interfaces of,
      the Work and Derivative Works thereof.

      "Contribution" shall mean any work of authorship, including
      the original version of the Work and any modifications or additions
      to that Work or Derivative Works thereof, that is intentionally
      submitted to Licensor for inclusion in the Work by the copyright owner
      or by an individual or Legal Entity authorized to submit on behalf of
      the copyright owner. For the purposes of this definition, "submitted"
      means any form of electronic, verbal, or written communication sent
      to the Licensor or its representatives, including but not limited to
      communication on electronic mailing lists, source code control systems,
      and issue tracking systems that are managed by, or on behalf of, the
      Licensor for the purpose of discussing and improving the Work, but
      excluding communication that is conspicuously marked or otherwise
      designated in writing by the copyright owner as "Not a Contribution."

      "Contributor" shall mean Licensor and any individual or Legal Entity
      on behalf of whom a Contribution has been received by Licensor and
      subsequently incorporated within the Work.

   2. Grant of Copyright License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      copyright license to reproduce, prepare Derivative Works of,
      publicly display, publicly perform, sublicense, and distribute the
      Work and such Derivative Works in Source or Object form.

   3. Grant of Patent License. Subject to the terms and conditions of
      this License, each Contributor hereby grants to You a perpetual,
      worldwide, non-exclusive, no-charge, royalty-free, irrevocable
      (except as stated in this section) patent license to make, have made,
      use, offer to sell, sell, import, and otherwise transfer the Work,
      where such license applies only to those patent claims licensable
      by such Contributor that are necessarily infringed by their
      Contribution(s) alone or by combination of their Contribution(s)
      with the Work to which such Contribution(s) was submitted. If You
      institute patent litigation against any entity (including a
      cross-claim or counterclaim in a lawsuit) alleging that the Work
      or a Contribution incorporated within the Work constitutes direct
      or contributory patent infringement, then any patent licenses
      granted to You under this License for that Work shall terminate
      as of the date such litigation is filed.

   4. Redistribution. You may reproduce and distribute copies of the
      Work or Derivative Works thereof in any medium, with or without
      modifications, and in Source or Object form, provided that You
      meet the following conditions:

      (a) You must give any other recipients of the Work or
          Derivative Works a copy of this License; and

      (b) You must cause any modified files to carry prominent notices
          stating that You changed the files; and

      (c) You must retain, in the Source form of any Derivative Works
          that You distribute, all copyright, patent, trademark, and
          attribution notices from the Source form of the Work,
          excluding those notices that do not pertain to any part of
          the Derivative Works; and

      (d) If the Work includes a "NOTICE" text file as part of its
          distribution, then any Derivative Works that You distribute must
          include a readable copy of the attribution notices contained
          within such NOTICE file, excluding those notices that do not
          pertain to any part of the Derivative Works, in at least one
          of the following places: within a NOTICE text file distributed
          as part of the Derivative Works; within the Source form or
          documentation, if provided along with the Derivative Works; or,
          within a display generated by the Derivative Works, if and
          wherever such third-party notices normally appear. The contents
          of the NOTICE file are for informational purposes only and
          do not modify the License. You may add Your own attribution
          notices within Derivative Works that You distribute, alongside
          or as an addendum to the NOTICE text from the Work, provided
          that such additional attribution notices cannot be construed
          as modifying the License.

      You may add Your own copyright statement to Your modifications and
      may provide additional or different license terms and conditions
      for use, reproduction, or distribution of Your modifications, or
      for any such Derivative Works as a whole, provided Your use,
      reproduction, and distribution of the Work otherwise complies with
      the conditions stated in this License.

   5. Submission of Contributions. Unless You explicitly state otherwise,
      any Contribution intentionally submitted for inclusion in the Work
      by You to the Licensor shall be under the terms and conditions of
      this License, without any additional terms or conditions.
      Notwithstanding the above, nothing herein shall supersede or modify
      the terms of any separate license agreement you may have executed
      with Licensor regarding such Contributions.

   6. Trademarks. This License does not grant permission to use the trade
      names, trademarks, service marks, or product names of the Licensor,
      except as required for reasonable and customary use in describing the
      origin of the Work and reproducing the content of the NOTICE file.

   7. Disclaimer of Warranty. Unless required by applicable law or
      agreed to in writing, Licensor provides the Work (and each
      Contributor provides its Contributions) on an "AS IS" BASIS,
      WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
      implied, including, without limitation, any warranties or conditions
      of TITLE, NON-INFRINGEMENT, MERCHANTABILITY, or FITNESS FOR A
      PARTICULAR PURPOSE. You are solely responsible for determining the
      appropriateness of using or redistributing the Work and assume any
      risks associated with Your exercise of permissions under this License.

   8. Limitation of Liability. In no event and under no legal theory,
      whether in tort (including negligence), contract, or otherwise,
      unless required by applicable law (such as deliberate and grossly
      negligent acts) or agreed to in writing, shall any Contributor be
      liable to You for damages, including any direct, indirect, special,
      incidental, or consequential damages of any character arising as a
      result of this License or out of the use or inability to use the
      Work (including but not limited to damages for loss of goodwill,
      work stoppage, computer failure or malfunction, or any and all
      other commercial damages or losses), even if such Contributor
      has been advised of the possibility of such damages.

   9. Accepting Warranty or Additional Liability. While redistributing
      the Work or Derivative Works thereof, You may choose to offer,
      and charge a fee for, acceptance of support, warranty, indemnity,
      or other liability obligations and/or rights consistent with this
      License. However, in accepting such obligations, You may act only
      on Your own behalf and on Your sole responsibility, not on behalf
      of any other Contributor, and only if You agree to indemnify,
      defend, and hold each Contributor harmless for any liability
      incurred by, or claims asserted against, such Contributor by reason
      of your accepting any such warranty or additional liability.

   END OF TERMS AND CONDITIONS

   APPENDIX: How to apply the Apache License to your work.

      To apply the Apache License to your work, attach the following
      boilerplate notice, with the fields enclosed by brackets "[]"
      replaced with your own identifying information. (Don't include
      the brackets!)  The text should be enclosed in the appropriate
      comment syntax for the file format. We also recommend that a
      file or class name and description of purpose be included on the
      same "printed page" as the copyright notice for easier
      identification within third-party archives.

   Copyright {copyright_year} {author_name}

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
"""


def license_files_for(expression: str) -> tuple[str, ...]:
    """Return the license filenames expected for SPDX *expression*."""
    if expression.strip() in DUAL_MIT_APACHE:
        return DUAL_LICENSE_FILES
    return ("LICENSE",)


_MIT_BODY = """\
MIT License

Copyright (c) {copyright_year} {author_name}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def render_mit_license(copyright_year: str, author_name: str) -> str:
    """Render the standard MIT license text matching ``once/root/LICENSE.jinja``."""
    return _MIT_BODY.format(copyright_year=copyright_year, author_name=author_name)


def render_apache_license(copyright_year: str, author_name: str) -> str:
    """Render the standard Apache License, Version 2.0 text."""
    return _APACHE_2_0_BODY.format(
        copyright_year=copyright_year,
        author_name=author_name,
    )


def _expected_license_texts(
    expression: str, copyright_year: str, author_name: str
) -> dict[str, str]:
    expr = expression.strip()
    if expr in DUAL_MIT_APACHE:
        return {
            "LICENSE-MIT": render_mit_license(copyright_year, author_name),
            "LICENSE-APACHE": render_apache_license(copyright_year, author_name),
        }
    if expr == "MIT":
        return {"LICENSE": render_mit_license(copyright_year, author_name)}
    if expr == "Apache-2.0":
        return {"LICENSE": render_apache_license(copyright_year, author_name)}
    return {}


def _load_root_contract(root: Path) -> Mapping[str, Any]:
    path = root / "workshop.toml"
    if not path.is_file():
        return {}
    return load_contract(path)


def _author_and_year(root_contract: Mapping[str, Any], root: Path) -> tuple[str, str]:
    workspace = root_contract.get("workspace")
    ws = workspace if isinstance(workspace, Mapping) else {}
    name = str(ws.get("name") or root.resolve().name)
    authors = ws.get("authors")
    first = (
        authors[0]
        if isinstance(authors, list) and authors and isinstance(authors[0], Mapping)
        else {}
    )
    author_name = str(first.get("name") or f"{name} authors")
    copyright_year = str(ws.get("copyright-year") or "")
    return copyright_year, author_name


def explicit_license(
    root: Path,
    package: Package | None = None,
    *,
    root_contract: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the explicitly declared SPDX license, or ``None`` if omitted."""
    rc = _load_root_contract(root) if root_contract is None else root_contract
    if package is None:
        ws = rc.get("workspace")
        raw = ws.get("license") if isinstance(ws, Mapping) else None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None
    eff = effective_package_contract(root, package, root_contract=rc)
    raw = eff.get("license")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def effective_license(
    root: Path,
    package: Package | None = None,
    *,
    root_contract: Mapping[str, Any] | None = None,
) -> str:
    """Return the effective SPDX license expression (defaulting to ``'MIT'``)."""
    return (
        explicit_license(root, package, root_contract=root_contract) or DEFAULT_LICENSE
    )


def effective_toolchain_version(
    root: Path,
    extension: str,
    package: Package | None = None,
    *,
    root_contract: Mapping[str, Any] | None = None,
) -> str:
    """Return the effective ``<extension>-version`` setting, or empty string."""
    rc = _load_root_contract(root) if root_contract is None else root_contract
    key = f"{extension}-version"
    if package is None:
        tc = rc.get("toolchain")
        ext_tc = tc.get(extension) if isinstance(tc, Mapping) else None
        raw = ext_tc.get(key) if isinstance(ext_tc, Mapping) else None
        return raw.strip() if isinstance(raw, str) and raw.strip() else ""
    eff = effective_package_contract(root, package, root_contract=rc)
    ext_tbl = eff.get(extension)
    raw = ext_tbl.get(key) if isinstance(ext_tbl, Mapping) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _read_toml(path: Path) -> Mapping[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return open_toml(path)
    except (OSError, UnicodeDecodeError, TOMLDecodeError):
        return None


def _extension_toml_manifests(root: Path) -> tuple[str, ...]:
    """Non-runtime TOML manifest filenames declared by active extensions."""
    from livery.workshop._packages import _root_declared_manifests

    return tuple(
        name
        for name in _root_declared_manifests(root)
        if name.endswith(".toml") and name != PROJECT_FILE
    )


def _package_toml_manifests(root: Path, directory: Path) -> tuple[Path, ...]:
    found: list[Path] = []
    for filename in _extension_toml_manifests(root):
        primary = directory / filename
        data = _read_toml(primary)
        if isinstance(data, Mapping) and isinstance(data.get("package"), Mapping):
            found.append(primary)
        crates_dir = directory / "crates"
        if crates_dir.is_dir():
            for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
                manifest = child / filename
                sub = _read_toml(manifest)
                if isinstance(sub, Mapping) and isinstance(sub.get("package"), Mapping):
                    found.append(manifest)
    return tuple(found)


def _format_toml_str_list(items: Sequence[str]) -> str:
    inner = ", ".join(f'"{item}"' for item in items)
    return f"[{inner}]"


def _set_toml_section_keys(
    path: Path,
    section: str,
    updates: Sequence[tuple[str, str, str | None]],
) -> bool:
    """Update or insert scalar/list keys inside TOML *[section]* in place.

    Each entry in *updates* is ``(key, formatted_value, insert_after_key)``.
    Returns ``True`` when the file on disk was modified.
    """
    original = path.read_text("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    lines = original.splitlines(keepends=True)

    start_idx = -1
    end_idx = len(lines)
    for idx, line in enumerate(lines):
        match = _TABLE_HEADER_RE.match(line)
        if not match:
            continue
        name = match.group(1).strip()
        if start_idx == -1:
            if name == section:
                start_idx = idx
        else:
            end_idx = idx
            break
    if start_idx == -1:
        return False

    body_end = end_idx
    while body_end > start_idx + 1 and not lines[body_end - 1].strip():
        body_end -= 1

    changed = False
    for key, formatted, after_key in updates:
        key_idx = -1
        after_idx = -1
        for idx in range(start_idx + 1, body_end):
            m = _KEY_LINE_RE.match(lines[idx])
            if not m:
                continue
            found_key = m.group(1)
            if found_key == key:
                key_idx = idx
                break
            if after_key and found_key == after_key:
                after_idx = idx
        new_line = f"{key} = {formatted}{newline}"
        if key_idx != -1:
            if lines[key_idx] != new_line:
                lines[key_idx] = new_line
                changed = True
        else:
            insert_at = after_idx + 1 if after_idx != -1 else body_end
            lines.insert(insert_at, new_line)
            body_end += 1
            changed = True

    if changed:
        path.write_text("".join(lines), encoding="utf-8")
    return changed


def _ensure_once_recorded(directory: Path, name: str) -> None:
    from livery.workshop._fragment_engine import read_receipts, write_receipts

    book = read_receipts(directory)
    if name not in book.once:
        book.once.add(name)
        write_receipts(directory, book)


def _sync_license_files(
    root: Path,
    directory: Path,
    expression: str,
    copyright_year: str,
    author_name: str,
) -> list[str]:
    if expression not in MANAGED_LICENSES:
        return []
    written: list[str] = []
    expected = _expected_license_texts(expression, copyright_year, author_name)
    prefix = "" if directory == root else f"{directory.relative_to(root).as_posix()}/"
    for filename, text in expected.items():
        target = directory / filename
        if not target.is_file() or target.read_text("utf-8") != text:
            target.write_text(text, encoding="utf-8")
            written.append(f"  license: {prefix}{filename} ({expression})")
    for stale in ALL_LICENSE_FILES:
        if stale in expected:
            continue
        target = directory / stale
        if target.is_file():
            target.unlink()
            written.append(
                f"  license: removed {prefix}{stale} (replaced by {expression})"
            )
    if expression in DUAL_MIT_APACHE:
        _ensure_once_recorded(directory, "LICENSE")
    return written


def _package_participates_in_license(root: Path, directory: Path) -> bool:
    if not directory.is_dir():
        return False
    if any((directory / name).is_file() for name in ALL_LICENSE_FILES):
        return True
    py = _read_toml(directory / PROJECT_FILE)
    if isinstance(py, Mapping) and isinstance(py.get("project"), Mapping):
        return True
    if _package_toml_manifests(root, directory):
        return True
    from livery.workshop._packages import _root_declared_manifests

    return any((directory / name).is_file() for name in _root_declared_manifests(root))


def _package_version_overrides(
    root: Path, package: Package, root_contract: Mapping[str, Any]
) -> tuple[tuple[str, str], ...]:
    """Return ``(key, value)`` pairs like ``(<ext>-version, '1.100')`` for *package*."""
    from livery.workshop._composition import extension_set

    eff = effective_package_contract(root, package, root_contract=root_contract)
    pairs: list[tuple[str, str]] = []
    for ext_name in sorted(extension_set(package)):
        ext_tbl = eff.get(ext_name)
        if not isinstance(ext_tbl, Mapping):
            continue
        ver_key = f"{ext_name}-version"
        raw = ext_tbl.get(ver_key)
        if isinstance(raw, str) and raw.strip():
            pairs.append((ver_key, raw.strip()))
    return tuple(pairs)


def sync_licenses_and_metadata(
    root: Path,
    packages: tuple[Package, ...] | None = None,
) -> list[str]:
    """Reconcile license files, manifest licenses, and toolchain version pins."""
    from livery.workshop._packages import discover_packages

    if not (root / "workshop.toml").is_file():
        return []
    rc = _load_root_contract(root)
    copyright_year, author_name = _author_and_year(rc, root)
    lines: list[str] = []

    root_lic = explicit_license(root, root_contract=rc)
    if root_lic is not None:
        lines.extend(
            _sync_license_files(root, root, root_lic, copyright_year, author_name)
        )
        root_py = root / PROJECT_FILE
        root_py_data = _read_toml(root_py)
        if isinstance(root_py_data, Mapping) and isinstance(
            root_py_data.get("project"), Mapping
        ):
            files_list = license_files_for(root_lic)
            if _set_toml_section_keys(
                root_py,
                "project",
                [
                    ("license", f'"{root_lic}"', "readme"),
                    ("license-files", _format_toml_str_list(files_list), "license"),
                ],
            ):
                lines.append(f"  license: {PROJECT_FILE} ({root_lic})")

    discovered = discover_packages(root) if packages is None else packages
    for package in discovered:
        if not package.directory.is_dir():
            continue
        pkg_lic = explicit_license(root, package, root_contract=rc)
        pkg_versions = _package_version_overrides(root, package, rc)
        if pkg_lic is None and not pkg_versions:
            continue
        if pkg_lic is not None and _package_participates_in_license(
            root, package.directory
        ):
            lines.extend(
                _sync_license_files(
                    root, package.directory, pkg_lic, copyright_year, author_name
                )
            )
            py_path = package.directory / PROJECT_FILE
            py_data = _read_toml(py_path)
            if isinstance(py_data, Mapping) and isinstance(
                py_data.get("project"), Mapping
            ):
                files_list = license_files_for(pkg_lic)
                if _set_toml_section_keys(
                    py_path,
                    "project",
                    [
                        ("license", f'"{pkg_lic}"', "readme"),
                        ("license-files", _format_toml_str_list(files_list), "license"),
                    ],
                ):
                    lines.append(
                        f"  license: {package.path}/{PROJECT_FILE} ({pkg_lic})"
                    )
        for manifest_path in _package_toml_manifests(root, package.directory):
            manifest_data = _read_toml(manifest_path)
            pkg_tbl = (
                manifest_data.get("package")
                if isinstance(manifest_data, Mapping)
                else None
            )
            if not isinstance(pkg_tbl, Mapping):
                continue
            updates: list[tuple[str, str, str | None]] = []
            if pkg_lic is not None and not isinstance(pkg_tbl.get("license"), Mapping):
                updates.append(("license", f'"{pkg_lic}"', "readme"))
            for ver_key, ver_val in pkg_versions:
                if not isinstance(pkg_tbl.get(ver_key), Mapping):
                    updates.append((ver_key, f'"{ver_val}"', "edition"))
            if updates and _set_toml_section_keys(manifest_path, "package", updates):
                rel = manifest_path.relative_to(root).as_posix()
                lines.append(f"  metadata: {rel}")
    return lines


def _check_license_files(directory: Path, expression: str, where: str) -> list[str]:
    if expression not in MANAGED_LICENSES:
        return []
    prog = footman.prog()
    problems: list[str] = []
    expected = license_files_for(expression)
    for filename in expected:
        if not (directory / filename).is_file():
            problems.append(
                f"{where}: license {expression!r} requires {filename}"
                f" (`{prog} check --fix` writes it)"
            )
    for stale in ALL_LICENSE_FILES:
        if stale in expected:
            continue
        if (directory / stale).is_file():
            problems.append(
                f"{where}: license {expression!r} conflicts with leftover {stale}"
                f" (`{prog} check --fix` removes it)"
            )
    return problems


def license_and_metadata_problems(
    root: Path, packages: tuple[Package, ...]
) -> list[str]:
    """Check license files, manifest licenses, and toolchain version pins."""
    if not (root / "workshop.toml").is_file():
        return []
    rc = _load_root_contract(root)
    problems: list[str] = []

    root_lic = explicit_license(root, root_contract=rc)
    if root_lic is not None:
        root_py = _read_toml(root / PROJECT_FILE)
        if isinstance(root_py, Mapping) and isinstance(root_py.get("project"), Mapping):
            problems.extend(_check_license_files(root, root_lic, "workspace"))
            proj = root_py["project"]
            if proj.get("license") != root_lic:
                problems.append(
                    f"{PROJECT_FILE}: [project] license is {proj.get('license')!r},"
                    f" expected {root_lic!r} from workshop.toml"
                )
            want_files = list(license_files_for(root_lic))
            if proj.get("license-files") != want_files:
                problems.append(
                    f"{PROJECT_FILE}: [project] license-files is"
                    f" {proj.get('license-files')!r}, expected {want_files!r}"
                )

    for package in packages:
        if not package.directory.is_dir():
            continue
        pkg_lic = explicit_license(root, package, root_contract=rc)
        pkg_versions = _package_version_overrides(root, package, rc)
        if pkg_lic is None and not pkg_versions:
            continue
        if pkg_lic is not None and _package_participates_in_license(
            root, package.directory
        ):
            problems.extend(
                _check_license_files(package.directory, pkg_lic, package.path)
            )
            py_data = _read_toml(package.directory / PROJECT_FILE)
            if isinstance(py_data, Mapping) and isinstance(
                py_data.get("project"), Mapping
            ):
                proj = py_data["project"]
                if proj.get("license") != pkg_lic:
                    problems.append(
                        f"{package.path}/{PROJECT_FILE}: [project] license is"
                        f" {proj.get('license')!r}, expected {pkg_lic!r}"
                    )
                want_files = list(license_files_for(pkg_lic))
                if proj.get("license-files") != want_files:
                    problems.append(
                        f"{package.path}/{PROJECT_FILE}: [project] license-files is"
                        f" {proj.get('license-files')!r}, expected {want_files!r}"
                    )
        for manifest_path in _package_toml_manifests(root, package.directory):
            manifest_data = _read_toml(manifest_path)
            pkg_tbl = (
                manifest_data.get("package")
                if isinstance(manifest_data, Mapping)
                else None
            )
            if not isinstance(pkg_tbl, Mapping):
                continue
            rel = manifest_path.relative_to(root).as_posix()
            if (
                pkg_lic is not None
                and not isinstance(pkg_tbl.get("license"), Mapping)
                and pkg_tbl.get("license") != pkg_lic
            ):
                problems.append(
                    f"{rel}: [package] license is {pkg_tbl.get('license')!r},"
                    f" expected {pkg_lic!r}"
                )
            for ver_key, ver_val in pkg_versions:
                if (
                    not isinstance(pkg_tbl.get(ver_key), Mapping)
                    and pkg_tbl.get(ver_key) != ver_val
                ):
                    problems.append(
                        f"{rel}: [package] {ver_key} is {pkg_tbl.get(ver_key)!r},"
                        f" expected {ver_val!r}"
                    )
    return problems
