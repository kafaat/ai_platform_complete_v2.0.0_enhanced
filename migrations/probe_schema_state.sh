#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════
# probe_schema_state.sh — قراءةٌ فقط: هويّةُ القاعدة وحالةُ المخطَّط مقابل MANIFEST.
#
# MIGRATION-STATE-IN-PRODUCTION-IS-UNREAD-01: المُهاجرُ بلا جدول schema_migrations —
# يُعيد تطبيقَ MANIFEST كلَّه (idempotent)، فحالةُ الهجرات تُستدَلّ من كائنات المخطَّط.
# هذا السكربت يستخرج من ملفّات MANIFEST (بترتيبها) كلَّ `CREATE TABLE IF NOT EXISTS <t>`
# و`ALTER TABLE <t> ADD COLUMN IF NOT EXISTS <c>` ويسأل القاعدة عمّا هو موجود، ثمّ يسمّي
# **أوّلَ ملفٍّ في MANIFEST له كائنٌ غائب** — مؤشّرَ الحالة الجزئيّة (المُشغِّلُ يقف عند
# أوّل خطأ بـON_ERROR_STOP فما قبل أوّل غائبٍ مطبَّقٌ مرجَّحاً، وما بعده لا).
#
# لا يكتب شيئاً: الجلسةُ كلُّها `default_transaction_read_only=on` وتُؤكَّد من الخادم.
#
# **العقد (مراجعةُ المالك 2026-10-10):** السطرُ الآليّ الأخير
#   SCHEMA_INSPECTION status=PASS|INCOMPLETE|ERROR read_only=true manifest_sha256=… files_parsed=…
#     expected_tables=… present_tables=… expected_columns=… present_columns=… first_missing=<file|none>
# PASS = اكتملت قراءةُ **كلّ** ملفّات MANIFEST وكلُّ المتوقَّع موجود؛ INCOMPLETE = اكتملت القراءة
# وبعضُ المتوقَّع غائب؛ ERROR = تعذّر الاتّصالُ أو التحليل (ملفٌّ غيرُ مقروء، MANIFEST فارغ، عدٌّ
# لا يطابق) ⇒ **لا** يُصدَر `readable=true` ولا PASS جزئيّ، والخروج 3. PASS يعني اكتمالَ نطاق
# الفحص المُعلَن فقط (الجداولُ والأعمدة) لا اعتمادَ القاعدة للإنتاج.
# `SCHEMA_STATE …` يُطبَع أيضاً للتوافق مع القرّاء الأقدم.
# Before those two lines, `SCHEMA_CATALOG file=… table=… rls=… force_rls=… policies=… triggers=… grants=…` per table
# of the catalog files (default: the highest-numbered vNNN in MANIFEST that creates a table;
# PROBE_CATALOG_FILES overrides) and
# one `SCHEMA_CATALOG_SUMMARY status=READ|ERROR … scope=informational_not_gating`. Never changes the verdict.
#
# المتغيّرات: PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE (أو PROBE_PGUSER/PROBE_PGPASSWORD
# لدورٍ أدنى صلاحيّةً)، MIG_DIR (افتراضيّ /migrations).
# ══════════════════════════════════════════════════════════════════
set -euo pipefail

MIG_DIR="${MIG_DIR:-/migrations}"
PROBE_USER="${PROBE_PGUSER:-$PGUSER}"
PROBE_PASSWORD="${PROBE_PGPASSWORD:-${PGPASSWORD:-}}"
# يُسجَّل توريثُ PGOPTIONS كحالةٍ (yes/no) لا كقيمة — قد تحمل البيئةُ مستقبلاً ما لا يُنشَر (مراجعة المالك 2026-10-11).
PGOPTIONS_INHERITED=no; [ -n "${PGOPTIONS:-}" ] && PGOPTIONS_INHERITED=yes
export PGOPTIONS="-c default_transaction_read_only=on ${PGOPTIONS:-}"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# read_only يبقى unknown حتّى يؤكّده الخادم (مراجعةُ المالك الرابعة 2026-10-10): خطأٌ قبل الاتّصال لا
# يدّعي جلسةً لم تُنشأ؛ وجلسةٌ أنكرت read-only تُعلَن false.
READ_ONLY=unknown
fail() { # $1 = reason, $2.. = extra key=value
  echo "SCHEMA_INSPECTION status=ERROR read_only=${READ_ONLY} reason=$1 ${*:2}" >&2
  echo "SCHEMA_STATE readable=false reason=$1" >&2
  exit 3
}

