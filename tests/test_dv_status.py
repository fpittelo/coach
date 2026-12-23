"""Tests for Deep Validation ref/SHA resolution and status aggregation (#137 AC1/AC2)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "dv_status.py"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "ci" / "dv"

MAIN_SHA = "1111111111111111111111111111111111111111"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dv_status", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_fixture(name: str) -> dict[str, object]:
    data = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _git(repo: Path, *args: str) -> str:
    git_bin = os.environ.get("GIT_BIN") or "git"
    result = subprocess.run(  # noqa: S603
        [git_bin, "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "base commit")
    main_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "release 1.0.0")
    _git(repo, "checkout", "-b", "feature")
    (repo / "file.txt").write_text("feature\n", encoding="utf-8")
    _git(repo, "commit", "-am", "feature commit")
    feature_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "-a", "v2.0.0", "-m", "release 2.0.0")
    return repo, main_sha, feature_sha


def test_is_allowed_ref_accepts_only_main_and_v_tags() -> None:
    module = _load_script()
    assert module.is_allowed_ref("refs/heads/main") is True
    assert module.is_allowed_ref("refs/tags/v1.2.3") is True
    assert module.is_allowed_ref("refs/heads/feature") is False
    assert module.is_allowed_ref("refs/tags/release-1") is False
    assert module.is_allowed_ref("refs/tags/foo") is False
    assert module.is_allowed_ref("refs/pull/12/merge") is False
    assert module.is_allowed_ref("refs/heads/main2") is False


def test_resolve_ref_peels_annotated_tag_and_requires_main_membership(tmp_path: Path) -> None:
    module = _load_script()
    repo, main_sha, feature_sha = _make_repo(tmp_path)
    tag_object = _git(repo, "rev-parse", "refs/tags/v1.0.0")
    assert tag_object != main_sha

    assert module.resolve_ref(repo, "refs/tags/v1.0.0") == main_sha
    assert module.resolve_ref(repo, "refs/tags/v1.0.0") != tag_object
    assert module.resolve_ref(repo, "refs/heads/main") == main_sha
    assert feature_sha != main_sha

    with pytest.raises(ValueError):
        module.resolve_ref(repo, "refs/tags/v2.0.0")
    with pytest.raises(ValueError):
        module.resolve_ref(repo, "refs/heads/feature")
    with pytest.raises(ValueError):
        module.resolve_ref(repo, "refs/tags/not-a-version")


@pytest.mark.parametrize("fixture", ["all_success.json"])
def test_aggregate_success_fixture(fixture: str) -> None:
    module = _load_script()
    assert module.aggregate_verdict(_load_fixture(fixture)) == "success"


@pytest.mark.parametrize(
    "fixture",
    [
        "skipped_dv_job.json",
        "cancelled_dv_job.json",
        "unknown_dv_job.json",
        "malformed_missing_job.json",
        "sha_mismatch.json",
        "skipped_before_sha.json",
        "cancelled_before_sha.json",
        "failed_before_sha.json",
    ],
)
def test_aggregate_fail_closed_fixtures(fixture: str) -> None:
    module = _load_script()
    assert module.aggregate_verdict(_load_fixture(fixture)) == "failure"


@pytest.mark.parametrize("malformed", [[], None, "success", {"preflight": None}])
def test_aggregate_rejects_malformed_evidence(malformed: object) -> None:
    module = _load_script()
    assert module.aggregate_verdict(malformed) == "failure"


def test_aggregate_requires_exact_success_results_and_matching_sha() -> None:
    module = _load_script()
    needs = {
        "preflight": {"result": "success", "outputs": {"sha": MAIN_SHA}},
        "docs-validation": {"result": "success", "outputs": {"validated_sha": MAIN_SHA}},
    }
    assert module.aggregate_verdict(needs) == "success"
    needs["docs-validation"]["result"] = "neutral"
    assert module.aggregate_verdict(needs) == "failure"


def test_aggregate_cli_reads_needs_json_env() -> None:
    env = dict(os.environ)
    env["NEEDS_JSON"] = json.dumps(_load_fixture("all_success.json"))
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT_PATH), "aggregate"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "success"


def test_resolve_ref_cli_rejects_disallowed_ref(tmp_path: Path) -> None:
    repo, _main_sha, _feature_sha = _make_repo(tmp_path)
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(SCRIPT_PATH),
            "resolve-ref",
            "--git-dir",
            str(repo),
            "--ref",
            "refs/heads/feature",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
