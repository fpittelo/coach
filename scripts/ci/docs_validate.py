"""Validate Coach's contract-pinned documentation set (#137 AC3).

Runs inside the digest-pinned, hardened docs-validator container from the Deep
Validation workflow. Validates the pinned file set, relative links, and
render-level Mermaid blocks via ``mmdc``.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PINNED_DOCS = (
    "README.md",
    "docs/user_guide.md",
    "docs/adr/0001-local-docker-only-deployment-on-vidar.md",
    "docs/architecture/arc42/09-architecture-decisions.md",
    "docs/architecture/arc42/03-cross-cutting-and-security.md",
)
FENCE_RE = re.compile(r"^ {0,3}(`{3,})(.*)$")
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)")
MMDC_TIMEOUT_S = 120
SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "#")


def extract_mermaid(text: str) -> list[str]:
    """Extract fenced mermaid blocks, tracking fences to skip nested blocks."""
    blocks: list[str] = []
    fence_len: int | None = None
    capturing = False
    body: list[str] = []
    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if fence_len is None:
            if match:
                fence_len = len(match.group(1))
                info = match.group(2).strip().split()
                capturing = bool(info) and info[0] == "mermaid"
                if capturing:
                    body = []
        elif match and len(match.group(1)) >= fence_len and not match.group(2).strip():
            if capturing:
                blocks.append("\n".join(body))
            fence_len, capturing = None, False
        elif capturing:
            body.append(line)
    return blocks


def _find_mmdc(mmdc_bin: str) -> str | None:
    if os.sep in mmdc_bin:
        path = Path(mmdc_bin)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    return shutil.which(mmdc_bin)


def validate_docs(
    root: Path, *, mmdc_bin: str = "mmdc", validate_mermaid: bool = True
) -> list[str]:
    """Return a list of validation failures for the pinned documentation set."""
    failures: list[str] = []
    for name in PINNED_DOCS:
        path = root / name
        if not path.is_file():
            failures.append(f"missing doc file: {name}")
            continue
        text = path.read_text(encoding="utf-8")
        for target in LINK_RE.findall(text):
            if target.startswith(SKIP_LINK_PREFIXES):
                continue
            rel = target.split("#", 1)[0].strip()
            if rel and not (path.parent / rel).resolve().exists():
                failures.append(f"{name}: broken relative link -> {target}")

    if not validate_mermaid:
        return failures

    mmdc = _find_mmdc(mmdc_bin)
    if mmdc is None:
        failures.append("mmdc not found in PATH - the docs-validator image guarantees it")
        return failures

    blocks: list[tuple[str, int, str]] = []
    for name in PINNED_DOCS:
        path = root / name
        if not path.is_file():
            continue
        for index, code in enumerate(extract_mermaid(path.read_text(encoding="utf-8")), 1):
            blocks.append((name, index, code))

    with tempfile.TemporaryDirectory(prefix="dv-mmdc-") as tmp:
        workdir = Path(tmp)
        for file_index, (name, index, code) in enumerate(blocks, 1):
            src = workdir / f"block-{file_index}.mmd"
            out = workdir / f"out-{file_index}.svg"
            src.write_text(code, encoding="utf-8")
            try:
                proc = subprocess.run(  # noqa: S603
                    [mmdc, "-i", str(src), "-o", str(out)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=MMDC_TIMEOUT_S,
                    cwd=workdir,
                )
            except subprocess.TimeoutExpired:
                failures.append(f"{name}: block #{index}: mmdc timed out after {MMDC_TIMEOUT_S}s")
                continue
            if proc.returncode != 0:
                combined = (proc.stderr + "\n" + proc.stdout).splitlines()
                excerpt = "\n".join(line for line in combined if line.strip())[-1000:]
                failures.append(f"{name}: block #{index}: mmdc exited {proc.returncode}\n{excerpt}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", default="/workspace")
    parser.add_argument("--no-mermaid", action="store_true")
    args = parser.parse_args(argv)
    failures = validate_docs(Path(args.root), validate_mermaid=not args.no_mermaid)
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1
    checked = "pinned files, relative links"
    if not args.no_mermaid:
        root = Path(args.root)
        blocks = sum(
            len(extract_mermaid((root / name).read_text(encoding="utf-8")))
            for name in PINNED_DOCS
            if (root / name).is_file()
        )
        checked += f", mermaid render ({blocks} block(s))"
    print(f"PASS docs-validation: {checked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