# القراءةُ-فقط تُفرَض داخل الجلسة بـSET لا عبر PGOPTIONS وحدها: عميلُ CI (psql مُوفَّر من صورة) لا يمرّر
# PGOPTIONS فأنكر الخادمُ read-only في التشغيل 38092839653 — والأوامرُ المتعدّدة -c تعمل في جلسةٍ واحدة.
# وكلُّ استعلامِ فحصٍ يُنفَّذ داخل معاملة `BEGIN READ ONLY` صريحة، في الاتّصال نفسِه، يؤكّدها الخادمُ بسطرٍ أوّل
# `RO_CONFIRMED=<transaction_read_only> pgoptions_honored=<default_transaction_read_only>` قبل أيّ SET (فتكشف
# القيمةُ الثانية هل مرّر العميلُ PGOPTIONS أم أسقطه) — ولا يُقرأ ناتجٌ ما لم تكن الأولى on (تنبيه Gap Watch 2026-10-11).
# ON_ERROR_STOP مع أوامر -c متعدّدة: أيُّ خطأ SQL في الوسط ⇒ خروج 1 (مقيس على PG16: استعلامٌ خاطئ ⇒ 1؛
# CREATE TABLE داخل READ ONLY ⇒ "cannot execute CREATE TABLE in a read-only transaction" وخروج 1).
probe_sql() {
  PGPASSWORD="$PROBE_PASSWORD" psql -X -v ON_ERROR_STOP=1 -h "$PGHOST" -p "${PGPORT:-5432}" \
    -U "$PROBE_USER" -d "$PGDATABASE" -At -F '|' -q \
    -c "BEGIN READ ONLY" \
    -c "SELECT 'RO_CONFIRMED=' || current_setting('transaction_read_only') || ' pgoptions_honored=' || current_setting('default_transaction_read_only')" \
    -c "SET SESSION default_transaction_read_only = on" \
    "$@" \
    -c "COMMIT"
}
PGOPTIONS_HONORED=unknown
# يرفض ناتجَ استعلامٍ لم يؤكّد الخادمُ معاملتَه read-only — غياباً أو قيمةً أخرى أو ناتجاً فارغاً/مشوَّهاً —
# ويُسجّل القيمةَ المرصودة وحالةَ PGOPTIONS (توريثاً وتكريماً من الخادم) بلا طباعة قيمته.
require_ro() { # $1 = ناتجُ probe_sql كاملاً
  local first="${1%%$'\n'*}" ro="" po=""
  case "$first" in
    "RO_CONFIRMED="*) ro="${first#RO_CONFIRMED=}"; ro="${ro%% *}"; po="${first#*pgoptions_honored=}"; [ "$po" = "$first" ] && po="";;
  esac
  PGOPTIONS_HONORED="${po:-unknown}"
  [ "$ro" = "on" ] && [ "$first" = "RO_CONFIRMED=on pgoptions_honored=${po}" ] && [ -n "$po" ] && return 0
  READ_ONLY=false
  fail session_not_read_only "observed_transaction_read_only=${ro:-<none>} pgoptions_inherited=${PGOPTIONS_INHERITED} pgoptions_honored_by_server=${PGOPTIONS_HONORED}"
}
strip_first_line() { local rest="${1#*$'\n'}"; [ "$rest" = "$1" ] && rest=""; printf '%s' "$rest"; }

