"""Static workflow-policy validation tests (#137 AC6)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "validate_workflow_policy.py"
DV_PATH = REPO_ROOT / ".github" / "workflows" / "deep-validation.yml"
CLOSEOUT_PATH = REPO_ROOT / ".github" / "workflows" / "dod-closeout.yml"
DV_SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "dv_status.py"
CLOSEOUT_SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "dod_closeout.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("validate_workflow_policy", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _actual_texts() -> tuple[str, str, str, str]:
    return (
        DV_PATH.read_text(encoding="utf-8"),
        CLOSEOUT_PATH.read_text(encoding="utf-8"),
        DV_SCRIPT_PATH.read_text(encoding="utf-8"),
        CLOSEOUT_SCRIPT_PATH.read_text(encoding="utf-8"),
    )


def test_actual_workflows_pass_policy() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    assert module.validate_policy(dv, closeout, dv_script, closeout_script) == []


def test_secrets_usage_fails_policy() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    mutated = dv.replace("${{ github.token }}", "${{ secrets.GITHUB_TOKEN }}", 1)
    errors = module.validate_policy(mutated, closeout, dv_script, closeout_script)
    assert any("secrets." in error for error in errors)


def test_checkout_credentials_must_not_persist() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    mutated = closeout.replace("persist-credentials: false", "persist-credentials: true")
    errors = module.validate_policy(dv, mutated, dv_script, closeout_script)
    assert any("persist-credentials" in error for error in errors)


def test_wrong_status_context_fails_policy() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    mutated = dv.replace("DV_CONTEXT: deep-validation", "DV_CONTEXT: other-context")
    errors = module.validate_policy(mutated, closeout, dv_script, closeout_script)
    assert any("deep-validation" in error for error in errors)


def test_permission_allowlists_reject_extra_scopes() -> None:
    module = _load_script()
    assert module.validate_permissions("dv", "docs-validation", {"contents": "read"}) == []
    errors = module.validate_permissions(
        "dv", "docs-validation", {"contents": "read", "statuses": "write"}
    )
    assert any("permissions" in error for error in errors)
    assert module.validate_permissions("dv", "record-pending", {"statuses": "write"}) == []
    errors = module.validate_permissions(
        "dv", "record-status", {"statuses": "write", "contents": "read"}
    )
    assert any("permissions" in error for error in errors)

    assert (
        module.validate_permissions(
            "closeout",
            "closeout-signal",
            {
                "contents": "read",
                "pull-requests": "read",
                "statuses": "read",
                "actions": "read",
                "issues": "write",
            },
        )
        == []
    )
    errors = module.validate_permissions(
        "closeout", "closeout-signal", {"contents": "read", "issues": "write"}
    )
    assert errors


def test_ref_guards_reject_missing_or_wrong_refs() -> None:
    module = _load_script()
    dv_guard = (
        "always() && (github.ref == 'refs/heads/main'" " || startsWith(github.ref, 'refs/tags/v'))"
    )
    assert module.validate_ref_guard("dv", "record-status", dv_guard) == []
    assert module.validate_ref_guard("dv", "record-status", "always()")
    assert module.validate_ref_guard("dv", "preflight", "github.ref == 'refs/heads/main'")
    assert (
        module.validate_ref_guard("closeout", "closeout-signal", "github.ref == 'refs/heads/main'")
        == []
    )
    assert module.validate_ref_guard("closeout", "closeout-signal", "always()")


def test_ref_guards_are_complete_allowlisted_expressions() -> None:
    module = _load_script()
    base = "github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')"
    always = f"always() && ({base})"
    assert module.validate_ref_guard("dv", "preflight", base) == []
    assert module.validate_ref_guard("dv", "record-status", always) == []
    for guard in (
        f"{base} || github.ref == 'refs/heads/feature'",
        f"{always} || github.ref == 'refs/heads/feature'",
        f"{base} && github.ref == 'refs/heads/feature'",
        f"{base} || startsWith(github.ref, 'refs/tags/feature')",
    ):
        assert module.validate_ref_guard("dv", "preflight", guard)
    for guard in (
        "github.ref == 'refs/heads/main' || github.ref == 'refs/heads/feature'",
        "github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')",
        "github.ref == 'refs/heads/main' && github.ref == 'refs/heads/feature'",
    ):
        assert module.validate_ref_guard("closeout", "closeout-signal", guard)


def test_extra_ref_clause_fails_policy() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    base = "github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v')"
    extra = f"{base} || github.ref == 'refs/heads/feature'"
    mutated = dv.replace(base, extra, 1)
    errors = module.validate_policy(mutated, closeout, dv_script, closeout_script)
    assert any("ref guard" in error for error in errors)

    mutated_closeout = closeout.replace(
        "github.ref == 'refs/heads/main'",
        "github.ref == 'refs/heads/main' || github.ref == 'refs/heads/feature'",
        1,
    )
    errors = module.validate_policy(dv, mutated_closeout, dv_script, closeout_script)
    assert any("ref guard" in error for error in errors)


@pytest.mark.parametrize(
    "mutation",
    [
        ("branches: [main]", "branches: [main, feature]"),
        ("tags: ['v*']", "tags: ['v*', 'release-*']"),
        (
            "  workflow_dispatch:\n",
            "  workflow_dispatch:\n  release:\n    types: [published]\n",
        ),
        ("    tags: ['v*']\n", "    tags: ['v*']\n    paths: ['**']\n"),
    ],
)
def test_dv_extra_branches_tags_or_triggers_fail_policy(
    mutation: tuple[str, str],
) -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    old, new = mutation
    assert old in dv
    mutated = dv.replace(old, new, 1)
    errors = module.validate_policy(mutated, closeout, dv_script, closeout_script)
    assert any("trigger" in error.lower() for error in errors)


@pytest.mark.parametrize(
    "mutation",
    [
        ("branches: [main]", "branches: [main, feature]"),
        (
            "  workflow_dispatch:\n",
            "  workflow_dispatch:\n  release:\n    types: [published]\n",
        ),
        ("    branches: [main]\n", "    branches: [main]\n    tags: ['v*']\n"),
    ],
)
def test_closeout_extra_branches_tags_or_triggers_fail_policy(
    mutation: tuple[str, str],
) -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    old, new = mutation
    assert old in closeout
    mutated = closeout.replace(old, new, 1)
    errors = module.validate_policy(dv, mutated, dv_script, closeout_script)
    assert any("trigger" in error.lower() for error in errors)


def test_checkout_step_policy() -> None:
    module = _load_script()
    good = ["uses: actions/checkout@v7\nwith:\n  persist-credentials: false"]
    assert module.validate_checkout_steps("docs-validation", good) == []
    bad = ["uses: actions/checkout@v7\nwith:\n  fetch-depth: 0"]
    assert module.validate_checkout_steps("docs-validation", bad)
    assert module.validate_checkout_steps("record-pending", ["uses: actions/checkout@v7"])


def test_status_writers_are_isolated_from_checkout() -> None:
    module = _load_script()
    assert module.validate_isolation("dv", "record-pending", ["run: echo hi"]) == []
    assert module.validate_isolation(
        "dv", "record-status", ["uses: actions/checkout@v7", "run: python3 scripts/ci/x.py"]
    )


def test_write_endpoint_allowlist() -> None:
    module = _load_script()
    ok_dv = (
        'gh api -X POST "repos/${GITHUB_REPOSITORY}/statuses/${SHA}" ' '-f context="$DV_CONTEXT"'
    )
    assert module.validate_dv_writes(ok_dv) == []
    assert module.validate_dv_writes(ok_dv.replace("-X POST", "-X PATCH"))
    assert module.validate_dv_writes(ok_dv.replace("/statuses/", "/issues/"))
    assert module.validate_dv_writes(
        ok_dv + '\ngh api -X POST "repos/${GITHUB_REPOSITORY}/issues/1/comments"'
    )

    ok_closeout = (
        'gh("api", "-X", "POST", f"repos/{repo}/issues/{number}/comments")\n'
        'gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{comment_id}")'
    )
    assert module.validate_closeout_writes(ok_closeout) == []
    assert module.validate_closeout_writes(
        ok_closeout + '\ngh("api", "-X", "PUT", f"repos/{repo}/issues/{n}/labels")'
    )
    assert module.validate_closeout_writes(
        ok_closeout + '\ngh("api", "-X", "POST", f"repos/{repo}/statuses/{sha}")'
    )


def test_every_needs_outputs_reference_has_direct_dependency() -> None:
    module = _load_script()
    dv, closeout, dv_script, closeout_script = _actual_texts()
    assert module.validate_policy(dv, closeout, dv_script, closeout_script) == []
    former_defect = "    needs: [preflight, record-pending]"
    assert former_defect in dv
    mutated = dv.replace(former_defect, "    needs: record-pending", 1)
    errors = module.validate_policy(mutated, closeout, dv_script, closeout_script)
    assert any(
        "docs-validation" in error
        and "needs.preflight.outputs" in error
        and "direct dependency" in error
        for error in errors
    )


def test_docs_validation_directly_needs_preflight_and_record_pending() -> None:
    text = DV_PATH.read_text(encoding="utf-8")
    assert "    needs: [preflight, record-pending]" in text


def test_indirect_needs_outputs_reference_is_rejected() -> None:
    module = _load_script()
    jobs = {
        "preflight": {"needs": [], "body": ""},
        "record-pending": {"needs": ["preflight"], "body": ""},
        "docs-validation": {
            "needs": ["record-pending"],
            "body": "ref: ${{ needs.preflight.outputs.sha }}",
        },
    }
    errors = module.validate_needs_output_dependencies("dv", jobs)
    assert any(
        "docs-validation" in error
        and "needs.preflight.outputs" in error
        and "direct dependency" in error
        for error in errors
    )
    jobs["docs-validation"]["needs"] = ["preflight", "record-pending"]
    assert module.validate_needs_output_dependencies("dv", jobs) == []
