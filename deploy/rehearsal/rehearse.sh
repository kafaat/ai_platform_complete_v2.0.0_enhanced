#!/usr/bin/env bash
# Phase 1 rehearsal: copy the staging database into a private PostgreSQL inside this container and
# apply the waiting migrations to the COPY only.
#
# The source is read through sessions that the server itself holds read only, and its password is
# dropped before the first migration. The copy has no network listener. Output is counts, names,
# SQLSTATEs and times, never a value from a row. A log without REHEARSAL_PASS is a failure.
# This script never runs the migrator and never sets or reads SAHOOL_MIGRATE_APPLY.
set -Eeuo pipefail
export LC_ALL=C; umask 077; cd /
STAGING_ENVIRONMENT_ID=70cc51f8-b11f-4506-87b2-4b6615e472be
KIT="${KIT_DIR:-/kit}"; WORK="${WORK_DIR:-/work}"; REPO="${REPO_DIR:-/repo}"
BLOCKERS=7; FILES=34; NEW_TABLES=16; MIN_READ=100

if [ "$(id -u)" = 0 ]; then  # everything below runs as postgres
  mountpoint -q "$WORK" || { echo "REHEARSAL_STOP $WORK is not a mounted volume, the dump would be lost"; echo "REHEARSAL_FAILED exit 1"; exit 1; }
  chown postgres "$WORK"; chmod 700 "$WORK"
  exec setpriv --reuid=postgres --regid=postgres --clear-groups bash "$0"
fi
for v in $(compgen -e PG || true); do unset "$v"; done
PASS=0; T=""; PGD=""; RUN=""
stop() { echo "REHEARSAL_STOP $*"; exit 1; }
finish() { local rc=$?; trap - EXIT ERR
  if [ -n "$PGD" ] && [ -d "$PGD" ]; then pg_ctl -D "$PGD" -m immediate -w stop > /dev/null 2>&1 || true; rm -rf "$PGD"; fi
  if [ -n "$T" ]; then rm -rf "$T"; fi
  if [ -n "$RUN" ] && [ ! -e "$RUN/staging.dump" ]; then rm -rf "$RUN"; fi  # nothing was copied: the check may be repeated
  if [ "$PASS" = 1 ] && [ "$rc" = 0 ]; then echo "REHEARSAL_PASS"; else echo "REHEARSAL_FAILED exit $rc"; [ "$rc" != 0 ] || rc=1; fi; exit "$rc"; }
trap finish EXIT
trap 'echo "REHEARSAL_STOP unexpected failure at line $LINENO"' ERR

: "${SRC_HOST:?}" "${SRC_USER:?}" "${SRC_PASSWORD:?}" "${SRC_DB:?}"
SRC_PORT="${SRC_PORT:-5432}"; LPORT=5999; ROLE="${APP_ROLE:-sahool_app}"
[[ "$SRC_HOST" =~ ^[a-z0-9-]+(\.[a-z0-9-]+)*$ && "$SRC_DB" =~ ^[A-Za-z0-9_]+$ && "$SRC_PORT" =~ ^[0-9]+$ ]] || stop "bad source host, port or database name"
JOBS="${JOBS_ROLE:-sahool_jobs}"
[[ "$ROLE" =~ ^[a-z_]+$ && "$JOBS" =~ ^[a-z_]+$ && "$SRC_USER" =~ ^[A-Za-z0-9_]+$ ]] || stop "bad role name"
if [ "${REHEARSAL_TEST:-0}" = 1 ]; then [ "$SRC_HOST" = localhost ] || stop "test mode reads localhost only"
else
  [ "${RAILWAY_ENVIRONMENT_ID:-}" = "$STAGING_ENVIRONMENT_ID" ] || stop "this is not the staging environment"
  [[ "$SRC_HOST" == *.railway.internal ]] || stop "the source is not on this environment's private network"
fi
[ -s "$REPO/migrations/MANIFEST.txt" ] || stop "the manifest is missing"
[ "$(grep -c . "$KIT/order.txt")" = "$FILES" ] || stop "order.txt does not list $FILES files"
! compgen -G "$WORK/run-*" > /dev/null || stop "an earlier run is kept here; it is never overwritten or repeated by a restart"
RUN="$WORK/run-$(date -u +%Y%m%dT%H%M%SZ)"; T="$RUN/tmp"; PGD="$RUN/pgdata"; mkdir -p "$T"