# ── ١) MANIFEST: قائمةٌ في ملفٍّ (لا process substitution — فشلُ المُنتِج لا ينتقل إلى الحلقة) ──
[ -r "$MIG_DIR/MANIFEST.txt" ] || fail manifest_unreadable "path=$MIG_DIR/MANIFEST.txt"
grep -vE '^\s*#|^\s*$' "$MIG_DIR/MANIFEST.txt" > "$WORK/files" || true
n_files=$(wc -l < "$WORK/files" | tr -d ' ')
[ "$n_files" -gt 0 ] || fail manifest_empty
manifest_sha256="$(sha256sum "$MIG_DIR/MANIFEST.txt" 2>/dev/null | cut -d' ' -f1 || echo unavailable)"

# ── ٢) المتوقَّع (file|kind|table|column) بترتيب MANIFEST ثمّ ترتيب الأسطر؛ كلُّ ملفٍّ يُعَدّ عند قراءته ──
: > "$WORK/expected"
parsed=0
while IFS= read -r f; do
  [ -r "$MIG_DIR/$f" ] || fail manifest_file_unreadable "file=$f files_parsed=$parsed"
  # grep بلا مطابقةٍ يُعيد 1 — ليس خطأً (ملفٌّ بلا جداول/أعمدة جديدة)؛ غيرُ ذلك (≥2) خطأُ قراءة.
  # الأسطرُ تُسطَّح أوّلاً: ٥٢ عبارةَ ADD COLUMN في MANIFEST تمتدّ على سطرين (ALTER TABLE x ⏎ ADD COLUMN …)
  # وكان grep السطريّ يُسقطها (127 بدل 179) — القياسُ يطابق الآن الجردَ المرجعيّ.
  tr '\n' ' ' < "$MIG_DIR/$f" > "$WORK/flat" || fail parse_failed "file=$f"
  grep -ioE 'CREATE TABLE IF NOT EXISTS\s+[a-z0-9_]+' "$WORK/flat" > "$WORK/t" || [ $? -eq 1 ] || fail parse_failed "file=$f"
  grep -ioE 'ALTER TABLE\s+(public\.)?[a-z0-9_]+\s+ADD COLUMN IF NOT EXISTS\s+[a-z0-9_]+' "$WORK/flat" > "$WORK/c" || [ $? -eq 1 ] || fail parse_failed "file=$f"
  awk -v f="$f" '{print f"|table|"tolower($NF)"|"}' "$WORK/t" >> "$WORK/expected"
  awk -v f="$f" '{tbl=tolower($3); sub(/^public\./,"",tbl); print f"|column|"tbl"|"tolower($NF)}' "$WORK/c" >> "$WORK/expected"
  parsed=$((parsed + 1))
done < "$WORK/files"
[ "$parsed" -eq "$n_files" ] || fail manifest_incompletely_parsed "files_parsed=$parsed files=$n_files"

n_tables=$(grep -c '|table|' "$WORK/expected" || true)
n_columns=$(grep -c '|column|' "$WORK/expected" || true)

# ── ٢ب) عقدُ الحدّ الأدنى (مراجعةُ المالك الرابعة): ملفٌّ بجوار MANIFEST يربط بصمتَه بأقلّ عددٍ معتمدٍ من
# الكائنات المستخرَجة؛ فلا يُصدَر PASS على تحليلٍ أخرج صفراً (ملفّاتٌ لا تطابق الأنماط) ولا على MANIFEST
# غيرِ الذي كُتب له العقد. الإنتاجُ: schema_probe_contract.env المُولَّد من MANIFEST الحاليّ ويحرسه اختبار.
CONTRACT="$MIG_DIR/schema_probe_contract.env"
[ -r "$CONTRACT" ] || fail contract_missing "path=$CONTRACT"
c_sha="$(grep -oE '^MANIFEST_SHA256=[0-9a-f]{64}$' "$CONTRACT" | cut -d= -f2 || true)"
c_tables="$(grep -oE '^MIN_TABLES=[0-9]+$' "$CONTRACT" | cut -d= -f2 || true)"
c_columns="$(grep -oE '^MIN_COLUMNS=[0-9]+$' "$CONTRACT" | cut -d= -f2 || true)"
[ -n "$c_sha" ] && [ -n "$c_tables" ] && [ -n "$c_columns" ] || fail contract_malformed "path=$CONTRACT"
[ "$c_sha" = "$manifest_sha256" ] || fail manifest_contract_mismatch "contract_sha256=${c_sha:0:12} manifest_sha256=${manifest_sha256:0:12}"
[ $((n_tables + n_columns)) -gt 0 ] || fail no_objects_extracted "files_parsed=$parsed"
[ "$n_tables" -ge "$c_tables" ] && [ "$n_columns" -ge "$c_columns" ] \
  || fail objects_below_contract "extracted_tables=$n_tables min_tables=$c_tables extracted_columns=$n_columns min_columns=$c_columns"

