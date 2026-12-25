#!/usr/bin/env bash
# Phase 1 rehearsal: copy the staging database into a private PostgreSQL inside this container and
# apply the waiting migrations to the COPY only.
#
# The source is read through sessions that the server itself holds read only. The copy listens on
# localhost, so no other service reaches it. Output is counts, names and times, never a row.
# This script never runs the migrator and never reads SAHOOL_MIGRATE_APPLY.
set -euo pipefail
export LC_ALL=C
: "${SRC_HOST:?}" "${SRC_USER:?}" "${SRC_PASSWORD:?}" "${SRC_DB:?}"
SRC_PORT="${SRC_PORT:-5432}"; KIT="${KIT_DIR:-/kit}"; WORK="${WORK_DIR:-/work}"; LPORT="${LOCAL_PORT:-5999}"; ROLE="${APP_ROLE:-sahool_app}"
[[ "$ROLE" =~ ^[a-z_]+$ ]] || { echo "REHEARSAL_STOP bad role"; exit 1; }
RUN="$WORK/run-$(date -u +%Y%m%dT%H%M%SZ)"; T="$RUN/tmp"; PGD="$RUN/pgdata"
mkdir -p "$T"; chmod 711 "$WORK" "$RUN"; chmod 700 "$T"
case "$SRC_HOST" in localhost|127.*|::1) [ "${ALLOW_LOCAL_SOURCE:-0}" = 1 ] || { echo "REHEARSAL_STOP source is local"; exit 1; };; esac
stop() { echo "REHEARSAL_STOP $*"; exit 1; }
trap 'echo "REHEARSAL_STOP line $LINENO (exit $?)"' ERR

src() { PGPASSWORD="$SRC_PASSWORD" PGCONNECT_TIMEOUT=20 PGAPPNAME=migration-rehearsal \
  PGOPTIONS="-c default_transaction_read_only=on -c idle_in_transaction_session_timeout=0 -c lock_timeout=10s" \
  "$@"; }
srcq() { src psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=terse -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -d "$SRC_DB" -qAt "$@"; }
loc() { env -u PGPASSWORD psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=terse -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal -qAt "$@"; }
# A failing statement can quote a row in DETAIL or CONTEXT, so only the terse ERROR line is shown,
# with anything between quotes or brackets after "Key" removed.
errline() { grep -m1 -E 'ERROR|FATAL|error:' "$1" | sed -E 's/Key .*//; s/invalid input.*/invalid input (value hidden)/' | cut -c1-240; }

echo "== 1. source is read only"
[ "$(srcq -c 'SHOW transaction_read_only')" = on ] || stop "the source session is not read only"
echo "source server $(srcq -c 'SHOW server_version_num'), size $(srcq -c 'SELECT pg_size_pretty(pg_database_size(current_database()))')"

echo "== 2. preflight on the source (counts only)"
srcq -f "$KIT/preflight.sql" > "$T/preflight" 2> "$T/err" || stop "preflight: $(errline "$T/err")"
cat "$T/preflight"
if grep -E '^blocker: ' "$T/preflight" | grep -vqE ': 0$'; then stop "a preflight blocker is not 0"; fi

echo "== 3. dump under one snapshot"
coproc HOLD { srcq 2>/dev/null; }
echo "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();" >&"${HOLD[1]}"
read -r SNAP <&"${HOLD[0]}"
[[ "$SNAP" =~ ^[0-9A-F-]+$ ]] || stop "no snapshot"
COUNTS="SELECT format('SELECT %L || ''|'' || count(*) FROM %I.%I', n.nspname||'.'||c.relname, n.nspname, c.relname)
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_%'
 AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e') ORDER BY 1"
{ echo "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '$SNAP'; SET LOCAL row_security=off;"
  srcq -c "$COUNTS" | sed 's/$/;/'; echo "COMMIT;"; } > "$T/count_src.sql"
t0=$(date +%s)
src pg_dump -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -d "$SRC_DB" -Fc --snapshot="$SNAP" --lock-wait-timeout=10s \
  -f "$RUN/staging.dump" 2> "$T/err" || stop "dump: $(errline "$T/err")"
srcq -f "$T/count_src.sql" | sort > "$RUN/counts.source"
echo "COMMIT; \\q" >&"${HOLD[1]}" || true
src pg_dumpall -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -l "$SRC_DB" --globals-only --no-role-passwords > "$T/globals.sql" 2> "$T/err" \
  || stop "roles: $(errline "$T/err")"
chmod 600 "$RUN/staging.dump"
echo "dump $(stat -c %s "$RUN/staging.dump") bytes in $(( $(date +%s)-t0 )) s, sha256 $(sha256sum "$RUN/staging.dump" | cut -d' ' -f1)"
echo "tables $(wc -l < "$RUN/counts.source"), rows $(awk -F'|' '{s+=$2} END{print s+0}' "$RUN/counts.source")"

echo "== 4. restore into the private copy"
chown -R postgres "$RUN"; as_pg() { if [ "$(id -u)" = 0 ]; then setpriv --reuid=postgres --regid=postgres --clear-groups env -u SRC_PASSWORD "$@"; else "$@"; fi; }
as_pg initdb -D "$PGD" -U "$SRC_USER" -A trust --encoding=UTF8 --locale=C.UTF-8 > "$T/initdb.log" 2>&1 || stop "initdb"
as_pg pg_ctl -D "$PGD" -w -t 60 -l "$T/server.log" \
  -o "-p $LPORT -c listen_addresses='' -c unix_socket_directories=$T -c unix_socket_permissions=0700 -c log_error_verbosity=terse -c log_min_error_statement=panic -c max_locks_per_transaction=1024 -c max_wal_size=2GB" start > /dev/null || stop "copy did not start"