src() { PGPASSWORD="$SRC_PASSWORD" PGCONNECT_TIMEOUT=20 PGAPPNAME=migration-rehearsal \
  PGOPTIONS="-c default_transaction_read_only=on -c lock_timeout=10s" timeout 30m "$@"; }
srcq() { src psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -d "$SRC_DB" -qAt "$@"; }
lpsql() { psql -X -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -h "$T" -p "$LPORT" -U "$SRC_USER" -q "$@"; }
loc() { lpsql -d rehearsal -At "$@"; }
# Where and which SQLSTATE; never the server's sentence, which can quote a value.
errline() { local l; l=$(grep -m1 -oE '(psql:[^ ]+:[0-9]+: )?(ERROR|FATAL): +[0-9A-Z]{5}' "$1" || grep -m1 -oE 'from TOC entry [0-9]+; [0-9]+ [0-9]+ [A-Z ]+' "$1" || true); echo "${l:-no SQLSTATE (connection, time limit or tool)}"; }
# The copy's own log starts each line with the SQLSTATE; a constraint's name is not a value.
copyerr() { echo "$(errline "$T/err") $(grep -E '^[0-9A-Z]{5} (ERROR|FATAL):' "$T/server.log" | tail -1 | cut -c1-5 || true) $(grep -m1 -oE 'constraint "[A-Za-z0-9_]+"' "$T/err" || true)"; }

echo "== 1. the source"
[ "$(srcq -c 'SHOW transaction_read_only' 2> "$T/err")" = on ] || stop "the source session is not read only: $(errline "$T/err")"
SIZE=$(srcq -c 'SELECT pg_database_size(current_database())'); FREE=$(df -B1 --output=avail "$WORK" | tail -1 | tr -d ' ')
NEED=$(( SIZE * 3 + ${SPACE_RESERVE_GB:-3} * 1024 * 1024 * 1024 ))
[ "$FREE" -ge "$NEED" ] || stop "not enough space: $((FREE/1048576)) MB free, $((NEED/1048576)) MB needed"
EXT="SELECT string_agg(extname||' '||extversion, ', ' ORDER BY extname) FROM pg_extension"
SRC_EXT=$(srcq -c "$EXT"); echo "server $(srcq -c 'SHOW server_version_num'), $((SIZE/1048576)) MB, extensions: $SRC_EXT"

# Whatever can act or connect out by itself would do so from the copy too, with this container's network.
OUT=$(srcq -c "SELECT (SELECT count(*) FROM pg_event_trigger) + (SELECT count(*) FROM pg_subscription)
 + (SELECT count(*) FROM pg_foreign_server) + (SELECT count(*) FROM pg_extension WHERE extname IN ('dblink','postgres_fdw'))
 + (SELECT count(*) FROM pg_language WHERE NOT lanpltrusted AND lanname NOT IN ('internal','c'))
 + (SELECT count(*) FROM pg_proc p JOIN pg_language l ON l.oid=p.prolang WHERE l.lanname='c' AND p.oid >= 16384
    AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid AND d.deptype='e'))" 2> "$T/err") \
  || stop "outgoing objects: $(errline "$T/err")"
echo "objects that could connect out or act by themselves: $OUT"; [ "$OUT" = 0 ] || stop "the source holds such objects"

# The last steps need both roles; a run cannot be repeated on the same volume, so ask before the dump.
[ "$(srcq -c "SELECT count(*) FROM pg_roles WHERE rolname='$ROLE' AND NOT rolsuper AND NOT rolbypassrls")" = 1 ] || stop "$ROLE is missing or not restricted"
[ "$(srcq -c "SELECT count(*) FROM pg_roles WHERE rolname='$JOBS'")" = 1 ] || stop "$JOBS is missing"

echo "== 2. preflight on the source (counts only)"
srcq -f "$KIT/preflight.sql" > "$T/preflight" 2> "$T/err" || stop "preflight: $(errline "$T/err")"
cat "$T/preflight"
[ "$(grep -c '^blocker: ' "$T/preflight")" = "$BLOCKERS" ] || stop "the preflight did not answer its $BLOCKERS questions"
[ "$(grep -cE '^blocker: .*: 0$' "$T/preflight")" = "$BLOCKERS" ] || stop "a preflight blocker is not 0"

