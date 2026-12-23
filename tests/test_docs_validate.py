"""Tests for the Coach pinned-docs validator (#137 AC3)."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "docs_validate.py"

PINNED_DOCS = (
    "README.md",
    "docs/user_guide.md",
    "docs/adr/0001-local-docker-only-deployment-on-vidar.md",
    "docs/architecture/arc42/09-architecture-decisions.md",
    "docs/architecture/arc42/03-cross-cutting-and-security.md",
)


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docs_validate", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_docs(root: Path, *, readme: str = "# Readme\n") -> None:
    for name in PINNED_DOCS:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(readme if name == "README.md" else "# Doc\n", encoding="utf-8")


def _stub_mmdc(directory: Path, *, exit_code: int) -> Path:
    stub = directory / "mmdc-stub"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('-o') + 1]\n"
        "Path(out).write_text('<svg/>', encoding='utf-8')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return stub


def test_pinned_docs_contract_matches_coach_issue() -> None:
    module = _load_script()
    assert tuple(module.PINNED_DOCS) == PINNED_DOCS
    assert "docs/architecture.md" not in module.PINNED_DOCS


def test_valid_pinned_doc_tree_passes(tmp_path: Path) -> None:
    module = _load_script()
    _make_docs(tmp_path)
    assert module.validate_docs(tmp_path, validate_mermaid=False) == []


def test_missing_and_renamed_pinned_files_fail(tmp_path: Path) -> None:
    module = _load_script()
    _make_docs(tmp_path)
    original = tmp_path / "docs/architecture/arc42/03-cross-cutting-and-security.md"
    renamed = tmp_path / "docs/architecture/arc42/03-renamed.md"
    original.rename(renamed)
    failures = module.validate_docs(tmp_path, validate_mermaid=False)
    assert any("03-cross-cutting-and-security.md" in failure for failure in failures)

    (tmp_path / "README.md").unlink()
    failures = module.validate_docs(tmp_path, validate_mermaid=False)
    assert any("README.md" in failure for failure in failures)


def test_relative_link_validation(tmp_path: Path) -> None:
    module = _load_script()
    _make_docs(tmp_path, readme="# Readme\n[x](docs/missing.md)\n[y](https://example.com)\n")
    failures = module.validate_docs(tmp_path, validate_mermaid=False)
    assert any("broken relative link" in failure for failure in failures)


def test_extract_mermaid_tracks_fences() -> None:
    module = _load_script()
    text = (
        "# Doc\n"
        "```mermaid\n"
        "graph LR; A-->B\n"
        "```\n"
        "````text\n"
        "```mermaid\n"
        "nested ignored\n"
        "```\n"
        "````\n"
        "```mermaid\n"
        "graph TD; C-->D\n"
        "```\n"
    )
    blocks = module.extract_mermaid(text)
    assert len(blocks) == 2
    assert "A-->B" in blocks[0]
    assert "C-->D" in blocks[1]


def test_mermaid_validation_uses_mmdc_and_fails_closed(tmp_path: Path) -> None:
    module = _load_script()
    docs_root = tmp_path / "workspace"
    docs_root.mkdir()
    _make_docs(docs_root, readme="# Readme\n```mermaid\ngraph LR; A-->B\n```\n")

    ok_stub = _stub_mmdc(tmp_path, exit_code=0)
    assert module.validate_docs(docs_root, mmdc_bin=str(ok_stub), validate_mermaid=True) == []

    fail_dir = tmp_path / "failing"
    fail_dir.mkdir()
    bad_stub = _stub_mmdc(fail_dir, exit_code=1)
    failures = module.validate_docs(docs_root, mmdc_bin=str(bad_stub), validate_mermaid=True)
    assert any("mmdc exited" in failure for failure in failures)

    missing_failures = module.validate_docs(
        docs_root, mmdc_bin=str(tmp_path / "missing-mmdc"), validate_mermaid=True
    )
    assert any("mmdc not found" in failure for failure in missing_failures)


def test_real_repository_pinned_docs_links_valid() -> None:
    module = _load_script()
    assert module.validate_docs(REPO_ROOT, validate_mermaid=False) == []
