#!/usr/bin/env bash
# ══════════════════════════════════════════════════════════════════
# bootstrap_postgres.sh — تشغيل PostgreSQL + PostGIS وتطبيق كل الـmigrations
#
# يعمل على أيّ جهاز فيه Docker. أمر واحد:
#   ./bootstrap_postgres.sh
#
# ما يفعله:
#   ١. يشغّل حاوية postgis/postgis:15-3.4 (PostGIS جاهز)
#   ٢. ينتظر جاهزيّة القاعدة (pg_isready)
#   ٣. يطبّق الـmigrations بالترتيب الصحيح (من MANIFEST.txt — لا أبجدي)
#   ٤. يتحقّق: extensions + عدد الجداول + جداول مفتاحيّة
#
# متغيّرات (اختياريّة):
#   PGPASSWORD (غيابُه ⇒ كلمةٌ عشوائيّة لهذه الحاوية)، PGPORT (5432)، PGDATABASE (sahool)
#
# ── نموذج الدورين (مهمّ لأمان RLS) ────────────────────────────────
#   مالك الهجرات (PGUSER، الافتراضي sahool_user) دور مُمتاز (superuser في صورة
#   postgres الرسميّة) — يُنشئ الجداول/الامتدادات/السياسات. لكنّ superuser
#   **يتجاوز RLS حتى مع FORCE**، فلو اتّصل التطبيق به لانهار عزل المستأجرين.
#   لذلك نُنشئ بعد الهجرات دوراً مقيّداً للتشغيل: sahool_app
#   (NOSUPERUSER NOBYPASSRLS LOGIN) بصلاحيّات DML + EXECUTE + USAGE فقط.
#   تستخدم الخدمات المشتركة sahool_app. تستخدم المنصّة الحسابين sahool_platform
#   وsahool_platform_jobs، مع سرّ مستقل لكل حساب عبر PLATFORM_DB_PASSWORD
#   وPLATFORM_JOBS_DB_PASSWORD. غياب السرّ يبقي الحساب NOLOGIN.
#   APP_DB_PASSWORD كلمة سرّ دور التطبيق المقيّد (غيابُه ⇒ عشوائيّة لهذه الحاوية).
#   لا كلمةَ مرورٍ مكتوبة هنا: المكتوبُ في المستودع سرٌّ منشور يقبله المنفذ المحلّيّ
#   (MIGRATOR-SCRIPT-DEFAULT-ROLE-PASSWORDS-01). يُرفض استخدام حاوية موجودة.
# ══════════════════════════════════════════════════════════════════
set -euo pipefail

PG_CONTAINER="${PG_CONTAINER:-sahool-postgres-dev}"
PG_IMAGE="postgis/postgis:15-3.4"
_random_pw() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n'; }
PG_PASSWORD="${PGPASSWORD:-$(_random_pw)}"
PG_PORT="${PGPORT:-5432}"
PG_DB="${PGDATABASE:-sahool}"
PG_USER="${PGUSER:-sahool_user}"
export PGUSER="$PG_USER"
APP_ROLE="${APP_DB_ROLE:-sahool_app}"
JOBS_ROLE="${JOBS_DB_ROLE:-sahool_jobs}"
APP_PASSWORD="${APP_DB_PASSWORD:-$(_random_pw)}"
export APP_PASSWORD INGEST_DB_PASSWORD
MIG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$(dirname "${BASH_SOURCE[0]}")/helpers/platform_role_env.sh"

: "${INGEST_DB_PASSWORD:?INGEST_DB_PASSWORD is required; refusing known development fallback}"
for secret_name in PG_PASSWORD APP_PASSWORD INGEST_DB_PASSWORD; do
  if [[ "${!secret_name}" != *[![:space:]]* ]]; then
    echo "✗ $secret_name must contain a nonblank secret" >&2
    exit 2
  fi
done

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

echo "═══ SAHOOL PostgreSQL Bootstrap ═══"

# تحقّق من Docker
if ! command -v docker >/dev/null 2>&1; then
  echo "✗ Docker غير مثبّت. ثبّته أوّلاً: https://docs.docker.com/get-docker/"
  exit 1
fi

