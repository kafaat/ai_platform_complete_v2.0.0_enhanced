#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════
# apply_in_compose.sh — يُطبّق الهجرات على postgres المكدّس من داخل خدمة
# `sahool-migrate` (لمرّة واحدة)، ثمّ يُنشئ دور التطبيق المقيّد sahool_app.
#
# يختلف عن bootstrap_postgres.sh: هذا يتّصل بحاوية postgres قائمة (المكدّس) عبر
# الشبكة (PGHOST=sahool-postgres) لا يُنشئ حاويته. يجعل `docker compose up` ذاتيّ
# التهيئة: قبله كان الإقلاع يفشل (auth يُدرج في users غير الموجود ⇒ ينهار).
#
# متغيّرات (تُمرَّر من compose): PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE،
#   APP_DB_ROLE (افتراضي sahool_app)، وفي وضع التطبيق إلزاماً بلا افتراضيّ:
#   APP_DB_PASSWORD · JOBS_DB_PASSWORD · INGEST_DB_PASSWORD؛ وODOO_DB_PASSWORD اختياريّ
#   (غيابُه ⇒ دور odoo_app بلا كلمة مرور، لا كلمةٌ منشورة).
#
# نموذج الدورين (أمان RLS): مالك الهجرات (PGUSER=sahool_user) مُمتاز يُنشئ
# الكائنات؛ لكنّ superuser يتجاوز RLS حتى مع FORCE — لذا نُنشئ دور تشغيل مقيّداً
# (sahool_app: NOSUPERUSER NOBYPASSRLS) ويجب توجيه DATABASE_URL للتطبيق إليه.
# ══════════════════════════════════════════════════════════════════
set -euo pipefail

MIG_DIR="${MIG_DIR:-/migrations}"
APP_ROLE="${APP_DB_ROLE:-sahool_app}"
# لا كلمةَ مرورٍ افتراضيّة: الافتراضيّ المكتوب هنا كان سرّاً منشوراً يعمل به كلُّ نشرٍ لم يضبطه
# (MIGRATOR-SCRIPT-DEFAULT-ROLE-PASSWORDS-01). الإلزامُ في وضع التطبيق وحده، أسفل بوّابة الإذن.
APP_PASSWORD="${APP_DB_PASSWORD:-}"
APP_ALLOW_SCHEMA_CREATE="${APP_ALLOW_SCHEMA_CREATE:-false}"
# دور المهامّ الخلفيّة (المرسِل/المجدوِل): BYPASSRLS مقصود — يقرأ عابراً للمستأجرين
# (event_outbox/الطقس). يُستعمَل فقط من مسارات الوظائف عبر JOBS_DATABASE_URL، لا التطبيق.
JOBS_ROLE="${JOBS_DB_ROLE:-sahool_jobs}"
JOBS_PASSWORD="${JOBS_DB_PASSWORD:-}"

# انتظار جاهزيّة القاعدة (depends_on: service_healthy يكفي عادةً — تأمين إضافيّ).
# MIGRATOR-PROCEEDS-TO-APPLY-AFTER-READINESS-TIMEOUT-01: كانت الحلقة تنتهي بعد ٣٠ محاولةً فاشلة
# **وتتابع إلى التطبيق**؛ على Railway (نشر 87cc687b، 2026-10-10) أوقفها psql بفشل حلّ الاسم لا هذا
# السكربت. الآن: جاهزيّةٌ غيرُ مُثبَتة ⇒ خروجٌ غيرُ صفريّ قبل أيّ اتّصال، برسالةٍ تسمّي المضيف.
READY_ATTEMPTS="${MIGRATE_READY_ATTEMPTS:-30}"
ready=0
for i in $(seq 1 "$READY_ATTEMPTS"); do
  if pg_isready -h "$PGHOST" -p "${PGPORT:-5432}" -U "$PGUSER" >/dev/null 2>&1; then ready=1; break; fi
  echo "بانتظار postgres ($i)…"; sleep 2
done
if [ "$ready" != "1" ]; then
  echo "MIGRATIONS_NOT_APPLIED reason=database_unreachable host=${PGHOST}:${PGPORT:-5432} attempts=${READY_ATTEMPTS}" >&2
  echo "✗ لم تُثبَت جاهزيّةُ القاعدة ${PGHOST}:${PGPORT:-5432} بعد ${READY_ATTEMPTS} محاولة — لا تُطبَّق أيُّ هجرة (fail-closed)." >&2
  exit 1
fi

