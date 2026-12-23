"""Fixture tests for the report-only DoD closeout verifier (#137 AC4/AC5/AC7)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "dod_closeout.py"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "ci" / "closeout"
SHA = "1111111111111111111111111111111111111111"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dod_closeout", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_fixture(name: str) -> dict[str, Any]:
    path = FIXTURE_DIR / (name if name.endswith(".json") else f"{name}.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    parent = data.pop("extends", None)
    if isinstance(parent, str):
        data = _deep_merge(load_fixture(parent), data)
    return data


class FakeApi:
    def __init__(self, module: ModuleType, state: dict[str, Any]) -> None:
        self.module = module
        self.state = state
        self.failures = set(state.get("failures", []))
        self.writes: list[tuple[str, int, str]] = []

    def _maybe_fail(self, name: str) -> None:
        if name in self.failures:
            raise self.module.ApiError(f"simulated failure: {name}")

    def get_commit(self, sha: str) -> dict[str, Any]:
        self._maybe_fail("get_commit")
        commit = dict(self.state["commit"])
        commit.setdefault("sha", sha)
        return commit

    def get_commit_pulls(self, sha: str) -> list[dict[str, Any]]:
        self._maybe_fail("get_commit_pulls")
        return list(self.state["commit_pulls"])

    def get_pull(self, number: int) -> dict[str, Any]:
        self._maybe_fail("get_pull")
        return dict(self.state["pulls"][str(number)])

    def get_workflow_runs(self, workflow: str, head_sha: str) -> list[dict[str, Any]]:
        self._maybe_fail("get_workflow_runs")
        runs = self.state["workflow_runs"].get(workflow, [])
        return [dict(run) for run in runs if run.get("head_sha") == head_sha]

    def get_run_jobs(self, run_id: int) -> list[dict[str, Any]]:
        self._maybe_fail("get_run_jobs")
        return [dict(job) for job in self.state["jobs"].get(str(run_id), [])]

    def get_commit_statuses(self, sha: str) -> list[dict[str, Any]]:
        self._maybe_fail("get_commit_statuses")
        return [dict(status) for status in self.state["statuses"]]

    def get_reviews(self, pr_number: int) -> list[dict[str, Any]]:
        self._maybe_fail("get_reviews")
        return [dict(review) for review in self.state["reviews"].get(str(pr_number), [])]

    def get_closing_issues(self, pr_number: int, owner: str, name: str) -> dict[str, Any]:
        self._maybe_fail("get_closing_issues")
        refs = self.state["closing_issues"].get(str(pr_number), {})
        return dict(refs) if isinstance(refs, dict) else {}

    def list_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        self._maybe_fail("list_issue_comments")
        return [dict(comment) for comment in self.state["comments"]]

    def get_main_sha(self) -> str:
        self._maybe_fail("get_main_sha")
        return str(self.state["main_sha"])

    def create_comment(self, issue_number: int, body: str) -> None:
        self._maybe_fail("create_comment")
        self.writes.append(("POST", issue_number, body))

    def update_comment(self, comment_id: int, body: str) -> None:
        self._maybe_fail("update_comment")
        self.writes.append(("PATCH", comment_id, body))


def _config(module: ModuleType, state: dict[str, Any]) -> Any:
    return module.CloseoutConfig(
        owner=state["repo"]["owner"],
        name=state["repo"]["name"],
        sha=state["sha"],
        event_name=state["event_name"],
        ref=state["ref"],
        commits_json=json.dumps(state["commits"]),
        run_id=int(state["run_id"]),
        poll_interval=0.0,
        max_polls=1,
    )


def run_case(name: str) -> tuple[Any, FakeApi, ModuleType]:
    module = _load_script()
    state = load_fixture(name)
    api = FakeApi(module, state)
    verdict = module.report(api, _config(module, state))
    return verdict, api, module


def test_all_green_posts_sanitized_comment() -> None:
    verdict, api, module = run_case("green_full")
    assert verdict is not None
    assert verdict.all_green is True
    assert (verdict.squash, verdict.ci, verdict.dv, verdict.review, verdict.linkage) == (
        "green",
        "green",
        "green",
        "green",
        "green",
    )
    assert len(api.writes) == 1
    method, issue, body = api.writes[0]
    assert (method, issue) == ("POST", 42)
    assert body.startswith(module.MARKER + "\n")
    assert f"sha={SHA}" in body
    assert "pr=12" in body and "issue=42" in body and "run=777" in body
    assert "verdict=green" in body
    assert "squash=green ci=green deep-validation=green review=green linkage=green" in body
    for untrusted in (
        "sensitive commit",
        "sensitive PR",
        "sensitive review",
        "http",
        "APPROVED",
        "main",
    ):
        assert untrusted not in body


def test_all_green_updates_existing_bot_marker() -> None:
    verdict, api, module = run_case("update_existing_green")
    assert verdict is not None and verdict.all_green is True
    assert len(api.writes) == 1
    method, comment_id, body = api.writes[0]
    assert (method, comment_id) == ("PATCH", 800)
    assert body.startswith(module.MARKER + "\n")
    assert "verdict=green" in body


def test_marker_spoofing_is_not_patched_and_creates_new_comment() -> None:
    verdict, api, module = run_case("marker_spoofing")
    assert verdict is not None
    assert len(api.writes) == 1
    method, issue, body = api.writes[0]
    assert (method, issue) == ("POST", 42)
    assert 801 not in {comment_id for _, comment_id, _ in api.writes}
    assert "attacker" not in body
    assert "spoofed bot identity" not in body


def test_duplicate_markers_mean_no_write() -> None:
    _verdict, api, _module = run_case("marker_duplicates")
    assert api.writes == []


def test_marker_read_failure_means_no_write() -> None:
    verdict, api, _module = run_case("marker_read_failure")
    assert verdict is not None
    assert api.writes == []


def test_latest_status_selected_by_greatest_numeric_id() -> None:
    verdict, api, _module = run_case("stale_status_greatest_id")
    assert verdict is not None
    assert verdict.dv == "pending"
    assert verdict.all_green is False
    assert len(api.writes) == 1
    assert "deep-validation=pending" in api.writes[0][2]


@pytest.mark.parametrize(
    "fixture",
    [
        "stale_status_older_run",
        "same_run_id_new_attempt",
        "dv_missing_run",
        "malformed_evidence",
    ],
)
def test_stale_or_malformed_dv_evidence_is_never_green(fixture: str) -> None:
    verdict, _api, _module = run_case(fixture)
    assert verdict is not None
    assert verdict.dv != "green"
    assert verdict.all_green is False


def test_same_run_id_new_attempt_green_is_bound() -> None:
    verdict, _api, _module = run_case("same_run_id_new_attempt_green")
    assert verdict is not None
    assert verdict.dv == "green"
    assert verdict.all_green is True


def test_dv_pending_absent_is_pending() -> None:
    verdict, api, _module = run_case("dv_pending_absent")
    assert verdict is not None
    assert verdict.dv == "pending"
    assert verdict.all_green is False
    assert len(api.writes) == 1
    assert "deep-validation=pending" in api.writes[0][2]


def test_dv_explicit_failure_is_red() -> None:
    verdict, api, _module = run_case("dv_red")
    assert verdict is not None
    assert verdict.dv == "red"
    assert verdict.all_green is False
    assert "deep-validation=red" in api.writes[0][2]


@pytest.mark.parametrize(
    "fixture",
    [
        "old_head_approval",
        "later_changes_requested",
        "later_dismissed",
        "approver_identity_mismatch",
    ],
)
def test_review_must_be_current_head_formal_approval(fixture: str) -> None:
    verdict, _api, _module = run_case(fixture)
    assert verdict is not None
    assert verdict.review == "red"
    assert verdict.all_green is False


@pytest.mark.parametrize(
    "fixture",
    [
        "ambiguous_linkage",
        "cross_repo_owner_linkage",
        "cross_repo_name_linkage",
        "malformed_linkage",
    ],
)
def test_non_unique_or_cross_repo_linkage_produces_no_comment(fixture: str) -> None:
    verdict, api, _module = run_case(fixture)
    assert verdict is not None
    assert verdict.linkage != "green"
    assert api.writes == []


def test_squash_requires_exactly_one_pushed_commit() -> None:
    verdict, api, _module = run_case("squash_multiple_commits")
    assert verdict is not None
    assert verdict.squash == "red"
    assert verdict.all_green is False
    assert len(api.writes) == 1


def test_dispatch_without_commit_evidence_is_unknown_and_no_write() -> None:
    verdict, api, _module = run_case("dispatch_squash_unknown")
    assert verdict is not None
    assert verdict.squash == "unknown"
    assert verdict.all_green is False
    assert api.writes == []


def test_dispatch_does_not_degrade_existing_green_signal() -> None:
    verdict, api, _module = run_case("dispatch_preserves_green")
    assert verdict is not None
    assert verdict.all_green is False
    assert api.writes == []


def test_non_main_dispatch_never_writes_or_overwrites() -> None:
    verdict, api, _module = run_case("non_main_dispatch")
    assert verdict is None
    assert api.writes == []


def test_stale_replay_does_not_write_after_main_moved() -> None:
    verdict, api, _module = run_case("stale_replay")
    assert verdict is not None
    assert api.writes == []


def test_ci_fact_binds_actual_ci_workflow_job() -> None:
    verdict, _api, _module = run_case("ci_unrelated_same_name")
    assert verdict is not None
    assert verdict.ci != "green"
    assert verdict.all_green is False


def test_ci_failed_job_is_red() -> None:
    verdict, _api, _module = run_case("ci_red")
    assert verdict is not None
    assert verdict.ci == "red"
    assert verdict.all_green is False


@pytest.mark.parametrize(
    "fixture",
    [
        "ci_null_conclusion",
        "ci_missing_conclusion",
        "ci_malformed_conclusion",
    ],
)
def test_ci_missing_or_malformed_run_conclusion_is_unknown(fixture: str) -> None:
    verdict, api, _module = run_case(fixture)
    assert verdict is not None
    assert verdict.ci == "unknown"
    assert verdict.all_green is False
    assert len(api.writes) == 1
    body = api.writes[0][2]
    assert "ci=unknown" in body
    assert "verdict=green" not in body


def test_ci_missing_job_conclusion_is_unknown() -> None:
    verdict, api, _module = run_case("ci_missing_job_conclusion")
    assert verdict is not None
    assert verdict.ci == "unknown"
    assert verdict.all_green is False
    assert len(api.writes) == 1
    assert "ci=unknown" in api.writes[0][2]
    assert "verdict=green" not in api.writes[0][2]


def test_api_failure_marks_unknown_and_remains_report_only() -> None:
    verdict, api, _module = run_case("api_failure")
    assert verdict is not None
    assert verdict.review == "unknown"
    assert verdict.all_green is False
    assert len(api.writes) == 1
    body = api.writes[0][2]
    assert "review=unknown" in body
    assert "simulated failure" not in body


def test_api_failure_on_squash_resolution_means_no_write() -> None:
    verdict, api, _module = run_case("api_failure_squash")
    assert verdict is None
    assert api.writes == []