# Validate the entire manifest before inspecting or starting a development container.
manifest=()
while IFS= read -r line || [[ -n "$line" ]]; do
  line="${line%%#*}"
  [[ "$line" =~ ^[[:space:]]*$ ]] && continue
  if [[ ! "$line" =~ ^[[:space:]]*([a-zA-Z0-9_.-]+\.sql)[[:space:]]*$ ]]; then
    echo "✗ مدخل غير صالح في MANIFEST: $line" >&2
    exit 1
  fi
  file="${BASH_REMATCH[1]}"
  if [[ ! -f "$MIG_DIR/$file" || ! -r "$MIG_DIR/$file" ]]; then
    echo "✗ ملف هجرة مفقود أو غير مقروء: $file" >&2
    exit 1
  fi
  manifest+=("$file")
done < "$MIG_DIR/MANIFEST.txt"
if (( ${#manifest[@]} == 0 )) || [[ "${manifest[${#manifest[@]}-1]}" != v206_rls_final_hardening.sql ]]; then
  echo "✗ MANIFEST must end with v206_rls_final_hardening.sql" >&2
  exit 1
fi

# ١. شغّل حاوية جديدة فقط
echo "─ ١. تشغيل حاوية PostGIS ($PG_IMAGE) ─"
if docker container inspect "$PG_CONTAINER" >/dev/null 2>&1; then
  echo "Existing container $PG_CONTAINER preserved. Select a different PG_CONTAINER and PGPORT." >&2
  exit 1
fi
POSTGRES_PASSWORD="$PG_PASSWORD" docker run -d --name "$PG_CONTAINER" \
  -e POSTGRES_PASSWORD \
  -e POSTGRES_USER="$PG_USER" \
  -e POSTGRES_DB="$PG_DB" \
  -p "127.0.0.1:${PG_PORT}:5432" \
  "$PG_IMAGE" >/dev/null
echo "  ✓ الحاوية: $PG_CONTAINER (منفذ 127.0.0.1:$PG_PORT)"

# ٢. انتظر الجاهزيّة
echo "─ ٢. انتظار جاهزيّة القاعدة ─"
# The image starts a temporary socket-only server while running init scripts.
# Read the password inside the container. A socket probe or TCP alone is insufficient.
ready=0
for ((i=1; i<=30; i++)); do
  if docker exec "$PG_CONTAINER" pg_isready -h 127.0.0.1 -p 5432 -t 2 -U "$PG_USER" -d "$PG_DB" >/dev/null 2>&1 &&
     result="$(docker exec "$PG_CONTAINER" sh -ec '
       export PGPASSWORD="$POSTGRES_PASSWORD" PGCONNECT_TIMEOUT=2 PGOPTIONS="-c statement_timeout=2000"
       exec psql -X -w -h 127.0.0.1 -p 5432 -U "$1" -d "$2" -v ON_ERROR_STOP=1 -Atqc "SELECT 1"
     ' bootstrap-probe "$PG_USER" "$PG_DB" 2>/dev/null)" && [[ "$result" == 1 ]]; then
    ready=1
    break
  fi
  if (( i < 30 )); then sleep 1; fi
done
if (( !ready )); then
  echo "✗ PostgreSQL TCP/SQL readiness timeout after 30 attempts on 127.0.0.1:5432/$PG_DB. No migrations applied." >&2
  exit 1
fi
echo "  ✓ جاهزة عبر TCP وSQL (المحاولة $i)"

# ٣. طبّق الـmigrations بالترتيب الصحيح من MANIFEST
echo "─ ٣. تطبيق الـmigrations (ترتيب MANIFEST، لا أبجدي) ─"
psql_exec() { docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" "$@"; }

# The admin password reaches only the provisioning psql process (never argv, never migrations).
psql_exec_admin() { docker exec -i -e SCOUT_GRANT_ADMIN_DB_PASSWORD "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" "$@"; }
migration_error="$(mktemp)"
trap 'rm -f "$migration_error"' EXIT
for line in "${manifest[@]}"; do
  printf "  → %-38s " "$line"
  if psql_exec < "$MIG_DIR/$line" >/dev/null 2>"$migration_error"; then
    echo "✓"
  else
    echo "✗"
    head -5 "$migration_error" | sed 's/^/      /' >&2
    exit 1
  fi
done

# ٤. التحقّق
echo "─ ٤. التحقّق ─"
echo -n "  extensions: "
psql_exec -tAc "SELECT string_agg(extname,', ') FROM pg_extension WHERE extname IN ('postgis','uuid-ossp','pgcrypto');"
echo -n "  عدد الجداول: "
psql_exec -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';"
echo "  جداول مفتاحيّة موجودة؟"
for t in fields commands events field_lifecycle sharing_keys; do
  exists=$(psql_exec -tAc "SELECT to_regclass('public.$t') IS NOT NULL;")
  [ "$exists" = "t" ] && echo "    ✓ $t" || echo "    ✗ $t مفقود"
done

# ٥. دور التطبيق المقيّد (least-privilege) لتفعيل عزل RLS وقت التشغيل
# ──────────────────────────────────────────────────────────────────
# يُنشأ **بعد** كلّ الهجرات (الجداول/الدوال/التسلسلات موجودة). الدور:
#   NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE LOGIN
# فلا يتجاوز RLS أبداً (عكس مالك الهجرات المُمتاز). يُمنح DML + EXECUTE + USAGE
# فقط — وهو كافٍ لأنّ التطبيق لا ينفّذ DDL وقت التشغيل (DML + SET LOCAL +
# استدعاء emit_event()). ALTER DEFAULT PRIVILEGES يغطّي كائنات الهجرات المستقبليّة.
# آمن لإعادة التشغيل (idempotent): إنشاء الدور محروس، والمنح غير ضارّ بالتكرار.
echo "─ ٥. إنشاء دور التطبيق المقيّد ($APP_ROLE — NOBYPASSRLS) ─"
# ملاحظة: استبدال متغيّرات psql بصيغة colon-quote لا يحدث داخل سلاسل dollar-quoted
# ($$...$$)، لذلك يُنشأ الدور عبر CREATE ROLE مشروط بـ\gexec (خارج أيّ DO)،
# ثمّ تُثبَّت السمات وكلمة السرّ بـALTER ROLE (آمن للتكرار).
docker exec -i -e APP_PASSWORD "$PG_CONTAINER" \
  psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" -v app_role="$APP_ROLE" <<'SQL'
\getenv app_pw APP_PASSWORD
-- ١) أنشئ الدور فقط إن لم يكن موجوداً (يُولّد SQL ثمّ يُنفّذ بـ\gexec)
SELECT format('CREATE ROLE %I LOGIN', :'app_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_role')
\gexec

-- ٢) ثبّت السمات الأمنيّة وكلمة السرّ (idempotent سواء أُنشئ الآن أو سابقاً)
-- NOINHERIT: يمنع توريث صلاحيّات أيّ دور عضو فيه — عقد الدور المقيَّد (IRR-F01 Gate A).
-- آمن هنا: الدور يُمنَح DML/EXECUTE/USAGE مباشرةً (لا عبر عضويّة)، فلا يُكسَر أيّ grant.
ALTER ROLE :"app_role"
  LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_pw';

-- صلاحيّات وقت التشغيل: DML + EXECUTE + USAGE فقط (لا DDL)
GRANT USAGE ON SCHEMA public TO :"app_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_role";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"app_role";
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"app_role";

-- صلاحيّات افتراضيّة لكائنات الهجرات المستقبليّة (تُمنح للمالك الذي يُنشئ الكائنات)
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO :"app_role";

-- T3 (تدقيق 2026-11-01): المنح الشامل أعلاه يُعيد EXECUTE على دوالّ DEFINER لمستوى تحكّم الإدخال
-- (يملكها sahool_ingest_resolver ذو BYPASSRLS) التي سحبتها v198/v199 من PUBLIC — مقيس: sahool_app
-- قرأ normalized_payload لمستأجر آخر عبر claim_submissions_for_projection. مستدعيها الوحيد sahool_ingest
-- (منحٌ صريح في ٥.٢). يُسحَب هنا **بعد** المنح الشامل (idempotent؛ to_regprocedure للغياب).
SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', f.sig, :'app_role')
FROM (VALUES
        ('public.claim_submissions_for_projection(integer,integer)'),
        ('public.complete_submission_projection(bigint,text,text)'),
        ('public.resolve_ingest_source(text)')
     ) AS f(sig)
WHERE to_regprocedure(f.sig) IS NOT NULL
\gexec

-- A7 (مرجع مشترك admin_boundaries): قراءة-عامّة/كتابة-محمِّل. sahool_app **SELECT فقط** —
-- تُنزَع الكتابة (طبقة مرجعيّة تتغيّر بلا provenance = انجراف صامت؛ الكتابة عبر المُحمِّل الإداريّ الموثّق).
-- (الهجرات قبل bootstrap فالجدولان موجودان.)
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
-- SEASON-RECORD-01 (v201): سجلّ موسم append-only — **لا DELETE أبداً** (التصحيح = إصدار مُبطِل).
-- يبقى SELECT/INSERT/UPDATE (قبول untrusted→accepted) — تُنزَع DELETE فقط (برهان سلبيّ).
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
echo "  ✓ الدور $APP_ROLE جاهز (NOSUPERUSER NOBYPASSRLS) + admin_boundaries SELECT-only (A7) + season_records لا-DELETE (v201)"

# ─ ٥.١ دور التحكّم لدالّة resolve_ingest_source (SCOUT-INGEST-01 B1.2b) ─
# NOSUPERUSER + BYPASSRLS + SELECT على external_ingest_sources فقط، يملك الدالّة (SECURITY DEFINER).
# FORCE RLS يسري على مالك الجدول ⇒ مالك غير BYPASS يُجوّع resolver (كلّ توكن 403). أقلّ سطح تصعيد:
# دور لا يتّصل، لا superuser، بلا DML، SELECT على جدول واحد. راجع docs/specs/...B1.2b §1.1.
echo "─ ٥.١ دور التحكّم sahool_ingest_resolver (NOSUPERUSER BYPASSRLS، مالك الدالّة فقط) ─"
psql_exec <<'SQL'
SELECT format('CREATE ROLE %I NOLOGIN', 'sahool_ingest_resolver')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sahool_ingest_resolver')
\gexec

ALTER ROLE sahool_ingest_resolver NOLOGIN NOSUPERUSER NOINHERIT BYPASSRLS NOCREATEDB NOCREATEROLE;
GRANT USAGE ON SCHEMA public TO sahool_ingest_resolver;

DO $$
BEGIN
  IF to_regclass('public.external_ingest_sources') IS NOT NULL THEN
    GRANT SELECT ON external_ingest_sources TO sahool_ingest_resolver;   -- الحدّ الأدنى (SELECT ليس DML)
  END IF;
  IF to_regprocedure('public.resolve_ingest_source(text)') IS NOT NULL THEN
    -- المالك يتجاوز FORCE (BYPASSRLS) فتعمل الدالّة قبل ضبط app.current_tenant
    EXECUTE 'ALTER FUNCTION resolve_ingest_source(TEXT) OWNER TO sahool_ingest_resolver';
  END IF;
  -- B1.3: دالّتا الإسقاط (claim/complete) SECURITY DEFINER يملكهما resolver (BYPASSRLS) فتمسحان
  -- عابراً للمستأجرين وتحدّثان projection_status دون منح UPDATE لـsahool_ingest. تحتاجان SELECT+UPDATE
  -- على external_submissions (تحديث بكرة المعالجة فقط؛ trigger الخامّ يمنع مسّ الدليل).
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
# EXECUTE على دوالّ الإدخال الثلاث لـsahool_ingest وحده (٥.٢)؛ مسحوبٌ صراحةً من $APP_ROLE في الخطوة ٥ (T3).
echo "  ✓ sahool_ingest_resolver جاهز (يملك resolve_ingest_source؛ EXECUTE لـsahool_ingest فقط)"

# ─ ٥.٢ دور خدمة الإدخال sahool_ingest (SCOUT-INGEST-01 B1.2b — scout-ingest-service) ─
# أقلّ منح: SELECT+INSERT على external_submissions + EXECUTE على resolve_ingest_source.
# NOBYPASSRLS (RLS فعّال؛ الخدمة تضبط app.current_tenant) · **لا UPDATE/DELETE** (تحديث الحالة لكاتب B1.3).
echo "─ ٥.٢ دور خدمة الإدخال sahool_ingest (NOBYPASSRLS، SELECT+INSERT فقط) ─"
docker exec -i -e INGEST_DB_PASSWORD "$PG_CONTAINER" \
  psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" <<'SQL'
\getenv ing_pw INGEST_DB_PASSWORD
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
  -- B1.3: العامل يُدرِج نموذج القراءة المملوك، ونقطة القراءة تختاره؛ التحديث عبر دالّتَي DEFINER فقط.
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
  -- SEASON-ENTRY-EVENTS-UI: نقطة detail تقرأ الأهليّة من الـVIEW المُشتقّ (security_invoker ⇒ RLS
  -- تبقى بصلاحيّات القارئ) — يحتاج منح SELECT على الـVIEW نفسه (غيابه ⇒ 503 على detail).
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
echo "  ✓ sahool_ingest جاهز (SELECT+INSERT على submissions+observations+scout_photo_evidence؛ SELECT على scouting_pins؛ SELECT+INSERT+UPDATE على مواسم v201؛ لا DELETE)"

# LAST: after every broad role grant and the ingest role. The scout-ingest admin API principal is
# NOLOGIN unless explicitly enabled with its own password (read from the environment, not argv).
echo "─ Configure scout grant administrator (default NOLOGIN) ─"
psql_exec_admin -v admin_enabled="$SCOUT_GRANT_ADMIN_DB_ENABLED" \
  -v app_role="$APP_ROLE" -v jobs_role="${JOBS_DB_ROLE:-sahool_jobs}" -v dbname="$PG_DB" \
  < "$MIG_DIR/helpers/provision_scout_photo_grant_admin.psql"

# v296/O1: the only principal allowed to write an APPROVED aquifer budget. NOLOGIN, no members;
# the owner grants it to a named approver login. Runtime roles never hold it.
echo "─ Configure water-budget approver (NOLOGIN, no members) ─"
psql_exec_admin -v app_role="$APP_ROLE" -v jobs_role="${JOBS_DB_ROLE:-sahool_jobs}" -v dbname="$PG_DB" \
  < "$MIG_DIR/helpers/provision_water_budget_approver.psql"

# Fresh installations already run the role-switched imagery writers.
echo "─ Configure dedicated sahool-platform principals (sahool_platform / sahool_platform_jobs) ─"
docker exec -i -e PLATFORM_DB_PASSWORD -e PLATFORM_JOBS_DB_PASSWORD "$PG_CONTAINER" \
  psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" \
  -v platform_enabled="$PLATFORM_ROLE_ENABLED" \
  -v platform_jobs_enabled="$PLATFORM_JOBS_ROLE_ENABLED" \
  -v revoke_direct_imagery_writes=true -v allow_imagery_write_rollback=false \
  -v app_role="$APP_ROLE" -v jobs_role="${JOBS_DB_ROLE:-sahool_jobs}" -v dbname="$PG_DB" \
  < "$MIG_DIR/helpers/provision_platform_roles.psql"

echo ""
echo "═══ تمّ ✓ ═══"
# نموذج الدورين: الهجرات بالمالك المُمتاز، التطبيق بالدور المقيّد ليبقى RLS فعّالاً.
echo "للهجرات والإدارة استخدم $PG_USER على 127.0.0.1:$PG_PORT/$PG_DB."
echo "للخدمات المشتركة استخدم $APP_ROLE على قاعدة البيانات نفسها."
echo "للمنصّة: DATABASE_URL بحساب sahool_platform وJOBS_DATABASE_URL بحساب sahool_platform_jobs."
echo "لتوصيل الخدمات استخدم كلمات المرور التي زوّدت بها المهيّئ."
echo "⚠ لا توجّه التطبيق لـ$PG_USER (مُمتاز/superuser ⇒ يتجاوز RLS ويُبطل عزل المستأجرين)."
echo "للإيقاف:  docker rm -f $PG_CONTAINER"