trap 'as_pg pg_ctl -D "$PGD" -m fast -w stop >/dev/null 2>&1 || true' EXIT
grep -vE "^CREATE ROLE \"?$SRC_USER\"?;" "$T/globals.sql" > "$T/globals2.sql"
env -u PGPASSWORD psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=terse -q -h "$T" -p "$LPORT" -U "$SRC_USER" -d postgres -f "$T/globals2.sql" > /dev/null 2> "$T/err" || stop "roles: $(errline "$T/err")"
env -u PGPASSWORD createdb -h "$T" -p "$LPORT" -U "$SRC_USER" -T template0 rehearsal
t0=$(date +%s)
env -u PGPASSWORD pg_restore -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal --exit-on-error -j 2 "$RUN/staging.dump" > /dev/null 2> "$T/err" || stop "restore: $(errline "$T/err")"
loc -c "ANALYZE" 2>/dev/null
[ "$(loc -c "SELECT count(*) FROM pg_extension WHERE extname='postgis'")" = "$(srcq -c "SELECT count(*) FROM pg_extension WHERE extname='postgis'")" ] || stop "postgis differs"
count_copy() { { echo "SET row_security=off;"; loc -c "$COUNTS" | sed 's/$/;/'; } > "$T/c.sql"; loc -f "$T/c.sql" | sort; }
count_copy > "$RUN/counts.restored"
cmp -s "$RUN/counts.source" "$RUN/counts.restored" || { diff "$RUN/counts.source" "$RUN/counts.restored" | head -20; stop "the restored copy has other counts than the source"; }
echo "RESTORE_OK in $(( $(date +%s)-t0 )) s: every table has the source's row count"

isolation() { # as the restricted role: nothing without a tenant, nothing of another tenant with one
  sed "s/%ROLE%/$ROLE/g" "$KIT/isolation.sql" > "$T/iso.sql"; loc -f "$T/iso.sql" 2> "$T/err" | sort > "$T/iso" || stop "isolation $1: $(errline "$T/err")"
  grep '^fact' "$T/iso" | sed "s/^/$1 /"; grep -E '^(leak|open)' "$T/iso" > "$RUN/leaks.$1" || true
  echo "$1 leaks: $(grep -c '^leak' "$RUN/leaks.$1" || true)"; cat "$RUN/leaks.$1"
  grep '^hidden' "$T/iso" > "$RUN/hidden.$1" || true; echo "$1 tables that hide a tenant's own rows from this check: $(wc -l < "$RUN/hidden.$1")"; }
state() { loc -c "SELECT 'invalid indexes '||count(*) FROM pg_index WHERE NOT indisvalid" -c "SELECT 'constraints not validated '||count(*) FROM pg_constraint WHERE NOT convalidated" -c "SELECT 'tables with a tenant and no forced row security '||count(*) FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid AND a.attname='tenant_id' AND NOT a.attisdropped WHERE c.relkind='r' AND c.relnamespace='public'::regnamespace AND NOT (c.relrowsecurity AND c.relforcerowsecurity)"; }
schema() { env -u PGPASSWORD pg_dump -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal --schema-only | grep -vE '^(\\(un)?restrict|--)' | sha256sum | cut -d' ' -f1; }
echo "== 5. the copy before the migrations"; state | sed 's/^/before /'; isolation before

apply() { local n=0 a b f
  while read -r f; do [ -n "$f" ] || continue; a=$(date +%s%3N)
    env -u PGPASSWORD PGOPTIONS="-c client_min_messages=warning" psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=terse -q -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal -f "$KIT/migrations/$f" > /dev/null 2> "$T/err" || stop "$1 $f: $(errline "$T/err")"
    b=$(date +%s%3N); n=$((n+1)); echo "$1 ok $f $((b-a)) ms"; done < "$KIT/order.txt"; echo "$1: $n files"; }
echo "== 6. the waiting migrations, on the copy"; apply first
count_copy > "$RUN/counts.after"
awk -F'|' 'NR==FNR{a[$1]=$2;next} ($1 in a)&&a[$1]!=$2{print "CHANGED "$1" "a[$1]" -> "$2} !($1 in a){print "new table "$1" rows "$2}' "$RUN/counts.restored" "$RUN/counts.after" | tee "$T/delta"
comm -23 <(cut -d'|' -f1 "$RUN/counts.restored" | sort) <(cut -d'|' -f1 "$RUN/counts.after" | sort) | sed 's/^/CHANGED gone /' | tee -a "$T/delta"
! grep -q '^CHANGED' "$T/delta" || stop "an existing table has another row count"
S1=$(schema)
echo "== 7. the same migrations again"; apply second
count_copy > "$RUN/counts.again"; cmp -s "$RUN/counts.after" "$RUN/counts.again" || stop "a second run changed a row count"
[ "$S1" = "$(schema)" ] || stop "a second run changed the schema"
echo "second run changed nothing"
echo "== 8. the copy after the migrations"; state | sed 's/^/after /'; isolation after
new=$(comm -13 "$RUN/leaks.before" "$RUN/leaks.after"); [ -z "$new" ] || { echo "$new" | sed 's/^/NEW /'; stop "the migrations opened a leak"; }
new=$(comm -13 "$RUN/hidden.before" "$RUN/hidden.after"); [ -z "$new" ] || { echo "$new" | sed 's/^/NEW /'; stop "the migrations hid rows from their owner"; }
[ "$(srcq -c 'SHOW transaction_read_only')" = on ]
echo "REHEARSAL_PASS kept in $RUN"