echo "== 3. dump under one snapshot"
coproc HOLD { srcq 2>/dev/null; }
echo "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();" >&"${HOLD[1]}"
read -r -t 60 SNAP <&"${HOLD[0]}" || stop "no snapshot"
[[ "$SNAP" =~ ^[0-9A-F-]+$ ]] || stop "no snapshot"
COUNTS="SELECT format('SELECT %L || ''|'' || count(*) FROM %I.%I', n.nspname||'.'||c.relname, n.nspname, c.relname)
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE c.relkind='r' AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\_%'
 AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.deptype='e') ORDER BY 1"
{ echo "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET TRANSACTION SNAPSHOT '$SNAP'; SET LOCAL row_security=off;"
  srcq -c "$COUNTS" | sed 's/$/;/'; echo "COMMIT;"; } > "$T/count_src.sql"
t0=$(date +%s)
src pg_dump -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -d "$SRC_DB" -Fc --snapshot="$SNAP" --lock-wait-timeout=10s \
  -f "$RUN/staging.dump" 2> "$T/err" || stop "dump: $(errline "$T/err")"
srcq -f "$T/count_src.sql" 2> "$T/err" | sort > "$RUN/counts.source" || stop "counts: $(errline "$T/err")"
echo "COMMIT; \\q" >&"${HOLD[1]}" || true
src pg_dumpall -h "$SRC_HOST" -p "$SRC_PORT" -U "$SRC_USER" -l "$SRC_DB" --globals-only --no-role-passwords > "$RUN/roles.sql" 2> "$T/err" \
  || stop "roles: $(errline "$T/err")"
unset SRC_PASSWORD SRC_HOST SRC_PORT SRC_DB  # nothing after this line can reach the source
TABLES=$(wc -l < "$RUN/counts.source"); [ "$TABLES" -gt 0 ] || stop "no table was counted"
echo "dump $(stat -c %s "$RUN/staging.dump") bytes in $(( $(date +%s)-t0 )) s, sha256 $(sha256sum "$RUN/staging.dump" | cut -d' ' -f1)"
echo "tables $TABLES, rows $(awk -F'|' '{s+=$2} END{print s+0}' "$RUN/counts.source")"

echo "== 4. restore into the private copy"
initdb -D "$PGD" -U "$SRC_USER" -A trust --encoding=UTF8 --locale=C.UTF-8 > /dev/null 2>&1 || stop "initdb"
pg_ctl -D "$PGD" -w -t 60 -l "$T/server.log" \
  -o "-p $LPORT -c listen_addresses='' -c unix_socket_directories=$T -c unix_socket_permissions=0700 -c max_locks_per_transaction=1024 -c max_wal_size=1GB -c log_line_prefix='%e ' -c log_min_error_statement=panic" start > /dev/null 2>&1 || stop "the copy did not start"
grep -vE "^CREATE ROLE \"?$SRC_USER\"?;" "$RUN/roles.sql" > "$T/roles.sql"
lpsql -d postgres -f "$T/roles.sql" > /dev/null 2> "$T/err" || stop "roles: $(errline "$T/err")"
createdb -h "$T" -p "$LPORT" -U "$SRC_USER" -T template0 rehearsal
t0=$(date +%s)
pg_restore -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal --exit-on-error -j 2 "$RUN/staging.dump" > /dev/null 2> "$T/err" || stop "restore: $(copyerr)"
loc -c ANALYZE 2> /dev/null
COPY_EXT=$(loc -c "$EXT"); [ "$COPY_EXT" = "$SRC_EXT" ] || echo "note: extensions on the copy differ: $COPY_EXT"
count_copy() { { echo "SET row_security=off;"; loc -c "$COUNTS" | sed 's/$/;/'; } > "$T/c.sql"; loc -f "$T/c.sql" | sort; }
delta() { awk -F'|' 'NR==FNR{a[$1]=$2;next} {b[$1]=1} ($1 in a)&&a[$1]!=$2{print "CHANGED "$1" "a[$1]" -> "$2} !($1 in a){print "new table "$1" rows "$2} END{for(k in a) if(!(k in b)) print "CHANGED gone "k}' "$1" "$2"; }
count_copy > "$RUN/counts.restored"
delta "$RUN/counts.source" "$RUN/counts.restored" | head -20
cmp -s "$RUN/counts.source" "$RUN/counts.restored" || stop "the restored copy has other counts than the source"
echo "RESTORE_OK in $(( $(date +%s)-t0 )) s: all $TABLES tables have the source's row count"