# ── ٣) الهويّة، والجلسةُ read-only مؤكَّدةٌ من الخادم ──
echo "─ قراءةُ هويّة القاعدة (read-only) ${PGHOST}:${PGPORT:-5432}/${PGDATABASE} كـ${PROBE_USER} ─"
identity="$(probe_sql -c "SELECT current_setting('transaction_read_only'), version(), current_database(), current_user, inet_server_addr(), (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)")" \
  || fail connect_or_query_failed "host=${PGHOST}:${PGPORT:-5432}"
require_ro "$identity"
identity="$(strip_first_line "$identity")"
IFS='|' read -r ro version database user addr super <<<"$identity"
[ "$ro" = "on" ] || { READ_ONLY=false; fail session_not_read_only "observed_transaction_read_only=${ro:-<none>} pgoptions_inherited=${PGOPTIONS_INHERITED} pgoptions_honored_by_server=${PGOPTIONS_HONORED}"; }
READ_ONLY=true
echo "  transaction_read_only=${ro} · ${version%%,*} · db=${database} · user=${user} (super=${super}) · server=${addr:-local} · pgoptions_inherited=${PGOPTIONS_INHERITED} pgoptions_honored_by_server=${PGOPTIONS_HONORED}"
echo "─ المتوقَّع من MANIFEST (${n_files} ملفّاً، كلُّها قُرئت؛ sha256=${manifest_sha256:0:12}…): ${n_tables} جدولاً · ${n_columns} عموداً ─"

# ── ٤) الغائب: استعلامٌ واحد؛ المعرّفاتُ من [a-z0-9_] فقط بالبناء أعلاه ──
values="$(awk -F'|' 'NF>=4 {printf "(%d,'"'"'%s'"'"','"'"'%s'"'"','"'"'%s'"'"','"'"'%s'"'"'),", NR, $1, $2, $3, $4}' "$WORK/expected")"
values="${values%,}"
missing=""
if [ -n "$values" ]; then
  missing="$(probe_sql -c "
WITH expected(ord, file, kind, tbl, col) AS (VALUES ${values})
SELECT ord, file, kind, tbl, col FROM expected e
WHERE (kind = 'table'  AND to_regclass('public.' || tbl) IS NULL)
   OR (kind = 'column' AND NOT EXISTS (
         SELECT 1 FROM information_schema.columns c
         WHERE c.table_schema = 'public' AND c.table_name = e.tbl AND c.column_name = e.col))
ORDER BY ord")" || fail presence_query_failed
  require_ro "$missing"
  missing="$(strip_first_line "$missing")"
fi

m_tables=$(printf '%s\n' "$missing" | grep -c '|table|' || true)
m_columns=$(printf '%s\n' "$missing" | grep -c '|column|' || true)
# No pipe from printf into head under pipefail: head exits early, printf takes SIGPIPE and the probe
# dies with 141 (SCHEMA-PROBE-SIGPIPE-141-01). Take the first line by expansion instead.
first_missing_line="${missing%%$'\n'*}"
first_missing="$(cut -d'|' -f2 <<<"$first_missing_line")"
if [ -n "$missing" ]; then
  echo "─ كائناتٌ غائبة (${m_tables} جدولاً · ${m_columns} عموداً) — أوّلُها في ترتيب MANIFEST: ${first_missing} ─"
  awk -F'|' 'NR<=20 {printf "  ✗ %s: %s %s%s\n", $2, $3, $4, ($5==""?"":"."$5)}' <<<"$missing"
  [ "$(printf '%s\n' "$missing" | wc -l)" -gt 20 ] && echo "  … (الباقي محذوف من العرض لا من العدّ)"
  status=INCOMPLETE
