# 3. Cross-Cutting Concepts and Security (Partial/Draft)

> **Status: partial/draft (2026-12-23, #136 Revision 1.2; updated by #137).**
> This is **not** a complete arc42 §3 and **not** an existing baseline. It
> records only the §1 trust-boundary/security entries and §3 risk/debt entries
> required by #136 plus the #137 DV/DoD gate entries. Full arc42 (§1–§12 and
> README) adoption is tracked separately by #138. The interim references in
> `09-architecture-decisions.md` remain in force.

## 1. Cross-cutting concepts and security

### Trust boundaries

| Boundary | Controls |
| :--- | :--- |
| MCP client / LLM → coach-mcp | `stdio` is a local child process (stdout reserved for JSON-RPC, logs on stderr). `sse` / `streamable-http` run inside the Docker network (`coach-net`) with no published host ports in the ratified topology ([ADR 0001](../../adr/0001-local-docker-only-deployment-on-vidar.md)); bearer auth is defense-in-depth. |
| coach-mcp → Intervals.icu | HTTPS to `https://intervals.icu/api/v1` using the athlete API key (HTTP Basic Auth); the upstream payload is never treated as trusted input. |
| Deployment host → container secrets | `INTERVALS_API_KEY` / `COACH_MCP_AUTH_TOKEN` come from environment variables or Docker secret files via the `_FILE` pattern; setting both a direct variable and its `_FILE` variant fails fast. Secret values never appear in logs, audit records, error responses, or evidence. |

### Bearer authentication (both HTTP transports)

- The custom constant-time `BearerTokenMiddleware` wraps both the legacy SSE
  app (`GET /sse`, `POST /messages/`) and the streamable-HTTP app (`POST /mcp`)
  **before** SDK handling.
- Missing, malformed, or wrong bearer tokens answer `401` with
  `WWW-Authenticate: Bearer`; no SDK session is opened.
- Valid tokens reach the real transport/protocol response (SSE endpoint
  handshake; streamable-HTTP `initialize` and JSON-RPC flows). Token values are
  never echoed in responses or written to logs.

### Swiss nLPD and health-data handling

- Coach processes personal health/biometric data (wellness, HRV, sleep,
  readiness, activity streams) in memory only; it persists no athlete data.
- Bounded `icu_*` tools enforce server-side date windows and whitelist-only
  projections; free-text comment writes are sanitized; sensitive values are
  redacted in error paths and structured audit records.
- Local-Docker-only deployment on VIDAR keeps data under the owner's control
  (nLPD/FADP boundary); no cloud hosting or third-party analytics is part of
  this application.

### Secrets and configuration

- `INTERVALS_API_KEY` and `COACH_MCP_AUTH_TOKEN` may be supplied directly or
  through `_FILE` Docker secrets; `_FILE` is authoritative when present and
  ambiguous combined configuration fails fast at startup.
- The repository, fixtures, logs, and evidence use dummy values only; no real
  Intervals.icu credentials are used in tests or CI.

### Frozen CI, audit, and container gates

- CI installs pinned **uv 0.11.17** and runs one frozen runtime+dev environment
  (`uv sync --frozen --extra dev`); Ruff, Black, isort,
  `mypy --strict src/coach_mcp`, pytest with `-W error` and the 80% coverage
  floor, and pip-audit all run through `uv run --frozen --extra dev`.
- The dependency audit exports the frozen runtime+dev closure from `uv.lock`
  and runs OSV `pip-audit --strict --no-deps` with **zero findings and no
  ignore list**.
- The runtime image installs exclusively the frozen runtime-only export from
  `uv.lock` (no dev packages), and CI compares every installed runtime
  distribution version against that closure.
- MCP is constrained to `>=2.2.0,<2.3.0`; MCP 2.4.x and warning suppression
  are outside the reviewed remediation.
- Request-body limit: the SDK `RequestBodyLimitMiddleware` source default is
  4 MiB and wraps the streamable-HTTP session manager (all requests) and the
  SSE `POST /messages/` handler. Declared or streamed oversized bodies answer
  `413` after bearer auth. For SSE, this covers **POSTed messages only**; the
  long-lived `GET /sse` stream carries no request body. Changing the value or
  owning layer requires explicit security approval.

### Durable Deep Validation and DoD closeout signals (#137)

- `deep-validation.yml` runs only for `refs/heads/main` and `refs/tags/v*`, with
  the ref guard applied to every job including the always-run recorder. Annotated
  tags are peeled to their commit; the commit must belong to `main`; checkout,
  docs validation, run evidence, and the durable `deep-validation` commit status
  all use that resolved SHA. The final recorder asserts that the validated SHA
  equals the status SHA.
