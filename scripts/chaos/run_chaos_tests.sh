#!/usr/bin/env bash
set -Eeuo pipefail

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.v9.yml}"
BASE_URL="${BASE_URL:-http://localhost}"
FIELD_ID="${FIELD_ID:-}"
TENANT_ID="${TENANT_ID:-}"
SAHOOL_JWT="${SAHOOL_JWT:-}"
CHAOS_WAIT_SECONDS="${CHAOS_WAIT_SECONDS:-15}"

if ! command -v docker >/dev/null 2>&1; then
  echo "docker is required for chaos tests." >&2
  exit 127
fi

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }
smoke() {
  BASE_URL="$BASE_URL" bash scripts/runtime_smoke.sh || return 1
}
restore_service() {
  local svc="$1"
  echo "[restore] starting $svc"
  compose up -d --no-deps "$svc"
  sleep "$CHAOS_WAIT_SECONDS"
}
# A failed stop can still leave a partially stopped service.
pending_restore=""
restore_on_exit() {
  if [[ -n "$pending_restore" ]]; then
    restore_service "$pending_restore"
  fi
}
trap restore_on_exit EXIT
running_services() {
  compose ps --status running --services
}
chaos_stop_start() {
  local svc="$1"
  echo "[chaos] stopping $svc"
  pending_restore="$svc"
  compose stop "$svc"
  sleep "$CHAOS_WAIT_SECONDS"
  local running
  running=$(running_services)
  if grep -Fxq "$svc" <<< "$running"; then
    echo "[fail] $svc did not stop" >&2
    exit 1
  fi
  echo "[chaos] checking degraded behavior after $svc stop"
  curl --max-time 10 -fsS "$BASE_URL/api/ai-agronomist/healthz" >/dev/null || true
  curl --max-time 10 -fsS "$BASE_URL/api/raster/healthz" >/dev/null || true
  restore_service "$svc"
  running=$(running_services)
  grep -Fxq "$svc" <<< "$running" || { echo "[fail] $svc did not recover" >&2; exit 1; }
  pending_restore=""
  echo "[chaos] checking recovery after $svc restart"
  smoke
}

compose config >/dev/null
compose ps
smoke

# Core dependency failures. These should degrade clearly and recover without cache/event corruption.
for svc in sahool-redis sahool-nats sahool-raster-service sahool-rag-retrieval sahool-knowledge-graph sahool-ai-agronomist; do
  running=$(running_services)
  if grep -Fxq "$svc" <<< "$running"; then
    chaos_stop_start "$svc"
  else
    echo "[fail] required service $svc not running" >&2
    exit 1
  fi
done

# After failures, verify outbox/recovery if credentials are supplied.
if [[ -n "$SAHOOL_JWT" ]]; then
  BASE_URL="$BASE_URL" SAHOOL_JWT="$SAHOOL_JWT" bash scripts/outbox_reliability_check.sh
fi

if [[ -n "$FIELD_ID" && -n "$TENANT_ID" && -n "$SAHOOL_JWT" ]]; then
  BASE_URL="$BASE_URL" FIELD_ID="$FIELD_ID" TENANT_ID="$TENANT_ID" SAHOOL_JWT="$SAHOOL_JWT" bash scripts/e2e/e2e_field_imagery_ai.sh
fi


BASE_URL="$BASE_URL" bash scripts/recovery/recovery_smoke.sh

echo "Chaos/recovery harness completed with blocking recovery checks. Review service logs for restart loops, 5xx spikes, and DLQ growth."
