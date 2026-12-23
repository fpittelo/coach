"""Compare the container's installed runtime packages with the frozen uv.lock export.

Usage: verify_runtime_closure.py <runtime-requirements.txt> <installed-packages.json>

The requirements file is produced by ``uv export --frozen --no-dev`` so it is
derived from ``uv.lock`` and excludes the project itself. The installed JSON is
a ``{distribution name: version}`` map read from the image's runtime
``site-packages`` directory. Any missing package, version mismatch, or
unexpected package (including a leaked dev dependency) exits non-zero.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from packaging.markers import Marker


def normalize_name(name: str) -> str:
    """Normalize a distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(text: str) -> dict[str, str]:
    """Parse a pinned ``name==version`` requirements export into a version map.

    Environment markers exported by uv are evaluated for the current (Linux
    CPython) interpreter; packages that do not apply to the image are skipped.
    """
    pinned: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        requirement_part, _, marker = line.partition(";")
        requirement = requirement_part.strip()
        marker = marker.strip()
        if marker and not Marker(marker).evaluate():
            continue
        if "==" not in requirement:
            raise ValueError(f"Unpinned or unparseable requirement line: {line!r}")
        raw_name, raw_version = requirement.split("==", 1)
        name = normalize_name(raw_name.split("[", 1)[0].strip())
        version = raw_version.strip()
        if not name or not version:
            raise ValueError(f"Unparseable requirement line: {line!r}")
        if name in pinned and pinned[name] != version:
            raise ValueError(f"Conflicting pinned versions for {name}")
        pinned[name] = version
    return pinned


def compare(expected: dict[str, str], installed: dict[str, str]) -> list[str]:
    """Return mismatch descriptions between the frozen closure and the image."""
    errors: list[str] = []
    for name, version in sorted(expected.items()):
        actual = installed.get(name)
        if actual is None:
            errors.append(f"missing runtime package: {name}=={version}")
        elif actual != version:
            errors.append(f"version mismatch for {name}: uv.lock={version}, image={actual}")
    for name, version in sorted(installed.items()):
        if name not in expected:
            errors.append(
                f"unexpected package in image (not in frozen runtime lock): " f"{name}=={version}"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    """Run the comparison; return 0 on exact match, 1 on mismatch, 2 on usage error."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print(
            "usage: verify_runtime_closure.py "
            "<runtime-requirements.txt> <installed-packages.json>",
            file=sys.stderr,
        )
        return 2
    requirements_path, installed_path = args
    expected = parse_requirements(Path(requirements_path).read_text(encoding="utf-8"))
    raw_installed = json.loads(Path(installed_path).read_text(encoding="utf-8"))
    if not isinstance(raw_installed, dict):
        print("installed packages JSON must be an object", file=sys.stderr)
        return 2
    installed = {normalize_name(str(name)): str(version) for name, version in raw_installed.items()}
    errors = compare(expected, installed)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(
        f"verified {len(expected)} runtime packages match the frozen uv.lock "
        "closure; no unexpected/dev packages"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
