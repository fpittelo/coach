"""Deep Validation ref resolution and fail-closed status aggregation (#137).

Used by ``.github/workflows/deep-validation.yml``. Standard library only so the
preflight and aggregate jobs can run it without repository dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DV_CONTEXT = "deep-validation"
REQUIRED_JOBS = ("preflight", "docs-validation")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def is_allowed_ref(ref: str) -> bool:
    """Return True only for the trunk branch or a v* release tag."""
    if ref == "refs/heads/main":
        return True
    prefix = "refs/tags/"
    return ref.startswith(prefix) and ref[len(prefix) :].startswith("v")


def _git_bin() -> str:
    return os.environ.get("CI_GIT_BIN") or "git"


def _run_git(git_dir: str | Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        [_git_bin(), "-C", str(git_dir), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError(f"git command failed: {' '.join(args)}")
    return result.stdout.strip()


def _try_rev_parse(git_dir: str | Path, rev: str) -> str | None:
    result = subprocess.run(  # noqa: S603
        [_git_bin(), "-C", str(git_dir), "rev-parse", "--verify", rev],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _resolve_main_ref(git_dir: str | Path) -> str:
    for candidate in ("refs/remotes/origin/main", "refs/heads/main"):
        resolved = _try_rev_parse(git_dir, candidate)
        if resolved is not None:
            return candidate
    raise ValueError("main reference not found")


def _peel_to_commit(git_dir: str | Path, ref: str) -> str:
    try:
        commit = _run_git(git_dir, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except ValueError as exc:
        raise ValueError(f"cannot resolve commit for {ref}") from exc
    if not SHA_RE.fullmatch(commit):
        raise ValueError(f"resolved SHA is invalid for {ref}")
    return commit


def resolve_ref(git_dir: str | Path, ref: str) -> str:
    """Resolve an allowed ref to a commit that belongs to main.

    Annotated tags are peeled to their commit; any commit not reachable from
    main is rejected. Returns the resolved 40-character commit SHA.
    """
    if not is_allowed_ref(ref):
        raise ValueError(f"ref is not allowed: {ref}")
    main_ref = _resolve_main_ref(git_dir)
    if ref == "refs/heads/main":
        commit = _peel_to_commit(git_dir, main_ref)
        return commit
    commit = _peel_to_commit(git_dir, ref)
    result = subprocess.run(  # noqa: S603
        [_git_bin(), "-C", str(git_dir), "merge-base", "--is-ancestor", commit, main_ref],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError(f"commit {commit} for {ref} does not belong to main")
    return commit


def aggregate_verdict(needs: object) -> str:
    """Return ``success`` only when every required DV job succeeded.

    Skipped, cancelled, unknown, malformed, or unreadable evidence is
    ``failure``. The validated SHA must equal the resolved preflight SHA.
    """
    if not isinstance(needs, dict):
        return "failure"
    for job_name in REQUIRED_JOBS:
        entry: Any = needs.get(job_name)
        if not isinstance(entry, dict):
            return "failure"
        if entry.get("result") != "success":
            return "failure"
    preflight = needs.get("preflight")
    docs = needs.get("docs-validation")
    if not isinstance(preflight, dict) or not isinstance(docs, dict):
        return "failure"
    preflight_outputs = preflight.get("outputs")
    docs_outputs = docs.get("outputs")
    if not isinstance(preflight_outputs, dict) or not isinstance(docs_outputs, dict):
        return "failure"
    resolved_sha = preflight_outputs.get("sha")
    validated_sha = docs_outputs.get("validated_sha")
    if not isinstance(resolved_sha, str) or not isinstance(validated_sha, str):
        return "failure"
    if not SHA_RE.fullmatch(resolved_sha) or not SHA_RE.fullmatch(validated_sha):
        return "failure"
    if resolved_sha != validated_sha:
        return "failure"
    return "success"


def _cmd_resolve_ref(args: argparse.Namespace) -> int:
    try:
        sha = resolve_ref(args.git_dir, args.ref)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(sha)
    return 0


def _cmd_aggregate(_args: argparse.Namespace) -> int:
    raw = os.environ.get("NEEDS_JSON", "")
    try:
        needs = json.loads(raw)
    except (TypeError, ValueError):
        print("failure")
        return 0
    print(aggregate_verdict(needs))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    resolve = sub.add_parser("resolve-ref")
    resolve.add_argument("--git-dir", required=True)
    resolve.add_argument("--ref", required=True)
    resolve.set_defaults(func=_cmd_resolve_ref)
    aggregate = sub.add_parser("aggregate")
    aggregate.set_defaults(func=_cmd_aggregate)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