else
  echo "  ✓ كلُّ الجداول والأعمدة المتوقَّعة موجودة."
  status=PASS
fi
# ── ٥) Catalog facts for the newest migration's tables (owner decision 2026-11-24, v289 on staging) ──
# Presence of tables and columns does not show that a migration's row-level security, policies or
# triggers are in place. For the tables created by the catalog files, print what the server's own
# catalog says: relrowsecurity, relforcerowsecurity, policy name:cmd:mode, trigger name:tgenabled and the
# table-level grants other than the owner's (role:PRIV|PRIV from relacl; none = owner-only defaults;
# column grants and grant options are not shown). Names have | , : = and whitespace replaced by ?.
# The files default to the highest-numbered vNNN migration in MANIFEST that creates a table (not the
# last line: MANIFEST re-runs older files after it); PROBE_CATALOG_FILES (comma-separated MANIFEST
# names) overrides.
# This section is informational: it never changes status, the contract or the exit code, and it reads
# in the same server-confirmed read-only transaction as every other query here. A query that fails
# reports SCHEMA_CATALOG_SUMMARY status=ERROR and the probe carries on.
# polcmd: r=SELECT a=INSERT w=UPDATE d=DELETE *=ALL. tgenabled: O=origin A=always R=replica D=disabled.
catalog_status=READ
catalog_reason=""
catalog_files="${PROBE_CATALOG_FILES:-}"
catalog_files="${catalog_files//[[:space:]]/}"
# Drop empty and repeated entries, keeping the order given. Pure bash: the migrator image is
# Alpine, so no reliance on GNU or BusyBox paste/tr behaviour.
catalog_clean=""
IFS=',' read -r -a catalog_raw <<<"$catalog_files"
for cf in "${catalog_raw[@]}"; do
  [ -n "$cf" ] || continue
  case ",${catalog_clean}," in *",${cf},"*) continue;; esac
  catalog_clean="${catalog_clean:+${catalog_clean},}${cf}"
done
catalog_files="$catalog_clean"
if [ -z "$catalog_files" ]; then
  # The newest numbered migration that creates a table. A trigger- or function-only migration
  # (v290 adds one trigger to v289's outbox) has no table rows, so it would print tables=0; its
  # trigger shows on the creating migration's row instead.
  catalog_files="$(awk -F'|' '$2=="table" {print $1}' "$WORK/expected" | sed -nE 's/^v([0-9]+)_[A-Za-z0-9_]+\.sql$/\1 &/p' | sort -n -k1,1 | tail -n 1 | cut -d' ' -f2)"
fi
: > "$WORK/catalog_tables"
IFS=',' read -r -a catalog_list <<<"$catalog_files"
for cf in "${catalog_list[@]}"; do
  [ -n "$cf" ] || continue
  if ! grep -qxF -- "$cf" "$WORK/files"; then
    catalog_status=ERROR; catalog_reason="file_not_in_manifest:${cf//[^A-Za-z0-9_.]/?}"; break
  fi
  awk -F'|' -v f="$cf" '$1==f && $2=="table" {print $1"|"$3}' "$WORK/expected" >> "$WORK/catalog_tables"
done
n_catalog=0; n_catalog_present=0; n_catalog_forced=0
if [ "$catalog_status" = READ ] && [ -s "$WORK/catalog_tables" ]; then
  cvalues="$(awk -F'|' '{printf "(%d,'"'"'%s'"'"','"'"'%s'"'"'),", NR, $1, $2}' "$WORK/catalog_tables")"
  cvalues="${cvalues%,}"
  if catalog="$(probe_sql -c "
