#!/usr/bin/env bash
# Exercise the shipped logical backup and restore scripts in a disposable, offline database.
# No host database connection, credentials or archives are accepted.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
container=$(docker run --rm -d --network none --tmpfs /var/lib/postgresql/data:rw \
  -e POSTGRES_HOST_AUTH_METHOD=trust postgis/postgis:15-3.4)
trap 'docker stop -t 2 "$container" >/dev/null' EXIT
for i in {1..60}; do
  if docker exec "$container" pg_isready -U postgres -h 127.0.0.1 >/dev/null; then break; fi
  sleep 1
done
docker exec "$container" mkdir -p /tmp/drill/lib
docker cp "$root/scripts/backup_postgres.sh" "$container:/tmp/drill/"
docker cp "$root/scripts/restore_postgres.sh" "$container:/tmp/drill/"
docker cp "$root/scripts/lib/pg_conn_defaults.sh" "$container:/tmp/drill/lib/"
docker exec -i "$container" bash -se <<'DRILL'
set -euo pipefail
export PGUSER=postgres PGHOST=127.0.0.1 BACKUP_DIR=/tmp/archives BACKUP_REMOTE_MODE=local
createdb source_drill
createdb restored_drill
export PGDATABASE=source_drill
psql -X -q -v ON_ERROR_STOP=1 <<'SQL'
CREATE EXTENSION postgis;
CREATE ROLE drill_reader NOLOGIN NOSUPERUSER NOBYPASSRLS;
CREATE TABLE recovery_sample (tenant text NOT NULL, event_id uuid PRIMARY KEY, amount numeric NOT NULL, point geometry(Point, 4326));
INSERT INTO recovery_sample VALUES
  ('farm-a','184c367f-7b24-44d9-9899-a97ebb8ccae0',5.25,ST_SetSRID(ST_MakePoint(45,15),4326)),
  ('farm-b','59ad6800-2224-4b96-a30e-e0dbb88181c2',9.25,ST_SetSRID(ST_MakePoint(46,16),4326));
ALTER TABLE recovery_sample ENABLE ROW LEVEL SECURITY;
ALTER TABLE recovery_sample FORCE ROW LEVEL SECURITY;
CREATE POLICY isolate_samples ON recovery_sample USING (tenant=current_setting('drill.tenant',true));
SQL
snapshot() {
  psql -X -qAt -v ON_ERROR_STOP=1 -c "SELECT tenant, event_id, amount, ST_AsEWKT(point) FROM recovery_sample ORDER BY event_id"
}
before=$(snapshot)
bash /tmp/drill/backup_postgres.sh full
archives=("$BACKUP_DIR"/full/*.dump)
test "${#archives[@]}" = 1
export PGDATABASE=restored_drill
bash /tmp/drill/restore_postgres.sh "${archives[0]}" --force >/tmp/restore.log 2>&1 || { tail -18 /tmp/restore.log; exit 1; }
test "$(snapshot)" = "$before"
# Archives omit grants by design. Provision only the verifier's read access.
psql -X -q -v ON_ERROR_STOP=1 -c 'GRANT SELECT ON recovery_sample TO drill_reader'
test "$(psql -X -qAt -v ON_ERROR_STOP=1 -c "SET ROLE drill_reader; SELECT count(*) FROM recovery_sample")" = 0
test "$(psql -X -qAt -v ON_ERROR_STOP=1 -c "SET ROLE drill_reader; SET drill.tenant='farm-a'; SELECT amount FROM recovery_sample")" = 5.25
test "$(psql -X -qAt -v ON_ERROR_STOP=1 -c "SET ROLE drill_reader; SET drill.tenant='farm-b'; SELECT amount FROM recovery_sample")" = 9.25
test "$(psql -X -qAt -v ON_ERROR_STOP=1 -c "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid='recovery_sample'::regclass")" = t
echo 'PASS: isolated logical restore, geometry, both tenants, empty context and forced RLS'
DRILL
