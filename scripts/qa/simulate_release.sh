#!/usr/bin/env bash
# Synthetic data only. No external database or Redis URLs are accepted.
set -euo pipefail
if [[ ! "$0" -ef scripts/qa/simulate_release.sh ]]; then
  echo "Run this script from the repository root." >&2
  exit 2
fi
umask 077
case "$*" in
  "") pg_image=postgis/postgis:16-3.5@sha256:94146ac37bc61e2322f88016056c5920729cb8c64c8542ed590af8fc2abdac07 ;;
  --compose-db)
    pg_image=$(python - <<'PYTHON'
import re, yaml
from pathlib import Path
services = yaml.safe_load(Path("docker-compose.production.yml").read_text(encoding="utf-8"))["services"]
image = services["sahool-postgres"]["image"]
if not re.fullmatch(r"postgis/postgis:[0-9.-]+@sha256:[a-f0-9]{64}", image):
    raise SystemExit("expected a pinned PostGIS release")
print(image)
PYTHON
    ) ;;
  *) echo "usage: bash scripts/qa/simulate_release.sh [--compose-db]" >&2; exit 2 ;;
esac
echo "POSTGIS_IMAGE=$pg_image" >&2
tmp=$(mktemp -d)
pg=""
redis=""
cleanup(){
  if [[ -n "$pg" ]]; then docker rm -fv "$pg" >/dev/null; fi
  if [[ -n "$redis" ]]; then docker rm -fv "$redis" >/dev/null; fi
  rm -f "$tmp"/{env,db.log,redis.xml,redis.log}
  rmdir "$tmp"
}
trap cleanup EXIT
python - <<'PY' > "$tmp/env"
import secrets
for key in ("POSTGRES_PASSWORD","APP_DB_PASSWORD","JOBS_DB_PASSWORD","INGEST_DB_PASSWORD"):
    print(f"{key}={secrets.token_hex(24)}")
PY
pg=$(docker run --detach --env-file "$tmp/env" -e POSTGRES_USER=sim_owner -e POSTGRES_DB=sim_data \
  -p 127.0.0.1::5432 "$pg_image")
redis=$(docker run --detach -p 127.0.0.1::6379 redis:7-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe)
docker cp migrations "$pg:/migrations"
run_db(){
  docker exec "$pg" bash -ec 'export PGHOST=127.0.0.1 PGUSER=$POSTGRES_USER PGDATABASE=$POSTGRES_DB PGPASSWORD=$POSTGRES_PASSWORD SAHOOL_REQUIRE_COMPLETE_SCHEMA=1; exec bash -ec "$1"' bash "$1" >"$tmp/db.log" 2>&1 || {
    tail -8 "$tmp/db.log" >&2
    return 1
  }
  grep '^SCHEMA_INSPECTION status=PASS ' "$tmp/db.log" >&2
}
run_db 'SAHOOL_MIGRATE_APPLY=1 bash /migrations/apply_in_compose.sh'
export WEATHER_REDIS_INTEGRATION_URL="redis://$(docker port "$redis" 6379/tcp)/0"
python -m pytest -q services/weather-service/tests/test_weather_redis_live_optional.py --junitxml="$tmp/redis.xml" >"$tmp/redis.log" 2>&1 || { tail "$tmp/redis.log" >&2; exit 1; }
grep -q '1 passed' "$tmp/redis.log"
export SIM_PG_PORT
SIM_PG_PORT=$(docker port "$pg" 5432/tcp | cut -d: -f2)
set -a
source "$tmp/env"
set +a
result=$(PYTHONPATH=.:services/sahool-platform:services/weather-service python tests_v9/test_weather_release_scenario.py)
run_db 'SAHOOL_MIGRATE_APPLY=1 bash /migrations/apply_in_compose.sh'
run_db 'pg_dump -Fc -f /tmp/simulation.dump; createdb restored; pg_restore --exit-on-error -d restored /tmp/simulation.dump; PGDATABASE=restored bash /migrations/apply_in_compose.sh; test "$(psql -XAt -d restored -c "SELECT count(*) FROM weather_signals")" = 1'
printf '{"scope":"synthetic_only","redis":"passed","migration_replay":"passed","restore":"passed","scenario":%s}\n' "$result"