- Docs validation retains the digest-pinned docs-validator image in the hardened
  container (non-root, read-only rootfs, dropped capabilities, no-new-privileges,
  no network, CPU/memory/tmpfs limits) and validates exactly Coach's pinned
  documentation set: `README.md`, `docs/user_guide.md`, ADR 0001, arc42 `09`, and
  arc42 `03`. Missing or renamed pinned files fail.
- DV publishes `pending` before revalidation and a latest-wins final verdict
  after it: `success` only when every required DV job result is exactly
  `success`; skipped, cancelled, unknown, malformed, or unreadable evidence is
  `failure`. Status writers have only `statuses: write`, no checkout, and no
  repository code; a publication failure fails the recorder. `target_url` binds
  the verdict to the exact DV run attempt, and closeout compares canonical run
  identity, `head_sha`, and `run_attempt`/conclusion to prevent stale-green
  reuse. Readers select the latest status by greatest numeric id.
- `dod-closeout.yml` is report-only (always exits 0, never a merge gate) and
  verifies on the exact trunk SHA: one-parent squash commit with exactly one
  pushed commit and one merged `main` PR (unknown on dispatch); the actual
  `ci.yaml` workflow run's `Test & Lint` job; the latest `deep-validation`
  status bound to the latest DV run attempt; formal current-PR-head `APPROVED`
  by `devfpittelo` (login and id `327061373`, non-self, not invalidated by a
  later changes-requested/dismissal); and a unique same-owner/same-repository
  closing-issue linkage with `totalCount == 1`.
- The closeout comment body contains only validated SHAs, numeric IDs, fixed
  labels, and allowlisted verdict enums. It is upserted only on an exact leading
  marker owned by the workflow bot, with full pagination and duplicate or
  read-failure no-write behavior; the workflow uses repository-wide
  serialization (`cancel-in-progress: false`) and re-checks that the SHA is still
  current `main` before writing. Dispatch is verification-only when a green fact
  cannot be evidenced and never degrades an existing valid signal.
- `ci.yaml` statically validates this workflow policy: fixed ref guards,
  least-privilege permissions, isolated status writers, no `secrets.*` usage,
  non-persisted checkout credentials, fixed `deep-validation` context and
  validated SHA, and allowlisted commit-status/issue-comment write endpoints.
  Unexpected permissions or write surfaces fail CI. Neither signal workflow is
  a branch-protection required check.

## 3. Risks and technical debt (partial)

- **Stateful HTTP session residual risk.** Streamable HTTP keeps stateful
  sessions in memory with the SDK defaults (30-minute idle expiry, 10,000-session
  cap); `DELETE` and refused opening requests release capacity immediately.
  Residual risk remains if the endpoint is exposed beyond the isolated
  Docker network or without bearer auth. Keep the network isolation and do
  not raise session limits without a security review.
- **Unauthenticated bind-all dev mode.** With an empty
  `COACH_MCP_AUTH_TOKEN`, the middleware is not installed, a warning is logged,
  and `MCP_HOST` defaults to `0.0.0.0`. This is acceptable only for local
  development; production deployments must set the token and publish no host
  ports.
- **Unused-but-present SDK client paths.** Redirect-following MCP clients,
  OAuth client providers, `ClientSession` output-schema `$ref` resolution, and
  SDK `AuthSettings` audience verification are **not currently used** here.
  Do not introduce those paths without a separate threat review.
  Consumer-side SDK exposure is a coach-web follow-up, not part of this
  repository change.
- **Consumer-owned container controls.** The coach-web lane topology is
  responsible for `read_only`, `cap_drop: ALL`, `no-new-privileges`, and the
  no-published-host-ports policy. This repository ships no compose stack of
  its own; these controls must be preserved by the consumer.
- **Dependency and documentation debt.** The five frozen-closure minimums
  (`mcp`/`mcp-types` 2.2.x, `certifi` 2026.10.19+, `opentelemetry-api`
  1.45.2+, `black` 26.10.1+, `filelock` 4.3.0+) are enforced through
  `uv.lock`; transitive floors are not separately expressed in
  `pyproject.toml`. Full arc42 adoption remains tracked by #138. This file is
  an honest partial draft until that follow-up lands.
- **DV and DoD closeout are signals, not merge gates.** `deep-validation` and
  `dod-closeout` must never become branch-protection required checks. A red
  current-trunk DV pauses new dispatches under MADR-0028; closeout only reports
  and `@scrum-master` remains the DoD authority.
- **Pre-DV merge SHAs remain unverified.** Historical trunk SHAs created before
  DV existed (e.g. the #136 merge) have no durable DV evidence and stay
  `status::review`; no arbitrary-ref/temp-branch backfill or manual green is
  authorized without a separate security-approved procedure.
- **Dispatch and replay evidence limits.** `workflow_dispatch` lacks
  pushed-commit evidence and is verification-only when a green fact is
  unavailable; stale replay never overwrites a newer signal because closeout
  re-checks current `main` immediately before writing.
