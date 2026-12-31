# مصفوفة تغطية Backend ⇄ Frontend

> تُولَّد بـ`python3 scripts/ci/endpoint_ui_coverage_gate.py --report` — لا تُحرَّر يدويّاً.
> «مغطّى» = جذع المسار (قبل أوّل معامل) يظهر حرفيّاً في frontend/src أو mobile/lib.
> التغطية النصّيّة استدلاليّة: وجود الجذع لا يعني شاشة كاملة، وغيابه لمسار داخليّ ليس نقصاً.

> للتصنيفات حسب الطريقة يُحتسب web وحده، وتبقى pending وoperations وretired خارج تغطية الواجهة.
## ملخّص حسب الجمهور

| الجمهور | المسارات | مغطّى نصّيّاً |
|---|---|---|
| admin | 19 | 14 |
| agronomist | 208 | 204 |
| farmer | 241 | 204 |
| internal | 455 | 132 |
| manager | 61 | 60 |
| owner | 3 | 3 |

العقد الملزِم (core): 503 endpoint في `config/endpoint_ui_coverage.json` — تحرسها بوّابة CI.

## استدعاءات تتحقق البوابة من طريقتها ومسارها داخل ملف العميل

تُعرض صلاحيات الدور عندما يتحقق الاختبار من مطابقتها لمصفوفة الخادم. قد تتطلب العملية منحًا إضافية للمزرعة أو للاختصاص.

