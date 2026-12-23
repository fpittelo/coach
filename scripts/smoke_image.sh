#!/usr/bin/env bash
# Smoke-test the built coach-mcp image without real Intervals.icu credentials.
# Usage: scripts/smoke_image.sh <image> (CONTAINER_RUNTIME=podman|docker)
set -euo pipefail

IMAGE="${1:?usage: smoke_image.sh <image>}"
RUNTIME="${CONTAINER_RUNTIME:-docker}"

# stdio startup: closing stdin must let the server start and exit cleanly.
stdio_output="$(
  timeout 20s "$RUNTIME" run --rm -i --entrypoint python \
    -e MCP_TRANSPORT=stdio \
    -e INTERVALS_API_KEY=dummy-api-key \
    -e INTERVALS_ATHLETE_ID=0 \
    "$IMAGE" -m coach_mcp.server < /dev/null 2>&1 || true
)"
if ! grep -q "Starting Coach MCP Server on stdio" <<<"$stdio_output"; then
  echo "stdio startup check failed" >&2
  echo "$stdio_output" >&2
  exit 1
fi
echo "stdio startup check passed"

check_http_transport() {
  local transport="$1"
  local cid
  cid="$(
    "$RUNTIME" run -d --entrypoint python \
      -e MCP_TRANSPORT="$transport" \
      -e COACH_MCP_AUTH_TOKEN=dummy-auth-token \
      -e INTERVALS_API_KEY=dummy-api-key \
      -e INTERVALS_ATHLETE_ID=0 \
      "$IMAGE" -m coach_mcp.server
  )"
  local ready=0
  for _ in $(seq 1 30); do
    if "$RUNTIME" exec "$cid" python -m coach_mcp.healthcheck >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  if [[ "$ready" -ne 1 ]]; then
    echo "$transport healthcheck failed" >&2
    "$RUNTIME" logs "$cid" >&2 || true
    "$RUNTIME" rm -f "$cid" >/dev/null 2>&1 || true
    exit 1
  fi
  "$RUNTIME" rm -f "$cid" >/dev/null 2>&1 || true
  echo "$transport healthcheck passed"
}

check_http_transport sse
check_http_transport streamable-http
echo "image smoke checks passed"