[ "$(loc -c "SELECT count(*) FROM pg_roles WHERE rolname='$ROLE' AND NOT rolsuper AND NOT rolbypassrls")" = 1 ] || stop "$ROLE is missing or not restricted"
isolation() { # as the restricted role: nothing without a tenant, nothing of another tenant with one
  sed "s/%ROLE%/$ROLE/g" "$KIT/isolation.sql" > "$T/iso.sql"
  loc -f "$T/iso.sql" 2> "$T/err" | sort > "$T/iso" || stop "isolation $1: $(errline "$T/err")"
  local read completed; read=$(sed -n 's/^fact tables read: //p' "$T/iso"); completed=$(sed -n 's/^fact reads completed: //p' "$T/iso")
  grep '^fact' "$T/iso" | sed "s/^fact/$1/"
  [ "${read:-0}" -ge "$MIN_READ" ] && [ "${completed:-0}" -ge "$MIN_READ" ] || stop "isolation $1 checked fewer than $MIN_READ tables"
  grep -E '^(leak|open)' "$T/iso" > "$RUN/leaks.$1" || true; grep '^hidden' "$T/iso" > "$RUN/hidden.$1" || true
  echo "$1 leaks: $(grep -c '^leak' "$RUN/leaks.$1" || true)"; cat "$RUN/leaks.$1"
  echo "$1 tables that hide a tenant's own rows from this check: $(wc -l < "$RUN/hidden.$1")"
  if [ "$1" != before ]; then local new
    new=$(comm -13 "$RUN/leaks.before" "$RUN/leaks.$1"); [ -z "$new" ] || { echo "$new" | sed 's/^/NEW /'; stop "$1: a leak that was not there before"; }
    new=$(comm -13 "$RUN/hidden.before" "$RUN/hidden.$1"); [ -z "$new" ] || { echo "$new" | sed 's/^/NEW /'; stop "$1: rows hidden from their owner"; }
  fi; }
state() { loc -c "SELECT '$1 invalid indexes: '||count(*) FROM pg_index WHERE NOT indisvalid" -c "SELECT '$1 constraints not validated: '||count(*) FROM pg_constraint WHERE NOT convalidated"; }
schema() { pg_dump -h "$T" -p "$LPORT" -U "$SRC_USER" -d rehearsal --schema-only | grep -vE '^(\\(un)?restrict|--|$)' > "$1"; [ -s "$1" ] || stop "empty schema dump"; }