# فصلُ «بناء صورة المُهاجر» عن «الإذن بتطبيق الهجرات»: على Railway يُعاد بناءُ الخدمة ونشرُها من
# أيّ دفعةٍ تمسّ migrations/ أو Dockerfile.migrate (watchPatterns)، فكان تثبيتُ صورةٍ أساسيّة (#1157)
# يُطلق هجرةَ إنتاج. التطبيقُ يحتاج الآن إذناً صريحاً بالمتغيّر SAHOOL_MIGRATE_APPLY=1 (compose
# يضبطه؛ على Railway يضبطه المشغِّل عند قرار الهجرة فقط). بدونه: الجاهزيّةُ مُثبَتة، ولا تُطبَّق هجرة،
# والخروجُ صفريّ لأنّ الوظيفةَ فعلت كلَّ ما أُذن لها به — والسطرُ أدناه يُعلن ذلك صراحةً.
if [ "${SAHOOL_MIGRATE_APPLY:-0}" != "1" ]; then
  echo "MIGRATIONS_NOT_APPLIED reason=apply_not_permitted host=${PGHOST}:${PGPORT:-5432}"
  echo "─ القاعدةُ جاهزة، لكنّ تطبيقَ الهجرات غيرُ مأذونٍ به (SAHOOL_MIGRATE_APPLY≠1) — لم تُطبَّق أيُّ هجرة ولم يُنشأ أيُّ دور. ─"
  # بدل الصمت: قراءةٌ فقط لهويّة القاعدة وحالة المخطَّط مقابل MANIFEST (بوّابةُ الاسترداد
  # #1158 البندان ٣–٤) — الجلسةُ read-only مؤكَّدةٌ من الخادم. العقدُ ثلاثيّ (مراجعةُ المالك
  # 2026-10-10): APPLY_NOT_PERMITTED = لا هجرة (مطلوب) · SCHEMA_PROBE_FAILED = تعذّر إثباتُ
  # الحالة ⇒ خروج 3 لا شهادةُ نجاح · MIGRATION_INSPECTION_COMPLETED = قُرئت الحالة (وقد تكون
  # ناقصة؛ السطرُ SCHEMA_STATE يقول كم غاب). فشلُ القراءة لا يتحوّل إلى نجاح.
  if bash "$(dirname "${BASH_SOURCE[0]}")/probe_schema_state.sh"; then
    echo "MIGRATION_INSPECTION_COMPLETED apply=false"
  else
    rc=$?
    echo "SCHEMA_PROBE_FAILED exit=$rc" >&2
    exit 3
  fi
  exit 0
fi

# متطلّباتُ وضع التطبيق تُفحص هنا، قبل أوّل استدعاءٍ يكتب — لا بعد الهجرات وأدوار التشغيل.
# كان الشرطُ عند إنشاء دور الإدخال، فاستدعاءٌ مأذونٌ بلا السرّ يفشل بعد أن طبّق الهجراتِ وأنشأ أدواراً
# (مراجعةٌ معمَّقة 2026-10-12، DG-05). وفرعُ «لا إذن» أعلاه لا يحتاجه: الفحصُ قراءةٌ فقط.
: "${INGEST_DB_PASSWORD:?INGEST_DB_PASSWORD is required; refusing known development fallback}"
: "${APP_DB_PASSWORD:?APP_DB_PASSWORD is required; refusing known development fallback}"
: "${JOBS_DB_PASSWORD:?JOBS_DB_PASSWORD is required; refusing known development fallback}"

psql_exec() { psql -v ON_ERROR_STOP=1 -h "$PGHOST" -p "${PGPORT:-5432}" -U "$PGUSER" -d "$PGDATABASE" "$@"; }

# Scout photo grant administration (scout-ingest admin API, sahool_scout_grant_admin): a separate
# least-privileged principal, NOLOGIN unless explicitly enabled with its own password.
SCOUT_MEDIA_GRANTS_ADMIN_ENABLED="${SCOUT_MEDIA_GRANTS_ADMIN_ENABLED:-0}"
SCOUT_GRANT_ADMIN_DB_PASSWORD="${SCOUT_GRANT_ADMIN_DB_PASSWORD:-}"
export SCOUT_GRANT_ADMIN_DB_PASSWORD
if [[ "${SCOUT_MEDIA_GRANTS_ADMIN_ENABLED,,}" =~ ^(1|true|yes|on)$ ]]; then
  : "${SCOUT_GRANT_ADMIN_DB_PASSWORD:?SCOUT_GRANT_ADMIN_DB_PASSWORD required for grant administration}"
  SCOUT_GRANT_ADMIN_DB_ENABLED=true
else
  SCOUT_GRANT_ADMIN_DB_ENABLED=false
fi

source "$(dirname "${BASH_SOURCE[0]}")/helpers/platform_role_env.sh"
# Expand/contract rollout gate: keep direct imagery_automation_fields writes enabled (false)
# during mixed-version rollout/rollback until v307 SET LOCAL ROLE writers (#1898) are deployed;
# set PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES=1 in the contract phase to revoke direct writes.
# Once revoked, contract state is sticky across routine restarts unless
# PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK=1 is set explicitly. Invalid values fail closed before psql.
_parse_strict_bool() {
  local name="$1" raw="${2:-0}"
  case "${raw,,}" in
    1|true|yes|on) echo "true" ;;
    0|false|no|off) echo "false" ;;
    *)
      echo "✗ invalid boolean for ${name}: '${raw}' (expected 0/1/true/false/yes/no/on/off)" >&2
      exit 2
      ;;
  esac
}
PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES_BOOL="$(_parse_strict_bool PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES "${PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES:-0}")"
PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK_BOOL="$(_parse_strict_bool PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK "${PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK:-0}")"
if [ "$PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES_BOOL" = "true" ] && [ "$PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK_BOOL" = "true" ]; then
  echo "✗ contradictory rollout flags: PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES and PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK cannot both be true" >&2
  exit 2
fi

