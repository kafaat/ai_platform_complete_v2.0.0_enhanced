"""بوّابة الكتالوج الموحّد (U0+U1+U2) — تثبيت الجرد، الأسماء القانونيّة، والحتميّة.

U0: تثبيت الجرد الحاليّ — 33 مكوّن backend و1015 تركيبة Method/Path فريدة، بلا drift.
U1: كلّ مكوّن له اسم قانونيّ واحد؛ erp-bridge قانونيّ وodoo-bridge اسم مستعار؛
    compose/DNS تُربط بالقانونيّ ولا تُعامل كمكوّنات مستقلّة.
U2: المُصرِّف حتميّ — إعادة التوليد تنتج نفس البصمة بايتاً-ببايت (--check).
U3: wired مدفوع بأدلّة fail-closed (بوّابة العقود المُقوّاة): 28 مستهلَكاً مثبتاً،
    agriai-engine غير-مستهلَك عمداً (بمُحفِّز إعادة فتح)، qdrant-seed وgis-workflow-service
    مهمّتان مستقلّتان؛ سجلّ ملكيّة الجداول نظيف (مدخل IF الزائف أُزيل من مصدره).
U4: كلّ مجموعة تكرار (method,path) مقاسة تحمل قراراً بشريّاً صالحاً (تصنيف + سبب +
    انتهاء للمؤقّت)، وكلّ إعفاء واجهة محكوم بمالك/انتهاء/تتبّع؛ فحص الانتهاء الزمنيّ
    في --enforce-expiry فقط فلا يلوّث حتميّة المخرجات.

الصدق: قدرات U2 مشتقّة آليّاً (curated=false) ولا تحمل دلالات حَوكميّة مُختلَقة
(approval/idempotency/سياق تبقى null حتى تُعلَن صراحةً في U5).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
COMPILER = ROOT / "scripts" / "architecture" / "build_platform_catalog.py"
CATALOG = ROOT / "platform_catalog.generated.json"

# 2026-09-10: +1 authenticated registered COG tile route; domain budget remains 629.
# 2026-09-16: +1 guardrails /v1/evaluate (B6, read-only); domain budget still 629.
# 2026-09-21: +2 raster-service owner write commands (D1): POST /v1/fields/{field_id}/cache-invalidations
#   وPOST /v1/registry/cogs — الكتابةُ إلى raster_cache_invalidations/raster_registry انتقلت من
#   المنصّة إلى مالكها. جردٌ مقيس في خدمةٍ أخرى؛ ميزانيّةُ مسارات المنصّة لم تُمَسّ.
# U0 — الأرقام المُثبَّتة (تغييرها المتعمَّد = قرار معماريّ يُحدَّث هنا بوعي)
# 2026-10-17: 32 → 31 — أُزيل weather-polygon-worker بقرار مالك
#   (WEATHER-FORECAST-TOPIC-HAS-NO-PUBLISHER-01): عاملٌ يشترك في موضوعٍ لا ناشرَ له. مكوّنٌ خرج
#   من الشجرة كلّها لا مكوّنٌ سقط من الجرد؛ ومستهلَكوه المثبتون 29 → 28 بالسبب نفسه.
# 2026-10-23: 31 → 32 بإضافة realtime-session إلى الجرد من مصدره؛ المكوّن مستقلّ،
#   لا زيادة في عدد backend المستهلَك المثبت (28)، ولا رفع لميزانية Platform البالغة 629.
# 2026-10-24: native realtime-agent adds one backend component, no HTTP routes.
PINNED_BACKEND_COMPONENTS = 33
# 2026-09-29: +1 GET /api/v1/fields/{field_id}/indicator-observations/{view} (M4) — واجهةُ
#   قراءةٍ مُصادَقة تُظهِر ملاحظات المؤشّرات لحقلٍ عبر المنصّة؛ قدرةٌ واحدةٌ جديدة
#   (sahool-platform.fields.field_id.indicator-observations، field+tenant-scoped) مع إعفاء
#   واجهةٍ محكوم. جردٌ مقيس (route_rows 1121→1122)، وميزانيّةُ المسارات 629/629 (لا رفعُ سقف).
# 2026-10-06: +1 GET /v1/execution-plans/{execution_plan_id} (decision-service) — قراءةٌ حيّة لحالة
#   الخطّة يُعيد بها مسارُ الريّ اليدويّ التحقّقَ عند البدء والتأكيد
#   (IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01). المسارُ في decision-service لا في المنصّة،
#   فميزانيّةُ مسارات المنصّة لم تُمَسّ. جردٌ مقيس لا رفعُ سقف.
# 2026-10-18 (#1211): +3 measured routes: raster POST/GET imagery-ingestion-requests
# and decision GET execution-requests/{execution_request_id}/observation-context.
# Platform domain route budget is unchanged.
# 2026-10-18: +1 POST /v1/reports/weekly-field-insights in vegetation-analysis-service.
# Authenticated response-only snapshot; no platform-domain route added.
# 2026-10-23: 1008 → 1011 من ثلاثة مسارات أعمال جديدة في realtime-session؛
#   health/ready يشتركان في نصوص قائمة فلا يزيدان الجرد الفريد. قياس المصدر لا رفع سقف 629.
# 2026-10-24: + internal worker context and signed webhook routes in session service.
# 2026-11-10: +1 GET /v1/evidence/vegetation-snapshots/latest (decision-service): point-in-time
#   vegetation read for the irrigation candidate's AC-1 lineage. A different service, so the
#   platform domain route budget is untouched. Measured inventory, not a ceiling raise.
# 2026-11-14 (chain A, v260 scout photo): +2 GET and POST
#   /internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo in scout-ingest-service
#   (media_api.py), the observation photo's single source. The gateway serves them as
#   /api/v1/scouting-media/...; a different service, so the platform domain route budget stays
#   629/629. Measured inventory (route_inventory.generated.json 1015 -> 1017), not a ceiling raise.
# 2026-11-12 (Decision_Source_Continuation): +1 POST /v1/evidence/field-counts (decision-service,
#   a different service: the platform route budget is untouched); -2 the inventory no longer
#   counts the test-only GET /probe and the unmounted reference POST /api/chat. Measured on a
#   regenerated copy of this tree: 1015 -> 1014. (The delivery's 1030 counts 16 paths of other
#   v26 packages that this tree does not have.)
# 2026-11-14 (carrier D: chain A + Decision_Source_Continuation): the two measured deltas
#   above both start from 1015 and touch disjoint texts, so they add: 1015 + 2 - 1 = 1016.
# 2026-11-14 (scout photo phases 4-11, #1440): +21 unique method/path, all in scout-ingest-service
#   under /internal/scouting-media/ (9 GET, 12 POST: grants admin, detection/lab/human-review/
#   treatment/season-link events, tissue samples and custody, retention, photo context). None are
#   removed. A different service, so the platform route budget stays 629/629. Measured as the set
#   difference of route_inventory.generated.json against main 9b50df12b: 1016 -> 1037.
# 2026-11-15 (gap P6, #1456): +2 unique method/path in soil-service, both service-token routes:
#   POST /v1/fields/{field_id}/soil/sampling-plan-copies and
#   POST /v1/fields/{field_id}/soil/sampling-plan-copies/{plan_id}/origin. None are removed. A
#   different service, so the platform route budget is untouched. Measured inventory: 1037 -> 1039.
# 2026-11-14 (field-management task/inspection routes, v274-v277, #1460 in carrier E #1485): +9
#   unique method/path, all in field-management-service under /internal/field-tasks/ (4 GET, 5 POST:
#   inspection assignees, pin inspection task, hand-off and its accept/reassign/finding, task cost
#   trace, expense link). None removed. A different service: the platform route budget stays
#   629/629. Measured on top of #1456: 1039 -> 1048.
# 2026-11-16 (W1-20, remote-7 / scout-5, v282): +2 unique method/path, POST and GET
#   /internal/field-tasks/scouting in field-management-service (fm_scouting_tasks.py): the
#   vegetation anomaly's ground-scouting task, service-token routes. None removed. A different
#   service: the platform route budget is untouched. Measured on a regenerated copy of the Wave 0
#   carrier tree with this change (generate_service_inventory + build_platform_catalog): 1048 -> 1050.
# 2026-11-16 (W4-09, routes-10): -6 unique method/path. Six dead sahool-platform routes retired
#   (GET /api/v1/registry/{report-fields,device-types,data-quality-rules}, POST
#   /v1/phase10/learning/{feature-schema,online-update,experiments/evaluate}); no caller anywhere.
#   Nothing added. The platform domain ceiling drops 629 -> 623 with them. Measured with
#   verify_all_generated.py --fix on this tree: 1050 -> 1044.
# 2026-11-16 (W1-11, v286 canonical observations): +1 unique method/path, POST
#   /internal/v1/observations in indicators-service (the store raster-service pushes each published
#   asset to; service-token route). None removed. A different service: the platform route budget is
#   untouched. Measured on the regenerated dc carrier catalog (#1507): 1050 -> 1051.
# 2026-11-16 (W1-11 pull form, owner decision of the same day): +1 net unique method/path. Removed:
#   POST /internal/v1/observations in indicators-service (raster-service no longer pushes; the
#   push closed the [indicators-service, raster-service] architecture-graph cycle). Added: GET
#   /internal/v1/observation-outbox and POST /internal/v1/observation-outbox/acknowledgements in
#   raster-service (the feed indicators-service's drain pulls; service token + X-Tenant-Id). No
#   platform route touched. Measured on a regenerated copy of this tree (generate_service_inventory
#   + build_platform_catalog): 1051 -> 1052.
# 2026-11-16 (merge of #1508 into #1507): W4-09's -6 and W1-11's +2 net combine: 1050 - 6 + 2 = 1046.
# 2026-11-17 (W1-11 hardening, owner acceptance conditions): +1 unique method/path, POST
#   /internal/v1/observation-outbox/requeue in raster-service (operator's explicit re-queue of a
#   conflict / rejected outbox entry; service token + operator token). None removed. The GET
#   feed gains a status filter (same path). No platform route touched: 1046 -> 1047.
# 2026-11-17 (W4-09 continued, owner decision 2026-11-16): -6 unique method/path. Six more dead
#   service-token sahool-platform routes retired (POST /v1/phase10/learning/{drift,retraining/plan,
#   champion-challenger}, POST /v1/phase11/federation/{agents/propose,experiments/shadow,
#   runtime/reputation/update}); no caller anywhere. Nothing added. The platform domain ceiling
#   stays 623, so the margin is 6 again. Measured on a copy of this tree
#   (generate_service_inventory + build_platform_catalog): 1047 -> 1041 (1044 -> 1038 on its own base; merged after #1507).
# 2026-11-24 (inspection owner bridge, #1598, off by default): +8 unique method/path, none
#   removed. field-management-service (fm_verification.py, service-token routes): GET
#   .../tasks/{task_id}/verification-context, POST .../tasks/{task_id}/verification-links, POST
#   .../verification-links/{link_id}/assessments, GET .../verification-deliveries/{delivery_id},
#   GET .../verification-assessments/{assessment_id} and POST
#   .../verification-deliveries/{delivery_id}/deliver, all under /internal/field-tasks/fields/{field_id}.
#   vegetation-analysis-service (routers/verification.py, S2S receiver): GET
#   /internal/anomalies/{anomaly_ref}/verification-context and POST .../verification-results.
#   Other services: the platform route budget is untouched. Measured with
#   verify_all_generated.py --fix on this tree: 1048 -> 1056.
# +5 (2026-12-12): two field-owner draft routes, two Advisor approval routes and
# the signed reviewer check. All are service routes. The platform route budget is unchanged.
# +6 (2026-12-23), carrier C-F180-06: two sahool-platform routes that make it the only writer of
#   its tables (DW-01/DW-02, #1999): POST /internal/notifications/delivery/attempts and
#   POST /internal/market/sales-listings (domain routes 622 of 623, budget not raised); and four
#   DATA-01 task owner routes in field-management-service (ADR-0044, #2014):
#   POST /internal/field-tasks/tasks, PATCH /internal/field-tasks/tasks/{task_id},
#   GET /internal/field-tasks/events and POST /internal/field-tasks/events/ack: 1062 -> 1068.
# +1 (2026-12-23), carrier C-F180-02: WAT-11, POST /api/v1/irrigation/water-sources/{source_id}/
#   quality-samples in sahool-platform (domain routes 623 of 623, budget not raised): 1068 -> 1069.
# +2 (2026-12-23): SM-03 soil-sensor calibration in soil-service (routers/p5_certification.py):
#   POST /v1/soil/fields/{field_id}/sensor-calibrations and POST
#   /v1/soil/fields/{field_id}/sensor-calibrations/{calibration_id}/approve. Another service, so
#   the platform route budget is untouched. Measured with verify_all_generated.py --fix: 1069 -> 1071.
# 1071 → 1072: PR 2040, actuator-service `GET /v1/openings/unconfirmed-closes` (its `GET /metrics`
# is a method and path that other services already have).
# 1072 → 1073: PR 2048, supervisor-agent `POST /v1/agriai/{operation}`, which asks the Platform for
#   the caller's field grant before it calls the engine. Another service, so the platform route
#   budget is untouched.
# +9 (2026-12-24): Farmland wave 5 (v320, ADR-0057) in field-management-service, under
#   /internal/field-tasks — corrective findings: POST and GET fields/{field_id}/corrective-findings,
#   GET .../{finding_id} and POST .../{finding_id}/actions; farm assets: POST and GET
#   farms/{farm_id}/assets, GET .../{asset_id}, POST .../{asset_id}/revisions and
#   POST .../{asset_id}/as-built. Another service, so the platform route budget is untouched. 1073 -> 1082.
# +2 (2026-12-25): PR 2068 in decision-service, the live runs of a sealed automatic irrigation:
#   GET /v1/automatic-runs/live and POST
#   /v1/dispatch-authorizations/{dispatch_authorization_id}/automatic-run/end. Another service, so
#   the platform route budget is untouched. 1082 -> 1084.
# +1 (2026-12-25): raster-service POST /internal/v1/ndvi/current-batch, a service-only
# read for vegetation. Measured 1084 -> 1085, with no change to sahool-platform routes.
# +4 (2026-12-26, PR 2124): raster-service lists, records, reviews and withdraws the quality
# record of a drone image; the four are named in the test below. Not platform routes.
# +1 restored read-only actuator safety status, asserted below.
# +2 Scout incident recordings. The upload and retrieval owners are pinned below.
PINNED_UNIQUE_METHOD_PATH = 1093  # +1 realtime device provisioning (farm- and operator-gated). +1 raster current-batch (see above). +2 (2026-12-25): PR 2068 (see above). +9 (2026-12-24): wave 5 (see above). +9 (2026-12-23): carriers C-F180-06 and C-F180-02 (see above). -2 (2026-12-07): #1766 route-budget decision (option a) retires POST /api/v1/calibration/{region}/evidence and POST /api/v1/calibration/{region}/adapt in sahool-platform (domain routes 619 of 623; the budget is not changed). +2 (2026-12-06): owner calibration patch (#1766) — POST /api/v1/calibration/{region}/evidence/review and POST /api/v1/calibration/fields/{field_id}/irrigation-raw in sahool-platform (domain routes 621 of 623; the budget is not raised). +8 (2026-11-24): inspection owner bridge (#1598) — six field-management verification routes and the vegetation-analysis receiver's two internal routes (see above); other services, so the platform route budget is untouched. +2 (2026-11-23): G14 governed learning review in sahool-platform — GET /api/v1/learning/governed-proposals and POST /api/v1/learning/governed-proposals/{kind}/{proposal_id}/review (domain routes 619 of 623). +5 (2026-11-21): Xiaozhi package — realtime-session POST /api/v1/realtime/xiaozhi/leases, DELETE /api/v1/realtime/xiaozhi/leases/{session_id} and WEBSOCKET /xiaozhi/v1/ (opt-in gateway, off by default), plus GET and DELETE on the MCP streamable-HTTP endpoint in mcp_servers (registered on a configurable path, so the inventory records `<dynamic>`); other services, so the platform route budget is untouched. -6 (2026-11-17): W4-09 continued, six more dead platform routes retired (see above). +1 (2026-11-17): W1-11 outbox operator re-queue (see above). +2 net (2026-11-16): W1-11 observation store, pull form (see above). -6 (2026-11-16): W4-09 dead platform routes retired (see above). +2 (2026-11-16): W1-20 anomaly scouting tasks (see above). +9 (2026-11-14): field-management task/inspection routes (see above). +2 (2026-11-15): P6 soil-service plan-copy routes (see above). +21 (2026-11-14): scout photo phases 4-11 in scout-ingest (see above). +1 net (carrier D 2026-11-14: +2 chain A, -1 decision source; see above). +2 (2026-11-14): scout-ingest photo GET/POST (see above). -1 net (2026-11-12, see above). +1 (2026-11-10): decision-service vegetation point-in-time read (see above). +1 (2026-11-07): GET /v1/commands/{command_id} in actuator-service — v238 command delivery state read (GATE-01 batch 3); a different service, so the platform route budget is untouched. +1 (2026-10-06): decision-service execution-plan state (انظر أعلاه). +1 (2026-09-29): M4 indicator-observations (انظر أعلاه). +2 (2026-09-21): D1 raster owner write commands (انظر أعلاه). +1 (2026-09-16): POST /v1/evaluate في guardrails-engine — مسارُ تقييمٍ بلا كتابة (B6) يُرجِع دائماً allowed=false. جردٌ مقيس لا رفعُ سقف: ميزانيّةُ مسارات المنصّة لم تُمَسّ (628/629، الهامش 1) لأنّ المسار في خدمةٍ أخرى. #3: PA-003 yield-map ingestion + records routes; +1: GET /runtime-identity (weather+soil+platform build identity); +1: POST /api/v1/scenario/economics (economic_scenarios wiring); +2: API-VERSIONING-GUARD-IS-A-MIRROR-01 Agent D slice 3 (2026-07-30) -- local-ai-rag's POST /query and POST /ingest moved to /v1/query and /v1/ingest, splitting what used to be one shared unique text (with ai_agronomist/rag-retrieval) into two distinct texts each; -1: Agent D slice 5 (2026-07-30) -- rag-retrieval's POST /search and agriai-engine's POST /simulate + POST /replay/verify moved to /v1/* net-neutral (bare text disappears, versioned text appears); rag-retrieval's POST /ingest and agriai-engine's POST /recommend moved into already-existing /v1/ingest and /v1/recommend texts (local-ai-rag's, ai_agronomist's), so their bare texts simply vanish (-2); agriai-engine's POST /plan moved to /v1/plan (+1 new text) but bare /plan does NOT vanish -- generate_service_inventory.py has the same APIRouter(prefix=...) composition blind spot fixed in api_versioning_policy_guard.py (PR #717) but never patched here, so sahool-platform's phase9 /plan (really /v1/phase9/autonomy/plan) still misreports as bare /plan in route_inventory.generated.json, keeping bare /plan alive as a phantom single-owner text (net 0 for /plan, not -1); tracked as a new gap, not fixed in this slice; +6: Option B (2026-07-30) -- generate_service_inventory.py's own APIRouter(prefix=...) blind spot finally fixed (matching PR #717's sibling fix), composing all 99 routes across the six sahool-platform prefixed files to their real served paths. Bare /plan now genuinely vanishes (sahool-platform's phase9 route composes to /v1/phase9/autonomy/plan, closing the previously-tracked phantom -- net 0, one new text replaces one vanishing text); +2 from GET /stac and GET /stac/collections splitting away from raster-service's real routes of the same bare text into sahool-platform's own composed /api/v1/gis/cloud-native/stac[/collections] (raster's unique entry survives unchanged, sahool's composed path is new); +4 from bare texts that were shared *within* the six prefixed files themselves before composition -- POST /cycle (phase9, phase10, phase11, phase12/ecosystem: 4 rows collapsed into 1 unique bare text pre-fix, now 4 distinct prefixed texts, +3) and POST /models/register (phase9, phase10: 2 rows collapsed into 1 pre-fix, now 2 distinct texts, +1)


def _catalog() -> dict:
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def test_u0_inventory_pinned() -> None:
    counts = _catalog()["counts"]
    assert counts["backend_components"] == PINNED_BACKEND_COMPONENTS
    assert counts["unique_method_path"] == PINNED_UNIQUE_METHOD_PATH
    records = "/v1/fields/{field_id}/drone-quality-records"
    routes = json.loads((ROOT / "route_inventory.generated.json").read_text(encoding="utf-8"))
    recordings = "/internal/scouting-media/fields/{field_id}/pins/{pin_id}/recordings"
    assert {
        (route["service"], route["method"], route["path"].removeprefix(recordings))
        for route in routes
        if route["path"].startswith(recordings)
    } == {
        ("scout-ingest-service", "POST", ""),
        ("scout-ingest-service", "GET", "/{evidence_id}"),
    }
    assert {
        (route["service"], route["method"]) for route in routes if route["path"] == "/safety-status"
    } == {("actuator-service", "GET")}
    assert {
        (route["service"], route["method"], route["path"].removeprefix(records))
        for route in routes
        if route["path"].startswith(records)
    } == {
        ("raster-service", "GET", ""),
        ("raster-service", "POST", ""),
        ("raster-service", "POST", "/{record_id}/review"),
        ("raster-service", "POST", "/{record_id}/withdrawal"),
    }
    # frontend + mobile مكوّنا كتالوج من الطراز الأوّل
    # +4: frontend/mobile (U1) + telegram-bot/notification-agent — يتيمان مقيسان من
    # compose (bots/telegram · agents/notification) كشفهما قياس build في ARCH-S2
    # فدخلا الجرد القانونيّ بدل بقائهما خارج كلّ تصنيف. توسعة جردٍ مقيسة، لا رفع أساس.
    assert counts["components"] == PINNED_BACKEND_COMPONENTS + 4


def test_u2_compiler_is_deterministic_and_no_drift() -> None:
    """--check يعيد البناء ويقارن بايتاً-ببايت — drift أو لا-حتميّة ⇒ فشل."""
    proc = subprocess.run(
        [sys.executable, str(COMPILER), "--check"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert proc.returncode == 0, (
        f"platform-catalog drift/non-determinism:\n{proc.stdout}{proc.stderr}"
    )


def test_u1_erp_bridge_canonical_and_alias() -> None:
    cat = _catalog()
    comps = {c["component_id"]: c for c in cat["components"]}
    assert "erp-bridge" in comps, "erp-bridge هو الاسم القانونيّ"
    assert "odoo-bridge" not in comps, "odoo-bridge اسم مستعار — لا يظهر كمكوّن مستقلّ"
    aliases = set(comps["erp-bridge"]["aliases"])
    assert "odoo-bridge" in aliases
    # صفّا الجرد وcompose كلاهما انصهرا في القانونيّ
    assert comps["erp-bridge"]["sources"]["service_inventory"] == "odoo-bridge"
    assert any(a.startswith("sahool-") for a in aliases)


def test_u1_no_component_split_identity() -> None:
    """لا مكوّن يظهر مرّتين بهويّتين (اسم compose واسم جرد)."""
    cat = _catalog()
    ids = [c["component_id"] for c in cat["components"]]
    assert len(ids) == len(set(ids))
    # لا component_id يبدأ بـsahool- (بادئة compose عرضٌ لا هويّة) — عدا الاسم
    # الحقيقيّ الوحيد sahool-platform.
    offenders = [i for i in ids if i.startswith("sahool-") and i != "sahool-platform"]
    assert not offenders, offenders


def test_ownership_conflicts_are_zero() -> None:
    """U3: التطبيع القانونيّ أذاب انحراف الأسماء، والمدخل الزائف (جدول ``IF`` —
    أثر CREATE TABLE IF NOT EXISTS) أُزيل من مصدره db_ownership.yml — السجلّ نظيف،
    وأيّ تعارض جديد يُفشِل بوّابة الحَوكمة U3 في المُصرِّف نفسه."""
    conflicts = json.loads(
        (ROOT / "ownership_conflicts.generated.json").read_text(encoding="utf-8")
    )["conflicts"]
    assert conflicts == [], conflicts
    ownership = (ROOT / "docs" / "architecture" / "db_ownership.yml").read_text(encoding="utf-8")
    assert "\n  IF:\n" not in ownership


def test_u3_wired_is_evidence_driven() -> None:
    """U3: السلك من أدلّة بوّابة العقود المُقوّاة لا من تخمينات compose —
    28 مستهلَكاً مثبتاً؛ agriai-engine غير-مستهلَك عمداً (False + مُحفِّز إعادة فتح)؛
    qdrant-seed وgis-workflow-service مهمّتان مستقلّتان (null)."""
    comps = {c["component_id"]: c for c in _catalog()["components"]}
    agriai = comps["agriai-engine"]
    assert agriai["status"]["wired"] is False
    assert agriai["consumer_contract"]["wiring_disposition"] == "intentional-unconsumed"
    assert agriai["consumer_contract"]["reopen_trigger"], "غير-مستهلَك عمداً بلا مُحفِّز = إخفاء"
    for job in ("qdrant-seed", "gis-workflow-service"):
        assert comps[job]["status"]["wired"] is None
        assert comps[job]["consumer_contract"]["wiring_disposition"] == "standalone-job"
    backend_wired = [
        c["component_id"]
        for c in comps.values()
        if c["status"]["wired"] is True and c["consumer_contract"]["declared"]
    ]
    assert len(backend_wired) == 30, sorted(
        backend_wired
    )  # + session UI and native worker consumers
    # كلّ مكوّن backend مصرَّح عقده وأدلّته صالحة (fail-closed مرّت)
    for c in comps.values():
        if c["consumer_contract"]["declared"]:
            assert c["consumer_contract"]["evidence_valid"] is True, c["component_id"]


def test_u4_all_duplicate_groups_carry_valid_decisions() -> None:
    """U4: كلّ مجموعة تكرار مقاسة مصنَّفة بقرار له سبب؛ المؤقّت يحمل انتهاءً؛
    الواجهات القديمة تسمّي مالكاً قانونيّاً وواجهةً مختلفَين وكلاهما عضو المجموعة.

    15 ⇒ 13 (2026-07-30، API-VERSIONING-GUARD-IS-A-MIRROR-01 شريحة الوكيل D الثالثة):
    ``POST /query`` (agriai-advisor مقابل local-ai-rag) و``POST /ingest`` (rag-retrieval
    مقابل local-ai-rag) لم يعودا مجموعتَي تكرار بعد أن انتقل جانب local-ai-rag إلى
    ``/v1/query``/``/v1/ingest`` — عضو واحد متبقٍّ لكلّ نصّ، فلا حاجة لقرار تصنيف تكرار.
    قرارا `config/platform_catalog_overrides.yml` المقابلان أُزيلا (لا أُعيد ربطهما بمسار
    جديد كما حدث مع ``/products`` سابقاً، إذ لم يبقَ عضوان يتشاركان النصّ نفسه).

    13 ⇒ 14 (2026-07-30، API-VERSIONING-GUARD-IS-A-MIRROR-01 شريحة الوكيل D الخامسة):
    ``POST /plan`` أُزيل (بات ``stale decision`` — عضو حقيقيّ واحد فقط بعد هجرة
    agriai-engine؛ العضو الآخر المُتبقّي ظاهريّاً هو مصدر خطأ تصنيفيّ سابق الوجود في
    ``generate_service_inventory.py``، غير مُصلَح هنا). أُضيف قراران جديدان: ``POST
    /v1/ingest`` (rag-retrieval × local-ai-rag) و``POST /v1/recommend`` (agriai-engine ×
    ai_agronomist) — تطابقا نصّيّاً عرضاً بعد هجرات مستقلّة.

    14 ⇒ 12 (2026-07-30، Option B): مصدر الخطأ التصنيفيّ ذاته المذكور أعلاه صار مُصلَحاً
    الآن في ``generate_service_inventory.py`` (يطابق إصلاح PR #717 للمولِّد الشقيق
    ``api_versioning_policy_guard.py`` تماماً) — ``GET /stac`` و``GET /stac/collections``
    باتا ``stale decision`` معاً: عضوهما الوحيد الحقيقيّ الباقي هو raster-service بعد أن
    صارت مسارات ``gis_cloud_native.py`` بسحول-بلاتفورم تُقرَأ بصيغتها المركَّبة الحقيقيّة
    (``/api/v1/gis/cloud-native/stac``[``/collections``]) بدل النصّ الخام المُضلِّل. حُذف
    القراران المقابلان من ``config/platform_catalog_overrides.yml`` نهائيّاً (لا إعادة ربط
    — لم يبقَ عضوان يتشاركان النصّ نفسه)."""
    cat = _catalog()
    groups = cat["cross_service_duplicate_method_paths"]
    assert cat["counts"]["duplicate_groups_classified"] == len(groups) == 12
    for g in groups:
        assert g["classified"] is True, g
        assert g["classification"], g
        assert str(g["decision"]).strip(), g
        if g["classification"] == "legacy_bff_facade":
            assert g["canonical_owner"] and g["facade"], g
            assert g["canonical_owner"] != g["facade"], g
            assert g["canonical_owner"] in g["components"], g
            assert g["facade"] in g["components"], g
    facades = {
        (g["method"], g["path"]): g["canonical_owner"]
        for g in groups
        if g["classification"] == "legacy_bff_facade"
    }
    # (POST /plan لم يعد legacy_bff_facade هنا -- انظر شرح ٩٩٢/١٤ أعلاه: بعد هجرة
    # agriai-engine إلى /v1/plan، العضو الوحيد الحقيقيّ المتبقّي لبادئة /plan الخام هو
    # agriai-engine نفسه [الذي هاجر]، فلم يعد عقداً مُكرَّراً يحتاج قرار واجهة/مالك.)
    # (GET /stac و GET /stac/collections لم يعودا legacy_bff_facade هنا أيضاً -- انظر شرح
    # ١٤⇒١٢ أعلاه: بعد إصلاح Option B لـgenerate_service_inventory.py، raster-service هو
    # العضو الوحيد الحقيقيّ الباقي لكلا النصّين، فلم يعودا عقدين مُكرَّرين يحتاجان قرار
    # واجهة/مالك -- لم يُعد أيّهما في facades إطلاقاً.)
    assert ("GET", "/stac") not in facades
    assert ("GET", "/stac/collections") not in facades


def test_u4_ui_waivers_governed() -> None:
    """U4: كلّ الإعفاءات محكومة — مالك (مكوّن كتالوج فعليّ) + انتهاء صالح
    + تتبّع؛ ومالك إعفاءات break-glass مُشتقّ من مصدر مساره لا من الافتراض الأعمى.

    بعد ربط الإجراءات الـ17 على الويب والجوال بقي 37 إعفاءً. رُبطت 13 منها بأدوات الحقل والأمان فبقي 24.
    2026-12-23: العدد 55 (كان 54): إعفاء `backlog-ui` مؤقّت لـ`POST /api/v1/irrigation/water-sources/{source_id}/quality-samples`
    (كاتب WAT-11، #2001؛ يتتبّعه `WAT-11-WATER-QUALITY-ENTRY-UI`، وينقضي 2027-03-31).
    2026-12-06: العدد 54 (كان 53): إعفاء `backlog-ui` مؤقّت لـ`POST /api/v1/calibration/fields/{field_id}/irrigation-raw`
    (رقعة المعايرة من المالك، #1766) — لا شاشة تستدعيه بعد؛ تتبّع CALIBRATION-REVIEW-AND-FIELD-RAW-ACTIVATION-HAVE-NO-UI-01
    وانتهاء 2027-01-31. مسار المراجعة `/evidence/review` في العقد الملزِم بعميلٍ في
    frontend/src/services/api/calibration.ts (submitStressEvidenceReview)، لا بإعفاء.
    2026-11-23 (مراجعة كلّ بند بقرار المالك): العدد 53 (كان 55): أُزيل إعفاءا
    `/api/v1/irrigation/mpc/capabilities` و`/api/v1/fields/{field_id}/irrigation/mpc/hourly-recommendation`
    لأنّ لهما مستدعياً فعليّاً في الواجهة (MpcGovernanceCard وIrrigationDecisionCard في MapHub) فانتقلا إلى
    العقد الملزِم؛ وصار 13 إعفاءً دائماً بدليلٍ تصميميّ موثَّق ومالك، فالدائمة 17 (أُعيد `/api/v1/auth/signup` مؤقّتاً: نقطة dev لا تنشئ حساباً وإعفاؤها يحتاج قرار المالك؛ و`decision/dispatch/consume` مؤقّتاً: صلاحيّة بشريّة ودَين واجهة P0).
    2026-11-23: العدد 55 (كان 56): حُذف إعفاء `/api/v1/decisions/{decision_id}/execution-plan` بقرار
    المالك — للمسار واجهة فعليّة (frontend/src/services/api/irrigationManualCreation.ts) فانتقل إلى
    العقد الملزِم في config/endpoint_ui_coverage.json بدل إعفاء ميّت.
    2026-11-23: العدد 56 (كان 54): إعفاءا `backlog-ui` لمسارَي مراجعة مقترحات التعلّم المحكومة
    (G14) في sahool-platform — مسار خادم بلا شاشة بعد، مؤقّتان حتّى 2026-12-31.
    2026-11-21: العدد 54 (كان 52): إعفاءا `backlog-ui` لمسارَي جلسة جهاز Xiaozhi في realtime-session
    (`POST /api/v1/realtime/xiaozhi/leases` و`DELETE .../{session_id}`): خطوة تزويد بشريّة بموافقة صريحة
    تُدار اليوم بدليل التشغيل لا بشاشة؛ مالك وتتبّع `XIAOZHI-DEVICE-LEASE-UI` وانتهاء 2026-12-31.
    2026-11-14: العدد 52 (كان 53): حُذف إعفاء ui-waiver-028 لـ`POST /api/v1/lab/samples/{sample_id}/transition`
    (chain A، رحلة الحقل والمختبر v26) — المسار صار في العقد الملزِم بدليل واجهة فعليّ
    (frontend/src/services/api.ts يستدعيه لمراجعة العيّنة واعتمادها)، فلا إعفاء ميّت.
    2026-10-24: العدد 53؛ واجهتا الاتصال تربطان الجلسات فعليًا فحُذف الإعفاءان المؤقتان.
    تاريخيًا 2026-10-23: العدد 55 (كان 53): إعفاءا `backlog-ui` مؤقّتان لخدمة realtime-session
    التي لا واجهة لها بعد؛ كلاهما مُعلَن بتتبّع وانتهاء 2026-11-22، لا إخفاء لدين UI.
    وقبله 53 (كان 52): إعفاء `backlog-ui` لـ`GET /api/v1/fields/{field_id}/indicator-observations/{view}`
    (M4، مراجعة v25) — العقدُ كُشِف خادميّاً ولوحةُ المؤشّرات لم تُربَط به بعد.
    وقبله 52 (كان 51): أُضيف إعفاء `backlog-ui` لـ`POST /api/v1/scenario/economics`
    — نقطة موجودة بلا شاشة بعد، فالدَّين مُعلَن بانتهاء صالح وتتبّع بدل ادّعاء تغطية.
    وقبله 51 (كان 49): إعفاءا PA-003 لمسارَي استيعاب/سجلّات خرائط الغلّة
    (مستوى بيانات خلفيّ/مكتبيّ بلا شاشة مستخدم نهائيّ)."""
    cat = _catalog()
    waivers = cat["ui_waiver_governance"]
    # Farm tools and security checks removed thirteen additional waivers.
    assert len(waivers) == cat["counts"]["ui_waivers"] == 24
    component_ids = {c["component_id"] for c in cat["components"]}
    from datetime import date

    source = json.loads(
        (ROOT / "config/endpoint_ui_coverage_waivers.json").read_text(encoding="utf-8")
    )
    permanent = {s["endpoint"] for s in source["waivers"] if s.get("permanent") is True}
    # خرج مسار طلب المهمة من إعفاءات 2026-11-23 بعد ربطه بشاشة الموافقات.
    # نثبت هوية كل إعفاء متبقٍّ حتى لا يحل مسار جديد محل مسار آخر بصمت.
    assert permanent == {
        "/api/v1/learning/activation-commands/{activation_command_id}/claim",
        "/api/v1/learning/activation-commands/{activation_command_id}/receipt",
        "/api/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command",
        "/api/v1/weather/env-doctor",
        "/api/v1/weather/observability",
        "/api/v1/weather/rate-limit/backend",
        "/api/v1/weather/runtime-contract",
        "/api/v1/weather/runtime-smoke-plan",
        "/api/v1/weather/self-test",
        "/api/v1/weather/tile-cache/backend",
        "/api/v1/weather/tile-cache/prune",
        "/api/v1/weather/tile-cache/stats",
        "/api/v1/weather/wind-source-selftest",
        "/v1/auth/edge-sign",
    }
    promoted = {
        "/api/v1/auth/me",
        "/api/v1/automation/imagery/register-field",
        "/api/v1/automation/imagery/status",
        "/api/v1/automation/weather/cached",
        "/api/v1/automation/weather/register",
        "/api/v1/automation/weather/status",
        "/api/v1/cameras/register",
        "/api/v1/irrigation/executions/reconcile",
        "/api/v1/irrigation/mpc/plan",
        "/api/v1/irrigation/mpc/simulate",
        "/api/v1/notifications/ws",
        "/api/v1/weather/alerts/notify",
        "/v1/auth/me",
    }
    core = json.loads((ROOT / "config/endpoint_ui_coverage.json").read_text(encoding="utf-8"))
    assert promoted <= {entry["endpoint"] for entry in core["core_endpoints"]}
    assert promoted.isdisjoint(s["endpoint"] for s in source["waivers"])
    execute = "/api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute"
    assert execute not in {s["endpoint"] for s in source["waivers"]}
    operations = json.loads(
        (ROOT / "config/platform_http_operations.json").read_text(encoding="utf-8")
    )
    assert operations["review"][f"POST {execute}"]["consumer"] == "web"
    for s in source["waivers"]:
        if s.get("permanent") is True:
            assert s.get("owner"), f"إعفاء دائم بلا مالك: {s['endpoint']}"
            assert "PERMANENT 2026-11-23" in s.get("reason", ""), (
                f"إعفاء دائم بلا سبب موثَّق: {s['endpoint']}"
            )
    for w in waivers:
        assert w["owner"] in component_ids, w
        if w["endpoint"] in permanent:
            assert w["expires_on"] is None, w
        else:
            date.fromisoformat(w["expires_on"])
        assert w["tracking"], w


def _load_compiler():
    spec = importlib.util.spec_from_file_location("build_platform_catalog_u4", COMPILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def catalog_cli(tmp_path, monkeypatch):
    mod = _load_compiler()
    # Reuse the committed compiler outputs; these tests target CLI admission and
    # the real write/check/expiry branches, while the existing test runs build().
    rendered = {rel: (ROOT / rel).read_text(encoding="utf-8") for rel in mod.OUTPUTS}
    calls = []

    def counted_build():
        calls.append("build")
        return None

    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "build", counted_build)
    monkeypatch.setattr(mod, "render", lambda _bundle: rendered)

    def invoke(arguments):
        monkeypatch.setattr(sys, "argv", [str(COMPILER), *arguments])
        try:
            return mod.main()
        except SystemExit as exc:
            return exc.code

    return mod, rendered, calls, invoke


@pytest.mark.parametrize("present", [False, True], ids=["missing", "stale"])
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [(["--help"], 0), (["-h"], 0), (["--chec"], 2), (["--check", "--generate"], 2)],
    ids=["help", "short-help", "unknown-prefix", "conflicting-mode"],
)
def test_catalog_cli_information_and_invalid_args_do_not_build_or_write(
    catalog_cli, present, arguments, expected, capsys
):
    mod, rendered, calls, invoke = catalog_cli
    before = b"stale catalog output\n" if present else None
    if present:
        for rel in rendered:
            path = mod.ROOT / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(before)
    result = invoke(arguments)
    assert [
        (mod.ROOT / rel).read_bytes() if (mod.ROOT / rel).exists() else None for rel in rendered
    ] == [before] * len(rendered)
    assert calls == [], "argument admission must precede catalog input reads"
    assert result == expected
    captured = capsys.readouterr()
    assert "usage:" in (captured.out if expected == 0 else captured.err)


def test_catalog_cli_bare_generation_and_readonly_check_are_preserved(catalog_cli):
    mod, rendered, _calls, invoke = catalog_cli
    assert invoke([]) == 0
    assert all(
        (mod.ROOT / rel).read_text(encoding="utf-8") == text for rel, text in rendered.items()
    )
    assert invoke(["--check"]) == 0
    changed = mod.ROOT / "platform_catalog.generated.json"
    changed.write_bytes(b"stale catalog\n")
    assert invoke(["--check"]) == 1
    assert changed.read_bytes() == b"stale catalog\n"
    changed.unlink()
    assert invoke(["--check"]) == 1
    assert not changed.exists()


def test_catalog_cli_check_and_enforce_expiry_remain_compatible(catalog_cli, capsys):
    mod, rendered, _calls, invoke = catalog_cli
    catalog = json.loads(rendered["platform_catalog.generated.json"])
    catalog["cross_service_duplicate_method_paths"].append(
        {"method": "GET", "path": "/expired-cli-fixture", "expires_on": "2000-01-01"}
    )
    rendered["platform_catalog.generated.json"] = json.dumps(catalog)
    assert invoke([]) == 0  # Bare output stays independent of today's date.
    assert invoke(["--check"]) == 0
    before = {rel: (mod.ROOT / rel).read_bytes() for rel in rendered}
    assert invoke(["--check", "--enforce-expiry"]) == 1
    assert "expired duplicate decision: GET /expired-cli-fixture" in capsys.readouterr().out
    assert {rel: (mod.ROOT / rel).read_bytes() for rel in rendered} == before


def test_u4_permanent_waiver_survives_the_default_deadline_but_an_undated_one_does_not(
    monkeypatch,
) -> None:
    """Devin على #1589: إسقاط التاريخ وحده يُعطي الإعفاءَ default_expires_on فيفشل الكتالوج
    في 1 يناير. العلَم الصريح permanent=true وحده يُخرجه من الدورة؛ الإغفال يبقى مؤرَّخاً."""
    mod = _load_compiler()
    overrides = {
        "ui_waiver_policy": {
            "default_owner": "c",
            "default_expires_on": "2026-12-31",
            "default_tracking": "T",
        }
    }
    waivers = [{"endpoint": "/m2m", "permanent": True}, {"endpoint": "/undated"}]
    rows, failures = mod.govern_waivers(overrides, waivers, {"c"}, lambda x: x)
    assert failures == []
    assert [r["expires_on"] for r in rows] == [None, "2026-12-31"]

    class _After(mod.date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)

    monkeypatch.setattr(mod, "date", _After)
    expired = mod._expiry_failures(
        {"cross_service_duplicate_method_paths": [], "ui_waiver_governance": rows}
    )
    assert len(expired) == 1 and "/undated" in expired[0], expired


@pytest.mark.parametrize(
    "waiver",
    [
        {"endpoint": "/x", "permanent": "yes"},
        {"endpoint": "/x", "permanent": True, "expiry": "2026-12-31"},
        {"endpoint": "/x", "permanent": True, "temporary": True},
    ],
)
def test_u4_contradictory_permanent_flag_is_a_failure(waiver) -> None:
    mod = _load_compiler()
    overrides = {
        "ui_waiver_policy": {
            "default_owner": "c",
            "default_expires_on": "2026-12-31",
            "default_tracking": "T",
        }
    }
    _, failures = mod.govern_waivers(overrides, [waiver], {"c"}, lambda x: x)
    assert any("permanent" in f for f in failures), failures


def test_capabilities_governance_is_derived_not_invented() -> None:
    """U5: الحَوكمة مُشتقّة من إشارات مُكتشَفة لا مُخترَعة يدويّاً — السياق قائمة
    (لا null)، approval/idempotency قيم منطقيّة، وcurated=false يبقى (لا حكم بشريّ)."""
    caps = _catalog()["capabilities"]
    assert caps, "قدرات مشتقّة موجودة"
    for cap in caps:
        assert cap["curated"] is False
        assert isinstance(cap["approval_required"], bool)
        assert isinstance(cap["idempotency_required"], bool)
        assert isinstance(cap["required_context"], list)
        assert set(cap["required_context"]) <= {"tenant", "field", "season"}


def test_u5_context_is_discoverable_from_paths() -> None:
    """U5: كلّ قدرة بسياق field/season يجب أن يظهر مُعامِل المسار المقابل في مدخلها،
    وكلّ قدرة tenant-scoped مدخلها تحت /api (بوّابة مُصادَقة). لا سياق بلا إشارة."""
    caps = _catalog()["capabilities"]
    scoped = 0
    for cap in caps:
        ctx = set(cap["required_context"])
        entry_paths = " ".join(cap["entrypoints"])
        if "field" in ctx:
            assert "field" in entry_paths and "{" in entry_paths, cap["capability_id"]
        if "season" in ctx:
            assert "season" in entry_paths, cap["capability_id"]
        if "tenant" in ctx:
            assert "/api/" in entry_paths, cap["capability_id"]
            scoped += 1
    assert scoped == _catalog()["counts"]["capabilities_tenant_scoped"] > 0
    # idempotency لا يُدّعى إلّا على أمر مُغيِّر (لا استعلام GET)
    for cap in caps:
        if cap["idempotency_required"]:
            assert cap["kind"] in {"command", "mixed"}, cap["capability_id"]


def test_overrides_contain_only_non_discoverable_facts() -> None:
    """ملفّ overrides لا يحمل معلومات قابلة للاكتشاف الآليّ (منافذ/مسارات/جداول)."""
    text = (ROOT / "config" / "platform_catalog_overrides.yml").read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for forbidden in ("port:", "health:", "tables:", "/api/", "proxy_pass", "compose_service:"):
        assert forbidden not in body, f"معلومة قابلة للاكتشاف في overrides: {forbidden}"


def test_manifest_never_claims_live_activation() -> None:
    manifest = json.loads(
        (ROOT / "runtime_capability_manifest.generated.json").read_text(encoding="utf-8")
    )
    for comp in manifest["components"]:
        assert comp["status"]["configured"] is None
        assert comp["status"]["activated"] is None


def test_u7_ci_generates_and_gates_the_catalog() -> None:
    """U7: المُصرِّف مصدر التوليد الوحيد، وبوّابة CI تفرض إعادة التوليد + عدم الانحراف
    + انتهاء الصلاحيّة. كلّ مخرَج في OUTPUTS يُغطّى بـ--check بالبناء نفسه."""
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "build_platform_catalog.py --check --enforce-expiry" in ci
    spec = importlib.util.spec_from_file_location("platform_catalog_compiler", COMPILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # عميل الواجهة المولَّد من مخرجات المُصرِّف (U6) ⇒ تحت الانحراف نفسه.
    assert "frontend/src/lib/platformCatalog.generated.ts" in mod.OUTPUTS


def test_u8_all_catalog_outputs_are_drift_controlled_and_present() -> None:
    """U8: مصدر واحد — كلّ ملفّ ``.generated`` للكتالوج يُنتجه المُصرِّف ويوجد فعلاً؛
    لا مخرَج يفلت من قائمة OUTPUTS (التي يقيسها --check بايتاً-ببايت)."""
    spec = importlib.util.spec_from_file_location("platform_catalog_compiler", COMPILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for rel in mod.OUTPUTS:
        assert (ROOT / rel).exists(), f"catalog output missing: {rel}"
    rendered = mod.render(mod.build())
    assert set(rendered) == set(mod.OUTPUTS), (
        "render() and OUTPUTS diverged — a file could escape drift"
    )


def test_u9_static_consistency_certified_never_claims_production() -> None:
    """U9: شهادة اتّساق ساكن مُجمَّعة (صفر تعارضات/يتامى، U3/U4 خضراء، كلّ التكرارات
    مصنَّفة)؛ وproduction_certified=false دائماً — لا ادّعاء شهادة إنتاج من مُصرِّف ساكن."""
    cert = _catalog()["certification"]
    assert cert["production_certified"] is False
    assert cert["static_consistency_certified"] is True
    assert cert["checks"]["zero_ownership_conflicts"] is True
    assert cert["checks"]["zero_governing_orphans"] is True
    assert cert["checks"]["u3_passed"] is True
    assert cert["checks"]["u4_passed"] is True
    assert cert["checks"]["all_duplicates_classified"] is True
    # الشهادة صادقة فقط إذا مرّت كلّ الفحوص
    assert cert["static_consistency_certified"] == all(cert["checks"].values())


def test_compiler_importable_pure() -> None:
    spec = importlib.util.spec_from_file_location("platform_catalog_compiler", COMPILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.build)


# ── ROUTE-GOVERNANCE-SCANNER-BLIND-TO-MODEL-DUMP-01 ──────────────────────────────────────────
# idempotency_required was derived from literal tokens in the handler body only, so a handler that
# forwards ``req.model_dump()`` of a model declaring ``idempotency_key`` was catalogued as not
# requiring it — eleven decision_review.py routes on main@77f9f188. These witnesses run the real
# scan_route_governance over a router written to a temporary root.
_GOVERNANCE_ROUTER = """
from pydantic import BaseModel


class Keyed(BaseModel):
    action: str
    idempotency_key: str


class KeyedChild(Keyed):
    reason: str = ""


class Unkeyed(BaseModel):
    action: str


class OptionallyKeyed(BaseModel):
    action: str
    idempotency_key: str | None = None


class OptionalOverride(Keyed):
    idempotency_key: str | None = None


@ROUTE("/explicit")
async def explicit(req: Keyed):
    return await send({"idempotency_key": req.idempotency_key})


@ROUTE("/dumped")
async def dumped(req: Keyed):
    return await send(req.model_dump())


@ROUTE("/dumped-inherited")
async def dumped_inherited(req: KeyedChild):
    return await send(req.model_dump())


@ROUTE("/dumped-excluding")
async def dumped_excluding(req: Keyed):
    return await send(req.model_dump(exclude={"idempotency_key"}))


@ROUTE("/dumped-including-other")
async def dumped_including_other(req: Keyed):
    return await send(req.model_dump(include={"action"}))


@ROUTE("/dumped-unresolvable-exclude")
async def dumped_unresolvable_exclude(req: Keyed, dropped: set):
    return await send(req.model_dump(exclude=dropped))


@ROUTE("/lacking")
async def lacking(req: Unkeyed):
    return await send(req.model_dump())


@ROUTE("/optional-key")
async def optional_key(req: OptionallyKeyed):
    return await send(req.model_dump())


@ROUTE("/optional-override")
async def optional_override(req: OptionalOverride):
    return await send(req.model_dump())


@ROUTE("/dumped-expanded-options")
async def dumped_expanded_options(req: Keyed, options: dict):
    return await send(req.model_dump(**options))
"""


def _scan_governance(tmp_path, monkeypatch) -> dict[str, bool]:
    spec = importlib.util.spec_from_file_location("platform_catalog_compiler", COMPILER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    source = _GOVERNANCE_ROUTER.replace("@ROUTE(", "@router." + "post(")
    (tmp_path / "router.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    lines = _GOVERNANCE_ROUTER.splitlines()
    routes = []
    for i, text in enumerate(lines, start=1):
        if text.startswith("@ROUTE("):
            path = text.split('"')[1]
            fn = lines[i].split("def ")[1].split("(")[0]
            routes.append(
                {"method": "POST", "path": path, "function": fn, "file": "router.py", "line": i}
            )
    gov = mod.scan_route_governance(routes)
    return {path: g["idempotency"] for (_m, path, _f), g in gov.items()}


def test_an_explicit_idempotency_key_is_detected(tmp_path, monkeypatch) -> None:
    assert _scan_governance(tmp_path, monkeypatch)["/explicit"] is True


def test_a_model_dump_carrying_the_idempotency_key_is_detected(tmp_path, monkeypatch) -> None:
    found = _scan_governance(tmp_path, monkeypatch)
    assert found["/dumped"] is True
    assert found["/dumped-inherited"] is True  # the field declared on a same-module base model


def test_a_model_dump_excluding_the_idempotency_key_is_not_detected(tmp_path, monkeypatch) -> None:
    found = _scan_governance(tmp_path, monkeypatch)
    assert found["/dumped-excluding"] is False
    assert found["/dumped-including-other"] is False
    # an exclude the scanner cannot resolve statically claims nothing (under-measure, never over-claim)
    assert found["/dumped-unresolvable-exclude"] is False
    # nor do expanded keyword arguments, which may carry include=/exclude= (Copilot on #1145)
    assert found["/dumped-expanded-options"] is False


def test_a_model_imported_from_the_same_service_keeps_its_key_requirement(
    tmp_path, monkeypatch
) -> None:
    """Moving a request model to another module of the service must not hide its required key."""
    mod = _load_compiler()
    api = tmp_path / "services" / "svc" / "api"
    (api / "routers").mkdir(parents=True)
    (api / "models.py").write_text(
        "class Keyed(BaseModel):\n    idempotency_key: str\n\n\n"
        "class Optional(BaseModel):\n    idempotency_key: str | None = None\n",
        encoding="utf-8",
    )
    source = "from api.models import Keyed as Renamed, Optional\nfrom api.gone import Lost\n"
    routes = []
    for name in ("Renamed", "Optional", "Lost"):
        source += "\n\n@router." + f'post("/{name}")\nasync def h_{name}(req: {name}):\n'
        source += "    return await call(req.model_dump())\n"
        line = source[: source.index(f"async def h_{name}")].count("\n") + 1
        routes.append(
            {
                "method": "POST",
                "path": f"/{name}",
                "function": f"h_{name}",
                "file": "services/svc/api/routers/r.py",
                "line": line,
            }
        )
    (api / "routers" / "r.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    gov = mod.scan_route_governance(routes)
    assert {path: g["idempotency"] for (_, path, _), g in gov.items()} == {
        "/Renamed": True,
        "/Optional": False,
        "/Lost": False,
    }


def test_a_route_genuinely_lacking_the_key_is_not_detected(tmp_path, monkeypatch) -> None:
    found = _scan_governance(tmp_path, monkeypatch)
    assert found["/lacking"] is False
    # a key with a default is accepted, not required — the catalog field says "required"
    assert found["/optional-key"] is False
    # a subclass redeclaring the key with a default overrides the required base field (Copilot on #1145)
    assert found["/optional-override"] is False


# The real routes the repair re-measured, pinned by entrypoint (a capability id is a quoted dotted
# string, which the capability mapping engine reads as an event subject). Each forwards
# ``req.model_dump()`` of a model declaring a required ``idempotency_key`` and names the key nowhere
# else — ``review_decision_candidate`` included, whose scanner-appeasing
# ``{**req.model_dump(), "idempotency_key": ...}`` was removed once the scanner read the model. On the
# pre-repair scanner (main@f51e2fb4) every one of these reads ``false``.
_MODEL_DUMP_KEYED_ENTRYPOINTS = (
    "POST /api/v1/decisions/{decision_id}/review",
    "POST /api/v1/decisions/{decision_id}/execution-plan",
    "POST /api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute",
    "POST /api/v1/execution-plans/{execution_plan_id}/authorize-dispatch",
    "POST /api/v1/execution-requests/{execution_request_id}/verify-outcome",
    "POST /api/v1/learning/activation-commands/{activation_command_id}/receipt",
    "POST /api/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command",
    "POST /api/v1/learning/activation-requests",
    "POST /api/v1/learning/activation-requests/{activation_request_id}/review",
    "POST /api/v1/learning/evaluation-runs",
    "POST /api/v1/learning/promotion-decisions",
    "POST /api/v1/outcomes/{outcome_id}/learning-attribution",
    "POST /v1/execution-requests/{execution_request_id}/remote-sensing-outcome",
    "POST /v1/outcomes/{outcome_id}/remote-sensing-attribution",
)


def test_routes_forwarding_the_key_through_model_dump_are_catalogued_as_requiring_it() -> None:
    by_entrypoint = {ep: c for c in _catalog()["capabilities"] for ep in c.get("entrypoints") or []}
    missing = [ep for ep in _MODEL_DUMP_KEYED_ENTRYPOINTS if ep not in by_entrypoint]
    assert not missing, f"entrypoints vanished from the catalog: {missing}"
    understated = [
        ep
        for ep in _MODEL_DUMP_KEYED_ENTRYPOINTS
        if by_entrypoint[ep]["idempotency_required"] is not True
    ]
    assert not understated, f"idempotency_required understated again: {understated}"


def test_imported_model_cache_is_scoped_to_one_scan(tmp_path, monkeypatch):
    mod = _load_compiler()
    api = tmp_path / "services" / "svc" / "api"
    api.mkdir(parents=True)
    models = api / "models.py"
    models.write_text("class Request:\n    idempotency_key: str\n", encoding="utf-8")
    routes = []
    for name in ("alpha", "beta"):
        file = api / f"{name}.py"
        file.write_text(
            "from api.models import Request\n\n"
            f"async def {name}(request: Request):\n"
            "    return await call(request.model_dump())\n",
            encoding="utf-8",
        )
        routes.append(
            {
                "method": "POST",
                "path": f"/{name}",
                "function": name,
                "file": str(file.relative_to(tmp_path)),
                "line": 3,
            }
        )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    resolve, resolved = mod._model_fields, []
    monkeypatch.setattr(mod, "_model_fields", lambda tree: resolved.append(tree) or resolve(tree))

    def required():
        return [bool(row["idempotency"]) for row in mod.scan_route_governance(routes).values()]

    assert required() == [True, True]
    assert len(resolved) == 3  # the two route files, and the shared model once
    models.write_text("class Request:\n    idempotency_key: str = ''\n", encoding="utf-8")
    assert required() == [False, False]


def test_two_services_with_a_model_file_of_one_name_keep_their_own_models(tmp_path, monkeypatch):
    mod = _load_compiler()
    routes = []
    for service, field in (("one", "idempotency_key: str"), ("two", "idempotency_key: str = ''")):
        api = tmp_path / "services" / service / "api"
        api.mkdir(parents=True)
        (api / "models.py").write_text(f"class Request:\n    {field}\n", encoding="utf-8")
        (api / "routes.py").write_text(
            "from api.models import Request\n\n"
            "async def create(request: Request):\n"
            "    return await call(request.model_dump())\n",
            encoding="utf-8",
        )
        routes.append(
            {
                "method": "POST",
                "path": f"/{service}",
                "function": "create",
                "file": f"services/{service}/api/routes.py",
                "line": 3,
            }
        )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    found = mod.scan_route_governance(routes)
    assert [bool(row["idempotency"]) for row in found.values()] == [True, False]