surface() { sed "s/%ROLE%/$ROLE/g; s/%JOBS%/$JOBS/g; s/%OWNER%/$SRC_USER/g" "$KIT/surface.sql" > "$T/surf.sql"; loc -f "$T/surf.sql" 2> "$T/err" | sort > "$1" || stop "surface: $(errline "$T/err")"; [ "$(wc -l < "$1")" -ge "$MIN_READ" ] || stop "the surface was not read"; }
content() { { echo "SET row_security=off; SET timezone='UTC';"; cat "$T/content.sql"; } > "$T/c2.sql"; loc -f "$T/c2.sql" 2> "$T/err" | sort > "$1" || stop "content: $(errline "$T/err")"; }
REVIEW=0
flag() { [ "$1" = replay ] || REVIEW=1; }  # replaying the whole manifest is not the plan: what it changes is printed, not refused
changed() { # what differs from before the files and is not in expected.txt; the run goes on and then fails
  surface "$T/surf.$1"
  # everything lost and everything new, but the rights on a new table: they follow the source's defaults and are listed as a fact
  { comm -23 "$RUN/surface.before" "$T/surf.$1" | sed -E 's/^((trigger|triggerfunction|default|policy|policyfunction|constraint|uniqueindex|definer|view|rule) .*) [0-9a-f]{32}$/\1/; s/^/lost /'
    comm -13 "$RUN/surface.before" "$T/surf.$1" | grep -vE "^right [a-z]+ ($NEW_RE) " | sed 's/^/new /'; } | sort > "$RUN/changes.$1" || true
  local odd; odd=$(comm -23 "$RUN/changes.$1" <(sed "s/^may //" "$KIT/expected.txt" | sort)); echo "$1: changes in columns, constraints, triggers, policies and rights: $(wc -l < "$RUN/changes.$1"), not expected: $(printf '%s' "$odd" | grep -c . || true)"
  [ -z "$odd" ] || { flag "$1"; echo "$odd" | sed "s/^/NOT EXPECTED $1: /"; }
  # "may": depends on the source's default rights, allowed and not required; a line that says something new must be there; what is lost depends on what the source had
  odd=$(comm -13 "$RUN/changes.$1" <(grep '^new ' "$KIT/expected.txt" | sort)); [ -z "$odd" ] || { flag "$1"; echo "$odd" | sed "s/^/MISSING $1: /"; }
  # a column with another type is compared; one that is gone cannot be
  if [ -n "$(comm -23 <(sed -n 's/^\(column [^ ]* [^ ]*\) .*/\1/p' "$RUN/surface.before" | sort) <(sed -n 's/^\(column [^ ]* [^ ]*\) .*/\1/p' "$T/surf.$1" | sort))" ]; then echo "content $1: not compared, a column is gone"; flag "$1"; return 0; fi
  content "$RUN/content.$1"; odd=$(comm -23 "$RUN/content.before" "$RUN/content.$1" | cut -d' ' -f2)
  while read -r x; do [ -n "$x" ] || continue
    if grep -qxF "content $1 $x" "$KIT/expected.txt"; then echo "$1: rows of $x changed, as expected"; else flag "$1"; echo "NOT EXPECTED $1: rows of $x hold other values"; fi; done <<< "$odd"
  grep -E "^right [a-z]+ ($NEW_RE) (UPDATE|DELETE)" "$T/surf.$1" | awk -v s="$1" '{k=$2" "$4; a[k]=a[k]" "$3} END {for (k in a) print s": new tables the "k"s:"a[k]}' | sort || true
  ! grep -E "^right [a-z]+ ($NEW_RE) TRUNCATE" "$T/surf.$1" | sed "s/^/NOT EXPECTED $1: new /" | grep . || flag "$1"
  ! grep -qE "^right public ($NEW_RE) " "$T/surf.$1" || { flag "$1"; echo "NOT EXPECTED $1: everybody has rights on a new table"; }
  for r in app jobs; do echo "$1: new tables $r cannot read until the rights are granted: $(grep -E "^rowsecurity ($NEW_RE) " "$T/surf.$1" | cut -d' ' -f2 | sort | comm -23 - <(sed -n "s/^right $r \([^ ]*\) SELECT/\1/p" "$T/surf.$1" | sort) | wc -l)"; done
  echo "$1: tables compared by content $(wc -l < "$RUN/content.before")"; }
echo "== 5. the copy before the migrations"; state before; isolation before
NEW_RE=$(sed -n 's/^new rowsecurity \([^ ]*\) .*/\1/p' "$KIT/expected.txt" | sort -u | paste -sd'|' | sed 's/\./\\./g'); [ -n "$NEW_RE" ] || stop "expected.txt names no new table"
loc -f "$KIT/content.sql" > "$T/content.sql" || stop "content"
surface "$RUN/surface.before"; content "$RUN/content.before"; echo "tables whose rows are digested: $(wc -l < "$RUN/content.before")"
OWNER=$(loc -c "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='public.recommendation_outcomes'::regclass")
[[ "$OWNER" =~ ^[A-Za-z0-9_]+$ ]] || stop "no owner of recommendation_outcomes"
echo "decision tables are owned by $OWNER (superuser or bypassrls: $(loc -c "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname='$OWNER'")); its migrator must be an owner that is neither"
if [ -n "$(loc -c "SELECT to_regclass('public.decision_service_schema_migrations')")" ]; then
  loc -c "SELECT version FROM public.decision_service_schema_migrations" | sort > "$T/done"
  echo "decision migrations recorded: $(wc -l < "$T/done"); not recorded: $(comm -13 "$T/done" <(sort "$KIT/decision.txt") | tr '\n' ' ')"
else echo "decision migrations recorded: no ledger table in this database"; fi

apply() { local n=0 a b f as
  while read -r f; do as="$SRC_USER"; [ "${f#0}" = "$f" ] || as="$OWNER"  # decision files as the tables' owner
    a=$(date +%s%3N)
    PGOPTIONS="-c client_min_messages=warning -c role=$as" lpsql -d rehearsal -f "$KIT/migrations/$f" > /dev/null 2> "$T/err" || stop "$1 $f as $as: $(errline "$T/err")"
    b=$(date +%s%3N); n=$((n+1)); echo "$1 ok $f as $as $((b-a)) ms"; done < "$KIT/order.txt"
  [ "$n" = "$FILES" ] || stop "$1: $n files instead of $FILES"; echo "$1: $n files"; }
