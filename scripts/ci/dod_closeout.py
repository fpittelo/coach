"""Report-only DoD closeout verifier for Coach (#137).

Verifies the five machine-derivable DoD facts on the exact trunk SHA and
upserts one sanitized signal comment on the uniquely linked issue. The only
state-mutating calls are issue-comment POST/PATCH; the workflow is report-only
and always exits 0.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

MARKER = "<!-- dod-closeout:signal:v1 -->"
DV_CONTEXT = "deep-validation"
DV_WORKFLOW = "deep-validation.yml"
CI_WORKFLOW = "ci.yaml"
DV_RUN_PATH = ".github/workflows/deep-validation.yml"
CI_RUN_PATH = ".github/workflows/ci.yaml"
CI_JOB_NAME = "Test & Lint"
BOT_LOGIN = "github-actions[bot]"
BOT_ID = 41898282
APPROVER_LOGIN = "devfpittelo"
APPROVER_ID = 327061373
ALLOWED_STATES = ("green", "red", "pending", "unknown")
FACT_LABELS = ("squash", "ci", "deep-validation", "review", "linkage")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DV_TARGET_SUFFIX = r"^(\d+)/attempts/(\d+)$"
FORMAL_REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
NON_COMPLETED_JOB_STATES = ("queued", "in_progress", "waiting", "pending", "requested")

GRAPHQL_CLOSING_ISSUES = (
    "query($owner:String!,$name:String!,$pr:Int!){"
    "repository(owner:$owner,name:$name){pullRequest(number:$pr){"
    "closingIssuesReferences(first:2){"
    "totalCount nodes{number repository{name owner{login}}}}}}}"
)


class ApiError(Exception):
    """Raised when a GitHub API read or write fails or returns malformed data."""


@dataclass(frozen=True)
class CloseoutConfig:
    owner: str
    name: str
    sha: str
    event_name: str
    ref: str
    commits_json: str | None
    run_id: int
    poll_interval: float = 0.0
    max_polls: int = 1


@dataclass(frozen=True)
class Verdict:
    squash: str
    ci: str
    dv: str
    review: str
    linkage: str
    pr_number: int | None = None
    issue_number: int | None = None

    @property
    def all_green(self) -> bool:
        return all(
            state == "green" for state in (self.squash, self.ci, self.dv, self.review, self.linkage)
        )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and SHA_RE.fullmatch(value) is not None


def parse_commit_ids(commits_json: str | None) -> list[str] | None:
    if commits_json is None:
        return None
    try:
        data = json.loads(commits_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    ids: list[str] = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return None
        ids.append(item["id"])
    return ids


def _parse_dv_target_url(url: object, owner: str, name: str) -> tuple[int, int] | None:
    if not isinstance(url, str):
        return None
    prefix = f"https://github.com/{owner}/{name}/actions/runs/"
    if not url.startswith(prefix):
        return None
    match = re.fullmatch(DV_TARGET_SUFFIX, url[len(prefix) :])
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _select_latest_run(runs: object, sha: str, expected_path: str) -> dict[str, Any] | str:
    """Return the latest matching run, ``"none"``, or ``"malformed"``."""
    if not isinstance(runs, list):
        return "malformed"
    valid: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict):
            return "malformed"
        if run.get("head_sha") != sha:
            continue
        path = run.get("path")
        if path is not None and path != expected_path:
            continue
        if not (
            _is_int(run.get("id"))
            and _is_int(run.get("run_number"))
            and _is_int(run.get("run_attempt"))
        ):
            return "malformed"
        valid.append(run)
    if not valid:
        return "none"
    return max(valid, key=lambda r: (r["run_number"], r["run_attempt"], r["id"]))


def _resolve_pr_and_squash(api: Any, cfg: CloseoutConfig) -> tuple[str, dict[str, Any] | None]:
    try:
        commit = api.get_commit(cfg.sha)
    except ApiError:
        return "unknown", None
    if not isinstance(commit, dict) or commit.get("sha") != cfg.sha:
        return "unknown", None
    parents = commit.get("parents")
    if not isinstance(parents, list):
        return "unknown", None

    try:
        pulls = api.get_commit_pulls(cfg.sha)
    except ApiError:
        return "unknown", None
    if not isinstance(pulls, list):
        return "unknown", None
    if len(pulls) != 1:
        return ("red" if len(pulls) > 1 else "unknown"), None
    pull_entry = pulls[0]
    if not isinstance(pull_entry, dict) or not _is_int(pull_entry.get("number")):
        return "unknown", None
    pr_number = pull_entry["number"]
    if pr_number <= 0:
        return "unknown", None
    try:
        pr = api.get_pull(pr_number)
    except ApiError:
        return "unknown", None
    if not isinstance(pr, dict) or pr.get("number") != pr_number:
        return "unknown", None

    head = pr.get("head")
    base = pr.get("base")
    user = pr.get("user")
    if (
        not isinstance(head, dict)
        or not _is_sha(head.get("sha"))
        or not isinstance(base, dict)
        or not isinstance(base.get("ref"), str)
        or not isinstance(pr.get("merge_commit_sha"), str)
        or not isinstance(pr.get("merged"), bool)
        or not isinstance(user, dict)
        or not isinstance(user.get("login"), str)
        or not _is_int(user.get("id"))
        or (pr.get("merged_at") is not None and not isinstance(pr.get("merged_at"), str))
    ):
        return "unknown", None

    if cfg.event_name != "push":
        return "unknown", pr

    commits = parse_commit_ids(cfg.commits_json)
    if commits is None:
        return "unknown", pr
    reasons: list[str] = []
    if len(parents) != 1:
        reasons.append("parents")
    if len(commits) != 1:
        reasons.append("pushed commits")
    elif commits[0] != cfg.sha:
        reasons.append("pushed commit sha")
    if not pr["merged"] or not pr.get("merged_at"):
        reasons.append("not merged")
    if base["ref"] != "main":
        reasons.append("base")
    if pr["merge_commit_sha"] != cfg.sha:
        reasons.append("merge sha")
    return ("green" if not reasons else "red"), pr


def fact_ci(api: Any, cfg: CloseoutConfig) -> str:
    try:
        runs = api.get_workflow_runs(CI_WORKFLOW, cfg.sha)
    except ApiError:
        return "unknown"
    selected = _select_latest_run(runs, cfg.sha, CI_RUN_PATH)
    if selected == "malformed":
        return "unknown"
    if selected == "none":
        return "pending"
    if not isinstance(selected, dict):
        return "unknown"
    run_status = selected.get("status")
    if not isinstance(run_status, str):
        return "unknown"
    if run_status != "completed":
        return "pending"
    run_id = selected["id"]
    try:
        jobs = api.get_run_jobs(run_id)
    except ApiError:
        return "unknown"
    if not isinstance(jobs, list):
        return "unknown"
    matching: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            return "unknown"
        if job.get("name") != CI_JOB_NAME:
            continue
        if job.get("run_id") is not None and job.get("run_id") != run_id:
            continue
        if job.get("head_sha") is not None and job.get("head_sha") != cfg.sha:
            continue
        if job.get("run_attempt") is not None and job.get("run_attempt") != selected["run_attempt"]:
            continue
        if job.get("id") is not None and not _is_int(job.get("id")):
            return "unknown"
        matching.append(job)
    if not matching:
        return "unknown"
    job = max(matching, key=lambda j: j["id"] if _is_int(j.get("id")) else 0)
    job_status = job.get("status")
    if not isinstance(job_status, str):
        return "unknown"
    if job_status != "completed":
        return "pending" if job_status in NON_COMPLETED_JOB_STATES else "unknown"
    conclusion = job.get("conclusion")
    if conclusion == "success":
        run_conclusion = selected.get("conclusion")
        if run_conclusion is None or run_conclusion == "success":
            return "green"
        if isinstance(run_conclusion, str):
            return "red"
        return "unknown"
    if isinstance(conclusion, str):
        return "red"
    return "unknown"


def fact_dv(api: Any, cfg: CloseoutConfig) -> str:
    try:
        statuses = api.get_commit_statuses(cfg.sha)
    except ApiError:
        return "unknown"
    if not isinstance(statuses, list):
        return "unknown"
    candidates: list[dict[str, Any]] = []
    for status in statuses:
        if not isinstance(status, dict):
            return "unknown"
        if status.get("context") != DV_CONTEXT:
            continue
        if not _is_int(status.get("id")):
            return "unknown"
        candidates.append(status)
    if not candidates:
        return "pending"
    latest = max(candidates, key=lambda s: s["id"])
    state = latest.get("state")
    if state == "pending":
        return "pending"
    if state in ("failure", "error"):
        return "red"
    if state != "success":
        return "unknown"
    parsed = _parse_dv_target_url(latest.get("target_url"), cfg.owner, cfg.name)
    if parsed is None:
        return "unknown"
    run_id, attempt = parsed
    try:
        runs = api.get_workflow_runs(DV_WORKFLOW, cfg.sha)
    except ApiError:
        return "unknown"
    selected = _select_latest_run(runs, cfg.sha, DV_RUN_PATH)
    if selected == "malformed" or selected == "none":
        return "unknown"
    if not isinstance(selected, dict):
        return "unknown"
    if selected["id"] != run_id or selected["run_attempt"] != attempt:
        return "unknown"
    run_status = selected.get("status")
    if not isinstance(run_status, str):
        return "unknown"
    if run_status != "completed":
        return "pending" if run_status in NON_COMPLETED_JOB_STATES else "unknown"
    conclusion = selected.get("conclusion")
    if conclusion == "success":
        return "green"
    if isinstance(conclusion, str):
        return "red"
    return "unknown"


def fact_review(api: Any, pr: dict[str, Any], pr_number: int) -> str:
    head = pr.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not _is_sha(head_sha):
        return "unknown"
    user = pr.get("user")
    if not isinstance(user, dict):
        return "unknown"
    author_id = user.get("id")
    author_login = user.get("login")
    if not _is_int(author_id) or not isinstance(author_login, str):
        return "unknown"
    if author_id == APPROVER_ID or author_login == APPROVER_LOGIN:
        return "red"
    try:
        reviews = api.get_reviews(pr_number)
    except ApiError:
        return "unknown"
    if not isinstance(reviews, list):
        return "unknown"
    formal: list[dict[str, Any]] = []
    for review in reviews:
        if not isinstance(review, dict):
            return "unknown"
        state = review.get("state")
        if state not in FORMAL_REVIEW_STATES:
            continue
        review_user = review.get("user")
        submitted_at = review.get("submitted_at")
        review_id = review.get("id")
        if (
            not _is_int(review_id)
            or not isinstance(review_user, dict)
            or not isinstance(review_user.get("login"), str)
            or not _is_int(review_user.get("id"))
            or not isinstance(submitted_at, str)
        ):
            return "unknown"
        formal.append(
            {
                "id": review_id,
                "login": review_user["login"],
                "user_id": review_user["id"],
                "state": state,
                "commit_id": review.get("commit_id"),
                "submitted_at": submitted_at,
            }
        )
    if not formal:
        return "red"
    latest = max(formal, key=lambda r: (r["submitted_at"], r["id"]))
    if latest["login"] != APPROVER_LOGIN or latest["user_id"] != APPROVER_ID:
        return "red"
    if latest["state"] != "APPROVED":
        return "red"
    if latest["commit_id"] != head_sha:
        return "red"
    return "green"


def fact_linkage(api: Any, pr_number: int, cfg: CloseoutConfig) -> tuple[str, int | None]:
    try:
        refs = api.get_closing_issues(pr_number, cfg.owner, cfg.name)
    except ApiError:
        return "unknown", None
    if not isinstance(refs, dict):
        return "unknown", None
    total = refs.get("totalCount")
    nodes = refs.get("nodes")
    if not _is_int(total) or total != 1 or not isinstance(nodes, list) or len(nodes) != 1:
        return "unknown", None
    node = nodes[0]
    if not isinstance(node, dict):
        return "unknown", None
    number = node.get("number")
    repository = node.get("repository")
    if not _is_int(number) or number <= 0 or not isinstance(repository, dict):
        return "unknown", None
    owner_obj = repository.get("owner")
    owner_login = owner_obj.get("login") if isinstance(owner_obj, dict) else None
    if repository.get("name") != cfg.name or owner_login != cfg.owner:
        return "unknown", None
    return "green", number


def build_comment_body(
    sha: str,
    pr_number: int,
    issue_number: int,
    run_id: int,
    facts: dict[str, str],
) -> str:
    if not _is_sha(sha):
        raise ValueError("invalid SHA")
    if not (_is_int(pr_number) and pr_number > 0):
        raise ValueError("invalid PR number")
    if not (_is_int(issue_number) and issue_number > 0):
        raise ValueError("invalid issue number")
    if not (_is_int(run_id) and run_id > 0):
        raise ValueError("invalid run id")
    for label in FACT_LABELS:
        if facts.get(label) not in ALLOWED_STATES:
            raise ValueError(f"invalid fact state for {label}")
    all_green = all(facts[label] == "green" for label in FACT_LABELS)
    overall = "green" if all_green else "exception"
    segments = " ".join(f"{label}={facts[label]}" for label in FACT_LABELS)
    return (
        f"{MARKER}\n"
        f"DoD closeout signal verdict={overall} sha={sha} pr={pr_number} "
        f"issue={issue_number} run={run_id}\n"
        f"facts {segments}\n"
    )


def is_bot_owned(comment: dict[str, Any]) -> bool:
    user = comment.get("user")
    if not isinstance(user, dict):
        return False
    return user.get("login") == BOT_LOGIN and user.get("id") == BOT_ID


def has_exact_leading_marker(body: object) -> bool:
    if not isinstance(body, str):
        return False
    return body.split("\n", 1)[0] == MARKER


def existing_signal_is_green_for_sha(body: str, sha: str) -> bool:
    for line in body.splitlines():
        if line.startswith("DoD closeout signal "):
            tokens = line.split()
            return "verdict=green" in tokens and f"sha={sha}" in tokens
    return False


def report(api: Any, cfg: CloseoutConfig) -> Verdict | None:
    """Verify the five facts and upsert the signal comment when safe."""
    if cfg.ref != "refs/heads/main" or cfg.event_name not in ("push", "workflow_dispatch"):
        return None
    if not _is_sha(cfg.sha):
        return None

    squash_state, pr = _resolve_pr_and_squash(api, cfg)
    if pr is None:
        return None
    pr_number = pr.get("number")
    if not _is_int(pr_number) or pr_number <= 0:
        return None

    review_state = fact_review(api, pr, pr_number)
    linkage_state, issue_number = fact_linkage(api, pr_number, cfg)
    ci_state = fact_ci(api, cfg)
    dv_state = fact_dv(api, cfg)

    static_green = squash_state == "green" and review_state == "green" and linkage_state == "green"
    if static_green and cfg.event_name == "push" and cfg.max_polls > 1:
        polls = 1
        while polls < cfg.max_polls:
            if ci_state == "green" and dv_state == "green":
                break
            if ci_state in ("red", "unknown") or dv_state in ("red", "unknown"):
                break
            if ci_state != "pending" and dv_state != "pending":
                break
            if cfg.poll_interval > 0:
                time.sleep(cfg.poll_interval)
            ci_state = fact_ci(api, cfg)
            dv_state = fact_dv(api, cfg)
            polls += 1

    facts = {
        "squash": squash_state,
        "ci": ci_state,
        "deep-validation": dv_state,
        "review": review_state,
        "linkage": linkage_state,
    }
    all_green = all(facts[label] == "green" for label in FACT_LABELS)
    verdict = Verdict(
        squash=squash_state,
        ci=ci_state,
        dv=dv_state,
        review=review_state,
        linkage=linkage_state,
        pr_number=pr_number,
        issue_number=issue_number if linkage_state == "green" else None,
    )
    if linkage_state != "green" or issue_number is None:
        return verdict
    if cfg.event_name == "workflow_dispatch" and not all_green:
        return verdict

    body = build_comment_body(cfg.sha, pr_number, issue_number, cfg.run_id, facts)
    try:
        comments = api.list_issue_comments(issue_number)
    except ApiError:
        return verdict
    if not isinstance(comments, list):
        return verdict
    matches: list[tuple[int, str]] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        if not is_bot_owned(comment):
            continue
        comment_body = comment.get("body")
        if not has_exact_leading_marker(comment_body):
            continue
        comment_id = comment.get("id")
        if not _is_int(comment_id):
            return verdict
        matches.append((comment_id, str(comment_body)))
    if len(matches) > 1:
        return verdict

    try:
        main_sha = api.get_main_sha()
    except ApiError:
        return verdict
    if main_sha != cfg.sha:
        return verdict

    if len(matches) == 1:
        comment_id, existing_body = matches[0]
        if (
            cfg.event_name == "workflow_dispatch"
            and existing_signal_is_green_for_sha(existing_body, cfg.sha)
            and not all_green
        ):
            return verdict
        api.update_comment(comment_id, body)
    else:
        api.create_comment(issue_number, body)
    return verdict


def _gh_bin() -> str:
    return os.environ.get("CI_GH_BIN") or shutil.which("gh") or "gh"


def _run_gh(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        [_gh_bin(), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ApiError("gh api call failed")
    return result.stdout


def _parse_json_stream(text: str) -> list[Any]:
    decoder = json.JSONDecoder()
    documents: list[Any] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index] in " \t\r\n":
            index += 1
        if index >= length:
            break
        try:
            document, index = decoder.raw_decode(text, index)
        except ValueError as exc:
            raise ApiError("invalid JSON response") from exc
        documents.append(document)
    return documents


def _flatten(documents: list[Any], key: str | None = None) -> list[Any]:
    items: list[Any] = []
    for document in documents:
        if isinstance(document, list):
            items.extend(document)
        elif isinstance(document, dict) and key is not None:
            page_items = document.get(key)
            if isinstance(page_items, list):
                items.extend(page_items)
    return items


class GhApi:
    """Thin ``gh api`` adapter used in CI (no writes outside comment endpoints)."""

    def __init__(self, repo: str) -> None:
        self.owner, self.name = repo.split("/", 1)

    def _repo(self, suffix: str) -> str:
        return f"repos/{self.owner}/{self.name}/{suffix}"

    def _get_json(self, endpoint: str) -> Any:
        try:
            return json.loads(_run_gh("api", endpoint))
        except ValueError as exc:
            raise ApiError("invalid JSON response") from exc

    def _get_paginated(self, endpoint: str, key: str | None = None) -> list[Any]:
        text = _run_gh("api", "--paginate", endpoint)
        return _flatten(_parse_json_stream(text), key)

    def get_commit(self, sha: str) -> dict[str, Any]:
        data = self._get_json(self._repo(f"commits/{sha}"))
        if not isinstance(data, dict):
            raise ApiError("malformed commit response")
        return data

    def get_commit_pulls(self, sha: str) -> list[dict[str, Any]]:
        return self._get_paginated(self._repo(f"commits/{sha}/pulls?per_page=100"))

    def get_pull(self, number: int) -> dict[str, Any]:
        data = self._get_json(self._repo(f"pulls/{number}"))
        if not isinstance(data, dict):
            raise ApiError("malformed pull response")
        return data

    def get_workflow_runs(self, workflow: str, head_sha: str) -> list[dict[str, Any]]:
        return self._get_paginated(
            self._repo(f"actions/workflows/{workflow}/runs?head_sha={head_sha}&per_page=100"),
            "workflow_runs",
        )

    def get_run_jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self._get_paginated(
            self._repo(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100"), "jobs"
        )

    def get_commit_statuses(self, sha: str) -> list[dict[str, Any]]:
        return self._get_paginated(self._repo(f"commits/{sha}/statuses?per_page=100"))

    def get_reviews(self, pr_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(self._repo(f"pulls/{pr_number}/reviews?per_page=100"))

    def get_closing_issues(self, pr_number: int, owner: str, name: str) -> dict[str, Any]:
        data = self._get_json_graphql(pr_number, owner, name)
        if not isinstance(data, dict):
            raise ApiError("malformed graphql response")
        payload = data.get("data")
        if not isinstance(payload, dict):
            raise ApiError("malformed graphql response")
        repository = payload.get("repository")
        if not isinstance(repository, dict):
            raise ApiError("malformed graphql response")
        pull = repository.get("pullRequest")
        if not isinstance(pull, dict):
            raise ApiError("malformed graphql response")
        refs = pull.get("closingIssuesReferences")
        if not isinstance(refs, dict):
            raise ApiError("malformed graphql response")
        return refs

    def _get_json_graphql(self, pr_number: int, owner: str, name: str) -> Any:
        try:
            text = _run_gh(
                "api",
                "graphql",
                "-f",
                f"query={GRAPHQL_CLOSING_ISSUES}",
                "-F",
                f"pr={pr_number}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
            )
        except ApiError as exc:
            raise exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ApiError("invalid JSON response") from exc

    def list_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(self._repo(f"issues/{issue_number}/comments?per_page=100"))

    def get_main_sha(self) -> str:
        data = self._get_json(self._repo("git/ref/heads/main"))
        if not isinstance(data, dict):
            raise ApiError("malformed ref response")
        obj = data.get("object")
        if not isinstance(obj, dict) or not _is_sha(obj.get("sha")):
            raise ApiError("malformed ref response")
        return str(obj["sha"])

    def create_comment(self, issue_number: int, body: str) -> None:
        _run_gh(
            "api",
            "-X",
            "POST",
            f"repos/{self.owner}/{self.name}/issues/{issue_number}/comments",
            "-f",
            f"body={body}",
        )

    def update_comment(self, comment_id: int, body: str) -> None:
        _run_gh(
            "api",
            "-X",
            "PATCH",
            f"repos/{self.owner}/{self.name}/issues/comments/{comment_id}",
            "-f",
            f"body={body}",
        )


def _config_from_env() -> CloseoutConfig:
    repo = os.environ["GITHUB_REPOSITORY"]
    owner, name = repo.split("/", 1)
    return CloseoutConfig(
        owner=owner,
        name=name,
        sha=os.environ.get("SHA", ""),
        event_name=os.environ.get("EVENT_NAME", ""),
        ref=os.environ.get("REF", ""),
        commits_json=os.environ.get("COMMITS_JSON"),
        run_id=int(os.environ.get("RUN_ID", "0") or 0),
        poll_interval=float(os.environ.get("POLL_INTERVAL", "0") or 0),
        max_polls=int(os.environ.get("MAX_POLLS", "1") or 1),
    )


def main() -> int:
    try:
        cfg = _config_from_env()
        report(GhApi(f"{cfg.owner}/{cfg.name}"), cfg)
    except Exception:  # noqa: BLE001 - report-only workflow always exits 0
        print(
            "::warning::closeout verification could not complete; " "report-only workflow exits 0",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