# حارس وقت التشغيل (حزمة 72 ساعة): v206_rls_final_hardening.sql يجب أن يبقى
# آخر مدخل .sql في MANIFEST دائمًا (يُحصّن كلّ ما قبله؛ أيّ هجرة لاحقة تتجاوزه
# تعيد فتح ثغرات RLS التي يغلقها). الحارس الساكن في CI وحده لا يكفي — هذا
# الفحص يمنع التطبيق بترتيب مكسور حتى لو فات CI.
LAST_SQL="$(grep -E '\.sql[[:space:]]*$' "$MIG_DIR/MANIFEST.txt" | grep -vE '^[[:space:]]*#' | tail -1 | xargs)"
if [ "$LAST_SQL" != "v206_rls_final_hardening.sql" ]; then
  echo "✗ MANIFEST مكسور الترتيب: آخر مدخل .sql هو '${LAST_SQL}' وليس v206_rls_final_hardening.sql" >&2
  exit 1
fi

echo "─ تطبيق الهجرات (ترتيب MANIFEST، لا أبجدي) على ${PGHOST}/${PGDATABASE} ─"
applied=0
while IFS= read -r f; do
  case "$f" in '' | \#*) continue ;; esac
  echo "  → $f"
  psql_exec -f "$MIG_DIR/$f" >/dev/null
  applied=$((applied + 1))
done < <(grep -vE '^\s*#|^\s*$' "$MIG_DIR/MANIFEST.txt")
echo "  ✓ طُبّقت $applied هجرة (idempotent — آمنة على التكرار)"

echo "─ إنشاء دور التطبيق المقيّد (${APP_ROLE} — NOSUPERUSER NOBYPASSRLS NOINHERIT) ─"
psql_exec -v app_role="$APP_ROLE" -v app_pw="$APP_PASSWORD" <<'SQL'
-- ١) أنشئ الدور فقط إن لم يكن موجوداً (يُولّد SQL ثمّ يُنفّذ بـ\gexec)
SELECT format('CREATE ROLE %I LOGIN', :'app_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role')
\gexec

-- ٢) ثبّت السمات الأمنيّة وكلمة السرّ (idempotent سواء أُنشئ الآن أو سابقاً)
-- NOINHERIT: يمنع توريث صلاحيّات أيّ دور عضو فيه — عقد الدور المقيَّد (IRR-F01 Gate A).
-- آمن هنا: الدور يُمنَح DML/EXECUTE/USAGE مباشرةً (لا عبر عضويّة)، فلا يُكسَر أيّ grant.
ALTER ROLE :"app_role"
  LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_pw';

-- صلاحيّات وقت التشغيل: DML + EXECUTE + USAGE فقط. CREATE يُسحب صراحةً؛
-- أي خدمة ما زالت تُنشئ schema عند الإقلاع يجب نقلها إلى migration job مستقل.
GRANT USAGE ON SCHEMA public TO :"app_role";
REVOKE CREATE ON SCHEMA public FROM :"app_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_role";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"app_role";
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"app_role";

-- صلاحيّات افتراضيّة لكائنات الهجرات المستقبليّة
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO :"app_role";

-- T3 (تدقيق 2026-11-01): المنح الشامل أعلاه يُعيد EXECUTE على دوالّ DEFINER لمستوى تحكّم الإدخال
-- (يملكها sahool_ingest_resolver ذو BYPASSRLS) التي سحبتها v198/v199 من PUBLIC — مقيس: sahool_app
-- قرأ normalized_payload لمستأجر آخر عبر claim_submissions_for_projection. مستدعيها الوحيد sahool_ingest
-- (منحٌ صريح أدناه). يُسحَب هنا **بعد** المنح الشامل في كلّ تشغيل (idempotent؛ to_regprocedure للغياب).
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', f.sig, :'app_role')
FROM (VALUES
        ('public.claim_submissions_for_projection(integer,integer)'),
        ('public.complete_submission_projection(bigint,text,text)'),
        ('public.resolve_ingest_source(text)')
     ) AS f(sig)
WHERE to_regprocedure(f.sig) IS NOT NULL
\gexec

-- A7 (مرجع مشترك admin_boundaries): sahool_app **SELECT فقط** — تُنزَع الكتابة (الكتابة عبر المُحمِّل الموثّق).
-- حاسم: :'app_role' متغيّر psql يُستبدَل **فقط خارج** كتل dollar-quoted (DO $$…$$).
-- لذا نتجنّب DO ونولّد أوامر REVOKE بـformat() ثمّ ننفّذها بـ\gexec:
--   • :'app_role' خارج أيّ اقتباس دولاريّ ⇒ يعالجه psql · %I يقتبس المعرّف بأمان
--   • WHERE to_regclass(...) IS NOT NULL يحفظ idempotency · \gexec ينفّذ المُولَّد فقط.
SELECT format('REVOKE INSERT, UPDATE, DELETE ON TABLE public.admin_boundaries FROM %I', :'app_role')
WHERE to_regclass('public.admin_boundaries') IS NOT NULL
\gexec
SELECT format('REVOKE INSERT, UPDATE, DELETE ON TABLE public.admin_boundaries_source FROM %I', :'app_role')
WHERE to_regclass('public.admin_boundaries_source') IS NOT NULL
\gexec
-- SEASON-RECORD-01 (v201): سجلّ موسم append-only — **لا DELETE أبداً**. SELECT/INSERT/UPDATE يبقى؛ DELETE يُنزَع.
SELECT format('REVOKE DELETE ON TABLE public.%I FROM %I', t.table_name, :'app_role')
FROM (VALUES
        ('season_records'), ('season_crop'), ('season_events'),
        ('season_harvest'), ('season_cost_items')
     ) AS t(table_name)
