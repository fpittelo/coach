"""Static policy validation for the Deep Validation and DoD closeout workflows (#137).

Fail-closed checks for fixed ref guards, least-privilege permissions, isolated
status writers, no ``secrets.*`` usage, non-persisted checkout credentials,
the fixed ``deep-validation`` context with validated-SHA assertion, and
allowlisted write endpoints. Unexpected permissions or write surfaces fail CI.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

EXPECTED_JOBS = {
    "dv": ("preflight", "record-pending", "docs-validation", "aggregate", "record-status"),
    "closeout": ("closeout-signal",),
}
EXPECTED_PERMISSIONS: dict[str, dict[str, dict[str, str]]] = {
    "dv": {
        "preflight": {"contents": "read"},
        "record-pending": {"statuses": "write"},
        "docs-validation": {"contents": "read"},
        "aggregate": {"contents": "read"},
        "record-status": {"statuses": "write"},
    },
    "closeout": {
        "closeout-signal": {
            "contents": "read",
            "pull-requests": "read",
            "statuses": "read",
            "actions": "read",
            "issues": "write",
        }
    },
}
WRITER_JOBS = {("dv", "record-pending"), ("dv", "record-status")}
DV_ALLOWED_GUARDS = frozenset(
    {
        "github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')",
        "always() && (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v'))",
        "always() && (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v'))"
        " && needs.preflight.result == 'success'",
    }
)
CLOSEOUT_ALLOWED_GUARDS = frozenset({"github.ref == 'refs/heads/main'"})

DV_WRITE_RE = re.compile(r'(?:-X|--method)\s+(POST|PATCH|PUT|DELETE)\s+["\']([^"\']+)["\']')
CLOSEOUT_WRITE_RE = re.compile(
    r'"(?:-X|--method)"\s*,\s*"(POST|PATCH|PUT|DELETE)"\s*,\s*[rf]?"([^"]*)"'
)


def validate_permissions(workflow_name: str, job_id: str, perms: dict[str, str]) -> list[str]:
    expected_by_workflow = EXPECTED_PERMISSIONS.get(workflow_name)
    if expected_by_workflow is None:
        return [f"{workflow_name}: unknown workflow"]
    expected = expected_by_workflow.get(job_id)
    if expected is None:
        return [f"{workflow_name}/{job_id}: unexpected job (permissions not allowlisted)"]
    if perms != expected:
        return [f"{workflow_name}/{job_id}: permissions must be exactly {expected}, got {perms}"]
    return []


def _normalize_guard(value: str) -> str:
    expr = value.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    return re.sub(r"\s+", " ", expr)


def validate_ref_guard(workflow_name: str, job_id: str, if_value: str) -> list[str]:
    if not isinstance(if_value, str) or not if_value.strip():
        return [f"{workflow_name}/{job_id}: missing ref guard in job if"]
    normalized = _normalize_guard(if_value)
    if workflow_name == "dv":
        if normalized in DV_ALLOWED_GUARDS:
            return []
        return [
            f"{workflow_name}/{job_id}: ref guard must be one of the fixed allowlisted "
            f"expressions, got: {normalized}"
        ]
    if workflow_name == "closeout":
        if normalized in CLOSEOUT_ALLOWED_GUARDS:
            return []
        return [
            f"{workflow_name}/{job_id}: ref guard must be exactly the fixed main-only "
            f"expression, got: {normalized}"
        ]
    return [f"{workflow_name}: unknown workflow"]


def validate_checkout_steps(job_id: str, steps: list[str]) -> list[str]:
    errors: list[str] = []
    for step in steps:
        if "actions/checkout" in step and re.search(r"persist-credentials:\s*false", step) is None:
            errors.append(f"{job_id}: checkout step must set persist-credentials: false")
    return errors


def validate_isolation(workflow_name: str, job_id: str, steps: list[str]) -> list[str]:
    if (workflow_name, job_id) not in WRITER_JOBS:
        return []
    errors: list[str] = []
    for step in steps:
        if "actions/checkout" in step or "scripts/" in step:
            errors.append(
                f"{workflow_name}/{job_id}: status writer must be isolated from "
                "checkout and repository code"
            )
            break
    return errors


def validate_dv_writes(text: str) -> list[str]:
    errors: list[str] = []
    matches = DV_WRITE_RE.findall(text)
    if not matches:
        errors.append("dv: missing allowlisted commit-status write endpoint")
    for method, endpoint in matches:
        if method != "POST":
            errors.append(f"dv: forbidden write method {method}")
        if re.search(r"/statuses/[^/\s]+$", endpoint) is None:
            errors.append(f"dv: write endpoint must target commit statuses: {endpoint}")
    return errors


def validate_closeout_writes(text: str) -> list[str]:
    errors: list[str] = []
    matches = CLOSEOUT_WRITE_RE.findall(text)
    if not matches:
        errors.append("closeout: missing allowlisted issue-comment write endpoint")
    for method, endpoint in matches:
        if method == "POST":
            ok = re.search(r"/issues/[^/]+/comments$", endpoint) is not None
        elif method == "PATCH":
            ok = re.search(r"/issues/comments/[^/]+$", endpoint) is not None
        else:
            errors.append(f"closeout: forbidden write method {method}")
            continue
        if not ok:
            errors.append(f"closeout: non-allowlisted write endpoint: {endpoint}")
    return errors


def _has_top_level_permissions(text: str) -> bool:
    return any(re.match(r"^permissions:\s*$", line) is not None for line in text.splitlines())


def _parse_job_block(lines: list[str]) -> dict[str, Any]:
    if_value = ""
    permissions: dict[str, str] = {}
    needs: list[str] = []
    steps: list[str] = []
    in_permissions = False
    in_steps = False
    current: list[str] | None = None
    for raw in lines:
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if indent == 4:
            in_permissions = False
            in_steps = False
            if current is not None:
                steps.append("\n".join(current))
                current = None
            if stripped.startswith("if:"):
                if_value = stripped[3:].strip()
            elif stripped.startswith("permissions:"):
                in_permissions = True
            elif stripped.startswith("needs:"):
                raw_needs = stripped[len("needs:") :].strip()
                if raw_needs.startswith("["):
                    parsed_needs = _parse_inline_list(raw_needs)
                    needs = parsed_needs if parsed_needs is not None else []
                elif raw_needs:
                    needs = [raw_needs]
                else:
                    needs = []
            elif stripped.startswith("steps:"):
                in_steps = True
            continue
        if indent > 4:
            if in_permissions:
                match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", stripped)
                if match:
                    permissions[match.group(1)] = match.group(2).strip()
                continue
            if in_steps:
                if indent == 6 and stripped.startswith("- "):
                    if current is not None:
                        steps.append("\n".join(current))
                    current = [stripped[2:]]
                else:
                    if current is None:
                        current = []
                    current.append(stripped)
                continue
    if current is not None:
        steps.append("\n".join(current))
    return {
        "if": if_value,
        "permissions": permissions,
        "needs": needs,
        "steps": steps,
        "body": "\n".join(lines),
    }


def _parse_jobs(text: str) -> dict[str, dict[str, Any]]:
    jobs: dict[str, dict[str, Any]] = {}
    in_jobs = False
    current_id: str | None = None
    current_lines: list[str] = []
    for raw in text.splitlines():
        if re.match(r"^jobs:\s*$", raw):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if raw and not raw[0].isspace() and not raw.startswith("#"):
            if current_id is not None:
                jobs[current_id] = _parse_job_block(current_lines)
                current_id = None
                current_lines = []
            in_jobs = False
            continue
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", raw)
        if match:
            if current_id is not None:
                jobs[current_id] = _parse_job_block(current_lines)
            current_id = match.group(1)
            current_lines = []
        elif current_id is not None:
            current_lines.append(raw)
    if current_id is not None:
        jobs[current_id] = _parse_job_block(current_lines)
    return jobs


def _parse_inline_list(value: str) -> list[str] | None:
    value = value.strip()
    if not (value.startswith("[") and value.endswith("]")):
        return None
    inner = value[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    for raw_item in inner.split(","):
        item = raw_item.strip()
        if len(item) >= 2 and item[0] == item[-1] and item[0] in ("'", '"'):
            item = item[1:-1]
        if not item:
            return None
        items.append(item)
    return items


NEEDS_OUTPUT_REFERENCE_RE = re.compile(r"needs\.([A-Za-z0-9_-]+)\.outputs\.[A-Za-z0-9_-]+")


def validate_needs_output_dependencies(
    workflow_name: str, jobs: dict[str, dict[str, Any]]
) -> list[str]:
    errors: list[str] = []
    for job_id, job in jobs.items():
        raw_needs = job.get("needs")
        needs = raw_needs if isinstance(raw_needs, list) else []
        body = job.get("body")
        if not isinstance(body, str):
            continue
        for ref_job in sorted(set(NEEDS_OUTPUT_REFERENCE_RE.findall(body))):
            if ref_job not in needs:
                errors.append(
                    f"{workflow_name}/{job_id}: needs.{ref_job}.outputs reference requires a "
                    f"direct dependency in needs (needs={needs})"
                )
    return errors


def _parse_on_block(text: str) -> dict[str, dict[str, Any]]:
    events: dict[str, dict[str, Any]] = {}
    in_on = False
    current_event: str | None = None
    for raw in text.splitlines():
        if re.match(r"^on:\s*$", raw):
            in_on = True
            continue
        if not in_on:
            continue
        if raw and not raw[0].isspace() and not raw.startswith("#"):
            break
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if indent == 2:
            match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", stripped)
            if match is not None:
                current_event = match.group(1)
                events[current_event] = {"value": match.group(2).strip(), "keys": {}}
        elif indent >= 4 and current_event is not None:
            match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", stripped)
            if match is not None:
                keys = events[current_event]["keys"]
                if isinstance(keys, dict):
                    keys[match.group(1)] = match.group(2).strip()
    return events


def _validate_triggers(dv: str, closeout: str, errors: list[str]) -> None:
    dv_events = _parse_on_block(dv)
    if set(dv_events) != {"push", "workflow_dispatch"}:
        errors.append(
            "dv: trigger events must be exactly push and workflow_dispatch, got "
            f"{sorted(dv_events)}"
        )
    dv_push = dv_events.get("push", {})
    dv_keys = dv_push.get("keys") if isinstance(dv_push.get("keys"), dict) else {}
    if set(dv_keys) != {"branches", "tags"}:
        errors.append(
            "dv: push trigger keys must be exactly branches and tags, got " f"{sorted(dv_keys)}"
        )
    dv_branches = _parse_inline_list(str(dv_keys.get("branches", "")))
    dv_tags = _parse_inline_list(str(dv_keys.get("tags", "")))
    if dv_branches != ["main"]:
        errors.append(f"dv: push trigger branches must be exactly [main], got {dv_branches}")
    if dv_tags != ["v*"]:
        errors.append(f"dv: push trigger tags must be exactly [v*], got {dv_tags}")
    dv_wd = dv_events.get("workflow_dispatch")
    if dv_wd is None or dv_wd.get("value") != "" or dv_wd.get("keys"):
        errors.append("dv: workflow_dispatch trigger must be unconditional with no inputs")

    closeout_events = _parse_on_block(closeout)
    if set(closeout_events) != {"push", "workflow_dispatch"}:
        errors.append(
            "closeout: trigger events must be exactly push and workflow_dispatch, got "
            f"{sorted(closeout_events)}"
        )
    closeout_push = closeout_events.get("push", {})
    closeout_keys = closeout_push.get("keys") if isinstance(closeout_push.get("keys"), dict) else {}
    if set(closeout_keys) != {"branches"}:
        errors.append(
            "closeout: push trigger keys must be exactly branches, got " f"{sorted(closeout_keys)}"
        )
    closeout_branches = _parse_inline_list(str(closeout_keys.get("branches", "")))
    if closeout_branches != ["main"]:
        errors.append(
            "closeout: push trigger branches must be exactly [main], got " f"{closeout_branches}"
        )
    closeout_wd = closeout_events.get("workflow_dispatch")
    if closeout_wd is None or closeout_wd.get("value") != "" or closeout_wd.get("keys"):
        errors.append("closeout: workflow_dispatch trigger must be unconditional with no inputs")
    if re.search(r"group:\s*dod-closeout-\$\{\{\s*github\.repository\s*\}\}", closeout) is None:
        errors.append("closeout: concurrency group must be repository-wide")
    if re.search(r"cancel-in-progress:\s*false", closeout) is None:
        errors.append("closeout: cancel-in-progress must be false")


def validate_policy(
    dv_yaml: str,
    closeout_yaml: str,
    dv_script: str,
    closeout_script: str,
) -> list[str]:
    errors: list[str] = []
    for label, text in (
        ("dv workflow", dv_yaml),
        ("closeout workflow", closeout_yaml),
        ("dv script", dv_script),
        ("closeout script", closeout_script),
    ):
        if "secrets." in text:
            errors.append(f"{label}: secrets.* usage is forbidden")

    if _has_top_level_permissions(dv_yaml):
        errors.append("dv: top-level permissions block is forbidden")
    if _has_top_level_permissions(closeout_yaml):
        errors.append("closeout: top-level permissions block is forbidden")

    _validate_triggers(dv_yaml, closeout_yaml, errors)

    dv_jobs = _parse_jobs(dv_yaml)
    if tuple(sorted(dv_jobs)) != tuple(sorted(EXPECTED_JOBS["dv"])):
        errors.append(f"dv: unexpected job set {sorted(dv_jobs)}")
    for job_id in EXPECTED_JOBS["dv"]:
        job = dv_jobs.get(job_id)
        if job is None:
            errors.append(f"dv: missing job {job_id}")
            continue
        errors.extend(validate_permissions("dv", job_id, job["permissions"]))
        errors.extend(validate_ref_guard("dv", job_id, job["if"]))
        errors.extend(validate_checkout_steps(job_id, job["steps"]))
        errors.extend(validate_isolation("dv", job_id, job["steps"]))
    errors.extend(validate_needs_output_dependencies("dv", dv_jobs))

    closeout_jobs = _parse_jobs(closeout_yaml)
    if tuple(sorted(closeout_jobs)) != tuple(sorted(EXPECTED_JOBS["closeout"])):
        errors.append(f"closeout: unexpected job set {sorted(closeout_jobs)}")
    for job_id in EXPECTED_JOBS["closeout"]:
        job = closeout_jobs.get(job_id)
        if job is None:
            errors.append(f"closeout: missing job {job_id}")
            continue
        errors.extend(validate_permissions("closeout", job_id, job["permissions"]))
        errors.extend(validate_ref_guard("closeout", job_id, job["if"]))
        errors.extend(validate_checkout_steps(job_id, job["steps"]))
    errors.extend(validate_needs_output_dependencies("closeout", closeout_jobs))

    if re.search(r"DV_CONTEXT:\s*deep-validation\s*$", dv_yaml, re.MULTILINE) is None:
        errors.append("dv: fixed deep-validation status context is missing")
    if re.search(r'DV_CONTEXT\s*=\s*["\']deep-validation["\']', dv_script) is None:
        errors.append("dv script: status context must be fixed to deep-validation")
    if '"$STATUS_SHA" != "$VALIDATED_SHA"' not in dv_yaml:
        errors.append("dv: status writer must assert validated SHA equals status SHA")
    if "needs.preflight.outputs.sha" not in dv_yaml:
        errors.append("dv: resolved preflight SHA must be used consistently")

    errors.extend(validate_dv_writes(dv_yaml))
    errors.extend(validate_closeout_writes(closeout_script))
    if re.search(r'MARKER\s*=\s*"<!-- dod-closeout:signal:v1 -->"', closeout_script) is None:
        errors.append("closeout script: signal marker must be fixed")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else Path(__file__).resolve().parents[2]
    paths = {
        "dv_yaml": root / ".github" / "workflows" / "deep-validation.yml",
        "closeout_yaml": root / ".github" / "workflows" / "dod-closeout.yml",
        "dv_script": root / "scripts" / "ci" / "dv_status.py",
        "closeout_script": root / "scripts" / "ci" / "dod_closeout.py",
    }
    texts: dict[str, str] = {}
    for key, path in paths.items():
        try:
            texts[key] = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"ERROR: cannot read {path}: {exc}", file=sys.stderr)
            return 1
    errors = validate_policy(
        texts["dv_yaml"],
        texts["closeout_yaml"],
        texts["dv_script"],
        texts["closeout_script"],
    )
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("PASS workflow policy validation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