| الطلب | الملف | الصلاحية | الأدوار |
|---|---|---|---|
| `GET /api/v1/auth/me` | `frontend/src/sections/SessionHealth.tsx` | — | — |
| `POST /api/v1/automation/imagery/register-field` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `GET /api/v1/automation/imagery/status` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `GET /api/v1/automation/weather/cached` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/automation/weather/register` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `GET /api/v1/automation/weather/status` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/calibration/fields/{field_id}/irrigation-raw` | `frontend/src/services/api/irrigationCalibration.ts` | CALIBRATION_RUN | owner, manager, agronomist |
| `POST /api/v1/cameras/register` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute` | `frontend/src/services/api/planActions.ts` | DECISION_EXECUTE | owner, manager |
| `POST /api/v1/execution-plans/{execution_plan_id}/authorize-dispatch` | `frontend/src/services/api/decisionOperations.ts` | DECISION_DISPATCH_AUTHORIZE | owner, manager |
| `POST /api/v1/execution-requests/{execution_request_id}/verify-outcome` | `frontend/src/services/api/decisionOperations.ts` | DECISION_EXECUTE | owner, manager |
| `GET /api/v1/fields/{field_id}/indicator-observations/{view}` | `frontend/src/services/api/indicatorObservations.ts` | — | — |
| `POST /api/v1/irrigation/executions/reconcile` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/irrigation/mpc/plan` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/irrigation/mpc/simulate` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |
| `POST /api/v1/irrigation/water-sources/{source_id}/quality-samples` | `frontend/src/services/waterQuality.ts` | IRRIGATION_MANAGE | owner, manager, agronomist |
| `POST /api/v1/learning/activation-requests` | `frontend/src/services/api/modelRelease.ts` | DECISION_MODEL_ACTIVATION_REQUEST | owner, manager |
| `POST /api/v1/learning/activation-requests/{activation_request_id}/review` | `frontend/src/services/api/modelRelease.ts` | DECISION_MODEL_ACTIVATION_APPROVE | owner |
| `GET /api/v1/learning/calibration-dataset` | `frontend/src/services/api/calibrationSummary.ts` | DECISION_LEARNING_ATTRIBUTE | owner, manager |
| `POST /api/v1/learning/evaluation-runs` | `frontend/src/services/api/modelRelease.ts` | DECISION_LEARNING_ATTRIBUTE | owner, manager |
| `GET /api/v1/learning/governed-proposals` | `frontend/src/services/api/governedLearning.ts` | DECISION_MODEL_ACTIVATION_APPROVE | owner |
| `POST /api/v1/learning/governed-proposals/{kind}/{proposal_id}/review` | `frontend/src/services/api/governedLearning.ts` | DECISION_MODEL_ACTIVATION_APPROVE | owner |
| `POST /api/v1/learning/promotion-decisions` | `frontend/src/services/api/modelRelease.ts` | DECISION_LEARNING_ATTRIBUTE | owner, manager |
| `POST /api/v1/outcomes/{outcome_id}/learning-attribution` | `frontend/src/services/api/decisionOperations.ts` | DECISION_LEARNING_ATTRIBUTE | owner, manager |
| `POST /api/v1/realtime/xiaozhi/leases` | `mobile/sahool_app/lib/features/realtime/device_lease_api.dart` | verified_user_and_field_consent | — |
| `DELETE /api/v1/realtime/xiaozhi/leases/{session_id}` | `mobile/sahool_app/lib/features/realtime/device_lease_api.dart` | lease_owner | — |
| `POST /api/v1/scenario/economics` | `frontend/src/services/api/economicScenarios.ts` | — | — |
| `POST /api/v1/weather/alerts/notify` | `frontend/src/services/api/fieldServiceTools.ts` | — | — |

## الجدول الكامل

| المسار | الجمهور | مغطّى |
|---|---|---|
| `/` | internal | — |
| `/api/agent/health` | internal | — |
| `/api/edge/{path:path}` | internal | ✅ |
| `/api/field-forms/{path:path}` | internal | ✅ |
| `/api/indicators/readyz` | internal | — |
| `/api/raster/{path:path}` | internal | ✅ |
| `/api/segmentation/{path:path}` | internal | ✅ |
| `/api/soil/{path:path}` | internal | ✅ |
| `/api/v1/admin/break-glass` | admin | — |
| `/api/v1/admin/break-glass/{grant_id}` | admin | — |
| `/api/v1/admin/break-glass/{token}/fields` | admin | — |
| `/api/v1/admin/events/dead-letter` | admin | ✅ |
| `/api/v1/admin/events/dead-letter/requeue-all` | admin | — |
| `/api/v1/admin/events/dead-letter/{outbox_id}/requeue` | admin | ✅ |
| `/api/v1/admin/outbox/dead-letter` | admin | ✅ |
| `/api/v1/admin/outbox/dead-letter/requeue` | admin | — |
| `/api/v1/admin/readiness` | admin | ✅ |
| `/api/v1/admin/security/denials` | admin | ✅ |
| `/api/v1/agricultural-proverbs` | farmer | ✅ |
| `/api/v1/agricultural-proverbs/for-date` | farmer | ✅ |
| `/api/v1/agro-zones/by-elevation` | agronomist | ✅ |
| `/api/v1/agro-zones/identify` | agronomist | ✅ |
| `/api/v1/agro-zones/identify-smart` | agronomist | ✅ |
| `/api/v1/agro-zones/list` | agronomist | ✅ |
| `/api/v1/agro-zones/profile` | agronomist | ✅ |
| `/api/v1/agro-zones/suited-crops` | agronomist | ✅ |
| `/api/v1/agro/crop-risk` | agronomist | ✅ |
| `/api/v1/agro/crop-rotation` | agronomist | ✅ |
| `/api/v1/agro/decision-playbook` | agronomist | ✅ |
| `/api/v1/agro/kc-timeseries` | agronomist | ✅ |
| `/api/v1/agro/kc-timeseries/{field_id}` | agronomist | ✅ |
| `/api/v1/agro/kc-timeseries/{field_id}/compare` | agronomist | ✅ |
| `/api/v1/agro/plant-soil-feedback` | agronomist | ✅ |
| `/api/v1/agro/plant-soil-feedback/trend` | agronomist | ✅ |
| `/api/v1/agro/season-comparison` | agronomist | ✅ |
| `/api/v1/ai/models` | internal | ✅ |
| `/api/v1/alerts` | farmer | ✅ |
| `/api/v1/alerts/{alert_id}/acknowledge` | farmer | ✅ |
| `/api/v1/analysis/yield` | agronomist | ✅ |
| `/api/v1/analytics/costs` | manager | ✅ |
| `/api/v1/analytics/costs/by-field` | manager | ✅ |
| `/api/v1/aromatic-crops/list` | farmer | ✅ |
| `/api/v1/astronomical-timing/cross-check` | farmer | ✅ |
| `/api/v1/astronomical-timing/stars` | farmer | ✅ |
| `/api/v1/auth/login` | farmer | — |
| `/api/v1/auth/logout` | farmer | ✅ |
| `/api/v1/auth/me` | farmer | ✅ |
| `/api/v1/auth/signup` | farmer | — |
| `/api/v1/automation/alerts/run` | admin | ✅ |
| `/api/v1/automation/imagery/register-field` | admin | ✅ |
| `/api/v1/automation/imagery/status` | admin | ✅ |
| `/api/v1/automation/runs` | admin | ✅ |
| `/api/v1/automation/scheduler-status` | admin | ✅ |
| `/api/v1/automation/weather/cached` | admin | ✅ |
| `/api/v1/automation/weather/register` | admin | ✅ |
| `/api/v1/automation/weather/status` | admin | ✅ |
| `/api/v1/calendars/context` | farmer | ✅ |
| `/api/v1/calendars/himyarite-months` | farmer | ✅ |
| `/api/v1/calendars/lunar-mansions` | farmer | ✅ |
| `/api/v1/calendars/regional-profiles` | farmer | ✅ |
| `/api/v1/calendars/today` | farmer | ✅ |
| `/api/v1/calibration` | agronomist | ✅ |
| `/api/v1/calibration/feedback` | agronomist | ✅ |
| `/api/v1/calibration/fields/{field_id}/irrigation-raw` | agronomist | POST web |
| `/api/v1/calibration/overrides/all` | agronomist | ✅ |
| `/api/v1/calibration/{region}` | agronomist | ✅ |
| `/api/v1/calibration/{region}/adapt-from-evidence` | agronomist | ✅ |
| `/api/v1/calibration/{region}/adapt-from-evidence/apply` | agronomist | ✅ |
| `/api/v1/calibration/{region}/audit` | agronomist | ✅ |
| `/api/v1/calibration/{region}/evidence/persisted` | agronomist | ✅ |
| `/api/v1/calibration/{region}/evidence/review` | agronomist | ✅ |
| `/api/v1/calibration/{region}/override` | agronomist | ✅ |
| `/api/v1/calibration/{region}/propose-values` | agronomist | ✅ |
| `/api/v1/calibration/{region}/resolved` | agronomist | ✅ |
| `/api/v1/cameras/register` | manager | ✅ |
| `/api/v1/cameras/snapshot-evidence` | manager | ✅ |
| `/api/v1/capabilities` | internal | — |
| `/api/v1/chemical-safety/banned` | agronomist | ✅ |
| `/api/v1/chemical-safety/check` | agronomist | ✅ |
| `/api/v1/climate-analogs/desert-crops` | agronomist | ✅ |
| `/api/v1/climate-analogs/detail` | agronomist | ✅ |
| `/api/v1/climate-analogs/list` | agronomist | ✅ |
| `/api/v1/climate-analogs/strategic-tiers` | agronomist | ✅ |
| `/api/v1/climate-analogs/strategy` | agronomist | ✅ |
| `/api/v1/coffee/guide` | agronomist | ✅ |
| `/api/v1/coffee/pests` | agronomist | ✅ |
| `/api/v1/coffee/site-suitability` | agronomist | ✅ |
| `/api/v1/coffee/varieties` | agronomist | ✅ |
| `/api/v1/commands/{command_id}` | internal | ✅ |
| `/api/v1/confidence-gate` | agronomist | ✅ |
| `/api/v1/confidence/irrigation` | agronomist | ✅ |
| `/api/v1/confidence/ndvi` | agronomist | ✅ |
| `/api/v1/consistency/freshness` | agronomist | ✅ |
| `/api/v1/consistency/irrigation` | agronomist | ✅ |
| `/api/v1/crop-cards` | agronomist | ✅ |
| `/api/v1/crop-cards/crop/{crop_id}` | agronomist | ✅ |
| `/api/v1/crop-cards/variety/{variety_id}` | agronomist | ✅ |
| `/api/v1/crop-cards/variety/{variety_id}/disease-watch` | agronomist | ✅ |
| `/api/v1/crop-cards/variety/{variety_id}/expected-harvest` | agronomist | ✅ |
| `/api/v1/crop-cards/variety/{variety_id}/salinity-suitability` | agronomist | ✅ |
| `/api/v1/crop-suitability` | agronomist | ✅ |
| `/api/v1/crop-twin/compose` | agronomist | ✅ |
| `/api/v1/crop-twin/decision` | agronomist | ✅ |
| `/api/v1/crop-twin/decision-candidate` | agronomist | POST web |
| `/api/v1/crop-twin/decision/profit-aware` | agronomist | ✅ |
| `/api/v1/crops/compare-drought-resilience` | agronomist | ✅ |
| `/api/v1/crops/drought-resilience` | agronomist | ✅ |
| `/api/v1/crops/{crop_id}/operations-calendar` | agronomist | ✅ |
| `/api/v1/cultural-calendar` | farmer | ✅ |
| `/api/v1/data-readiness` | manager | ✅ |
| `/api/v1/decision/dispatch/consume` | manager | POST retired |
| `/api/v1/decision/dispatch/decisions` | agronomist | GET web |
| `/api/v1/decision/dispatch/evaluate` | agronomist | POST web |
| `/api/v1/decision/dispatch/execute` | agronomist | POST retired |
| `/api/v1/decision/dispatch/queue` | agronomist | GET web |
| `/api/v1/decision/economics` | agronomist | ✅ |
| `/api/v1/decision/explain` | agronomist | ✅ |
| `/api/v1/decision/for-location` | agronomist | ✅ |
| `/api/v1/decision/impact` | agronomist | ✅ |
| `/api/v1/decision/learning` | agronomist | ✅ |
| `/api/v1/decision/ledger` | agronomist | GET web, POST retired |
| `/api/v1/decision/policies` | agronomist | GET web |
| `/api/v1/decision/policies/resolve` | agronomist | ✅ |
| `/api/v1/decision/record` | agronomist | ✅ |
| `/api/v1/decision/records` | agronomist | ✅ |
| `/api/v1/decision/unified` | agronomist | ✅ |
| `/api/v1/decision/{decision_id}/explain` | agronomist | ✅ |
| `/api/v1/decision/{decision_id}/lineage` | agronomist | ✅ |
| `/api/v1/decisions/review-queue` | agronomist | ✅ |
| `/api/v1/decisions/{decision_id}/agronomic-evidence` | agronomist | ✅ |
| `/api/v1/decisions/{decision_id}/execution-plan` | agronomist | POST web |
| `/api/v1/decisions/{decision_id}/review` | agronomist | ✅ |
| `/api/v1/devices` | manager | ✅ |
| `/api/v1/devices/fleet-health` | manager | GET web |
| `/api/v1/devices/twin` | manager | ✅ |
| `/api/v1/devices/{device_id}/telemetry` | manager | ✅ |
| `/api/v1/diagnose` | agronomist | ✅ |
| `/api/v1/diagnose/symptoms` | agronomist | ✅ |
| `/api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute` | manager | POST web |
| `/api/v1/districts` | farmer | ✅ |
| `/api/v1/districts/{district_id}` | farmer | ✅ |
| `/api/v1/districts/{district_id}/active-pests` | farmer | ✅ |
| `/api/v1/documents` | manager | ✅ |
| `/api/v1/documents/{doc_id}` | manager | ✅ |
| `/api/v1/drawing-features` | farmer | ✅ |
| `/api/v1/drawing-features/validate` | farmer | ✅ |
| `/api/v1/drawing-features/{feature_id}` | farmer | ✅ |
| `/api/v1/economics/break-even` | manager | ✅ |
| `/api/v1/economics/cost-categories` | manager | ✅ |
| `/api/v1/economics/feasibility` | manager | ✅ |
| `/api/v1/edge/sync` | internal | — |
| `/api/v1/equipment` | manager | ✅ |
| `/api/v1/equipment/{equipment_id}/maintenance` | manager | ✅ |
| `/api/v1/erp/reconciliations` | internal | — |
| `/api/v1/escalation/assess` | agronomist | ✅ |
| `/api/v1/events/{entity_type}/{entity_id}` | internal | ✅ |
| `/api/v1/evidence-graph/analytics` | agronomist | ✅ |
| `/api/v1/evidence/corroborate` | agronomist | ✅ |
| `/api/v1/evidence/map` | agronomist | ✅ |
| `/api/v1/execution-plans/{execution_plan_id}/authorize-dispatch` | manager | POST web |
| `/api/v1/execution-requests/{execution_request_id}/verify-outcome` | manager | POST web |
| `/api/v1/execution/feedback` | manager | ✅ |
| `/api/v1/failures/check` | manager | ✅ |
| `/api/v1/farm-book/balances` | farmer | ✅ |
| `/api/v1/farm-book/entries` | farmer | ✅ |
| `/api/v1/farm-book/export` | farmer | ✅ |
| `/api/v1/farm-book/monthly` | farmer | ✅ |
| `/api/v1/farm-book/parties` | farmer | ✅ |
| `/api/v1/farm-ledger/autowrite-preview` | manager | ✅ |
| `/api/v1/farm-ledger/budgets` | manager | ✅ |
| `/api/v1/farm-ledger/budgets/{season_id}` | manager | ✅ |
| `/api/v1/farm-ledger/economic-state/{season_id}` | manager | ✅ |
| `/api/v1/farm-ledger/erp-projection/{season_id}` | manager | ✅ |
| `/api/v1/farm-ledger/inventory-projection/{season_id}` | manager | ✅ |
| `/api/v1/farm-ledger/operations` | manager | ✅ |
| `/api/v1/farm-ledger/profitability/{season_id}` | manager | ✅ |
| `/api/v1/farm-ledger/revenues` | manager | ✅ |
| `/api/v1/farm-ledger/summary` | manager | ✅ |
| `/api/v1/farm-ledger/variance/{season_id}` | manager | ✅ |
| `/api/v1/farms` | farmer | ✅ |
| `/api/v1/farms/{farm_id}/fields` | farmer | ✅ |
| `/api/v1/farms/{farm_id}/priority-queue` | farmer | ✅ |
| `/api/v1/features` | farmer | ✅ |
| `/api/v1/field-intelligence/analyze` | agronomist | ✅ |
| `/api/v1/field-intelligence/analyze/jobs/{job_id}` | agronomist | ✅ |
| `/api/v1/field-intelligence/analyze/jobs/{job_id}/cancel` | agronomist | ✅ |
| `/api/v1/field-portfolio/allocate` | farmer | ✅ |
| `/api/v1/field-portfolio/optimize` | farmer | ✅ |
| `/api/v1/field/operational-state` | farmer | ✅ |
| `/api/v1/field/{field_id}/lineage` | farmer | ✅ |
| `/api/v1/fields` | farmer | ✅ |
| `/api/v1/fields/boundary-graph/rebuild` | farmer | ✅ |
| `/api/v1/fields/import` | farmer | ✅ |
| `/api/v1/fields/merge` | farmer | ✅ |
| `/api/v1/fields/split` | farmer | ✅ |
| `/api/v1/fields/validate-geometry` | farmer | ✅ |
| `/api/v1/fields/{field_id}` | farmer | ✅ |
| `/api/v1/fields/{field_id}/activities` | farmer | ✅ |
| `/api/v1/fields/{field_id}/agronomic-replay` | farmer | ✅ |
| `/api/v1/fields/{field_id}/ai-context-pack` | farmer | ✅ |
| `/api/v1/fields/{field_id}/alerts/derived` | farmer | ✅ |
| `/api/v1/fields/{field_id}/alerts/evaluate` | farmer | ✅ |
| `/api/v1/fields/{field_id}/available-dates` | farmer | ✅ |
| `/api/v1/fields/{field_id}/boundary-graph` | farmer | ✅ |
| `/api/v1/fields/{field_id}/boundary/clean` | farmer | ✅ |
| `/api/v1/fields/{field_id}/boundary/review` | farmer | ✅ |
| `/api/v1/fields/{field_id}/boundary/score` | farmer | ✅ |
| `/api/v1/fields/{field_id}/daily-ai-brief` | farmer | ✅ |
| `/api/v1/fields/{field_id}/data-completeness` | farmer | ✅ |
| `/api/v1/fields/{field_id}/decision-confidence` | farmer | ✅ |
| `/api/v1/fields/{field_id}/drawing-features` | farmer | ✅ |
| `/api/v1/fields/{field_id}/etc-dual` | farmer | ✅ |
| `/api/v1/fields/{field_id}/evidence-graph/latest` | internal | ✅ |
| `/api/v1/fields/{field_id}/evidence-graph/nodes` | internal | ✅ |
| `/api/v1/fields/{field_id}/evidence-graph/timeline` | internal | ✅ |
| `/api/v1/fields/{field_id}/geometry/history` | farmer | ✅ |
| `/api/v1/fields/{field_id}/geometry/revert/{revision}` | farmer | ✅ |
| `/api/v1/fields/{field_id}/growth-narrative` | farmer | ✅ |
| `/api/v1/fields/{field_id}/history` | farmer | ✅ |
| `/api/v1/fields/{field_id}/imagery/backfill` | farmer | ✅ |
| `/api/v1/fields/{field_id}/imagery/backfill/{run_id}` | farmer | ✅ |
| `/api/v1/fields/{field_id}/imagery/process-date` | farmer | ✅ |
| `/api/v1/fields/{field_id}/imagery/refresh` | farmer | ✅ |
| `/api/v1/fields/{field_id}/imagery/timeline` | farmer | ✅ |
| `/api/v1/fields/{field_id}/indicator-observations/{view}` | farmer | GET web |
| `/api/v1/fields/{field_id}/input-traceability` | farmer | ✅ |
| `/api/v1/fields/{field_id}/irrigation-recommendation` | farmer | ✅ |
| `/api/v1/fields/{field_id}/irrigation/mpc/hourly-recommendation` | farmer | ✅ |
| `/api/v1/fields/{field_id}/irrigation/mpc/recommendation` | farmer | ✅ |
| `/api/v1/fields/{field_id}/lab-context` | farmer | ✅ |
| `/api/v1/fields/{field_id}/ndvi-analysis` | farmer | ✅ |
| `/api/v1/fields/{field_id}/phenology` | farmer | ✅ |
| `/api/v1/fields/{field_id}/pins` | farmer | ✅ |
| `/api/v1/fields/{field_id}/prescriptions` | farmer | ✅ |
| `/api/v1/fields/{field_id}/prescriptions/nitrogen` | farmer | ✅ |
| `/api/v1/fields/{field_id}/prescriptions/{prescription_id}/export` | farmer | ✅ |
| `/api/v1/fields/{field_id}/priority-queue` | farmer | ✅ |
| `/api/v1/fields/{field_id}/productivity-zones` | farmer | ✅ |
| `/api/v1/fields/{field_id}/readiness` | farmer | ✅ |
| `/api/v1/fields/{field_id}/recommendations` | farmer | ✅ |
| `/api/v1/fields/{field_id}/rotations` | farmer | ✅ |
| `/api/v1/fields/{field_id}/season-workspace` | farmer | ✅ |
| `/api/v1/fields/{field_id}/seasons` | farmer | ✅ |
| `/api/v1/fields/{field_id}/seasons/{season_id}` | farmer | ✅ |
| `/api/v1/fields/{field_id}/seasons/{season_id}/harvest-reconciliation` | farmer | ✅ |
| `/api/v1/fields/{field_id}/seasons/{season_id}/state` | farmer | ✅ |
| `/api/v1/fields/{field_id}/soil-lab-tests` | farmer | ✅ |
| `/api/v1/fields/{field_id}/soil-lab-tests/{test_id}` | farmer | ✅ |
| `/api/v1/fields/{field_id}/soil-moisture` | farmer | ✅ |
| `/api/v1/fields/{field_id}/stage-actions` | farmer | ✅ |
| `/api/v1/fields/{field_id}/state` | farmer | ✅ |
| `/api/v1/fields/{field_id}/state/full` | farmer | ✅ |
| `/api/v1/fields/{field_id}/sustainability` | farmer | ✅ |
| `/api/v1/fields/{field_id}/terrain` | farmer | ✅ |
| `/api/v1/fields/{field_id}/timeline` | farmer | ✅ |
| `/api/v1/fields/{field_id}/trueup` | farmer | ✅ |
| `/api/v1/fields/{field_id}/twin` | farmer | ✅ |
| `/api/v1/fields/{field_id}/unified-timeline` | farmer | ✅ |
| `/api/v1/fields/{field_id}/walk-plan` | farmer | ✅ |
| `/api/v1/fields/{field_id}/walk-plan/pdf` | farmer | ✅ |
| `/api/v1/fields/{field_id}/water-efficiency` | farmer | ✅ |
| `/api/v1/fields/{field_id}/water-ledger` | farmer | ✅ |
| `/api/v1/fields/{field_id}/water-stress-spectral` | farmer | ✅ |
| `/api/v1/fields/{field_id}/water-twin` | farmer | ✅ |
| `/api/v1/fields/{field_id}/weather/crop-stress` | farmer | ✅ |
| `/api/v1/fields/{field_id}/weather/disease-risk` | farmer | ✅ |
| `/api/v1/fields/{field_id}/weather/irrigation-advice` | farmer | ✅ |
| `/api/v1/fields/{field_id}/weather/operation-windows` | farmer | ✅ |
| `/api/v1/fields/{field_id}/weather/thermal-stress` | farmer | ✅ |
| `/api/v1/fields/{field_id}/wind/drift-risk` | farmer | ✅ |
| `/api/v1/fields/{field_id}/wind/prevailing` | farmer | ✅ |
| `/api/v1/fields/{field_id}/workspace` | farmer | ✅ |
| `/api/v1/fields/{field_id}/yield-estimate` | farmer | ✅ |
| `/api/v1/fields/{field_id}/yield-interval` | farmer | ✅ |
| `/api/v1/fields/{field_id}/yield-map-records` | farmer | ✅ |
| `/api/v1/fields/{field_id}/yield-maps/ingestions` | farmer | ✅ |
| `/api/v1/fields/{field_id}/zone-sampling-plan` | farmer | ✅ |
| `/api/v1/fields/{field_id}/zones` | farmer | ✅ |
| `/api/v1/fodder-alternatives/list` | farmer | ✅ |
| `/api/v1/gdd/track` | agronomist | ✅ |
| `/api/v1/geo-locate/field` | farmer | ✅ |
| `/api/v1/geo-locate/recommend` | farmer | ✅ |
| `/api/v1/geo/reverse` | farmer | ✅ |
| `/api/v1/gis/buffer` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/ai-boundary/plan` | agronomist | POST web |
| `/api/v1/gis/cloud-native/cog-registry` | agronomist | POST web |
| `/api/v1/gis/cloud-native/editing-sessions` | agronomist | POST web |
| `/api/v1/gis/cloud-native/editing-sessions/undo-redo` | agronomist | POST web |
| `/api/v1/gis/cloud-native/geoparquet/export` | agronomist | POST web |
| `/api/v1/gis/cloud-native/locks` | agronomist | POST web |
| `/api/v1/gis/cloud-native/locks/{field_id}` | agronomist | DELETE web |
| `/api/v1/gis/cloud-native/management-zones/summary` | agronomist | POST web |
| `/api/v1/gis/cloud-native/mosaicjson` | agronomist | GET web |
| `/api/v1/gis/cloud-native/ogc` | agronomist | GET web |
| `/api/v1/gis/cloud-native/ogc/collections` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/ogc/collections/fields/items` | agronomist | GET web |
| `/api/v1/gis/cloud-native/ogc/conformance` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/phase6/boundaries/extract` | agronomist | POST web |
| `/api/v1/gis/cloud-native/phase6/digital-twin/snapshot` | agronomist | POST web |
| `/api/v1/gis/cloud-native/phase6/management-zones/generate` | agronomist | POST web |
| `/api/v1/gis/cloud-native/phase6/prescriptions/generate` | agronomist | POST web |
| `/api/v1/gis/cloud-native/phase6/profitability-map` | agronomist | POST web |
| `/api/v1/gis/cloud-native/phase6/yield-stability` | agronomist | POST web |
| `/api/v1/gis/cloud-native/rasters/{raster_id}/tilejson.json` | agronomist | GET web |
| `/api/v1/gis/cloud-native/rasters/{raster_id}/tiles/{z}/{x}/{y}.png` | agronomist | GET web |
| `/api/v1/gis/cloud-native/scene-processing-plan` | agronomist | GET web |
| `/api/v1/gis/cloud-native/scene-ranking` | agronomist | GET web |
| `/api/v1/gis/cloud-native/stac` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/stac/collections` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/stac/collections/{collection_id}` | agronomist | GET web |
| `/api/v1/gis/cloud-native/stac/conformance` | agronomist | GET web |
| `/api/v1/gis/cloud-native/stac/queryables` | agronomist | GET web |
| `/api/v1/gis/cloud-native/stac/search` | agronomist | ✅ |
| `/api/v1/gis/cloud-native/tile-cache-plan` | agronomist | ✅ |
| `/api/v1/gis/split` | agronomist | ✅ |
| `/api/v1/gis/union` | agronomist | ✅ |
| `/api/v1/gis/validate` | agronomist | ✅ |
| `/api/v1/harvest-lots` | manager | ✅ |
| `/api/v1/harvest-lots/{harvest_lot_id}/custody-events` | manager | ✅ |
| `/api/v1/harvest-lots/{harvest_lot_id}/traceability` | manager | ✅ |
| `/api/v1/high-value-crops/detail` | farmer | ✅ |
| `/api/v1/high-value-crops/list` | farmer | ✅ |
| `/api/v1/indicators/catalog` | agronomist | ✅ |
| `/api/v1/indicators/dashboard` | agronomist | ✅ |
| `/api/v1/indicators/map-layers` | agronomist | ✅ |
| `/api/v1/indices/coverage-report` | agronomist | ✅ |
| `/api/v1/introduction/candidates` | farmer | ✅ |
| `/api/v1/introduction/card` | farmer | ✅ |
| `/api/v1/introduction/field-fit` | farmer | ✅ |
| `/api/v1/inventory/expiring` | manager | ✅ |
| `/api/v1/inventory/items` | manager | ✅ |
| `/api/v1/inventory/items/{item_id}/batches` | manager | ✅ |
| `/api/v1/ipm/crop-pests` | agronomist | ✅ |
| `/api/v1/ipm/pests` | agronomist | ✅ |
| `/api/v1/ipm/plan` | agronomist | ✅ |
| `/api/v1/irrigation-method` | farmer | ✅ |
| `/api/v1/irrigation-method/gross` | farmer | ✅ |
| `/api/v1/irrigation-method/{method}` | farmer | ✅ |
| `/api/v1/irrigation-plan` | farmer | ✅ |
| `/api/v1/irrigation-recommendation` | farmer | ✅ |
| `/api/v1/irrigation/engineering/calculate` | farmer | POST web |
| `/api/v1/irrigation/engineering/commissioning/authorize` | farmer | POST web |
| `/api/v1/irrigation/engineering/commissioning/certificates` | farmer | POST web |
| `/api/v1/irrigation/engineering/commissioning/systems/{system_id}/current` | farmer | GET web |
| `/api/v1/irrigation/engineering/interactive-calculate` | farmer | POST web |
| `/api/v1/irrigation/engineering/manual-executions` | farmer | GET web, POST web |
| `/api/v1/irrigation/engineering/manual-executions/{execution_id}/confirm` | farmer | POST web |
| `/api/v1/irrigation/engineering/manual-executions/{execution_id}/reconcile` | farmer | POST web |
| `/api/v1/irrigation/engineering/manual-executions/{execution_id}/transition` | farmer | POST web |
| `/api/v1/irrigation/engineering/manual-executions/{execution_id}/verify` | farmer | POST web |
| `/api/v1/irrigation/engineering/network-calculate` | farmer | POST web |
| `/api/v1/irrigation/engineering/projects/{project_id}/capability-graph` | farmer | POST web |
| `/api/v1/irrigation/executions/reconcile` | farmer | ✅ |
| `/api/v1/irrigation/moisture-decision` | farmer | ✅ |
| `/api/v1/irrigation/mpc/capabilities` | farmer | ✅ |
| `/api/v1/irrigation/mpc/plan` | farmer | ✅ |
| `/api/v1/irrigation/mpc/simulate` | farmer | ✅ |
| `/api/v1/irrigation/network/feasibility` | farmer | ✅ |
| `/api/v1/irrigation/schedules` | farmer | ✅ |
| `/api/v1/irrigation/schedules/{schedule_id}` | farmer | ✅ |
| `/api/v1/irrigation/soil-types` | farmer | ✅ |
| `/api/v1/irrigation/valves` | farmer | ✅ |
| `/api/v1/irrigation/valves/{valve_id}/state` | farmer | ✅ |
| `/api/v1/irrigation/water-analysis` | farmer | ✅ |
| `/api/v1/irrigation/water-sources/{source_id}/quality-samples` | agronomist | POST web |
| `/api/v1/lab/samples` | agronomist | ✅ |
| `/api/v1/lab/samples/{sample_id}/transition` | agronomist | ✅ |
| `/api/v1/lab/soil-results` | agronomist | ✅ |
| `/api/v1/lab/water-results` | agronomist | ✅ |
| `/api/v1/learning/activation-commands/{activation_command_id}/claim` | agronomist | — |
| `/api/v1/learning/activation-commands/{activation_command_id}/receipt` | agronomist | — |
| `/api/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command` | agronomist | — |
| `/api/v1/learning/activation-requests` | manager | POST web |
| `/api/v1/learning/activation-requests/{activation_request_id}/review` | owner | POST web |
| `/api/v1/learning/activation-status` | agronomist | ✅ |
| `/api/v1/learning/calibration-dataset` | manager | GET web |
| `/api/v1/learning/evaluation-runs` | manager | POST web |
| `/api/v1/learning/external-prior-blend` | agronomist | ✅ |
| `/api/v1/learning/governed-proposals` | owner | GET web |
| `/api/v1/learning/governed-proposals/{kind}/{proposal_id}/review` | owner | POST web |
| `/api/v1/learning/prediction-calibration` | agronomist | ✅ |
| `/api/v1/learning/promotion-decisions` | manager | POST web |
| `/api/v1/learning/summary` | agronomist | ✅ |
| `/api/v1/lifecycle/validate-transition` | internal | — |
| `/api/v1/lineage/link` | agronomist | ✅ |
| `/api/v1/lineage/{entity_type}/{entity_id}` | agronomist | ✅ |
| `/api/v1/lineage/{lineage_id}` | agronomist | ✅ |
| `/api/v1/market/crop-classification-readiness` | manager | ✅ |
| `/api/v1/market/crop-gap` | manager | ✅ |
| `/api/v1/master-data` | manager | ✅ |
| `/api/v1/me` | farmer | ✅ |
| `/api/v1/niche-crops/detail` | farmer | ✅ |
| `/api/v1/niche-crops/list` | farmer | ✅ |
| `/api/v1/nl-gis/query` | agronomist | ✅ |
| `/api/v1/nl-sql` | agronomist | ✅ |
| `/api/v1/notifications/delivery` | farmer | — |
| `/api/v1/notifications/preferences` | farmer | ✅ |
| `/api/v1/notifications/ws` | farmer | ✅ |
| `/api/v1/nutrients/4r-plan` | agronomist | ✅ |
| `/api/v1/observations` | agronomist | ✅ |
| `/api/v1/onboarding/questionnaire` | farmer | ✅ |
| `/api/v1/onboarding/responses` | farmer | ✅ |
| `/api/v1/operations/summary` | manager | ✅ |
| `/api/v1/orchard/economics` | farmer | ✅ |
| `/api/v1/orchard/plan` | farmer | ✅ |
| `/api/v1/outcome/measure` | agronomist | POST web |
| `/api/v1/outcome/record` | agronomist | ✅ |
| `/api/v1/outcomes/{outcome_id}/learning-attribution` | manager | POST web |
| `/api/v1/pest-escalation/run` | agronomist | ✅ |
| `/api/v1/planting/check` | agronomist | ✅ |
| `/api/v1/planting/crops` | agronomist | ✅ |
| `/api/v1/planting/window` | agronomist | ✅ |
| `/api/v1/policy-learning/threshold-suggestions` | agronomist | ✅ |
| `/api/v1/portfolio/command` | farmer | ✅ |
| `/api/v1/postharvest/best-practices` | agronomist | ✅ |
| `/api/v1/postharvest/moisture-check` | agronomist | ✅ |
| `/api/v1/postharvest/pests` | agronomist | ✅ |
| `/api/v1/practices/guide` | agronomist | ✅ |
| `/api/v1/practices/list` | agronomist | ✅ |
| `/api/v1/propagation/crop` | agronomist | ✅ |
| `/api/v1/propagation/method-guide` | agronomist | ✅ |
| `/api/v1/propagation/methods` | agronomist | ✅ |
| `/api/v1/propagation/rootstock` | agronomist | ✅ |
| `/api/v1/queue/status` | admin | ✅ |
| `/api/v1/rbac/permission-matrix` | manager | ✅ |
| `/api/v1/rbac/preview-role-change` | manager | ✅ |
| `/api/v1/rbac/who-can` | manager | ✅ |
| `/api/v1/realtime/device-provisioning` | farmer | ✅ |
| `/api/v1/realtime/hooks/livekit` | internal | — |
| `/api/v1/realtime/internal/jobs/{session_id}` | internal | — |
| `/api/v1/realtime/sessions` | farmer | ✅ |
| `/api/v1/realtime/sessions/{session_id}` | farmer | ✅ |
| `/api/v1/realtime/xiaozhi/leases` | farmer | ✅ |
| `/api/v1/realtime/xiaozhi/leases/{session_id}` | farmer | ✅ |
| `/api/v1/recommendations` | farmer | ✅ |
| `/api/v1/recommendations/candidates` | farmer | ✅ |
| `/api/v1/recommendations/capacity-profiles` | farmer | ✅ |
| `/api/v1/recommendations/economic-adaptation` | farmer | ✅ |
| `/api/v1/recommendations/engines` | farmer | ✅ |
| `/api/v1/recommendations/for-field` | farmer | ✅ |
| `/api/v1/recommendations/outcomes` | farmer | ✅ |
| `/api/v1/recommendations/{rec_id}` | farmer | ✅ |
| `/api/v1/regional-calendar` | farmer | ✅ |
| `/api/v1/regional/bulletin` | internal | — |
| `/api/v1/registry/cost-profiles` | internal | — |
| `/api/v1/registry/events` | internal | — |
| `/api/v1/registry/indices` | internal | — |
| `/api/v1/registry/workflows` | internal | — |
| `/api/v1/replay/reconstruct` | agronomist | ✅ |
| `/api/v1/reports/build` | manager | ✅ |
| `/api/v1/reports/farm-summary` | manager | ✅ |
| `/api/v1/reports/field/{field_id}/summary` | manager | ✅ |
| `/api/v1/reports/operation` | manager | ✅ |
| `/api/v1/reports/season/{season_id}/summary` | manager | ✅ |
| `/api/v1/rotation/evaluate` | agronomist | ✅ |
| `/api/v1/rotation/principles` | agronomist | ✅ |
| `/api/v1/rotation/suggest` | agronomist | ✅ |
| `/api/v1/salinity/assess` | agronomist | ✅ |
| `/api/v1/sampling/strategy` | agronomist | ✅ |
| `/api/v1/scenario/economics` | agronomist | POST web |
| `/api/v1/scenario/planting-date` | agronomist | ✅ |
| `/api/v1/scenario/rainfall` | agronomist | ✅ |
| `/api/v1/scenario/temperature` | agronomist | ✅ |
| `/api/v1/scenario/water-twin` | agronomist | ✅ |
| `/api/v1/scouting/pins` | agronomist | ✅ |
| `/api/v1/scouting/taxonomy` | agronomist | ✅ |
| `/api/v1/seasonal-risk/calendar` | agronomist | ✅ |
| `/api/v1/seasonal-risk/chill-hours` | agronomist | ✅ |
| `/api/v1/seasonal-risk/stage-check` | agronomist | ✅ |
| `/api/v1/seasons/{season_id}/simulate` | farmer | ✅ |
| `/api/v1/seed/criteria` | agronomist | ✅ |
| `/api/v1/seed/evaluate-source` | agronomist | ✅ |
| `/api/v1/seed/germination-rate` | agronomist | ✅ |
| `/api/v1/seed/sowing-depth` | agronomist | ✅ |
| `/api/v1/seed/storage-check` | agronomist | ✅ |
| `/api/v1/settings` | manager | GET web |
| `/api/v1/sharing/keys` | manager | ✅ |
| `/api/v1/sharing/keys/{key_id}/revoke` | manager | ✅ |
| `/api/v1/simulate/what-if` | agronomist | ✅ |
| `/api/v1/soil-sampling/depth` | agronomist | ✅ |
| `/api/v1/soil-sampling/protocol` | agronomist | ✅ |
| `/api/v1/soil-sampling/subsamples` | agronomist | ✅ |
| `/api/v1/sync` | internal | ✅ |
| `/api/v1/sync/manifest` | internal | ✅ |
| `/api/v1/sync/status` | internal | ✅ |
| `/api/v1/tasks` | farmer | ✅ |
| `/api/v1/tasks/{task_id}` | farmer | ✅ |
| `/api/v1/temporal/check` | agronomist | ✅ |
| `/api/v1/temporal/coherence` | agronomist | ✅ |
| `/api/v1/tenant/config` | manager | ✅ |
| `/api/v1/trials/analyze` | agronomist | ✅ |
| `/api/v1/varieties/food-grains` | agronomist | ✅ |
| `/api/v1/varieties/food-grains/{variety_id}` | agronomist | ✅ |
| `/api/v1/water-balance` | agronomist | ✅ |
| `/api/v1/water-harvesting/method-guide` | agronomist | ✅ |
| `/api/v1/water-harvesting/methods` | agronomist | ✅ |
| `/api/v1/water-harvesting/potential` | agronomist | ✅ |
| `/api/v1/water-harvesting/upstream-flood` | agronomist | ✅ |
| `/api/v1/water-sensitivity/calendar` | agronomist | ✅ |
| `/api/v1/water-sensitivity/crops` | agronomist | ✅ |
| `/api/v1/water-sensitivity/integrated-advice` | agronomist | ✅ |
| `/api/v1/water-sensitivity/stress-risk` | agronomist | ✅ |
| `/api/v1/water-sensitivity/wheat-calendar` | agronomist | ✅ |
| `/api/v1/weather-analytics/analyze` | farmer | ✅ |
| `/api/v1/weather-analytics/planting-guide` | farmer | ✅ |
| `/api/v1/weather/action-recommendation` | farmer | ✅ |
| `/api/v1/weather/alerts` | farmer | ✅ |
| `/api/v1/weather/alerts/notify` | farmer | ✅ |
| `/api/v1/weather/current` | farmer | ✅ |
| `/api/v1/weather/env-doctor` | farmer | — |
| `/api/v1/weather/field-weather-summary` | farmer | ✅ |
| `/api/v1/weather/forecast` | farmer | ✅ |
| `/api/v1/weather/health` | farmer | GET operations |
| `/api/v1/weather/historical` | farmer | ✅ |
| `/api/v1/weather/history/coverage` | internal | — |
| `/api/v1/weather/history/records` | internal | — |
| `/api/v1/weather/layers` | farmer | ✅ |
| `/api/v1/weather/metrics.prom` | farmer | GET operations |
| `/api/v1/weather/observability` | farmer | — |
| `/api/v1/weather/operation-plan` | farmer | ✅ |
| `/api/v1/weather/operation-tile-data/{z}/{x}/{y}` | farmer | ✅ |
| `/api/v1/weather/operation-window` | farmer | ✅ |
| `/api/v1/weather/probe` | farmer | ✅ |
| `/api/v1/weather/rate-limit/backend` | farmer | — |
| `/api/v1/weather/readyz` | farmer | GET operations |
| `/api/v1/weather/recommendations/from-operation-plan` | farmer | ✅ |
| `/api/v1/weather/runtime-contract` | farmer | — |
| `/api/v1/weather/runtime-smoke-plan` | farmer | — |
| `/api/v1/weather/self-test` | farmer | — |
| `/api/v1/weather/tasks/from-operation-plan` | farmer | ✅ |
| `/api/v1/weather/tile-cache/backend` | farmer | — |
| `/api/v1/weather/tile-cache/prune` | farmer | — |
| `/api/v1/weather/tile-cache/stats` | farmer | — |
| `/api/v1/weather/tile-data/{z}/{x}/{y}` | farmer | ✅ |
| `/api/v1/weather/tile-series/{z}/{x}/{y}` | farmer | ✅ |
| `/api/v1/weather/wind-source-selftest` | farmer | — |
| `/api/v1/wofost/adaptation-guidance` | agronomist | ✅ |
| `/api/v1/wofost/crop-types` | agronomist | ✅ |
| `/api/v1/work-orders/from-recommendation` | manager | ✅ |
| `/api/vegetation/readyz` | internal | — |
| `/api/vegetation/v1/all_fields` | internal | — |
| `/api/vegetation/v1/analyze` | internal | ✅ |
| `/api/weather/readyz` | internal | — |
| `/capabilities` | internal | ✅ |
| `/contract` | internal | ✅ |
| `/events` | internal | — |
| `/events/ack` | internal | — |
| `/farm-book/entries/{entry_id}/task` | internal | ✅ |
| `/farms/{farm_id}/assets` | internal | — |
| `/farms/{farm_id}/assets/{asset_id}` | internal | — |
| `/farms/{farm_id}/assets/{asset_id}/as-built` | internal | — |
| `/farms/{farm_id}/assets/{asset_id}/revisions` | internal | — |
| `/fields/{field_id}/corrective-findings` | internal | — |
| `/fields/{field_id}/corrective-findings/{finding_id}` | internal | — |
| `/fields/{field_id}/corrective-findings/{finding_id}/actions` | internal | — |
| `/fields/{field_id}/inspection-assignees` | internal | — |
| `/fields/{field_id}/pins/{pin_id}/inspection-task` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/handoff` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/handoff/accept` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/handoff/finding` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/handoff/reassign` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/verification-context` | internal | — |
| `/fields/{field_id}/tasks/{task_id}/verification-links` | internal | — |
| `/fields/{field_id}/verification-assessments/{assessment_id}` | internal | — |
| `/fields/{field_id}/verification-deliveries/{delivery_id}` | internal | — |
| `/fields/{field_id}/verification-deliveries/{delivery_id}/deliver` | internal | — |
| `/fields/{field_id}/verification-links/{link_id}/assessments` | internal | — |
| `/graphql` | internal | — |
| `/healthz/ai-provider` | internal | — |
| `/healthz/deps` | internal | — |
| `/internal/anomalies/{anomaly_ref:path}/verification-context` | internal | — |
| `/internal/anomalies/{anomaly_ref:path}/verification-results` | internal | — |
| `/internal/events/ai-advice` | internal | — |
| `/internal/field-forms/assignments` | internal | — |
| `/internal/field-forms/definitions` | internal | — |
| `/internal/field-forms/definitions/{code}/versions` | internal | — |
| `/internal/field-forms/download` | internal | — |
| `/internal/field-forms/submissions` | internal | — |
| `/internal/field-forms/versions/{version_id}/publish` | internal | — |
| `/internal/field-forms/versions/{version_id}/retire` | internal | — |
| `/internal/fields` | internal | — |
| `/internal/fields/{field_id}` | internal | — |
| `/internal/fields/{field_id}/state` | internal | — |
| `/internal/ingest/submissions/kobo` | internal | — |
| `/internal/ingest/submissions/odk` | internal | — |
| `/internal/market/sales-listings` | internal | — |
| `/internal/notifications/delivery/attempts` | internal | — |
| `/internal/scouting-drafts/approval-claims` | internal | — |
| `/internal/scouting-drafts/approval-requests` | internal | — |
| `/internal/scouting-media/admin/credential-events` | internal | — |
| `/internal/scouting-media/admin/fields/{field_id}/grants` | internal | — |
| `/internal/scouting-media/admin/fields/{field_id}/grants/{grant_id}/revoke` | internal | — |
| `/internal/scouting-media/admin/fields/{field_id}/pins/{pin_id}/retention-events` | internal | — |
| `/internal/scouting-media/admin/retention-policy-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/context` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/detection-link-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/human-review-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/lab-link-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/retention` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/season-link-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/tissue-samples` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/tissue-samples/{sample_id}/custody-events` | internal | — |
| `/internal/scouting-media/fields/{field_id}/pins/{pin_id}/photo/treatment-review-events` | internal | — |
| `/internal/scouting/external-observations` | internal | — |
| `/internal/seasons` | internal | — |
| `/internal/seasons/{season_id}` | internal | — |
| `/internal/seasons/{season_id}/accept` | internal | — |
| `/internal/seasons/{season_id}/costs` | internal | — |
| `/internal/seasons/{season_id}/detail` | internal | — |
| `/internal/seasons/{season_id}/events` | internal | — |
| `/internal/seasons/{season_id}/harvest` | internal | — |
| `/internal/seasons/{season_id}/logbook` | internal | — |
| `/internal/v1/ndvi/current-batch` | internal | — |
| `/internal/v1/observation-outbox` | internal | — |
| `/internal/v1/observation-outbox/acknowledgements` | internal | — |
| `/internal/v1/observation-outbox/requeue` | internal | — |
| `/requests` | internal | — |
| `/scouting` | internal | ✅ |
| `/tasks` | internal | — |
| `/tasks/{task_id}` | internal | — |
| `/tasks/{task_id}/cost-trace` | internal | — |
| `/v1/activation/evidence-receipts` | internal | — |
| `/v1/activation/evidence-receipts/{evidence_id}/revoke` | internal | — |
| `/v1/activation/irr_f01_reservation` | internal | — |
| `/v1/activation/irr_f01_reservation/begin` | internal | — |
| `/v1/activation/irr_f01_reservation/complete` | internal | — |
| `/v1/activation/irr_f01_reservation/enforce` | internal | — |
| `/v1/activation/irr_f01_reservation/probe` | internal | — |
| `/v1/activation/irr_f01_reservation/reset` | internal | — |
| `/v1/activation/irr_f01_reservation/revoke` | internal | — |
| `/v1/activation/satellite_cdse` | internal | — |
| `/v1/activation/satellite_cdse/begin` | internal | — |
| `/v1/activation/satellite_cdse/complete` | internal | — |
| `/v1/activation/satellite_cdse/probe` | internal | — |
| `/v1/activation/satellite_cdse/reset` | internal | — |
| `/v1/activation/satellite_cdse/revoke` | internal | — |
| `/v1/activation/satellite_cdse/source` | internal | — |
| `/v1/agent/actuator-audit` | internal | — |
| `/v1/agent/journal/{invocation_id}` | internal | — |
| `/v1/agent/optimize` | internal | — |
| `/v1/agent/query` | internal | — |
| `/v1/agent/tools` | internal | — |
| `/v1/agriai/{operation}` | internal | — |
| `/v1/all_fields` | internal | ✅ |
| `/v1/analytics/{tenant_id}` | internal | ✅ |
| `/v1/analyze` | internal | ✅ |
| `/v1/anomalies/{anomaly_ref:path}/decision-referrals` | internal | — |
| `/v1/anomalies/{anomaly_ref:path}/diagnoses` | internal | — |
| `/v1/anomalies/{anomaly_ref:path}/transition` | internal | — |
| `/v1/anomalies/{anomaly_ref:path}/verification-requests` | internal | — |
| `/v1/anomalies/{anomaly_ref:path}/verification-results` | internal | — |
| `/v1/approvals/approve` | internal | — |
| `/v1/approvals/deny` | internal | — |
| `/v1/approvals/pending` | internal | — |
| `/v1/approvals/resume` | internal | — |
| `/v1/approve/{workflow_id}` | internal | — |
| `/v1/auth/change-password` | farmer | — |
| `/v1/auth/edge-sign` | farmer | — |
| `/v1/auth/invitations` | farmer | — |
| `/v1/auth/invitations/accept` | farmer | — |
| `/v1/auth/invitations/{invitation_id}` | farmer | — |
| `/v1/auth/login` | farmer | — |
| `/v1/auth/logout` | farmer | ✅ |
| `/v1/auth/me` | farmer | ✅ |
| `/v1/auth/mfa/activate` | farmer | — |
| `/v1/auth/mfa/disable` | farmer | — |
| `/v1/auth/mfa/setup` | farmer | — |
| `/v1/auth/password-reset/confirm` | farmer | — |
| `/v1/auth/password-reset/request` | farmer | — |
| `/v1/auth/refresh` | farmer | — |
| `/v1/auth/register` | farmer | — |
| `/v1/auth/tenants` | farmer | — |
| `/v1/auth/users` | farmer | — |
| `/v1/auth/users/{user_id}/deactivate` | farmer | — |
| `/v1/auth/users/{user_id}/role` | farmer | — |
| `/v1/auth/verify` | farmer | — |
| `/v1/auth/verify/confirm` | farmer | — |
| `/v1/auth/verify/request` | farmer | — |
| `/v1/auth/verify/status` | farmer | — |
| `/v1/automatic-runs/live` | internal | — |
| `/v1/change/detect` | internal | — |
| `/v1/chat` | internal | — |
| `/v1/cog/registry/preview` | internal | — |
| `/v1/cog/validate` | internal | — |
| `/v1/command` | internal | ✅ |
| `/v1/commands` | internal | ✅ |
| `/v1/commands/{command_id}` | internal | ✅ |
| `/v1/config` | internal | — |
| `/v1/context-snapshots` | internal | — |
| `/v1/context-snapshots/{snapshot_id}` | internal | — |
| `/v1/cutover/readiness` | internal | — |
| `/v1/decisions` | internal | ✅ |
| `/v1/decisions/record` | internal | — |
| `/v1/decisions/review-queue` | internal | ✅ |
| `/v1/decisions/{decision_id}/agronomic-evidence` | internal | ✅ |
| `/v1/decisions/{decision_id}/execution-plan` | internal | ✅ |
| `/v1/decisions/{decision_id}/lineage` | internal | ✅ |
| `/v1/decisions/{decision_id}/review` | internal | ✅ |
| `/v1/dispatch-authorizations/{dispatch_authorization_id}/automatic-run/end` | internal | ✅ |
| `/v1/dispatch-authorizations/{dispatch_authorization_id}/execute` | internal | ✅ |
| `/v1/dispatch/decisions` | internal | — |
| `/v1/ecosystem/connectors/descriptor` | internal | — |
| `/v1/ecosystem/cycle` | internal | — |
| `/v1/ecosystem/developer-portal/index` | internal | — |
| `/v1/ecosystem/graphql/schema` | internal | — |
| `/v1/ecosystem/marketplace/apps` | internal | — |
| `/v1/ecosystem/marketplace/installations` | internal | — |
| `/v1/ecosystem/plugins/runtime/event-envelope` | internal | — |
| `/v1/ecosystem/plugins/runtime/plan` | internal | — |
| `/v1/ecosystem/plugins/runtime/report` | internal | — |
| `/v1/ecosystem/plugins/runtime/validate-output` | internal | — |
| `/v1/ecosystem/plugins/sandbox-policy` | internal | — |
| `/v1/ecosystem/plugins/validate` | internal | — |
| `/v1/ecosystem/quota/check` | internal | — |
| `/v1/ecosystem/sdk/manifest` | internal | — |
| `/v1/ecosystem/usage` | internal | — |
| `/v1/ecosystem/webhooks` | internal | — |
| `/v1/ecosystem/webhooks/delivery-plan` | internal | — |
| `/v1/edge/sync` | internal | — |
| `/v1/edges` | internal | — |
| `/v1/elevation/hillshade/{z}/{x}/{y}.png` | internal | ✅ |
| `/v1/erp/provider` | internal | — |
| `/v1/evaluate` | internal | — |
| `/v1/evidence/field-counts` | internal | — |
| `/v1/evidence/vegetation-snapshots` | internal | — |
| `/v1/evidence/vegetation-snapshots/latest` | internal | — |
| `/v1/execution-plans/{execution_plan_id}` | internal | ✅ |
| `/v1/execution-plans/{execution_plan_id}/authorize-dispatch` | internal | ✅ |
| `/v1/execution-requests` | internal | ✅ |
| `/v1/execution-requests/recovery` | internal | — |
| `/v1/execution-requests/{execution_request_id}/claim` | internal | ✅ |
| `/v1/execution-requests/{execution_request_id}/observation-context` | internal | ✅ |
| `/v1/execution-requests/{execution_request_id}/receipt` | internal | ✅ |
| `/v1/execution-requests/{execution_request_id}/remote-sensing-outcome` | internal | ✅ |
| `/v1/execution-requests/{execution_request_id}/verify-outcome` | internal | ✅ |
| `/v1/explain` | internal | — |
| `/v1/fields/analytics/geoparquet/export` | internal | — |
| `/v1/fields/{field_id}/available-dates` | internal | ✅ |
| `/v1/fields/{field_id}/baseline-comparisons` | internal | ✅ |
| `/v1/fields/{field_id}/cache-invalidations` | internal | ✅ |
| `/v1/fields/{field_id}/cdse-thumbnail.png` | internal | ✅ |
| `/v1/fields/{field_id}/cdse-tilejson` | internal | ✅ |
| `/v1/fields/{field_id}/cdse-tiles/{z}/{x}/{y}.png` | internal | ✅ |
| `/v1/fields/{field_id}/change` | internal | ✅ |
| `/v1/fields/{field_id}/contours.geojson` | internal | ✅ |
| `/v1/fields/{field_id}/drone-quality-records` | internal | ✅ |
| `/v1/fields/{field_id}/drone-quality-records/{record_id}/review` | internal | ✅ |
| `/v1/fields/{field_id}/drone-quality-records/{record_id}/withdrawal` | internal | ✅ |
| `/v1/fields/{field_id}/geometry/versions` | internal | ✅ |
| `/v1/fields/{field_id}/imagery-ingestion-requests` | internal | ✅ |
| `/v1/fields/{field_id}/imagery-ingestion-requests/{request_id}` | internal | ✅ |
| `/v1/fields/{field_id}/imagery/backfill` | internal | ✅ |
| `/v1/fields/{field_id}/imagery/backfill/{run_id}` | internal | ✅ |
| `/v1/fields/{field_id}/imagery/process-date` | internal | ✅ |
| `/v1/fields/{field_id}/indicator-grid` | internal | ✅ |
| `/v1/fields/{field_id}/indicator-observation-bundle` | internal | ✅ |
| `/v1/fields/{field_id}/lineage` | internal | ✅ |
| `/v1/fields/{field_id}/observation-timeline` | internal | ✅ |
| `/v1/fields/{field_id}/observations` | internal | ✅ |
| `/v1/fields/{field_id}/pixel` | internal | ✅ |
| `/v1/fields/{field_id}/post-execution-observations` | internal | ✅ |
| `/v1/fields/{field_id}/prescription` | internal | ✅ |
| `/v1/fields/{field_id}/process-cdse` | internal | ✅ |
| `/v1/fields/{field_id}/process-from-stac` | internal | ✅ |
| `/v1/fields/{field_id}/remote-sensing-workspace` | internal | ✅ |
| `/v1/fields/{field_id}/signal-anomalies` | internal | ✅ |
| `/v1/fields/{field_id}/signal-anomalies/detect` | internal | ✅ |
| `/v1/fields/{field_id}/soil/actions/{action_type}/evaluate` | internal | ✅ |
| `/v1/fields/{field_id}/soil/analog-estimate` | internal | ✅ |
| `/v1/fields/{field_id}/soil/bare-soil-composite` | internal | ✅ |
| `/v1/fields/{field_id}/soil/closed-loop` | internal | ✅ |
| `/v1/fields/{field_id}/soil/drainage-assessment` | internal | ✅ |
| `/v1/fields/{field_id}/soil/evidence` | internal | ✅ |
| `/v1/fields/{field_id}/soil/executions` | internal | ✅ |
| `/v1/fields/{field_id}/soil/hydraulic-profile` | internal | ✅ |
| `/v1/fields/{field_id}/soil/hydraulic-profile/rebuild` | internal | ✅ |
| `/v1/fields/{field_id}/soil/learning-attributions` | internal | ✅ |
| `/v1/fields/{field_id}/soil/mobile-images/analyze` | internal | ✅ |
| `/v1/fields/{field_id}/soil/mobile-images/latest` | internal | ✅ |
| `/v1/fields/{field_id}/soil/observations` | internal | ✅ |
| `/v1/fields/{field_id}/soil/outcomes` | internal | ✅ |
| `/v1/fields/{field_id}/soil/profile` | internal | ✅ |
| `/v1/fields/{field_id}/soil/profile/history` | internal | ✅ |
| `/v1/fields/{field_id}/soil/profile/rebuild` | internal | ✅ |
| `/v1/fields/{field_id}/soil/reclamation-assessment` | internal | ✅ |
| `/v1/fields/{field_id}/soil/reclamation-economics` | internal | ✅ |
| `/v1/fields/{field_id}/soil/salinity-assessment` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-plan` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-plan-copies` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-plan-copies/{plan_id}/origin` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-plans` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-plans/current` | internal | ✅ |
| `/v1/fields/{field_id}/soil/sampling-zones.geojson` | internal | ✅ |
| `/v1/fields/{field_id}/soil/soilgrids-spatial` | internal | ✅ |
| `/v1/fields/{field_id}/soil/summary` | internal | ✅ |
| `/v1/fields/{field_id}/soil/terrain-derivatives` | internal | ✅ |
| `/v1/fields/{field_id}/soil/texture-probability` | internal | ✅ |
| `/v1/fields/{field_id}/soil/validations` | internal | ✅ |
| `/v1/fields/{field_id}/soil/verifications` | internal | ✅ |
| `/v1/fields/{field_id}/terrain` | internal | ✅ |
| `/v1/fields/{field_id}/tilejson` | internal | ✅ |
| `/v1/fields/{field_id}/tiles/{z}/{x}/{y}.png` | internal | ✅ |
| `/v1/fields/{field_id}/timeseries` | internal | ✅ |
| `/v1/fvc/compute` | internal | — |
| `/v1/gis/admin-boundaries` | internal | — |
| `/v1/idempotency/metrics` | internal | — |
| `/v1/imagery/backfill/policy` | internal | ✅ |
| `/v1/imagery/best` | internal | — |
| `/v1/imagery/dem` | internal | — |
| `/v1/imagery/mosaic/plan` | internal | — |
| `/v1/imagery/quality/policy` | internal | — |
| `/v1/imagery/scenes/rank` | internal | — |
| `/v1/imagery/search` | internal | — |
| `/v1/imagery/search/landsat` | internal | — |
| `/v1/imagery/search/landsat-thermal` | internal | — |
| `/v1/imagery/search/radar` | internal | — |
| `/v1/imagery/search/recent` | internal | — |
| `/v1/imagery/search/season` | internal | — |
| `/v1/imagery/timeseries` | internal | — |
| `/v1/imagery/timeseries/analyze` | internal | — |
| `/v1/imagery/timeseries/parallel` | internal | — |
| `/v1/indicators/catalog` | internal | ✅ |
| `/v1/indicators/compute` | internal | — |
| `/v1/indicators/ownership` | internal | — |
| `/v1/indicators/registry` | internal | — |
| `/v1/indicators/registry/{name}` | internal | — |
| `/v1/indices` | internal | ✅ |
| `/v1/inference/pest-detect` | internal | ✅ |
| `/v1/inference/yield-estimate` | internal | — |
| `/v1/info/{layer_id}` | internal | — |
| `/v1/ingest` | internal | — |
| `/v1/jobs/{job_id}` | internal | — |
| `/v1/jobs/{job_id}/result` | internal | — |
| `/v1/layers/{layer_id}/tilejson` | internal | — |
| `/v1/learning/activation-commands/{activation_command_id}/claim` | internal | — |
| `/v1/learning/activation-commands/{activation_command_id}/receipt` | internal | — |
| `/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command` | internal | — |
| `/v1/learning/activation-receipts/{activation_receipt_id}/rollout-plan` | internal | — |
| `/v1/learning/activation-receipts/{activation_receipt_id}/verification` | internal | — |
| `/v1/learning/activation-requests` | internal | ✅ |
| `/v1/learning/activation-requests/{activation_request_id}/review` | internal | ✅ |
| `/v1/learning/calibration-dataset` | internal | ✅ |
| `/v1/learning/evaluation-runs` | internal | ✅ |
| `/v1/learning/models/{model_id}/active-state` | internal | — |
| `/v1/learning/monitoring-snapshots` | internal | — |
| `/v1/learning/promotion-decisions` | internal | ✅ |
| `/v1/learning/reconcile-evidence` | internal | — |
| `/v1/learning/retraining-requests` | internal | — |
| `/v1/learning/retraining-requests/{retraining_request_id}/dispatch-receipt` | internal | — |
| `/v1/learning/rollback-commands/{rollback_command_id}/claim` | internal | — |
| `/v1/learning/rollback-commands/{rollback_command_id}/receipt` | internal | — |
| `/v1/learning/rollout-plans/{rollout_plan_id}/receipt` | internal | — |
| `/v1/learning/runtime-schedules` | internal | — |
| `/v1/learning/runtime-work` | internal | — |
| `/v1/learning/runtime-workers/{worker_id}/tenants` | internal | — |
| `/v1/learning/summary` | internal | ✅ |
| `/v1/learning/updates` | internal | — |
| `/v1/logs` | internal | — |
| `/v1/mcp/tools` | internal | — |
| `/v1/mcp/tools/call` | internal | — |
| `/v1/mcp/tools/list` | internal | — |
| `/v1/ndvi/current/{field_id}` | internal | ✅ |
| `/v1/nodes` | internal | — |
| `/v1/offline/packs` | internal | — |
| `/v1/offline/packs/{pack_name}` | internal | — |
| `/v1/openings/unconfirmed-closes` | internal | — |
| `/v1/outcomes/reconciled` | internal | — |
| `/v1/outcomes/record` | internal | — |
| `/v1/outcomes/{outcome_id}/learning-attribution` | internal | ✅ |
| `/v1/outcomes/{outcome_id}/remote-sensing-attribution` | internal | ✅ |
| `/v1/phase10/learning/cycle` | internal | — |
| `/v1/phase10/learning/dataset` | internal | — |
| `/v1/phase10/learning/feature-store/offline-dataset` | internal | — |
| `/v1/phase10/learning/feature-store/online-materialization` | internal | — |
| `/v1/phase10/learning/feature-store/point-in-time` | internal | — |
| `/v1/phase10/learning/feature-store/register` | internal | — |
| `/v1/phase10/learning/models/promote` | internal | — |
| `/v1/phase10/learning/models/register` | internal | — |
| `/v1/phase10/learning/models/serving/promote` | internal | — |
| `/v1/phase10/learning/models/serving/rollback` | internal | — |
| `/v1/phase10/learning/models/serving/{alias:path}` | internal | — |
| `/v1/phase10/learning/scenario` | internal | — |
| `/v1/phase11/federation/consensus` | internal | — |
| `/v1/phase11/federation/context` | internal | — |
| `/v1/phase11/federation/cycle` | internal | — |
| `/v1/phase11/federation/operation-plan` | internal | — |
| `/v1/phase11/federation/quality` | internal | — |
| `/v1/phase11/federation/runtime/authority-envelope` | internal | — |
| `/v1/phase11/federation/runtime/event-envelope` | internal | — |
| `/v1/phase11/federation/runtime/resolve` | internal | — |
| `/v1/phase9/autonomy/cycle` | internal | — |
| `/v1/phase9/autonomy/events/from-plan` | internal | — |
| `/v1/phase9/autonomy/events/replay` | internal | — |
| `/v1/phase9/autonomy/experiments/assign` | internal | — |
| `/v1/phase9/autonomy/iot/dispatch/preview` | internal | — |
| `/v1/phase9/autonomy/iot/dispatch/simulate` | internal | — |
| `/v1/phase9/autonomy/iot/telemetry/verify` | internal | — |
| `/v1/phase9/autonomy/models/register` | internal | — |
| `/v1/phase9/autonomy/plan` | internal | — |
| `/v1/phase9/autonomy/verify` | internal | — |
| `/v1/phase9/autonomy/verify-loop` | internal | — |
| `/v1/plan` | internal | — |
| `/v1/predict` | internal | — |
| `/v1/prescription/export-preview` | internal | — |
| `/v1/price-history/{category}` | internal | — |
| `/v1/process` | internal | — |
| `/v1/process/batch` | internal | — |
| `/v1/procurement` | internal | — |
| `/v1/procurement/{order_id}` | internal | — |
| `/v1/products` | internal | — |
| `/v1/providers/status` | internal | — |
| `/v1/query` | internal | — |
| `/v1/raw/process` | internal | — |
| `/v1/readyz/capabilities` | internal | — |
| `/v1/recommend` | internal | ✅ |
| `/v1/recommendation-outcomes` | internal | — |
| `/v1/registry/cogs` | internal | — |
| `/v1/replay/verify` | internal | — |
| `/v1/reports/weekly-field-insights` | internal | — |
| `/v1/reservation-dispatch-intents` | internal | — |
| `/v1/sales` | internal | — |
| `/v1/salinity/calibrate` | internal | — |
| `/v1/salinity/classify` | internal | — |
| `/v1/sar/rvi` | internal | — |
| `/v1/scenes/quality-score` | internal | — |
| `/v1/search` | internal | — |
| `/v1/segment` | internal | ✅ |
| `/v1/simulate` | internal | ✅ |
| `/v1/slope/{z}/{x}/{y}.png` | internal | ✅ |
| `/v1/soil/action-policies` | internal | — |
| `/v1/soil/calibrations/build` | internal | — |
| `/v1/soil/calibrations/{calibration_id}/evaluate` | internal | — |
| `/v1/soil/cutover/readiness` | internal | — |
| `/v1/soil/decode/modbus` | internal | — |
| `/v1/soil/fields/{field_id}/sensor-calibrations` | internal | — |
| `/v1/soil/fields/{field_id}/sensor-calibrations/{calibration_id}/approve` | internal | — |
| `/v1/soil/ingest` | internal | — |
| `/v1/soil/irrigation-water/samples` | internal | — |
| `/v1/soil/irrigation-water/sources/{source_id}/profile` | internal | — |
| `/v1/soil/learning-datasets` | internal | — |
| `/v1/soil/observations` | internal | ✅ |
| `/v1/soil/production-certifications` | internal | — |
| `/v1/soil/projection/status` | internal | — |
| `/v1/soil/properties` | internal | ✅ |
| `/v1/soil/readings/{field_id}` | internal | — |
| `/v1/soil/runtime-certifications/evaluate` | internal | — |
| `/v1/soil/runtime-certifications/{run_id}` | internal | — |
| `/v1/soil/runtime-certifications/{run_id}/verify` | internal | — |
| `/v1/soil/sampling-plans/{plan_id}/approve` | internal | — |
| `/v1/soil/soilgrids` | internal | — |
| `/v1/soil/suitability` | internal | — |
| `/v1/soil/tilejson` | internal | ✅ |
| `/v1/soil/tiles/{prop}/{depth}/{z}/{x}/{y}.png` | internal | ✅ |
| `/v1/stac` | internal | — |
| `/v1/stac/collections` | internal | — |
| `/v1/stac/mosaicjson` | internal | — |
| `/v1/storage/cleanup` | internal | — |
| `/v1/storage/stats` | internal | — |
| `/v1/streams` | internal | — |
| `/v1/streams/{stream_id}` | internal | — |
| `/v1/streams/{stream_id}/record/start` | internal | — |
| `/v1/streams/{stream_id}/record/stop` | internal | — |
| `/v1/streams/{stream_id}/snapshot` | internal | — |
| `/v1/suppliers` | internal | — |
| `/v1/suppliers/{supplier_id}` | internal | — |
| `/v1/sync` | internal | — |
| `/v1/sync/trigger` | internal | — |
| `/v1/terrain/slope` | internal | — |
| `/v1/terrain/status` | internal | — |
| `/v1/terrain/tilejson` | internal | ✅ |
| `/v1/tile-cache/stats` | internal | — |
| `/v1/tiles/observability` | internal | — |
| `/v1/tiles/{layer_id}/{z}/{x}/{y}.png` | internal | — |
| `/v1/timeseries/{field_id}` | internal | ✅ |
| `/v1/tts/status` | internal | — |
| `/v1/tts/stream` | internal | — |
| `/v1/tts/synthesize` | internal | — |
| `/v1/tts/voices` | internal | — |
| `/v1/upload/drone` | internal | — |
| `/v1/upload/raster` | internal | — |
| `/v1/validate` | internal | — |
| `/v1/webhook/odoo` | internal | — |
| `/v1/workflow/{workflow_id}` | internal | — |
| `/v1/zones/classify` | internal | — |
| `/xiaozhi/v1/` | internal | ✅ |
| `/{approval_id}/persist` | internal | — |