WHERE to_regclass(format('public.%I', t.table_name)) IS NOT NULL
\gexec
-- SCOUT-PHOTO v263-v272: the platform runtime role neither issues photo grants nor writes the
-- scout-ingest evidence/governance ledgers (they belong to scout-ingest: media routes as
-- sahool_ingest, admin API as sahool_scout_grant_admin). Must follow the broad GRANT above.
SELECT format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM %I', t.tbl, :'app_role')
FROM (VALUES ('scout_photo_field_access_grants'), ('scout_photo_grant_audit_events'),
 ('scout_photo_detection_link_events'), ('scout_photo_lab_link_events'),
 ('scout_photo_human_review_events'), ('scout_plant_tissue_samples'),
 ('scout_tissue_custody_events'), ('scout_specialist_credential_events'),
 ('scout_treatment_review_events'), ('scout_photo_retention_policy_events'),
 ('scout_photo_retention_events')) AS t(tbl)
WHERE to_regclass('public.'||t.tbl) IS NOT NULL
\gexec
-- #1460 (v276): task_cost_history is written only by the SECURITY DEFINER cost trigger
-- (record_field_task_cost). Must follow the broad GRANT above, which would otherwise re-grant DML.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.task_cost_history FROM %I', :'app_role')
WHERE to_regclass('public.task_cost_history') IS NOT NULL
\gexec
SELECT format('REVOKE EXECUTE ON FUNCTION public.record_field_task_cost() FROM %I', :'app_role')
WHERE to_regprocedure('public.record_field_task_cost()') IS NOT NULL
\gexec
-- SC-1 (v287): farm_access_grants is written only by the operator backfill as the migration owner
-- (scripts/ops/farm_access_backfill.py); the platform runtime reads its own grants. Must follow the
-- broad GRANT above, which would otherwise re-grant DML and let any owner session forge a grant.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.farm_access_grants FROM %I', :'app_role')
WHERE to_regclass('public.farm_access_grants') IS NOT NULL
\gexec
-- v305: the field owner appends reviewed drafts under RLS.
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.scouting_task_drafts FROM %I', :'app_role')
WHERE to_regclass('public.scouting_task_drafts') IS NOT NULL
\gexec
-- v306: the replay projection is written by the verified receipt transaction.
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.scouting_draft_replay_receipts FROM %I', :'app_role')
WHERE to_regclass('public.scouting_draft_replay_receipts') IS NOT NULL
\gexec
-- v320 (ADR-0057): corrective findings, assets and as-built records are appended under RLS, never changed.
SELECT format('REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM %I', t.tbl, :'app_role')
FROM (VALUES ('corrective_findings'), ('corrective_finding_events'), ('farm_assets'),
             ('farm_asset_revisions'), ('asset_as_built_versions')) AS t(tbl)
WHERE to_regclass('public.' || t.tbl) IS NOT NULL
\gexec
-- v307: the R27 owner-write, lock and lease routines run only for their dedicated caller roles.
-- Must follow the broad GRANT above, which would otherwise hand all 51 to this role.
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'app_role')
FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
WHERE left(r.rolname, 11) = 'sahool_r27_'
\gexec
-- v310: the R34/R35 model-context and R45 history and plan routines run only for their caller roles
-- (its three R45 routines owned by R27 roles are covered by the v307 revoke above).
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'app_role')
FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
WHERE r.rolname IN ('sahool_r34_model_context_owner', 'sahool_r38_history_owner', 'sahool_r39_plan_owner')
   OR r.rolname IN ('sahool_agriai_learning_owner', 'sahool_weather_registration_owner', 'sahool_weather_cache_owner',
       'sahool_farm_ledger_owner', 'sahool_erp_intake_owner', 'sahool_device_intake_owner')
\gexec
SQL


# استثناء legacy صريح ومؤقّت للتطوير/الانتقال فقط. الافتراضي fail-closed بلا DDL runtime.
if [[ "${APP_ALLOW_SCHEMA_CREATE,,}" == "true" ]]; then
  echo "⚠ APP_ALLOW_SCHEMA_CREATE=true: منح CREATE مؤقّت لـ${APP_ROLE}; غير مسموح في production certification" >&2
  psql_exec -v app_role="$APP_ROLE" <<'SQL'
GRANT CREATE ON SCHEMA public TO :"app_role";
SQL
fi

# ─ دور التحكّم لدالّة resolve_ingest_source (SCOUT-INGEST-01 B1.2b) ─
# NOSUPERUSER + BYPASSRLS + SELECT على external_ingest_sources فقط، يملك الدالّة (SECURITY DEFINER).
# FORCE RLS يسري على المالك ⇒ مالك غير BYPASS يُجوّع resolver. أقلّ سطح تصعيد. راجع ...B1.2b §1.1.
echo "─ دور التحكّم sahool_ingest_resolver (NOSUPERUSER BYPASSRLS، مالك الدالّة فقط) ─"
psql_exec <<'SQL'
SELECT format('CREATE ROLE %I NOLOGIN', 'sahool_ingest_resolver')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sahool_ingest_resolver')
\gexec

ALTER ROLE sahool_ingest_resolver NOLOGIN NOSUPERUSER NOINHERIT BYPASSRLS NOCREATEDB NOCREATEROLE;
GRANT USAGE ON SCHEMA public TO sahool_ingest_resolver;