echo "== 6. the waiting migrations, on the copy"; apply first
count_copy > "$RUN/counts.after"; delta "$RUN/counts.restored" "$RUN/counts.after" | sort | tee "$T/delta"
! grep -q '^CHANGED' "$T/delta" || stop "an existing table has another row count"
[ "$(grep -c '^new table' "$T/delta")" = "$NEW_TABLES" ] || stop "not $NEW_TABLES new tables"
schema "$T/s1"
echo "== 7. the same migrations again"; apply second
count_copy > "$RUN/counts.again"; cmp -s "$RUN/counts.after" "$RUN/counts.again" || stop "a second run changed a row count"
schema "$T/s2"; cmp -s "$T/s1" "$T/s2" || stop "a second run changed the schema"
echo "second run changed nothing"
echo "== 8. the copy after the migrations"; state after; isolation after; changed after

seeded() { # two tenants with one row each in the new, empty tables; rolled back
  sed "s/%ROLE%/$ROLE/g" "$KIT/seed.sql" > "$T/seed.sql"
  loc -f "$T/seed.sql" 2> "$T/err" | sort > "$T/seed" || stop "seed $1: $(errline "$T/err")"; sed "s/^/$1 /" "$T/seed"
  ! grep -qE '^seeded (LEAK|HIDDEN|UNKNOWN)' "$T/seed" || stop "$1: a new table does not keep tenants apart"
  [ "$(grep -c '^seeded apart' "$T/seed")" = "$NEW_TABLES" ] || stop "$1: not all $NEW_TABLES new tables were shown to keep tenants apart"; }
echo "== 9. two tenants in the new tables"; seeded after

echo "== 10. every file of the manifest again, as a full migrator run would"
n=0; t0=$(date +%s)
while read -r f; do PGOPTIONS="-c client_min_messages=warning" lpsql -d rehearsal -f "$REPO/migrations/$f" > /dev/null 2> "$T/err" || stop "replay $f: $(errline "$T/err")"; n=$((n+1))
done < <(grep -vE '^\s*(#|$)' "$REPO/migrations/MANIFEST.txt")
[ "$n" -gt 300 ] || stop "the manifest replay ran only $n files"
echo "replay ok: $n files in $(( $(date +%s)-t0 )) s"
count_copy > "$RUN/counts.replay"; delta "$RUN/counts.after" "$RUN/counts.replay" | sort | sed 's/^/replay /'
schema "$T/s3"; { diff "$T/s2" "$T/s3" || true; } | grep -E '^[<>]' > "$T/sd" || true
echo "schema lines the replay changes: $(wc -l < "$T/sd")"; grep -E '^[<>] (CREATE|ALTER|GRANT|REVOKE|DROP)' "$T/sd" | cut -c1-150 | head -40 || true
state replay; isolation replay; seeded replay; changed replay
echo "== 11. the platform's own logins, as the migrator provisions them after the files"
for i in first second; do  # throwaway passwords: the copy has no network listener and is removed at the end
  PLATFORM_DB_PASSWORD=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n') PLATFORM_JOBS_DB_PASSWORD=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n') \
    lpsql -d rehearsal -v platform_enabled=true -v platform_jobs_enabled=true -v revoke_direct_imagery_writes=false \
    -v allow_imagery_write_rollback=false -v app_role="$ROLE" -v jobs_role="$JOBS" -v dbname=rehearsal \
    < "$REPO/migrations/helpers/provision_platform_roles.psql" > /dev/null 2> "$T/err" || stop "provision $i: $(copyerr)"
done
[ "$(loc -c "SELECT count(*) FROM pg_roles WHERE rolname IN ('sahool_platform','sahool_platform_jobs') AND rolcanlogin AND NOT rolsuper")" = 2 ] || stop "the platform logins are not both ready"
ROLE=sahool_platform; [ "$(loc -c "SELECT count(*) FROM pg_roles WHERE rolname='$ROLE' AND rolbypassrls")" = 0 ] || stop "$ROLE bypasses row security"
echo "both platform logins are ready; $ROLE does not bypass row security"; seeded platform
[ "$REVIEW" = 0 ] || stop "changes above were not expected"
echo "kept in $RUN: the dump, the roles without passwords, and the counts"
PASS=1