WITH t(ord, file, tbl) AS (VALUES ${cvalues})
SELECT t.file, t.tbl,
       COALESCE(c.relrowsecurity::text, 'absent'),
       COALESCE(c.relforcerowsecurity::text, 'absent'),
       COALESCE((SELECT string_agg(regexp_replace(p.polname, '[|,:[:space:]=]', '?', 'g') || ':' || p.polcmd::text || ':'
                                   || CASE WHEN p.polpermissive THEN 'permissive' ELSE 'restrictive' END,
                                   ',' ORDER BY p.polname)
                 FROM pg_policy p WHERE p.polrelid = c.oid), 'none'),
       COALESCE((SELECT string_agg(regexp_replace(g.tgname, '[|,:[:space:]=]', '?', 'g') || ':' || g.tgenabled::text, ',' ORDER BY g.tgname)
                 FROM pg_trigger g WHERE g.tgrelid = c.oid AND NOT g.tgisinternal), 'none'),
       COALESCE((SELECT string_agg(r.who || ':' || r.privs, ',' ORDER BY r.who COLLATE \"C\", r.privs COLLATE \"C\")
                 FROM (SELECT regexp_replace(CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
                                             '[|,:[:space:]=]', '?', 'g') AS who,
                              string_agg(DISTINCT a.privilege_type, '|' ORDER BY a.privilege_type) AS privs
                       FROM aclexplode(c.relacl) a WHERE a.grantee <> c.relowner GROUP BY a.grantee) r), 'none')
FROM t LEFT JOIN pg_class c ON c.oid = to_regclass('public.' || t.tbl)
ORDER BY t.ord")"; then
    require_ro "$catalog"
    catalog="$(strip_first_line "$catalog")"
    while IFS='|' read -r c_file c_tbl c_rls c_force c_pol c_trg c_grants; do
      [ -n "$c_tbl" ] || continue
      echo "SCHEMA_CATALOG file=${c_file} table=${c_tbl} rls=${c_rls} force_rls=${c_force} policies=${c_pol} triggers=${c_trg} grants=${c_grants}"
      n_catalog=$((n_catalog + 1))
      [ "$c_rls" = absent ] || n_catalog_present=$((n_catalog_present + 1))
      [ "$c_force" = true ] && n_catalog_forced=$((n_catalog_forced + 1))
    done <<<"$catalog"
  else
    catalog_status=ERROR; catalog_reason=catalog_query_failed
  fi
fi
catalog_files_shown="${catalog_files//[^A-Za-z0-9_.,]/?}"
echo "SCHEMA_CATALOG_SUMMARY status=${catalog_status}${catalog_reason:+ reason=${catalog_reason}} files=${catalog_files_shown:-none} tables=${n_catalog} present=${n_catalog_present} force_rls=${n_catalog_forced} scope=informational_not_gating"

# حدُّ الدلالة (مراجعةُ المالك 2026-10-10): وجودُ الجداول والأعمدة لا يُثبت تطبيقَ الهجرات كاملةً —
# القيودُ والفهارسُ وسياساتُ RLS والدوالّ لا تُقارَن هنا. PASS ليس اعتماداً للقاعدة.
echo "  ملاحظة: القياسُ وجودُ الجداول/الأعمدة فقط — القيودُ والفهارسُ والدوالّ خارج هذه القراءة، وRLS والسياساتُ والمشغِّلات والمنحُ تُطبَع لجداول ملفّات الكتالوج وحدها (SCHEMA_CATALOG، لا تحجب)."
echo "SCHEMA_STATE readable=true read_only=on db=${database} user=${user} tables=$((n_tables - m_tables))/${n_tables} columns=$((n_columns - m_columns))/${n_columns} first_missing=${first_missing:-none} scope=tables_and_columns_only"
echo "SCHEMA_INSPECTION status=${status} read_only=${READ_ONLY} manifest_sha256=${manifest_sha256} files_parsed=${parsed} expected_tables=${n_tables} present_tables=$((n_tables - m_tables)) expected_columns=${n_columns} present_columns=$((n_columns - m_columns)) first_missing=${first_missing:-none}"

# Inspection stays diagnostic for legacy callers. A production pre-upgrade hook
# must also fail when the database is readable but the contract is incomplete.
if [ "${SAHOOL_REQUIRE_COMPLETE_SCHEMA:-0}" = 1 ] && [ "$status" != PASS ]; then
  exit 4
fi