DO $$
BEGIN
  IF to_regclass('public.external_ingest_sources') IS NOT NULL THEN
    GRANT SELECT ON external_ingest_sources TO sahool_ingest_resolver;
  END IF;
  IF to_regprocedure('public.resolve_ingest_source(text)') IS NOT NULL THEN
    EXECUTE 'ALTER FUNCTION resolve_ingest_source(TEXT) OWNER TO sahool_ingest_resolver';
  END IF;
  -- B1.3: دالّتا الإسقاط DEFINER يملكهما resolver (تحدّثان projection_status عابراً للمستأجرين).
  IF to_regclass('public.external_submissions') IS NOT NULL THEN
    GRANT SELECT, UPDATE ON external_submissions TO sahool_ingest_resolver;
  END IF;
  IF to_regprocedure('public.claim_submissions_for_projection(integer,integer)') IS NOT NULL THEN
    EXECUTE 'ALTER FUNCTION claim_submissions_for_projection(INT, INT) OWNER TO sahool_ingest_resolver';
  END IF;
  IF to_regprocedure('public.complete_submission_projection(bigint,text,text)') IS NOT NULL THEN
    EXECUTE 'ALTER FUNCTION complete_submission_projection(BIGINT, TEXT, TEXT) OWNER TO sahool_ingest_resolver';
  END IF;
END $$;
SQL
# EXECUTE على هذه الدوالّ الثلاث لـsahool_ingest وحده (أدناه)؛ مسحوبٌ صراحةً من app_role أعلاه (T3).

# ─ دور خدمة الإدخال sahool_ingest (SCOUT-INGEST-01 B1.2b — scout-ingest-service) ─
# أقلّ منح: SELECT+INSERT على external_submissions + EXECUTE resolver. NOBYPASSRLS · لا UPDATE/DELETE.
echo "─ دور خدمة الإدخال sahool_ingest (NOBYPASSRLS، SELECT+INSERT فقط) ─"
psql_exec -v ing_pw="${INGEST_DB_PASSWORD}" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', 'sahool_ingest')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sahool_ingest')
\gexec

ALTER ROLE sahool_ingest LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'ing_pw';
GRANT USAGE ON SCHEMA public TO sahool_ingest;

