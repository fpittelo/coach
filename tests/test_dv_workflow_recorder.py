"""Workflow-level recorder shell tests for #137 AC2 (rework blockers).

Extracts the actual `run:` script from the Deep Validation workflow recorder
steps and executes it with a fake `gh` binary, proving failure/skip/cancel
output combinations publish a final failure to the independently resolved SHA,
success requires a matching validated SHA, and publication/no-SHA failures fail
the recorder without fabricating status evidence.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deep-validation.yml"
SHA = "1111111111111111111111111111111111111111"
OTHER_SHA = "2222222222222222222222222222222222222222"
RUN_URL = "https://github.com/fpittelo/coach/actions/runs/900/attempts/2"


def _extract_step_run(step_name: str) -> str:
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if f"- name: {step_name}" in line:
            start = index + 1
            break
    assert start is not None, f"step not found: {step_name}"
    run_line: int | None = None
    for index in range(start, len(lines)):
        if lines[index].strip() == "run: |":
            run_line = index
            break
    assert run_line is not None, f"run block not found: {step_name}"
    run_indent = len(lines[run_line]) - len(lines[run_line].lstrip(" "))
    block: list[str] = []
    for line in lines[run_line + 1 :]:
        if not line.strip():
            block.append("")
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= run_indent:
            break
        block.append(line)
    nonblank = [line for line in block if line.strip()]
    min_indent = min(len(line) - len(line.lstrip(" ")) for line in nonblank)
    return "\n".join(line[min_indent:] if line.strip() else "" for line in block)


def _fake_gh(tmp_path: Path) -> tuple[str, Path]:
    tools = tmp_path / "tools"
    tools.mkdir(parents=True)
    log = tmp_path / "gh.log"
    gh = tools / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "log = Path(os.environ['FAKE_GH_LOG'])\n"
        "with log.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        "sys.exit(int(os.environ.get('FAKE_GH_EXIT', '0')))\n",
        encoding="utf-8",
    )
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    return str(tools), log


def _run_step(
    step_name: str,
    tmp_path: Path,
    *,
    env_overrides: dict[str, str | None],
    gh_exit: int = 0,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    tools, log = _fake_gh(tmp_path)
    env = dict(os.environ)
    env.pop("VALIDATED_SHA", None)
    env.pop("VERDICT", None)
    env.pop("STATUS_SHA", None)
    env.update(
        {
            "PATH": tools + os.pathsep + env.get("PATH", ""),
            "FAKE_GH_LOG": str(log),
            "FAKE_GH_EXIT": str(gh_exit),
            "GITHUB_REPOSITORY": "fpittelo/coach",
            "DV_CONTEXT": "deep-validation",
            "RUN_URL": RUN_URL,
        }
    )
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    bash_bin = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(  # noqa: S603
        [bash_bin, "-c", _extract_step_run(step_name)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def test_pending_recorder_posts_and_fails_on_publication_error(tmp_path: Path) -> None:
    ok, calls = _run_step(
        "Post pending commit status",
        tmp_path / "ok",
        env_overrides={"STATUS_SHA": SHA},
    )
    assert ok.returncode == 0
    assert len(calls) == 1
    assert f"repos/fpittelo/coach/statuses/{SHA}" in calls[0]
    assert "state=pending" in calls[0]
    assert "context=deep-validation" in calls[0]
    assert f"target_url={RUN_URL}" in calls[0]

    failed, calls = _run_step(
        "Post pending commit status",
        tmp_path / "failed",
        env_overrides={"STATUS_SHA": SHA},
        gh_exit=1,
    )
    assert failed.returncode != 0
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("verdict", "validated"),
    [
        ("failure", None),
        ("failure", ""),
        ("", None),
        ("", ""),
    ],
)
def test_final_recorder_publishes_failure_when_validation_output_missing(
    tmp_path: Path, verdict: str, validated: str | None
) -> None:
    result, calls = _run_step(
        "Post final commit status",
        tmp_path,
        env_overrides={
            "STATUS_SHA": SHA,
            "VALIDATED_SHA": validated,
            "VERDICT": verdict,
        },
    )
    assert result.returncode == 0
    assert len(calls) == 1
    assert f"repos/fpittelo/coach/statuses/{SHA}" in calls[0]
    assert "state=failure" in calls[0]
    assert "context=deep-validation" in calls[0]
    assert f"target_url={RUN_URL}" in calls[0]


@pytest.mark.parametrize(
    ("verdict", "validated", "expected_state"),
    [
        ("success", SHA, "success"),
        ("success", None, "failure"),
        ("success", "", "failure"),
        ("success", OTHER_SHA, "failure"),
        ("", SHA, "failure"),
        ("failure", SHA, "failure"),
    ],
)
def test_final_recorder_success_requires_matching_validated_sha(
    tmp_path: Path, verdict: str, validated: str | None, expected_state: str
) -> None:
    result, calls = _run_step(
        "Post final commit status",
        tmp_path,
        env_overrides={
            "STATUS_SHA": SHA,
            "VALIDATED_SHA": validated,
            "VERDICT": verdict,
        },
    )
    assert result.returncode == 0
    assert len(calls) == 1
    assert f"state={expected_state}" in calls[0]


@pytest.mark.parametrize("status_sha", [None, "", "not-a-sha", "1234"])
def test_final_recorder_no_trustworthy_sha_fails_without_publishing(
    tmp_path: Path, status_sha: str | None
) -> None:
    result, calls = _run_step(
        "Post final commit status",
        tmp_path,
        env_overrides={
            "STATUS_SHA": status_sha,
            "VALIDATED_SHA": status_sha,
            "VERDICT": "success",
        },
    )
    assert result.returncode != 0
    assert calls == []


def test_final_recorder_publication_failure_fails_recorder(tmp_path: Path) -> None:
    result, calls = _run_step(
        "Post final commit status",
        tmp_path,
        env_overrides={
            "STATUS_SHA": SHA,
            "VALIDATED_SHA": SHA,
            "VERDICT": "success",
        },
        gh_exit=1,
    )
    assert result.returncode != 0
    assert len(calls) == 1