DO $$
BEGIN
  IF to_regclass('public.external_submissions') IS NOT NULL THEN
    GRANT SELECT, INSERT ON external_submissions TO sahool_ingest;   -- لا UPDATE/DELETE
    GRANT USAGE, SELECT ON SEQUENCE external_submissions_id_seq TO sahool_ingest;
  END IF;
  IF to_regprocedure('public.resolve_ingest_source(text)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION resolve_ingest_source(TEXT) TO sahool_ingest;
  END IF;
  -- B1.3: نموذج القراءة المملوك + دالّتا الإسقاط (التحديث عبر DEFINER فقط، لا UPDATE مباشر).
  IF to_regclass('public.external_field_observations') IS NOT NULL THEN
    GRANT SELECT, INSERT ON external_field_observations TO sahool_ingest;   -- لا UPDATE/DELETE
  END IF;
  IF to_regprocedure('public.claim_submissions_for_projection(integer,integer)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION claim_submissions_for_projection(INT, INT) TO sahool_ingest;
  END IF;
  IF to_regprocedure('public.complete_submission_projection(bigint,text,text)') IS NOT NULL THEN
    GRANT EXECUTE ON FUNCTION complete_submission_projection(BIGINT, TEXT, TEXT) TO sahool_ingest;
  END IF;
  -- SEASON-RECORD-ENTRY-01 §2: scout-ingest is the single writer of the season tables (v201/v202).
  -- SELECT+INSERT+UPDATE — INSERT (draft), UPDATE (draft edits + untrusted→accepted transition);
  -- **لا DELETE** (append-only، التصحيح = إصدار مُبطِل). RLS يبقى فعّالاً (NOBYPASSRLS)، وtriggers
  -- التجميد (v201) تمنع تحوير الأبناء بعد القبول بصرف النظر عن المنح.
  IF to_regclass('public.season_records') IS NOT NULL THEN
    GRANT SELECT, INSERT, UPDATE ON
      season_records, season_crop, season_events, season_harvest, season_cost_items
      TO sahool_ingest;
  END IF;
  -- SEASON-ENTRY-EVENTS-UI: منح SELECT على الـVIEW المُشتقّ للأهليّة (نقطة detail تقرأه؛ security_invoker).
  IF to_regclass('public.season_calibration_eligibility') IS NOT NULL THEN
    GRANT SELECT ON season_calibration_eligibility TO sahool_ingest;
  END IF;
  -- SCOUT-PHOTO (v260): scout-ingest owns the immutable photo rows (SELECT+INSERT; **no**
  -- UPDATE/DELETE, and the v260 trigger refuses both anyway) and reads scouting_pins only to
  -- check that the pin exists under the caller's tenant RLS before storing a photo for it.
  IF to_regclass('public.scouting_pins') IS NOT NULL THEN
    GRANT SELECT ON scouting_pins TO sahool_ingest;
  END IF;
  IF to_regclass('public.scout_incident_media') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_incident_media TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_incident_media FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_evidence') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_photo_evidence TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_photo_evidence FROM sahool_ingest;
  END IF;
  -- SCOUT-PHOTO context (owner phase 4): the v246 inspection pointer only, read from the table
  -- field-management-service owns. Column SELECT; no write or assignment authority.
  IF to_regclass('public.field_tasks') IS NOT NULL THEN
    GRANT SELECT (tenant_id, field_id, source_scouting_pin_id, task_id, status)
      ON field_tasks TO sahool_ingest;
  END IF;
  -- v262 (owner phase 5): scout-ingest alone appends explicit photo -> season link events.
  IF to_regclass('public.scout_photo_season_link_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_photo_season_link_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_photo_season_link_events FROM sahool_ingest;
  END IF;
  -- v263 (owner phase 6): the media routes READ the field grants (SELECT only; the admin API
  -- writes them as sahool_scout_grant_admin) and recheck the caller's live user row.
  IF to_regclass('public.scout_photo_field_access_grants') IS NOT NULL THEN
    GRANT SELECT ON scout_photo_field_access_grants TO sahool_ingest;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON scout_photo_field_access_grants FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_grant_audit_events') IS NOT NULL THEN
    REVOKE ALL ON scout_photo_grant_audit_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.users') IS NOT NULL THEN
    GRANT SELECT (id, tenant_id, active, role) ON users TO sahool_ingest;
  END IF;
  -- v266 (phase 8): attested model provenance and its field, read only.
  IF to_regclass('public.detection_provenance') IS NOT NULL THEN
    GRANT SELECT (id, tenant_id, edge_result_id, input_sha256, attestation, model_id, model_version)
      ON detection_provenance TO sahool_ingest;
  END IF;
  IF to_regclass('public.edge_results') IS NOT NULL THEN
    GRANT SELECT (id, tenant_id, field_id) ON edge_results TO sahool_ingest;
  END IF;
  -- v267 (phase 9): soil/water sample identity and state, read only.
  IF to_regclass('public.lab_samples') IS NOT NULL THEN
    GRANT SELECT (tenant_id, field_id, sample_id, kind, status) ON lab_samples TO sahool_ingest;
  END IF;
  -- v266-v271: scout-ingest's append-only link, review, tissue and treatment ledgers.
  IF to_regclass('public.scout_photo_detection_link_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_photo_detection_link_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_photo_detection_link_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_lab_link_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_photo_lab_link_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_photo_lab_link_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_human_review_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_photo_human_review_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_photo_human_review_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_plant_tissue_samples') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_plant_tissue_samples TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_plant_tissue_samples FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_tissue_custody_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_tissue_custody_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_tissue_custody_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_treatment_review_events') IS NOT NULL THEN
    GRANT SELECT, INSERT ON scout_treatment_review_events TO sahool_ingest;
    REVOKE UPDATE, DELETE, TRUNCATE ON scout_treatment_review_events FROM sahool_ingest;
  END IF;
  -- v270/v272: owner governance ledgers, written by the admin API only; the media routes read them.
  IF to_regclass('public.scout_specialist_credential_events') IS NOT NULL THEN
    GRANT SELECT ON scout_specialist_credential_events TO sahool_ingest;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON scout_specialist_credential_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_retention_policy_events') IS NOT NULL THEN
    GRANT SELECT ON scout_photo_retention_policy_events TO sahool_ingest;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON scout_photo_retention_policy_events FROM sahool_ingest;
  END IF;
  IF to_regclass('public.scout_photo_retention_events') IS NOT NULL THEN
    GRANT SELECT ON scout_photo_retention_events TO sahool_ingest;
    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON scout_photo_retention_events FROM sahool_ingest;
  END IF;
  -- INGEST-FIELD-SELECT-01: ``field_resolves_in_tenant`` يقرأ ``SELECT 1 FROM fields`` تحت RLS
  -- (NOBYPASSRLS ⇒ يرى حقول مستأجره فقط). بلا هذا المنح كان كلّ إرسال ODK/Kobo يحمل field_id
  -- يسقط 503 (permission denied). SELECT فقط — لا كتابة على fields.
  IF to_regclass('public.fields') IS NOT NULL THEN
    GRANT SELECT ON fields TO sahool_ingest;
  END IF;
  -- v204 يمنح جداول النماذج الميدانيّة لـsahool_ingest **إن وُجد الدور** وقت الهجرة؛ والدور يُنشأ
  -- هنا بعد الهجرات، فالإقلاع الأوّل كان بلا هذه المنوح حتّى إعادة تطبيق البيان. نفس منوح v204
  -- حرفيّاً (لا DELETE — التقاعد آليّة الإزالة الوحيدة)، idempotent.
  IF to_regclass('public.field_form_definitions') IS NOT NULL THEN
    GRANT SELECT, INSERT, UPDATE ON field_form_definitions TO sahool_ingest;
    GRANT SELECT, INSERT, UPDATE ON field_form_versions TO sahool_ingest;
    GRANT SELECT, INSERT, UPDATE ON field_form_assignments TO sahool_ingest;
    GRANT SELECT, INSERT ON field_submissions TO sahool_ingest;
  END IF;
END $$;
SQL

echo "─ إنشاء دور المهامّ الخلفيّة (${JOBS_ROLE} — BYPASSRLS لمسار الوظائف فقط) ─"
psql_exec -v jobs_role="$JOBS_ROLE" -v jobs_pw="$JOBS_PASSWORD" <<'SQL'
-- HIGH-002: المرسِل (event_outbox→NATS) والمجدوِل (الطقس) يقرآن عابراً للمستأجرين
-- بلا app.current_tenant بالتصميم. تحت RLS الجديدة على تلك الجداول، يحتاجان دوراً
-- يتجاوز RLS. هذا الدور مخصّص لهما عبر JOBS_DATABASE_URL — التطبيق يبقى على sahool_app
-- المعزول. (لا CREATEDB/CREATEROLE/SUPERUSER — أضيق صلاحيّة تُنجز المهمّة.)
SELECT format('CREATE ROLE %I LOGIN', :'jobs_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'jobs_role')
\gexec

ALTER ROLE :"jobs_role"
  LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'jobs_pw';

GRANT USAGE ON SCHEMA public TO :"jobs_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"jobs_role";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"jobs_role";
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"jobs_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"jobs_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"jobs_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO :"jobs_role";
-- #1460 (v276): the jobs role (BYPASSRLS) neither writes task_cost_history nor runs its SECURITY
-- DEFINER writer; must follow the broad GRANT above, which would otherwise hand both back.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.task_cost_history FROM %I', :'jobs_role')
WHERE to_regclass('public.task_cost_history') IS NOT NULL
\gexec
SELECT format('REVOKE EXECUTE ON FUNCTION public.record_field_task_cost() FROM %I', :'jobs_role')
WHERE to_regprocedure('public.record_field_task_cost()') IS NOT NULL
\gexec
-- SC-1 (v287): the jobs role (BYPASSRLS) writes no farm grant either: with RLS bypassed it could
-- write any tenant's grants. Only the migration owner's backfill writes them.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.farm_access_grants FROM %I', :'jobs_role')
WHERE to_regclass('public.farm_access_grants') IS NOT NULL
\gexec
-- v305: cross-tenant workers have no authority over reviewed draft receipts.
SELECT format('REVOKE ALL ON TABLE public.scouting_task_drafts FROM %I', :'jobs_role')
WHERE to_regclass('public.scouting_task_drafts') IS NOT NULL
\gexec
SELECT format('REVOKE ALL ON TABLE public.scouting_draft_replay_receipts FROM %I', :'jobs_role')
WHERE to_regclass('public.scouting_draft_replay_receipts') IS NOT NULL
\gexec
-- v320: the jobs role (BYPASSRLS) could write any tenant's finding or asset, so it writes none.
SELECT format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM %I', t.tbl, :'jobs_role')
FROM (VALUES ('corrective_findings'), ('corrective_finding_events'), ('farm_assets'),
             ('farm_asset_revisions'), ('asset_as_built_versions')) AS t(tbl)
WHERE to_regclass('public.' || t.tbl) IS NOT NULL
\gexec
-- v307: the R27 owner-write, lock and lease routines run only for their dedicated caller roles.
-- Must follow the broad GRANT above, which would otherwise hand all 51 to this role.
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'jobs_role')
FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
WHERE left(r.rolname, 11) = 'sahool_r27_'
\gexec
-- v310: the R34/R35 model-context and R45 history and plan routines run only for their caller roles
-- (its three R45 routines owned by R27 roles are covered by the v307 revoke above).
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'jobs_role')
FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
WHERE r.rolname IN ('sahool_r34_model_context_owner', 'sahool_r38_history_owner', 'sahool_r39_plan_owner')
   OR r.rolname IN ('sahool_agriai_learning_owner', 'sahool_weather_registration_owner', 'sahool_weather_cache_owner',
       'sahool_farm_ledger_owner', 'sahool_erp_intake_owner', 'sahool_device_intake_owner')
\gexec
SQL


# SCOUT-PHOTO grant administration: dedicated principal AFTER the broad APP/JOBS grants (it also
# revokes the scout-ingest ledgers from them). A .psql helper, not a MANIFEST migration.
echo "─ Configure scout grant administrator (default NOLOGIN) ─"
psql_exec -v admin_enabled="$SCOUT_GRANT_ADMIN_DB_ENABLED" \
  -v app_role="$APP_ROLE" -v jobs_role="$JOBS_ROLE" -v dbname="$PGDATABASE" \
  < "$MIG_DIR/helpers/provision_scout_photo_grant_admin.psql"

# v296/O1: the only principal allowed to write an APPROVED aquifer budget. NOLOGIN, no members;
# the owner grants it to a named approver login. Runtime roles never hold it.
echo "─ Configure water-budget approver (NOLOGIN, no members) ─"
psql_exec -v app_role="$APP_ROLE" -v jobs_role="$JOBS_ROLE" -v dbname="$PGDATABASE" \
  < "$MIG_DIR/helpers/provision_water_budget_approver.psql"

# Dedicated sahool-platform principals: hold sahool_r27_call_platform (NOINHERIT) without
# broadening shared sahool_app (17 services) or sahool_jobs (11 services).
echo "─ Configure dedicated sahool-platform principals (sahool_platform / sahool_platform_jobs) ─"
psql_exec -v platform_enabled="$PLATFORM_ROLE_ENABLED" \
  -v platform_jobs_enabled="$PLATFORM_JOBS_ROLE_ENABLED" \
  -v revoke_direct_imagery_writes="$PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES_BOOL" \
  -v allow_imagery_write_rollback="$PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK_BOOL" \
  -v app_role="$APP_ROLE" -v jobs_role="$JOBS_ROLE" -v dbname="$PGDATABASE" \
  < "$MIG_DIR/helpers/provision_platform_roles.psql"

# ── سحب CONNECT الضمنيّ من PUBLIC + منح صريح للأدوار المُدارة ──
# PostgreSQL يمنح CONNECT على أيّ قاعدة جديدة لـPUBLIC افتراضيًّا — أيّ دور
# يُنشأ لاحقًا (كـodoo_app) يتّصل بالمنصّة تلقائيًّا ويهزم أيّ REVOKE موجَّه.
# نسحب الامتياز الضمنيّ ونمنح CONNECT صراحةً للأدوار المُدارة فقط.
echo "─ سحب CONNECT من PUBLIC + منح صريح للأدوار المُدارة ─"
psql_exec -v dbname="$PGDATABASE" -v app_role="$APP_ROLE" -v jobs_role="$JOBS_ROLE" <<'SQL'
REVOKE CONNECT ON DATABASE :"dbname" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"dbname" TO :"app_role";
GRANT CONNECT ON DATABASE :"dbname" TO :"jobs_role";
GRANT CONNECT ON DATABASE :"dbname" TO sahool_ingest;
GRANT CONNECT ON DATABASE :"dbname" TO sahool_platform;
GRANT CONNECT ON DATABASE :"dbname" TO sahool_platform_jobs;
SQL

# ── دور Odoo المقيَّد (DB-P0-03) ──
ODOO_ROLE="${ODOO_DB_ROLE:-odoo_app}"
ODOO_ROLE_PW="${ODOO_DB_PASSWORD:-}"
echo "─ دور Odoo المقيَّد (${ODOO_ROLE} — لا اتّصال بقواعد المنصّة) ─"
[ -n "$ODOO_ROLE_PW" ] || echo "ODOO_ROLE_PASSWORD_UNSET role=${ODOO_ROLE} — كلمة المرور NULL (لا دخول بكلمة مرور حتى يُضبط ODOO_DB_PASSWORD)"
# Odoo كان يعمل باعتماد مالك الهجرات (sahool_user superuser) — اختراق ERP كان
# يعني المنصّة كلّها. هذا الدور: CREATEDB فقط (لينشئ sahool_erp عبر odoo-init)،
# مسحوب منه كلّ امتيازات قاعدة المنصّة، وبلا BYPASSRLS/SUPERUSER.
psql_exec -v dbname="$PGDATABASE" -v odoo_role="$ODOO_ROLE" -v odoo_pw="$ODOO_ROLE_PW" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'odoo_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'odoo_role')
\gexec

ALTER ROLE :"odoo_role"
  LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS CREATEDB NOCREATEROLE;

-- بلا ODOO_DB_PASSWORD تصير كلمةُ المرور NULL: لا دخولَ بكلمة مرور، بدل افتراضيٍّ منشور
-- مكتوبٍ في المستودع يقبله الخادم. والمكدّسُ المحلّيّ يمرّر المتغيّرَ نفسَه إلى odoo-init.
SELECT CASE WHEN :'odoo_pw' = ''
            THEN format('ALTER ROLE %I PASSWORD NULL', :'odoo_role')
            ELSE format('ALTER ROLE %I PASSWORD %L', :'odoo_role', :'odoo_pw')
       END
\gexec

-- حاسم: سحب **كلّ** امتيازات قاعدة المنصّة (لا CONNECT فقط — REVOKE CONNECT
-- وحده يُبقي أيّ منح سابقة وTEMP). CREATEDB يكفيه: sahool_erp التي ينشئها
-- يملكها تلقائيًّا فتُمنح له كلّ صلاحيّاتها.
REVOKE ALL PRIVILEGES ON DATABASE :"dbname" FROM :"odoo_role";
SQL

# ── تأكيد bootstrap: لا SUPERUSER/BYPASSRLS خارج القائمة المعتمدة ──
# يكشف أيّ انجراف يدويّ (ALTER ROLE ... BYPASSRLS خارج هذا السكربت) منذ الإقلاع
# الأوّل. BYPASSRLS معتمد فقط لدور المهامّ (عابر مستأجرين بالتصميم) وresolver
# (مالك دوالّ DEFINER). متغيّرات psql لا تُستبدَل داخل DO $$…$$ — نمرّر عبر GUC.
echo "─ تأكيد سمات الأدوار المُدارة (SUPERUSER/BYPASSRLS) ─"
MANAGED_CSV="${APP_ROLE},${JOBS_ROLE},sahool_ingest,sahool_ingest_resolver,sahool_scout_grant_admin,sahool_platform,sahool_platform_jobs,${ODOO_ROLE}"
BYPASS_OK_CSV="${JOBS_ROLE},sahool_ingest_resolver,sahool_platform_jobs"
psql_exec -v managed="$MANAGED_CSV" -v bypass_ok="$BYPASS_OK_CSV" <<'SQL'
SET app.managed_roles = :'managed';
SET app.bypassrls_allowed = :'bypass_ok';
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(r.rolname, ', ') INTO bad
  FROM pg_roles r
  WHERE r.rolname = ANY (string_to_array(current_setting('app.managed_roles'), ','))
    AND (r.rolsuper OR r.rolbypassrls)
    AND NOT (r.rolname = ANY (string_to_array(current_setting('app.bypassrls_allowed'), ',')));
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'bootstrap assertion فشل: أدوار مُدارة تحمل SUPERUSER/BYPASSRLS خارج المعتمد: %', bad;
  END IF;
END $$;
SQL

echo "✓ التهيئة اكتملت — الهجرات مُطبَّقة، ودورا ${APP_ROLE} (تطبيق) و${JOBS_ROLE} (مهامّ) جاهزان."

if [ "${SAHOOL_REQUIRE_COMPLETE_SCHEMA:-0}" = 1 ]; then
  bash "$(dirname "${BASH_SOURCE[0]}")/probe_schema_state.sh"
fi
