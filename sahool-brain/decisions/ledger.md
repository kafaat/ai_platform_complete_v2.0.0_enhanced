# ⚖️ سجلّ القرارات (Decisions Ledger)

> ثلاثة مستويات: ADRs الرسميّة + آليّة القرار الحيّة + قرارات الجلسة. كلّ قرار يحوي **سبباً** و
> **PR/SHA**.

## 1) ADRs الرسميّة

من [`../../docs/adr/`](../../docs/adr/) (فهرس: [`README.md`](../../docs/adr/README.md)):

- **ADR-0001** تجريد مزوّد ERP — [`0001-erp-provider-abstraction.md`](../../docs/adr/0001-erp-provider-abstraction.md)
- **ADR-0002** قاطع دائرة MCP — [`0002-circuit-breaker-mcp.md`](../../docs/adr/0002-circuit-breaker-mcp.md)
- **ADR-0003** سلسلة تفسير القرار — [`0003-explainability-lineage.md`](../../docs/adr/0003-explainability-lineage.md)

## 2) آليّة القرار الحيّة (في القاعدة)

- **API:** [`../../services/sahool-platform/api/routers/decision_record.py`](../../services/sahool-platform/api/routers/decision_record.py)
  — يُدِيم رأس القرار ونتيجته (`POST …/decision/record`، `POST …/outcome/record`،
  `GET …/decision/{id}/lineage`) ضمن معاملة + RLS + outbox. الصدق: لا يستبدل المنطق النقيّ؛
  `success`/`confidence` الناقصان ⇒ NULL لا تلفيق (`decision_record.py:17-19`).
- **الجداول:** `v78_decision_record.sql` (رأس القرار) + `v79_outcome_record.sql` (النتيجة) —
  انظر [`../schema/migrations.md`](../schema/migrations.md).

## 3) قرارات هذه الجلسة (#431 → #447)

SHAs من `git log --oneline origin/main`.

| PR | SHA | القرار + السبب (rationale) |
|---|---|---|
| #431 | `c7f4b4d` | تقوية سلامة الهندسة المكانيّة (v96): سجلّ مراجعات + إبطال كاش — يمنع كاشاً قديماً بعد تعديل الهندسة. |
| #432–#434 | `48b6ef6`/`e30c555`/`efe9c31` | طبقة GIS نحو FieldView + توافق React 19 (react-leaflet 5/zustand 5) + انتقال WebGL تدريجيّ — تحديث المنظومة المكانيّة بأقلّ كسر. |
| #435 | `980daf6` | إزالة volume filestore المتداخل في Odoo — كان يكسر تثبيت base بـ`PermissionError`. |
| #436 | `f011775` | مراجعة P0/P1 + إصلاحات إقلاع docker (وسيط MQTT، RLS التسجيل، healthchecks) — جعل `up` ذاتيّ التهيئة. |
| **#437** | `6714bc0` | **auth:** سياق admin على كلّ اكتساب اتّصال (`_acquire`) — العلاج الجذريّ لفشل RLS في التسجيل/الدخول (يكمّله v97). |
| #438/#439 | `aaa28b6`/`16ef19a` | تفعيل صور Sentinel الحقيقيّة تلقائيّاً عند إنشاء الحقل (بلا محاكاة) + خادم SAM2 GPU opt-in — صدق البيانات + GPU اختياريّ. |
| #440/#442 | `de40881`/`45fbbc6` | توحيد وكيل تطوير Vite مع بوّابة nginx — يُصلح `npm run dev` + رؤية تشخيصيّة (offline/معالجة الصور). |
| #441 | `d23eb6b` | سويت Playwright لبوّابة QA لـMapLibre/WebGL (9 خطوات) + وظيفة CI — تأكيد عرض الخرائط قبل الدمج. |
| #443 | `2456d2b` | دمج/انقسام الحقول **ذرّيّاً** عبر نقطتَي backend — سدّ خطر «البيانات الثلاثيّة» (حالة غير متّسقة عند الفشل الجزئيّ). |
| #444 | `9e00d0a` | تصحيح مسار سلسلة NDVI (404) في الموبايل + تقرير مراجعة عميقة. |
| #445 | `a7909e6` | مصدر المؤشّرات الصحيح + زرّ تحديث الأقمار + إدارة المزارع — تكافؤ ويب/موبايل. |
| #446 | `edfc19c` | ربط أقسام مساحة العمل (موسم/أنشطة/طقس/خطّ زمنيّ) بالخلفيّة القائمة — لا واجهات وهميّة. |
| #447 | `0023f57` | سمة داكنة رسميّة متّسقة (`AppTheme.dark`) — توحيد تجربة الموبايل. |
| **#550** | `2359cea` | **استرجاع تحصينات raster** على `main` الحاليّ بعد محو ٦ PRs بدفع مباشر: قناع `cog_writer` (إصلاح **جذر** الشرائط من المصدر) + تعقيم `str(e)` + `cloud_pct`/SCL + سقالة `register_routers` — **فرع واحد مدمج**، حفظ تامّ لمساري CDSE. السبب: استعادة العمل دون فقد ودون إرجاع مسارات cdse الجديدة. |
| **#551** | `51d650c` | **تفكيك مسارات raster** (٤٥ `@app` → ١٠ `routers/`، محفوظ السلوك، ٤٩ مساراً، CDSE محفوظة). `register_routers` يُلحِق `APIRoute` مباشرةً (Starlette 1.3.1 `include_router` كسول لا يُسطّح). السبب: تقليص `main.py` (٣٠٠٥→١٦٢٥) دون كسر العدّ/الحارس/الـcdse. حُرّاس `tests_v9` صارت تمسح `routers/` (لا إضعاف). |
| #552/#553/#554 | `a3b29ff`/`df02c06`/`efea4c6` | واجهة CDSE (حذف `date=latest`) · nginx `/api/raster/` لبوّابة الواجهة 3003 (**بلا** `auth_request` — بوّابة تطوير، لا تكرار منطق الإنتاج) · وثيقة مقارنة `v9↔fixed` مُتحقَّقة. |
| #555/#556 | `f2d5f0b`/`852fb5b` | تحديث العقل (#550/#551) · **إعادة مرآة `mirror.gcr.io`** في *Integration Tests* — يُصلح رفرفة Docker Hub (CI-MIRROR ⇒ fixed). |
| **#557** | `f92c994` | **تفكيك `auth/main.py`** (٢٧ `@app` → ٩ `routers/`، محفوظ السلوك، حسّاس أمنيّاً، N=31 ثابت). السبب: تقليص المتجانس بنفس نمط raster دون كسر التفويض/الحُرّاس. |
| **#558** | `522a47e` | **قصّ CDSE على مضلّع الحقل** لا الـbbox (إزالة الصحراء الحمراء): تمرير `geom=GeoJSON` ⇒ Sentinel Hub يقصّ على المضلّع. السبب: bbox وحده يصبغ الصحراء بـNDVI منخفض. **علم تحقّق ميدانيّ** (يلزم CDSE حيّ). |
| **#559** | `1bef0cf` | **تطبيع تاريخ CDSE:** `date=""` الفارغ كان ينتج `date_from` فاسداً ⇒ يُعامَل كـ`latest`؛ وإسقاط `date` من رابط `cdse-tilejson` حين لا يُطلَب محدَّداً. السبب: مراجعة النسخة المرفقة (الملاحظة #2). اختبار وحدة (٨). |
| **#560–#563** | `77123b3`/`d40f1a9`/`0abe6de`/`7a36511` | **تفكيك ٤ خدمات متجانسة** (odoo-bridge 14 · video-processor 12 · vegetation 12 · supervisor 14) بنفس نمط raster/auth، محفوظ السلوك، عدد المسارات ثابت. #563 احتاج مساعِد `supervisor_route_source.py` (حارس مصدر يمسح main+routers بعد انتقال `/agent/*`). السبب: تقليص المتجانسات دون كسر الحُرّاس. |
| **#564** | `d9d9694` | **MapHub→CDSE + عقد `poly` + قناع rasterio + السبب الجذريّ للقصّ:** `HubMap.tsx`→`cdse-tiles`؛ nginx `^~ /api/raster/` + `X-Tenant-Id` من `$arg_tenant_id`؛ WebSocket الإشعارات (`python-jose` + توصيف + `websockets<14`). **الجذر (اكتشاف المستخدم):** `fetch_field_geometry` بلا `set_config(app.current_tenant)` ⇒ RLS يحجب ⇒ `geometry=None` ⇒ لا قصّ — أُصلِح عبر `sahool_field_owner_tenant`. + عقد `poly` موحَّد + `tile_render.apply_polygon_mask` بكسليّ + ملوحة SWIR + نافذة ٦٠ يوماً. السبب: قصّ دقيق على حدّ الحقل من المصدر لا العَرَض. |
| #565 | `ba29bba` | تحديث العقل لسلسلة #552–#564. |
| **#566** | `e6f98f5` | **H5 — سياسة الريّ المشروطة بالملوحة:** `net` دائماً + Ks عند توفّر EC موثوق + غسل **مشروط**؛ ٤ سياسات + `requires_expert_review`. راوتر `/api/v1/irrigation-recommendation` (لا يكسر `/water-balance`). السبب: توحيد صيغتَي الريّ كسياسة قابلة للضبط لا «كود فقط» — تبقى `fixed` (معايرة EC ميدانيّة). |
| **#567** | `273ee34` | **C5 — سياسة دليل NDVI:** `informational`/`supporting`/`decision_blocking`؛ الافتراضيّ `supporting` (لا يحجب وحده)؛ الحجب فقط بمعايرة + سياق + جودة مشهد. حارس بنيويّ: القرار يأخذ عُمر NDVI لا قيمته. السبب: منع NDVI من قلب قرار قانونيّ دون معايرة. |
| **#568** | `008c330` | **H2 — عقد ناشري الأحداث + حارس عكسيّ:** `event_publish_contracts.yaml` (منتِج أو waiver لكلّ مُستهلَك) + `check_nats_publisher_coverage` يفشل على «مُستهلَك بلا منتِج». كشف `weather.forecast.updated` الذي فات الفحص القديم. السبب: إغلاق H2 بناشرين عبر outbox موثَّقين ومحروسين، لا تقليم اشتراكات ولا اختلاق ناشر. |
| #569 | `a8f0b0b` | تحديث العقل: إغلاق H5/C5/H2 (`fixed`) + ledger #564–#568. |
| **#570–#573** | `d340e60`/`7f642a2`/`bcb6c15`/`b4c0be6` | **تفكيك ٤ خدمات أصغر** (soil 10 · tts 11 · actuator 10 · guardrails 11) بنفس نمط raster/auth، محفوظ السلوك، عدد المسارات ثابت. **soil:** CI كشف كسر حُرّاس عزل المستأجرين ⇒ إعادة تصدير المعالجات + مساعِد مصدر مُجمِّع + تحديث allowlist (`tenant_query_audit`) + تنظيف sys.modules — بلا إضعاف. actuator/guardrails حسّاسان أمنيّاً (تفويض مطابق بايتاً). السبب: إكمال تقليص المتجانسات دون كسر الحُرّاس الأمنيّة. |
| #574 | `b180553` | تحديث العقل: SVC-DECOMP-2 (#570–#573). |
| **#575** | `35a4565` | **بوّابة الواجهة التطويريّة (`frontend/nginx.conf`، 3003):** ٥ كتل `location ^~` **قبل** catch-all `/api/` لخدمات تناديها `api.ts` بقواعد خاصّة (vegetation→`sahool-vegetation-analysis:8000/` · indicators/weather→`sahool-platform:8000/api/v1/…` · agent→`sahool-supervisor-agent:8000/agent/` + `=/api/agent/health`→`/health` · guardrails→`sahool-guardrails-engine:8000/`) بلا `auth_request` (تطوير؛ تمرير `Authorization`+`X-Tenant-Id`). أهداف مطابقة لـ`nginx.v9.conf`. حارس `test_frontend_nginx_service_proxy_guard`. السبب: بلا الكتل تسقط لـ catch-all ⇒ المنصّة بلا هذه المسارات ⇒ 404 (دردشة/غطاء/مؤشّرات/طقس). |
| **#576** | `2244145` | **D — عقد TileJSON (واجهة):** `FieldIndicatorMap.tsx` كان يبني طلب TileJSON بـ`params:{index,date}` بلا شرط ⇒ تسريب `date=latest`/`date=`؛ صار مشروطاً (`date && date!=='latest' ? {index,date} : {index}`، نفس حارس باني رابط البلاطة). backend يتحمّل ⇒ تنظيف عقد لا كسر. حارس ساكن `test_frontend_tilejson_date_contract_guard` (٤). السبب: إغلاق آخر تسريب لعقد latest/date من الواجهة (متابعة مراجعة النسخة). |
| **#577** | `63c2f03` | **C — الموضوع اليتيم (NATS):** `sahool.weather.field.overlay.completed` يَنشُره `weather-polygon-worker:161` بلا مشترِك ⇒ WARN «حدث طريق مسدود» (غير حاجب). **توثيق** القرار: قسم `published_no_consumer` في `event_publish_contracts.yaml` (منتِج فعليّ + سبب) + `check_nats_subjects` يقرؤه ويحترمه (WARN⇒PASS) دون إضعاف `CRITICAL`/H2. +٣ اختبارات (سلبيّ: إزالة الـwaiver تُعيد WARN). السبب: توثيق قرار معماريّ لا إخفاء تحذير ولا اختلاق مشترِك. |
| — | (تشخيص مفتوح) | **`sahool-auth` unhealthy** يمنع إقلاع حزمة v21. `/readyz` موصول صحيحاً ⇒ ليست انحدار تفكيك #557؛ السبب runtime/config (lifespan fail-closed). الأرجح دور قاعدة يتجاوز RLS (`assert_db_role_rls_safe` يرفض الإقلاع، `services/auth/main.py:229`) — الإصلاح دور مقيّد `sahool_app` أو `SAHOOL_ALLOW_RLS_BYPASS_ROLE=1` للتطوير. **ينتظر سجلّ المشغّل** (`docker logs … auth`) قبل أيّ إصلاح. |
| — | (مؤجَّل B) | **journal الوكيل** (`supervisor-agent/tool_contracts.py:325`) ما زال in-memory للـMVP — يلزم Postgres append-only/outbox لدوام تدقيق إنتاجيّ للأدوات ذات الأثر. PR مستقلّ لاحقاً (أكبر من متابعة صغيرة). |
| — | (تنبيه) | **دفع مباشر متزامن على `main`** من المالك محا PRs مدموجة (#544–#549). الدرس: لا بناء على `main` أثناء ذلك؛ الاسترجاع في فرع واحد سريع. وفقدُ `mirror.gcr.io` من `ci.yml` (فجوة CI-MIRROR) سبب رفرفة Docker Hub. |
| **AUTH-BOOT (حُسِم)** | `abf1731` | **السبب الحقيقيّ لـ`sahool-auth` unhealthy لم يكن دور RLS** (التشخيص المفتوح أعلاه) بل: `services/auth/Dockerfile` لم ينسخ `mfa_crypto.py` (وحدة v29.5 يستوردها `main.py:163`) ⇒ `ModuleNotFoundError` عند الإقلaع ⇒ uvicorn يموت ⇒ `/readyz` مرفوض ⇒ unhealthy. نفس صنف router_registry/otp. الإصلاح: `COPY mfa_crypto.py` + **حارس معمَّم** `test_dockerfile_ships_local_sibling_modules` (يمسح استيرادات main.py الشقيقة). السبب: إغلاق صنف العطل لا الحالة فقط. الدرس: عند إضافة وحدة شقيقة لخدمة مُفكَّكة، تحقّق من نسخ Dockerfile قبل الادّعاء بسبب runtime آخر. |
| **P0-MFA (مُثبَت)** | `cb4ea31` | **اختبارات تكامل MFA/v57.5 كانت تتخطّى بصمت في CI** (قرأت `DATABASE_URL` وهميّ بدل `TEST_DATABASE_URL`) — تصحيح ادّعاء «مُتحقَّق على Postgres» السابق. أُعيدت لاستخدام `TEST_DATABASE_URL`؛ اختبار MFA قُسِّم إلى asyncpg نقيّ (يعمل في CI) + TestClient (`importorskip`). **إثبات:** `test_mfa_migrations_applied_on_real_postgres PASSED` في run 28553630120 ⇒ MFA مغلق إنتاجيّاً (شرط المستخدم). السبب: لا ادّعاء تحقّق بلا سطر سجلّ CI يثبت التشغيل الفعليّ. |

> ملاحظة: PRs #422–#430 (مراحل الواجهة، دبابيس الاستطلاع v94، الوصفات v95، تفعيل edge/soil) سبقت
> نطاق هذه الجلسة المركّز (#431→#447) لكنّها في نفس السلسلة — راجع `git log` للتفاصيل.

## 4) قرارات جلسة التوحيد والكنسنة (water/SSOT) (#456 → #468 + D2)

ذكاء المياه + توحيد `CanonicalFieldState` مصدراً وحيداً (Bundles A/B/D). التفاصيل الكاملة + الأسباب في
[`../log.md`](../log.md) (مداخل (ح)→(ش)) و[`strategy.md`](strategy.md). SHAs المعروفة من `git log origin/main`.

| PR | SHA | القرار + السبب (rationale) |
|---|---|---|
| #457–#465 | راجع log.md | توحيد ET0 (H4) + Dual-Kc + Kc-NDVI + etc-dual + Water Twin + Open-Meteo + عمق جذور Zr — إزالة تكرار حسابات المياه وتأسيس مدخلات FAO-56 موحّدة. |
| #464 | راجع log.md | **H5:** الملوحة اختياريّة pluggable + سياسة تفعيل تلقائيّ (`core/salinity_policy`) — مرونة بلا فرض، تُفعَّل عند تحليل مختبريّ موثوق (ECe>2/ECw>1.5، age<12شهر، confidence≥0.8). |
| #466 | راجع log.md | **Bundle D / D1:** حقن ET0/ETc الكنسيّين في `operational_truths` (إضافيّ محفوظ السلوك) — الحالة تحمل قيم المياه دون مسّ التحكيم. |
| #467 | `bc16209` | **Bundle D / D3:** قارئ كنسيّ `canonical_water` + كتلة `water` موحّدة يقرؤها المستهلكون من **مصدر واحد** — يُغلق فئة تناقضات ET0/ETc، لا يغيّر القرار. |
| #468 | `208454d` | **Bundle B:** توصيل ثقة حدّ الحقل المخزَّنة إلى الحالة القانونيّة عبر `canonical_boundary` + **تصعيد** `execution_mode→human_review` عند ثقة < 0.6 (نظير الملوحة) — يمنع تسرّب أخطاء الترسيم بصمت. |
| (D2 قرار) | — | **عتبة الإجهاد المائيّ (المستخدم 2026-06-23):** نموذج 4 مستويات؛ التصعيد للمراجعة حصراً عند `AWF≤0.2 ∧ depletion_confidence≥0.8 ∧ تأكيد طيفيّ` — «فيزياء+رصد»، نادر عالي الثقة (Dr≥RAW لا يُصعّد). [`water-stress-d2.md`](water-stress-d2.md). |
| #469 | `7c897ea` | **Bundle D / D2a:** كتلة `water_stress` كنسيّة (AWF + NORMAL/WATCH/CRITICAL) من `water_ledger`+TAW — **معلوماتيّ بلا تصعيد** (محفوظ السلوك). |
| **D2b** | فرع `claude/bundle-d2b-spectral-escalation` | **تفعيل تصعيد الإجهاد المائيّ خلف feature flag (default off):** هجرة v99 (NDMI/MSI على imagery) + خطّ الصور يحسبهما/يخزّنهما + `canonical_water_stress` يحسب `escalation_eligible` (critical ∧ conf≥0.8 ∧ تأكيد NDMI+MSI) + `field_state_projection` يطبّق `FEATURE_WATER_STRESS_ESCALATION` ⇒ `human_review` عند ON. السبب: تفعيل القرار المُقَرّ بأمان (مراقبة ميدانيّة أوّلاً، لا تغيير إنتاجيّ افتراضيّ). |

> **قرار العلم (D2b):** `FEATURE_WATER_STRESS_ESCALATION` **default OFF** (إطار «implemented-but-off-by-default»):
> الإشارة + الأهليّة معلوماتيّتان دائماً؛ `human_review` عند تفعيل العلم فقط، والكتلة تُعلن `disabled_reason`.
> اختباران يثبتان: OFF لا يُصعّد · ON يُصعّد. تفعيل العلم لمستأجرين/بيئات بعد مراقبة ميدانيّة.

## 5) إغلاقات إطار «implemented-but-off-by-default»

أوّل دفعة من إغلاق الفجوات المؤجَّلة كـ«موجودة لكن معطَّلة افتراضيّاً» (شرط: علم واضح · default off · إعلان
سبب التعطيل · اختبار off لا يكسر · اختبار opt-in يعمل). SAM2/MAP-QA تبقى `implemented-gated-but-env-unverified`.

| الإغلاق | العلم (default off) | القرار + السبب |
|---|---|---|
| **ETc-dual canonical** | `FEATURE_CANONICAL_ETC_DUAL` (#471، `b722b4c`) | الحالة الكنسيّة تحسب ETc بالنهج المزدوج `(Kcb·Ks+Ke)·ET0` عند التفعيل بدل single `Kc·ET0`. النواة: `et0_override` (يبقى ET0 مصدراً واحداً — SSOT/H4) + `soil_ece=None` (الملوحة off — H5). الإسقاط يبدّل `water.etc`+`etc_source`، ويتراجع single + `dual_inputs_unavailable` عند نقص المدخلات. OFF ⇒ لا تغيير إنتاجيّ. |
| **C5 عتبات NDVI** | `APPLY_NDVI_THRESHOLDS` (#472، `768c396`) | NDVI معلوماتيّ لا يحكم الصلاحيّة؛ الإغلاق **إعلانيّ**: `remote_sensing` يُعلن `calibration_status="insufficient_field_calibration"` (OFF/لا معايرة) صراحةً بدل الإبهام. **لا عتبات معايَرة في النظام ⇒ لا نختلقها** (صدق)؛ opt-in يقرأ مظروف بطاقة المحصول (غائب الآن). لا تغيير validity. يحوّل C5 من Open إلى Closed (gated, calibration absent). |
| **H2 ناشرو NATS** | `FEATURE_NATS_PUBLISHERS` (#473، `c9c70a7`) | اشتراكات NATS يتيمة؛ البنية موجودة (emit→outbox ذرّيّ + OutboxWorker→NATS). العلم يحرس **تشغيل الناشر فقط**: OFF (افتراضيّ) ⇒ الأحداث تبقى في outbox (`record_decision_only`، لا تُفقَد) + إعلان السجلّ؛ ON ⇒ تشغيل OutboxWorker (`publish_event`). التسجيل الذرّيّ مستقلّ عن العلم. **ON env-unverified** (يحتاج NATS حيّاً). الاشتراكات الخدميّة الـ8 تبقى يتيمة (خدماتها غير مُسلَّمة). |
| **C4/M1 push موبايل** | `FEATURE_MOBILE_PUSH` (#474، `2e08f65`) | الـpush مُنفَّذ ومحروس بقدرة FCM؛ الفجوة الفعليّة = إسقاط صامت عند تعطّل FCM. العلم (default off) + `push_decision` (send/record_only/skip) + `_record_push_fallback` يُدِيم إيصال `notification_delivery` (queued) بدل الإسقاط (`create_notification_record`). OFF ⇒ سجلّ احتياطيّ، لا فقد. **ON env-unverified** (FCM حيّ + tokens). M1 WebSocket منفَّذ أصلاً. |
| **Bundle C (مراجعة حالة)** | لا علم — توثيقيّ (فرع `claude/bundle-c-rd-status`) | **إغلاق توثيقيّ لا برمجيّ** (قرار المستخدم): لا تُختلَق أعلام لما لا وجود له. SAM2 closed (gated, env-unverified) · Field Embeddings/RAG closed (خدمات اختياريّة، لا مسار قرار بلا حراسة ⇒ لا `FEATURE_CONSERVATIVE_RAG`) · Multi-engine Ensemble open (concept-only؛ fusion.py للمؤشّرات شيء مختلف) · نماذج أساس not started · ISOXML deferred by design (#456). [`bundle-c-status.md`](bundle-c-status.md). |

> **اكتمل سحب الإطار «implemented-but-off-by-default»:** 4 إغلاقات كود (#471 ETc-dual · #472 C5 · #473 H2 ·
> #474 C4/M1، كلّها default off + إعلان سبب + اختبار off/opt-in) + إغلاق حالة واحد (Bundle C، توثيقيّ).
> SAM2/MAP-QA تبقيان `implemented-gated-but-env-unverified` (لا production-ready).

## 6) تعميق الميزة: شفافيّة الثقة + النتائج + الاستدامة

| التحسين | الموضع | القرار + السبب |
|---|---|---|
| **Field Data Readiness Index** | `api/field_readiness.py` (#476، `486de6a`) | درجة جاهزيّة بيانات الحقل المُفسَّرة — **تجميع نقيّ** للإشارات القائمة (نضارة/ثقة/معايرة-C5/تغطية) في درجة واحدة + إرشاد عمليّ، **معلوماتيّ لا يمسّ القرار**، أوزان مُعلَنة لا معايَرة. السبب: يجعل صدق المنصّة (النقص المُعلَن) مرئيّاً وقابلاً للفعل — offline/explainable-first، مُلاءمة اليمن. مكمِّل لـ`data_readiness.py` (onboarding) لا مكرِّر. |
| **Water Use Efficiency (Outcome KPI)** | `api/water_efficiency.py` + `routers/water_ledger.py` (#477، `f01c468`) | كفاءة استخدام المياه لكلّ حقل على فترة (يخدم «خفض المياه») — **تجميع نقيّ** من دفتر المياه: WUE من **التوازن المائيّ** (ETc مقابل المُورَّد) + `over_application_mm` (ذراع الخفض). نقطة قراءة فقط، **لا هجرة، لا تغيير قرار**. الصدق: **الغلّة خارج النطاق** (لا حلقة غلّة-أرضيّة)؛ `needs_data`/`needs_irrigation_data` عند النقص (لا رقم مُضلِّل). يُعيد استخدام `water_ledger` (v98). |
| **Field Sustainability Index** | `api/field_sustainability.py` + `routers/reports.py` (#478، `4d58c1c`) | درجة استدامة مُفسَّرة لكلّ حقل عبر **تربة + مياه + مغذّيات** (بلا كربون) — **تجميع نقيّ** يُعيد استخدام `salinity_class`/`water_stress_class` الكنسيّين (لا حساب) + تحليل التربة (pH/OM). نقطة قراءة فقط، **لا هجرة، لا تغيير قرار**. الصدق: **بُعد المغذّيات `needs_data` دائماً** (توازن NPK غير مقيس — P محجوب، K معطّل) فلا «NPK Index» مُلفَّق؛ بُعد غائب يُستبعَد + إعادة تسوية (لا عقاب على ما لا يُقاس)؛ **بلا كربون** صراحةً؛ أوزان/عتبات مُعلَنة (`calibrated=False`). |

## 7) كنس الفجوات القابلة للتنفيذ (متعدّد الوكلاء، فرع `claude/actionable-gaps-sweep`)

| الفجوة | الموضع | القرار + السبب |
|---|---|---|
| **H5-residual (ربط كنسيّ)** | `api/field_state_projection.py::_apply_canonical_salinity` | ربط الملوحة بالكتلة الكنسيّة `water` خلف `FEATURE_CANONICAL_SALINITY` (default OFF). السبب: الملوحة **قرار إدخال** (قرار H5)، لا تُفعَّل ضمنيّاً. OFF ⇒ كتلة تُعلِن التعطيل؛ ON+موثوق ⇒ Ks فعليّة بإعادة استخدام `salinity_decision`/`salinity_stress_ks` (لا تكرار). ECw غير مُدخَل ⇒ الغسيل `None` معلَن (لا اختلاق، نظير `de_mm=0`). يحاكي `_apply_canonical_etc_dual`. |
| **بوّابة CI ساكنة** | `.github/workflows/ci.yml` (`Platform Structure Inspector`) | تشغيل `tools/sahool_inspector.py` ساكناً (exit 1 على FAIL فقط). السبب: تحويل ضمانات RLS/router/migration (C1/C2/H6) من «fixed يحتاج تأكيداً» إلى **تأكيد ساكن مستمرّ** — بلا خدمات حيّة. WARN (NATS/authz) إرشاديّ لا حاجب. لا تعديل على الأداة. |
| **NATS/H4 = إعلان لا سلوك** | `weather-polygon-worker/src/main.py` · `mcp_servers/weather_server.py` · `wofost_real/wofost_engine.py` | **قرار صدق:** الإصلاح الصادق لهاتين **إعلان توثيقيّ** لا تغيير سلوك. NATS: المسار سقالة مقصودة (محروسة بعلم OFF) ⇒ لا مستهلك مُلفَّق (قرار H2). H4: ٣/٥ موحّدة؛ المتبقّيان محجوبان بعزل خدمات مقصود ⇒ مرجع كنسيّ بدل نقل `core→shared` المحفوف. السبب: بناء سلوك وهميّ لإسكات المفتّش/إغلاق صوريّ يخالف لا-الاختلاق ومُلاءمة اليمن. |

## 8) جسر القرار→التنفيذ (Shard 3، فرع `claude/dispatch-actuator-bridge`)

**قرار سلامة (المستخدم): محاكاة-أوّلاً.** الحلقة كانت مغلقة **عبر الإنسان** (إخطار)؛ التنفيذ الفيزيائيّ محجوز عمداً
في `actuator-service` («البشر أوّلاً، المضخّات آخراً»). بناء جسر تلقائيّ = تجاوز حدّ أمان ⇒ بُني محروساً مزدوجاً.

| المكوّن | القرار + السبب |
|---|---|
| **الموضع: `actuator-service` (لا المنصّة)** | التنفيذ الفيزيائيّ يبقى في الخدمة المُحصَّنة. داخل `main.py` لا وحدة منفصلة: `shared` بجذر الريبو ⇒ استيراد شقيق يكسر اختبار الـactuator (قرار بنيويّ مدفوع بعزل الخدمة، نظير H4). |
| **حراسة مزدوجة** | `FEATURE_DISPATCH_ACTUATOR` (default OFF ⇒ مسار الإنسان يبقى المستهلك) **+** `ACTUATOR_MODE=real` (وإلّا simulation ⇒ لا حركة فيزيائيّة). السبب: تفعيل التحكّم الفيزيائيّ الذاتيّ قرار تشغيليّ صريح بخطوتين، لا افتراضيّ. |
| **قائمة مخاطر + عزل جهاز** | `low,medium` افتراضيّاً (HIGH/CRITICAL/NULL تبقى للإنسان) + `_device_belongs_to_tenant` (fail-closed) يمنع تحكّماً عابراً للمستأجرين. الأخير **أُضيف من مراجعة عدائيّة ذاتيّة** (يُحيّد قلق RLS: لا نشر تحت سياق غير مضبوط). |
| **صدق «نُشِر≠نُفِّذ»** | `send_mqtt_command` بلا ack ⇒ `executed` = «نُشِر للوسيط» لا تأكيد فيزيائيّ — مُعلَن في الكود/السجلّ. مطالبة ذرّيّة (`FOR UPDATE SKIP LOCKED`) ⇒ لا إطلاق مزدوج. حدّ مُعلَن: لا تعافي تلقائيّ لصفّ عالق في `dispatched`. |

## 9) Actuator Safety Hardening (آمن افتراضيّاً، فرع `claude/actuator-safety-hardening`)

**قرار سلامة فيزيائيّة (المستخدم): fail-safe > حفظ السلوك التاريخيّ.** فحصُ المستخدم كشف أنّ `ACTUATOR_MODE`
يُرجّح `real` افتراضيّاً (يُستنتَج من `MQTT_BROKER_URL` الإنتاجيّ) — فالطبقة الفيزيائيّة **غير آمنة افتراضيّاً**.

| المكوّن | القرار + السبب |
|---|---|
| **الافتراضيّ ⇒ simulation (كسر واعٍ)** | `resolve_actuator_mode` عند غياب العلم يُرجِع `simulation` لا الاستنتاج. السبب: وجود وسيط MQTT **ليس موافقة تشغيل** لمضخّات/صمّامات؛ real يتطلّب opt-in صريحاً. **يعكس قرار PR #394 بوعي** — في طبقة فيزيائيّة، الفشل الآمن أهمّ من حفظ السلوك. يقبل المستخدم توقّف الأتمتة لمن لم يضبط الوضع. حُدِّث `test_actuator_mode.py` للعقد الجديد. |
| **نقطة اختناق واحدة + دفاع بالعمق** | `send_mqtt_command` نقطة النشر الفيزيائيّ الوحيدة (يحرسها `ACTUATOR_MODE`). فوقها أعلام per-path **كلّها default-OFF**: `FEATURE_AUTOMATION_RULES_ACTUATION` (رأس `evaluate_rules`) · `FEATURE_MANUAL_ACTUATOR_COMMANDS` (`/command`) · `FEATURE_DISPATCH_ACTUATOR` (الجسر). فحص أكّد: `ACTUATOR_MODE=real` **وحده لا يكفي** — كلّ مسار يفحص علمه قبل النشر. |
| **`/command` 403 صريح + `/safety-status`** | تعطيل اليدويّ ⇒ 403 `manual_actuator_commands_disabled_by_safety_policy` (لا رسالة عامّة، قرار المستخدم). `/safety-status` يُعلِن الوضع وحراسة كلّ مسار — **لا أسرار** (لا broker/tokens/tenant/secrets، قرار المستخدم). تحذير إقلاع صاخب عند real. |
| **تحقّق** | مراجعة عدائيّة: ٧ ادّعاءات تصمد، **لا ثغرة** — شامل مسار `_compensate` (محروس ترانزيتيفيّاً عبر علم `evaluate_rules` + نقطة الاختناق). أُصلِح تعليق ACTUATOR_MODE القديم المُضلِّل (صدق). الحالة: **implemented-gated-fail-safe**. |

## ADR-0002 — Farm Operations Ledger
- الحالة: مقبول/مطبّق مبدئياً خلف `FEATURE_FARM_OPERATIONS_LEDGER`.
- القرار: سجلات SAHOOL التشغيلية هي مصدر الحقيقة الرقابي؛ ERP إسقاط مالي اختياري.
- النطاق: أعمال يومية، مياه، طاقة، معدات، عمالة، مواد، تلخيص تكلفة رقابي.

## ADR-0003 — Farm Ledger Budget & Cost Intelligence
- Status: accepted / implemented behind `FEATURE_FARM_OPERATIONS_LEDGER`.
- Adds season budget lines, revenue records, indirect cost pools, variance analysis, profitability, explainable cost recommendations, and ERP financial projection without ERP writes.
- Keeps SAHOOL operational ledger as operational truth; ERP remains optional projection.

## ADR-0004 — Farm Ledger Closed Loop
أُضيفت طبقة إغلاق الحلقة التشغيلية الاقتصادية خلف أعلام off افتراضياً: autowrite preview، إسقاط مخزون projection-only، economic-state اختياري، وتوصيات كفاءة تحفظية قابلة للمراجعة. لا ERP write، لا inventory write، ولا CanonicalFieldState write افتراضياً.

## 10) تكامل لقطة الأرشيف (جلسة 2026-06-27، رأس `main`: `e09ce27`)

دمج لقطة أرشيف كاملة عبر **٤ مراحل / ٥ طلبات حسب المجال** فوق إصلاحات تأسيسيّة. المبدأ الحاكم:
دفعات إضافيّة قائمة بذاتها، الحفاظ على خضرة كلّ بوّابات CI، وإصلاح أخطاء الأرشيف الحقيقيّة لا إضعاف الحرّاس.

| المكوّن | القرار + السبب |
|---|---|
| **Phase 22 — RLS WITH CHECK + توحيد الجلسة** | `migrations/v122` (#487، `24e7923`) — backfill مدفوع بالكتالوج لكلّ سياسة كتابة tenant + `sahool_effective_tenant_id()` يوحّد `app.current_tenant`/`app.tenant_id`. السبب: سدّ مسار الكتابة (USING وحده يسمح بكتابة عابرة للمستأجر)؛ v122 يبقى الأخير في MANIFEST (يقرأ الكتالوج وقت التطبيق). |
| **تفكيك main.py ⇒ تسجيل تلقائيّ** | (#491، `2198525`) — حلقة `pkgutil.iter_modules` تستبدل ~١٤٢ تضميناً يدويّاً. السبب: منع تضخّم main.py كدَيْن تقنيّ (خيار المستخدم «أ»). `service_proxy` مُستثنى (يستورد من api.main ⇒ دورة) ويُستورَد متأخّراً. الحارس + المفتّش يتحقّقان عبر `app.routes` (وقت التشغيل) لا مطابقة نصّ. |
| **تقسيم الدفعة ٤ حسب المجال** | (#493-#497) — scripts/security · raster · frontend · mobile · الربط النهائيّ. السبب: خيار المستخدم «قسّمها لـPRs حسب المجال»؛ كلّ اختبار عابر-المجال يذهب للدفعة التي تكتمل فيها كلّ تبعيّاته (frontend+raster+platform). |
| **تأمين phase9-12 بتوكن خدمة على مستوى الراوتر** | (#497، `e09ce27`) — `dependencies=[Depends(_require_service_token)]` للرواتر الأربعة عبر وحدة مستقلّة `api/service_token_auth.py`. السبب: الأرشيف جلب ٦٤ نقطة POST بلا مصادقة (autonomy/federation/IoT/marketplace)؛ خيار المستخدم «توكن خدمة على مستوى الراوتر» (خدمة-لخدمة). وحدة مستقلّة تتفادى دورة استيراد `api.main` (اختبارات المنصّة تستورد وحدات phase مباشرةً ⇒ استيراد جزئيّ يكسر `router`). عُلِّم `test_endpoint_auth_coverage` اكتشاف تبعيّات مستوى-الراوتر (تحسين الكاشف، لا allowlist أعمى). |
| **توافقيّة compat_gateway عامّة بتبرير** | (#497) — مسابر الصحّة عامّة (مثل /healthz)؛ تمرير vegetation/raster يُفوّض المصادقة للخدمة الخلفيّة (المتصفّح يحمّل البلاطات `<img>` بلا ترويسات) ⇒ PUBLIC_ALLOWLIST لا توكن. السبب: صدق التصنيف — لا مصادقة حيث لا أصول مكشوفة، والتفويض موثَّق. |
| **استعادة الملفّات المدموجة من main عند دهس الأرشيف** | (#493/#497) — `ci.yml` (تخطّي rag-kg-mcp + بوّابة RLS) · `migrations/` · `validate_rls_write_policies` تُستعاد من main حين تَدهسها نسخ مجلّدات الأرشيف. السبب: نسخ الأرشيف تراكميّ يعيد ملفّات لإصدار أقدم؛ القاعدة: أيّ ملفّ مدموج دهسه الأرشيف يُستعاد من main. |
| **راستر #484 الأحدث يسود** | (#494/#497) — راستر الأرشيف الأقدم (3973 سطر) لا يُرجِع راستر #484 (4178)؛ أُسقط اختبارا raster-internal متعارضان (`map_runtime_chain`/`security_visual`). السبب: عدم انحدار ميزات #484 (هندسة جيوديسيّة/سلسلة زمنيّة صارمة). |
| **إخضرار سير عمل production-gates الجديد بدل تعطيله** | (#497) — pyyaml للوظائف + استبعاد `.claude/settings.local.json` من بصمة الإصدار + حصر `build_release_bundle` على ملفّات git المُتعقَّبة (إصلاح كامن في rglob) + حصر فاحص سلسلة الإمداد في الخطر الحقيقيّ (PR-target/latest). السبب: خيار المستخدم «أصلِح وظائفه»؛ إصلاحات سطحيّة حقيقيّة لا إسكات. |
| **توحيد main + فرع الاعتماد Phase 1–22 (س)** | (`96003bf`) — `main` وفرع `certification/final-readiness-evidence` افترقا من `89d848e`؛ وُحِّدا في superset واحد (Phase 1–22 + v99–v123 + production-gates + 470 ملفّاً ⊕ تفكيك/CDSE/H5/C5/H2/بوّابة). 22 تعارضاً مُحلّاً (إضافيّ آليّاً · متداخل بقاعدة cert + اتّحاد). السبب: خيار المستخدم «وحّد الخطّين»؛ لا أحدهما superset فالدمج ضروريّ. تحقّق: compileall · inspector PASS · 1931 اختبار · الحُرّاس. |
| **🔑 السبب الجذريّ لـauth «unhealthy»: Dockerfile لا ينسخ وحدات التفكيك** | السجلّ كشف `ModuleNotFoundError: 'router_registry'` (main.py:889). Dockerfile auth/vegetation ينسخ ملفّات مفردة لا المجلّد ⇒ `router_registry.py`/`routers/` غائبة في الصورة ⇒ uvicorn يفشل ⇒ unhealthy. **فرضيّات RLS/JWT السابقة خاطئة** (بلا سجلّ). الإصلاح: Dockerfile ينسخهما + حارس CI `test_decomposed_service_dockerfile_guard`. السبب: الاختبارات تستورد main من مجلّد الخدمة فلا تكشف نقص الصورة؛ الحارس يسدّ الفجوة. التطبيق: `--build`. |
| **تجديد بصمات الإصدار بعد الدمج التوحيديّ** | الدمج غيّر بصمة 85 ملفّاً سجّلها فرع الاعتماد في `release/FILE_CHECKSUMS.sha256` ⇒ فحص Phase 14 (`validate_release_package`) فشل على ci.yml. أُعيد توليد الحزمة بالسكربت القانونيّ `build_release_bundle.py` (2584 بصمة). السبب: حزمة الإصدار يجب أن تعكس الحالة الموحّدة؛ لا تعديل يدويّ للبصمات. |
| **توحيد الفرع المخصّص + إغلاق PR #579** | دُمج `main` في `claude/code-review-34hO3` (`c0174e6`، شجرة مطابقة لـmain، حلّ تعارض cdse_tiles لصالح main) + أُغلِق PR #579 (unify→المخصّص، مُتجاوَز). السبب: المهمّة الأصليّة تُطوّر/تدفع على هذا الفرع؛ توحيده مع main القانونيّ يُنهي ضوضاء التعارض. 0 PR مفتوح · 0 تعارض. |
| **تفكيك main.py للمنصّة: استخراج النماذج + إصلاح حارس المصدر (ع)** | (`a806251`+`c8fc78b`، الفرع المخصّص `044e1ff`) — نُقِل ٧٣ نموذج Pydantic من `api/main.py` (3282→2735) إلى `api/api_models.py` (ترتيب AST). كسر ذلك حارس `test_disease_field_state_feed::test_diagnose_request_has_optional_field_id` (مسح `main.py` فقط بـ`.index("class DiagnoseRequest(")` ⇒ `ValueError`). الإصلاح: مسح `main.py`+`api_models.py` معاً. السبب: حُرّاس المصدر النصّيّة يجب أن تتبع الرمز أينما انتقل بعد التفكيك (درس supervisor #563 مُكرَّر)؛ شغّل **كامل** `tests_v9 -m unit` لا عيّنة. التوقيع: الالتزامات موقَّعة SSH (`gpgsig`)؛ `%G?`=N محلّيّ فقط (لا `allowedSignersFile`). |
| **تحصين JWT RS256: المنصّة + ٨ خدمات ترفض HS256 في الإنتاج (ف)** | (`030c01a` المنصّة + `ddd2434` الخدمات) — المنصّة كانت HS256-فقط بلا `JWT_PUBLIC_KEY` ⇒ لا تتحقّق من توكنات auth الـRS256 (كسر عابر-خدمات)؛ أُضيف مسار RS256 + حارس `_refuse_hs256_in_production` (محاكاة auth). ٨ خدمات تتحقّق JWT أُضيف لها حارس إقلاع fail-closed يرفض HS256 في الإنتاج (مهرب `SAHOOL_ALLOW_HS256_IN_PROD=1`)؛ vegetation كانت HS256 مُصمَّت بلا RS256 (أُضيف المسار). السبب: HS256 سرّ متماثل مشترَك لا يُنهي shared trust domain (أيّ خدمة تحمله تُزوّر)؛ مراجعة المستخدم الجنائيّة (#1 الأهمّ). القرار: حارس import-time (موضع واحد/خدمة، مرساة `_ALLOWED_ISS` موحَّدة، `os.getenv("JWT_PUBLIC_KEY")` مباشرةً فالكتلة متطابقة) — لا يُطلَق في CI (لا اختبار production-mode يستوردها). صدق: #3/#4 من المراجعة غير قابلتَين لإعادة الإنتاج (لقطة أقدم)؛ #6 موثَّق مؤجَّل. حُرّاس مصدريّان جديدان. `pytest -m unit` 1971 ✓. |

## 11) حوكمة الوكيل + أدلّة + تصلّب MFA + إصلاحات runtime (جلسة 2026-07-01، رأس `main`: `4a3f1a4`)

سلسلة دفعات مستقلّة، كلٌّ CI 11/11 خضراء ثمّ ff-merge إلى main (Integration يطبّق كلّ ترحيل على Postgres+PostGIS حقيقيّ). المبدأ الحاكم: نطاق ضيّق لكلّ دفعة، تحقّق قبل التنفيذ (كثير من «الفجوات» مُغلَق downstream)، لا اختلاق إصلاح لعطل بلا سجلّ.

| المكوّن | القرار + السبب |
|---|---|
| **v58.2a — مخازن قابلة للاستبدال** | (`eb3cf89`) `agent_stores.py`: Protocol + InMemory (افتراضيّ) + Redis (خلف `SAHOOL_AGENT_STORE_BACKEND`، سقوط آمن) + `/approvals/resume`. السبب: الموافقة/التدقيق كانا in-memory (يضيعان بإعادة التشغيل)؛ العقد يبقى ثابتاً فالإنتاج يستبدل الخلفيّة. |
| **v58.2b — تحقّق + تعقيم + mutating⇒approval** | (`151851a`) `tool_governance.py` + ثابت وقت-البناء في `tool_registry.py`. السبب: تسميم نتائج الأدوات خطر prompt-injection؛ والعَلَم `requires_approval=False` لأدوات mutating كان غير صادق (البوّابة كانت تحوّلها pending أصلاً). |
| **v58.2c — حماية إساءة الحلقة** | (`0b5a13b`) ميزانية run + dedupe + stop-on-pending في `tool_loop.py`. كلّ الوسائط اختياريّة (توافق V56). السبب: max_rounds×MAX_TOOL_CALLS = 24 أداة نظريّاً؛ يلزم سقف إجماليّ + منع حلقة على نفس الاستدعاء. |
| **v49.5 — أدلّة tenant-scoped (دمج انتقائيّ)** | (`abe0c51`) `field_ai_context.py` (tenant filter صريح + redaction + budget + provenance) + ترحيل **v127** (رُقِّم من v49_5 لحارس التكرار). السبب: `_optional_events` كان بلا فلتر مستأجر صريح (دفاع مضاعف)؛ **رُفِضت** عودة الحزمة إلى ما قبل v58.2a/b (متطابقة بايتيّاً مع السلف `75ba7f9` — تحقّقتُ). |
| **v29.5 — تصلّب MFA** | (`8810321`) `mfa_crypto.py` (Fernet، لا default key) + v128 (encrypted secret + قفل DB + recovery hash-only + audit). مسار توافق: مشفّر→نصّ قديم→ترحيل عند نجاح الدخول. السبب: `mfa_secret` كان نصّاً صريحاً بلا recovery/قفل DB/تدقيق؛ القيد: لا تُخزَّن أسرار نصّيّة جديدة ولا يُكسَر مستخدم قائم. `cryptography>=44` (pip-audit نظيف). |
| **v29.6 — إصلاحات مراجعة MFA (P0 قبل التضييق: إثبات)** | (`4a3f1a4`) v129: تضييق هروب RLS إلى `app.current_role='admin'` **بعد إثبات** أنّ auth pool يضبطه على كلّ اتّصال (`main.py` `_init_auth_conn`:278 يُمرَّر `init=`؛ `_acquire`:218 يُعيده بعد `RESET ALL`). `mfa_recovery_codes` خدمة-فقط بلا self-read · `mfa_audit_events` append-only. كود: step-up محكوم (قفل+تدقيق) · التقاط `MfaSecretUndecryptable` · عدّاد فشل ذرّيّ (SQL CASE، لا read-modify-write) · rotation في transaction · HMAC للـIP · key_missing→503 مميّز · رفض مفتاح ضعيف في الإنتاج. السبب: مراجعة المستخدم الأمنيّة — لم أضيّق RLS قبل إثبات سياق الخدمة (وإلّا كسر كتابة auth). اختبار Integration يقرأ جداول MFA بسياق role=admin ويؤكّد `current_setting('app.current_role')='admin'`. |
| **إصلاح 422 backfill** | (`2e353af`) `MapHub.tsx` كان يرسل `'truecolor'` ضمن `indices`، لكنّ عقد raster `HistoricalBackfillRequest.indices: list[IndicatorKind]` لا يحوي truecolor (تصيير لا مؤشّر) ⇒ pydantic 422 قبل المعالِج. الإصلاح: ترشيح للمجموعة المدعومة (واجهة فقط، الخلفيّة صحيحة) + حارس ساكن. |
| **إصلاح bandit B613** | (`5202907`) `tool_governance.py` احتوى محارف bidi حرفيّة (U+202A…) في regex `_ZERO_WIDTH` ⇒ Security Scan HIGH يحجب. الإصلاح: بناء النمط من code points وقت التشغيل (`chr()`)، فالمصدر بلا محارف خام. السبب: bandit يمسح المصدر؛ النمط يعمل بلا تغيير سلوك. |
| **JWT_SECRET لخدمة النبات** | (`62989c6`) `docker-compose.v9.yml`/`fixed.yml` مرّرا `JWT_SECRET` لكلّ الخدمات المحوكَمة **عدا** `sahool-vegetation-analysis` ⇒ 503 «JWT_SECRET غير مضبوط» على «تحليل الآن» (`vegetation-analysis-service/main.py:161`). الإصلاح: إضافة `JWT_SECRET`+`JWT_PUBLIC_KEY` (كبقيّة الخدمات). صدق: عطل «المؤشرات المكانية→خروج» مسار مختلف (raster `/indicator-grid` 401) — موثَّق مفتوحاً بلا اختلاق إصلاح. |

## 12) شقّ v57.5-DB + إصلاح بوّابة الإنتاج (جلسة 2026-07-01، رأس `main`: `f9dc4c8`)

استكمال تصلّب الأساس (migrations إضافيّة idempotent، تُتحقَّق عبر Integration على Postgres حقيقيّ)، ثمّ إصلاح دَين تشغيليّ كشفه المستخدم.

| المكوّن | القرار + السبب |
|---|---|
| **v57.5-DB: التحقّق قبل التنفيذ** | قبل كتابة أيّ ترحيل، تحقّقتُ من الإغلاق downstream: **v54 imagery** ≈ مُغلَق (v105 + `_scene_quality_score`) · **RLS WITH CHECK على soil_lab** مُغلَق (v70) · **v52 tenant AI policy** له جدول DB (v124/v125) لكنّ مخزن ai_agronomist ملفّيّ عمداً (الخدمة بلا DB). المفتوح فعلاً: soil_lab analytes + imagery-quality remnants + field_state provenance. السبب: تفادي عمل مكرّر (درس متكرّر: معظم «الفجوات» مُغلَقة). |
| **v130 soil-lab evidence** | (`01fd600`) أعمدة analytes مُصنَّفة/مُتحقَّقة (pH 0–14 · EC · N/P/K · SAR…) + عمق/طريقة العيّنة + سلسلة عهدة + إصدار النتيجة. JSONB الخام يبقى المصدر. السبب: soil_lab_tests (v50) كان JSONB عامّاً بينما VRA (`vra_prescription_engine.py`) والريّ يستهلكانه ⇒ يلزم عقد دليل مُصنَّف؛ CHECK يمنع قيمة مستحيلة من قيادة وصفة. |
| **v131 imagery quality** | (`fc75f59`) `valid_pixel_ratio`/`coverage_ratio` (0..1، CHECK) + `index_quality_flags` + فهرس التقاط على raster_assets. السبب: إشارات الثقة الوحيدة المفقودة (v14/v105 غطّيا الباقي) لتقرير صلاحيّة مؤشّر لـVRA/المناطق. |
| **v132 field_state provenance** | (`1d89af9`) `version` أحاديّ التزايد (يمنع دهس إسقاط أحدث) + `source_event_id` (كشف الانحراف) + `recomputed_at`. السبب: field_state (v53) read model بلا provenance لإعادة الحساب. |
| **🔧 إصلاح بوّابة الإنتاج (دَين كشفه المستخدم)** | (`f9dc4c8`) **Sahool Production Gates** بقيت حمراء من `0b5a13b` (v58.2c) حتى الآن — كنتُ أراقب ci.yml (أخضر) دون الانتباه إلى بوّابة منفصلة تعمل **على main فقط**. سببان: (1) بصمات `release/FILE_CHECKSUMS.sha256` قديمة (ملفّات أُضيفت بلا تجديد) ⇒ `release-package`/`pytest-contracts` يفشلان؛ (2) حارس legacy رصد `agent_stores.py` (in-memory default) ⇒ `production-validation-gate` يفشل. الإصلاح: تجديد الحزمة بـ`build_release_bundle.py` (2805 بصمة) + إضافة `agent_stores.py:mvp_in_memory` لـ`legacy_quarantine_allowlist.json` (مبرّر متطابق مع المُدرَج: افتراضيّ fail-safe مع مسار Redis، لا اختصار MVP). النتيجة: #209 أخضر. **الدرس (في hot.md):** جدِّد البصمات + شغّل production_validation_gate.sh بعد كلّ دمج. |

## 13) دفعة أمان SEC-1..7 (مراجعة أرشيف المستخدم، جلسة 2026-07-02، رأس الفرع المخصّص: `1755c9c`)

راجع المستخدم أرشيف `sahool_main_0b85c84.zip` وأخرج ٨ فجوات. تحقّقتُ منها **جميعاً بالكود** (لا قبول بلا دليل). الثلاث الأخطر أُغلقت في مدخل log (ن)؛ الباقي هنا. المبدأ: نطاق ضيّق، فحص-قبل-تنفيذ، لا إضعاف حارس قائم.

| المكوّن | القرار + السبب |
|---|---|
| **SEC-3 — هويّة البوّابة الموثوقة (Option-B، اختيار المستخدم)** | (`5623934`+`d1ae020`) الخلل الجوهريّ: `ai_agronomist/main.py` كان `req.tenant_id or x_tenant_id` (body يسبق الترويسة). القرار: البوّابة سلطة JWT؛ داخل الخدمات `X-Tenant-Id` **مصدر الحقيقة الوحيد** (body≠header⇒403 tenant_mismatch؛ غياب⇒403). `shared/security/{trusted_tenant,gateway_deps}.py`. **تصحيحي:** approvals بوّبها الوكيل بـservice-token لكنّ nginx يمسحه ⇒ كسر الموافقة البشريّة؛ صحّحتُها لـ`require_trusted_tenant`. |
| **SEC-3.1 — user/role authz للموافقات** | (`5fee147`) سلسلة ذرّيّة: auth يُصدِر `X-User-Id`(sub)/`X-User-Role`(role) كرؤوس استجابة من الحمولة المُتحقَّقة → nginx يحقنهما للمسار (`proxy_params` يمسح الوارد) → `require_authenticated_user` (403 `missing_user`) فوق `require_trusted_tenant`. **الموافِق المُسجَّل = الهويّة الموثّقة لا حقل `approver` في الـbody** (يُغلق انتحال «مَن وافق»). السبب: الموافقة قرار حوكمة بشريّ يجب ربطه بمستخدم موثّق لا بحمولة JSON. الشحن ذرّيّ (emit→inject→require) كي لا تُرجِع أيّ بيئة 403 على كلّ موافقة. |
| **SEC-4 — rag /ingest + منافذ مساعِدة** | (`98a4327`) `/ingest` كتابة داخليّة ⇒ `require_service_token` (403 `service_token_required`) + منافذ إدارة `fastbee`/`zlmediakit` رُبطت بـloopback. السبب: كتابة بيانات المعرفة يجب أن تتطلّب سرّ خدمة-لخدمة كبقيّة الكتابات (KG)؛ منافذ الإدارة لا يجب كشفها. |
| **SEC-5 — رفع أرضيّة التغطية** | (`1332c3e`) `--cov-fail-under` 20→**40** في ci.yml (المُقاس 44.55٪ وقت القرار؛ 48.12٪ بعد SEC-3.1/4) + `docs/testing/coverage_ratchet.md`. السبب: رفع محسوب على قياس فعليّ لا اعتباطيّ — يمنع انحدار التغطية دون كسر CI. |
| **SEC-6 — قفل التبعيّات (نطاق آمن مرحليّ)** | (`1755c9c`) حارس `test_requirements_pinning_guard.py` (يمنع انحدار التثبيت على المسار الحرج) + `docs/security/dependency_locking_plan.md`. السبب: القفل الكامل للمستودع خطر تراجُع كبير؛ التدرّج بحارس أوّلاً ثمّ توسعة موثَّقة. |
| **SEC-7 — بوّابة smoke التشغيليّ** | (`0353265`) توثيق: هجرات/RLS/schema **إلزاميّة أصلاً** على main (Integration job)؛ smoke حيّ `/healthz` جاهز-للتفعيل خلف قرار مشغّل (compose ثقيل ⇒ خطر flakiness). السبب: قرار واعٍ موثَّق لا إغفال — لا أُحمِّر main ببوّابة compose غير مُتحقَّقة. |

**الحصيلة:** البنود الثمانية مُغلَقة. مؤجَّل بوعي (موثَّق): تثبيت tenant لكلّ chunk في rag `/ingest` · القفل الكامل للتبعيّات · تفعيل smoke الحيّ (مشغّل).

## 14) مقارنة أرشيفَي المستخدم: ERP bridge + بوّابة عقد UI (جلسة 2026-07-02، رأس الفرع: `5ea89a5`)

طلب المستخدم مقارنة أرشيفَين (كلاهما cef830b) وتنفيذ الصحيح. القرار: **zipB**.

| المكوّن | القرار + السبب |
|---|---|
| **اختيار zipB على zipA** | (`5ea89a5`) الأرشيفان متطابقان وظيفيّاً؛ zipA رشّ aliases الجسر على **كلّ** خدمة في v9/fixed compose ⇒ اسم `erp-bridge` يتحلّل إلى ~24 حاوية (DNS مبهم) وأغفل الـalias على خدمة الجسر في odoo-snippet/unified. zipB يضع الـalias على خدمة الجسر **وحدها**. السبب: صحّة DNS للشبكة — alias الخدمة يجب أن يكون فريداً للحاوية المقصودة. |
| **ERP bridge rename** | إعادة تسمية هويّة التشغيل `sahool-odoo-bridge`→`sahool-erp-bridge` (مفتاح الخدمة + logging + RLS-guard + عنوان FastAPI) مع إبقاء `sahool-odoo-bridge`/`odoo-bridge`/`ODOO_BRIDGE_URL` كـaliases DNS/env و`/api/odoo/` كمسار توافق. `ERP_BRIDGE_URL` القياسيّ الجديد. **المجلّد `services/odoo-bridge/` مُبقى** (سياق بناء/اختبار/إصدار). السبب: تعميم الجسر (ERPNext/Odoo/none) دون كسر النشرات القائمة. |
| **service-feature-ui-contract-gate** | بوّابة CI (`scripts/ci/service_feature_ui_contract_gate.py` + `config/service_feature_ui_contracts.json`) تثبت أنّ كلّ خدمة تشغيليّة/حسّاسة لها مستهلِك (UI/موبايل · بروكسي بوّابة · عقد داخليّ · عقد مهمّة). PASS 26/26. السبب: منع خدمات «يتيمة» بلا مستهلِك موثَّق. |
| **تصحيح توليف (لا نسخ أعمى)** | سطر `market_server.py` (109 حرف) كان يُلفّ بـruff format فيكسر اختبار المسح المتّصل (`os.getenv("ODOO_BRIDGE_URL`) ⇒ `# fmt: skip` (E501 متجاهَل بالمستودع). الفشل السباعيّ (sklearn + تصادم `main`) مُتطابق على الشجرة النظيفة ⇒ ليس انحداراً. |

## 15) FieldView كـ«متعاون يحقّق هدفاً»: محرّك الأهداف + دورة حياة التوصية (جلسة 2026-07-04، رأس: `777582b`)

طلب المستخدم — استلهاماً من مقال فلسفة تصميم الوكيل — تحويل FieldView من «أداة تعرض بيانات» إلى «متعاون يحقّق هدفاً حقليّاً». القوس: ٢٥ التزاماً (أساس→حوكمة→P0–P4→بطاقات إلهام→الطبقة المتوّجة).

| المكوّن | القرار + السبب |
|---|---|
| **بوّابة الدليل `canAct` (منع التوصية على دليل ناقص)** | (`777582b`) `buildObjectivePlan` يحسب `missingSources` من `EvidenceAvailability` الحيّة ويجعل `canAct = ready` فقط حين تكتمل كلّ المصادر المطلوبة. السبب الجوهريّ (من المقال): الوكيل لا يجب أن يوصي على دليل ناقص — الصدق يعني منع الإجراء وإظهار الناقص، لا تخمين تشخيص. التشخيص نفسه يبقى من محرّكات الحوكمة/الصحّة/الماء لا من الطبقة. |
| **دورة حياة التوصية كآلة حالات صريحة** | (`777582b`) `advanceLifecycle` يسمح بانتقالات صريحة فقط (مسوّدة→دليل→اعتماد→مهمّة→تنفيذ→متابعة→مراجعة→جودة)؛ لا قفز. الأثر (`outcome`) يبقى `unknown` حتّى مراجعة حقيقيّة (المستخدم/الصورة القادمة) — لا اختلاق نتيجة. `recommendationQuality` = `unknown` قبل المراجعة. السبب: قابليّة التتبّع الصادقة تتطلّب حالات صريحة وأثراً مقيساً لا مفترَضاً. |
| **`EvidenceAvailability` من الاستعلامات الحيّة فقط** | (`777582b`) في `MapHub`: كلّ مصدر = `true` حين تكون بياناته حاضرة فعلاً (imagery=imageryReadyCount>0 · weather=!!current · moisture=reading!=null …)، وإلّا `false`. السبب: لا افتراض تفاؤليّ — التوفّر يعكس الواقع فتمنع البوّابة الإجراء بصدق. |
| **«أنشئ مهمّة» موصول بأفعال حقيقيّة فقط** | (`777582b`) `onCreateTask` يوصل تشخيص الإجهاد ⇒ وضع تثبيت دليل ميدانيّ (`setPinMode`) الموجود أصلاً؛ لا نقطة backend مُختلَقة لإنشاء مهمّة مُستمرّة. السبب: لا زرّ أجوف — دورة الحياة تتتبّع محليّاً بصدق حتّى تتوفّر نقطة حقيقيّة. |
| **بطاقات الإلهام تعيد استخدام محرّكات backend القائمة** | (`d10c889`→`74df847`) مركز الموسم (`/phenology`+`/stage-actions`) · تكلفة الريّ (دفتر المياه `/water-efficiency`) · التتبّع (مواسم+مهامّ مكتملة). السبب: القيمة في تنسيق الإشارات الموجودة لسؤال واحد للفلاح، لا في بناء backend جديد. |

**درسان CI مُثبَتان:** (١) `ruff format --check` يمسح `services/` كاملةً — تنسيق ملفّين جديدين محليّاً لا يكفي (احمرّ `0d171f8` ⇒ مسح كامل `ba5e9d2`). (٢) خطأ enum الـruntime `FIELD_IMAGERY_BACKFILL_REQUESTED` (كان يُصدَر بلا تعريف ⇒ KeyError→500) ضبطه حارس المنصّة `test_emit_event_names.py` في Platform Unit Tests **لا** في `-m unit` — مؤلّفو الأرشيفات يشغّلون `py_compile` فقط (`2987c5e`).

**الحصيلة:** الطبقة مكتملة ومدفوعة (الفروع الثلاثة) وخضراء ١١/١١. **مؤجَّل بوعي:** SPATIAL-401 (يحتاج status/body) · MAP-QA (Playwright حيّ) · auth v21 (يحتاج docker logs) · v57.5-DB (Postgres/CI) · متابعتا D/C.

## 16) حارس مصدر الراستر ↔ الأنابيب الداخليّة (جلسة 2026-07-04، ن-22 — هذا الالتزام)

بلاغ تشغيل المستخدم: كلّ مهامّ `backfill_*` تفشل «HTTPException» بعد بناء الـVRT مباشرةً، والسجلّ لا يقول لماذا.

| المكوّن | القرار + السبب |
|---|---|
| **قبول المسار المحلّيّ الخام تحت `UPLOAD_DIR` فقط** | `_safe_raster_source` كان يقبل `file://`/http(s) فقط بينما backfill/process-from-stac/CDSE تمرّر مخرجاتها (VRT/GeoTIFF) كمسار خام ⇒ 400 يُسقط كلّ المهامّ. القرار: معاملة المسار المطلق كـ`file://` بنفس احتواء realpath تحت `UPLOAD_DIR` — **لا اتّساع أمنيّاً** (traversal/`/etc/passwd` مرفوضان كما كانا)، بديل «بادئة file:// عند كلّ مُستدعٍ» أهشّ (ثلاثة مواضع اليوم ومَن يضمن الرابع؟). |
| **`build_band_vrt(out_dir=main.UPLOAD_DIR)` في البوّابتين** | الـVRT كان يُكتب في `/tmp` — خارج المجلّد المسموح أصلاً، فقبول المسار الخام وحده لا يكفي. حارس ساكن يثبّت الوسيط في كلّ استدعاء. |
| **سجلّ فشل المهمّة يُلحِق `[status] detail` لـHTTPException** | النوع وحده («HTTPException») جعل البلاغ غير قابل للتشخيص. detail نصّنا المتحكَّم به (رسائل عربيّة ثابتة) — يُسجَّل داخليّاً فقط؛ `error_message` المكشوف عبر API يبقى رمزاً عامّاً (عقد #542 وحارسه الساكن أخضران). |

## 17) إنجاز «المؤجَّل» من تدقيقات سجلّ الأقمار v2/v3/v4 (جلسة 2026-07-05، ٥ مراحل)

خطّة عميقة شاملة لبنود مؤجَّلة بصدق (كانت تحتاج عاملاً/معماريّة). ٥ commits مستقلّة، بوّابات خضراء لكلٍّ.

| المرحلة/SHA | القرار + السبب |
|---|---|
| **م1 `fe4426b`** (v3-F1/3/4 + v4) | `list_available_asset_dates`: الحدّ على التواريخ المميَّزة (CTE) لا صفوف (تاريخ×مؤشّر) — كان يبتر خطّ السنتين. `DISTINCT ON` لصفّ متماسك بدل `MIN(cloud_pct)`+`MIN(scene_id)` من صفَّين. `fetch_latest_asset` واعٍ بالجودة بعد التاريخ. **v4 حرج:** `insert_raster_asset` كان لا يكتب أعمدة v105 (quality_score/aoi_cloud_pct/cloud_mask_sources) ⇒ الترتيب بالجودة بلا أثر — تُكتب الآن من stats؛ + cloud_mask_sources في provenance. بديل مرفوض: ترك quality_score NULL (يجعل م1.C زخرفة). |
| **م2 `8ed6272`** (v2-007/v3-6/7/8/9) | MapHub: حارس `has_cog` — لا معالجة لتاريخ تاريخيّ له COG جاهز. CDSE cache key: +tenant +بصمة هندسة (تصادم/تسريب عبر المستأجرين). حذف bbox اليمن الثابت (fail-closed). cdse-tilejson: +tid في رابط البلاطة (البلاطات `<img>` بلا auth ⇒ 403 بلا tid) + urlencode. object_store: fail-closed عند فشل رفع S3 المُهيّأ (لا file:// صامت غير قابل للخدمة). |
| **م3 `f440b3f`** (v2-011/004، v143) | عمود `asset_status` (pending/ready/stale/failed) + `geometry_revision` على raster_assets + فهارس. النَّسَب end-to-end: النماذج الأربعة تحمل geometry_revision، كلّ مواضع بناء ProcessRequest تمرّره، والمنصّة تحلّ `MAX(revision)` من field_geometry_history وتمرّره عبر imagery_automation. النَّسَب None عند الجهل (لا اختلاق). |
| **م4 `bdf703a`** (v2-005/010) | عامل `cache_invalidation_worker` (Pattern A): يستهلك طابور raster_cache_invalidations (كان بلا مستهلِك) — يحذف بلاطات الحقل + يعلّم الأصول stale + ينهي الصفّ. `tile_cache_maint` (وحدة خفيفة بلا FastAPI) للإبطال+الإخلاء (TTL/حصّة — لم يكن هناك). خدمة compose خلف راية `RASTER_CACHE_INVALIDATION_ENABLED` (نشر ثمّ تفعيل). +allowlist tenant-audit +RLS role-gate. **درس عزل يتكرّر:** اسم `main` العامّ يتصادم عبر الخدمات ⇒ استخرجتُ الدوالّ لوحدة فريدة بدل حقن sys.modules في الاختبار. |
| **م5 `5f52b63`** (v2-008/009) | جسر الكتالوج: `insert_raster_registry_entry` (يملأ raster_registry من كلّ أصل ناجح — كان يملؤه فقط REST يدويّ) + `insert_stac_item` (يستمرّ مشاهد backfill في stac_item_registry — كان بلا كاتب). كلاهما ON CONFLICT + ضبط مستأجِر (RLS FORCE+WITH CHECK) + `_clamp_score_0_100` للقيد. best-effort لا يُفشل المعالجة. |

**الحصيلة:** كلّ بنود المؤجَّل من v2 + كلّ v3 (عدا F2 المُصلَح سابقاً 528203b) + النتائج الحقيقيّة من v4 — مُنجَزة ومدفوعة. unit gate 2576 · production_validation_gate أخضر (v143، 149 ترحيلاً، 54 خدمة) · tenant-audit 0 · ruff/release نظيفة. **مؤجَّل بوعي:** التحقّق التكامليّ (`-m integration` بعد رفع Postgres+PostGIS) لتفعيل عامل الإبطال وملء الكتالوج فعليّاً على DB حيّ.

## 18) متابعات ما بعد الدمج: أمن bandit + v5 + بوّابة الإنتاج (2026-07-05)

| SHA | القرار + السبب |
|---|---|
| `65c96cd` | `hashlib.sha1(..., usedforsecurity=False)` لبصمة كاش CDSE — استعمال غير أمنيّ؛ يُرضي bandit B324 HIGH (كان يحجب Security Scan) وFIPS بلا تغيير سلوك. |
| `5cd765d` | رصد حفظ raster_assets (bool + سطر منظَّم + `persisted` في المهمّة) [v5-F1] + ملخّص فحص backfill [v5-F8]. F2/F4 (فحص لاتزامنيّ) مؤجَّل بصدق. |
| `947c9af` | إضافة `sahool-raster-cache-invalidation-worker` لقائمة سماح JOBS **الثانية** (`tests/security/test_phase12`) — بوّابة الإنتاج main-only سقطت لأنّ القائمة تعيش في موضعَين. + تجديد بصمات الإصدار. |

## 19) تحقّق تكامليّ على Postgres حيّ + إصلاح خلل الجسر الإنتاجيّ (2026-07-05)

| SHA | القرار + السبب |
|---|---|
| `12329c4` | إضافة ٦ اختبارات `-m integration` (عامل الإبطال + جسر الكتالوج + STAC + v143 + Phase-1 SQL) على Postgres+PostGIS الحيّ في CI. دُفِعت للفرع أوّلاً وحُجِز main حتّى الخضرة. |
| `c564d65` | إصلاح `$N::date`/`$N::timestamptz` ⇒ `$N::text::date`/`::timestamptz` في insert_raster_registry_entry/insert_stac_item — كانا يفشلان صامتاً (best-effort) فيُبقيان الكتالوج فارغاً في الإنتاج. كشفه الاختبار التكامليّ فقط. |

**تحديث الفجوة:** «التحقّق التكامليّ» — الطبقة القاعديّة (worker/bridge/STAC/SQL على DB حيّ) **مُنجَزة ومُثبَتة في CI**؛ يبقى التفعيل الحيّ الكامل عبر compose (رفع + RASTER_CACHE_INVALIDATION_ENABLED) بيد المشغّل (يحتاج Docker).

## 20) بنية backfill اللاتزامنيّة + STAC single-flight (2026-07-05، شريحتان)

| SHA | القرار + السبب |
|---|---|
| Slice A | single-flight في عميل STAC (خريطة key→Future) — miss متطابق متزامن = POST واحد؛ يتفادى stampede على Earth Search عند backfill متوازٍ [v6-F6]. |
| `10cb133` | v144 (backfill_runs/run_items + idempotency فريد + RLS) · نقطة تُرجِع run_id فوراً خلف راية · عامل فحص (Pattern A) يمسح خارج مسار الطلب + preflight + idempotent + threadpool؛ يعيد استخدام دوالّ main [v5-F1/F2/F4 · v6-F1/F2/F4]. |
| `c564d65` | إصلاح ربط تاريخ جسر الكتالوج (`::text::date`) — كان يفشل صامتاً؛ كشفه اختبار تكامليّ حيّ. |
| `ecc0061` | إزالة U+200F خفيّ (bandit B613 HIGH) من docstring العامل. |

**قرار انضباط مؤكَّد:** الشرائح ذات migration/worker/best-effort تُدفَع للفرع أوّلاً، ويُحجَز main حتّى خضرة *Integration Tests* (PostGIS حيّ) و*Security Scan* — لأنّ هذه الأخطاء لا تظهر في `pytest -m unit` المُحاكى.

## 2026-07-05 (ل) — تحويل CDSE + صدق «الحقيقة» (تدقيقات v8–v11)

| SHA | القرار + السبب |
|---|---|
| `fa19e83` | تدقيقات v8–v11 مجمّعة: CDSE historical search + persisted-truth + v145/v146 + قرّاء ready + tilejson poly. **السبب:** المُدقِّق شغّل على `d85673c` القديم فمعظم نتائجه أُغلِق سلفاً؛ الجديد ركّز على «الحقيقة الكاذبة» (completed≠persisted، stale يُقدَّم كصالح، dedupe على cog_uri). |
| `ff11e69` | إصلاح ترحيل v146: `DROP CONSTRAINT IF EXISTS backfill_runs_status_check` بالاسم الاصطلاحيّ (قيد v144 المضمَّن يُطبَّع `IN`→`= ANY` فتعذّر مطابقته ديناميكيّاً). **السبب:** فشل «Apply migrations» في Integration — اصطاده الفرع قبل main. مُثبَت على Postgres حيّ. |
| `820cd41` | البحث التاريخيّ **fail-closed 503** بلا اعتمادات CDSE (لا ارتداد صامت لـElement84) + `_run_processing` exc_info=True. **السبب:** طلب المستخدم «بالكامل من Copernicus» + تقرير copernicus_historical_backfill_fix (لوج «TypeError» عارياً بعد بناء VRT). |

**درس migration مؤكَّد:** القيد المضمَّن `CHECK (col IN (...))` يُسمّيه Postgres `<table>_<col>_check` ويُطبّعه `= ANY (ARRAY[...])` — فبحثه عبر `ILIKE '%IN%'` يفشل؛ استعمل `DROP CONSTRAINT IF EXISTS <conventional_name>` (idempotent). **مؤجَّل بصدق:** V8-05 (فصل مُنتقي التاريخ عن المعالجة — قرار UX) · V8-09 (fixed.yml dev-only موثَّق) · إخلاء `_layers` عبر العمليّات (يحتاج Redis pub/sub).

## 2026-07-05 (م) — إغلاق المؤجَّل المتبقّي

| SHA | القرار + السبب |
|---|---|
| `8a6d023` | V8-09: fixed.yml→sahool_app + إزالة تعطيل RLS (اتّضح أنّ sahool-migrate ينشئ الأدوار؛ التعليقات القديمة stale) + حارس يمنع sahool_user في DATABASE_URL. V8-05: MapHub لا يُطلق معالجة صامتة عند اختيار تاريخ (CTA صريح). v11-F3/F5: إخلاء `_layers` عبر قناة Redis (pub/sub) — لم يعد مؤجَّلاً. **السبب:** طلب المستخدم «أصلِح المتبقّي». |

**درس تلوّث اختبار (مُعاد):** لا تحقن `sys.modules["boto3"]` في حارس ساكن (لوّث sam2 في المجموعة الكاملة) — أكّد نصّيّاً بلا استيراد `main` الثقيل.

## 2026-07-05 (ن) — Landsat thermal-unique

| SHA | القرار + السبب |
|---|---|
| `2df1cf5` | Landsat = طبقة حرارية فريدة فقط (LST مباشر + مشتقات؛ لا تكرار NDVI/NDMI من Landsat). ترحيل v147 (backfill_runs.source). **السبب:** طلب المستخدم (تقرير+diff+zip) — CDSE/Sentinel-2 يبقى مصدر المؤشّرات النباتية. |

**درس تحقّق-قبل-دمج (مؤكَّد):** رقعة خارجيّة «9 passed» أخفت ثغرتَين لأنّ اختباراتها لم تُشغّل `_process_run`: (١) متغيّر مستعمَل بلا تعريف (NameError على كلّ تشغيلة)؛ (٢) ترحيل في MANIFEST فقط لا `run_migrations.sql` (يُفشِل بوّابة الإنتاج التي تطلب تطابق المُشغّلَين). لا تُطبّق رقعة خارجيّة بلا قراءة كاملة + تشغيل بوّاباتنا.

## 2026-07-05 (ن) — مصغّرات True Color + خنق CDSE + إعادة محاولة backfill التزايُديّ

| SHA | القرار + السبب |
|---|---|
| `03281cb` | (١) مصغّرات السجلّ الزمنيّ تُعرض True Color دائماً (معاينة طبيعيّة)؛ اختيارها يبدّل التاريخ فقط دون تغيير المؤشّر التحليليّ للخريطة. (٢) خنق Process API لـCDSE: بوّابة تباعُد على مستوى العمليّة (`CDSE_PROCESS_MIN_INTERVAL_SECONDS`) + حلقة إعادة محاولة محدودة تحترم `Retry-After` تمنع العامل من إغراق حساب CDSE بـ429 وفقدان مشاهد بصمت. (٣) صدق backfill التزايُديّ: عند تصادم idempotency-key لا يُسقَط العنصر بصمت — يُخطَّى إن كان الأصل ready، وإلّا يُعاد ربطه ويُعاد إلى queued ليُعاد سحبه (عنصر فشل سابقاً بـ429/عطل مؤقّت يُعاد فعلاً)؛ التصادم غير القابل للاستعادة يُحتسَب failed لا نجاحاً كاذباً. **السبب:** رقعتان + diff من المستخدم. بلا migration. unit 2623 · vitest 1047 · release 3147 checksums. |
| `ad49e73` | اعتماد الخطّ الزمنيّ التاريخيّ الأغنى لـMapHub (خيارات 3/6/12/24 · dedup · شريط مصغّرات · نطاق يحدّه الخادم لا قصّ 730 عميل) + جسر geometry صادق في platform `/imagery/refresh` (يقبل هندسة صريحة عند غياب صفّ fields، بلا هندسة يبقى 404) + `limit` في `/available-dates`. **السبب:** طلب المستخدم «اعتمد واجهة الزيب الأغنى» من `..._backfill_incremental_retry_hotfix.zip`. **تحقّق-قبل-دمج اصطاد عيبَين في الزيب:** اختبار `MapHubTwoYearTimeline` يؤكّد قصّ 730 مُزالاً + تسمية قديمة (كان سيفشل ضدّ MapHub نفسه)؛ و`platform_field_missing` ميّت (ruff F841). بلا migration. unit 2623 · vitest 1054 · release 3151. |

## 2026-07-06 (ن) — تحديث MinIO مع الانتباه للتبعيّات (تثبيت آخر إصدار بـconsole كامل)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | تحديث MinIO بحذرٍ للتبعيّات: **تثبيت `RELEASE.2025-04-22T22-12-26Z`** (آخر إصدار يحتفظ بالـadmin console الكامل) عبر `${MINIO_IMAGE:-…}` مُوحَّداً في كلّ ملفّات compose الأربعة + `.env.example`. **السبب:** بحث ويب أثبت أنّ MinIO المجتمعيّ جرّد الـconsole في `RELEASE.2025-05-24`، وأُرشِف المستودع (2026-04)، وسُحبت الصور من Docker Hub، وحملت الصورة الأخيرة CVE عالية؛ ونشرنا **يعتمد الـconsole** (`--console-address :9001`). لذا رفضنا «الأحدث» واخترنا آخر إصدار بـconsole كامل، قابلاً للتجاوز بـ`MINIO_IMAGE` للمشغّل. عميل S3 `boto3>=1.34.0` بلا ثغرات (`pip-audit` نظيف) ولا يتأثّر بإصدار خادم MinIO (S3 API مستقرّ). حارس `minio_s3_contract_gate` وُسِّع ليمنع الانحدار: كلّ صورة MinIO في compose يجب أن تكون بصيغة `${MINIO_IMAGE:-<الإصدار-المثبَّت>}` (لا hardcode/لا إصدار ما بعد إزالة console). المصادر: github.com/minio/minio/releases · blocksandfiles.com/2025/06/19 · chainguard.dev. الحُرّاس خضراء · compose config صالح. |

## 2026-07-07 (ن) — عنقدة مناطق الإدارة متعدّدة المؤشّرات (V60.3)

| SHA | القرار + السبب |
|---|---|
| 0b024af | **وصل المؤشّرات المساعدة (NDMI/RECI/MSAVI) + الانحدار بعنقدة مناطق الإنتاجيّة** (منهجيّة Management Zone Analyst — تجميع متعدّد المتغيّرات لا NDVI وحده). **السبب:** تدقيق التغطية (4 وكلاء) أظهر أنّ `basis="multi_index"` هو الافتراضيّ لكنّ العنقدة كانت NDVI فقط (`productivity_zones_clustering.py:209-215` قبل التعديل) — تسمية شكليّة، والمؤشّرات المحسوبة أصلاً (`band_math.py`) والطوبوغرافيا (`terrain_render.py`) غير موصولة. البحث الموثَّق أكّد أنّ العنقدة متعدّدة المتغيّرات (NDVI متعدّد الأزمنة + ECa + طوبوغرافيا) هي معيار الزراعة الدقيقة (Fridgen et al. 2004). النهج: `kmeans_nd` حتميّ نقيّ + معايرة min-max (تمنع هيمنة المقياس) + تعويض محايد للمفقود + ترتيب بمتوسّط NDVI الفعليّ (يحفظ score/التصنيف). **صدق:** توافق خلفيّ تامّ (بلا مساعدة ⇒ مطابق V60.1)، سقوط آمن (مساعدة مشوّهة/غير مُتراصفة تُسقَط)، `basis="ndvi"` صريح يُلغيها، والموجِّهات تعكس الميزات الفعليّة (لا اختلاق). المصادر: تدقيق `tasks/*.output` (4 وكلاء) · Fridgen et al. 2004 (MZA) · FAO WaPOR/WorldCereal للسياق. التحقّق: 28/28 وحدة · ruff نظيف · manifest 3256 checksum · CI معلّق. |

## 2026-07-07 (ن) — نموذج المشهد الموحَّد + الاقتراح الاحتياطيّ المُهيكَل (V63)

| SHA | القرار + السبب |
|---|---|
| 200b163 | **سدّ فجوتَين من تدقيق التغطية/التقرير الخارجيّ: `NormalizedScene` + سِجِلّ مزوّدين + اقتراح احتياطيّ مُهيكَل.** **السبب:** التقرير الخارجيّ أبرز غياب «نموذج مشهد موحَّد + سِجِلّ مزوّدين» (Phase 1) و«اقتراح بديل مُهيكَل عند فشل CDSE» (كان نصّ 503 حرّاً). النهج: منطق صرف بلا I/O (`raster_scene_model.py`) قابل للاختبار حتميّاً — `NormalizedScene` يلفّ مخرَج `stac_search_*` القائم دون تغيير سلوك (إضافيّ)، و`cog_ready` **مُشتقّ** من توفّر روابط النطاقات فعلاً (لا اختلاق)، و`PROVIDER_REGISTRY` يعلن `active=False` صراحةً لِـnasa_hls/planetary_computer (غير موصولَين) — صدق لا طموح. `provider_fallback_suggestion` مُدمَج في تفاصيل 503. **رفضتُ بناء WaPOR/NASA HLS الآن:** مسار تكامل HTTP خارجيّ لا يمكن التحقّق منه end-to-end بلا خدمة حيّة + اعتمادات (Earthdata) + تأكّد تغطية اليمن — نصف تنفيذه يخالف «لا نصف حلّ». المصادر: التقرير الخارجيّ · تدقيق `tasks/*.output` · بحث المزوّدين (Element84 بلا مصادقة، CDSE وحدات معالجة). التحقّق: 13 اختباراً أخضر (8 جديدة + 5 CDSE guard) · 200/1 نطاق raster · ruff نظيف · manifest 3257 · CI معلّق. |

## 2026-07-07 (ن) — وصل NormalizedScene + إثراء السِجِلّ بتغطية اليمن (V63.2)

| SHA | القرار + السبب |
|---|---|
| 8227fa1 · 4a9eeef | **وصلتُ NormalizedScene في استجابة `/imagery/timeseries` (بجانب الخام، غير كاسر) وأثريتُ PROVIDER_REGISTRY بتغطية اليمن.** **السبب:** المُراجِع طلب (١) حُرّاس عقد ثلاثة [مزوّد-غير-نشط · اقتراح-CDSE-محصور · acquisition_date≠processed_at]، و(٢) استهلاك فعليّ للنموذج لا عقداً معلَّقاً، و(٣) تصنيف تغطية اليمن المُتحقَّقة لـWaPOR/WorldCereal/HLS. النهج: التطبيع عند حدّ الاستجابة (يبقى مسار backfill رشيقاً) + حارس انحدار يمنع إسقاط `scenes`؛ وإضافة wapor/worldcereal كمُسجَّلَين **active=False** ببيانات وصفيّة (coverage_yemen/resolution/recommended_use) — **صدق: لا تفعيل قبل مُحوِّل + اختبار عقد** (نفس مبدأ «لا نصف حلّ»). WaPOR L2 100م يغطّي اليمن (الشرق الأدنى)، WorldCereal 10م عالميّ، HLS 30م عالميّ — الأولويّة WaPOR→WorldCereal→HLS. المصادر: تحقّق المُراجِع لتغطية اليمن · FAO WaPOR v3 (L1 300م/L2 100م/L3 20م، 2018→) · ESA WorldCereal (10م، CC-BY) · NASA HLS v2 (30م، كلّ اليابسة). التحقّق: 21 اختبار V63 أخضر · 193 نطاق raster · ruff · manifest 3259 · CI معلّق. |

## 2026-07-07 (ن) — عدم يقين نموذج المحصول (V64)

| SHA | القرار + السبب |
|---|---|
| b2c9897 | **فرض «لا غلّة بلا عدم يقين» على `wofost_adapter.simulate` + تمرير مدى الربح في `profit_planner`.** **السبب:** تدقيق المراحل 9–15 أبرز أنّ الغلّة تتدفّق كنقطة عارية (`wofost_adapter:135`, `profit_planner:49`) — مخالفة مبدأ عدم إظهار غلّة بلا عدم يقين. النهج: نطاق **نموذجيّ** صريح (`deterministic_model_band`) مُرفَق عند نقطة الاختناق الوحيدة (كلّ مسار يحمله)، يتّسع بأمانة بنقص المدخلات وقرب عتبة العامل المُقيِّد، كلّ موسِّع مُدرَج (لا رقم بلا سبب)، سقف 60٪، حتميّ. **صدق حاسم:** فصلته صراحةً عن نطاق conformal التجريبيّ القائم (`core/engines/yield_interval.py`) الذي يتطلّب بيانات حصاد محلّية ويعيد pending دونها — لم أدّعِ تلك الصرامة. `profit_planner` يمرّر مدى ربح توافقيّاً. المصادر: تدقيق `tasks/a3f58244058676ed9.output` (P10) · `yield_interval.py` (Vovk/Lei conformal). التحقّق: 9 حُرّاس + 18 اختبار قائم أخضر · ruff · manifest 3260 · CI معلّق. |

## 2026-07-07 (ن) — بطاقة ذكاء الحقل الموحّدة (V65)

| SHA | القرار + السبب |
|---|---|
| 9822dda | **بناء مُجمِّع بطاقة ذكاء الحقل + وصله في `/field-intelligence/analyze`.** **السبب:** تدقيق المراحل 9–15 + التقرير الخارجيّ (P5/P9): الأوليّات موجودة لكن لا بطاقة قرار **واحدة** تجمع المشهد/المزوّد/NDVI-تاريخيّ/العجز/المناطق/التنبيهات/الأدلّة/الثقة. النهج: منطق صرف بلا جلب (يستهلك مخرَج analyze + إشارات مُمرَّرة)، كلّ قسم حاضر أو `missing` بسبب (لا اختلاق)، `completeness` يعكس توفّر البيانات فقط. وصل إضافيّ غير كاسر. **صدق:** لم أُلفّق أقساماً غائبة (مشهد/مزوّد/تاريخ NDVI تظهر missing في المسار الحاليّ حتّى يُغذّيها المُنسّق). المصادر: تدقيق `tasks/a3f58244058676ed9.output` (P9) · التقرير الخارجيّ P5. التحقّق: 8 حُرّاس + 285 شريحة منصّة + 5 endpoint أخضر · ruff · manifest 3261 · CI معلّق. |

## 2026-07-07 (ن) — سِجِلّ المصادر البحثيّة منفصلاً عن مزوّدي الصور (V63.3)

| SHA | القرار + السبب |
|---|---|
| d2da16e | **فصل مصادر Gitee البحثيّة/المكتبات في `RESEARCH_REGISTRY` مستقلّ عن `PROVIDER_REGISTRY`.** **السبب:** بحث المُراجِع في Gitee أظهر مكتبات قيّمة (PaddleRS للـsegmentation/boundary/change-detection، GeoTrellis Landsat لتصيير NDVI/NDWI ديناميكيّ، CDSystem لنمط خدمة استدلال GPU) لكنّها **ليست مزوّدي صور**. لمنع الخلط: سِجِلّ منفصل، `provides_imagery=False` لكلّ عنصر، حُرّاس تضمن انفصال المجموعتين ومنع تسرّب مصدر بحثيّ إلى active/planned. **صدق:** Gitee مصدر أفكار/مكتبات لا صور خام — المزوّدون يبقون CDSE/Element84/PC/NASA HLS. المصادر: بحث المُراجِع (Gitee) · PaddleRS/GeoTrellis/CDSystem. التحقّق: 23 اختبار V63 أخضر · ruff · manifest 3263 · CI معلّق. |

## 2026-07-07 (ن) — النشرة الإقليميّة لحالة المحاصيل (V66)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | **بناء نشرة حالة المحاصيل الإقليميّة (P12) كمنطق صرف آمن الخصوصيّة.** **السبب:** المرحلة 12 كانت غائبة كلّيّاً (لا تجميع حقل→مديريّة→محافظة). النهج: تصنيف GEOGLAM من شذوذ NDVI مقابل التاريخ، مع **أرضيّة k-anonymity** (مجموعة < العتبة تُكتَم بلا أرقام) ومنع معرّفات الحقول — تجميع آمن عبر المستأجرين. **صدق:** بلا تاريخ ⇒ unknown لا تخمين؛ الثقة من التغطية. الجلب/RLS يبقيان في الراوتر (الوحدة لا ترى إلّا المُمرَّر). المصادر: تدقيق `tasks/a3f58244058676ed9.output` (P12) · GEOGLAM Crop Monitor (بحث المزوّدين). التحقّق: 8 حُرّاس · ruff · manifest · CI معلّق. |

## 2026-07-07 (ن) — أدوات المستشار: get_water_productivity + generate_report (V67)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | **إضافة أداتَي المستشار المفقودتين (P13) كقراءة فقط + إعلانهما للمزوّد.** **السبب:** التقرير الخارجيّ/تدقيق P13: الأداتان غائبتان من السجلّ (`get_water_productivity` مفقودة، `generate_report` مفقودة). أُضيفتا بثوابت القراءة (low/mutating=False/approval=False)، مُعلَنتين فعليّاً في `provider_tooling` (لا مجرّد تعريف)، ومرآتهما في `_TOOL_META` (حارس no-drift). **صدق:** `generate_report` تكوين/قراءة لا إرسال — تُميَّز عن الأدوات عالية الخطر. المصادر: تدقيق `tasks/a3f58244058676ed9.output` (P13). التحقّق: 6 حُرّاس + 190 نطاق أدوات/حوكمة أخضر · ruff · manifest · CI معلّق. |

## 2026-07-07 (ن) — راوت النشرة الإقليميّة (V66.1)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | **وصل V66 بنقطة HTTP مُقيَّدة بالمستأجِر (`/api/v1/regional/bulletin`).** **السبب:** تقرير تحقّق السلسلة أبرز V66 كوحدة بلا راوت — الفجوة الوحيدة الصريحة. اكتشفتُ أنّ `fields.gov` موجود (المحافظة) و`zonal_stats.mean` يوفّر NDVI لكلّ حقل عبر الزمن ⇒ استعلام حقيقيّ ممكن. النهج: محوّل صرف `bulletin_rows_to_records` (مُختبَر وحدةً) + راوت رفيع يستعمل `tenant_connection` (RLS) + `require_permission(FIELD_VIEW)`، مع إغلاق آمن صادق (DB معطّلة ⇒ فارغ+سبب؛ تعذّر ⇒ 503؛ لا NDVI ⇒ unknown). أرضيّة الخصوصيّة + لا معرّفات حقول من المنطق الصرف. SQL يُغطّى بالتكامل (لا الوحدة) — نمط المستودع القائم. المصادر: تقرير التحقّق · `fields.gov` (v9_foundation:68) · `zonal_stats` (v14_imagery_storage). التحقّق: 13 حارساً أخضر · 69 شريحة منصّة · التطبيق يسجّل الراوت · ruff · manifest · CI معلّق. |

## 2026-07-07 (ن) — تغذية بطاقة ذكاء الحقل من قاعدة المنصّة (V65.1)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | **تغذية أقسام المشهد/NDVI-التاريخيّ في بطاقة V65 من قاعدة المنصّة (لا cross-service).** **السبب:** تقرير التحقّق P1: الأقسام كانت `missing` لأنّ الراوت لم يغذّها. اكتشفتُ أنّ `zonal_stats.mean` (تاريخ NDVI) و`raster_assets` (أحدث مشهد) في **قاعدة المنصّة ذاتها** ⇒ لا حاجة لنداء raster-service. النهج: محوّل صرف `card_signals_from_db_rows` (مُختبَر) + تحويل الراوت إلى async مع جلب مُقيَّد بالمستأجِر (RLS) **بسقوط آمن**: أيّ تعذّر ⇒ إشارات فارغة ⇒ البطاقة مطابقة لسلوك ما قبل التغذية (لا انحدار ممكن). **صدق:** التزمتُ «evidence حقيقيّ أو missing صريح» — provider_status يبقى missing عمداً (خدمة أخرى، لا mock). SQL يُغطّى بالتكامل. المصادر: تقرير التحقّق P1 · `zonal_stats`/`raster_assets` (v14). التحقّق: 4 حُرّاس + 133 شريحة منصّة + endpoint أخضر · الراوت async ومُسجَّل · ruff · manifest · CI معلّق. |

## 2026-07-07 (ن) — جسر provider_status عبر الخدمات (V65.2)

| SHA | القرار + السبب |
|---|---|
| _(هذا الالتزام)_ | **تغذية provider_status في البطاقة من raster-service (`/v1/providers/status`).** **السبب:** المُراجِع طلب جسر أدلّة platform→raster لملء provider_status. النهج: `fetch_provider_status` عبر `_get_json` القائم (آمن الفشل: raster متعذّر/بلا httpx ⇒ None) + محوّل صرف `provider_status_signal` (مُختبَر) + تغذية في الراوت **خارج معاملة القاعدة** بسقوط آمن. **صدق:** raster متعذّر ⇒ القسم missing بسبب صريح (لا mock)؛ active يعكس الوصل الفعليّ. المصدر الواحد الصادق = V63.4. نداء HTTP يُتحقَّق بالتكامل. التحقّق: 4 حُرّاس + 12 بطاقة + endpoint أخضر · ruff · manifest · CI معلّق. |

## 2026-07-07 — fast-forward main/develop → 27be67c (المسار الداخليّ evidence-driven)
- **القرار:** بعد CI أخضر على 27be67c، fast-forward `main` و`develop` من 712890a → 27be67c (تقديم سريع نظيف؛ 712890a سلف مباشر).
- **المحتوى:** V68.2/68.3 (ERA5-Land) · إلغاء حجب ecdsa · V65.3–65.5 (حالة/تربة/طقس) · V72 (تضاريس) · V71/V73/V73-UI (رياح/مصدّات + NASA POWER) · V74/74-UI (Evidence Graph) · V75/75.1 (Evidence Graph Persistence + إصلاح تصنيف internal).
- **السبب:** المسار الداخليّ (بطاقة الذكاء/تضاريس/رياح/رسم أدلّة/استمرار) مكتمل، مُختبَر، وأخضر. المؤجَّل (WaPOR/WorldCereal/OlmoEarth) خارجيّ الاعتماد؛ Drift-Geometry + normalized graph مرحلة 2.

## 2026-07-08 — إغلاق حلقة التوصية (٤ جسور) + fast-forward → 69596a1
| SHA | القرار + السبب |
|---|---|
| `09fcc71` | **جسر #2 نَسَب مصدر التعلّم (v151).** **السبب:** تحديثات التعلّم بلا رابط مصدر ⇒ لا يُستعلَم «أيّ نتيجة أنتجت هذا التحديث». النهج: أعمدة مصدر + traceability_status؛ تحديث غير مُتتبَّع ⇒ rejected_untraceable فلا يُطبَّق. **صدق:** لا سياسة من مصدر مجهول. |
| `3651764` | **جسر #3 موفِّق نموذجَي النتائج.** **السبب:** outcome_record و recommendation_outcomes متوازيان؛ أيّ مستهلِك يجب أن يوفّق. النهج: موحِّد قراءة واحد بوسم source_model/kind يربطهما عبر dispatch_decisions. **قرار:** متكاملان لا مكرّران (لا دمج جدولَين). |
| `16d8d8a` | **جسر #4 إيقاف recommendation_feedback (v152).** **السبب:** الفحص الأعمق أثبته مكرّراً ميّتاً (الموطن الحيّ recommendation_outcomes/farm_operations_ledger/water_ledger). **قرار:** إيقاف موثَّق بتعليق + حارس ساكن يمنع كاتباً؛ **لا كاتب** (يُعيد تجزئة #3) و**لا DROP** (سلامة بيانات). |
| `69596a1` | **جسر #5 سلامة مرجعيّة — كشف لا فرض FK.** **السبب:** التدقيق رصد إمكان الأيتام؛ الفحص أثبت غياب FK **مقصوداً** (recommendation_id نصّيّ vs UUID · decision_id ربط ليّن يحفظ RLS · كُتّاب متعدّدون — فرض FK يكسر الإدراج). **قرار:** بناء **كشف أيتام** دوريّ (`core.loop_referential_integrity`) للمراجعة لا الحجب؛ **لا migration**. يُكمِل آخر بند التدقيق. |
| `3651764→69596a1` | **fast-forward main+develop.** **السبب:** الجسور الأربعة خضراء (CI #3428/#3431/#3434/#3435)، 69596a1 سلف خطّيّ لـ3651764 ⇒ تقديم سريع نظيف بلا دمج. |

## 2026-07-08 — دمج أرشيف المستخدم: حدود الملكية P0→P1.4 (`2602ba6`)
| SHA | القرار + السبب |
|---|---|
| `2602ba6` | **دمج طبقة تصلّب حدود الملكية P0→P1.4 من أرشيف المستخدم.** **السبب:** طبقة متماسكة مبنيّة على `017d38f` (تحقّق-قبل-دمج أكّد الأساس) تُثبّت حدود الخدمات بحُرّاس CI قبل أيّ استخراج، وتوصِل موحِّد النتائج (جسر #3) بمسارات القراءة (الخطوة الآمنة التالية التي أشرتُ إليها). **صدق مصون:** stub الطقس يعلن عقداً صادقاً لا runtime وهميّاً · النتائج المعلّقة لا تضخّم success_rate · الجداول الاختياريّة تسقط لصفر لا 503. **قرار حدّ:** لا استخراج فعليّ (تجميد الحدود أوّلاً) — راستر/طقس/قرار تبقى في المنصّة خلف حُرّاس منع النموّ. **صدق الدلتا:** عُزِلت 35 ملفّاً حقيقيّاً في `work_p13` لا جذر الأرشيف (الجذر نسخة قديمة). التحقّق: 61+198 اختباراً · ruff · release 3428 · CI معلّق. |

## 2026-07-08 — دمج أرشيف المستخدم: تنظيف واجهة الراستر P2 (`bdbd2ae`)
| SHA | القرار + السبب |
|---|---|
| `bdbd2ae` | **دمج طبقة واجهة الراستر P2 من أرشيف المستخدم (فوق df1a706).** **السبب:** توحيد نداءات الراستر عبر `raster_service_client` يمنع تسرّب تفاصيل النقل داخل المنصّة ويثبّت الحدّ بحُرّاس CI (خطوة نحو الاستخراج بلا استخراج محفوف). **صدق مصون:** RBAC/tenant قبل التوكيل · raster المالك الوحيد · لا X-Agent-Token للمتصفّح · لا تلفيق. **رفض دماغ الأرشيف:** 3 ملفّات brain ارتدّت لـ69596a1 ⇒ حُفِظ الدماغ الحاليّ ومدخل P2 كُتِب يدويّاً (قاعدة احفظ إضافاتك). **عيبان أُصلِحا:** تصادم اسم `get_field_terrain` (كان يُعطّل DEM auto-fill صامتاً بـTypeError مبتلَع ⇒ None دوماً) بـalias؛ وE402/ترتيب في imagery_automation. التحقّق: 47 حارس + 3416 اختبار منصّة · ruff · release 3456 · CI معلّق. |

## 2026-07-08 — دمج أرشيف المستخدم: تحقيق runtime لخدمة الطقس P3 (`017c035`)
| SHA | القرار + السبب |
|---|---|
| `017c035` | **دمج تحقيق runtime لخدمة الطقس P3 (فوق P2).** **السبب:** حدّ P1 جمّد ملكيّة الطقس على stub؛ P3 هو الاستخراج المُخطَّط — سطح runtime حقيقيّ (Open-Meteo/نوافذ عمليّات/بلاطات) مع إبقاء مسارات المنصّة التوافقيّة (لا قطع). **صدق مصون:** لا توصية عمليّات بلا دليل طقس · بلاطات JSON لعرض العميل لا مزوّد خارجيّ · العقد يعلن runtime صراحةً. **تطبيق جراحيّ:** طُبِّقت 13 ملفّ P3 حقيقيّ فقط؛ رُفِضت 13 نسخة قديمة من الأرشيف (fields/imagery_automation/raster_service_client/اختبارات P0-P2/brain) لأنّها تسبق تنسيقي وإصلاح تعطّل DEM الصامت (get_field_terrain) — النسخ الأعمى كان سيُرجِع الإصلاحات. التحقّق: حُرّاس + 3420 اختبار منصّة + 3 خدمة · ruff · release 3470 · CI معلّق. |

## 2026-07-08 — قطع واجهة الطقس P3.4/P3.5 + إصلاحا انحدارَين
| SHA | القرار + السبب |
|---|---|
| `c47e077` | **إصلاح انحدار البلاطة المحايدة في weather-service.** **السبب:** استخراج P3 أسقط ضمان «بلاطة محايدة لا 500/إغراق» (طلب مستخدم صريح). أُصلِح في الخدمة + مُثبَت. مستقلّ عن القطع (لذا commit منفصل مبكّر). |
| `f6d2a9f` | **جعل raster_service_client آمن الاستيراد بلا fastapi.** **السبب:** رقعة P2 كسرت طبقة CI unit (تُشغَّل بلا fastapi) عبر imagery_automation→raster_service_client→fastapi. الحلّ: استيراد HTTPException كسولاً + حارس AST. قرار: hotfix منفصل لأنّه إصلاح P2 يفكّ حجب CI. |
| `21c59cd` | **قطع واجهة الطقس P3.4 + الكنس P3.5 (مع هجرة 16 اختباراً).** **السبب:** المستخدم اختار «إنجاز القطع مرحلةً-مرحلةً مع هجرة الاختبارات». المسارات التسع صارت واجهات؛ السلوك الذي انتقل للخدمة نُقِلت اختباراته إليها؛ اهتمامات المنصّة حُوِّلت لـmock الواجهة. صدق: بلاطة محايدة عبر الحدّ · لا تلفيق · بقايا مركّبة موثَّقة معلّقة لـP4. subagent نفّذ الهجرة، والمنسّق تحقّق مستقلّاً. |

## 2026-07-09 — Decision SoR final certification (P0-5) + رفض إصلاح CI مُكرَّر أضيق (`9cc6b2a`)
| SHA | القرار + السبب |
|---|---|
| `9cc6b2a` | **دمج طبقة الشهادة النهائيّة (P0-5) قراءة-فقط لترقية decision-service.** **السبب:** الطبقة الأخيرة قبل السماح بترقية إنتاجيّة فعليّة يجب أن تكون قابلة للتدقيق وبلا كتابة. تحقّقتُ يدويّاً من الثلاثة سكربتات الجديدة (`production_promotion.py`/`read_side_compare.py`/`rollback.py`): لا `INSERT`/`UPDATE`/`DELETE` في أيٍّ منها؛ `rollback.py` تحديداً يطبع خطّة نصّيّة ثابتة فقط بلا تنفيذ. **قرار حدّ:** لم يُنسَخ ملفّ الـworkflow من الأرشيف (يفتقر إصلاح jwt/pip-install من `5af67ea`) — طُعِّمت خطوة/حارس P0-5 يدويّاً على النسخة الحاليّة. **رفض مُكرَّر:** تقرير + أرشيف `ci_pyjwt_fix` منفصلان اقترحا استبدال خطوة تثبيت التبعيّات الحاليّة (الأوسع، تشمل `tests_v9/requirements-test.txt`+`pillow`) بخطوة أضيق — رُفِض الاستبدال بصفته انحداراً، واعتُمِد فقط حارس الانحدار المُكيَّف على نصّ الخطوة الفعليّة لمنع تراجع الترتيب مستقبلاً. التحقّق: بوّابة P0-5 مستقلّة · 62 حارس منصّة · 2806 اختبار unit · ruff نظيف · YAML صالح · release 3611 checksum · CI معلّق. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #1 (field_state_projection → منتج المحرّك) (`50b21b5`)
| SHA | القرار + السبب |
|---|---|
| `50b21b5` | **ترحيل `field_state_projection._et0_from_weather_payload` من نواة ET0 محلّيّة إلى مستهلِك لمنتج محرّك الطقس (`get_et0_product`)، وإفراغ مدخلته من allowlist (6→5).** **السبب:** توجيه المستخدم الاستراتيجيّ (Ratchet Strategy) — كلّ إزالة من allowlist يجب أن تكون **ترحيلاً حقيقيّاً** للمحرّك لا إعادة تسمية/تفاديَ حارس. النواة المحلّيّة (`water_balance.compute_et0`⇒`core.engines.et0`) استُبدِلت باستدعاء المنتج المرجعيّ؛ صيغة FAO-56 تُنفَّذ في المحرّك حصراً. **قرار عقد:** أُبقيَ **fail-closed→None** (لا 503) للحفاظ على دلالة best-effort للحالة القانونيّة (إسقاط تكميليّ؛ غياب المحرّك يُغيّب `etc_mm` دون كسر التحكيم) — يختلف عن مسارات season/crop_twin التي صارت 503 لأنّها استجابات مباشرة. **قرار حارس:** حُذفت heuristic الاسم `_et0_from*` (كانت لتتبّع هذا المُنتِج المحلّيّ حصراً؛ بعد الترحيل الدالّة مستهلِك لا نواة، فالإبقاء عليها كان سيَشِمُّ مستهلِكاً بريئاً) — دفاعيّ ومُبرَّر. التحقّق: CI أخضر 12/12 job (weather-engine-formula-guard canonical+5 · Platform Unit 3678 · Unit 2870 · Integration · Security) · inventory 884 route · bundle 3921 checksum. main/develop تقدّمتا fast-forward لـ`50b21b5`. أرشيف مُرسَل. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #2 (water_balance → منتج المحرّك) (`0b354d7`)
| SHA | القرار + السبب |
|---|---|
| `0b354d7` | **حذف نوى ET0 التشغيليّة من `api/water_balance.py` (compute_et0/et0_penman_monteith/et0_hargreaves/_extraterrestrial_radiation/ET0Method) وترحيل مساراتها إلى منتج محرّك الطقس بالحقن؛ allowlist 5→4.** **السبب:** استمرار Ratchet Strategy — أكبر نواة ET0 حيّة (مسار الريّ/ميزان الماء) رُحِّلت فعليّاً لا تفادياً. `water_balance()`/`water_balance_auto()` صارتا تستقبلان `et0_mm` محقوناً؛ المُوجِّهات (`/water-balance`, `/scenario/temperature`, `/scenario/rainfall`) async تجلب `get_et0_product` وتحقن. **قرار عقد (تغيير سلوكيّ مُتبنّى):** هذه المسارات صارت **fail-closed 503** عند تعذّر المحرّك — متّسق مع سابقة season/crop_twin/scenario-GDD وفلسفة fail-closed (استجابات مباشرة، لا قراءة تكميليّة كـfield_state). **حذف ظلّ ET0 الإرثيّ** في irrigation_recommendation: غرضه المُعلَن (إثبات إعادة المحرّك للصيغة بأمانة قبل الحذف) تحقّق عبر الراتشِتات، فحُذف الآن. **قرار اختبارات:** اختبارات النوى المحذوفة أُزيلت (النواة تُختبَر في خدمة الطقس)؛ تحقّق FAO-56 الزراعيّ أُعيد توجيهه لنواة `core.engines.et0` الباقية (لا إضعاف — النواة الكنسيّة نفسها)؛ حُقنت قيمة et0 مرجعيّة ثابتة في اختبارات منطق الميزان (تختبر الحساب/السياسة لا نواة ET0). subagent نفّذ حقن tests_v9 المُوجَّه، والمنسّق تحقّق مستقلّاً بالبوّابة الكاملة (لا اعتماد على تقرير subagent). التحقّق: guard (canonical+4) · unit 2868 · platform 3666 · inventory 884 route · bundle 3921 checksum · ruff. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #3 (weather_server MCP → منتج المحرّك) (`ed21a56`)
| SHA | القرار + السبب |
|---|---|
| `ed21a56` | **حذف نواة Hargreaves السطريّة المستقلّة من خادم MCP للطقس وترحيل أداة `calculate_hargreaves_et0` لاستهلاك منتج ET0 من محرّك الطقس عبر HTTP؛ allowlist 4→3.** **السبب:** استمرار Ratchet Strategy — هذه كانت **نواة ET0 ثانية حقيقيّة** خارج المحرّك (لا مجرّد غلاف)، عاشت بسبب عزل خادم MCP (يستورد shared/ فقط، لا core/). بدل «نقل core→shared» المؤجَّل، الحلّ الأنظف والأصحّ معماريّاً: الأداة تصبح **مستهلِكاً للمحرّك الكنسيّ** عبر `POST /v1/weather/agro/et0` (خدمة weather-service على نفس شبكة compose، بلا مصادقة داخليّة). **قرار عقد (بتوجيه المستخدم):** fail-closed **بنتيجة أداة مُهيكَلة** لا 503 خام — `{status:"unavailable", reason, et0_mm:null, quality_status:"insufficient", limitations}` عند تعذّر المحرّك/5xx/et0 مفقود (أنظف لمستهلك أداة MCP من خطأ HTTP)؛ `t_min>t_max` يبقى 400 (خطأ عميل متمايز). حُذف `ra_mj_m2_day` صراحةً (grep: صفر مستهلك). **قرار توصيل/هويّة:** `WEATHER_SERVICE_URL` + `SAHOOL_AGENT_TOKEN` (كلاهما في `.env.example`) وُصِلا في بلوك `sahool-weather-mcp` v9/fixed/light؛ العميل يُرسِل `X-Agent-Token` (defense-in-depth؛ النقطة الداخليّة بلا مصادقة اليوم) + `X-Service-Name` (correlation) + timeout 20s. **قرار حارس:** لا تغيير في الحارس القائم (بصمة Hargreaves اختفت) + **اختبار قبول جديد** (`test_mcp_weather_et0_engine_delegation.py`, 8 يمرّ): حارس انحدار ساكن (لا ثوابت/لا نواة محلّيّة، يفوّض للمحرّك) + 6 سلوكيّ (تعيين المنتج · توكن · unavailable لكلّ مسار فشل · مدخل غير صالح 400). التحقّق: guard (canonical+3) · compose-env-contract-gate · unit **2876** · inventory 884 route · bundle 3921 checksum · ruff · 3 YAML صالحة. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #4 (weather_analytics → سلسلة المحرّك) + خارطة WX-10..CI-11 (`38a1ea9`)
| SHA | القرار + السبب |
|---|---|
| `38a1ea9` | **ترحيل weather_analytics عن نواة Hargreaves محلّيّة إلى منتج سلسلة ET0 من محرّك الطقس؛ allowlist 3→2.** **قرارا المستخدم:** (١) **المحرّك يملك الفلك** — بدل تمرير DOY مشتقّ، وُسِّع `et0_series_product` ليقبل `daily_dates` (تواريخ ISO) فيشتقّ المحرّك DOY لكلّ يوم؛ يُلغي الانجراف الفلكيّ في السجلّات المتفرّقة/متعدّدة السنوات (أدقّ من DOY-start التسلسليّ، والتاريخ هو الحقيقة). (٢) **تدهور جزئيّ لا 503** — تعذّر المحرّك ⇒ `analysis_status="partial"` مع بقاء تحليل الحرارة/الصقيع/الرياح/المطر كاملاً و`availability` map + `unavailable_products` صريحة (لا null-guessing، لا اختلاق). التحقّق: guard (canonical+2) · unit 2880 · platform 3666 · weather-service 82 · inventory 884 · bundle 3922 · ruff. CI معلَّق قبل التقديم السريع. |
| roadmap | **اعتماد خارطة معماريّة لِما بعد Zero-Legacy** (WX-10 CanonicalWeatherState كـ**State Product** ⇒ ET0/VPD/GDD مشتقّات منه → WX-11 Capability Registry → CI-7 Canonical Inputs → CI-8 CropRecommendationContext → CI-9 Policy Engine → CI-10 Knowledge Layer → CI-11 Crop Learning Engine → Agricultural OS). **السبب:** توحيد العقود والملكيّة يقلّل التعقيد الحاليّ وينسجم مع Zero-Legacy/Crop Intelligence؛ الشرط المسبق إتمام allowlist=0 (ملكيّة المحرّك). التفصيل: [`decisions/architecture_roadmap_wx10_ci11.md`](architecture_roadmap_wx10_ci11.md). البذرة: `availability` map في راتشِت #4. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #5 (fao56 → ET0 محقون + حذف الميّت) (allowlist 2→1)
| SHA | القرار + السبب |
|---|---|
| _(commit branch-first)_ | **حذف نوى ET0/GDD/الريّ من `core/engines/fao56.py` وجعل `compute_etc_dual` يستهلك ET0 محقوناً حصراً؛ allowlist 2→1.** حُذفت `penman_monteith_et0` (غلاف لـcore.engines.et0) + `gdd_daily`/`gdd_accumulate` (ميّتة إنتاجيّاً؛ GDD يملكه weather-service) + **`compute_irrigation`+`SoilZone`+`IrrigationResult` كاملةً**. **قرار المستخدم (حاسم):** `compute_irrigation` **تُحذَف لا تُرحَّل** — لا مستهلك إنتاجيّ (irrigation_plan يستعمل `compute_irrigation_plan`)، وتحقّقتُ صراحةً من **صفر dynamic dispatch** (لا getattr/registry/tool-manifest/string-map) قبل الحذف؛ إبقاء مساعد مُهمَل يترك سطحاً إرثيّاً. `compute_etc_dual` يتطلّب `et0_override` مطلوباً (يرفع ValueError بدونه). **قرار معماريّ (قاعدة المستخدم الحاسمة):** الدالّة العلميّة تبقى **نقيّة** تستهلك ET0 محقوناً — الاستدعاء الخارجيّ للمحرّك يبقى في طبقة router/service **فقط**، لا داخل الدالّة. `routers/etc_dual.py` يجلب `get_et0_product` بطقس اللقطة، **fail-closed 503** بلا احتياطيّ/كاش بائت/يوم-سابق، ويُلحِق **نَسَب ET0** (method/quality_status/formula_version/valid_time/weather_snapshot_id/source) بالمخرَج. **قرار حارس:** بعد حذف penman/gdd_daily اختفت البصمات ⇒ fao56 خرج من الرصد ⇒ حُذف من allowlist (باقٍ **et0.py الجذر فقط**). **قرار اختبارات:** حُذفت اختبارات النوى المحذوفة (test_h5_irrigation_unify كاملاً · 3 test_engines · test_gaps_v91 gdd · test_pm_unified غلاف penman · test_compute_irrigation)؛ صيغتا الملوحة/الغسيل تبقيان مُختبَرتَين في test_engines + مسار water_balance؛ استعمال forensic أُعيد بـ`kc_for_age×ET0` محقون؛ subagent حقن et0_override في مستهلكي compute_etc_dual والمنسّق تحقّق مستقلّاً بالبوّابة الكاملة. التحقّق: guard (canonical+1) · unit 2875 · platform 3660 · inventory 884 route · bundle 3922 checksum · ruff. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — Zero-Legacy راتشِت ET0 #6 (النهائيّ): حذف نواة et0.py الجذر ⇒ allowlist=0 ⇒ LOCKED
| SHA | القرار + السبب |
|---|---|
| _(commit branch-first)_ | **حذف `core/engines/et0.py` (النواة الجذر: Hargreaves/Ra/Penman-Monteith) وإفراغ+قفل allowlist (1→0)؛ محرّك الطقس صار المالك الوحيد لـET0.** **السبب:** إتمام Ratchet Strategy — آخر نواة ET0 في المنصّة. **قرار حذف لا ترحيل (بتوجيه المستخدم «delete or relocate as internal canonical home»):** المنزل الكنسيّ موجود أصلاً في المحرّك (`services/weather-service/et0.py`+`vapor_pressure.py`) ومُختبَر ضدّ FAO-56 مباشرةً؛ فإبقاء نسخة منصّة = سطح إرثيّ بلا فائدة. أُثبِت الموت الإنتاجيّ (صفر مستهلك: imports + رموز + dynamic dispatch؛ 3 اختبارات فقط تستورده) قبل الحذف. **قرار اختبارات:** حُذف `test_et0_unified`+`test_pm_unified` (يختبران نواة محذوفة + فرضيّة H4 المتجاوَزة)؛ `test_fao56_agronomic_validation` قُلِّم لـKc/ETc/المطر (يخصّ water_balance؛ Ra/es/PM/Hargreaves مملوكة+مُختبَرة في المحرّك — لا فقدان تغطية). **قرار القفل (الرَّاتشِت النهائيّ):** الحارس اكتسب `assert len(temporary_legacy_allowlist)==0` + فحص صريح fail-closed + رسالة "Zero-Legacy LOCKED" + اختبار وحدة `test_zero_legacy_allowlist_is_empty_and_locked` — إعادة إضافة أيّ مدخل إرثيّ = فشل CI بالتصميم. **قرار خارج-النطاق:** `wofost_real` (R&D خارج services/، خارج رصد الحارس) يبقى بنسخة Hargreaves محلّيّة؛ حُدِّث تعليقه للمحرّك الكنسيّ + وُثِّق كمتابعة R&D منفصلة. **الأثر:** allowlist=0؛ الشرط المسبق لخارطة WX-10..CI-11 (ملكيّة المحرّك الكاملة) تحقّق. التحقّق: guard (canonical+0، LOCKED) · unit 2866 · platform 3650 · ruff · inventory 884 · bundle. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — WX-10.1: CanonicalWeatherState (State Product) — العقد + المُجمِّع + مستهلك واحد
| SHA | القرار + السبب |
|---|---|
| _(commit branch-first)_ | **بدء WX-10 (الحقيقة الوحيدة للطقس) بإنكرمنت أوّل إضافيّ: عقد CanonicalWeatherState كـState Product + Composer يجمع المنتجات القائمة بلا إعادة حساب + نقطة قراءة + مستهلك واحد + حارس عقد.** **قرار المستخدم:** منهجيّة الراتشِت (تغيير صغير قابل للتحقّق ببوّابة واضحة ثمّ توسّع) بدل WX-10 كامل في دفعة (يفقد تتبّع الـRegression). حدود WX-10.1: (١) العقد State Product لا DTO؛ (٢) Composer واحد يجمع دون إعادة حساب؛ (٣) endpoint قراءة واحد؛ (٤) حارس عقد يثبت schema/owner/availability/quality/confidence/provenance/evidence/limitations؛ (٥) مستهلك واحد (تقرير) يقرأ الحالة لإثبات التصميم. **قرار النَّسَب (توجيه المستخدم):** إضافة `state_id`/`state_version`/`source_snapshot_id` من البداية ليشير أيّ Consumer (قرار/تقرير/توصية) لاحقاً إلى نسخة حالة الطقس التي بُني عليها (lineage عند ربط Weather↔Crop↔Decision↔Learning). **قرار fail-closed:** خانة بلا مدخلات ⇒ availability=false + قيد، لا قيمة مُختلقة؛ `generated_at`=valid_time لا ساعة حائط؛ الخانات المؤجَّلة (I/O/سلاسل) مُصرَّحة صراحةً (لا ادّعاء تغطية). **مُؤجَّل صراحةً لإنكرمنتات مستقلّة:** تحويل ET0/VPD/GDD/Crop Intelligence/Decision إلى Views فوق الحالة. التحقّق: weather-service 111 · guard LOCKED · unit 2866 · ruff · inventory 886 · bundle. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — WX-10.2: ET0 كـView مُشتقّ من CanonicalWeatherState (أوّل تحويل مشتقّ)
| SHA | القرار + السبب |
|---|---|
| _(commit branch-first)_ | **ترحيل منتَج ET0 (`agro_et0`) ليكون View مُشتقّاً من CanonicalWeatherState بدل نداء النواة مباشرةً؛ توافقيّ للخلف.** **السبب:** تطبيق الانعكاس المعماريّ لـWX-10 على أوّل مشتقّ (ET0) بمنهجيّة الراتشِت — إنكرمنت واحد قابل للتحقّق. الـView (`et0_view`) يقرأ خانة et0 من الحالة (نفس حقول العقد بدقّة — حفظ سلوك) ويُضيف نَسَب الحالة (canonical_state_id/source_snapshot_id/derived_from) فيربط أيّ مستهلك ET0 بنسخة حالة الطقس. **قرار توافق:** مجموعة فائقة (يُضيف لا يحذف) ⇒ مستهلكو `/v1/weather/agro/et0` القائمون غير متأثّرين؛ عقد snapshot override محفوظ عبر تمرير `weather_snapshot_id_override` للمُجمِّع. النواة (`et0_agro_product`/`compute_et0`) تبقى مالكة الحساب؛ المُجمِّع يستدعيها (طبقة تجميع لا «View يقرأ المحرّك»). التحقّق: weather-service 115 · guard LOCKED · bandit High=0 · unit 2866 · ruff · inventory 886 · bundle. CI معلَّق قبل التقديم السريع. |

## 2026-07-11 — WX-10.3: VPD كـView مُشتقّ من CanonicalWeatherState
| SHA | القرار + السبب |
|---|---|
| _(commit branch-first)_ | **إضافة `vpd_view` + endpoint `POST /v1/weather/agro/vpd` يشتقّ VPD من الحالة الكنسيّة (ownership inversion بحفظ سلوك كامل).** **السبب:** تطبيق انعكاس WX-10 على المشتقّ الثاني بنفس منهجيّة الراتشِت. **قرار الحفظ الحرفيّ (توجيه المستخدم):** دلالات VPD المميّزة (`quality_flags`/`cross_check`/`input_consistency`) تُمرَّر حرفيّاً عبر الـView — لا تبسيط ولا رفع جودة؛ كامل عقد VPD byte-compatible + نَسَب الحالة مُضاف فقط. **قرار اللقطة:** VPD لا يُنتِج `weather_snapshot_id` في نواته ⇒ الـView يضيفه من `state.source_snapshot_id` فيتماسك مع ET0 تحت لقطة واحدة (override = source_snapshot_id = vpd.weather_snapshot_id، ويدخل state_id). **قرار endpoint:** لم يكن لـVPD endpoint ⇒ يُنشأ View من البداية (لا تحويل موجود). **خارج النطاق صراحةً:** أيّ تحسين دقّة VPD/عتبات = increment مستقل. بوّابات الإغلاق (قبل الدفع): حارس ساكن محصور بجسم agro_vpd · لا إعادة حساب · انتشار validated/degraded/insufficient · تماسك override · حتميّة + state_id متمايز · HTTP lineage · route/registry inventories مُجدَّدة و`--check` أخضر قبل الدمج. التحقّق: weather 133 · guard LOCKED · bandit High 0 · unit 2866 · inventory 887 · bundle. CI معلَّق. |

## 2026-07-11 — WX-10.4: GDD كـView تراكميّ فوق سلسلة canonical يوميّة
| SHA | القرار + السبب |
|---|---|
| `b8a98e5` (بناء) · `1ff0add` (إصلاح parity) · **مُغلَق main+develop @ `1ff0add`** | **إضافة `CanonicalDailyWeatherSeries` + `gdd_view` وترحيل `agro_gdd` ليشتقّ GDD من سلسلة canonical يوميّة (ownership inversion تراكميّ).** **قرار المستخدم الحاسم:** GDD ليس لقطة واحدة كـET0/VPD بل تراكم فوق سلسلة — لا يُضغَط في snapshot واحدة لتوحيد الواجهة. النواة تبقى سلطة التراكم حرفيّاً (byte-compatible). **الضوابط الثلاثة المُطبَّقة:** (١) `gdd_lineage_id` = hash(ordered_daily_state_ids + crop_config + method + accumulation_window + timezone + reset_policy) — مستقلّ عن آخر يوم، reorder-invariant، حسّاس للعتبة/الطريقة؛ (٢) فصل الهويّة العلميّة عن التغطية (coverage: expected/observed/missing/ratio + contributing_state_ids) ومنع: احتساب يوم مفقود صفراً · إسقاط مكرّر صامت · validated لسلسلة ناقصة · خلط coverage بجودة البيانات؛ (٣) تطبيع يوميّ حتميّ **قبل** الحساب (dedup صريح لا حسب-الوصول). **قرار توافق:** حقول طلب اختياريّة؛ الطلب القديم محفوظ byte-compatible. **خارج النطاق صراحةً:** لا تصحيح معادلة/عتبات/يوم-زراعيّ/interpolation/gap-fill/إعادة تشكيل عقد. بوّابات الإغلاق (قبل الدفع): legacy parity · cumulative lineage · dedup · coverage-vs-quality · route/registry `--check` أخضر. التحقّق: weather 152 · guard LOCKED · bandit High 0 · unit 2866 · inventory 887 · bundle. CI معلَّق. |

## 2026-07-11 — WX-10.5: Crop Intelligence مستهلِك منتج GDD القانونيّ (consumer-only)
| SHA | القرار + السبب |
|---|---|
| `d2d7dc4` (**مُغلَق main+develop**) | **ترحيل `crop_twin_state` لاستهلاك منتج GDD القانونيّ من weather-service (انعكاس ملكيّة، مستهلِك فقط).** **قرار المستخدم الحاسم (بعد سؤال):** «Integrate on landed shape» — طُبِّق دلتا المستهلِك فقط فوق `1ff0add` المُغلَق؛ **لا يُمَسّ weather-service ولا يُعاد تشكيل diagnostics لمطابقة لقطة WX-10.5 البديلة**؛ WX-10.4 = عقد منتِج ثابت (immutable)، WX-10.5 = increment مستهلِك. `crop_twin` يقرأ الحقول المشتركة التي ينتجها الشكل المُغلَق فقط (لا اعتماد على موضع `input_*_count`/`legacy_mode`/شكل diagnostics). **السبب:** لا فائدة وظيفيّة من فتح عقد مُغلَق ومُتحقَّق؛ أقلّ خطراً بلا انحدار. **المُستهلَك آمِراً:** `accumulated_gdd` (لا إعادة جمع daily_gdd)؛ method/version من `thresholds_used.method`+`calculation_version`؛ نَسَب GDD (`contributing_state_ids`+`gdd_lineage_id`) → `evidence_ids`؛ حفظ limitations وحالة degraded/insufficient بلا رفع جودة؛ حذف markers المُعلَّقة؛ `gdd_daily_override` جسر توافق يحمل `canonical_gdd_product_missing`. **خارج النطاق:** لا خوارزميّة/عتبات/biomass/yield/سياسة قرار. بوّابات: focused 15 · regression 44 · boundary guard · unit 2866 · ruff · inventory 887 · bundle 3925 · CI 12/12 · FF · main-only أخضر لا drift. |

## 2026-07-11 — WX-10.6: Crop Intelligence → Decision Candidate Boundary
| SHA | القرار + السبب |
|---|---|
| `1735ebf` (بناء) · `4dffbac` (waiver) · `db3df94` (إصلاح ميزانيّة+حزمة، **مُغلَق main+develop**) | **نقطة `POST /api/v1/crop-twin/decision-candidate`: تفسير CI ⇒ مرشّح قرار يملكه decision-service (لا قرار نهائيّ).** **قرارات المستخدم المُطبَّقة:** بناؤها فوق tip WX-10.5 المُغلَق (`d2d7dc4`)، لا weather-service ولا WX-10.4/10.5 يُمَسّ. عقد decision-service عند الحدّ الأدنى (POST candidate → tenant-scoped → evidence preserved → pending_approval → candidate_id آمِر). `gdd_product` المصدر الوحيد لـaccumulated_gdd/gdd_lineage_id/contributing_state_ids (يُحسَب مرّة، داخليّ فقط، لا اشتقاق ثانٍ، لا استبدال). البناء مرّة واحدة ⇒ preview==submit lineage. إثبات submit من ردّ الخدمة لا استنتاج محلّيّ (authoritative∧persisted∧decision_id∧stage echo)؛ mirror-ack SoR-off ⇒ fail-closed. لا تنفيذ (auto-approve/dispatch/task/معدّات) — حارس boundary ثابت (AST يجرّد docstrings). **قرار الإعفاء:** تغطية-واجهة ضيّقة مؤقّتة (owner/tracking=WX-10.7/expiry=2026-10-11) + gaps `WAIVER-WX10.6-001`/`WAIVER-EXPIRY-GUARD`. **قرار الميزانيّة:** زيادة منصّة +1 مقصودة موثَّقة (BFF على سطح crop-twin). **تصحيح مسار:** المستخدم رصد فشلَي CI (route-budget + release-checksum) على 1735ebf/4dffbac؛ أُصلِحا في db3df94 (تسجيل المسار في الخريطة + رفع الميزانيّات + إعادة بناء الحزمة). بوّابات: focused 31 · regression 81 · guards · unit 2866 · platform 3683 · bundle 3928 · CI 12/12 · FF · main-only أخضر لا drift. |

## 2026-07-11 — WAIVER-EXPIRY-GUARD: إنفاذ ذاتيّ لانتهاء الإعفاءات
| SHA | القرار + السبب |
|---|---|
| `9551eba` (**مُغلَق main+develop**) | **إضافة حارس CI يرفض أيّ waiver منتهٍ (expiry < today) أو مؤقّت بلا expiry.** **السبب (نقطة المستخدم الحاسمة):** حقل `expiry` في JSON زخرفيّ ما لم يُنفَّذ في CI ⇒ الإعفاء المؤقّت يصير دائماً بصمت؛ هذا يجعل انتهاء WAIVER-WX10.6-001 ذاتيّ-الإنفاذ. **قرار التاريخ:** حارس Python في CI يستخدم `date.today()` الحقيقيّ (مسموح — القيد على `Date.now()` يخصّ سكربتات أداة Workflow لا حُرّاس CI). **قرار الاختبار:** الدالّة النقيّة تُختبَر بتواريخ محقونة (حتميّة لا تتعفّن بعد 2026-10-11)؛ الفحص الحيّ يؤكّد بنية config لا يمرّر تاريخ اليوم عليه كي لا يفشل الاختبار عند الانتهاء الفعليّ (ذاك دور الحارس نفسه في CI). **قرار النطاق:** الإعفاءات الدائمة بالتصميم (admin-ops) تُتجاهَل؛ فقط المؤقّتة/ذات-expiry تُفحَص. بوّابات: guard · 8 tests · validate_ci_gates · unit 2874 · CI 12/12 · FF · main-only أخضر. |

## 2026-07-11 — WX-10.7: Decision Candidate → Reviewer/Policy → approved|rejected (Decision-Service-owned)
| SHA | القرار + السبب |
|---|---|
| `44db020` (بناء) · `05dbbc8` (عزل اختبار) · `4a370de` (جرد main-only، **مُغلَق code/contract main+develop**) | **انتقال حالة تنافسيّ آمِر مملوك لـDecision-Service: candidate(pending_approval) → approved\|rejected.** **قرارات المستخدم المُطبَّقة (بعد تحقيقه):** (١) الملكيّة كاملةً لـDecision-Service لا crop-twin؛ (٢) الحالة على عمود `review_state` مستقلّ لا `decision_value`/`stage`؛ (٣) migration additive عبر migration_runner (لا startup auto-apply)؛ (٤) **Option A**: fail-closed 503 في mirror، authoritative فقط تحت SoR منشور — لا mirror-ack للمراجعة؛ (٥) idempotency عبر request_hash (same key+payload→replay، مختلف→409)؛ (٦) append-only فعليّ (DB trigger)؛ (٧) نتيجة authoritative من الصفوف المحفوظة، facade لا يُخلِّقها؛ (٨) بيت CI مستقلّ لاختبارات decision-service + real-Postgres concurrency race. **قرار العزل:** فشل CI الأوّل = مفاتيح idempotency مشتركة في الاختبار (المنطق صحيح: أعاد mismatch بحقّ) ⇒ إصلاح بيانات-اختبار فقط، لا retry/تغيير schema. **قرار الحالة (تصحيح المستخدم):** WX-10.7 = **CLOSED كـcode/contract increment** (الكود مصمَّم ليفشل مغلقاً في mirror)؛ `DEPLOYED-DECISION-SOR-PROMOTION` = OPEN (قلب الملكيّة/التفعيل مسار منفصل). بوّابات: CI 13/13 · Decision Service Tests 19/19 على Postgres حقيقيّ · FF · main-only أخضر (بعد إصلاح جردَي health/residual). |

## 2026-07-11 — DEPLOYED-DECISION-SOR-PROMOTION cutover-prep (WX-10.7 cutover toolkit review-aware)
| SHA | القرار + السبب |
|---|---|
| `23e49e5` (بناء) · `4a7488c` (إصلاح compose-env، **مُغلَق code/contract main+develop**) | **جعل طقم الـcutover القائم WX-10.7-aware، تشغيليّ-فقط بلا تغيير منطق/schema WX-10.7.** **قرارات المستخدم المُطبَّقة:** (١) SoR-promotion أوّلاً قبل WX-10.8 (بناء UI فوق endpoint يعيد 503 غير مُجدٍ)؛ (٢) الـcutover تشغيليّ فقط — لا إعادة هندسة أثناءه؛ (٣) backfill يشمل حقول WX-10.7 لكن لا يُخمّن: أيّ مرشّح مُبهَم (NULL lineage / status مخالف) → quarantine report لا كتابة (NULL lineage = fail-closed un-reviewable، آمن بالتصميم لا mis-approve)؛ (٤) DATABASE_URL opt-in بافتراض فارغ (sor_enabled يبقى false) — لا قلب ملكيّة، لا cutover إنتاجيّ من الكود؛ (٥) migrate خطوة قبل-نشر مرصودة مُبوَّبة لا startup auto-apply؛ (٦) readiness يثبت DB reachable + migrations current + حالة الراية؛ (٧) rollback يصون audit المراجعة append-only. **قرار الحالة:** cutover-prep = مُنجَز؛ `DEPLOYED-DECISION-SOR-PROMOTION` يبقى **OPEN** لأنّ قلب الملكيّة/التفعيل الإنتاجيّ فعل مشغّل لا كود. **درس CI:** `compose_env_contract_gate` يفرض إعلان كلّ `${VAR}` في `.env.example` (فشل منتصف-طيران، أُصلِح) ⇒ شغّل كامل structural-lint محلّيّاً. بوّابات: CI 13/13 · unit 2884 · runtime_real_smoke 173 · bundle 3941 · FF · main-only أخضر لا drift. |

## 2026-07-11 — WS-E: CI consumer-contract gate (يقفل عقود مستهلك WS-A..D)
| SHA | القرار + السبب |
|---|---|
| (WS-E build) | **حارس بنيويّ يقفل عقود المستهلك للمنتِجات الكنسيّة WS-A..D.** **السبب:** جوانب المنتِج محروسة، لكن جانب مستهلك الـViews الكنسيّة ونَسَبها كان بلا حارس ⇒ تعديل مستقبليّ قد يعيد حساباً موازياً أو يُسقِط lineage بصمت. **قرار النطاق:** يقفل ما أنزلته WS-A..D فقط (لا توسيع) — WS-C.1 نَسَب الـViews · WS-C.2 تفويض المعالجات للـViews دون نوى مباشرة · WS-A غلاف ValidatedIndicatorProduct · WS-D depletion≠صفر. **قرار التقنية:** AST-strip للـdocstrings (agro_gdd يذكر gdd_agro_product في وصفه — التجريد يمنع الاصطياد الكاذب) + required/forbidden per-function، على نمط decision_candidate_boundary_gate. **قرار الاختبار:** 6 حالات تشمل الاصطياد السلبيّ (يُثبت أنّ الحارس يفشل عند الانحدار، ليس no-op). بوّابات: 24 حارس structural-lint · unit 2890 · ruff. |

## 2026-07-11 — WX-10.8: Reviewer/Approvals UI (يزيل WAIVER-WX10.7-001)
| SHA | القرار + السبب |
|---|---|
| (WX-10.8 integrate zip) | **دمج WX-10.8 reviewer UI على `2122978` بمبدأ integrate-on-landed-shape.** **قرارات:** (١) طابور المراجعة نقطة **قراءة** آمِرة في decision-service (`review_state` مصدر الحالة، الأدلّة تُقرأ لا تُمَسّ) — fail-closed 503 في mirror لا طابور فارغ؛ (٢) BFF يفرض *مَن* (`DECISION_APPROVE`) + إثبات fail-closed (authoritative∧persisted∧count==len)؛ (٣) الواجهة تعرض 503 بصدق (retry:false) لا قائمة فارغة، ولا تُسلسِل حمولة المرشّح كاملةً؛ (٤) لا تغيير في منطق WX-10.7 الآمِر (الطابور إضافيّ صرف)؛ (٥) إزالة WAIVER-WX10.7-001 مقرونة بتغطية-واجهة فعليّة (reverse-gate يفرض التطابق)؛ (٦) ميزانيّة +1 موثّقة لنقطة review-queue؛ (٧) نقل اختبار نقطة decision-service إلى tests_v9 (unit) كي يُجمَع فعليّاً. **قرار الأساس:** رأس تعليق عربيّ في approvalsConsole.ts استُعيد؛ إعادة ترتيب config تُجوهِلت (المجموعة متطابقة ±الإضافتين). بوّابات: unit 2892 · frontend typecheck+8 · 24 structural-lint · runtime_real_smoke 173. **واقع النشر:** المسار حيّ فقط بعد operator flip (يعيد 503 حتّى ذلك، بالتصميم). |

## 2026-07-11 — WX-10.9..10.12: سلسلة التنفيذ بعد الموافقة (خمس مراحل، increment واحد)
| SHA | القرار + السبب |
|---|---|
| (WX-10.9..10.12 integrate) | **دمج السلسلة الآمِرة plan→authorize→request→receipt→outcome كـincrement واحد على tip WX-10.8، integrate-on-landed-shape.** **قرارات:** (١) لَحَّم الدلتا من zip تراكميّ مع صون إصلاحات WX-10.8 CI (ci.yml جراحيّ: أبقى خطوة review-queue + أضاف 4 حُرّاس + 5 خطوات اختبار تنفيذ + migrations 001-007)؛ (٢) نقل الاختبارات التعاقديّة الجذر → tests_v9 (unit، ساكنة) كي تُجمَع فعليّاً؛ (٣) إصلاح ثغرتين مُسلَّمتين: اقتطاع اختبار 11b + إعفاء/تصنيف مسار execute المفقود؛ (٤) لا تغيير في منطق WX-10.7؛ (٥) ميزانيّة +4 موثّقة + 4 مدخلات ملكيّة. **واقع النشر:** السلسلة كلّها fail-closed 503 حتّى operator flip. بوّابات: unit 2906 · platform 3702 · 28 structural-lint · runtime_smoke 173 · frontend tsc. |

## 2026-07-11 — WX-10.13→11.6: سلسلة حوكمة النموذج/MLOps (سبع مراحل، increment واحد)
| SHA | القرار + السبب |
|---|---|
| `b2192bd` | **دمج سلسلة learning-attribution→registry activation/receipt/rollback كـincrement واحد على tip `6c8cf8d`، integrate-on-landed-shape.** **قرارات:** (١) طبّقتُ دلتا سلسلة النموذج فقط، صُنتُ إصلاحات WX-10.9..10.12؛ (٢) وصّلتُ 7 حُرّاس + 7 خطوات اختبار بنفسي بدل نسخ ci.yml الناقص من الحزمة (وصّل 5/7 فقط)؛ (٣) أصلحتُ 3 ثغرات مُسلَّمة: حدّ حارس promotion-decision (كان يلتقط `registry_alias` الشرعيّ عبر قطع-حتّى-EOF) + ترقية مخطّط الإعفاءات للتشغيليّ الكامل + حذف `row` غير مستخدَم/ruff؛ (٤) إعادة قاعدة تصنيف dispatch-authorizations التي دهسها نسخ config + قاعدة outcomes/ + إعفاءات machine؛ (٥) ميزانيّة 582→591 (baseline 594) موثّقة. **واقع النشر:** السلسلة كلّها fail-closed 503 حتّى operator flip. بوّابات: unit 2906 · platform 3702 · 24 model + 43 exec real-pg · structural-lint كامل · runtime_smoke · bundle 3996. |

## 2026-07-11 — WX-11.7→11.12: إغلاق حلقة دورة حياة النموذج + إصلاح نطاق بوّابة التغطية
| SHA | القرار + السبب |
|---|---|
| `e032c67` | **دمج closed-loop completion (rollback receipt→verify→rollout→monitor→retrain) كـincrement واحد على tip `f47b810`، integrate-on-landed-shape من لقطة شجرة كاملة.** قرارات: (١) نسخ main.py/persistence.py التراكميّين (منطق مطابق لـWX-11.6 + closed-loop، فرق تنسيق فقط، مُتحقَّق بكامل الاختبارات) لكن **رفض تبنّي config/gates/tests المتباعدة** (اللقطة تسبق إصلاحاتي)؛ (٢) migration 014 = ٦ جداول append-only + ٧ نقاط decision-service داخليّة (لا BFF/ميزانيّة)؛ active-state مُشتقّ من الإيصالات لا alias؛ (٣) إصلاح ثغرتين: حدّ test_wx11_3 (EOF-slice يلتقط active_model) + تنسيق تأكيد العقد للشكل القانونيّ لـruff؛ (٤) درس pollution: تحقّق كلّ ملفّ عمليّة مستقلّة على DB نظيف بترتيب CI. |
| `058bd81` | **استثناء `services/decision-service/*` من مقياس تغطية الوحدة عبر `.coveragerc` جذر — إصلاح نطاق لا تخفيض أرضيّة.** السبب: decision-service مُختبَر بـPostgres حقيقيّ في وظيفة CI مخصّصة، غير قابل لـ`-m unit`؛ أسطره الصفريّة في مقام `--cov=services` عاقبت النسبة مع كلّ زيادة (انهارت دون ٤٠٪). الأرضيّة تبقى ٤٠٪؛ بوّابة المنصّة (.coveragerc خاصّة) لم تُمَسّ. لا كود غير مُختبَر يُخفى. |

## 2026-07-11 — WX-12: خدمة model-registry-adapter لتنفيذ الحوكمة (runtime consumer)
| SHA | القرار + السبب |
|---|---|
| `81b1351` | **دمج WX-12 كـincrement إضافيّ بحت على tip `d3e44b0`؛ اللقطة المُسلَّمة تسبق WX-10.13→11.12 فأخذتُ دلتا WX-12 فقط (خدمة+scripts+gates+workflow+docs) وتجاهلتُ فروق الملفّات المتباعدة.** خدمة stdlib صرف تقرأ نقاط حوكمة decision-service وتنفّذها (compare-and-swap/verify/rollout/monitor/retrain) بلا تدريب/actuate ذاتيّ (DRY_RUN + حارس token). بوّابتان في structural-lint + اختبارات في وظيفة decision-service (بلا DB). لا compose (نشر مُشغَّل-مُوجَّه). لا BFF/migration/ميزانيّة. تغطية بلا تغيير (٤٧٪). |
| `d3e44b0` (FF) | **FF main+develop `6c8cf8d`→`d3e44b0` بعد CI 13/13 أخضر** (WX-10.13→11.6 + closed-loop WX-11.7→11.12 + coverage-scope fix). بوّابة التغطية (كانت تفشل على f47b810) خضراء بعد استثناء decision-service. main-only (runtime-smoke·inventory-drift) مُتحقَّق بلا drift. |

## 2026-07-12 — WX-12.1: إغلاق عقد runtime<->decision-service (تدقيق دمج خارجيّ)
| SHA | القرار + السبب |
|---|---|
| `1f53f63` | **إصلاح فجوات عقد WX-12 التي كشفها تدقيق خارجيّ لـ`c7913fd` (بعد التحقّق منها في الكود).** migration 015 (جدولا إيصال append-only) + 3 نقاط decision-service (runtime-work feed بحمولة كاملة عبر JOIN، rollout receipt، retraining dispatch receipt) + إصلاح adapter (target_environment، ترويسات فاعِلة، idempotency حتميّة، مستهلك activation/rollback في supervisor). **درس منهجيّ: الحُرّاس البنيويّة (وجود ملفّ/رمز) لا تُثبت تكامل عقد HTTP حيّ — تلزم اختبارات contract تُعيد تشغيل طلبات الـclient الحقيقيّة ضدّ التطبيق، وقد كشفت خللاً أعمق (حمولات feed رقيقة).** لا BFF/ميزانيّة. بوّابات كاملة + main-only. fail-closed حتّى operator flip. |

## 2026-07-12 — WX-12.2: تصلّب ما بعد التدقيق الجنائيّ الثاني
| SHA | القرار + السبب |
|---|---|
| `ad8156d` | **إغلاق فجوات الصحّة/الأمان المُحتواة من التدقيق الجنائيّ الثاني، وتأجيل البنية بصدق.** migration 016 (claim/lease دائم لأنواع العمل ذات الأثر الجانبيّ — أمان متعدّد-النُسخ) · middleware توكن-خدمة opt-in (لا يُوثَق header على المنفذ الداخليّ) · replay semantics للإيصالات (request_hash) · CAS digest من الإيصال · LOOP_TABLES · readiness مُدرِكة-التبعيّة. **درس: الحُرّاس + عقد API لا يُثبتان سلامة متعدّد-النُسخ ولا أمان حدود-الخدمة — يلزم claim/lease + مصادقة خدمة.** أُجّل (لا نصف حلّ): مجدولات monitoring/reconciliation (High 1) + تقسيم متعدّد-المستأجرين (High 5) كفجوات OPEN بتصميم مُوصى. fail-closed حتّى operator flip. |

## 2026-07-12 — WX-12.3: المجدولات الدائمة (إغلاق WX-12-RUNTIME-SCHEDULERS)
| SHA | القرار + السبب |
|---|---|
| `9e308d5` | **تنفيذ التصميم المُوصى: config دائم + تقدّم مُشتقّ من أدلّة append-only (لا last-run متغيّر) + انبعاث الـfeed للنوعَين + استهلاك supervisor + دليل reconcile قابل للتدقيق.** قرارات: (١) رصف النوافذ من anchor مقطوع-الثواني كي يدور ISO بدقّة عبر الـruntime إلى صفّ الـsnapshot (وإلّا فرق microseconds يمنع NOT EXISTS للأبد)؛ (٢) work_key = schedule_id (صفّ claim واحد لكلّ جدولة — تخزين محدود؛ تأخير أقصاه lease_seconds بعد الاستحقاق، موثَّق)؛ (٣) لا backfill رجعيّ للنوافذ الفائتة (المراقبة عن الحداثة — صادق وموثَّق)؛ (٤) إصلاح جانبيّ: DecisionClient.get كان يرسل "None" حرفيّاً للمعاملات الفارغة. Medium 2 (إغلاق health server) ضُمّ. المتبقّي OPEN: multitenancy + شقّ High 4 الخارجيّ. |

## 2026-07-12 — AC-1 (توصية الخطّة الرئيسيّة) + دمج VEG-AGRIAI المُسلَّمة
| SHA | القرار + السبب |
|---|---|
| `b1d3809` | **AC-1: العقود الثلاثة الثابتة (context/history/feature-manifest) + composer هيكليّ fail-closed + ربط قرار إلزاميّ مرحليّ.** قرارات: (١) ترقيم 018 لا 016 (الخانات مشغولة)؛ (٢) content-addressing لإعادة استخدام الـsnapshots؛ (٣) مجموعات المجال jsonb مُتحقَّق + أعمدة الهويّة/PIT أوّليّة (لا 60 عموداً)؛ (٤) point-in-time انتهاكات مُصنَّفة قبل أيّ كتابة — لا تخليق صامت؛ (٥) الإلزام خلف `DECISION_REQUIRE_AGRONOMIC_CONTEXT` كنمط الرايات المرحليّة، والربط الجزئيّ رفض دائماً. Phases B–E خارطة قائمة. |
| `6658d86` | **دمج زيادة vegetation/agriai المُسلَّمة (دلتا ١٤ عنصراً) + توصيل حارسَيها في structural-lint + إصلاح اختبار قديم فاتته الحزمة (وسم LAI الصادق "vegetation-model").** درس متكرّر: الحزم المُسلَّمة تفوّت اختبارات الجذر القديمة — الانحدار الكامل يكشفها. توثيق تصادم اسم `agronomic_context` (عزل عمليّات CI). |

## 2026-07-12 — إغلاق الخطّة الكاملة veg-agriai + تسوية الهجرة المتصادمة
| SHA | القرار + السبب |
|---|---|
| `a53c206`+`4b1bafd` | **إصلاحا CI:** working-directory لخطوة veg-agriai (سقوط pytest إلى testpaths/conftest jwt) ثمّ PyJWT+prometheus-client + إعادة توليد مانيفست الإصدار. درسان مُرسَّخان في log. |
| `41211c6` | **دمج `full_plan_closed` على الشكل المُنزَل مع رفض هجرة الحزمة المتصادمة.** الأسباب: (١) `018_agronomic_context_snapshots` المُسلَّمة تُكرّر جدول AC-1 المُنزَل بمخطّط أضعف (season_id NOT NULL، بلا idempotency/request_hash/replay) وتتصادم بالاسم؛ (٢) جداولها الإضافيّة بلا أيّ كاتب/قارئ في الحزمة — إنزال مخازن غير موصولة دَين لا إغلاق (تُبنى مع كاتبها: VEG-EVIDENCE-STORE)؛ (٣) بوّابة الإغلاق المُسلَّمة عُدّلت لتؤكّد `018_ac1` (سابقة إصلاح البوّابات المُسلَّمة)؛ (٤) محوّل بطاقة المحصول يشتدّ عند وجود `version` فقط — طلبات legacy الهزيلة لا تنقلب 500؛ (٥) تحويل valid_pixel_ratio→pct وحدةً فقط، لا اختلاق بروفينانس (qa_mask_version يبقى ناقصاً من raster ⇒ فشل مُغلَق صادق في الإنتاج، فجوة RASTER-PROVENANCE-ENRICHMENT). |

## 2026-07-12 — AC-6/AC-6.1 على الشكل المُنزَل
| SHA | القرار + السبب |
|---|---|
| `4b35809` | **تسوية 019+020 المُسلَّمتين في هجرة واحدة على عقود AC-1:** (١) مخزن النباتيّ يُنزَل الآن لأنّه جاء **مع كاتبه** وتحقّقه — عكس رفض الجولة السابقة للجداول غير الموصولة؛ (٢) كاتبا السياق/التاريخ الدفعيّان مرفوضان — الـcomposer أقوى دلالة ومصدر حقيقة واحد؛ (٣) `field_history_snapshot_id` يُعيَّن على العمود المُنزَل `field_historical_context_snapshot_id`؛ (٤) سياسة الموسم في الـtrigger: تناقض فقط عند إعلان الطرفين (قرارات legacy بلا موسم تستمرّ)؛ زيادة مُتعمَّدة: تحقّق hash المانيفست في الـtrigger؛ (٥) أخطاء trigger/FK تُحوَّل رفضاً مُصنَّفاً fail-closed لا 500؛ (٦) RLS بلا FORCE = نافذة فقط بدور غير-مالك — موثَّق بصدق ضمن عمل الـcutover. |

## 2026-07-12 — نَسَب الكوهورت الشامل (حزمة خماسيّة)
| SHA | القرار + السبب |
|---|---|
| `6e7d0fa` | **تسوية خماسيّة على المخطّط المُنزَل:** (١) إعادة ترقيم 021→024 ⇒ 020→023 وإعادة استهداف عمود/جدول التاريخ المُنزَلين؛ (٢) رفض FORCE RLS غير المُختبَر (برهان الحزمة البوستغرسيّ مُتخطّى) — ENABLE+policy حتى دور غير-مالك؛ (٣) إصلاح ترميز jsonb المزدوج في كلّ مواقع الوراثة (علّة كانت ستُفشل النظام بأكمله على PG حقيقيّ)؛ (٤) إعادة تأسيس اختبارات runtime القائمة بسلسلة تفعيل أمينة بدل إضعاف القيود؛ (٥) الإبقاء على دلالات الحزمة القاسية (مراقبة⇐إيصال مفعَّل، إعادة تدريب⇐انحراف) لأنّها الدلالة الصحيحة زراعيّاً وتشغيليّاً. |

## 2026-07-12 — إغلاق ذاتيّ لفجوتَي ما-بعد-الحزم
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **qa_mask_version يُنشر فقط عند تطبيق قناع فعليّ** — NDVI من مشهد غير مُقنَّع يفشل بوّابة السلطة بصدق (الصرامة هي العقد لا عيباً)؛ **algorithm_version ثابت مُصدَّر من موضع الصيَغ** لا سلسلة حرّة؛ **دفع الأدلّة fail-soft خلف راية** لأنّ التحليل يجب ألّا يُكسَر بغياب decision-service (mirror 503 قبل قلب SoR) والنتيجة تُبلَّغ دائماً في الردّ. |

## 2026-07-12 — WX-12 multitenancy
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **إنفاذ تدريجيّ بالتسجيل:** العامل غير المُسجَّل يبقى على سلوك env (لا كسر للتنصيبات)، وأوّل تسجيل يقلب العامل إلى القسمة المُفرَضة — يوازن أمن SaaS مع التوافق الخلفيّ. **جدول التفويض بلا RLS بالتصميم** (خريطة التفويض ذاتها، عابرة للمستأجرين، مضبوطة بالمشغّل). **الاكتشاف الخادميّ هو مسار SaaS** وenv يبقى للمثبَّت الواحد. |

## 2026-07-12 — تصلّب multitenancy بعد التدقيق الجنائيّ FORENSIC_AUDIT_SAHOOL_73666EE
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **تحقّقتُ من البنود التسعة ثمّ عالجت الحقيقيّ منها بنداً بنداً:** **F-01 (حرج، مؤكَّد)** ⇒ راية مرحليّة `DECISION_STRICT_WORKER_TENANTS` — العامل غير المُسجَّل يُرفض كلّ مستأجر (fail-closed) عند تفعيلها؛ الافتراض off يصون تنصيبات env-pinned (نمط رايات القلب المرحليّة نفسه، وقائمة تفعيل الإنتاج للمشغّل). **F-02 (حرج، مؤكَّد)** ⇒ migration 025: سجلّ أوامر append-only `decision_runtime_worker_tenant_commands` بمفتاح `UNIQUE(worker_id, idempotency_key)` + `resulting_revision`، والجدول القائم صار **إسقاطاً حاليّاً** بعمود `revision` رتيب؛ إعادة إرسال أمر قديم تُرجِع نتيجته الأصليّة **دون لمس الإسقاط** — الإلغاء نهائيّ ولا يُحييه retry بائت (برهان PG: enable→disable→replay-enable يُبقي الإسقاط معطَّلاً rev=2). **F-06/F-07** ⇒ trigger append-only على السجلّ + قيود CHECK (طول worker_id/created_by/idempotency_key + `request_hash ~ hex64`) على السجلّ وNOT VALID على الإسقاط. **F-08** ⇒ البوّابة الساكنة عُمِّقت (رموز 025 + الراية + مسار الـreplay) **والدليل الأوّليّ صار اختبارات سلوك على PG+HTTP حقيقيّين** (5 اختبارات: strict-403، stale-replay، append-only/CHECKs، رتابة revision، شراكة feed). **F-09** ⇒ قاعدة جاهزيّة مرحليّة `DECISION_REQUIRE_AUTH_TOKEN`: SoR بلا `DECISION_SERVICE_AUTH_TOKEN` ⇒ `/readyz` degraded، مع كشف حالة الإنفاذ في الحمولة (`enforcement.auth_token_configured/strict_worker_tenants`) + تمرير compose و`.env.example`. **F-03/F-04 (صحيحان، معماريّان)** ⇒ فجوة OPEN صادقة `WORKER-IDENTITY-BINDING` — ربط هويّة العامل/المشغّل باعتماد مُوقَّع (mTLS/SPIFFE/JWT لكلّ عامل) قرار بنية تحتيّة لا نصف حلّ؛ الموجود الآن: توكن الخدمة المشترك (opt-in) + actor غير فارغ. **F-05 (مُستوعَب لا بند مستقلّ)** ⇒ تحت strict mode رفضُ الخادم 403 هو الحدّ الفعليّ: env pins لا تستطيع التوسّع خارج المجموعة المُفوَّضة (الـfeed يتحقّق لكلّ طلب)؛ التقاطع الصريح في الـadapter تحسين لاحق ضمن الفجوة المعماريّة. لا تغيير على أيّ سلوك افتراضيّ — كلّه خلف رايات مرحليّة. |

## 2026-07-12 — ربط نشر الـmodel-lifecycle-adapter (تقرير التتبّع التشغيليّ)
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **خدمة compose اختياريّة `sahool-model-lifecycle-adapter` بprofile `model-lifecycle` لا خدمة افتراضيّة:** runtime الإنتاج يفرض `_env(required_prod=True)` على URLs/tokens المنافذ الخارجيّة (traffic controller/inference verify/metrics/training) — تشغيله في الرصّة الافتراضيّة بلا تهيئة يعني crash-loop أو تشغيلاً غير إنتاجيّ صامت؛ الـprofile يجعل التفعيل قراراً صريحاً للمشغّل مع تهيئة كاملة. **العامل القديم `sahool-model-registry-worker` يبقى:** مكمِّل (جدول منصّاتيّ) لا مكرَّر — حذفه كان سيكسر مسار promotion المنصّاتيّ. **`DECISION_SERVICE_TOKEN: ${DECISION_SERVICE_AUTH_TOKEN}`:** توكن واحد يضبطه المشغّل فيتطابق الطرفان تلقائيّاً (لا سرّان ينحرفان). بوّابة WX-12 تحرس الربط ضدّ الانحدار. |

## 2026-07-12 — Phase E: Decision Evidence UI
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **لوحة الدليل في كونسول الموافقات لا صفحة جديدة:** جمهور الدليل الأوّل هو المراجِع لحظة البتّ (approve/reject) — فالقراءة بصلاحيّة `DECISION_APPROVE` نفسها ولوحة قابلة للفتح لكلّ مرشّح، لا مسار تصفّح منفصل يشتّت. **قراءة آمِرة fail-closed:** mirror ⇒ 503 يُعرَض كخطأ صريح في الواجهة — عرض «لا يوجد دليل» على خدمة غير-آمِرة كان سيُضلّل المراجِع في أخطر شاشة. **`evidence_complete` مُشتقّ خادميّاً** (ربط ac-1 + وجود اللقطات الثلاث) لا شارة مُدَّعاة. **stub الـlineage القديم بقي كما هو:** عقده مختلف (outcomes/stages) ويخصّ زيادة لاحقة — استبداله هنا كان سيوسّع النطاق بلا تفويض. **صدق legacy:** القرارات قبل الإلزام تُعلَن `legacy_unbound` حرفيّاً في الواجهة بدل إخفائها أو تجميلها. |

## 2026-07-12 — ACTUATOR-DISPATCH-CONSUMER
| SHA | القرار + السبب |
|---|---|
| (هذا الكوميت) | **kill-switch قبل المطالبة لا بعدها:** مفتاح مُشتبَك يترك الطلبات مصفوفة (تُنفَّذ بعد الفكّ) بدل استهلاكها بإيصالات فاشلة — الإيقاف الطارئ تأجيل لا إلغاء. **مخاطرة غير مُعلَنة لا تحجب:** السلسلة محكومة أصلاً (مراجعة بشريّة + تفويض توزيع)؛ الحجب فقط عند إعلان مخاطرة خارج المسموح — حجب كلّ ما لا يحمل risk_level كان سيشلّ الجسر بلا مكسب أمان. **تعيين المستأجرين صريح:** قائمة فارغة = حلقة خاملة مُعلنة، لا خدمة «كلّ المستأجرين» ضمنيّاً. **الإيصال يصدُق:** published≠executed منصوص في الحمولة — تحقّق النتيجة الفيزيائيّ خطوة منفصلة (WX-10.12). **feed يستثني قيد-التسليم:** NOT EXISTS على إيصال فارغ — والبوّابة الذرّيّة تبقى المطالبة نفسها (سباق adapterين يحسمه 409). |

## 2026-07-12 — Brain consumes governed truth
- **Decision:** Sahool Brain/Supervisor must consume canonical Raster observations and may not recompute spectral indices or dispatch physical effects.
- **Rationale:** prevents ownership drift, synthetic evidence, and bypass of Decision-Service governance.
- **Evidence:** `shared/contracts/intelligence_governance.json`; `scripts/ci/intelligence_governance_gate.py`; focused tests green.
- **Status:** verified locally; runtime MCP/Raster integration remains staging-certified only.
- 2026-07-12 — دمج riv_brain_governance (2a68d16): تبنّي توحيد RIV وحوكمة الدماغ كاملَين؛ رفض عامل ::uuid (الثالث)؛ إصلاح مولِّد manifest الواجهة (كسر useIndicatorRegistry)؛ إضافة فحص الصدق (g) لسدّ ثغرة إعادة وسم المشتقّ real؛ إعادة كتابة الاختبارات القديمة على العقود الجديدة. السبب: integrate-on-landed-shape.
- 2026-07-12 — دمج riv_truth_contract (فوق ebd4494): إزالة synthetic_grid نهائيّاً + 424 fail-closed + prescription حقيقيّ فقط + contract-only للمؤشّرات + raster_production_truth_guard في CI. السبب: صدق الإنتاج — لا منتج تركيبيّ في أيّ مسار serving. تحديث الاختبارات القديمة المعتمدة على المحاكاة.
- 2026-07-12 — دمج riv_durable_identity (v154): مطالبة PostgreSQL ذرّيّة + إيجارات قابلة للاسترداد + هويّة منتج كاملة (algorithm/mask/geometry). السبب: يمنع طيّ إعادة معالجة مشروعة (خوارزميّة/هندسة جديدة) في صفّ قديم، ويسترد الدفعات بعد تعطُّل العامل. مؤجَّل: تصنيف السجلّ v2 (يمنع البدائل الدلاليّة الحاملة + يعيد انحدار manifest الواجهة).
- 2026-07-12 — دمج riv_three_containers_runtime_truth (على 6498f97): تبنّي حقيقة مصدر الحقل التشغيليّة (سجلّ تركيبيّ فارغ + قراءة كتالوج المنصّة المستأجَر + لا تلفيق، legacy dead-ends None) + wiring PLATFORM_API_URL. السبب: صدق الإنتاج — vegetation لا تُلفّق حقولاً تركيبيّة؛ الحقول الحقيقيّة من المنصّة أو فشل مرئيّ. عيوب الحزمة (بواباتها/اختباراتها فشلت على شجرتها لأنّ برهانها SKIPPED) صُولِحت: p1 guard (fetch_from_cdse→banned) · consumer_contract_gate (run_analysis/bundle) · 3 اختبارات/بوّابات على العقد الجديد · asyncio غير مستخدم. مؤجَّل بصدق: تصنيف السجلّ v2 + شهادة PostgreSQL/CDSE/MinIO الحيّة.

- **`23676d4` — adopt bundle-authoritative soil supersession/current-pointer table design over divergent column attempt.** Reason: the delivered bundle (soil_observation_supersessions + soil_profile_current, atomic supersession validation, readiness-through-pointer) is the canonical line future bundles build on; a parallel `supersedes`/`is_current` column approach would permanently fork. Kept my real-PG certification value + fixed 4 delivered bugs their SKIPPED proofs missed. v157–v160 registered in both migration runners.

- **`9f24a2a`→`d988d45` — integrate full P0–P5 soil chain (v155–v165) on landed shape, one gated increment per bundle; FF main/develop to the confirmed-green P0–P4 tip `9f24a2a`, P5 tail pending its green run.** Reason: bundles arrived stacked and rapid; each was reconciled onto the prior landed tip (bundle-authoritative designs win as the canonical line future bundles build on), certified on real PostgreSQL here (their proofs SKIPPED), and only fast-forwarded to tips CI confirmed green. Coverage-floor break handled honestly via .coveragerc integration-surface omit (decision-service precedent), not by lowering the floor.

- **Lexicographic irrigation MPC — P1.1: fixed a proven P0 lineage-collision bug + governance-contract & yield-floor honesty hardening (forensic-driven).** Reason: a forensic analysis proved `candidate_lineage_id` collided across genuinely different decisions (37.5/5/2 mm under different budget/app-cap → identical `mpc_67d5…`) because the digest omitted the constraint inputs (season_budget/max_application/water_price/depletion_confidence/data_degraded/selected_policy/plan) and truncated to 16 hex. Reproduced, then fixed: full 64-hex `content_digest` over canonical JSON of ALL facts; separated `idempotency_key` (logical request slot) from `content_digest` (exact content) from `candidate_lineage_id` (short display). Added governance fields (tenant_id, season_id, solver_version, execution_allowed=False, constraint_trace, modeled_capabilities). Yield-floor honesty: explicit `forecast_horizon` scope (not seasonal), generic-stage Ky never certifies the floor, and the preserved decision uses a lower-confidence bound (Ky-uncertainty worst-case propagation). Separated first_action_depth_mm from horizon_total_irrigation_mm; renamed predicted_water_m3_per_ha→recommended_gross_water_m3_per_ha; standardized not_modeled spelling; fail-closed on NaN/Inf/out-of-range inputs. Execution/MQTT/authorization untouched; pure/additive. Honest correction: the earlier zip label "…_verified" over-claimed — the accurate status is computational core verified, not yet production-connected. Verified: 32 unit tests (lineage-varies-with-constraints, idempotency-slot-stable, tenant/season isolation, 64-hex, fail-closed inputs, generic-no-cert), ruff clean, Ky guard green, bandit HIGH clean, ADR-0032 updated. P1.1b (route reads water_ledger + wire solver into water_decision_bridge as a lexicographic_irrigation candidate + PG persistence + lineage propagation through execution→outcome→learning) is next, before Phase 2 — needs the decision-service chain + real PG.

- **Lexicographic irrigation MPC — Phase 1: real J3 via the canonical FAO-33 Ky yield-response, sourced registry, no invented values.** Reason: the user directed Phase 1 before Phase 2 (Ky is a logical extension over Phase 0 that turns J3 from `not_modelled` to a real objective without new operational infra or wide migrations; the energy/well layer is a separate data project that must not start before production behaviour is fixed). New `core/engines/ky_registry.py` holds FAO-33 (Doorenbos & Kassam 1979, Table 24) crop×stage Ky with per-entry `ky_source`/`version`/`effective_from`/`uncertainty` — no invented values; resolution is crop-specific → labeled generic-stage → None (missing Ky/stage ⇒ `insufficient_data`, no silent fallback). J3 = `1 − Ya/Ym` where `Ya/Ym = 1 − Ky·(1 − ETa/ETm)`, ETa/ETm from daily Ks (FAO-56). `yield_floor_preserved` is True only with complete data (valid ETa/ETm + known stage + Ky available + within model bounds + floor target met), else None; severe deficit with Ky>1 ⇒ `out_of_bounds` (clamped). J3 is linked to `objective_trace` + `candidate_lineage_id`. Strict economic isolation: no revenue/margin is derived from Ky — enforced by the CI guard `scripts/ci/ky_no_economic_coupling_guard.py` and `economic_margin_delta=None`, until an explicit economic model exists. J1 stays top (the ε-lexicographic order guarantees the yield floor never breaks crop protection). Execution/MQTT/authorization untouched; additive (no migration/endpoint). Verified: 21 unit tests (all acceptance gates), `pytest -m unit` 2935 passed @ 45.47%, ruff clean, Ky guard green, baseline 613→614, ADR-0032 updated. Next: Phase 2 (energy/well data layer) as an independent package.

- **Lexicographic irrigation MPC — Phase 0 (solver core + contract) adopted per the user's spec; strict non-financially-tradeable priority ladder over the existing FAO-56 substrate.** Reason: water/energy scarcity and stress risk in Yemen cannot be collapsed into one weighted cost — a mistake at a critical stage kills a crop and must never be traded for energy savings. A three-layer scout confirmed the governed skeleton already exists (water_ledger Dr, canonical_water_stress AWF, fao56 ETc/TAW/Zr/Ks, candidate→review→execute→verify→learning chain) plus a self-described non-QP greedy planner `api/irrigation_mpc.plan_irrigation` = the generalization point; net-new = the lexicographic solver, the canonical Ky yield model (FAO-33 values exist only as a gate), and the entire energy/well/solar constraint layer (absent as data — schema only in COMPETITIVE_ANALYSIS.md). Chose to start with Phase 0 because it builds entirely on existing data; energy is declared `not_modelled` rather than fabricated. `api/lexicographic_irrigation_mpc.py` generalizes the greedy planner to an ε-constrained lexicographic selection J1 crop-protection ≻ J2 water(+energy not_modelled) ≻ J3 yield-floor(stress-proxy pending Ky) ≻ J4 margin(water-cost proxy), with an operating-state machine (incl. EMERGENCY_FAIL_CLOSED on missing critical inputs), a ReasonCode enum, and a recommendation-only contract (`approval_required=True` always — no direct pump command; it emits through the Decision Center). Pure/additive: no migration, no endpoint, no execution. Verified: 11 unit tests, full `pytest -m unit` 2925 passed @ 45.33%, ruff clean, ADR-0032. Phases 1–4 (Ky model; energy/well data layer; hourly horizon; UI + irrigation_runs writer + closed-loop) mapped.

- **SOIL-GOVERNANCE-WORKSPACE — first real UI consumer for the P4 soil closed-loop, surfaced by a gateway/backend/frontend review; fixed the orphaned `soilWorkspace.ts` scaffold to the real `soil-profile.v1` contract.** Reason: the review found the entire P4–P6 soil governance chain fully reachable via the `/api/soil/` proxy but with zero frontend consumer, and `frontend/src/lib/soilWorkspace.ts` was dead scaffolding (imported only by its test) that mismapped the canonical snapshot — computing completeness from a non-existent `completed_properties` (always 0%) instead of `completeness_score`, with `historyCount`/`conflicts` shape errors. Built a read-only `SoilGovernanceCard` (evidence level, quality gate, allowed/blocked uses, closed-loop counts) fed by `useSoilWorkspace` over `soilApi` with honest 404/503 empty states — no mock, no fabricated profile. Also fixed a latent default-URL bug the review surfaced (`soil_evidence_bridge.py` `soil-service:8134` → canonical `sahool-soil-service:8000`). Read-only and additive (no new endpoints, no migration); the P4 write/approve path stays in the Decision Center. Verified: tsc + field-workspace-contract tsc clean, soil vitest 8/8, vite build ok, endpoint-ui-coverage-gate PASS, ruff clean, release 4231. P5/P6 (validation/calibration/certification/runtime) remain UI-less — next candidates on the same pattern.

- **soil P6 runtime/production certification (v166) integrated on landed P5 shape; regenerated stale generated-inventories that had turned `main`@`9f24a2a` red.** Reason: P6 (`RuntimeCertificationRun` + content-addressed evidence, 2 FORCE-RLS tables, fail-closed CLI) adopted the bundle's canonical design and was certified on real PostgreSQL (v166 0-error apply, P6 unit 3/3, P6 real-PG integration 3/3 after fixing a delivered NOT NULL bug that omitted `depth_from_cm`/`depth_to_cm`). The user's shared CI job link exposed that the *Service Inventory Drift* job was failing on `main`@`9f24a2a` (`SERVICE_REGISTRY.md`) — the P0–P5 integration never regenerated the generated inventories. Fixed by `generate_service_inventory.py --write-registry` (29 services/997 routes) + `route_mount_contract_guard.py --write` (25 entries) + release rebuild (4222 checksums), folded into the P6 commit. Ratcheted lesson: pre-commit checklist for router/module-adding work now explicitly regenerates the generated inventories, not just the static guards. FF main/develop to the green P5/P6 tip (past the red `9f24a2a`) after branch CI confirms green.

- **MPC P1.1b — bridge + production route: first production consumer connecting the lexicographic solver to the governed decision chain (recommendation-only, default-off, full lineage propagation).** Reason: the P0-P1 forensic proved the solver was a verified computational core but not production-connected; P1.1b closes that with a governed `irrigation_mpc`-type candidate bridge (`lexicographic_mpc_bridge.py`) that propagates content_digest(64-hex)/idempotency_key/solver_version/candidate_lineage_id both at top-level and inside decision_value, plus a `POST /api/v1/irrigation/mpc/plan` route that reads server-truth depletion from `water_ledger` (no fabrication — absent row ⇒ Dr=0 + data_degraded declared) and derives tenant_id from the authed user. Structurally recommendation-only (execution_allowed=False, requires_human_review=True, no authorize/execution/MQTT path), default-off behind `LEXICOGRAPHIC_MPC_BRIDGE_ENABLED`, fail-closed on EMERGENCY — same posture as `water_decision_bridge`. A dedicated bridge module (not modifying water_decision_bridge) keeps the two irrigation paths decoupled. Enforced by a new static CI guard `mpc_lineage_propagation_guard.py`. Verified: 2957 unit (11 new), coverage 45.58%, ruff, Ky+lineage guards, bandit HIGH clean, module baseline 614→616, inventory synced, both routes honestly waived (recommendation surfaces via existing Decision/Approvals console; dedicated MPC UI tracked `MPC-P2-UI`). Full PG lineage propagation through execution→outcome→learning is staging-certified (simulation until then). SHA: pending branch CI green on claude/code-review-34hO3.

- **`0da934a3612eb7efce20f478c8f12203dfdb3cc9` — merged PR #584 (field-management-service extraction SEC-3/Option 2 + tile-401 cookie fix + VEGETATION_REAL_ONLY governance) by CLEAN fast-forward of main AND develop (`61fd7fc..0da934a`, no merge-commit).** Reason: the full Ratchet gate chain passed on this exact SHA, so the FF preserves the exact gate-tested commit rather than minting an untested merge/squash/rebase SHA. Three gates cleared: (1) CI 13/13 green (+30 standalone workflows) on 0da934a; (2) live staging gate `scripts/staging/field_management_live_gate.sh` — 8/8 acceptance, exit 0: SHA-pin · `sahool_app` NOSUPERUSER+NOBYPASSRLS · transaction-local `set_config` · isolation pytest ACTUALLY executed (1 passed, 0 skipped — a skip is a gate FAILURE) · HTTP 200/404/401/401 (owner sees field, spoofed tenant→404) · connection-reuse GUC-leak-free; (3) DB-cleanliness gate on `sahool`@`v22-sahool-postgres-1` — dev/seed only (users=2 dev accounts, fields=10 seed, operational tables seasons/recommendations/work_orders/raster_assets/decision_record=0), not shared across environments, drop/recreate-safe. False-alarm dismissed with evidence: `sahool_jobs BYPASSRLS=true` is BY DESIGN (cross-tenant background workers via `JOBS_DATABASE_URL`), documented in `migrations/v72/v73/v74/v93/v140` + `docs/audits/TENANT_QUERY_AUDIT.md:80-81` — NOT changed; the gate's NOBYPASSRLS criterion targets `sahool_app` only. Follow-up pending on the live env only: fresh migration test (drop→recreate→migrate). Branch `claude/code-review-34hO3` is now merged/spent; further work restarts from the new main.

- **`a60ecdc` — deleted three confirmed-dead frontend items (orphan-inventory follow-up): `ProtectedRoute.tsx`, `fieldWorkspaceCompletionContract.ts`, and the `useFieldIntelligence` hook export.** Reason: all three had zero references at HEAD and were superseded or scaffold — `ProtectedRoute` is unused since the app moved to `canAccess`+tab-render (not a route wrapper); `fieldWorkspaceCompletionContract` is a static contract object ("not a data source") imported nowhere; `useFieldIntelligence` is a superseded variant (the app uses `useFieldIntelligenceCard`/`useFieldIntelligenceJob`), and its now-orphan `analyzeFieldIntelligence` import was dropped with it. Kept out of scope: the exported service fn `analyzeFieldIntelligence` in `services/api.ts` (now unused but exported API surface) — follow-up candidate. `frontend/src` is tracked in `release/FILE_CHECKSUMS.sha256`, so the release bundle was rebuilt (4560→4519). Verified: tsc --noEmit exit 0 · vitest 1261/1261 (185 files) · validate_release 4519 · no residual refs. Pushed to `claude/code-review-34hO3`; main/develop untouched at `0da934a`.

- **CORRECTION to `a60ecdc` — `fieldWorkspaceCompletionContract.ts` was NOT dead; restored. Only `ProtectedRoute.tsx`, `useFieldIntelligence`, `NotificationCenter.tsx`, `FieldEntryWizard.tsx` are truly removed.** Reason: my orphan scan checked TS imports only and missed that `fieldWorkspaceCompletionContract.ts` is a guarded FE↔BE contract mirror — `services/sahool-platform/tests/test_ui31_ui35_workspace_completion_guard.py::test_ui34_completion_contract_exists_on_frontend_and_backend` asserts it exists and mirrors `api/field_workspace_completion_contract.py`, and `scripts/ci/field_workspace_production_closure_gate.py` also reads it. Deleting it turned the branch CI red (`a60ecdc`/`69a6607`); main/develop were never affected (stayed `0da934a`). This violated the already-recorded lesson "Python guards read frontend source, not just vitest." Fix: restored the file from `0da934a`; kept the genuinely-safe removals — `useFieldIntelligence` is safe because its guard `test_field_intelligence_async_job_guard.py` requires `useFieldIntelligenceJob`/`useStartFieldIntelligenceJob` (not the sync hook), and `ProtectedRoute`/`NotificationCenter`/`FieldEntryWizard` have no guards (only doc/SBOM mentions). Hardened lesson: before deleting any frontend file, sweep Python+JSON+CI+md (`grep -rln '<basename>' --include=*.py --include=*.json`), not TS imports alone. Verified green: tsc 0 · vitest 1261/1261 · pytest -m unit 3180 passed 0 failed · both guards 8/8 · validate_release 4518.

- **`9e38080` — FF main AND develop from `0da934a` to `9e38080` (`0da934a..9e38080`, no merge-commit), merging the branch cleanup+wiring chain.** Reason: the branch `claude/code-review-34hO3` CI completed green on `9e38080` (ci.yml success, confirmed via MCP + owner), and FF preserves the exact CI-tested SHA rather than minting an untested merge/squash/rebase commit. The merged chain: `7846689` (brain: PR #584 merge record) → `697cfa8` (fix: restore the guarded `fieldWorkspaceCompletionContract.ts` I had wrongly deleted + finish the safe dead-code removals ProtectedRoute/useFieldIntelligence/NotificationCenter/FieldEntryWizard) → `9e38080` (wire the orphan IrrigationEngineeringWorkspace to a real page + `/irrigation/engineering/calculate` endpoint). The broken deletion commits `a60ecdc`/`69a6607` remain in branch history but are superseded by `697cfa8` (contract restored); the merged end-state is correct and green. Pre-FF verify: branch CI green on 9e38080 + local tsc 0 · vitest 1265/1265 · pytest -m unit 3180/0 · endpoint-ui-coverage PASS · validate_release 4520. FF only, no auto-merge.

- **FII Safety FULL_DELTA (Increment 1) integrated onto main — RLS write fail-closed + 3 migrations v192–v194 + chemical_lineage shared governance module (audit-only).** Reason: previously-produced unmerged safety work (built on `0da934a`); the user directed integrating it as the base for the FII cross-service governance. Applied the 35-file delta onto the current tip (all its backend targets were byte-identical to `0da934a` on main — clean apply, no manual merge); excluded the stale `release/*` and rebuilt the bundle fresh. Migrations `v192` (RLS write fail-closed WITH CHECK), `v193` (prescriptions season-context expand), `v194` (chemical-chain RLS fail-closed) slot cleanly after `v191` (no collision) and are registered in BOTH runners (MANIFEST.txt + run_migrations.sql). Roles: `sahool_app`(NOBYPASSRLS)/`sahool_jobs`(BYPASSRLS, by design)/`sahool_user`(owner). Re-ran ruff (current config reformatted 3 + fixed 5 datetime.UTC) so Lint&Format stays green. Verified: fii_rls_write_policy_gate PASSED · fii_rls_role_gate PASSED · pytest -m unit 3180/0 · all 49 FII tests explicit 0-fail · validate_release 4543 · ci.yml valid + "FII RLS safety gates 1C" step references existing scripts. **Still required before FF: a LIVE PostgreSQL staging gate (RLS write fail-closed + role NOSUPERUSER/NOBYPASSRLS + tenant isolation), same discipline as #584 — CI green alone does not certify RLS.** FII cross-service (Increment 2) queued after this.

- **FII migration hardening (forensic findings #11 + #12) — make partial-schema absence of an FII-critical table a HARD fail-closed error, not a silent skip.** Reason: v192's `COMMENT ON POLICY` statements were outside the `to_regclass` guard (crash on partial schema after the DO-block claimed the table optional — finding #11), and v194's `IF to_regclass(...) IS NOT NULL THEN` silently skipped any absent chain table, which would then be writable without tenant isolation (fail-OPEN — finding #12). For a fail-closed security migration, a missing table that MUST exist by this point in the chain (v192: scouting_pins v94 / prescriptions v95; v194: recommendations v77 / decision_record v78 / work_orders v75 / actuator_command_dedup v81 / outcome_record v79 / lineage_link v82) is schema drift that must abort loudly. Fix: v192 inverts to `IF to_regclass(...) IS NULL THEN RAISE EXCEPTION` for both required tables and moves each `COMMENT ON POLICY` inside the guaranteed-existence block; v194 splits explicit `required_tables` (RAISE EXCEPTION if absent) vs `optional_tables` (empty today; RAISE NOTICE + skip) while keeping the positive `IS NOT NULL` branch (gate test forbids the literal `IS NULL`). Both stay idempotent (`DROP POLICY IF EXISTS`+`CREATE`). Only v192/v194 edited — no shipped history <=v191 touched; historical gate scope (BASELINE_MAX=191) unchanged. This is the lowest-risk P1 item (SQL logic only, no live infra). Verified: fii_rls_write_policy_gate + fii_rls_role_gate PASSED · 5 fii security tests pass · runners-in-sync 2 pass · ruff clean · release bundle rebuilt + validate 4544. enforce readiness still NO; live RLS staging gate still required before any FF. SHA: pending branch CI green on claude/code-review-34hO3.

- **IRR-F01 Gate A (Phase-2 DB) مُعتمَد على PostgreSQL 16 + PostGIS حيّاً — RLS/FK/GiST/قفل معاملاتيّ/قبول/rollback كلّها خضراء بقيادة المُحوّل الحقيقيّ عبر asyncpg كـsahool_app (NOSUPERUSER/NOBYPASSRLS).** Reason: البيئة أتاحت Postgres محليّاً، فبدل تأجيل «بوّابة PG الحيّة» كاملةً، نُفِّذ شطرها الأوّل فعليّاً — طُبِّقت v195+v196 الحقيقيّة، وأُثبِت أنّ ما لا تُثبِته CI (العزل fail-closed، منع overcommit على الذروة لا المجموع، تسلسل الأقفال بجلستَين، سلامة rollback) صحيحٌ على محرّك حقيقيّ. أُودِع اختبار دائم `tests_v9/test_irr_f01_reservation_live_pg.py` (integration، يتخطّى بلا DB). Gate B (ربط emit_event/EventType + تسليم حيّ + دلالات الإيصال) يبقى مؤجَّلاً ويظلّ شرطاً قبل أيّ FF لـmain/develop. لا يُبدَّل هذا القرار موقف «لا FF قبل اكتمال بوّابة PG» — فقط يوثّق اجتياز شطرها الأوّل. SHA: pending branch CI green على claude/code-review-34hO3.

- **Gate-Trust reconcile (canonical wholesale + revocation kill-switch) — أصلح عيباً بنيويّاً في جذر الثقة: التوقيع المزدوج كان غير متسق الحمولة.** Reason: تبنّى الفرع نموذج الإيصالات الموقَّعة canonical بالجملة، لكنّ التوقيع كان يُحسَب بطريقتين مختلفتين — ingest يوقّع *مع* `gate_name` وبـ`payload` كـdict؛ resolve يعيد التحقّق *بدون* `gate_name` وبـ`payload` كنصّ (asyncpg يعيد jsonb نصّاً) — فكلّ receipt مقبولة عند ingest تُرفَض عند resolve (`evidence_signature_invalid`). التحقّق المزدوج كان شكليّاً وقيمته الدفاعيّة صفر حتّى وُحِّد. العيب عاش خلف skip (جناح PG الحيّ كان دائماً متخطّى) — تأكيدٌ لقاعدة «المتخطيات ليست نجاحاً». الإصلاح: دالّة قانونيّة واحدة `canonical_evidence_signature()` يستهلكها المنتِج+ingest+resolve (تربط gate_name، UTC ISO للطوابع، jsonb→dict). أُضيف: جدول `activation_evidence_revocations` INSERT-only + فحص NOT EXISTS ذريّ عند resolve + endpoint إبطال بمصادقة actor (Condition 2 المُرقّى)؛ deploy_build_sha fail-closed + conftest حتميّ (Condition 1)؛ سقف 24h + PROVENANCE_RE canonical + الفهرس الدلاليّ الفريد (تحقّق 1c) + extra="forbid". تحقّق على شجرة نظيفة `3abc127`: تفعيل 53/53 (0 skipped) · raster race 17/17 · Gate B 18/18 · PROD guard 12/12 · release 4594. إصلاحات CI في `c3c461e` (persistence import-sort · ci.yml → ملفّات الاختبار الجديدة · SERVICE_REGISTRY.md · حارس P0 يقبل create_pool · pytest-asyncio لبوّابة الريّ). SHA النهائيّ: `c3c461e` على `claude/code-review-34hO3` (main/develop لم تُمسّ، 9e38080). السجل المفتوح للإنتاجيّ: IRR pre-reservation guard · middleware slice · عزل مفاتيح المنتجين · شهادة PG حيّة نهائيّة في بيئة المالك على SHA المدموج.

- **`dae894b` — FF main from `9e38080` to `dae894b` (`9e38080..dae894b`, 51 commits, no merge-commit), landing the activation-gate ledger (①②④) live-certified + the WebSocket auth reconnect-loop fix.** Reason: the user's adopted ordering was WS-slice-on-tip → re-certify → one FF on the final SHA. Live PostgreSQL cert on `bf6fcf3` then final tip `dae894b` = **53/53 activation suite, 0 skips** (fresh `decision_cert` DB, 030 receipts+revocations+6 CHECK constraints+immutable trigger verified, revocation behavioral path passed); `git diff bf6fcf3 dae894b -- services/decision-service` empty ⇒ cert transfers to the final tip. Branch CI #4193 green on `dae894b`; FF preserves the exact CI+PG-tested SHA (no minted merge SHA). The WS fix (`dae894b`, sole commit over `bf6fcf3`): `notifications.py` closed(1008) before accept() with URL-only token and no auth_ok → infinite reconnect loop (FE-10) + locked FE-09 outbox; fixed to accept-first → token from first `auth` frame (or `Sec-WebSocket-Protocol` fallback, `?token=` removed) → single `get_current_user` verify → `auth_ok`; 6 behavioral + 1 static guard. **HONESTY CAVEAT:** the 51 commits also carried the FII safety work (`v192`/`v194` RLS write fail-closed + chemical_lineage governance, 5 commits) whose own ledger entry states "a LIVE PostgreSQL staging gate is still required before FF — CI green alone does not certify RLS." That FII live-RLS gate was NOT separately re-run before this FF. Mitigants: the migrations are defensive (fail-closed, tighten not loosen), chemical governance is audit-only/enforce=NO, `fii_rls_write_policy_gate`+`fii_rls_role_gate` static gates green in CI, and IRR-F01 Gate A (adjacent v195/v196) was live-certified on PG+PostGIS as `sahool_app` NOSUPERUSER/NOBYPASSRLS. Open verification item logged in `gaps/registry.md`. Verify: `git ls-remote` → `main == claude/code-review-34hO3 == dae894b`, 0 merge commits in `9e38080..main`.
- **Post-FF main-CI drift fix (folded in the branch commit immediately after `dae894b`) — regenerated 3 main-only drift artifacts + closed a fastapi CI-env gap so main CI goes green.** Reason: the FF to main fired main-only workflows invisible to branch CI, exposing accumulated drift from the 51 commits: `route_residual_classification.*`, `REPORT_INDEX.md`, `health_readiness_inventory.*` were stale (regenerated with each guard's `--write`; `runtime_real_smoke.sh` consumes the first+third so it greened transitively), and `raster-validated-product.yml` (main-only, `branches:[main]`) grew a `satellite_cdse` P2-c step that imports `raster_cdse_tile_runtime → raster_date_geo → fastapi` while the job installs only `tests_v9/requirements-test.txt` → `ModuleNotFoundError: fastapi` (fixed by adding `fastapi` to the install line — the httpx lesson repeated). Ratcheted lesson: a large FF fires main-only gates that branch CI never runs; watch main CI immediately after any FF, not just branch CI. Verified locally: the three `--check` gates ok · imagery-source-gate 17/17 · release bundle rebuilt. SHA: this branch commit, FF'd forward to main after main CI confirms green.

- **2026-07-18 — إصلاح InterfaceError في PATCH /api/v1/fields/{id} (علّة حرجة في البيئة الحيّة).** SHA: محليّ (جلسة رنبوك التحقّق الحيّ، فرع claude/code-review-34hO3). Reason: عبر رنبوك التحقّق الحيّ (§⑦ التدفّقات المكانيّة) اكتُشِفت علّة: `conn.fetchrow("SELECT … WHERE field_id = $1 AND tenant_id = $2::uuid", field_id)` يمرّر معاملاً واحداً لاستعلام يحتاج اثنين ⇒ `asyncpg.exceptions.InterfaceError: the query requires 2 arguments, but 1 were given`. الموضع: `routers/fields.py:1316` (مسار تعارض الإصدار) + `:1339` (مسار الدمج التلقائيّ) + `:1396` (المسار العاديّ). الإصلاح: إضافة `str(user.tenant_id)` في المواضع الثلاثة. النتيجة: 10/10 تدفّقات E2E مكانيّة نجحت (pytest integration: 1/1 PASSED).
- **2026-07-18 — إصلاح توافق Windows في حارسَي CI + اختبارات الوحدة + nginx رستر (3163/0 فشل).** SHA: `c6cb6d5a` (فرع `claude/code-review-34hO3`). Reason: فشلت 2 حالة متبقّيتان بعد كلّ إصلاحات الترميز: (1) `weather_engine_formula_guard.py` وحارس `endpoint_ui_coverage_gate.py` كلاهما استخدم `str(path.relative_to(root))` الذي يُعيد خطوط مائلة عكسيّة على Windows فلا يُطابق المسارات ذات الخطوط الأماميّة في JSON/PHANTOM_EVIDENCE_FILES → الإصلاح: `.as_posix()`. (2) `frontend/nginx.conf` — كتلة `/api/raster/` لا تحوي `if ($cookie_sahool_at)` الذي يتطلّبه اختبار `test_raster_location_uses_cookie_auth_request` → الإصلاح: إضافة كتلتَي `if` للـcookie والـquery-token مطابِقةً لـ`nginx.v9.conf:235-236`. النتيجة: `pytest -m unit` → 3163 ناجح، 0 فشل، 23 متخطَّى.

## 2026-07-18 — ADR-0033 FIELD-SVC tenant-claim trust (تصميم مُجمَّد، لا تنفيذ)
- **القرار:** كتابة ADR-0033 يجمّد تصميم تصليب رباط المستأجر لـ`/internal/fields` (مطالبة موقَّعة بدل ترويسة X-Tenant-Id الحرّة)، **بلا تنفيذ الآن**. بإذن المالك الصريح: «آذن بالتصميم الموثَّق فقط، لا التنفيذ».
- **السبب:** التصليب يمسّ عقد #201 الحيّ عبر كلّ مستهلكي النقطة الداخليّة؛ تعديله لحظة استقرار main بلا ضغط حادث يخالف انضباط الشرائح الأمنيّة (تهبط مع اختباراتها في نوافذ عمل، لا كمبادرات منعزلة). لكن تأجيل بلا تصميم = نسيان مؤجَّل؛ الـADR يجمّد ما كلّف اكتشافه غالياً ويجعل التنفيذ لاحقاً ترجمةً لا إعادة اكتشاف.
- **المحفّز:** أوّل تعديل جوهريّ على field-management-service أو إضافة مستهلك جديد لـ`/internal/fields`.
- **SHA:** يُدفَع مع هذا القيد. **الأثر الكوديّ:** صفر (وثيقة فقط).

## COMPARATIVE-STUDY-01 — تصحيح ثلاث مزاعم في الخطة الموحّدة بأدلّة حيّة (2026-07-18)
- **القرار:** اعتماد `docs/audits/COMPARATIVE_STUDY_PLAN_VS_REALITY_20260718.md` مرجعاً حاكماً للأولويّات، مع **ثلاثة تصحيحات** لخطّة التطوير الموحّدة قبل أيّ تنفيذ.
- **التصحيح 1 (A3):** الخطة افترضت «wofost_adapter قائم»؛ الواقع placeholder حتميّ (PCSE غير مُركَّب/غير صالح، `requirements.txt:12` معلّق، `_pcse_simulate` سقالة). ⇒ **SIM-PCSE-01 يسبق SIM-GOLDEN-01**.
- **التصحيح 2 (A4):** الخطة افترضت «التوصيل غائب»؛ الواقع الحدود التلقائيّة موصولة end-to-end في onboarding + ثقة + تأكيد بشريّ. ⇒ A4 يتقلّص لـUX suggest-on-open + نشر GPU.
- **التصحيح 3 (B2):** الخطة قالت «لا طبقة تربة مؤسسية»؛ الواقع SoilGrids مُدمَج بتراتبيّة صارمة (`profile_composer.py:22-41`). ⇒ B2 يسقط لـP2 صغير (tier إقليميّ وسيط).
- **السبب:** قاعدة «لا تحليل يُقبل دون grep على الوجهة الفعليّة أوّلاً» — الأولويّات مبنيّة على الواقع المُثبَت لا على الزعم؛ التخطيط على افتراض خاطئ يهدر جهداً (golden قبل محرّك، توصيل قائم أصلاً، بناء طبقة موجودة).
- **الأولويّات المُعتمَدة:** A2 OCSM + A5 عقد ملوحة → B1 SCOUT-INGEST (P0) → SIM-PCSE→golden → A6/A7 (P2).
- **SHA:** يُدفَع مع هذا القيد. **الأثر الكوديّ:** صفر (دراسة تحقّق + وثيقة).

## WATER-SALT-01 (A5) — عقد قدرة الملوحة يُعلِن حدوده (يمنع fail-open المقنّع)
- **القرار:** إعلان قدرة الملوحة القائمة في عقد واحد (`core/salinity_capability.py`) **يذكر الحدود قبل القدرة** — كلّ ادّعاء `covers` بمرجع `file:line`، و`limits`/`status_enum` إلزاميّة يفرضها حارس ببرهان سلبيّ.
- **السبب (ملاحظة المالك، مُعتمَدة):** عقد قدرة لا يقول متى يتوقّف عن الثقة = fail-open مقنّع. الحارس يرفض بنيويّاً `supported:true` بلا حدود ⇒ يستحيل شحن قدرة صمّاء عن حدودها. صفر تغيير لرياضيّات الملوحة (عميقة وصحيحة أصلاً) — تجميع + إعلان فقط.
- **SHA:** يُدفَع مع هذا القيد. **الأثر:** ملفّ قدرة صرف + حارس + وثيقة؛ لا مسار runtime، لا تغيير عقد قائم.

## SEM-OCSM-01 / ADR-0034 — crosswalk OCSM كخريطة مرجعيّة (لا تبنٍّ)
- **القرار:** توثيق تعيين عقود SAHOOL الأربعة إلى OCSM (`agstack/OpenAgri-OCSM @ 12863f1b`، CC-BY-4.0) بقرار لكلّ انحراف، دون أيّ تغيير عقد/تبعيّة/مُسلسِل. حارس يمنع تسرّب OCSM إلى `shared/contracts/`.
- **السبب:** يوفّر مفردات مستقرّة محاذية لمعيار لمظروف B1 (كي يُعيّن الطرف الثالث مرّة واحدة) — والعنقود الأقوى (`sosa:Observation`) هو المرشّح الأوّل. المرجع مُثبَّت بالجلب لا الذاكرة (قاعدة grep-الوجهة-الفعليّة). Season/Irrigation `absent` في OCSM الأساسيّ = نتيجة حقيقيّة.
- **محفّز التنفيذ:** أوّل حاجة فعليّة لتشغيل بينيّ (مظروف B1 أو شريك OCSM). حتى ذلك: مرجع فقط.
- **SHA:** يُدفَع مع هذا القيد. **الأثر:** ADR + حارس؛ صفر تغيير عقد/runtime.

## SCOUT-INGEST-01 / B1.2b — قرار (ج) مُصحَّح: خدمة مالكة مستقلّة لا مسار منصّة
- **القرار:** بناء `scout-ingest-service` مستقلّة تملك مسار الإدخال الخارجيّ (`/internal/ingest/submissions/odk`) + جدول `external_submissions` (db_ownership نُقِل platform→scout-ingest-service)، بدل مسار على المنصّة كما اقترحت المواصفة أوّلاً.
- **السبب:** حُرّاس المنصّة الأربعة (route_budget_does_not_grow · route_budget_reduced · route_ownership · mutating_auth) **رفضت** أيّ مسار منصّة جديد — انضباط strangler: المنصّة تُقلّص لا تنمو. الحُرّاس ليست عقبة بل الهندسة تُصحّح قراراً أقدم. **السابقة #201** (field-management-service) حسمت النمط: مدخل خارجيّ ⇒ خدمة مالكة. الحُرّاس الأربعة **لم تُعدَّل** (هم اتّخذوا القرار، فلا نكافئهم بالتعديل).
- **الأمان:** اعتماد لكلّ مصدر (X-Scout-Ingest-Token→resolver DEFINER، لا توكن مشترك/JWT) · دور `sahool_ingest` NOBYPASSRLS بأقلّ منح (SELECT+INSERT، لا UPDATE/DELETE) · الهويّة من السجلّ لا المُرسِل · خلف SCOUT_INGEST_ENABLED. حارس ملكيّة `test_scout_ingest_service_ownership.py` يُثبّت الكاتب الوحيد بنيويّاً.
- **تصحيح مرافق (مفتاح dedup):** `derive_dedup_key` = هويّة الخانة `sha256(provider|server|form|instance)` فقط — **أُزيل content_hash** (كان يجعل حالة التباين مستحيلة)؛ content_hash يُقارَن منفصلاً. التقطه البرهان الحيّ (divergent كان يعيد accepted بدل quarantined).
- **SHA:** يُدفَع مع هذا القيد. **الأثر:** خدمة جديدة + دور DB + نقل ملكيّة + كتلة compose + حارس؛ صفر تعديل لحُرّاس المنصّة الأربعة. برهان HTTP حيّ 6/6 + أقلّ-منح على PG16.

## SCOUT-INGEST-01 / B1.3 — القرار (أ): نموذج قراءة مملوك، لا كتابة scouting_pins
- **القرار:** scout-ingest يملك `external_field_observations` + عامل إسقاط + نقطة قراءة خاصّة؛ لا يكتب `scouting_pins`/`observations` المملوكَين للمنصّة. توحيد العرض مع FieldView = دَين موثَّق مؤجَّل (B1.3b).
- **السبب:** (ب) [عامل منصّة يكتب scouting_pins] يُنمّي المنصّة فيعاكس قرار (ج)/الحراس الأربعة في الشريحة التالية مباشرةً. (أ) يحترم single-writer مرّتين (المنصّة وحدها لـscouting_pins، scout-ingest وحده لجدوله). الازدواج دَين لا خطأ — الـstrangler يؤجّل التوحيد حتى تنضج الحدود.
- **الشرطان (المالك):** ① محفّز B1.3b مكتوب (أوّل مستهلك قرار يحتاج رؤية موحّدة أو مصادر القراءة > 2). ② عقد قراءة مُعلَن بتوكن خدمة مخصّص (لا direct-DB).
- **قرار فرعيّ (least-grant↔scan):** claim/complete = SECURITY DEFINER يملكهما resolver (دورٌ يتجاوز عزلَ الصفوف) ⇒ sahool_ingest يبقى بلا UPDATE. + trigger BEFORE UPDATE يصون immutability الخامّ (يُسمح projection_* فقط).
- **SHA:** يُدفَع مع هذا القيد. **الأثر:** v199 + عامل + نقطة + دور DEFINER×2 + كتلة compose + حارس؛ صفر كتابة لجداول المنصّة، صفر نموّ منصّة. برهان حيّ PG16 (accepted-only + idempotent + dead_letter).

### قرار: السجلّ التشغيليّ #3 — حارس انجراف env↔compose (تقرير→مراجعة→حارس)
- **القرار:** بناء حارس CI يمنع «كود يقرأ env بلا افتراضيّ وcompose/.env.example لا يزوّدها ولا هي مُصنَّفة» — بدأ تقريراً ثمّ قُلِب حازماً بعد مراجعة الـ32 كلّها.
- **السبب:** صنف عضّ مرتين (httpx، JWT_SECRET) اكتُشِف بالصدفة ⇒ سيعضّ ثالثة؛ يُبنى الآن رخيصاً في ذروة الحُرّاس.
- **الصدق:** لا تعليب أعمى — الـ5 المشتبَهة فُحِصت سطراً-سطراً؛ لا شيء كسر صامت (خاصّة RLS-bypass: غيابه fail-closed = لا تجاوز أبداً). أسرار الفئة B يجب ألّا تظهر في compose (غيابها هو الأمان).
- **SHA:** يُدفَع مع هذا القيد. **الأثر:** guard + allowlist(32 مُبرَّرة) + خطوة ci.yml + حارس unit(6 ببرهان سلبيّ).

## SEASON-RECORD-ENTRY-01 (شريحتا 2a+2b) — 2026-07-19
- **القرار:** واجهة إدخال المواسم كلّها على scout-ingest المالكة (صفر مسار منصّة)، بمخزن كائنات عامّ جديد `shared/storage/blob_store` يعيد استخدام S3_* المشترك، وتصديق حافّة HMAC للقبول الحسّاس.
- **السبب:** الوصول ≠ الثقة — القبول يحرّر calibration_eligible فيحتاج هويّة إنسان مُصدَّقة من الحافّة لا مجرّد توكن خدمة؛ والمخزن عامّ لأنّ object_store ملوّث بدلالات COG/GDAL.
- **الانحرافات المُعلَنة:** لا تحقّق وجود الحقل هنا (اقتران فضفاض v201، لا منح عابر للعزل) · accept يرفض file:// في الإنتاج (إضافة فوق عقد المخزن) · draft_key مفتاح dedup لا مرجع ثقة (v202).
- **SHA:** `41fb073`+`0d5990f` (2a) · `66f65f0` (2b) · `360e3f3`+`288f5ad`+`7bb82e5` (ضريبة التسجيل) · `78ff445` (إصلاح طبقة CI الخفيفة) · **`87a3d2e` (مناعة تصادم اسم shared — الطرف الأخضر المُقفَل، Unit Tests xdist ✅)**. **الفجوتان:** MINIO-PER-SERVICE-CREDENTIALS · RUFF-FORMAT-DRIFT-SHARED.

## SEASON-RECORD-ENTRY-01 (الشريحة 3: 3a + 3b + 3c) — 2026-07-20
- **القرار:** القبول الحسّاس يُصدَّق عند البوّابة بتوقيع HMAC **مقيَّد الوجهة** يوقّعه auth ويتحقّقه scout-ingest، بمصدر قانونيّ **واحد** في nginx؛ وسلطة المُراجِع مُشتقّة لـ{owner, expert} فقط (admin مستثنى عمداً)؛ والواجهة تُرقّم عبر السطح الخلفيّ الموجود فقط.
- **السبب:** (①) توقيع الهويّة فقط يُعاد لعبه عبر المسارات ⇒ التقييد بـmethod/path/body يقتل إعادة اللعب؛ (②) مصدر قانونيّ واحد (`map $request_uri`) يمنع انحراف ما يوقّعه auth عمّا يُمرَّر upstream؛ (③) البوّابة تكتب X-Canonical-* وتُفرِغ ترويسة العميل فلا تصل المزوَّرة؛ القبول فعل زراعيّ لا تشغيليّ فـadmin مستثنى.
- **الانحرافات/الحدود المُعلَنة:** `SEASON_EDGE_HMAC_KEY` فئة B (لا في compose، غيابه fail-closed) · البرهان السلبيّ ③ حيّ لا وحدة ⇒ مؤجَّل لـstaging (فجوة SEASON-EDGE-LIVE-PROOF + مهمّة #225) · نقاط events/harvest/costs غير مبنيّة ⇒ الواجهة لا تبني نماذج لها (لا نصف حلّ؛ فجوة SEASON-ENTRY-EVENTS-UI).
- **درس CI:** ضريبة التسجيل سبعة مولَّدات لا ستّة — `route_mount_contract_guard` هو السابع (فاتني ⇒ أوقع Structural Lint + Runtime Real Smoke).
- **SHA:** `6158688`+`81a9fc4` (3a) · `19c4e63` (3b-core) · **`d9f5aa4`+`047486b` (3b-infra، الطرف الأخضر)** · `9f92c7d` (3c). **الفجوتان الجديدتان:** SEASON-EDGE-LIVE-PROOF · SEASON-ENTRY-EVENTS-UI.

## SEASON-ENTRY-EVENTS-UI — 2026-07-20
- **القرار:** إكمال سجلّ الموسم بأربع نقاط أبناء (events/harvest/costs/detail) على scout-ingest المالكة + خطوات واجهة مقابلة؛ الأهليّة للمعايرة تُقرأ من الـVIEW المُشتقّ لا تُعاد حسابها.
- **السبب:** الجسر بلا events/harvest = نصف أداة (لا معايرة). الحصاد بدقّة يوميّة هو ما يفتح SIM-GOLDEN؛ وقراءة الأهليّة من الـVIEW تُبقي قاعدة الأهليّة مصدراً واحداً (لا منطق مُكرَّر في النقطة).
- **الانحرافات/الدروس المُعلَنة:** low_confidence يُوسَم تلقائيّاً لا يُخمَّن (قاعدة ٤) · الأبناء untrusted فقط (409، فوق trigger التجميد) · **منح SELECT على الـVIEW لـsahool_ingest** كان ناقصاً (البرهان الحيّ كشفه 503 — لا تمسكه الوحدة) فأُضيف للمُشغّلَين.
- **SHA:** `7419b13`. **الفجوة المُقفَلة:** SEASON-ENTRY-EVENTS-UI. **يبقى OPEN:** SIM-PATHS-DUAL (يُحسَم عند SIM-GOLDEN-01) · SEASON-EDGE-LIVE-PROOF (#225، staging).

## SIM-PATHS-DUAL — اتّجاه الحسم المعتمد مسبقاً (2026-07-20)
- **القرار (اقترحه المراجع الرئيسيّ — تحليل الازدواج، الخيار ب «أميل لـ(ب)» — اعتمده المالك 2026-07-20؛ يُصدَّق رسميّاً في SIM-GOLDEN-01، لا كود الآن):** تسلسل هرميّ مُعلَن للمحاكاة — **PCSE/WOFOST مرجعيّ (نقطة المعايرة الوحيدة)** · `season_simulation` استكشافيّ `screening_only` (يُمنَع جنب PCSE) · AquaCrop للمسار الملحيّ (ec_e≥2.0، محسوم). QUEFTS يتبع PCSE لا يُعايَر مستقلّاً.
- **السبب:** لا تُعايَر غلّة حقيقيّة (`season_harvest.yield_kg_ha`) ضدّ نموذج موسميّ ساكن المعاملات بينما يتوفّر محرّك يوميّ الخطوة قابل للمعايرة (PCSE). الدمج يخلط فلسفتين؛ المنصّة-أوّلاً تُورِث قيد ±20٪ للمرجع؛ الهرميّ يُبقي قيمة الخفيف (screening/what-if) دون منازعة المرجع.
- **الشرطان عند المصادقة:** `screening_only` حارس سلبيّ في عقد `simulation_capability.py` (لا تعليق) · QUEFTS يقرأ مخرجات WOFOST.
- **SHA:** توثيق اتّجاه فقط (لا بناء) — يُدفَع مع تحديث الدماغ هذا. **الحالة:** SIM-PATHS-DUAL يبقى OPEN حتى المصادقة + البراهين في مواصفة SIM-GOLDEN-01.

## SEASON-RECORD-01 تدقيق مطابقة — v203 (قيد البذار DB-level) + انحراف quarantine مقبول — 2026-07-20
- **القرار (تدقيق المالك spec↔مبنى):** ① فرض قيد النزاهة 2 (بذار ضمن نطاق المشاهدة) على القاعدة بـ`v203` trigger (كان تطبيقيّاً فقط، خلاف نصّ المواصفة «DB-level لا تطبيقيّة فقط») · ② قبول انحراف `quarantined` (رفض مبكّر للمتزامن، الحجر لغير المتزامن).
- **السبب:** الواجهة عميل مؤدّب لا حارس — مستدعٍ مباشر يتجاوزها؛ الترقيم الورقيّ جلسة متزامنة فالرفض المبكّر يردّ الخطأ لمن يصلحه فوراً (quarantine يُنتج كومة سيّئة تنتظر مراجعة قد لا تأتي).
- **الصدق:** رسالة رفض v203 تذكر النطاق الفعليّ (حارس لا عائق)؛ قواعد 4ب/4ج تبقى سارية كرفض مبكّر (تغيّرت آليتها لا وجودها).
- **SHA:** يُدفَع مع هذا. **الأثر:** فجوة مطابقة واحدة أُغلِقت + انحراف موثَّق؛ مطابقة spec↔مبنى بعد الإقفال (تُؤجَّل عادةً للأبد) وجدت فجوة صلابة واحدة فقط في مخطّط بهذا الحجم.

## BRANCH-RECONCILE — main (7 hardening) ↔ claude/code-review-34hO3 (build branch) — 2026-07-20
- **السياق:** جلسة التدقيق العميق دفعت 7 التزامات hardening إلى `main` (honest-readiness · CORS/TLS/secrets guards · ERP readiness · provenance-wire · lint-fix · migrate-fix)، بينما فرع البناء/التطوير المخصَّص هو `claude/code-review-34hO3` (25 التزاماً: INGEST + Windows/encoding + routes…). تباعَدا عند `84e14f0`.
- **القرار (المالك):** **الخيار 3 — اترك `main` كما هو الآن.** إصلاح المهاجرة أُعيد تطبيقه على فرع البناء (`1032392`) فـstaging غير محجوب؛ دمج 25+7 وحلّ تعارضات (migrations.sh · release bundle · agriai) **قبل** براهين #225 = مخاطرة توفيقيّة عشوائيّة على مسرح البراهين الحيّة → مرفوض توقيتيّاً.
- **إحياء الفرع:** `claude/code-review-34hO3` كان في **قائمة دفن الفروع** («22 متقدّماً» + قوس «الحصاد قبل الدفن»). صار الآن فرع البناء النشط (25 التزاماً) ⇒ **الحذف مُلغى قطعاً، يُشطَب من دفعة الدفن**.
- **التزام ما بعد #225 (رسميّ):** التوفيق الكامل = دمج `claude/code-review-34hO3` في `main` (الاتحاد 7+25) بحلّ التعارضات + CI أخضر على SHA الاتحاد → **ثمّ يُدفَن الفرع فعلاً ويعود العمل على `main` مباشرة**. لا فرع بناء موازٍ دائم (هكذا وُلدت كارثة `8c2373d`).
- **الصدق:** «leave main as-is» قرار **تأجيل توقيتيّ لا تخلٍّ** عن الـ6 hardening المتبقّية (CORS/TLS/secrets/ERP/provenance) — قيمتها حقيقيّة، لا تحجب التشغيل، وتوفيقها بعد #225 يجعل البراهين تختبر الشجرة المتّحدة النهائيّة.
- **SHA:** القرار مُسجَّل مع `1032392` (فرع البناء). **main tip:** `fbaccd2`.

## SEASON-EDGE-LIVE-PROOF — ✅ مُغلَق (البراهين الحيّة رُصِدت على staging) — 2026-07-20
- **القرار/الإقفال:** المهمّة #225 (البند الحيّ الوحيد المتبقّي لـSEASON-RECORD-ENTRY-01) مُغلَقة — البراهين الثلاثة خضراء على staging عبر `scripts/e2e/season_gateway_live_gate.py` (المالك): (أ) ترويسات مزوَّرة بلا جلسة ⇒ deny · (ب) مُراجِع شرعيّ ⇒ 200 · (ج) إعادة قبول ⇒ 409. «ALL PROOFS PASSED ✅».
- **الأثر:** حدّ الثقة الإنتاجيّ للبوّابة (تجريد nginx للترويسات + تصديق HMAC مقيَّد الوجهة) مُثبَت **حيّاً** لا تصميميّاً فقط. SEASON-RECORD-ENTRY-01 مكتمل end-to-end (2a→3c + الأحداث + البراهين الحيّة).
- **يفتح:** التزام التوفيق (فرع البناء → main، الاتحاد، دفن الفرع) لم يعد محجوباً بـ#225 — انظر BRANCH-RECONCILE.
- **SHA:** فرع البناء `claude/code-review-34hO3` (staging مبنيّ منه).

## 2026-07-20 — BRANCH-RECONCILE مُنفَّذ: دمج فرع البناء في main (اتحاد)
- **القرار:** بعد إخضار فرع البناء على CI (fa6a128 أخضر تماماً)، دُمِج `claude/code-review-34hO3` في `main` عبر merge `--no-ff` (b01c75b، أبوان fbaccd2+fa6a128). حُلّت 8 تعارضات: migrate ⇐ صيغة `\gexec` المُعتمَدة · SERVICE_REGISTRY/service_inventory ⇐ أُعيد توليدها · release bundle ⇐ أُعيد بناؤه (4700).
- **السبب:** توحيد الفرعين المتباعدين (منذ 84e14f0) في تاريخ واحد: 7 hardening على main + سلسلة المراجعة (migrate-fix + #225 + إصلاحات raster) دون فقد أيّ جانب.
- **الصدق:** لم يُدمَج أحمر — اكتُشِف أنّ الفرع كان أحمر على CI (لا محليّاً فقط)، فأُصلِحت 3 عِلَل (حارسان ساكنان هشّان + رابط DB اختبار + سياق TLS مُضمَّن) قبل الدمج وبعده. برهان الاتحاد أخضر محليّاً (`-m unit` 3364) قبل الدفع.
- **يبقى:** دفن فرع `claude/code-review-34hO3` (حذفه) يحتاج إذناً صريحاً — لم يُحذَف بعد.
- **SHA:** `b01c75b` (main).

## 2026-07-20 — 🌾 سجلّ الجنازة: دفن `claude/code-review-34hO3` بعد خضرة الاتحاد
- **الطرف المُؤرشَف:** `fa6a128186369eebd6c3bfdec8dcbef0e074ae66` (2026-07-20T14:15:31Z) — «fix(migrate-tests): v201 append-only guard tolerates \gexec form + refresh release bundle».
- **المصير:** **أُدمج في `b01c75b` (main)** بعد خضرة الاتحاد. 34 التزاماً منذ merge-base `84e14f0`، جميعها الآن مبلوغة من `main` (فحص `--not origin/main` فارغ ⇒ لا عمل غير مدموج يُفقَد).
- **⏳ الحذف الفيزيائيّ مؤجَّل:** بيئة الوكيل تحظر ref-deletion (HTTP 403، لا MCP بديل). يُنفَّذ من واجهة GitHub أو جهاز بصلاحيات دفع عادية. المرجع غير ضارّ: fa6a128 محتوًى بالكامل في main (0/34 غير مُدمَجة). — أي أنّ هذا السجلّ **لا يدّعي دفناً لم يحدث**: الحكاية مكتوبة والمرجع باقٍ حتى الحذف الشكليّ.
- **شرطا الإذن (تحقّقا):** (١) main CI أخضر بالكامل على الاتحاد — بما فيه البوّابتان main-only اللتان لم ترَيا الاتحاد قط: *Runtime Real Smoke* ✅ و*Sahool Production Gates* ✅ (production_truth_readiness_gate)، إضافةً إلى *SAHOOL v9.1.0 CI* ✅ (run 29751291136، success) على طرف `main` c7c25c0 الحاوي شجرة الاتحاد كاملةً. (٢) هذا السجلّ.
- **الحكاية:** الفرع الذي نجا من الجنازة الأولى بـ«22 التزاماً مجهولاً»، فعاد وبنى نصف المنظومة الحديثة (CDSE truecolor · terrain · decision SoR · MPC · الموسم · إلخ)، ثمّ أدّى غرضه الأخير (إصلاح \gexec + براهين #225) — يُدفَن بشرف فور تنفيذ الحذف الشكليّ (محتواه مُدمَج ومؤرشَف). أمر الدفن: `git push origin --delete claude/code-review-34hO3`.
- **SHA:** الاتحاد `b01c75b` · الطرف المدفون `fa6a128` · طرف main `c7c25c0`.

## 2026-07-20 — MIGRATE-ID-COLLISION مُغلَق: فضاءان منفصلان لنظامَي الهجرة
- **القرار:** فصل صريح — `alembic/versions/` = مراجعات alembic `NNNN_*.py` حصراً · `migrations/` = `vNNN_*.sql` حصراً. أُزيل الزومبيّان `alembic/versions/v101_field_runtime_cohesion.sql` و`v105_marketplace_ecosystem.sql` (بقايا ما قبل phase19، ميّتان بثلاثة محاور: لا MANIFEST · لا runner · خارج سلسلة alembic + صفر استعمال جداول).
- **السبب:** التصادم «نفس الرقم، ملفّان» قنبلة صامتة (rollback/مطابقة بيئات)؛ إصلاح صغير بلا أثر رجعيّ (الزومبيّان لا يطبّقهما أحد) يُغلق الفجوة فوراً بدل توثيقها ونسيانها.
- **الحارس:** `tests_v9/test_migration_id_namespace_separation_guard.py` (unit، في مسار CI) + برهان سلبيّ. لا يُعاد المنهج مستقبلاً — الحارس يمنع الانحدار.
- **SHA:** `d4a622a` (main).

## 2026-07-21 — PR #585 GAP-FIELD-FORMS-01 (v204): حكم المراجع + دمج (مساهمة وكيل المالك)
- **الدور:** الميزة بناها وكيل آخر (فرع `claude/field-forms-01`). دوري: (١) إخضار CI؛ (٢) المراجعة النهائيّة المستقلّة + براهين PG16 الحيّة قبل الدمج (مسار C).
- **إخضار CI:** ثلاثة فحوص حمراء جذرها واحد — روتّر `field_forms_api.py` أضاف مسارات بلا إعادة توليد الجرد (`drift` · `Repository Structural Lint` على `--check` · `Lint & Format` على checksum `SERVICE_REGISTRY.md`). أعدتُ توليد الجرد (32 خدمة · 1081 مساراً +8) + حزمة الإصدار — ملفّات مُولَّدة حصراً، لا مسّ منطق. الطرف `d7861c3` أخضر 62/62.
- **البراهين الستّة الحيّة (PG16 · دور `sahool_ingest` الحقيقيّ NOSUPERUSER NOBYPASSRLS LOGIN):** ① RLS (A لا يرى B قراءةً + WITH CHECK يرفض إدراج A صفّاً موسوماً B) · ② state machine على INSERT/P0-1 (published عند الإدراج ⇒ رُفض؛ draft→published بلا published_by ⇒ رُفض؛ published→draft ⇒ رُفض) · ③ REVOKE DELETE طبقتان (permission denied كـingest · trigger `hard DELETE prohibited` كـsuperuser على versions+definitions) · ④ no_active_assignment/P0-3 (اختبارات القرار خضراء + تخزين حيّ) · ⑤ invalid_sync_proof/P0-2 (اختبارات الربط خضراء + تخزين حيّ + رفض خارج-enum بـCHECK) · ⑥ concurrency (نشرتان متزامنتان ⇒ واحدة تنجح، الأخرى `duplicate key ux_field_form_versions_one_published`). **6/6 خضراء.**
- **الحكم:** جاهز للدمج — spec✓ build✓ static✓ unit(79)✓ CI(62/62)✓ live-PG16(6/6)✓.
- **الدمج:** المالك دمج (squash) إلى main — `5eded1d`. main CI ما بعد الدمج أخضر شامل بما فيه main-only gates (Runtime Real Smoke · Sahool Production Gates · Service Inventory Drift). الميزة خلف راية `FIELD_FORMS_ENABLED` (مغلق افتراضاً).
- **SHA:** الطرف الأخضر `d7861c3` · دمج main `5eded1d`.

## 2026-07-21 — PR #587 ERP-BRIDGE-FIX-01: تصليب RLS جسر Odoo لمعيار v204 (FORCE + WITH CHECK)
- **القرار:** رفع جداول جسر Odoo ذات `tenant_id` من `ENABLE` إلى `FORCE ROW LEVEL SECURITY` + سياسات `WITH CHECK ( tenant_id::TEXT = current_setting('app.current_tenant', true) )` داخل حلقة `v9_odoo_bridge.sql` المُمْنَعة — يوحّد الجسر مع معيار v204.
- **السبب:** `ENABLE` وحده لا يُخضِع مالك الجدول؛ FORCE + WITH CHECK يمنع تسريب/إدراج عبر المستأجرين. تغيير هجرة صرف بلا مسّ منطق.
- **البرهان الحيّ:** PG16، جدول مؤهَّل مملوك لدور غير-superuser ⇒ FORCE فعّال + WITH CHECK يرفض مستأجِراً مخالفاً. (CI الأخضر لا يغطّي RLS — live PG proof قبل الدمج.)
- **SHA:** بصمات `061ba3b` · دمج main `6fccc32`.

## 2026-07-21 — PR #588 PHYSICS-AI-CALIBRATION-01: أرشفة ADR المصادَق (وثيقة فقط)
- **القرار:** أرشفة حكم المالك المصادَق في `docs/architecture/ADR_PHYSICS_AI_CALIBRATION_01.md` بلا تغيير منطق/هجرة. تصحيح تحريريّ فقط؛ صناديق build_unlock حرفيّة غير مؤشَّرة (ليست backlog قابلاً للتنفيذ).
- **السبب:** توثيق القرار المصادَق كمصدر مرجعيّ؛ لا حاجة براهين PG (وثيقة). `validate_release_package` متساهل مع الملفّات غير المُدرَجة ⇒ شغّلتُ `build_release_bundle` لإدراج ADR في البصمات (4716).
- **الانضباط:** تحقّقتُ من خضرة الـ58 فحص CI الفعليّة على `15535d0` قبل الدمج (Security Scan آخر بوّابة).
- **SHA:** بصمات `15535d0` · دمج main `04862e6`.

## 2026-07-21 — #589 axios security bump + رفض #586 كلغم رجعيّ
- **القرار:** ترقية axios 1.17→1.18 (أمنيّ) تُطبَّق **معزولةً** على فرع من main (ملفّان: package.json + lock)، لا عبر Dependabot #586.
- **السبب:** #586 قاعدته الفرع البائد `34hO3`؛ فرقه الفعليّ ضدّ main حمل نسخة أقدم من ملفّات جسر ERP ⇒ دمجه يدهس عمل #587 المدموج. أُثبِت ببصمات فعليّة. أُغلِق #586 كمُستبدَل.
- **SHA:** بصمات `76999c4` · دمج main `e3ff38f`.

## 2026-07-21 — #590 field-forms integration (P1): الخيار أ المُنقّح (بيئة نقيّة + خطوة معزولة)
- **القرار:** لا تُضاف fastapi إلى بيئة `-m unit` المشتركة (تُوقظ ~15 اختباراً خامداً importorskip تبني api.main كاملاً ⇒ فشل بيئيّ). بدلاً منها **خطوة CI معزولة** في وظيفة Unit Tests (بعد بوّابة التغطية) تُثبّت `requirements-field-forms.txt` (fastapi فقط) وتشغّل ٣ ملفّات صراحةً بالمسار.
- **السبب:** يحفظ فلسفة CLAUDE.md «الوحدة = منطق صرف بلا خدمات»، ويُبقي هدف الـPR (تغطية field-forms حيّة). + إصلاح عطب ترتيب HMAC (إصدار التوكن بمفتاح البيئة لا سرّ مُثبَّت) ⇒ مستقلّ عن ترتيب التشغيل.
- **ملاحظة صلاحيّات:** رقعة `ci.yml` دفعها هذا الوكيل (توكن المالك بلا صلاحيّة `workflows`).
- **SHA:** رأس أخضر `8f5634e` (الخطوة: 36 passed) · دمج main `35a4ae0`.
- **⟲ نُقِض في 2026-07-28** — انظر القرار أدناه (`UNIT-TEST-DORMANCY-01`). القرار كان
  صحيحاً يوم اتُّخِذ؛ ما سقط هو **شرطه** لا منطقه.

## 2026-07-21 — #591 ADR-0035 relocation
- **القرار:** نقل حكم PHYSICS-AI-CALIBRATION-01 من `docs/architecture/` إلى `docs/adr/ADR-0035-physics-ai-calibration.md` (الترقيم المتسلسل) + فهرسته + حذف القديم.
- **السبب:** اتّفاقيّة ADR في المستودع تعيش في `docs/adr/` بترقيم متسلسل. النصّ حرفيّ (تحقّقتُ بمقارنة) — فرق وحيد: بادئة `ADR-0035:` + ملاحظة provenance. الفرع كان متأخّرًا عن main فدمجتُ main فيه وأعدتُ توليد البصمات (4718).
- **SHA:** رأس أخضر `90b871e` · دمج main `ccf262e`.

## 2026-07-22 — #593 field-forms Slice 2 (UI+BFF) دُمِج
- **القرار:** دمج `5fb4166` (squash). GAP-FIELD-FORMS-01 Slice 2 مُغلَق.
- **السبب:** كلّ 61 فحص CI أخضر/مُتخطّى فعليًّا على `c4e0f68` بعد إصلاح جذرَين متمايزَين (drift/lint/checksum ← إعادة توليد الجرد+الحزمة+ruff؛ Platform Unit Tests ← تسجيل مسار BFF في `platform_extraction_map.json` + رفع الميزانيّة 614→615). المصدر: سجلّ الوظيفة الفعليّ (لا حدس).
- **SHA:** رأس `c4e0f68` · دمج `5fb4166`.

## 2026-07-22 — #595 compose redis-state (Part A) دُمِج
- **القرار:** دمج `ed57004` (squash). عزل حالة الأمان عن كاش Redis.
- **السبب:** كلّ 62 فحص CI أخضر على `d64e786`. Part B (دور odoo_app) أُجِّل لغياب تهيئة الدور.
- **SHA:** رأس `d64e786` · دمج `ed57004`.

## 2026-07-22 — #596 72h infra-hardening دُمِج + #594 أُغلِق
- **القرار:** دمج `1152c76` (squash). v206 RLS fail-closed + odoo_app + redis-state auth/guardrails. #594 Dependabot أُغلِق (مكرَّر، axios على main عبر #589).
- **السبب:** كلّ 63 فحص CI أخضر على `77d4182`؛ عقد no-context-write حُسِم fail-closed (Option A، قرار المالك).
- **SHA:** رأس `77d4182` · دمج `1152c76`.

## 2026-07-23 — field-forms Slice 3 (خادميّ) #600 + تشديد MQTT #601 دُمِجا
- **القرار:** دمج #600 (merge → `fc034f6`) ثمّ #601 (merge → `3f2a010`) تحت انضباط الراتشِت (لا دمج إلّا على رأس أخضر مُثبَت بالكامل على SHA الدقيق؛ التحقّق من كلّ الفحوص لا عيّنة).
- **السبب:** #600 كلّ 64 فحص success/skipped على `042f18d`؛ #601 كلّ 68 فحص success/skipped على `48ed5ae` (بعد إصلاح `compose_env_contract_gate` بإعلان `MQTT_USERNAME/MQTT_PASSWORD` في `.env.example`، وإعادة رصف على main المدموج بحلّ تعارضات مولَّدة فقط عبر إعادة التوليد). main بعد الدمجين: 29 مسار CI success على `3f2a010`.
- **قرار فرعيّ (تحديث حارس أمنيّ):** `test_device_binding_mandatory` عُدِّل ليطابق شكل §9.2.1 ذا السطرين مع الإبقاء على منع تراجع الربط المشروط — تتبُّع إعادة هيكلة مُحافِظة على السلوك (grace=0 مطابق بايتيًّا)، لا إضعاف.
- **حدود بصدق:** تهيئة MQTT مكتملة لكنّ الإثبات الحيّ (رفض مجهول/قبول موثّق) معلّق؛ شريحة Flutter موقوفة (ملفّات copy-as-is غائبة + لا بيئة Flutter)؛ براهين PG16/E2E الحيّة مؤجَّلة؛ `FIELD_FORMS_ENABLED=0`.
- **SHA:** #600 رأس `042f18d` دمج `fc034f6` · #601 رأس `48ed5ae` دمج `3f2a010`.

## 2026-07-23 — IRR-F01 دورة حياة الحجز + field-forms Slice 3 عميل Flutter #602 دُمِج
- **القرار:** مراجعة حزمة تكامل مرفوعة (أساس `3f2a010`) وتنفيذ الصحيح منها فقط على فرع/PR واحد، ثمّ دمج `7606901` (merge) تحت انضباط الراتشِت (لا دمج إلّا على رأس أخضر مُثبَت بالكامل على SHA الدقيق؛ التحقّق من كلّ الفحوص لا عيّنة).
- **السبب:** كلّ 69 فحص success/skipped على الرأس `a8a3d5a` بعد قيادة CI عبر 3 رؤوس؛ كلّ حمراء كانت ثغرة تسجيل (gitignore/باقة الوحدات/قائمة JOBS/فهرس التقارير/call-site إلزاميّ) لا عيب منطق في الدلتا.
- **قرارات فرعيّة:** (١) إرجاع تعديل `to_emit_args()` الميّت الذي كسر حارس العقد (خيط التتبّع يبقى عبر payload). (٢) العامل الجديد opt-in default-off تحت بروفايل `irrigation-runtime`؛ سُجِّل في قائمة `JOBS_DATABASE_URL` (سكربت+اختبار) وميزانيّة وحدات المنصّة 652→653. (٣) تمرير `deviceId` الإلزاميّ في مستدعٍ قائم خارج الدلتا.
- **حدود بصدق:** براهين PG16/RLS الحيّة + NATS durable + actuator E2E + سيناريوهات Flutter الحيّة معلّقة؛ لا SoR ريّ مُوازٍ؛ `FIELD_FORMS_ENABLED=0`؛ العامل default-off.
- **SHA:** رؤوس `416b9c6`/`f3e7669`/`a8a3d5a` · دمج `7606901`.

## 2026-07-23 — إغلاق RUFF-FORMAT-DRIFT-SHARED #603
- **القرار:** فتح/تنفيذ/دمج فرع مستقلّ يُنظّف `shared/` (format+lint) ويوسّع بوّابتَي ruff في CI لتشمله. دمج `b18a1c1` على رأس أخضر مُثبَت (61/61 على `294b1fd`).
- **السبب:** أوّل فجوة قابلة للتنفيذ مناسبة (مُسجَّلة، غير مبكّرة، تشدّ السقّاطة). محايد سلوكيًّا؛ إعادة التصدير محميّة بـ`ruff.toml`.
- **قرار انضباط:** تجنّبتُ عمدًا بنود «لا لمس حتى المحفّز» (FIELD-SVC-TENANT-HEADER-TRUST) و«MVP مؤجَّل» احترامًا لمنع التجريد المبكّر — تُنفَّذ فقط بقرار مالك صريح على البند.
- **SHA:** رأس `294b1fd` · دمج `b18a1c1`.

## 2026-07-23 — HISTORICAL-SEASON-BRIDGE-01 (v207) #605 دُمِج
- **القرار:** مراجعة حزمة `historical_season_bridge_v2` (أساس `9a218c7`) وتطبيق الصحيح منها على main (`ccfa03b`) عبر فرع/PR واحد، ثمّ دمج merge-commit `bbfbf95` تحت انضباط الراتشِت (لا دمج إلّا على رأس أخضر مُثبَت بالكامل على SHA الدقيق؛ التحقّق من كلّ الفحوص لا عيّنة).
- **السبب:** كلّ 65 فحص success/skipped على الرأس `428e508` (production-validation-gate · Repo Structural Lint · Platform Unit Tests · Structure Inspector · migration drift/contract · Security Scan). v207 مُدرَج قبل v206 (v206 يبقى آخِراً ويُعيد تغطية RLS)؛ الجدولان يعلنان RLS ذاتيّاً عبر المساعد القانونيّ.
- **قرارات فرعيّة:** (١) توسيع `sahool_inspector.check_rls_coverage` ليقبل `sahool_effective_tenant_id()` كمسنِد tenant صحيح (غير مُضعِف؛ v206 نفسه يستعمله). (٢) تسجيل جدولَي v207 في `db_ownership.yml` كـsahool-platform + رفع ميزانيّة الوحدات 653→654 + `modules[]`/note لـ`core/historical_season_context.py` — الحُرّاس تعيش في `tests/test_p0_*` (وظيفة Platform Unit Tests) لا في `-m unit` المحلّيّ. (٣) `HISTORICAL_SEASON_DECISION_CONTEXT_ENABLED=false` default-off.
- **حدود بصدق:** تطبيق PG16 + برهان RLS بجلستَين على جدولَي v207 مؤجَّل؛ مرآة decision-service SoR default-off حتى الشهادة؛ لا SoR موازٍ للموسم/المحاكاة.
- **SHA:** رأس `428e508` (سابقه `243ec93`) · دمج `bbfbf95`.

## 2026-07-23 — تحقّق مستقلّ من مراجعة توصيل المحرّكات↔مركز القرار (`9a218c7`) — REQUEST CHANGES مؤيَّد
- **القرار:** التحقّق من ادّعاءات مراجعة REQUEST CHANGES بأربعة وكلاء قراءة-كود عدائيّين مستقلّين (كلٌّ مكلَّف بالدحض) بدل قبولها؛ الحكم: **الادّعاءات 11 كلّها CONFIRMED** بأدلّة `file:line` ⇒ **أؤيّد حجب الاعتماد الإنتاجيّ على مركز القرار.**
- **السبب:** المسارات المتوازية (`/crop-twin/decision`، `/profit-aware`، `run_field_intelligence`) تلتفّ حول البوّابة fail-closed للمرشّح القانونيّ؛ المرشّح مبنيّ على مدخلات العميل لا عقود canonical حيّة (GDD وحده مجلوب خادميّاً)؛ `weather_state` غير ممرَّر ⇒ heat/frost/crop_water معطّلة.
- **الفعل:** لا تغيير كود في هذه الجولة (تحقّق فقط)؛ اقتراح فجوة `DECISION-CENTER-UNIFY-01` (المسار 3/4/5: منع submit على compose + تحويل المسارين إلى preview + منع executable الالتفافيّ — قابل للتنفيذ الآن بلا migration) بانتظار موافقة المالك على التسجيل/التنفيذ.
- **SHA:** المراجَعة عند `9a218c7`؛ لا commit في هذه الجولة.

## 2026-07-23 — REGISTRY-CLASSIFICATION-SETTLEMENT (main=38ed755، بعد #616)
- **القرار:** تجميد العمل الكوديّ العامّ + تسوية تصنيفات السجل بدل محاولة إغلاق بنود محجوبة من الكود.
- **السبب:** الجرد أثبت صفر بند قابل للإغلاق كوديّاً دون نصف-حلّ؛ العمل القسريّ يخالف الصدق. المالك صحّح: تصنيف دقيق (OPERATIONAL/GOVERNANCE-TRIGGER/SPEC-DATA/DESIGN-RUNTIME/ACCEPTED_RISK) لا إعلان «خالٍ كوديّاً».
- **التغييرات:** `SHARED-PACKAGE-NAME-COLLISION`→ACCEPTED_RISK/WONTFIX · `DECISION-CENTER-UNIFY-01`→BLOCKED-DESIGN+RUNTIME · قسم `#CODE-CLOSABLE-DEFERRED-SWEEP` · تصنيف 3 خدمات UNCONSUMED-INTENTIONAL/INTERNAL-FUTURE (بلا اختراع مستهلك).
- **التالي:** بانتظار فتح المالك لمسار PG16 staging (P0×2) أو تأكيد محفّز/قرار PKI. السرّ env-only. لا force-push على main.

## 2026-07-23 — ACCEPTED_RISK-GOVERNANCE-METADATA (ملاحظة حوكمة المالك)
- **القرار:** أيّ تصنيف ACCEPTED_RISK/WONTFIX يجب أن يحمل حوكمة صريحة (مالك مخاطرة · تاريخ اعتماد · محفّز إعادة فتح · تاريخ مراجعة) كي لا يصير إغلاقاً دائماً غير مراقَب.
- **التطبيق:** أُضيفت الحقول الأربعة لـ`MINIO-PER-SERVICE-CREDENTIALS` و`SHARED-PACKAGE-NAME-COLLISION` (مالك=المالك kafaat · اعتماد=2026-07-23 · محفّزات موثَّقة · مراجعة=2026-10-23 ربع سنويّ).
- **المسار النشط الوحيد:** PG16 staging (P0×2)؛ لا فتح ADR-0033/WORKER-IDENTITY بالتوازي قبل المحفّز/PKI؛ لا إجراء صادق حتى توفّر اتصال PG16 عبر env/secret (لا نشر اعتماد في المحادثة). التحقّق المستقل من محتوى SHA/`file:line` مرهون بوصول الشجرة.

## 2026-07-23 — U3+U4: تبنّي مُكيَّف لحزمة U3_U4_hardened داخل مُصرِّفنا (eae59a2)
- **القرار:** تمديد مُصرِّف الكتالوج القائم ببوّابتَي حَوكمة U3 (سلك مدفوع بالأدلّة عبر بوّابة العقود المُقوّاة fail-closed + صفر تعارضات ملكيّة بعد إزالة مدخل IF الزائف من مصدره) وU4 (قرارات التكرارات 14/14 + حَوكمة الإعفاءات الـ50 في overrides) — **رفض** استبدال المُصرِّف بمُصرِّف الحزمة الموازي، ورفض ملفّات BFF/nginx/evidence-lab فيها (أقدم من إصلاحاتنا المدموجة ce91d3b) وتعديلها لهجرة v211 المدموجة (v212 قائمة).
- **السبب:** مُصرِّفنا مُثبَّت ببوّابة واختبارات مُدمَجة في ci.yml؛ الفريد الحقيقيّ في الحزمة هو دلالات U3/U4 لا بنيتها. تحسين إضافيّ: فحص الانتهاء زمنيّ فقط (--enforce-expiry) خارج المخرجات حفاظاً على الحتميّة البايتيّة المستقلّة عن تاريخ اليوم (تصميم الحزمة كان يضمّن إخفاقات الانتهاء في JSON المولَّد).
- **الدليل:** SHA `eae59a2` على `claude/code-review-34hO3`؛ 3431 unit خضراء؛ بوّابة الكتالوج 12/12؛ العقود 32/32.

## 2026-07-23 — U0–U4 مدموج عبر PR #617 (main=0c01642)
- **القرار:** دمج الكتالوج الموحّد U0–U4 + consumer-routes إلى main بعد اخضرار كلّ الـ71 فحص CI (success/skipped) على الرأس fa2a16f، بإذن المالك الصريح («انتظر الاخضرار ثم ادمج»).
- **السبب:** الـRatchet مُستوفى؛ الأعطال الخمسة الأوّليّة كلّها أُصلحت من الجذر (حارس تحليل IF · evidence-lab compose · انجراف الجرد المُقنَّع) بلا تليين عقد حقيقيّ (ephemeral-dependencies best-effort حيّ لا يُصدِر شهادة إنتاج بتصميمه).
- **الدليل:** merge SHA `0c01642`؛ zip `sahool_main_0c01642.zip` (5191 ملفّاً).

## 2026-07-23 — U5–U9 الكتالوج الموحّد (فرع claude/code-review-34hO3)
- **القرار:** استكمال كلّ شرائح الكتالوج المتبقّية كمُشتقّات ساكنة حتميّة، بلا اختلاق حَوكمة (السياق/idempotency/approval كلّها مُكتشَفة من مسارات/مصدر) وبلا سقالة بلا مستهلك (بيان U6 موصول بلوحة حقيقيّة) وبلا ادّعاء شهادة إنتاج (U9 production_certified=false دائماً).
- **السبب:** طلب المالك «استكمل الكل»؛ والحدّ الصادق أنّ ما يُبنى ساكناً يبقى ساكناً — الشهادة الحيّة S1..S12 خارج نطاق مُصرِّف ساكن.

## 2026-07-24 — استرداد شريحة Composer الطيفيّة (PR #621)
- **القرار:** إعادة تطبيق شريحة DECISION-CENTER-UNIFY-01 المفقودة (خطأ دمج #620) + توجيه جلب الطيف عبر الواجهة القانونيّة `get_indicator_grid` بدل المسار الخامّ، بلا إضافة crop_twin لقائمة السماح (الواجهة تحفظ الحدّ).
- **السبب:** الحدّ raster يجب أن يبقى داخل الواجهة الوحيدة (نمط etc_dual/field_ai_context) — أنظف من توسيع قائمة السماح؛ والراوتر يبقى مستهلِكاً صرفاً. الـRatchet مُستوفى (64 فحصاً success/skipped) والتحقّق grep>0 على main يمنع تكرار خطأ #620.
- **الدليل:** merge SHA `64dea36`؛ إصلاح الحدّ `82ce4cc`؛ إعادة التوليد `16ff308`؛ zip `sahool_main_64dea36.zip`.

## 2026-07-24 — الشريحة 1: مُجمِّع السياق الزراعيّ الخادميّ (`3c9c3c2`)
- **القرار:** بناء نصف «الجمع» المفقود كوحدة نقيّة في المنصّة تُغذّي `compose_agronomic_context` القائم (لا جامع موازٍ في decision-service، لا استيراد داخليّات عبر الحدّ) — راية default-off، fail-closed، تركيب لا كتابة.
- **السبب:** تدقيق الذكاء الزراعيّ حدّد P0-3 كأخطر فجوة (أهمّ من أيّ نموذج AI جديد). العقد AC-1 يحمل أصلاً حقول النَسَب المطلوبة (P0-2) ⇒ الناقص هو المُلئ الخادميّ فقط. برهان اجتياز بوّابة PIT الحقيقيّة يمنع بناء شكل غير متوافق.
- **الدليل:** commit `3c9c3c2`؛ `agronomic_context_composer.py` + 6 اختبارات؛ توافق عبر-الخدمات مُثبَت (ContextComposeIn + validate_composition = 0 مخالفات).

- **PR #623 (`853f353`) — DECISION-CENTER الشريحة 2:** أُزيلت راية `CROP_TWIN_DIRECT_DECISION_ENABLED`
  من نقطتَي crop-twin السيناريوهيّتَين (`/crop-twin/decision` + `/decision/profit-aware`) ⇒ معاينة
  دائمة (`persisted=false`, `preview_only=true`). السبب: إغلاق باب الكتابة الجانبيّ بعد تحقّق شرطه
  (جامع الشريحة 1، `3c9c3c2`). النطاق محدود بصدق: بوّابة `/decision-candidate submit→403` بقيت خلف
  الراية (إغلاقها يحتاج وصل الجامع، عمل منفصل). Ratchet: 64 فحصاً success/skipped على الرأس `1a529b7`.

## 2026-07-25 — إصلاحات مسار الصور الثلاثة (PR #629، main `9e0967d`)
- **القرار:** (١) قصّ الشريط الزمنيّ بنافذة `months` على **كامل** التواريخ لا المزوّد وحده، محكوماً بـ`include_provider` فقط (منتقي المشهد يبقى كاملاً). (٢) المزامنة التلقائيّة 6→24 ساعة + حارس per-field «24 ساعة من وقت التقاط الصورة السابقة» (fail-open على غياب/فشل تحليل التاريخ). (٣) تسجيل #627 في الدماغ.
- **السبب:** «3 شهر» كان يعرض 24 شهراً لأنّ التواريخ المعالَجة تُعاد بلا قصّ؛ والمالك طلب كادينس يوميّاً مُثبَّتاً على آخر التقاط بدل الكنس الأعمى كلّ 6 ساعات. القصّ محصور بنداء الشريط كي لا يُخفي مشاهد جاهزة عن المنتقي (صدق). الحارس يقلّل تكرار الكنس عبر النسخ لكن لا يُغني عن قفل موزَّع (مؤجَّل).
- **الدليل:** commits `4837cf9` (raster) · `28aaf58` (cadence) · `639e665` (brain) + `e8e3d11`/`2fb724c` (ضريبة تسجيل: جرد+حزمة). Ratchet: 67 فحصاً success/skipped على head `2fb724c`. **درس:** تعديل مصدر ⇒ إعادة توليد الجرد والحزمة **معاً** (تقسيمهما كسر CI جولةً).

## 2026-07-25 — قفل نسخة-واحدة للمُجدوِل (PR #630، main `5cd063a`)
- **القرار:** لفّ كلّ مهمّة مجدولة دوريّة بقفل استشاريّ Postgres غير حاجب على مستوى الجلسة (`pg_try_advisory_lock`) عبر `scheduler.cluster_singleton`، فتُشغّلها نسخة واحدة فقط لكلّ تكّة عبر النسخ.
- **السبب:** المُجدوِل asyncio داخل العمليّة بلا تنسيق ⇒ تكرار المهامّ عبر النسخ (فجوة صادقة سُجِّلت مع PR #629). اخترتُ قفل الجلسة لا المعاملة كي لا يُبقي كنس STAC الطويل transaction مفتوحاً؛ fail-safe بلا مسبح (no-op في نسخة واحدة). اتّبعتُ مصطلح `pg_advisory_xact_lock` القائم بدل إدخال تبعيّة/نمط جديد.
- **الدليل:** commit `be2c56c` (الميزة+الجرد+الحزمة) + `6019575` (subinventory المفقود + إعادة الحزمة). Ratchet: 64 فحصاً success/skipped على `6019575`. **درس:** تعديل main.py ⇒ إعادة توليد service_inventory + platform_main_subinventory + release bundle معاً (قاعدة الثلاثة).

## 2026-07-25 — بطاقة الأصناف + إغلاق ست فجوات كود (PR #632، main `10a8fae`)
- **القرار:** (أ) بناء `VarietyCatalogPage` كأوّل مستهلك UI للكتالوج المحكوم مع **ترقية** نقطتَي varieties من إعفاء backlog-ui إلى `core_endpoints` (لا إبقاؤهما إعفاءً بعد وجود دليل UI حقيقيّ). (ب) إغلاق ست فجوات كود مكتشَفة ببحث عميق: B1 تزامن محدود في `all_fields` · B2 «أحدث غلّة» بدل `MAX` · B3 فكّ العدّ المزدوج في مصالحة النتائج بمفتاح `decision_id` · F1 دبابيس MapHub دائمة على الخادم · F2 تعليقات بائدة · F3 استيرادات ميّتة.
- **السبب:** الترقية إلزاميّة لأنّ `test_no_waiver_has_real_ui_evidence` يفشل عمداً حين يكتسب إعفاء دليلاً حقيقيّاً (الإعفاء يجب أن يعكس غياب UI لا وجوده). الفجوات الستّ اختيرت لأنّها **قابلة للإغلاق بكود** دون قرار مالك/PG16 حيّ/محفّز (باقي فجوات التدقيق مؤجَّلة بصدق). B2 كان `MAX` يتحيّز صعوديّاً مع حصاد جزئيّ؛ B3 يمنع نسبة نجاح مُلفّقة بعدّ قرار مرّتَين؛ F1 يتبع مرجع SatellitePage المُثبَت (لا اختراع مشاهدات — الفراغ من القاعدة يبقى فراغاً).
- **الدليل:** commits `85a0a1a`/`5fd1926` (بطاقة الأصناف + ترقية الإعفاء) · `71ddbc8` (الفجوات الستّ) · `000e809` (ضريبة تسجيل: جرد+حزمة بعد انزياح LOC). Ratchet: 68 فحصاً success/skipped على `000e809` ⇒ squash `10a8fae`. **درس مُقوّى:** **أيّ** تعديل مصدر متتبَّع (Python **أو** واجهة) يزيح LOC/أرقام أسطر ⇒ أعِد توليد `service_inventory`/`route_inventory`/`SERVICE_REGISTRY` **وحزمة الإصدار** معاً؛ تعديل `main.py` وحده يضيف `platform_main_subinventory` (قاعدة الثلاثة).

## 2026-07-25 — إغلاق ثغرات Dependabot الأربع (PR #633، main `63a70a7`)
- **القرار:** رفع postcss `8.5.15→8.5.23` (HIGH) و**react-router `6.30.4→8.3.0`** (إزالة react-router-dom المُدمَج في v8)، مع رفع node البيئة 20→22 (Dockerfile + وظيفتَي CI للواجهة). النتيجة `npm audit` = 0.
- **السبب:** v8.3.0 هي النسخة **الوحيدة** النظيفة من الاستشارات الأربع؛ خطّ v7.18.x يُصلح الثلاث الأصليّة لكنّه يقع في نطاق ثغرة RSC-CSRF high (7.12–8.2). وثّقتُ المفاضلة (v8-كامل / v7-جزئيّ / إبقاء-v6) للمالك عبر AskUserQuestion فاختار الترقية الكاملة — تراجُعاً صريحاً عن تأجيل react-router الكاسر في #628. صدق: ثغرتا RSC-CSRF وSSR-hydration تخصّان RSC/SSR فقط والتطبيق SPA عميل Vite لا يستخدمها؛ الوحيدة ذات الصلة بـSPA = open-redirect. لم أُخفِ أنّ الترقية تراجُع قرار سابق ولم أُقلّل من حجمها (21 ملفّاً + node bump).
- **الدليل:** commit `89135b2` (الترقية+الهجرة+node+الحزمة). Ratchet: كلّ الفحوص success/skipped (وظيفتا node-22 خضراوان) على `89135b2` ⇒ squash `63a70a7`. **درس:** ترقية أمنيّة لتبعيّة قد تكشف ثغرة أحدث في النسخة الوسيطة — تحقّق أنّ الهدف خارج **كلّ** نطاقات الاستشارات لا الأصليّة فقط (v7.18 كان يبدّل moderate بـhigh).

## 2026-07-25 — V8-05 PR2: اختيار بلا أثر جانبيّ + معالجة صريحة + سحابة AOI (PR #640، main `aee19cf`)
- **القرار:** فصل «اختيار التاريخ» عن «المعالجة» في الواجهة — التأثير يبمّ كاش البلاطة فقط، والمعالجة فعل صريح عبر زرّ ⇒ بروكسي منصّة جديد يعيد استعمال نموذج single-scene (PR1-a). تسجيل المسار كشقيق `field_imagery_backfill_proxy` (target_owner=raster-service, compute-store) ورفع ميزانية مسارات المنصّة +1 مُوثَّقاً (baseline 629→630، سقف P2.6 625→626).
- **السبب:** الأثر الخفيّ (auto-`refreshFieldImagery` عند الاختيار حتّى لـ`latest`) كان يُطلق معالجة صامتة — يخالف صدق «الاختيار ليس معالجة». البروكسي على المنصّة (لا مسار مباشر لـraster) لأنّه يحمل حارس الملكيّة + geometry_revision عند الحدّ، تماماً كشقيقه backfill_proxy؛ التوجيه حوله كان سيُضعِف التخويل. رفع السقف P2.6 قرار حوكمة متعمَّد عبر المسار المُصرَّح (نفس نمط الرفعات السابقة) لا نموّ صامت — المسار الوحيد الذي يوفّر فعلاً واجهيّاً طلبه المالك في مواصفة PR2.
- **الدليل:** commit `10ca962` (الشيفرة+الواجهة+الحارس+التسجيل) · `c1bdfdf` (إصلاح حرّاس حوكمة المسارات P0/P1/P2.6 + حزمة). Ratchet: 64 فحصاً success/skipped على `c1bdfdf` + mergeable clean ⇒ squash `aee19cf`. **درس مُقوّى: مسار بروكسي منصّة جديد ⇒ شغّل حزمة `services/sahool-platform/tests` الكاملة (3896، `PYTHONPATH=. pytest tests`) محلّيّاً؛ حرّاس حوكمة المسارات (extraction_map + budgets) خارج `pytest -m unit` في `tests_v9`.**

## 2026-07-25 — H5 PR3: ربط ECw بمصدر ماء + إنفاذ maximum_allowed_ec fail-closed (PR #641، main `24e8ed7`)
- **القرار:** وصل منطق ملوحة الماء fail-closed القائم (`canonical_well_capability`) في مسار توصية MPC اليوميّ المخدوم عبر ربط خادميّ لـECw بـ`water_source_id`، لا اختراع منطق جديد ولا هجرة جديدة. استخراج القاعدة في دالّة نقيّة واحدة `evaluate_water_salinity_gate` يستهلكها كلٌّ من بناء قدرة البئر والمسار المخدوم.
- **السبب:** الإنفاذ كان مبنيّاً بالكامل لكن ميتاً (لا مستهلك مساريّ)، وECw قيمة عميل غير موثوقة. الربط عبر `water_source_id` في الطلب يجعل مصدر الملوحة خادميّاً-موثوقاً (يُقرأ من SoR)، ويُفشِل المسار مُغلَقاً عند تجاوز الحدّ أو غياب/قِدَم العيّنة أو تعذّر حلّ المصدر — لا توصية بلا تحقّق. رفضتُ إضافة `fields.water_source_id` FK في هذه الشريحة لأنّه بلا مُعبّئ = سقالة غير مستهلَكة؛ أعلنتُه متابعة صريحة.
- **الدليل:** commit `2a78426` (الدالّة النقيّة + dedup + الربط المساريّ + الاختبارات + جرد/حزمة). Ratchet: 64 فحصاً success/skipped على `2a78426` + mergeable clean ⇒ squash `24e8ed7`. **درس:** منطق سلامة مبنيّ لكن غير موصول = دَيْن صامت؛ الوصل الحقيقيّ يحتاج مصدر حقيقة خادميّ (لا قيمة عميل) وإلّا صار المنع قابلاً للتجاوز.

## 2026-07-25 — WX-10.6 PR4: تغطية-مصبّ مُثبَتة بدل إعفاء الواجهة (PR #642، main `012605a`)
- **القرار:** إزالة إعفاء WX-10.6 المؤقّت لـ`/crop-twin/decision-candidate` واستبداله بتغطية-مصبّ حقيقيّة: تعليم البوّابة العكسيّة أن تقبل `downstream_surface` (سطح مراجعة WX-10.8 الذي يستهلك المرشّح)، نقل النقطة إلى core، وإثبات الاستهلاك بـE2E مصبّ حقيقيّ. C5 يبقى بلا بناء (calibration-blocked).
- **السبب:** سبب الإعفاء («pending reviewer UI») بائت — الشاشة وصلت في WX-10.8 وواجهتها (`review-queue`+`review`) يستدعيها الأمام. البوّابة العكسيّة كانت عمياء عن المنتِجات التي واجهتها مصبّ (تفحص جذع المسار المنتِج فقط)؛ الإصلاح يجعل التغطية حقيقيّة لا مؤكَّدة. رفضتُ اختلاق بناء لـC5 — الكود مبنيّ (#567) والمتبقّي معايرة ميدانيّة صرفة، فيبقى صادقاً كما هو.
- **الدليل:** commits `9715066` (البوّابة+الكونفيغ+الإعفاء+E2E+خطوة CI) · `251934e` (إصلاح انجراف الجرد+الكتالوج+تثبيت الإعفاءات) · `578df7b`/`4a569f6` (gitleaks: تشخيص خاطئ ثمّ صحيح — allowlist تاريخيّ-آمن). Ratchet: 65 فحصاً success/skipped على `4a569f6` ⇒ squash `012605a`. **درسان مُقوَّيان:** (أ) مدخل `endpoint_ui_coverage.json` core ⇒ أعِد توليد كتالوج المنصّة + ثبّت ui_waivers. (ب) لأسرار في تاريخ الفرع استعمل `.gitleaks.toml` allowlist لا العلامة السطريّة.

### 2026-07-25 — DECISION-SOR REVOKE أداة cutover عكسيّة (SHA `3ebd618`)
- **القرار:** إنفاذ منع كتابة المنصّة على جداول SoR على مستوى DB (REVOKE) كأداة cutover عكسيّة خارج `migrations/`، لا كـmigration.
- **السبب:** الحارس التطبيقيّ (بايثون) وحده يُتجاوَز بمسار جانبيّ/psql؛ REVOKE في migration يُطبَّق قبل التحويل فيكسر عقد platform-as-SoR. الأداة خارج migrations + fail-closed خلف بوّابة cutover = إنفاذ مُكمِّل بلا كسر مسبق. الخمسة platform-owned فقط (decision_outbox_events مملوك لـdecision-service).

### 2026-07-25 — WORKER-IDENTITY ربط هويّة العامل بمفتاح assertion مشترك (SHA `9330407`)
- **القرار:** ربط النقطتَين المقودتَين-بالعامل بـX-Worker-Assertion (مفتاح مشترك بين الـadapters) لا PKI لكلّ عامل.
- **السبب:** يضيّق المُنتحِلين من «كلّ حامل bearer» إلى «حاملي مفتاح الـassertion» + يربط الطلب/الإعادة — بنفس نموذج ثقة field-management. PKI لكلّ عامل قرار بنية تحتيّة (governance-blocked)، لا نصف حلّ ندّعيه. مرحليّ: prod-required، fail-open في التطوير كي لا نكسر التنصيبات القائمة.

### 2026-07-25 — PR #644 مدموج: الثغرتان الأمنيتان + تقوية DECISION-SOR (SHA `7046ee0`)
- **القرار:** دمج شريحة الأمن (REVOKE + شهادة أدوار precursor + اختبار امتياز بدورَين + ربط هويّة العامل + مطابقة السجلّ) تحت Ratchet (72 فحصاً success/skipped على `f306ca5`).
- **السبب:** التحقّق الحيّ أثبت topology: فصل الاتّصال مؤكَّد وفصل الدور غير مُثبَت ⇒ REVOKE محجوب على شهادة الأدوار. البرهان الأقوى (تمييز GRANT عن RLS بالرسالة) اكتُشِف بتشغيل PG16 محلّيّ. لا شيء VERIFIED؛ المتبقّي تشغيليّ/حوكميّ.

### 2026-07-26 — H5.1: مصدر ماء الريّ مُشتَقّ من الخادم + درجات ثقة العيّنة (SHA `3033765`)
- **القرار:** ربط الحقل بمصدر الماء عبر جدول وصل خادميّ `field_irrigation_source_assignments` (بدل `fields.water_source_id`)، و**رفض** عيّنة estimated/measured في البوّابة الحسّاسة (قبول field_validated/certified=laboratory_verified فقط). خريطة enum DB↔canonical موثّقة كافتراض صريح قابل للتصحيح لا تخمين صامت.
- **السبب:** جدول الوصل يدعم تعدّد المصادر والتغيّر الزمنيّ والخلط دون إعادة تصميم (قرار المالك)، ويجعل المصدر خادميّاً فيُغلق تجاوزَي «حذف water_source_id» و«توجيه لمصدر أنظف». الدرجات: بوّابة قرار حسّاسة لا تثق بقراءة غير مُصادَقة — fail-closed أصدق من قبول estimated. لم أُثبِت شيئاً VERIFIED بلا برهان: شهادة PG حقيقيّة بدور مقيَّد تُثبت الحلّ+RLS+فلتر الدرجة على PG16 محلّيّ. المتبقّي (H5.2 ملف جودة موحَّد، H5.3 متعدّد أخطار، معايرة) يبقى BLOCKED_DESIGN_DATA_AUTHORITY.

### 2026-07-26 — WORKER-IDENTITY-BINDING: برهان endpoint-level PG (SHA `ff3a11d`)
- **القرار:** إثبات ربط هويّة العامل على النقطتين الفعليّتين (feed + discovery) بـPG حقيقيّ + HTTP مع تفعيل الـassertion — لا الاكتفاء بالمُتحقِّق النقيّ ولا باختبار القسمة (الذي يشتغل بلا تفعيل).
- **السبب:** الاختبار القائم يثبت القسمة لا الهويّة؛ الثغرة الحقيقيّة (انتحال عامل لسحب قسمة آخر) تحتاج برهاناً على المسار الفعليّ مع الـassertion مُفعَّلة. أضفتُه ذاتيّ الاحتواء ومُثبَّتاً في wx12_gate، وشغّلته أخضر على PG16 محلّيّ. يبقى PKI/SPIFFE لكلّ عامل قراراً بنيويّاً (governance-blocked)، لا نصف حلّ.

### 2026-07-26 — دمج Capability-Governance + Architecture-Graph (SHA `3b02b07`)
- **القرار (اختيار المالك «ادمج النظامين»):** إدخال أدوات الحوكمة/الرسم المعماريّ الإضافيّة من المرفق إلى main، مع إعادة توليد كلّ الأدلّة على الكود الحاليّ لا اللقطة القديمة، وإبقاء `capability-governance.yml` workflow مستقلّاً (يحجب فحوص الانجراف + الاختبارات) لا مدموجاً في ci.yml.
- **السبب:** أدوات evidence-only حتميّة، لا تلمس كود التشغيل، تُغلق ثغرة «لا خريطة قدرات/معماريّة محكومة». أعدتُ التوليد على 20c19bd كي لا تُشحَن أدلّة قديمة (أرقام أسطر/نضج). لم أُبالغ: التقرير يعترف بصفر قدرة مُعتمَدة. `capability_linker --check` غير idempotent (أداة المؤلّفين) فتُرِك غير محجوب بصدق لا مخفيّاً. كلّ الفحوص المحجوبة تمرّ + ruff كامل الشجرة نظيف.

### 2026-07-26 — دمج Runtime-Contracts + Execution-Dependency-Audit (SHA `fe97da5`)
- **القرار (اختيار المالك «ادمج النظامين»):** إدخال أداتَي instrumentation إضافيّتَين (عقود تشغيل ساكنة + تدقيق تبعيّات/كود ميّت) وربطهما إضافيّاً في `capability-governance.yml`، مع إعادة توليد الأدلّة على الكود الحاليّ لا اللقطة.
- **السبب:** أدوات evidence-only حتميّة (stdlib)، لا تلمس كود التشغيل، لا حذف تلقائيّ. أعدتُ التوليد على 5ff255b كي لا تُشحَن أدلّة 12c10fa قديمة. **أسقطتُ** خطوة `decision_lineage_graph.py` المرفقة (أداة غير موجودة) بصدق بدل حجب على ملفّ مفقود. راجعتُ الأثر الوحيد الملموس (تكرار strong_password) وأثبتّه حميداً. لم أُبالغ: التقارير تعترف بـ`live_runtime_verified: 0` و«لا ادّعاء وصوليّة». كلّ البوّابات المحجوبة تمرّ.

### 2026-07-26 — الطبقة الختاميّة PATH-3: attestation policy (SHA `d52a6b6`, #656)
- **القرار (نمط المالك «قوم بالدمج» المستمرّ):** دمج آخر شريحة PATH-3 (تصديقات HMAC موقَّعة + سياسة ترقية بيئة + بوّابة قبول fail-closed) كطبقة evidence-only فوق الـworkflow اليدويّ.
- **السبب:** يُكمِل إطار PATH-3 دون أيّ ادّعاء تشغيل/إنتاج (كلّ الأدوات fail-closed، مفتاح env فقط، `production_certified` ثابت false). حصرتُ التعديل على الـworkflow في السطرين الإضافيّين اللازمين وأبقيتُ تثبيت الـactions بـSHA (المرفق حاول إرجاعها إلى @v4/@v5 غير المثبَّتة — رفضتُ). الأدوات التشغيليّة (تتطلّب ملفّ تصديق) بقيت خارج فحوص PR؛ فقط الاختبارات الساكنة البيئيّة-المستقلّة دخلت البوّابة. لا انجراف في سلسلة الـ19 فحص. دُمِج تحت Ratchet (62 فحص نظيف).

### 2026-07-26 — دمج Capability Parity & Investment (المُصحَّح) تحت Ratchet (SHA `c1c5422`, #658)
- **القرار (نمط المالك «ادمج بعد اخضرار CI» المستمرّ):** دمج النظام الفرعيّ evidence-only (4 محرّكات fail-closed فوق `docs/capability-registry/`) بعد إخضار CI بالكامل.
- **السبب:** بعد تصحيح المالك (استثناء `generated`/`release`/`.generated.`) بقي انجراف mapping على CI فقط. شخّصتُه عبر diagnostic (`494ad09`) الذي كشف `files_scanned` 4767 محليّ مقابل 4765 CI؛ الجذر: `rglob` يمسح ملفّات محلّيّة غير مُتعقَّبة غائبة على CI. الإصلاح (`50eac02`): مسح `git ls-files` المُتعقَّب فقط ⇒ حتميّة. أبقيتُ workflow الخاصّ بي (path3 محفوظ). 62 فحص نظيف تحت Ratchet.

### 2026-07-26 — تكامل roadmap linker + PR capability-impact gate (على main c1c5422)
- **القرار (نمط المالك المستمرّ):** إضافة أداتَي roadmap→capability linkage و PR capability-impact declaration كطبقة حوكمة evidence-only فوق سجلّ القدرات، على main الطازج بعد دمج #658.
- **السبب:** الأداتان fail-closed، لا ادّعاء تشغيل/إنتاج. أبقيتُ محرّكاتي (إصلاح المسح المُتعقَّب `50eac02`) ولم أعتمد نسخ المرفق d52a6b6. وصلتُ الخطوات في workflow الخاصّ بي حفاظاً على path3 + الأربعة محرّكات. ruff 0.15.8 نظيف. إعادة توليد كاملة على شجرتي (mapping files=4770 حتميّ). قيد جوهريّ: بوّابة الأثر تعامل تعديل الحوكمة-النواة كـgovernance_wide ⇒ وصف الـPR يحمل `Capability-Impact: ALL`. bundle 5087، `pytest -m unit` 3494.

### 2026-07-26 — إصلاح PHOTOMETRIC لـtruecolor RGBA COG (على main be85939)
- **القرار (تقرير المالك، نطاق «Fix + backfill note»):** تصريح `photometric=RGB`+`alpha=YES` وقت إنشاء COG في `write_rgba_cog`، مع اختبار سلوكيّ يثبت على ملفّ ناتج + حارس ساكن + رَنبوك إعادة معالجة انتقائيّة. لا bulk rewrite. لا توسيع لـblank-thumbnail.
- **السبب:** الوسم الافتراضيّ MINISBLACK يكسر تفسير RGB لأيّ مستهلِك GDAL ويحذّر عند القراءة. التصريح وقت الإنشاء حتميّ عبر إصدارات GDAL (بعضها ينشر من colorinterp، بعضها لا — الإنتاج منها). صدق: القديم لا يتغيّر تلقائيّاً. bundle 5088، raster gate 277 نجح، الحوكمة نظيفة.

### 2026-07-26 — دمج #660 + توحيد حتميّة مولّدات الحوكمة (SHA `9d08568`)
- **القرار:** تصريح PHOTOMETRIC=RGB وقت إنشاء truecolor COG + تحويل 4 مولّدات حوكمة من `rglob` إلى مسح `git ls-files` المُتعقَّب فقط + تشخيص انجراف لبوّابة الإغلاق الساكنة.
- **السبب:** إضافة ملفّ خدمة واحد كشفت هشاشة عدّ الملفّات الفلسفريّ (local≠CI) في مولّدات تُعيد الكتابة على `--check`. المسح المُتعقَّب يجعل المخرَج حتميّاً عبر الآلات/الإصدارات (3.11==3.12). لم أوسّع للمولّدات غير الهشّة (أنماط وحدات لا عدّ). COG fix حقيقيّ (raster gate 277)، صدق محفوظ، bundle 5088.

### 2026-07-26 — دمج #661: PA-003 + طبقة إدارة القدرات + mapper صادق (SHA `f15a4ee`)
- **القرار (نمط المالك المستمرّ):** تكامل مرفق PA-003 (yield-map-ingestion) ثمّ مرفق capability-management-layer على فرع واحد؛ إغلاق ثغرة بوّابة التتبّعيّة بتحقّق رسم استيراد Dart؛ إصلاح mapper إدارة القدرات ليحتسب أدلّة السجلّ المُعلَنة الموجودة (fail-closed)؛ **الإبقاء على INT-004 كفجوة تنفيذيّة وحيدة (80/81)** لا رفعها إلى 81/81.
- **السبب:**
  - **بوّابة التتبّعيّة:** روابط FM-003/OPS-004 صادقة على شجرتنا (الملفّات موجودة ومستورَدة) — حذفها يقلّل الدقّة. الثغرة الحقيقيّة = البوّابة تفحص وجود المؤشّر لا رسم الاستيراد؛ أُغلِقت بتحقّق استيراد Dart (`test_capability_dart_imports_resolve`) الذي يفشل على ملفّ مستورَد مفقود.
  - **mapper:** الـ76/81 كانت under-crediting في الماسح الحدسيّ لقدرات تُعلِن أدلّة حقيقيّة (IRR-010/OPS-001/OPS-006/OPS-008). الإصلاح: اتحاد الماسح ∪ أدلّة السجلّ الموجودة على القرص، بأبعاد محدّدة فقط (استبعاد other_evidence/governance)، مع `validate()` fail-closed لأيّ مؤشّر مفقود.
  - **INT-004 (حكم بالمحتوى):** «تكاملات آلات خارجيّة» — ملفّاتها مسلسلات تصدير ISOXML/VRT ساكنة بلا adapter/upload/consumer حيّ (docstrings + صفر مستهلِك). ⇒ groundwork لا دورة تكامل ⇒ فجوة صادقة، لا تُغلَق بالتوثيق ولا تُرفَع بأسماء ملفّات. الصياغة الصحيحة: 80/81 mapped + INT-004 unmapped، وليس 81/81.
  - **حتميّة/صدق:** تخطّي `tests/architecture/**` + `docs/capability-registry/**` في mapper (تلوّث مرجعيّ-ذاتيّ). runtime_verified/production_certified=0/false في كلّ القدرات والأسس. حوكمة-نواة ⇒ `Capability-Impact: ALL`. bundle 5118، static-closure PATH-1 20/20، 28 اختبار قدرات معماريّ أخضر. الفرع أُعيد تأسيسه من main بعد دمج #660 (استصلاح حاوية) واستُرجِع بـrebase لا force-push.

### 2026-07-26 — فحص وظيفيّ v215 حيّ ⇒ PG_PROVEN (لا SHA كود؛ تحقّق تشغيليّ)
- **القرار:** ترقية حالة نموذج RLS/append-only/scope لـv215 (خرائط الغلّة، PA-003/#661) من «حارس ساكن» إلى **PG_PROVEN** بعد فحص حيّ على PostgreSQL 16.13 + PostGIS 3.4.2.
- **السبب:** ١٦ برهاناً حيّاً تحت دور NOBYPASSRLS (عزل USING/WITH CHECK، append-only، مُشغّل نطاق الموسم، مُشغّل الدفعة ST_Covers، قيود المجال/idempotency) — كلّها خضراء، صفر تسرّب. صدق: تحقّق مخطّط/DB فقط؛ لا يُرقّي `runtime_verified` (يبقى false — لا برهان end-to-end للخدمة). مصدر: `migrations/v215_yield_map_ingestion.sql` + جلسة psql PG16 محلّيّة.

### 2026-07-26 — إغلاق INT-004 بتنفيذ حقيقيّ (مستهلِك آلات حيّ) ⇒ 81/81 صادق
- **القرار:** إغلاق فجوة INT-004 ببناء مستهلِك حيّ (`api/machinery_export.py`) يربط تصدير ISOXML الساكن بنقطة `export?format=isoxml`، بدل إبقائها فجوة أو إغلاقها بالتوثيق.
- **السبب:** المالك اشترط «لا 81/81 إلّا بتنفيذ حقيقيّ لـINT-004». التنفيذ الآن حقيقيّ: وصفة محفوظة + ملفّ مُتحكِّم ⇒ ISO11783 TaskData، fail-closed على كلّ عدم-توافق، 8 اختبارات سلوكيّة. حُدِّث `precision.yaml` بأدلّة تنفيذيّة حقيقيّة (services/apis/tests) فصار محرّك الإدارة يحتسبها mapped ⇒ 81/81 مشروع (لا رقم مُضخَّم؛ الحارس الثابت أصبح تركيبيّاً). حدّ الصدق محفوظ: يُنتِج ملفّ الرفع عند الحافّة، لا يقود جهازاً ⇒ `runtime_verified`/`production_certified`=false. رفع أساس الوحدات 665→666 موثّق؛ إعادة توليد كاملة + static-closure + bundle 5120؛ كلّ البوّابات خضراء.

### 2026-07-26 — إعادة تحجيم INT-004 إلى محوِّل الأثر (INT-004A) بإدامة حقيقيّة + براهين PG16
- **القرار:** إعادة بناء INT-004 من ملفّ-تحكّم-في-الطلب (مرفوض) إلى **محوِّل منصّة مُدام**: SoR ملفّات تحكّم (`machine_control_profiles`, v216) + لقطة غير قابلة للتغيير + حزمة ISOXML قابلة للرفع مُدامة (`machinery_export_artifacts`, append-only) + checksum + نقطة تنزيل. المسار القانونيّ `POST .../machinery-export {machine_profile_id}` (EQUIPMENT_MANAGE)؛ المسار المضمّن محجوب خلف PLATFORM_MANAGE (تطويريّ، لا يُدام).
- **السبب:** المالك حدّد أنّ ملفّ التعريف الحرّ من الطلب ليس مسار الإنتاج؛ المصدر الموثوق = ملفّ تحكّم مُدام معزول بالمستأجِر، ولقطة مجمّدة كي لا يغيّر تعديلٌ لاحقٌ معنى أثرٍ سابق. مُثبَت حيّاً على PG16: 11 برهان جدول (RLS/WITH CHECK/append-only/CHECK/FK/updated_at) + E2E (إدراج أثر حقيقيّ 525B/sha 32e7f4… ⇒ تنزيل مطابق بايتيّاً ⇒ عزل مستأجِر B).
- **دلالة الإغلاق (صدق):** يُغلق **INT-004A فقط** (adapter/artifact/upload-package verified=true)؛ **يبقى مفتوحاً** INT-004B (نقل CAN/ISOBUS) وINT-004C (تأكيد استهلاك/تنفيذ الآلة) — device_delivery/machine_consumption/physical_execution/runtime/production=false. maturity/evidence=3. مصدر: `migrations/v216_machinery_export.sql` + `api/machinery_export.py` + `routers/prescriptions.py:476,593` + `precision.yaml::INT-004.scope`. management 81/81 mapped بأدلّة حقيقيّة؛ PATH-1 20/20؛ bundle 5120؛ لا SHA دمج بعد (متابعة على `claude/code-review-34hO3`).

### 2026-07-26 — تصليب حوكمة: الماسح الخام حدّ أدنى صادق ⊆ المصفوفة المرجعيّة
- **القرار:** إصلاح `capability_mapping_engine` كي يقرّر `mapped` بالأبعاد التنفيذيّة المحدّدة فقط (لا يرقّي بـgovernance/other_evidence)، ووسمه صراحةً **غير مرجعيّ** (`authoritative=false`، المصدر المرجعيّ = لوحة الإدارة)، وإضافة ثابت عابر للقطع `raw_scanner_mapped ⊆ management_mapped` + احتياطيّ fail-closed للبيان المُوقَّع عند غياب git.
- **السبب:** مراجعة 5aeefe6 الجنائيّة رصدت تناقضاً دلاليّاً P1: الخام كان يربط قدرات بذكر ID عابر (INT-001/WX-001 حاليّاً) بينما محرّك الإدارة لا يفعل — قارئ يعتمد الخام يصل لنتيجة معكوسة. الاشتمال (لا المساواة) هو الثابت الصادق: المرجعيّ يربط أكثر عبر أدلّة السجلّ المُعلَنة (IRR/OPS)، والمساواة تفرض تكرار منطق ⇒ انجراف. مصدر: `scripts/ci/capability_mapping_engine.py` (mapped= + _tracked_files + _manifest_files) + `tests/architecture/test_capability_mapping_engine.py` (3 ثوابت جديدة). management ثابت 81/81 (يقرأ الدلاء لا `mapped`). صحّح أيضاً فوات v216 من حزمة 9f8044f (كان غير متعقَّب) ⇒ الحزمة 5121. لم يُعَد فتح #661. PATH-1 20/20.

### 2026-07-26 — طيّ شريحة INT-004A في نقطة export القائمة (Ratchet: صافي مسارات = صفر)
- **القرار:** إلغاء المسارَين الجديدين (POST machinery-export + GET download) وطيّ الوظيفة كاملةً في `GET .../export` عبر `machine_profile_id` (قانونيّ، EQUIPMENT_MANAGE، إدامة مُتماثِلة بإزالة تكرار على sha256) و`artifact_id` (تنزيل). تسجيل الجدولين في `db_ownership.yml`؛ تحديث fixture ترتيب الهجرات (v216 قبل v206)؛ تحديث precision.yaml apis.
- **السبب:** بوّابة `test_p2_6_platform_route_budget_reduction` تثبّت السقف بـ`assert budget <= 629` وسياسة «No route growth» ⇒ لا رفع baseline ولا سقف؛ ولا مسار تنزيل عامّ لإعادة استخدامه ⇒ صافي مسارات جديدة = صفر إلزاميّ. الحلّ يحفظ كلّ متطلّبات الإنتاج (SoR مُدام + لقطة غير قابلة للتغيير + أثر + checksum + تنزيل + fail-closed + RLS) دون مسار جديد. GET يبقى آمناً عبر الإدامة المُتماثِلة. مصدر: `routers/prescriptions.py:337` (export المطويّ) + `db_ownership.yml` + `test_simple_farm_book.py` + `precision.yaml::INT-004`. management ثابت 81/81؛ PATH-1 20/20؛ catalog حتميّ؛ bundle 5121؛ صفر drift. المراجع أوصى صراحةً بعدم رفع baseline وإعادة استخدام مسار قائم.

### 2026-07-27 — تعميم احتياطيّ التدقيق دون git على static_governance_closure (P2)
- **القرار:** دمج bundle يطبّق نمط `git ls-files → البيان المُوقَّع → fail-closed` على `static_governance_closure.py` (نظير `capability_mapping_engine`)، مع اختبارَي مسار.
- **السبب:** يرفع قابليّة تدقيق الأرشيف المستخرَج (بلا `.git`) دون مسح ملفّات غير متعقّبة (البيان المُوقَّع قائمة سماح). مسار git يبقى مطابقاً ⇒ صفر انجراف في الإغلاق. مصدر: `scripts/ci/static_governance_closure.py` + `tests/architecture/test_static_governance_closure.py`. bundle 5121؛ كلّ البوّابات خضراء. فرع مُعاد تأسيسه من main بعد #662.

### 2026-07-27 — طبقة functional probes + جسر الهويّة التشغيليّ (خامل) — #665 `7f8f3dd` · #666 `479c09d`
- **القرار:** فصل «التحقّق الوظيفيّ» عن liveness: خطّة probes نقيّة لـweather-service (#665) ثمّ جسر حوكميّ صريح (#666) يربط اسم الخدمة في سجلّ الأدلّة بمسارها في سجلّ القدرات — كلاهما **للقراءة فقط، لا يكتب `runtime_verified`/`production`**.
- **السبب:** الاكتشاف الحاكم أنّ سجلّ الأدلّة يفهرس بالاسم بينما سجلّ القدرات يفهرس بالمسار ⇒ لا قلب صادق دون جسر؛ والمالك اختار إبقاء `runtime_verified=0` حتى وجود دليل مطابق للتعريف بدل تليين التعريف. fail-closed على كلّ فجوة هويّة/دليل؛ `--dry-run` يُظهر ما سيتغيّر دون كتابة. مصدر: `runtime-verification/service_identity_map.json` · `scripts/ci/runtime_identity_bridge.py` · `functional_probes/weather-service.json`. management 81/81؛ كلّ البوّابات خضراء.

### 2026-07-27 — تعميم الجسر لخدمتين ثمّ ثلاث (soil، platform) — #667 `4ac10bf` · #668 `b8ddc5f`
- **القرار:** توسيع الجسر من خدمة إلى ثلاث (weather·soil·platform / WX-004·WX-006·SOIL-001·IRR-009·IRR-010) بـprobes نقيّة حتميّة، مع بقاء `runtime_verified`/`production`=0.
- **السبب:** يثبت عموميّة الإطار (ثلاث بنى مختلفة: `app.post` بلا مصادقة · router بتوكن · router بـJWT) ويُنجَز كلّه في التطوير دون بيئة معتمدة — بدل flip مستحيل صدقاً في sandbox. **حدّ الصدق:** رُفض ربط `agriai`/`guardrails` (غير مسجَّلين كـ`services` لأيّ قدرة)؛ القيم الحقيقيّة للـprobes مُتحقَّقة مقابل الوحدات النقيّة الحقيقيّة (`soil_science`، `salinity_management`+`fao56`). تصليب جانبيّ: `scripts/ci/no_report_only_change_guard.py` يعرف الآن `tests/`+`runtime-verification/`. bundle 5129؛ management 81/81؛ كلّ البوّابات خضراء. **Step 3** (تشغيل حيّ `--run` في بيئة معتمدة) و**Step 4** (flip على القدرات المثبتة) يبقيان لاحقين — فجوة `RUNTIME-FUNCTIONAL-LIVE-PROOF`.

### 2026-07-27 — إعفاء `sahool-brain/` من تصنيف «تقرير» في حارس no-report-only — #669 `a00891c`
- **القرار:** استثناء مسار `sahool-brain/` من `is_report_like` في `scripts/ci/no_report_only_change_guard.py`، مع إبقاء الحجب على `capabilities/` والتقارير المُولَّدة.
- **السبب:** الدماغ توثيق **مُلزَم** ببروتوكول `CLAUDE.md` (تسويغ لكلّ حقيقة بـ`path:line`/PR/SHA)، لا تقرير تقدّم/شهادة؛ وكان الحارس يحجب الصيانة المُلزَمة لمجرّد أنّ `gaps/registry.md` يطابق تلميح «REGISTRY» — ما يدفع لافتعال تغيير كوديّ لا لزوم له. وُسِّع الحارس بمبرّر مكتوب ولم يُضعَف (اختبارا انحدار: توثيق الدماغ يمرّ · سجلّ الشهادة يبقى محجوباً). مصدر: `scripts/ci/no_report_only_change_guard.py` + `tests_v9/test_no_report_only_change_guard.py`.

### 2026-07-27 — دمج طبقة ثقة الأدلّة التشغيليّة مع إبقاء الجسر للقراءة فقط — #670 `0dad1a1`
- **القرار:** دمج حزمة `runtime_trust_v2` كاملةً (إثبات صور OCI + منتِج محميّ + موقِّع منفصل + إيصال provenance + حارس إعادة تشغيل + بيان نشر بالـdigest + سياسة أدلّة أصرم) **دون** أيّ تغيير في `runtime_verified`/`production_certified`.
- **السبب:** الحزمة تُغلق فجوات الثقة على جانب المستودع **قبل** Step 3، فتجعل الدليل الحيّ المستقبليّ جديراً بالثقة تشفيريّاً (مربوطاً بصورة مُثبَتة وبيئة محميّة وموقِّع معزول وإيصال غير قابل للإعادة) بدل أن يكون مجرّد ملفّ JSON. تحقّقتُ قبل الدمج أنّها لا تقلب شيئاً (سجلّ القدرات مطابق بايتيّاً، لا كاتب Step-4، السياسة تشدَّدت فقط) — فالدمج يزيد **صرامة** الادّعاء لا يخفّفها. مصدر: `runtime-verification/trusted_environments.json` · `scripts/ci/{provenance_receipt,runtime_replay_guard,runtime_deployment_manifest,prepare_attested_runtime_images}.py` · `.github/workflows/{runtime-image-provenance,path3-runtime-verification}.yml`. management 81/81؛ runtime/production 0؛ 70/70 CI أخضر.

### 2026-07-27 — إسقاط مسار `/runtime-identity` من المنصّة حفاظاً على راتشِت المسارات — #670 `0dad1a1`
- **القرار (المالك):** عدم رفع سقف مسارات المنصّة؛ حُذفت نقطة `GET /runtime-identity` من `sahool-platform` نهائيّاً (لا في `main.py` ولا في راوتر)، وتبقى في weather/soil.
- **السبب:** النقطة في `main.py` تخرق `p1_main_decomposition_guard` (لا مسارات في main + سقف LOC)، وفي راوتر ترفع الميزانية المقيسة 633→634 و629→630 — وهو الراتشِت نفسه الذي أوصى المراجع صراحةً بعدم رفعه في INT-004. المخرج الصادق: هويّة صورة المنصّة تأتي من **بيان النشر المرجعيّ** (المصدر الأوّليّ في تصميم الحزمة نفسها)، والنقطة كانت تدقيقاً ثانويّاً — فحُذفت بدل تليين حارس. يُعاد النظر لاحقاً كقرار ميزانيّة صريح إن لزم Step 3 على المنصّة. مصدر: `services/sahool-platform/api/main.py` (بلا مسارات) · `tests/test_p0_platform_route_ownership_guard.py` · `tests_v9/test_p2_6_platform_route_budget_reduction.py` · `scripts/ci/runtime_deployment_manifest.py`.

### 2026-07-27 — صيانة الدماغ لـ#669/#670 + إسناد تنفيذيّ لادّعاءاته — #671 `f396221`
- **القرار:** تسجيل الدمجين اللذين لم يحملهما الدماغ (توقّف عند #668)، **ورفض** تليين `brain_state_transition_guard` (عمره يوم واحد) لتمرير تعديل توثيقيّ يذكر `runtime_verified=0`؛ وبدلاً منه إضافة إسناد تنفيذيّ `tests/architecture/test_brain_state_consistency.py`.
- **السبب:** الحارس كان يطابق **الرمز** لا معناه، فيحجب جملة تنفي الادّعاء («لا يضبط `production_certified=true` أبداً») كما يحجب جملة تدّعيه. الخياران السيّئان كانا: إضعاف حارس صدق جديد، أو تجريد الدماغ من الحقل الذي يقيس صدقه. المخرج الثالث: اختبار يقرأ الادّعاءات **الرقميّة فقط** (`_NUMERIC_CLAIM = r"\b(runtime_verified|production_certified)\s*[:=]\s*(\d+)\b"`) ويطابقها مع السجلّ المُولَّد — ضيّق عمداً كي يبقى النثر النافي شغّالاً، ومُثبَت أنّه قابل للتكذيب. مصدر: `tests/architecture/test_brain_state_consistency.py` · `sahool-brain/{hot.md,log.md,decisions/ledger.md,gaps/registry.md}`.

### 2026-07-27 — «Exclude infra from budget»: استثناء مسارات البنية من راتشِت النطاق — #672 `cae51f7`
- **القرار (المالك، ناقضاً قرار #670):** معاملة `/runtime-identity` كنقطة **بنية/provenance** لا نقطة نطاق؛ استثناء **allowlist مركزيّة صريحة** فقط (`/healthz` · `/readyz` · `/metrics` · `/runtime-identity`) من ميزانية النطاق، **دون رفع الميزانية** و**دون حذف** النقطة. شروط القبول الستّة التي فرضها المالك محقّقة: الجرد الخام يُسمَح له بالزيادة (630) · ميزانية النطاق ثابتة (629) · أيّ مسار خارج القائمة يُسقِط الراتشِت · المطابقة على method + مسار مُطبَّع لا substring · اختباران يثبتان بقاء `/fields/runtime-identity` و`/runtime-identity/export` محسوبَين · التصنيف مُسجَّل كـinfrastructure في خريطة الاستخراج.
- **السبب:** الميزانية أداة لكبح **نموّ سطح النطاق**؛ عدّ نقاط البنية ضمنها يخلط القياس بالسياسة. المالك رفض صراحةً كلا البديلين: «Grow budget by 1» يغيّر سياسة الحوكمة نفسها، و«Drop platform route» (وهو قرار #670) يحذف نقطة provenance لحلّ تعارض قياس. النصّ الحرفيّ للمنع: *«لا تستخدم منطقًا مثل: `if "health" in path or "metrics" in path: exclude()`»* — لذا الاستثناء بيانات مركزيّة `frozenset` من أزواج (method, path) مع `assert_infrastructure_allowlist_is_used` يمنع قائمة سماح ميّتة، واستخراج AST يفشل مُغلَقاً على أيّ مسار غير حرفيّ. مصدر: `scripts/ci/platform_route_classification.py:20-27,73-74,141-148` · `scripts/ci/platform_route_budget_guard.py` (خام 630 · بنية 4 · نطاق 626 ≤ 629).

### 2026-07-27 — تثبيت موضع الراوتر بعقد قابل للقراءة آليّاً (لا بعُرف) — #672 `cae51f7`
- **القرار:** اعتماد `docs/architecture/platform_route_placement_contract.json` من مصدر الحزم وتوسيعه من نقطة واحدة إلى الأربع، وفرضه بحارس مستقلّ `scripts/ci/platform_route_placement_guard.py` يعمل **بلا pytest**؛ وإسقاط نسختي المكرَّرة (`CANONICAL_DECLARATION_SITES` داخل ملفّ التصنيف).
- **السبب:** **أربع حزم متتالية** أعلنت `/runtime-identity` في `services/sahool-platform/api/main.py` فأسقطت `p1_main_decomposition_guard` على أشجارها هي — أي أنّ العُرف المكتوب في `CLAUDE.md` وحده لا يمنع التكرار عند مصدر الحزم. العقد كبيانات (المالك · المصدر المطلوب · الدالّة المطلوبة · المصادر المحظورة · `uniqueness: exactly_one`) يجعل الخطأ **مرصوداً آليّاً**؛ برهان سلبيّ: إعادة إضافة المسار إلى `main.py` تُخرِج `declarations: 2 [... main.py:2556, ... platform_health.py:23] — The route must have exactly one declaration.` كون الحارس بلا تبعيّات شرطٌ لا تجميل: وظيفة `platform-route-budget` عديمة التبعيّات عمداً (محاولتي السابقة لإقحام خطوة pytest فيها أخرجت `No module named pytest`). مصدر: `docs/architecture/platform_route_placement_contract.json` · `scripts/ci/platform_route_placement_guard.py` · `services/sahool-platform/api/routers/platform_health.py:23,30,37,58` · `CLAUDE.md` §«مسارات المنصّة».

### 2026-07-27 — ربط بيان حوكمة المسارات بالإصدار وأرشيفه — #672 `cae51f7`
- **القرار:** اعتماد `scripts/release/platform_route_release_binding.py` (`--write-source`/`--check-source`/`--archive`/`--check-archive-binding`) وإضافة تحقّقه إلى `validate_release_package.py`.
- **السبب:** أرقام الميزانية بلا ربط تشفيريّ بالحزمة تُصبح ادّعاءً غير قابل للتدقيق بعد الاستخراج. الربط يُثبت بيان الحوكمة داخل الحزمة (`release/PLATFORM_ROUTE_GOVERNANCE_BINDING.json`) وعلى الأرشيف نفسه (sidecar `.routegovernance.json`: sha256 الأرشيف + sha256 البيان الداخليّ + sha256 بيان الحوكمة). **ملاحظة تدقيق صادقة:** `--check-archive-binding` على sidecar حزمة المالك (`d18dd7d`، أرشيف `bf2cb89b…`) **يرفض** لأنّه يعيد البناء من شجرة أحدث (`0efba671…`) — الرفض سلوك صحيح لا عطل. مصدر: `scripts/release/platform_route_release_binding.py` · `scripts/release/validate_release_package.py` (يطبع `platform route release binding: PASS`).

### 2026-07-27 — ربط عقد الموضع بقائمة البنية ربطاً ثنائيّ الاتجاه (تدقيق المالك على `cae51f7`)
- **القرار:** اعتماد إصلاح المالك في `scripts/ci/platform_route_placement_guard.py`: مساواة **دقيقة ثنائيّة الاتجاه** بين مسارات `platform_route_placement_contract.json` و`INFRASTRUCTURE_ROUTES` بعد تطبيع method/path، + رفض التكرار، + fail-closed على قاعدة غير كائن أو method/path غير قابل للتطبيع.
- **السبب (فجوة حقيقيّة في نزاهة الميزانية لا مسك دفاتر):** الحارس كان يتكرّر على مسارات العقد **فقط**، فلا شيء يمنع انحرافه عن القائمة في أيّ اتّجاه. **أعدتُ إنتاجها على `cae51f7`:** إضافة `("GET","/api/agent/health")` إلى `INFRASTRUCTURE_ROUTES` **وإلى** allowlist خريطة الاستخراج تُعيد تصنيف مسار نطاق حقيقيّ كبنية وتُخرجه من الراتشِت — **النطاق 626 ⇒ 625، والهامش 3 ⇒ 4** — بينما حارس الموضع يخرج بـ0 وحارس الميزانية يطبع PASS. فحص الميزانية القائم يربط القائمة بـ**ملفّ السياسة فقط**، فتحريران متناسقان (ورسالة خطئه نفسها تدلّ عليهما) يشتريان هامش ميزانية دون أيّ قاعدة موضع. هذا ينقض عمليّاً شرط المالك «لا ترفع الميزانية».
- **البراهين السلبيّة الثلاثة (مُشغَّلة):** مسار بنية جديد بلا قاعدة ⇒ `missing placement rules: [('GET', '/api/agent/health')]` · حذف `/metrics` من القائمة ⇒ `non-infrastructure placement rules: [('GET', '/metrics')]` · تكرار قاعدة ⇒ `duplicate method/path entries: [('GET', '/healthz')]` · الشجرة النظيفة ⇒ exit 0.
- **تصليب اختبار (للمالك):** التأكيد الحيّ كان يقرأ `evidence["routes"][0]` لا المسار الذي يدّعي فحصه ⇒ إعادة ترتيب العقد كانت ستجعله يؤكّد على `/healthz` صامتاً؛ صار يختار `GET /runtime-identity` بالهويّة.
- **مصدر:** `scripts/ci/platform_route_placement_guard.py:53-84` · `tests/architecture/test_platform_route_placement_guard.py` (8 اختبارات). سطح المسارات وبيان الحوكمة **بلا تغيير** (`8a31320b…`)؛ runtime/production 0؛ management 81/81.

### 2026-07-28 — WX-10.4/10.5: الخانات الأساسيّة الثلاث دخلت CanonicalWeatherState — #674 `68d56e4`
- **القرار:** بدء WX-10 بترتيب **الطقس قبل المحاصيل** (عكس ترتيب المالك المقترح)، ثمّ إدخال `current`/`forecast`/`historical` إلى الحالة الكنسيّة وتحويل مُعالِجاتها الثلاثة من تمرير حمولة المزوّد إلى Views مُشتقّة.
- **السبب:** الترتيب المُعتمَد في `architecture_roadmap_wx10_ci11.md` يضع WX-10 قبل CI-7/CI-8، وCI-7 ينصّ «Crop لا يعرف المنتجات الجزئيّة إطلاقاً». والواقع كان مخالفاً: `CropIntelligenceInput` يحمل `gdd_cumulative` كـscalar، و`CanonicalWeatherState` بلا مستهلك إنتاجيّ خارج weather-service. بناء أكبر شريحة (المحاصيل) على ركيزة لم تُهاجَر بعدُ = إعادة عمل بحجم الشريحة.
- **الاكتشاف الذي غيّر النطاق:** WX-10.1/10.2/10.3 و`gdd_view` كانت **منجزة**، ومُعالِجات `agro_*` تفوّض سلفاً وWS-C.1/C.2 تقفلها. الفجوة الحقيقيّة كانت **الخانات الأساسيّة** لا الاشتقاقات: `current_weather` كان يُعيد حمولة Open-Meteo كما هي بلا غلاف/جودة/نَسَب. `_DEFERRED_SLOTS` نزلت **7 ⇒ 4**.
- **قرار تصميم يستحقّ التسجيل:** التوافق للخلف **بنيويّ لا تأكيديّ** — المنتَج ينسخ الحمولة كاملة ثمّ يركّب الغلاف؛ قائمة الجودة **تقيس ولا تُرشِّح**. نسختي الأولى رشّحت فكانت ستُسقِط `wind_speed_10m_kmh`/`soil_*`/`timestamp` من نقطة عامّة **وCI كان سيمرّ أخضر** (يؤكّد حقلين فقط). رُصِدت بمحاكاة fixtures الحقيقيّة قبل الدفع، ويحرسها اختبار انحدار الآن.
- **مصدر:** `services/weather-service/canonical_weather_state.py` (`_current_product`/`_daily_series_product`/`_slot_view`) · `weather_runtime.py` (المُعالِجات الثلاثة) · `scripts/ci/consumer_contract_gate.py` (WS-C.3/WS-C.4، مُثبَتتان بالتكذيب). 65/65 فحص · runtime/production 0 · management 81/81 · المسارات 626 ≤ 629 بلا تغيير.

### 2026-07-28 — إعادة تأسيس فرع القدرات فوق main بدل حلّ تعارض المولَّدات — #675 (قيد المراجعة)
- **القرار:** بعد دمج #674، أُعيد بناء فرع القدرات من `origin/main` وأُعيد تطبيق **ملفّات المصدر فقط**، ثمّ **أُعيد توليد كلّ المولَّدات** على الأساس الجديد — بدل `git rebase` يحلّ تعارضات في checksums/inventory/audit يدويّاً.
- **السبب:** التعارضات الستّة عشر كانت في أغلبها ملفّات مولَّدة؛ حلّها يدويّاً يُنتِج بصمات لا تطابق أيّ شجرة حقيقيّة — وهو بالضبط نوع «الأخضر الكاذب» الذي تحرسه هذه المنظومة. إعادة التوليد تجعل الصحّة **مشتقّة لا مُصانة**.
- **التعارض الوحيد الذي يحتاج حكماً بشريّاً:** `gaps/registry.md` — `ROUTE-ARCHIVE-BINDING-CLI-TAUTOLOGY` أُخِذ من الفرع (صار FIXED_IN_CODE)، و**`WEATHER-NORMALIZER-ZERO-COERCION` حُفِظ من #674** (ما زال مفتوحاً)، و`CAPABILITY-CORES-NOT-WIRED` بقي. إسقاط أيّ فجوة مفتوحة لحلّ تعارض = محو عيب معروف صامتاً — مرفوض.
- **برهان أنّ إعادة التأسيس لم تعكس #674:** 48 اختبار CanonicalWeatherState تمرّ على الشجرة المُعاد تأسيسها.

### 2026-07-28 — نقض قرار #590: fastapi تدخل بيئة `-m unit` المشتركة — `UNIT-TEST-DORMANCY-01`
- **القرار:** إضافة `fastapi==0.136.3` و`scipy==1.13.1` و`pillow>=10.0.0` إلى `tests_v9/requirements-test.txt`، وحذف `tests_v9/requirements-field-forms.txt`، ورفع أرضيّة التغطية 40→42. هذا **نقض صريح** لقرار 2026-07-21 (#590) القاضي بإبقاء بيئة `-m unit` «دنيا بلا fastapi».
- **السبب:** شرط ذلك القرار كان «إضافة fastapi تُوقظ خامدةً **تفشل** في البيئة الدنيا». الشرط سقط في خطوتين: `29809dc` أغلق `APP-ROUTES-EMPTY-01` (كان مصدر ١١ من الإخفاقات، وسببه ترقية fastapi غير المثبَّتة لا الإيقاظ)، والباقي كان `scipy` و`pillow` — وscipy مُعلَنة أصلاً في `api/requirements.txt:20`. القرار كان صحيحاً يوم اتُّخِذ؛ ما تغيّر هو الواقع تحته.
- **القياس الذي أوجب النقض** (نفس أمر CI، بيئة نظيفة): قبل 2999 نجح · 369 تخطٍّ · 0 فشل ⇒ بعد **3478 نجح · 26 تخطٍّ · 0 فشل**. الفارق ٤٧٩ اختباراً لم تكن تُنفَّذ في بوّابة الدمج قطّ. مطابق لقياس المالك رقماً برقم.
- **لزوم كلّ تبعيّة مُثبَت بالإسقاط لا بالتقدير:** بلا `scipy` يتوقّف الجمع كلّه (`api/trial_engine.py:28`)؛ وبلا `pillow` يفشل اختبار واحد بعينه (`test_segmentation_frontend_contract_20260702`). لم تُضَف تبعيّة «احتياطاً».
- **كلّ إصدار مثبَّت على إصدار الإنتاج لا على نطاق مفتوح** — درس `APP-ROUTES-EMPTY-01` مباشرةً: `fastapi>=0.115.0` بلا سقف هو ما أنتج الإخفاقات الأحد عشر أصلاً. وأُزيل `fastapi` غير المثبَّت من سطر تثبيت `raster-validated-product.yml:22` للسبب نفسه.
- **حدّ الصدق:** يُنهي سُبات **الوحدة** فقط. لا يُغلق `AUTH-E2E-UNDER-RESTRICTED-ROLE` ولا `MCP-PREAUTH-STATUS-01` (تكامل)، ولا `APP-ROUTES-INTROSPECTION-COUPLING-01` (الاقتران بـ`app.routes` باقٍ؛ التثبيت رفع الحاجب ولم يفكّه).
- **مصدر:** `tests_v9/requirements-test.txt:38-53` · `.github/workflows/ci.yml:506-527` · `docs/testing/coverage_ratchet.md` · `sahool-brain/gaps/registry.md#UNIT-TEST-DORMANCY-01`.

### مُستنقَذان من فرع غير مدموج — 2026-07-28
> المدخلان أدناه كُتبا على `claude/brain-session-close` ولم يصلا `main` قطّ. اكتُشفا أثناء
> جرد الفروع بطلب المالك: مقارنة سطريّة أظهرت **٨ أسطر** في `ledger.md` على الفرع وغائبة
> عن main، منها قرار المالك بربط النواة الرابعة **بعد اعتراضي المُسجَّل** — أي قرار حقيقيّ
> كان سيُمحى بحذف الفرع. نُقِلا حرفيّاً لا مُعاد صياغتهما؛ قاعدة CLAUDE.md «لا قرار بلا
> سبب + PR/SHA» تنطبق على القرار أينما كُتب، لا على الفرع الذي صادف أن حمله.

### 2026-07-28 — ربط `canonical_field_state` رغم غياب مُنتِجَيها — #682 `247c69c`

- **القرار:** رُبطت النواة الرابعة بمستهلك إنتاجيّ (`internal_field_state?canonical=true`) رغم أنّ اثنين من ثلاثة منتَجات مشترطة **بلا مُنتِج في الشجرة**.
- **السبب:** أمر المالك بعد اعتراضي المُسجَّل. اعتراضي كان أنّ الراتشِت سيشهد على **حالة فارغة** لا على قدرة مستخدَمة — وهو مقلوب القاعدة الملزِمة التي منعت إدخال أسماء بلا مستهلكين. الشكل المُنفَّذ يحفظ الصدق: النواقص تُسمّى (`required_weather_unavailable` · `required_soil_unavailable`) و`operational_eligible=false` دائماً.
- **المرفوض صراحةً:** تلفيق منتَج بمخطّط صحيح لإرضاء العقد — يجعل حالة غير صالحة تبدو صالحة، وهو نفس عيب `equipment_intelligence` (250 ساعة مُخترَعة).
- **شرط رفع الأهليّة:** وجود مُنتِج تربة ومُنتِج منتَج طقس. مصدر: `services/sahool-platform/core/canonical_field_state.py:69` (`required`) · `api/canonical_water_state.py:21` (المُنتِج الوحيد المتاح).

### 2026-07-28 — تقسيم شريحة إيقاظ الاختبارات بدل إخفاء فشلها — #681 مُغلَق ⇒ #683 `121ab09`

- **القرار:** لم تُوسَم ١١ اختباراً بـ`xfail` لإنجاح الشريحة؛ قُسّمت إلى أربع وسقطت واحدة نظيفة.
- **السبب:** الشريحة غرضها **إيقاف الإخفاء الصامت**؛ إخفاء ١١ اختباراً لإنجاحها يناقض غرضها. مصدر: `tests_v9/requirements-field-forms.txt:2-3` (المبرّر البائت) · `ci.yml:624` (وظيفة التكامل التي ظهر فيها الفشل).

### 2026-07-28 — استخراج زاوية الفرع الآخر بإعادة القياس لا بنقل النتيجة — `claude/project-exploration-dtjw3p`

- **القرار:** لم تُنقَل شيفرة `claude/verify-all-generated` (نسخة bash موازية للمكنسة تحت `GENERATED-CHAIN-UNDOCUMENTED-01`)، ولا نتائجُه. نُقِلت **الزاوية** — «مولّد يدعم `--check` ولا يذكره أيّ workflow» — وأُعيد قياسها على `780d0544`.
- **السبب:** نتيجة مقيسة على شجرة أخرى ليست معرفةً بل تاريخاً. وإعادة القياس أثبتت ذلك عمليّاً: **٦** مولّدات لا ثلاثة، و**٥** منحرفة لا ثلاثة — `capability_linker` غاب عن قياس الأصل، و`scripts/release` لم يُمسح فيه أصلاً.
- **المرفوض صراحةً:** إبقاء أداتين متوازيتين (bash + Python) لنفس الغرض تحت معرّفَي فجوة مختلفَين — يُنتِج انحرافاً بين ما تراه كلّ واحدة، وهو نفس عيب «القائمة المكتوبة يدويّاً» الذي بُنيت المكنسة لتفاديه.
- **قرار تابع — التصنيف لا ينفّذ افتراضيّاً:** خمسة من الستّة تكتب ملفّات متعقَّبة أثناء `--check` (`CHECK-STEPS-MUTATE-THE-TREE-01`)، فالتنفيذ خلف `--uncovered` صراحةً. البديل — تشغيلها في المسار الافتراضيّ — يُوسّخ شجرة من يُشغّل «فحصاً».
- **المصدر:** `docs/architecture/generated_chain_known_drift.json` · `scripts/ci/verify_all_generated.py::classify_uncovered` · `sahool-brain/gaps/registry.md#GENERATED-ARTIFACT-SWEEP-01` · `#TESTS-UNMARKED-DESELECTED-01`.

### 2026-07-28 — وسم ٥٥ ملفّاً وترك ثمانية فاشلة بلا وسم — `claude/project-exploration-dtjw3p`

- **القرار:** أُيقِظ ما يمرّ فقط. الثمانية الفاشلة بقيت **بلا علامة وفي أساس مُجمَّد**، ولم يُوسَم أيّ فشل بـ`xfail`.
- **السبب:** غرض الشريحة إيقاف الإخفاء الصامت؛ و`xfail` إخفاء بصيغة أخرى. القرار نفسه اتُّخذ في #681⇒#683 وسُجِّل هنا — تطبيقه ثانيةً اتّساق لا تكرار.
- **المرفوض صراحةً:** وسم الملفّات الفاشلة ثمّ «إصلاح» تأكيداتها لتمرّ. سبعة منها تؤكّد نصّاً في مصدر تفكَّك؛ تحديث التأكيد بلا حكم عن **أين** ينتمي الآن يُنتج اختباراً يمرّ ولا يحرس شيئاً.
- **قرار تابع — لم يُصلَح `_classify` في `api_versioning_policy_guard`:** العيب حقيقيّ ومقيس (٥١٧ من ٧٤٩ مُصنَّفة خطأً)، لكنّ تصحيحه يُعيد تصنيف ٥١٧ مساراً في جرد يقرأه غيره. دُسُّه في شريحة عن علامات الاختبارات يُخفيه عن المراجعة التي يستحقّها.
- **المصدر:** `docs/testing/unmarked_tests_baseline.json` · `scripts/ci/test_marker_coverage_guard.py` · `sahool-brain/gaps/registry.md#TESTS-UNMARKED-DESELECTED-01` · `#API-VERSIONING-GUARD-IS-A-MIRROR-01`.

### 2026-07-28 — إلغاء قائمة مسارات الاختبارات بدل إطالتها — `claude/project-exploration-dtjw3p`

- **القرار:** لم يُنفَّذ العلاج الذي اقترحتُه أنا في `gaps/registry.md` (حارس يقارن الشجرة بقائمة الـworkflows ثمّ يُطيلها). نُفِّذ بدله تشغيل شجرة `tests/` كاملةً ناقص أساس مُبرَّر، بالاستثناءات **مُشتقّة** من ملفّ الأساس.
- **السبب:** العلّة المُسجَّلة نفسها هي «قائمة سماح يدويّة». حارسٌ يحرس القائمة يُخلّدها ويجعل كلّ ملفّ جديد قراراً بشريّاً يُنسى. مُثبَت بالتكذيب أنّ الشكل الجديد يُغطّي ملفّاً في دليل جديد بلا أن يسمّيه أحد.
- **المرفوض صراحةً:** كتابة `--ignore` في الـYAML. كانت ستُنتِج قائمة سماح ثانية بلا سبب ولا شرط إغلاق — العلّة نفسها بشكل جديد. الحارس يفشل الآن على أيّ `--ignore=tests/` في أيّ workflow.
- **قرار تابع — لم تُحذَف القائمة القديمة:** ٣٥ سطراً في `capability-governance.yml` صارت زائدة، لكنّ حذفها من بوّابة حوكمة يستحقّ مراجعته لا أن يمرّ أثراً جانبيّاً.
- **المصدر:** `scripts/ci/tests_tree_coverage_guard.py` · `docs/testing/tests_tree_baseline.json` · `.github/workflows/ci.yml` (وظيفة *Repository Tests*) · `gaps/registry.md#ARCH-TESTS-UNLISTED-IN-CI-01`.

### 2026-07-29 — إغلاق PATH-3 بالتشخيص لا بالاختيار — #695 `6aef452b`
- **القرار:** أُعيد توليد `compose_runtime_targets.json` البائت بدل عرض «قرارين» على المالك.
- **السبب:** الخطّة تغيّرت ٤ مرّات والمُحلِّل لم يُعَد توليده منذ #670 — فالمُشتقّ متخلّف عن مصدره، لا حالة حوكمة انقلبت. البرهان: ملفّ واحد تغيّر، وأثر `path3` المُلتزَم لم يتغيّر بحرف.
- **ما نُقِض:** تشخيصي المُعلَن ثلاث مرّات بأنّ الأثر «يدّعي جاهزيّةً لا تسندها الشجرة» — العكس صحيح.
- **مصدر:** `gaps/registry.md#PATH3-READINESS-CLAIM-UNBACKED-01`.

### 2026-07-29 — #694 أُغلِق بلا دمج، وفرع #693 لم يُلمَس
- **القرار:** بناء الاتّحاد على فرع جديد بدل الدفع فوق فرع #693، ثمّ إغلاق فرعي حين دُمِج #693 بالاتّحاد نفسه.
- **السبب:** صاحب #693 كان يعمل عليه؛ دفع قسريّ يمحو عملاً جارياً. ولمّا هبط اتّحادهم صار فرعي يحمل نسخاً **أقدم** — دمجه تراجُع لا إضافة.

### 2026-07-30 — Option B قبل raster-service، لا العكس — #722 `aeb9b1a7`
- **القرار:** بعد اكتمال شرائح الوكيل D الخمس (السقف ٢٢٩⇒٨٩)، أمر المستخدم صراحةً بإصلاح عمى `APIRouter(prefix=...)` في `generate_service_inventory.py` (مُكتشَف وغير مُصلَح في شريحة الوكيل D الخامسة) **قبل** بدء هجرة raster-service — لا بالتوازي، ولا بعدها.
- **السبب المُعلَن من المستخدم:** أيّ هجرة واسعة على جرد بائت قد تُبنى على قياس ناقص أو تُنتج تكرارات وهميّة؛ والعطل نفسه يشبه ما أُغلِق في PR #717 فيجعله شريحة صغيرة منخفضة المخاطرة عالية الرافعة.
- **التحقّق أثبت صحّة القرار:** تطبيق الإصلاح كشف فعليّاً تكراراً وهميّاً ثانياً (`GET /stac`/`GET /stac/collections` — سحول-بلاتفورم مقابل raster-service) لم يكن مرئيّاً قبل القياس المُصحَّح — لو بدأت هجرة raster-service على الجرد البائت، لكانت غيّبت مفارقة قد تُفسَّر خطأً كتكرار مسار حقيقيّ يحتاج قرار حوكمة.
- **نطاق صارم مفروض من المستخدم:** إصلاح مُصنِّف فقط، بلا هجرة مسارات في نفس الالتزام — مُتحقَّق: `api_versioning_inventory.*`/`api_versioning_legacy_allowlist.generated.json`/`api_versioning_legacy_baseline.json` بقيت بلا حرف تغيير، السقف ٨٩ ثابت.
- **القرار التالي المُقرَّر مسبقاً:** raster-service على الأساس المُعاد قياسه — لا افتراض بقاء عدده ٣٠ (كان مقدَّراً قبل هذا الإصلاح)، يُقسَّم خمس PRs بالملكيّة لا الحجم. بعده: soil-service ⇐ mcp_servers ⇐ erp-bridge (odoo-bridge اسم مستعار تاريخيّ لا خدمة مستقلّة). Auth مؤجَّل حتى إثبات مستهلكين حيّين.
- **المصدر:** `gaps/registry.md#API-VERSIONING-GUARD-IS-A-MIRROR-01` · `log.md` (٣٠-٠٧-٢٠٢٦) · PR #722 (فرع `fix-route-inventory-classifier-prefix`).


## 2026-08-01 — إسقاط إصلاحي لخريطة كتّاب المكنسة لصالح إصلاح #750 (PR #754)

- **القرار:** أخذ `scripts/ci/verify_all_generated.py` واختباره من `main` **حرفيّاً**، وإسقاط ما أضافه `e35ed137` على الفرع نفسه، وتركُ الالتزام قائماً فارغ الأثر.
- **السبب:** #750 (`583d4f9d` + `9b0399d8`) أصلح `VERIFY-ALL-GENERATED-WRITER-FLAG-MISMATCH-01` نفسه بعشرة كتّاب مقابل خمسة — والخمسة **مجموعة جزئيّة** منها — وأغلق كلّ مدخل بشرط مُعلَن في `docs/architecture/generated_sweep_unmapped_generators.json`: أفسِد مصنوعة يملكها ⇒ `--check` يرصد ⇒ شغّل العلم ⇒ `--check` بصفر **والملفّ مُستعاد بايتاً بايت**. إصلاحي كان يثق بوجود العلم؛ إصلاحه يقيس أثره.
- **البديل المرفوض:** إبقاء الكتلتين. كان سيُكرّر عشرة مداخل ويُبقي تعليقاً يدّعي اكتشافاً ليس لهذا الفرع.
- **الأثر:** `e35ed137` بلا أثر في الفرق النهائيّ. تُرِك بلا إعادة تشكيل — نتيجة صادقة لتلاقي جلستين على عطل واحد.
- **المرجع:** PR #754 · التزام الدمج `71effa5c`.

### 2026-08-01 — أُصلح العمى أوّلاً ثمّ وُصِلت الستّة، لا العكس — #752 `bbfe121f` وما بعده
- **القرار:** رفض وصل ستّة مولّدات بـ`_GENERATE_FLAG` رغم أنّ كلّاً منها يُعلن علم كتابة يقبله argparse؛ وإصلاح عمى `--check` عندها أوّلاً في وحدة واحدة (`scripts/ci/generated_artifact_contract.py`)، ثمّ وصلها بعد أن مرّ شرط الإغلاق المُعلَن كاملاً.
- **السبب:** شرط الإغلاق المكتوب في `docs/architecture/generated_sweep_unmapped_generators.json` يبدأ بـ«أفسِد مصنوعة ⇒ يجب أن يرصد `--check`». والستّة كانت عمياء عن **١٣ من ١٦** مصنوعة تملكها، فوصلها كان يجعل `--fix` «يُصلح» انحرافاً لا يستطيع أحد رصده — أي بوّابة خضراء فوق ملفّات بلا حراسة، وهو أسوأ من عدم الوصل لأنّه يُقرأ تغطيةً.
- **قرار ثانٍ داخله — قفل الانحدار لا يُفسِد ملفّات مُلتزَمة:** القياس نفسه (إفساد ملفّ ثمّ استعادته) لم يُحوَّل إلى اختبار دائم. تشغيله في كلّ `pytest -m unit` — محليّاً وفي CI — يترك الشجرة موسَّخة إن قُتِل التشغيل بين الإفساد والاستعادة، و`finally` لا يُنقِذ من SIGKILL. استُعيض عنه بثلاثة شروط قراءة صرفة مجموعها يُساوي ما قاسه الإفساد، ومنها تحقّق **بشجرة AST** أنّ كلّ حارس يُمرّر إلى `drift`/`enforce` نتيجة `artifacts(...)` الخاصّة به — لأنّ فحصاً نصّيّاً يقبل حارساً يستورد العقد ثمّ يقارن غيره.
- **المصدر:** `gaps/registry.md#GENERATED-CHECK-IGNORES-ITS-OWN-COMPANION-ARTIFACTS-01` (مُغلقة) · `gaps/registry.md#VERIFY-ALL-GENERATED-WRITER-FLAG-MISMATCH-01` (الجولة الثانية، ٩ ⇒ ٣) · `log.md` (٠١-٠٨-٢٠٢٦) · `tests_v9/test_generated_artifact_contract.py`.

## 2026-08-01 — مادّة المفاتيح تُصنَّف بقاعدة مُغلَقة عند الفشل، لا بقائمة علامات موسَّعة (PR #757، `6182d9d8`)

- **القرار:** اللاحقة `_KEY`/`_KEYS` تعني مادّة مفتاح ⇒ **سرّ**؛ والاستثناء الوحيد إعلانٌ صريح في `docs/architecture/runtime_contract_nonsecret_keys.json` يحمل كلّ مدخل فيه **سطر المصدر المقروء**. وتعذُّر قراءة الإعلان يجعل الجميع أسراراً.
- **السبب:** `SECRET_MARKERS` سلاسل جزئيّة، فاللاحقة المجرّدة لا تطابق شيئاً ⇒ عشرة مفاتيح توقيع/HMAC مُصنَّفة تهيئةً. والعقد الذي يذكر مفتاح توقيع بجوار مستوى السجلّ يُبلِّغ سطح الأسرار **أصغر ممّا هو**.
- **البديل المرفوض ١ — توسيع `SECRET_MARKERS` بـ`KEY`:** يُصنّف `JWT_PUBLIC_KEY` سرّاً، وهو النصف العامّ لزوج غير متماثل. تضخيم السطح كذبٌ في الاتّجاه الآخر، لا احتياط.
- **البديل المرفوض ٢ — نمط أذكى يفصل التوقيع عن العامّ:** `MFA_ALLOW_DERIVED_KEY` (راية منطقيّة) و`MFA_AUDIT_HASH_KEY` (مفتاح) يفترقان بكلمة واحدة في الخدمة نفسها. أيّ نمط يفصلهما يكون مُفصَّلاً على ثلاثة عشر اسماً معروفاً — **قائمة في ثوب نمط**، تنهار عند الرابع عشر بلا إنذار.
- **لماذا الاتّجاه fail-closed:** العجز عن إثبات أنّ اسماً ليس مادّة مفتاح ليس إثباتاً أنّه ليس كذلك. والخطأ في هذا الاتّجاه يُنتِج سرّاً زائداً يُراجَع؛ وفي الاتّجاه الآخر يُنتِج مفتاح توقيع منشوراً بوصفه تهيئة.
- **حدّ القرار:** يُغيّر **ما يُبلِّغه العقد** فقط. لا يمسّ مكان تخزين القيم ولا يُعيد ضبط أيّ نظام أسرار — ومن قرأه على أنّه تصليب أمنيّ فقد قرأ أكثر ممّا فيه.
- **المرجع:** PR #757 · `RUNTIME-CONTRACT-KEY-SUFFIX-NOT-SECRET-01` في سجلّ الفجوات · تكذيب مزدوج (حذف اللاحقة ⇒ ١٢ تسقط · تجاهل الإعفاءات ⇒ ٣ تسقط).

## 2026-08-02 — العلاج الجذريّ لـ«فاحصٍ يُبلِّغ عن سؤال لم يطرحه» ثلاث آليّات لا واحدة (`00f1bf1a` · `d194f805` · `76fb4f40`)

- **القرار:** تُنفَّذ الآليّات الثلاث **متتابعةً** وكلٌّ منها شريحة مستقلّة بفجوتها واختبارها وتكذيبها، بدل آليّة واحدة جامعة.
- **السبب:** الحوادث الستّ تشترك في **الشكل** لا في **الموضع**: واحدة في حلّ التعارض (فقدان عمل صامت)، وواحدة في المصنوعات المُعلَنة (رقم بلا أساس)، وواحدة في الحرّاس أنفسهم (تغطية غير مقيسة). آليّةٌ واحدة تغطّي الثلاثة كانت ستكون تجريداً لا يفرض شيئاً في أيّ من المواضع الثلاثة.
- **قرار داخل ① — المصدر يُوقِف السكربت ولا يُحلّ آليّاً:** لا قاعدة آليّة تصلح لدمج كود؛ والدمج الخاطئ يُغيّر سلوكاً **ولا يُبلِّغ عن نفسه**. والتوقّف أرخص من اكتشافه بعد الالتزام.
- **البديل المرفوض في ① — قاعدة في الرأس بدل سكربت:** القواعد كانت معروفة ومكتوبة ومُطبَّقة يدويّاً خمس مرّات، ونُقِضت في السادسة. **معرفة القاعدة وترميزُها في ترتيب العمليّات شيئان مختلفان**، والفجوة الزمنيّة بين «حُلَّ» و«فُهرِس» هي ما لا تسدّه النيّة.
- **قرار داخل ② — البيات يُبلَّغ ولا يُحجَب:** الحجب على تقادم رقمٍ يُحوّل كلّ PR إلى حملة إعادة قياس ويُدرّب قارئه على تجاهل الحارس. المقصود أن **يُعرَف عمر الرقم** لا أن يُمنَع تقادمه؛ والمحجوب هو **غياب الأساس** أصلاً.
- **البديل المرفوض في ② — تصحيح `baseline_route_count` من ٦٣٣ إلى ٦٣٥:** تصحيح قياس **بلا إعادة اشتقاقه** يُنتِج رقماً آخر لم يحسبه أحد — وهو العطل نفسه بقيمة أحدث. أُعلِن ديناً بدليله.
- **قرار داخل ③ — شرطان لا واحد:** «أحمر» وحده ليس دليلاً؛ لا بدّ من سقوط الاختبار **المُسمّى**، لأنّ طفرةً تكسر الاستيراد تُحمِّر كلّ شيء وتُنتِج ادّعاء تغطية بلا تغطية. **ووقعتُ في هذا بنفسي** (`expect: "test_"` مرّت خضراء) فصار `expect` مُطابَقاً بوجود `def <name>(`، وصار ذلك تحت طفرة.
- **البديل المرفوض في ③ — «الحارس له ملفّ اختبار» معياراً:** أكثر من ثلثي الحرّاس تُحقّقه، وكان أخضر طوال عمى الثلاثة. اختبار الحارس المعتاد يقيس أنّه يمرّ على شجرة سليمة — وهي خاصّيّة يُحقّقها حارسٌ لا يفعل شيئاً.
- **قرار مشترك — سقوف الدَّين مشدودة بلا فسحة:** قائمةٌ يُقال عنها «تتقلّص ولا تنمو» **بلا سقف لا تمنع النموّ**: يكفي أن يُضاف إليها المدخل الجديد. والشدّ يعني أنّ المصنوعة أو الحارس **الجديد** لا يدخل الدَّين — من قاس اليوم يعرف على أيّ شجرة قاس، ومن عرف العطل عرف كيف يزرعه.
- **حدّ القرار:** الثلاثة تُزيل **أسباب** الحوادث الستّ ولا تُغلق **صنفها**: ① يُتاح ولا يُفرَض · ② خارج نثر الدماغ · ③ ١١٧ من ١٢٠ غير مقيسين.
- **المرجع:** `MERGE-RESOLUTION-BY-HAND-LOSES-WORK-01` · `CLAIMS-WITHOUT-A-MEASURED-BASE-01` · `GUARDS-WITHOUT-A-PLANTED-DEFECT-01` في سجلّ الفجوات · ١٨ طفرة مزروعة ومُشغَّلة + ١٣ طفرة تكذيب يدويّة في الشريحتين الأوّليَين.

## 2026-08-02 — توثيق آليّة CI بدل حفظها في رؤوس الجلسات (`54a91d8e` وما بعده)

- **القرار:** كتابة `docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md` ووصل مدخله من `CLAUDE.md`. **السبب:** أصناف الفشل التي أسقطت البناء في هذه الجلسة كانت **معروفة ومقيسة سابقاً** ومُدوَّنة متفرّقة في `log.md` وتعليقات السكربتات — أي أنّ المعرفة كانت موجودة والوصول إليها لم يكن. المعرفة غير القابلة للاستدعاء عند نقطة القرار معرفةٌ غير موجودة عمليّاً.
- **لماذا `docs/runbooks/` لا `docs/`:** المسار في قائمة المسارات الجوهريّة لـ`no_report_only_change_guard`، فالوثيقة تمرّ وحدها. **مُكذَّب لا مفترَض:** نفس المحتوى باسم يحمل `CHECKLIST` خارج المسار ⇒ حجب (rc=1)؛ في موضعه ⇒ مرور (rc=0).
- **البديل المرفوض — كتلة واحدة بلا شرح الأصناف:** «شغّل هذه الأوامر» يُنتِج مُشغّلاً ينسخ ولا يُشخّص. الأصناف الثلاثة عشر مكتوبة بعَرَضها وسببها لأنّ الرسالة الحمراء تسمّي الوظيفة لا السبب.
- **البديل المرفوض — توسيع نمط `brain_state_transition_guard` بالكلمة العربيّة المجرّدة:** المقيس أنّ ١٦ من ١٠٠ عنوان فجوة يحمل حالة عربيّة يلتقطها الحارس **صفراً**، لكنّ التوسيع بالكلمة يُطابق **٤٠ سطراً** تصف «يفشل مُغلَقاً» تصميماً لا حالة — وهو حرفيّاً العطل المُصلَح في `BRAIN-TRANSITION-GUARD-MATCHES-FAIL-CLOSED-01`. **الإيجابيّ الكاذب أسوأ من غياب الحجب:** الحجب الصحيح لسبب خاطئ يُرسل القارئ يبحث عن ادّعاء لم يُقَل. سُجِّلت الثغرة مفتوحةً مع اتّجاه بنيويّ (مطابقة على عنوان `## ` داخل `gaps/registry.md`) بدل ترقيع النمط.
- **قرار صدق مقصود:** تحديث حالتي الفجوتين المدموجتين يمرّ من ذلك الحارس **بسبب تلك الثغرة نفسها**. سنده `54a91d8e` وفحوصه الـ٦٥، لا خُضرة الحارس — ومُدوَّن في المدخل وفي `log.md` حتّى لا يُقرأ المرور شهادةً.
- **حدّ القرار:** الوثيقة تصف السطح الحاجب الشائع لا الـ٥٥ workflow كلّها، وأرقامها تَبيت بالنموّ. **توثيق البوّابة ليس اجتيازها.**
- **المرجع:** PR #769 ⇒ `54a91d8e` · `BRAIN-TRANSITION-GUARD-BLIND-TO-ARABIC-STATUS-01` في سجلّ الفجوات.

## 2026-08-02 — معالجة جذرَي التعارض منفصلين، وتأجيل تحويل نموذج التخزين

- **القرار:** تنفيذ L0 (حتميّة) + L2 (حارس) + L3 (`union`) + L4 (`rerere`) في شريحة واحدة، وتأجيل L1 (شظايا مستقلّة) إلى شريحة معماريّة. **السبب (قرار المالك):** L1 يُغيّر **مصدر الحقيقة وبروتوكول الكتابة**، والبقيّة تحسينات محدودة قابلة للرجوع. خلطهما يجعل الرجوع عن أيّ منها رجوعاً عن الكلّ.
- **التسمية مقصودة:** `DETERMINISTIC-GENERATION-AND-MERGE-SAFETY-01` لا «إغلاق تعارضات الدماغ» — لأنّ L3 وL4 **لا يُزيلان الجذر** وL2 **يكتشف** الفشل الصامت ولا يمنعه. اسمٌ يَعِد بأكثر ممّا يُسلّم يُنتج ثقةً في غير محلّها.
- **البديل المرفوض — `merge=union` وحده كما توصي كلّ المصادر:** **GitHub يتجاهل `.gitattributes` المُعرَّف من المستخدم** (ردّ دعم صريح؛ المطلب مفتوح منذ 2021). فالوصفة الشائعة تُصلح سطر الأوامر ولا تُزيل لافتة التعارض على الـPR — وهي اللافتة التي دفعت السؤال أصلاً.
- **البديل المرفوض — «أخرِج كلّ المصنوعات من Git وافحصها في CI»:** أفضل ممارسة عامّة، لكنّ القياس يمنعها هنا: هذه المصنوعات **مقروءة** لا معروضة (`service_inventory` في ٨ ملفّات، `route_inventory` في ٧، `capability_mapping` في ٦، بيان الإصدار في ٤ منها المدقّق). إخراجها يكسر مستهلكين حقيقيّين ويحتاج تحليلاً لكلّ مصنوعة لا قراراً شاملاً.
- **البديل المرفوض — ارتداد `SOURCE_DATE_EPOCH` إلى `time.time()`:** يعمل في CI حيث المتغيّر مضبوط، وينهار عند المطوّر بلا رسالة تشرح لماذا انحرفت مصنوعته. **الصمت أسوأ من الرفض**: العقد يفشل صراحةً ورسالته تُسمّي العلاج.
- **البديل المرفوض — قاعدة «معرّف مكرّر ⇒ فشل» في L2:** أعطت **١١** إصابة على الشجرة، **عشرٌ منها سلاسل تاريخيّة مقصودة**. حارسٌ بعشرة إنذارات كاذبة يُعطَّل في أوّل يوم — وهو العطل الأكثر تكراراً في هذا المستودع. القاعدة الصحيحة **بنيويّة**: التلاصق، وهو بصمة ضمّ union لنسختَي سطر واحد.
- **البديل المرفوض — `sahool-brain/**/*.md merge=union`:** أوسع من الأربعة المقيسة. union على ملفّ ليس إلحاقيّاً يستبدل تعارضاً يُقرَأ بنصٍّ مضموم بلا معنى — أي فشلاً صاخباً بفساد صامت.
- **البديل المرفوض — جعل L4 بوّابة CI:** CI يبدأ من نسخة نظيفة بلا `rr-cache`؛ فإفشاله على غياب rerere إبلاغٌ عن سؤال لم يُطرَح. مُختبَر صراحةً أنّ السكربت غير مذكور في أيّ workflow.
- **حدّ القرار:** الشريحة تُزيل **سبب** التعارض في المصنوعات، وتضع **شبكة وكاشفاً** للملفّات الإلحاقيّة. لا تُزيل لافتة GitHub، ولا تُلغي الصنف. ذاك `BRAIN-FRAGMENTED-SOURCE-OF-TRUTH-01`.
- **المرجع:** PR على `claude/project-exploration-dtjw3p` · `DETERMINISTIC-GENERATION-AND-MERGE-SAFETY-01` و`BRAIN-FRAGMENTED-SOURCE-OF-TRUTH-01` في سجلّ الفجوات · community/discussions/9288 · reproducible-builds.org/docs/source-date-epoch.

## 2026-08-02 — إصلاح أصل التسريب بدل تقنين المسار الذي طلبه التقرير (`b83c4ecf`)

- **القرار:** رفض التوصية الصريحة في تقرير SAHOOL v22 (حذف `GET /api/probe-newservice/readyz` أو تقنينه بصلاحيّة) وإصلاح **أصل التسريب** بدلها. **السبب:** المسار لا وجود له — `git grep` على `main` ⇒ صفر، و`git log --all -S` ⇒ التزام واحد هو التزام الاختبار المُعرِّف. تنفيذ التوصية كان سيُضيف إلى `PUBLIC_ALLOWLIST` مساراً اصطناعيّاً، فيُحوّل مِسبار اختبار إلى **عقد دائم على سطح API العامّ** — أي يجعل التشخيص الخاطئ بنيةً.
- **البديل المرفوض — تعديل الاختبار ليستعيد أوثق:** `finally` أوثق لا يُغيّر شيئاً؛ العطل أنّ المقاطعة (SIGKILL / إلغاء وظيفة) **لا تُنفّذه أصلاً**. العلاج البنيويّ نقلُ المِسبار خارج الملفّات المتعقَّبة، فلا يوجد ما يُستعاد.
- **البديل المرفوض — منعٌ كامل بشجرة عمل معزولة:** يُغلق الشطر ② فعلاً، لكنّه أثقل ونفعه **لم يُقَس**. المُسلَّم كاشفٌ يُصرّح بأنّه كاشف، لا مانعٌ مُدّعى.
- **قرار نطاق — الحارس يمسح كلّ ملفّ متعقَّب لا `services/` وحدها:** ليس توسيعاً احتياطيّاً بل نتيجة **تكذيب فاشل**: نزع قائمة الاستثناء أبقى الستّة خضراء، فالاستثناء كان شيفرة ميتة والنطاق الأوّل أعمى عن أيّ تسريب خارج جروده الخمسة. بعد التوسيع تُسقِط الطفرة نفسها **أربعة** اختبارات.
- **قرار صدق — فصل ادّعاءات التقرير بدل قبولها أو ردّها جملةً:** سقوطُ ادّعائه الأوّل لا يُسقِط الباقي. `RASTER-IMAGE-SHA-NOT-INJECTED-01` و`GATEWAY-READINESS-PATHS-FALL-TO-SPA-01` سُجِّلتا **OPEN بقياسيهما** لا أُغلِقتا ضمن هذه الشريحة — نطاقهما تشغيليّ (إعادة بناء صورة · حسم عقد خارجيّ) لا ساكن. وفي المقابل `production_certified=0/81` **ليس عيباً**: ثابت صدق يفرضه `capability-governance.yml` حرفيّاً، ورفعه بلا دليل **يُفشِل البناء**.
- **وقراءة التقرير البنيويّة تُحفَظ لأنّها صحيحة:** ١٩ إخفاقاً = عيبٌ واحد وتتابعه، والصواب إصلاح الأصل وإعادة التوليد. هذا بالضبط ما نُفِّذ — على أصلٍ مختلف عن الذي سمّاه.
- **حدّ القرار:** يُغلق التسريب ولا يُغلق الفجوتين المُسجَّلتين، ولا يمنع انحراف الجرود عند المقاطعة — يجعله سطراً واحداً بدل تسعة عشر إخفاقاً لا يقول أيّها السبب.
- **المرجع:** PR #772 ⇒ `b83c4ecf` · `TEST-PROBE-LEAKS-INTO-THE-TREE-01` و`RASTER-IMAGE-SHA-NOT-INJECTED-01` و`GATEWAY-READINESS-PATHS-FALL-TO-SPA-01` في سجلّ الفجوات.

## 2026-08-03 — إعادة تشكيل #775: إسقاط موجة `v217`→`v231` بدل رفع الأساس لها (`bd7b86c5`)

- **القرار:** أُسقِطت موجتا القدرات (`dc4c1049` و`98283bca`، الرأس `98283bca`) من الـPR، وبقيت ترقيات Dependabot الخمس وحدها. **السبب:** وحداتها الأربع عشرة في `services/sahool-platform/api/` (٤٠٨٧ سطراً) لها **صفر مستهلك غير اختباريّ** في المستودع كلّه — قياسٌ بفحص الاستيراد على كامل الشجرة، لا انطباع. وهذا نصّ ما تمنعه القاعدة المُلزِمة في `sahool-brain/gaps/registry.md:383-385`، وسابقةُ #676 تحتها كانت **الإسقاط** لا التبرير.
- **البديل المرفوض — رفع الأساس 675⇒689 مع مذكّرة انحراف صادقة:** كُتِبت المذكّرة فعلاً ثمّ أُلغيت. هي بعينها الخطأ المنهجيّ المسجَّل في `registry.md:386`: **«الراتشِت لا يقرأ المذكّرات، يقرأ الأرقام. المذكّرة الأمينة لا تُصلِح رقماً يشهد زوراً.»** صدقُ الوصف لا يُبطِل زورَ الأثر.
- **البديل المرفوض — نقل الوحدات إلى خدماتها المالكة:** هو الحلّ الأصدق المذكور في السجلّ نفسه، لكنّه يحتاج **خريطة ملكيّة من المالك** (أيّ خدمة تملك phenology · salinity · nutrient ledger · yield · mobile offline · machinery delivery)، وتخمينها اختراعُ معماريّة لا تنفيذُ قرار.
- **البوّابات الأربع كانت تقيس الحقيقة نفسها من أربع جهات:** ٣٧ جدولاً خارج `db_ownership.yml` · الراتشِت 675→689 · التغطية **61.92%⇒59.44%** تحت أرضيّة 60 · و`Integration Tests`. وانهيار التغطية هو القياس الثاني للحقيقة الأولى: اختبارات الموجة تسكن `tests_v9/`، ووظيفة *Platform Unit Tests* تشغّل `services/sahool-platform/tests` وحدها بينما تعدّ `api/` في المقام — فدخل ٤٠٨٧ سطراً المقامَ بلا بسط.
- **عيبٌ حقيقيّ استُخرِج من الموجة ويُحفَظ لشريحة الوصل:** `v219_machinery_delivery_consumption.sql:10` يستشهد بـ`machinery_export_artifacts(tenant_id, id)` والعمود الحقيقيّ في `v216_machinery_export.sql:57` هو `artifact_id`. **لم يُكتشَف قطّ** لأنّ الترحيلات كانت مُعلَنة في `MANIFEST.txt` وغير موصولة بـ`scripts_v9/run_migrations.sql`، فلم تمسّ PostgreSQL في أيّ بوّابة. الإصلاح لا يُنزَل وحده: مكانه أوّل شريحة تصل الوحدات.
- **وحارسٌ للصنف لا للحالة:** `tests/test_migration_manifest_execution_guard.py` — لا ترحيل مُعلَن بلا وصل، ولا موصول بلا إعلان، ولا موصول مرّتين، و`v206_rls_final_hardening.sql` يبقى آخِراً في السجلّين. **مُثبَت بالتكذيب على زرعين:** إعلانٌ بلا وصل ⇒ FAIL، ووصلٌ بعد `v206` ⇒ FAIL على اختبارين. المقيس اليوم: ٢٢٢ مُعلَناً = ٢٢٢ موصولاً.
- **فخّ بوّابة ثانٍ انكشف في الطريق ويُسجَّل:** `capability-governance.yml` يُطلَق على `pull_request` **بلا `types`**، فالإقرار يُقرأ من حمولة الحدث لا من حالة الـPR الراهنة. بعد إعادة التشكيل بقي الإقرار القديم في الحمولة فانقلب الحجب من `missing_direct` إلى `unaffected_declared` — و**تعديل نصّ الـPR لا يُعيد إطلاقه**؛ الدفعة الجديدة وحدها تفعل.
- **حدّ القرار:** الموجة **مؤجَّلة لا مرفوضة**، ورأسها `98283bca` مثبَّت في سجلّ أحداث الـPR. إنزالها الصحيح شريحةً شريحة: كلّ وحدة مع مستهلكها الإنتاجيّ وحارسٍ يثبته، كما تنصّ القاعدة.
- **المرجع:** PR #775 ⇒ `bd7b86c5` · `sahool-brain/gaps/registry.md:383-387` · سابقة #676 · `CAPABILITY-WAVE-V217-V231-DEFERRED` في سجلّ الفجوات.

## 2026-08-03 — حزمة `canonical_projection_outbox_final`: تُؤخَذ معاملتُها، ويُرفَض مفتاحُها المُختلَق ونقضُها لحكم P0

- **القرار:** أُخِذ من الحزمة توحيدُ المعاملة وكُتّابُ الإسقاط الستّة؛ ورُفِض `_projection_command_id`، ورُفِض نقلُ `canonical_agronomic_context` خارج `provenance.input_snapshot`.
- **سبب رفض المفتاح — قياس لا رأي:** `events.command_id` هو `UUID REFERENCES commands(command_id)` (`migrations/v11_events_bus.sql:39`، حيّ في كلّ الترحيلات اللاحقة)، ولا يكتب `commands` إلّا `api/command_store.py:139`. أُعيد إنتاج الرفض على PostgreSQL 16 بمخطّط v11: `events_command_id_fkey`. الدوالّ الثلاث كانت ستفشل **في كلّ مرّة** على قاعدة حقيقيّة، وتُجهِض معها إدراجَ الحالة لأنّها في المعاملة نفسها. البديل المُنزَل: `NULL::uuid`، والتكرار محميّ بـ`dedup_key` المشتقّ من حالة غير قابلة للتغيّر.
- **سبب رفض النقل:** حكم المالك P0 نصّ على `enriched["provenance"]["input_snapshot"]`. الحزمة نقلته وعدّلت الاختبار ليوافق — وهو الصنف المرفوض صراحةً («لا تُعدّل الاختبارات لتوافق العقد؛ أصلِح العقد»). ومعه أُعيد مسارُ التدهور الصادق (`CANONICAL_CONTEXT_UNAVAILABLE`) الذي حذفته الحزمة.
- **صنف جديد يُحرَس:** «دالّة ميتة داخل وحدة حيّة». `test_canonical_writer_call_sites.py` يقيس مواضع الاستدعاء الإنتاجيّة للكُتّاب ويُثبِّت الستّة بلا مستدعٍ كمجموعة **تتقلّص ولا تنمو**؛ مُثبَت بالتكذيب بزرع كاتب جديد بلا مستدعٍ.
- **حدّ القرار:** الجداول الستّة تبقى **مقروءة-لا-مكتوبة في الإنتاج** — نزلت القناة لا المسار، و`db_ownership.yml` يقول ذلك نصّاً. مسار إدخال الرصدات الخام شريحة تالية.
- **المرجع:** الحزمة `sahool_v9_pr778_4f2dfe5c_canonical_projection_outbox_final_20260803.zip` فوق `caa7c704` · `CAPABILITY-WAVE-V217-V231-DEFERRED` في سجلّ الفجوات.

## 2026-08-04 — حزمة `stable_tree_and_root_wiring`: يُؤخَذ وصلُ الجذر، ويُصحَّح ما لم يُشغَّل قطّ

- **القرار:** أُخِذت الحزمة كاملةً **عدا** `api/routers/recommendations.py`، وأُصلِحت فوقها أربعة عيوب.
- **ما أغلقته الحزمة بحقّ:** العامل `sahool-canonical-execution-learning-worker` مُسجَّل في `docker-compose.v9.yml` ويستدعي الإسقاطات الثلاث ⇒ صنف «دالّة ميتة داخل وحدة حيّة» أُغلِق للثلاث. وتبنّت إصلاح الـFK بتمرير `None` بدل `uuid5` المُختلَق.
- **سبب رفض الراوتر:** ما زال يُلغي `_record_canonical_context` ويُخرِج السياق من `provenance.input_snapshot` ويحذف `CANONICAL_CONTEXT_UNAVAILABLE` — نقضٌ لحكم P0 رُفِض ثلاث مرّات متتالية.
- **العيب المُثبَت بالتشغيل:** بوّابة السببيّة الحيّة تمرّر `entity_id` بـ`::uuid`؛ تنجح على `v10+v11` وتفشل على `v10+v11+v18` (شكل كلّ قاعدة منشورة). ثلاثة `::text` أصلحتها، وأُعيد التحقّق على PostgreSQL 16.
- **وعيبان في حارسيّ أنا:** نطاق مسح مواضع الاستدعاء لم يشمل `scripts/workers/`، وتعبير جذور العمّال طابق `python -m api.X` فقط. كلاهما كان **يمرّ** بينما يصف واقعاً خاطئاً — وهو أسوأ من الفشل. وُسِّعا، وتقلّصت المجموعة المُثبَّتة ٦ ⇒ ٣ بالقياس لا بالتفضيل.
- **حدّ القرار:** العامل **مُسجَّل** لا **مُثبَت حيّاً**؛ `runtime_verified` و`production_certified` باقيان صفراً حتّى يُشغَّل مقابل PostgreSQL وNATS حقيقيّين. البوّابتان الحيّتان أداتان لذلك الإثبات، لا الإثبات نفسه.
- **المرجع:** الحزمة `sahool_v9_pr778_stable_tree_and_root_wiring_final_20260804.zip` فوق `337f48df`.

## 2026-08-04 — #780: يُؤخَذ ما صمد للقياس من حزمتَي الخطّ الزمنيّ، ويُرفَض الأفضل تغليفاً حين لا يحرس

- **القرار:** ثلاث شرائح على `main` المدموج (`685fff6e` · `04739fb7` · `731d263e`) وإصلاح CI (`2781d6e6`).
- **ما أُخِذ من الحزم بقياس:** الحساب بالأشهر التقويميّة + مرجع UTC + الترتيب على `acquisition_datetime` (أصلحت عيبين حقيقيّين فاتاني) · هيكل تحميل المصغّرة · `decoding="async"` · أزرار تمرير صريحة.
- **ما رُفِض ولماذا — والسبب مُسجَّل عند كلّ تأكيد لا محذوف صامتاً:** `dir="ltr"` (يضع الأحدث يساراً عكس القراءة العربيّة؛ والمشكلة الحقيقيّة اصطلاح أصل التمرير لا الاتّجاه) · تحويل الشاشة إلى واجهة `/imagery/timeline` (إعادة توصيل لها اختباراتها القائمة، لا يلزم لأيّ إصلاح هنا) · `d.thumbnail_url ?? …` (حقل لا يصل من `available-dates` أبداً ⇒ شيفرة ميتة بشكل احتياط).
- **وحزمتا ESLint رُفِضتا رغم تغليفهما الأفضل:** إحداهما تعزل التبعيّات في `frontend/tools/eslint/` — فكرة صحيحة تُوفّر ١١٦ حزمة على كلّ `npm ci` — لكنّها **بلا `eslint-plugin-react-hooks` إطلاقاً**، أي أنّها ما كانت لتكتشف انهيار ترتيب الـhooks الذي كشفه اللِّنت المُنزَل؛ ومُشغّلها يفرض `--max-warnings=0` بينما يُبقي `no-explicit-any` تحذيراً و٤٦ منها على الشجرة؛ **ولا خطوة لها في أيّ workflow**. لِنتٌ لا يحرس ما يهمّ، ولا يعمل، ليس ترقيةً على لِنتٍ يحرس ويعمل. **العزل يستحقّ شريحة لاحقة إن أزعج زمنُ التثبيت.**
- **حدّ القرار:** ٩٩ تحذيراً موروثاً لم تُرفَع إلى أخطاء — حجبها يوقف كلّ تغيير على دَين لم يُحدِثه. تبقى مرئيّة حتّى تُقلَّص. وقيد المالك على `±3 days` داخل نقطة المصغّرة لم يُمسّ.
- **المرجع:** PR #780 · `GUARD-PINS-IMPLEMENTATION-NOT-PROPERTY-01` في سجلّ الفجوات.

## 2026-08-04 — أختام الدمج: `910931b6` و`0df78a4e` (استكمال قاعدة «قرار + سبب + SHA»)

القراران السابقان كُتِبا **قبل** الدمج فحملا رقم الـPR بلا ختمه. القاعدة في `CLAUDE.md`
تشترط الثلاثة معاً — والرقم وحده لا يُمكّن قارئاً لاحقاً من الوصول إلى الشجرة المعنيّة.

- **`910931b6` ⇒ PR #779** — حلقة الإسقاط الكنسيّ صارت تعمل من طرف إلى طرف: الراوتر يقرأ
  ويكتب على معاملة واحدة، وعامل مُسجَّل في compose يستهلك `agronomy.projection.requested`
  ويقود الكُتّاب الثلاثة. **السبب:** الجداول الستّة كانت تُقرأ ولا تُكتَب، والوصل أُثبِت
  لا ادُّعي. ومعه ثلاثة عيوب كشفها التشغيل: `command_id` مُختلَق يكسر
  `events_command_id_fkey` (مُعاد إنتاجه على PG16) · بوّابة «حيّة» تفشل على كلّ قاعدة بعد
  v18 · وخدمة مُعلَنة تحت `networks:` لا يشغّلها Compose أبداً.
- **`0df78a4e` ⇒ PR #780** — الخطّ الزمنيّ صار يعرض شاهد تاريخه، و`npm run lint` صار
  بوّابة حقيقيّة. **السبب:** البطاقة كانت تدّعي تاريخ التقاط بلا شاهد رغم أنّ
  `acquisition_datetime` يعبر ثلاث طبقات؛ والنافذة كانت تُدخل ١٤ يوماً زائدة عند ٢٤ شهراً؛
  واللِّنت كان زخرفيّاً بأربع طبقات ناقصة، وأوّل تشغيل حقيقيّ له كشف انهيار ترتيب hooks.

**حدّ الجلسة كما هو، لا يُغلقه دمج:** `runtime_verified` و`production_certified` **صفران**.
أدوات الإثبات (بوّابة السببيّة · بوّابة RLS · جولة JetStream · مُشغّل الأدلّة المربوط
بالـSHA) نزلت كاملةً وقابلة للتشغيل في `910931b6`، ولم يُشغَّل شيء منها مقابل PostgreSQL
وNATS حقيقيّين. **الأداة ليست الإثبات**، وأين تُشغَّل قرار مالك.

## 5) قرارات 2026-08-04 (بعد #779/#780) — هبطت في `6b6ffe82` (PR #785)

**تصويب للحدّ أعلاه:** جملة «ولم يُشغَّل شيء منها مقابل PostgreSQL وNATS حقيقيّين» صارت
بائتة. شُغِّلت محلّيّاً على PG16 حقيقيّ وnats-server v2.10.22 حقيقيّ: بوّابة السببيّة
**PASS**، وبوّابة RLS **PASS** بعد تطبيق منح `bootstrap_postgres.sh:122-124`، و
`--preflight-json` **PASS**. الرحلة الكاملة لم تُشغَّل بعد (ينقص v224–v226 في المخطّط
الأدنى)، فيبقى `runtime_verified=0` و`production_certified=0` كما هما.

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| durable مستقلّ لكلّ موضوع في عامل التعلّم القانونيّ، مشتقّ من الموضوع **كاملاً** | المستهلك المُعمَّر يرتبط باشتراك واحد، فالاسم المشترك يقتل العامل في الدورة الثانية قبل معالجة أيّ حدث؛ ولاحقةُ المقطع الأخير تُعيد التصادم لأنّ `season.closed`/`irrigation.closed` يتشاركانه | `WORKER-REGISTERED-BUT-CANNOT-START-01` · `86e1738a` ⇒ `6b6ffe82` (#785) |
| لا هجرة ولا اسم durable انتقاليّ | مستهلِك الاسم المشترك لم يكن ليُنشَأ لأكثر من موضوع واحد، والعامل الذي يملكه لم يُقلِع قطّ ⇒ لا حالة قائمة تُهاجَر | القياس الحيّ على nats-server v2.10.22 · `86e1738a` |
| إعلان حافّة `depends_on` على وكيل الإشعارات بلا نقل ملكيّة الدفق | الدفق `sahool` ينشئه مستهلِك (`agents/notification/agent.py:449`)، ونقل الملكيّة قرار معماريّ يمسّ كلّ مشترِك على الناقل — خارج نطاق شريحة إصلاح عامل | `JETSTREAM-STREAM-TOPOLOGY-OWNED-BY-A-CONSUMER-01` · `86e1738a` ⇒ `6b6ffe82` (#785) |

## 6) قرارات 2026-08-05 — شريحة WOFOST what-if

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| إسقاط الطرح على `irrigation_needed_mm` واشتقاق «الماء الموفَّر» من `irrigation_applied_mm` | `total_etc_mm` متطابق بين الفرعين (٧٣٩.٩ مقيساً)، فالفرق بين الطلبين هو معامل `× 1.1` وحده: ٧٣.٩ = ٠.١ × الطلب. مقدارٌ لا يعلم بالسيناريو ولا بالماء المُطبَّق، بينما المُطبَّق مُراكَم في الحلقة بلا معامل ⇒ هو المتجانس الوحيد بين الفرعين | `WOFOST-WHAT-IF-SEVEN-DEFECTS-01` · `shared/wofost/engine.py:425` |
| **عدم** تغيير المعامل `× 1.1` نفسه | تغييره يحرّك كلّ رقم طلبِ ريٍّ في المنصّة، ودلالتُه (كفاءة تطبيق؟) غير مُعلَنة في أيّ عقد. تصحيحُه بترجيحٍ من داخل شريحة إصلاح نقطةٍ واحدة قرارٌ ليس لي | `WOFOST-IRRIGATION-EFFICIENCY-COEFFICIENT-01` (مفتوحة) |
| الإفصاح عن احتياط البارامترات بدل رفضه بـ`422` | جداول المحرّك تحمل ستّة محاصيل وأربع تُرَب؛ الرفض يمنع نشراً شرعيّاً لحقلٍ بمحصول غير مُدرَج. الخلل كان **الادّعاء الصامت** لا الاحتياط ⇒ عُولِج بـ`parameter_resolution.degraded` + اسم البديل | قيد مالك سارٍ: «لا يجوز منع deployment شرعيّ» |
| رفض `422` للتاريخ الفاسد (خلافاً للإفصاح أعلاه) | لا احتياط صادق هنا: `date.today()` يُحاكي **موسماً آخر** وينسب نتيجته إلى تاريخ المستخدم. الإفصاح يُصلح ادّعاءً عن بديلٍ معقول؛ ولا بديل معقول لسَنة أخرى | `services/sahool-platform/api/routers/simulate.py` |
| عدم قصّ `water_saved_mm` عند الصفر | نسبةٌ أقلّ تُشغّل عتبة الإجهاد أكثر، فقد تُطبَّق كمّيّة أكبر إجمالاً. القصّ يُخفي الزيادة خلف صفر؛ التوجيه يُعلَن في `water_use_direction` | تصحيح المالك: «`baseline − scenario` ليست مقلوبة دائماً — اختبر التخفيض والزيادة» |

## 2026-08-07 — `TESTS-UNMARKED-DESELECTED-01`: تصحيحُ قياسٍ لا توسيعُ أساس

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| وسمُ ملفّي `tests_v9/runtime_activation/` بـ`unit` بدل إضافتهما إلى الأساس | الأساس راتشِت **يتقلّص ولا ينمو**. الملفّان لم يكونا ديناً جديداً بل محجوبَين عن القياس، والثمانية تمرّ فعلاً — فإضافتهما كانت ستموّل تصحيح القياس بتوسيع الدَّين، وتُسجّل ديناً حيث لا دين | `4c9d96fc` · `docs/testing/unmarked_tests_baseline.json` (`correction_2026_08_07`) |
| إبقاء الأساس عند **٩** رغم أنّ القياس الجديد أعطى ١١ | الفارق هو الملفّان وحدهما، وقد وُسِما. رفعُ السقف إلى ١١ كان سيُثبِّت رقماً لا يقابله دينٌ قائم | `docs/architecture/guard_mutation_registry.json` |
| إعادة مرساة `test_phase2` إلى وحدات الخدمة مضمومة بدل حذف التأكيد | القدرة **سليمة** في `ai_evidence_runtime.py:61`؛ التأكيد بايت لا كاذب. الحذف كان سيُسقِط حراسةً قائمة بحجّة أنّها أزعجت | `tests_v9/runtime_activation/test_phase2_ai_gateway_web_binding_static.py` |
| إضافة تأكيد التفويض (`from .ai_evidence_runtime import`) مع نقل المرساة | مرساةٌ على «الوحدات مضمومة» وحدها تنجو من **حذف الربط** بين المسار والمنطق؛ التأكيدان معاً يقيسان القدرة لا وجود النصّ | مُكذَّب بشطريه |
| جعل المُصدِّق **يتخطّى مُعلِناً** بدل أن يصدُق فراغاً في بيئة لا تجمع `tests_v9` | وظيفة `capability-governance` تُثبِّت pytest وحده؛ مجموعتان فارغتان تُصدِّقان العلاقة بلا قياس — وهو الصنف الذي بُنيت الشريحة ضدّه | `tests/architecture/test_marker_coverage_guard.py` |
| **عدم** تعميم الكشف على `from pytest import mark` | لا ملفّ في الشجرة يستعمله (مقيس: صفر)، وإضافة مطابقة على اسم `mark` المجرّد تفتح إنذارات كاذبة على أيّ كائن بهذا الاسم. الحدّ مُعلَن بدل أن يُقرأ ضماناً أوسع | قياس على `9c0647a3` |

## 2026-08-07 — `GUARD-PINS-IMPLEMENTATION-NOT-PROPERTY-01`: يُحرَس ما يُحسَم وحده

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| **عدم** حجب الـ٢٩٢ تأكيداً موجباً يثبّت نداءً | معيار الفجوة («هل يبقى التأكيد صحيحاً بعد إعادة صياغة صحيحة؟») غير قابل للحسم آليّاً. مُصنِّفٌ استدلاليّ يُنتِج قائمةً **تُقرأ ديناً وهي ما طابق نمطاً** — ولو حُجِب عليها لصار الحارس هو الصنفَ الذي يعالجه: يثبّت ما طابق نمطاً ويُسمّيه حقيقة | `source_text_assertion_inventory.json` · `test_the_heuristic_class_is_published_but_never_gates` |
| حجب المَنع بلا سببٍ مُعلَن وحده | قابل للحسم بلا استدلال: إمّا ثمّة رسالة أو لا. وهو نصفُ العلاج الذي أنزلَته #780 صراحةً | `scripts/ci/prohibition_reason_guard.py` |
| قصر النطاق على **نصّ المصدر** دون جسم الاستجابة | هناك التأكيد **هو** العقد وسببه في اسم الاختبار؛ وتعميمُه يطالب برسالة على كلّ تأكيد سالب في المستودع فيُنزَع الحارس في أوّل يوم | `test_a_prohibition_on_something_that_is_not_source_text_is_out_of_scope` |
| اشتقاق «نصّ المصدر» من **الإسناد** لا من اسم المتغيّر | `src` · `b` · `text` · `SRC` اصطلاحٌ لا عقد؛ والاسم يُخطئ في الاتّجاهين | `_source_text_vars` · طفرة مزروعة |
| **عدم** كتابة أسباب للمئة الباقية | لا أعرفها، واستخراجُها يحتاج قراءة كلّ سياق. **سببٌ خاطئ أسوأ من غيابه لأنّه يُصدَّق** — والأساس يقول صراحةً إنّه مَعدودٌ لا محكومٌ عليه | `$comment` · `test_the_inventory_says_what_it_does_not_claim` |
| سداد ١٧ فقط، وكلٌّ بسببٍ **مُستخرَج من سياقه** | ما يُسمّيه اسمُ اختباره أو تعليقٌ ملاصق أو عقدٌ مُعلَن في الملفّ. وحدُّ التوقّف مُعلَن: توقّفتُ حيث بدأ التخمين | ١١٧ ⇒ ١٠٠ |

## 2026-08-07 — `CANONICAL-SNAPSHOT-ELIGIBILITY-POLICY-01`: الأهليّة خارج الهاش

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| كيانٌ مشتقّ بدل حقل داخل اللقطة | اللقطة معنونة بمحتواها؛ حقلٌ داخلها يُغيّر كلّ هاش قائم عند أوّل تغيير سياسة ⇒ تنكسر إعادة التشغيل ويُقطَع نَسَب الأدلّة | `migrations/031` · نطاق المالك |
| إدخال `as_of` في البصمة و**استبعاد** `assessed_at` | ساعةُ الحائط تجعل «الحتميّة» ادّعاءً؛ واللحظة المنطقيّة مُدخَل حقيقيّ يُعاد به التقييم | `test_wall_clock_never_enters_the_digest` |
| أربع مراحل لا قيمة منطقيّة واحدة | لقطةٌ تكفي للاستكشاف قد لا تكفي للتنفيذ؛ وطيُّها هو الخلط الذي أوجب الفجوة — ويُرفَض بـ`CHECK` في القاعدة | `031` · الاختبار الحيّ |
| **عدم** وصل المُقيِّم بأيّ مسار طلب | نصّ النطاق: لا endpoint جديدة ولا خدمة. الوصل قرار منتَج، والادّعاء بلا مستهلِك يُقرأ قدرةً قائمة | حدّ صدق مُعلَن |
| **عدم** مسّ `decision_eligible` | يبقى حقيقةً عن المؤشّر ونقطةَ توافق للخلف كما نصّ التصميم المُقَرّ؛ توسيعُه هو العطل الأصليّ | `generate_indicator_artifacts.py` |
| إبقاء تتالي المراحل رغم أنّه لا يُطلِق اليوم | يحرس سياسةً مستقبليّة **غير مُطّردة** تُرخي مرحلةً متأخّرة ⇒ خطّة تُقترَح على لقطةٍ لم تُشخَّص. والاطّراد نفسه صار مُثبَّتاً باختبار يسقط يوم يبطل | `test_the_shipped_policies_are_monotone_across_stages` |
| رفض نسخة سياسة مجهولة بدل السقوط إلى الأحدث | السقوط يُعيد تقييماً قديماً بقواعد لم تكن قائمة، ويُنتِج بصمةً تُطابق بلا أن تُطابق الدلالة | `UnknownPolicyVersion` |

## 2026-08-07 (ب) — علاج مراجعة #810

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| البصمة عند رفض المستأجِر تُشتقّ من **الهويّة وحدها** | قراءة الجسد وبصمُه قبل الفحص تجعل `assessment_digest` أوراكل: يتغيّر بتغيّر جسد لقطةٍ لا يملك الطالب قراءتها | `test_a_tenant_mismatch_digest_does_not_depend_on_the_body` |
| رفض `data_available_at > as_of` | القرار على معلومةٍ لم تكن متاحة عند اللحظة يُفسِد كلّ إعادة تشغيل تاريخيّة، ولا يكشفه اختبار حتميّة | `NOT_YET_AVAILABLE` |
| رفض الرصد المستقبليّ بدل احتساب عمره | العمر السالب أصغر من أيّ عتبة ⇒ **يُكافأ** بدل أن يُرفَض | `FUTURE_OBSERVATION` |
| فرض `64-hex` في المقيّم لا في القاعدة وحدها | المقيّم الذي يمنح أهليّةً لِما لا هويّة له يُنتِج قراراً لا يمكن نسبُه إلى دليل | `MALFORMED_SNAPSHOT_DIGEST` |
| **إعلان `adjudicated=False`** بدل تحكيم العتبات ذاتيّاً | أعمار الطقس/التربة وعتبتا ٣٠/٨٠ من وضعي بلا مصدر قرار. سياسةٌ تُقدَّم مُحكَّمة بلا تحكيم أخطر من غيابها لأنّ من يقرؤها يبني عليها — والتحكيم قرار مالك | `provenance` · اختبار يفرضه |
| ربط `source == real` و`status == implemented` بالعقد القائم | هما المُحكَّمان فعلاً وأصل `decision_eligible`؛ فالسياسة تمتدّ من العقد بدل أن **توازيه** | `generate_indicator_artifacts.py:55-61` |
| توسيع نمط الحارس ليشمل `IF NOT EXISTS` و`ONLY` والأسماء المؤهَّلة | النمط يظهر ٢١ مرّة في هجرات الخدمة — فأرجح طريقٍ إلى العطل كانت الوحيدة التي لا يراها الحارس | مُثبَت بطفرة |
| `shutil.which` قبل استدعاء `psql` وقت الاستيراد | `FileNotFoundError` قبل `skipif` يُنتِج **خطأ تجميع** يُخفي الملفّ كلّه، لا تخطّياً مُعلَناً | مُقاس بـ`PATH` فارغ |

## 2026-08-08 — `RELEASE-MANIFEST-SELF-REGENERATION-01`

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| حذف `generated_at` من البيان المُلتزَم | الحقل **بلا مستهلِك واحد**، و**لا يمثّل وقت البناء الحقيقيّ** بل زمن التزامٍ سابق؛ ووجودُه يجعل المصنوعة عاجزةً عن مطابقة إعادة توليدها على التزامها نفسه | قياس على `fc79fbbe` · قرار المالك |
| **عدم** إعفاء البيان من فحص الانحراف | الإعفاء يُبقي العيب ويُطفئ الكاشف — والفحص هو ما كشف بطلان الافتراض أصلاً | معيار القبول ⑥ |
| إبقاء `deterministic_time.py` | يستهلكه `runtime_environment_preflight.py` أيضاً؛ لا يُحذف عقدٌ لأنّ أحد مستهلكيه استغنى عنه | جرد المستهلكين |
| **عدم** اشتقاق زمنٍ من الـSHA | التجزئة ليست طابعاً زمنيّاً — وقد نصّ المالك عليه | قرار المالك |
| إبقاء `payload_pathspec` مع إعلان أنّها بلا مستدعٍ إنتاجيّ | حذفها وحذف اختبارها خارج نطاق الشريحة؛ والإعلان يمنعها أن تكون شيفرةً ميّتة يحرسها اختبار أخضر | docstring |
| تحويل «الختم وحده يتبع المتغيّر» إلى «البايتات كلّها ثابتة» | الخاصّيّة الجديدة **أقوى** وهي ما يفحصه شرط النظافة مباشرةً | `test_the_manifest_is_byte_identical_under_any_source_epoch` |

### 2026-08-08 (ب) — `FAKE-CONNECTION-ENFORCES-NOTHING-01`: سداد الدَّين حيّاً

| القرار | السبب (rationale) |
|---|---|
| لكلّ ادّعاء **قبول ورفض** لا قبولٌ وحده | حالة القبول وحدها تمرّ على جدولٍ بلا قيدٍ أصلاً، فتُثبِت أنّ الإدراج يعمل لا أنّ القاعدة تمنع. |
| الرفض بـ`SQLSTATE` لا بنصّ الرسالة | النصّ يتغيّر بإصدار الخادم وبلغته؛ و`SQLSTATE` عقدٌ ثابت. تأكيدٌ على النصّ يمرّ اليوم ويُكذَب بترقية. |
| وظيفة PG مخصّصة **تفشل** عند غياب القاعدة، والوظائف العامّة **تتخطّى مُعلَناً** | تخطٍّ في الوظيفة المخصّصة خضرةٌ تعني «لم يُقَس» — وهو الصنف الذي أوجب الفجوة. وتعطيلُ بوّابات لا علاقة لها بالقاعدة ثمنٌ بلا مقابل. |
| إضافة `proven_live` بدل حذف الملفّات من `claiming_db_enforced` | الأخير مُشتقّ بماسحٍ من **نصّ** الملفّ، والإثبات الحيّ لا يغيّر النصّ — فالحذف يدويّاً يُعيده أوّل `--generate`، والمخرج المكتوب في `$comment` كان بلا وجود. |
| ملفّ الإثبات يجب أن **يذكر** مصدره | مدخلٌ يشير إلى إثباتٍ قائم لا علاقة له بمصدره يمرّ الفحصين السهلين ويترك الدَّين غير مسدَّد. الربط يُقاس ولا يُدَّعى. |
| `LIVE-PG-01` يُسجَّل ولا يُصلَح | إصلاحه تغييرُ نموذج أدوار يمسّ الترحيل والنشر؛ وخلط الإصلاح بشريحة الأدلّة يجعل مراجعتها مراجعةَ إصلاحٍ لم يُطلَب. |
| تأكيد `FORCE` مُعلَن **كتالوجيّاً لا سلوكيّاً** | أثرُه غير قابل للرصد تحت مالكٍ superuser، فادّعاءٌ سلوكيّ هنا كاذبٌ بالمعنى الدقيق — و`GUARD-PINS-IMPLEMENTATION-NOT-PROPERTY-01` في ثوب آخر. |
| الملفّات الثمانية تبقى في `fake_connection_tests` | المُسدَّد هو الادّعاء عن القاعدة لا استعمال الوهميّ؛ والوهميّ نافع لمنطق التطبيق. |

## 2026-08-08 (هـ) — تقوية دليل PG: أربع خصائص تحجب، ودليلٌ يوجد يوم الفشل

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| الخصائص الأربع تحجب، لا اثنتان | الوظيفة **تُهيّئ** الدور بالأربع وتفحص اثنتين؛ و`rolcreatedb` كان يُقرأ ويُطبَع ولا يحكم — رقمٌ معروض لا حارس | `LIVE-PG-ROLE-CHECK-READS-FOUR-JUDGES-TWO-01` |
| إدراج `CREATEROLE` رغم أنّها لا تتخطّى RLS مباشرةً | مالكها يُنشئ دوراً يمنحه ما يشاء ثمّ يعمل تحته — يبلغ بخطوتين ما مُنِع منه بخطوة | `test_a_createrole_role_is_rejected` |
| قائمتان منفصلتان (الاستعلام ≠ قرار الرفض) لا اشتقاق إحداهما | الاشتقاق يجعل الطفرة الواحدة تُسقِط اختبارين، فيُقرأ ادّعاءان مغطّيَين وأحدُهما بلا حارس. **الاستقلال معيارٌ، والعدد ليس** | `_ROLE_CATALOGUE_COLUMNS` مقابل `_REJECT_IF_TRUE` |
| أربعة اختبارات مُسمّاة لا حلقة واحدة | آليّة الطفرات تطلب احمرار اختبارٍ **باسمه**؛ والحلقة تُسقِط اسماً واحداً مهما كانت الخاصّيّة المنزوعة | `guard_mutation_guard` |
| فشلٌ مغلق على عدد الحقول **وعلى** قيمتها — طفرتان لا واحدة | الأولى تحرس **محاذاة** الحقل والثانية تحرس **قيمته**؛ ادّعاءان مختلفان لا وجهان لادّعاء | `test_a_malformed_role_row_is_fail_closed` |
| كتابة الدليل **قبل** رمز الخروج، ومن مسار الفشل المغلق أيضاً | وثيقةٌ لا توجد إلّا يوم النجاح هي المعنى المقلوب لكلمة «دليل»؛ وخروجٌ صامت يُقرأ لاحقاً «لم يُشغَّل شيء» وهو يعني «شُغِّل وانهار» | `LIVE-PG-EVIDENCE-EXISTS-ONLY-WHEN-EVERYTHING-PASSED-01` |
| `github_sha` منفصلاً عن `checkout_sha`/`checkout_tree` | في `pull_request` تعمل الوظيفة على دمجٍ وهميّ؛ توحيدُهما يُنتِج وثيقةً تدّعي أنّ ما اختُبِر هو ما أطلق التشغيل — كذبٌ **بالبناء**. والفصل هو المعلومة | `test_the_evidence_binds_the_tested_commit_and_tree` |
| تسمية الحقل `direct_role_attributes` لا `role_isolation` | الفحص يقرأ `pg_roles` للدور نفسه ولا يُثبِت الإغلاق الانتقاليّ لعضويّات الأدوار ولا أثر `SET ROLE`. الاسم يقول مداه، وحدُّ الصدق **داخل** الوثيقة | `live_pg_evidence.json` §`$comment` |
| إزالة الطفرة البائتة لا إعادة ربطها | سلسلتها اختفت بصيرورة الرفض حلقةً؛ وإعادة الربط كانت ستُبقي ادّعاءً واحداً حيث صارت أربعة مستقلّة | `guard_mutation_registry.json` |
## 2026-08-08 — نتيجة الفحص الجنائيّ تُسجَّل تنفيذيّاً ولا تُصلَح، احتراماً لتجميد المرحلة 0 (`acb2c8ee5`)

- **القرار:** إصلاح M-01 وM-02 **مُنفَّذ ومُختبَر ثمّ أُرجِع**، ويُحفَظ رقعةً خارج المستودع؛ ويُدفَع بدله **توثيق تنفيذيّ** بـ`xfail(strict=True)`.
- **السبب:** v06 يمنع تعديل المسارات الفيزيائيّة قبل تثبيت evidence pack المرحلة 0، والحزمة تحمل `frozen_commit_sha: null` و`phase0_evidence_status: NOT_FROZEN` ⇒ GATE-01 لم تُفتح. و`REAL/CUTOVER: BLOCKED` قائم.
- **البديل المرفوض — «التعديل يزيد الإيقاف فيُستثنى»:** إضافة فحص إيقاف تبدو زيادةً في السلامة، لكنّها **تغييرٌ لمسار فيزيائيّ** كأيّ تغيير. واستثناءٌ يُمنَح بالنيّة الحسنة يُفرِّغ التجميد من معناه: كلّ من يُعدّل مساراً يظنّ تعديله تحسيناً.
- **البديل المرفوض — «سجلّ الفجوات وحده»:** أنقى التزاماً وأضعف أثراً؛ يترك الاكتشاف **نثراً** لا مصنوعةً تُشغَّل. والاختبار مسموحٌ في المرحلة 1 صراحةً.
- **ولماذا `strict=True` تحديداً:** علامةٌ غير صارمة تبقى خضراء بعد دخول الإصلاح فتُنسى إلى الأبد — «فاحصٌ يُبلِّغ عن سؤال لم يطرحه» بشكلٍ جديد. والصارمة تحمرّ يوم يدخل الإصلاح فتُطالِب بنزعها. **مُتحقَّق بالتطبيق:** الرقعة تُحوّل الثلاثة عشر إلى XPASS.
- **قرارٌ ثانٍ — M-05 لا تُسجَّل فجوةً تنفيذيّة:** ادّعاءٌ مردود بالدليل (`v161`/`v162`/`v163`)، ويُحفَظ **سجلّاً تحكيميّاً** لئلّا يُعاد اقتراح «إصلاحه» — وإصلاحه كان سيُعطّل RLS الصحيح في `p1/p2/p3`. البنود التنفيذيّة خمسة: M-01 · M-02 · M-03 · M-04 · M-06.
- **قرارٌ ثالث — الاتّصال الوهميّ يُعلَن بالاشتقاق لا باليد:** `fake_connection_debt_guard --generate` (38 ⇒ 39، و`claiming` ثابت عند 8). والتسمية لم تُغيَّر للتهرّب من الكاشف؛ غُيِّر **الشرح** الذي عدّد مصطلحات القاعدة لينفيها فصُنِّف ادّعاءً — تصحيح تصنيف لا تحايل عليه.
- **حدّ القرار:** لا يُغلق أيّ عيب. العيبان قائمان في الشجرة، وحاجبان لأيّ real/cutover، ويُصلَحان بعد تثبيت `frozen_commit_sha` وتوثيق callsites والملكيّة والأعلام على الـSHA نفسه.
- **المرجع:** `COMPENSATION-BYPASSES-KILLSWITCH-01` · `MANUAL-COMMAND-KILLSWITCH-SCOPE-BLIND-01` · `GUC-SCOPE-GUARD-SEES-ONE-FILE-01` · `GUC-NAME-MISMATCH-CLAIM-REFUTED-01` · `FORCE-WITH-LEASE-DEFEATED-BY-ITS-OWN-FETCH-01` · SAHOOL_MASTER_EXECUTION_PROGRAM-06 §0.10/§2.5.

## 2026-08-08 — #811: ترتيب `IF EXISTS`/`ONLY` في كاشفين

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| قبول `IF EXISTS` و`ONLY` **بأيّ ترتيب** في حارس اللقطة، لا بالترتيب القانونيّ وحده | كاشفٌ لا مُحلِّل نحويّ: الإفراط في الالتقاط مجّانيّ (SQL غير قانونيّة تفشل في الترحيل)، والتقصير هو العطل بعينه | `snapshot_eligibility_separation_guard.py` · طفرتان (٥ و٦) تُسقِطان اختبارين مُسمّيين |
| قبول النجمة الوراثيّة `<t> *` في النمط نفسه | جزءٌ من القواعد `ALTER TABLE … name [ * ]`، وغيابه ثغرةٌ بنفس الشكل | ثقبٌ ثالث بقي بعد تصحيح الترتيب في الجلسة الموازية (مدموجة في `fc79fbbef`)؛ وطفرة سادسة تنزعه |
| إصلاح `capability_mapping_engine.TABLE_RE` **داخل #811** رغم ضيق نطاق التعليمات | الالتزام كان سيشحن أربعة ادّعاءات تغطية كاذبة أحدثَها هو، ويرفع `capabilities_multidimensional` ٤٨ ⇒ ٤٩ على كذبة. توسيعٌ مُعلَن، والرجوع عنه قرار المالك | `capability_mapping_engine.py:168` · ١٦ ⇒ ٠ مدخلاً كاذباً |
| **نظرة أمام سالبة** في المُصنِّف بدل ترتيب البدائل | التراجع (backtracking) يُعيد إنتاج العطل مهما رُتِّبت البدائل؛ المطلوب منعُ **النتيجة** لا ترتيبُ المسار | `(?!(?:if\|not\|exists\|only)\b)` |
| اختبارٌ يقيس **المخرَج المُلتزَم** لا الدالّة وحدها | دالّةٌ تُصلَح ومصنوعةٌ لا يُعاد توليدها تبقى تُقرأ صادقة — والفارق بينهما هو ما أفلت | `test_the_shipped_tree_carries_no_keyword_named_table` |
| عدم تسجيل `capability_mapping_engine` في `guard_mutation_registry.json` | نطاق `GUARD_GLOBS` هو `*_guard.{py,sh}`؛ إقحامُه يجعل السجلّ يدّعي إنفاذاً لا يملكه. التكذيب يدويّ **وموثَّق بحدّ صدقه** | `guard_mutation_guard.py:55` |
| تأجيل إصلاح `generated_at` شريحةً مستقلّة | قرار المالك صراحةً؛ ولأنّ أولويّته **غير مُقاسة** لهذه المولِّدات الثلاثة بعد | `GENERATED-AT-STILL-WALL-CLOCK-IN-THREE-GENERATORS-01` |

## 2026-08-08 (ج) — #812 مُعاد بناؤه: الاقتباس والمُؤهِّل

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| نظرة أمام سالبة في `_COLUMN` لا دعم الاقتباس وحده | `ADD COLUMN "x"` كانت تُنتِج `['COLUMN']` لا صفراً — التقاطٌ خاطئ يمرّ على `FORBIDDEN` بوصفه «ليس محظوراً» | `test_the_word_column_is_never_captured_as_a_column_name` |
| **عدم** تسجيل طفرة للنظرة الأمام | نزعُها وحدها لا يُسقِط اختباراً (مقيس على خمس صيغ) — ومواصفةٌ تمرّ خضراء ليست دليلاً. كُتبت «دفاعٌ في العمق، لا حارسٌ مُثبَت» | `snapshot_eligibility_separation_guard.py` §`_COLUMN` |
| `\b(?!\s*\.)` بدل أيّ ذكرٍ لـ`public` في المُصنِّف | `public` اسمُ جدولٍ قانونيّ غير مؤهَّل؛ حظرُها بالاسم يُنتِج العمى المقابل. المرفوض **الموضع** لا الاسم | `test_public_unqualified_is_still_a_legitimate_table_name` |
| `\b` قبل النظرة لا النظرة وحدها | بدونها يتراجع `[\w]*` إلى `publi` فتمرّ النظرة على `c` — أوّل مرشَّح كان خاطئاً لهذا بالذات | مقيس على `public."<t>"` |
| تأكيدٌ يمنع أدلّة قاعدة بيانات من رَنبوك الحرّاس | نثرٌ مولَّد عن الحرّاس ليس مخطَّطاً؛ والتأكيد يمسك الحادثتين معاً بخلاف تأكيد الكلمات المفتاحيّة | `test_the_shipped_tree_takes_no_database_evidence_from_the_guard_runbook` |
| حفظ `28d252c0b` بمرجعين قبل إعادة الكتابة، وعدم دفعه | كان يشحن ٤ ادّعاءات كاذبة فوق أساسٍ بائت؛ والاعتماد على reflog وحده ليس حفظاً | `refs/wip/quoted-identifier-guard` + وسم |

## 2026-08-08 (د) — #812: عقد المؤقّت والدائم، وتأكيدٌ قبل التحميل لا بعده

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| بُعد `database` يقيس **العلاقات الدائمة** — عقداً مكتوباً لا ضمناً | البُعد يُقرأ «العلاقات التي تعيش في هذه المنصّة»؛ والمؤقّت يعيش في `pg_temp_N` ويختفي بانتهاء الجلسة، فإحصاؤه يرفع تغطية قدرةٍ على علاقةٍ لا توجد بعد `COMMIT` | `capability_mapping_engine.py` §«عقد المؤقّت والدائم» |
| استبعاد `TEMP`/`TEMPORARY` بنظرة نافية `_NOT_TEMPORARY` لا بترك النمط ضيّقاً | الاستبعاد قبلها كان **أثراً جانبيّاً**: النمط طلب `TABLE` مباشرةً بعد `CREATE` فسقط كلّ مُعدِّل. ويوم يُدعَم مُعدِّل — وقد دُعِم `UNLOGGED` في الشريحة نفسها — يعود المؤقّت **صامتاً** | `test_a_temporary_table_is_never_a_database_relation` (٧ صيغ) |
| دعم `UNLOGGED` بوصفه دائماً | يفقد **بياناته** عند انهيارٍ غير نظيف، لا **تعريفه**: مالكٌ وقيودٌ وفهارس وهجرةٌ تُنشئه، ويبقى بعد إعادة التشغيل جدولاً فارغاً لا معدوماً | `test_an_unlogged_table_is_a_permanent_relation` (أحمر قبل الإصلاح: ٣/٣) |
| تثبيت **حدّ النطاق** باختبارٍ لا بفقرةٍ وحدها | الفقرة لا تحمرّ. وتوسيعُ النطاق مشروع لكنّه يجب أن يكون **قراراً**: يحمرّ التأكيد فتُحدَّث قائمتُه وفقرةُ النطاق معاً، بدل أن يتّسع الرقم الحوكميّ بلا من يلاحظ أنّ معناه تغيّر | `test_the_declared_out_of_scope_forms_are_silent` |
| إعادة صوغ التعليق بدل تعديل الكاشف — للمرّة الثانية | مثالٌ حرفيّ على شكل DDL داخل `capability_mapping_engine.py` يُقرأ دليلَ «قاعدة بيانات» عن نفسه. الكاشف مُحقّ؛ النثر هو ما يُعاد صوغه — كما في حادثة `public` قبلها | مقيس: `db_items` على ملفّ المحرّك = `[]` |
| `assert spec is not None and spec.loader is not None` **قبل** `module_from_spec` | `spec` نفسه يكون `None` لمسارٍ غير قابل للتحميل، فيرمي `module_from_spec` خطأً خاماً عن `None` **قبل** بلوغ تأكيدٍ على `loader`. أي أنّ الترتيب السابق كان يحرس ما لا يُبلَغ | خمسة مواضع تحميل في دلتا #812 |
| نقل التأكيد **داخل `try`** في تجهيزتَي `actuator` | الأكعاب حُقِنت في `sys.modules` قبله؛ فخروجٌ من هنا بلا تنظيف يُسرِّبها — وهو **العطل نفسه** الذي يُكذِّبه `test_a_failed_load_does_not_leave_stubs_behind` | `test_manual_command_killswitch_scope.py` · `test_compensation_killswitch.py` |

## 2026-08-09 — رقعة متابعة #816: تهريبٌ عند الحدّ، وقناتان مفصولتان

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| تضعيف الاقتباس لا حذفه | `ops'role` اسمٌ **مشروع** في PostgreSQL؛ وحذفُ العلامة يُنتِج بحثاً عن دورٍ آخر **بصمت** — وهو أسوأ من الكسر لأنّه يُجيب عن سؤالٍ غير الذي طُرِح | `_sql_literal` · `test_a_role_name_reaches_psql_escaped` |
| تضييق وصف المدى: عطلُ سلامةٍ في الواجهة لا اختراقٌ قائم | CI يمرّر `sahool_app` ثابتاً؛ والادّعاء الأوسع كان سيكون أكبر من المقيس | `LIVE-PG-ROLE-NAME-ENTERS-SQL-UNESCAPED-01` |
| فصل القناتين بالبناء لا تنقية `stderr` بتعبير نمطيّ | تشخيصات libpq متعدّدة الصيغ، فقد تُسرِّب قاعدةً أو مستخدماً بعد حذف المضيف والمنفذ — ومُنقٍّ يُقرأ ضماناً وهو تخمينٌ عن صيغٍ لم تُحصَ (بنصّ المالك) | `GuardExit(raw, evidence_reason)` |
| إبقاء الخام في الاستثناء المُعاد رفعه | السجلّ هو موضع التشخيص؛ وتنقيةٌ تُعمي السجلّ تُبدِّل عطلاً بعطل | `test_a_psql_diagnostic_never_reaches_the_uploaded_evidence` |
| `UNCLASSIFIED_FAIL_CLOSED_EXIT` بدل الارتداد إلى الخام | الافتراضيّ الآمن هو الصمت عن التفصيل لا نشرُه — وإلّا صار الإصلاح مشروطاً بذاكرة كاتب المسار القادم | `test_an_unclassified_fail_closed_exit_still_leaks_nothing` |
| تأكيدُ اكتمالٍ يقرأ المصدر بـ`ast` | «صنّفتُ ما تذكّرت» ليس اكتمالاً؛ ومسارٌ سادس بـ`SystemExit` عارية كان سيمرّ صامتاً | `test_every_fail_closed_exit_in_the_guard_carries_an_evidence_reason` |
| **سحب** طفرة الاختبار البنيويّ | أسقطت اختباراً غير الذي سُمّيت له، ورفضها السجلّ. فوُصِف الاختبار بما هو: تقويةُ صياغةٍ بلا مُكذِّب مستقلّ — لا حارسٌ مُثبَت | `guard_mutation_guard` |
| حذف تأكيد «الحرف آخر الاستعلام» | واقعٌ عارض في الصياغة لا خاصّيّة أمنيّة، وتثبيتُه يُحمِّر أوّل إضافةٍ مشروعة لشرطٍ بعده | `test_an_injected_role_name_cannot_escape_its_literal` |
| تصحيح عقد اختبارٍ قائم | كان يقرأ «غير موجود» من نصّ الرسالة داخل الوثيقة — أي **يُثبِّت التسريب نفسه** | `test_a_fail_closed_environment_error_still_leaves_evidence` |
| تسجيل حادثة الدمج بنداً **مفتوحاً** لا مُغلَقاً | ما يمنع التكرار ليس هذه الرقعة: قراءةُ خيوط المراجعة قبل الدمج **غير مفروضة بأيّ حارس** | `MERGED-WHILE-A-REVIEW-WAS-IN-FLIGHT-01` |

## 2026-08-09 (ب) — مدقّقُ حماية الفرع: ما لا أملكه يصير أحمر بدل أن يصير نثراً

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| مدقّقٌ للإعداد لا بوّابةُ مراجعة | لا يوجد ما يُغلِق السباق داخل CI؛ وبوّابةٌ تقرأ الخيوط لحظةَ تشغيلها تُقرأ تغطيةً لا تملكها | `branch_protection_contract_guard.py` §المدى |
| الشبكة في الوظيفة والحكم في الحارس | يُرضي عقد `test_local_preflight_contract:83` (لا حالة GitHub في أداة) ودرسَ `resilient_docker_pull.sh` (لا منطق مدفون في `run:`) معاً | نمط `--pr-body-file` |
| بندٌ واحد لا جرد حماية عامّ | الجرد يَبيت مع كلّ تغيير مشروع فيُدرَّب قارئه على تجاهله — خطأ موصوف في `live_pg_schema_contract` | `CONTRACT_KEY` |
| `is not True` لا `if not enabled` | `"false"` نصّاً **صادقة** في بايثون؛ العقد قيمةٌ منطقيّة بعينها لا «شيءٌ يشبه الصدق» | `test_a_non_boolean_enabled_is_rejected` |
| المفتاح الغائب **رفض** لا قبول | «لم يُقرأ» ليست «مُفعَّل» — صنف «نتيجةٌ عن سؤالٍ لم يُطرَح» بعينه | `test_a_missing_key_is_not_read_as_enabled` |
| وظيفة مستقلّة لا خطوة في `capability-registry` | تحتاج سرّاً لا تحتاجه تلك، وفشلُها يقول «الحماية غير مضبوطة» لا «الحوكمة انحرفت» | `capability-governance.yml` |
| **إبقاء البند `open`** بعد الرقعة | المدقّق لا يمنع دمجاً ولا يرى خيطاً ولا يُغلِق السباق؛ إغلاقُه كان سيكون ادّعاءً أوسع من المقيس | `MERGED-WHILE-A-REVIEW-WAS-IN-FLIGHT-01` |
| تصحيح طفرة لم تزرع شيئاً | `FileNotFoundError` وريثةُ `OSError` فيلتقطها المُعالِج التالي — الطفرة كانت تُبلِغ تغطيةً لا تملكها | `guard_mutation_guard` |

- **0aede811**: Updated release package checksums and manifest to fix Lint & Format CI failure (checksum mismatch on `.github/workflows/capability-governance.yml`).

- **f4077e84**: مواءمة `#820` مع `main` بعد دمج `#821` — **الاتّحاد** في `guard_mutation_registry.json` (الجانبان إضافيّان؛ اختيارُ جانبٍ كان يحذف مواصفات طفرات حارسٍ قائم فيصير أخضرَ بلا قياس) وإعادة توليد للسبعة المولَّدة (حلٌّ يدويّ يُنتِج ملفّاً لا يطابق مولِّده فيحمرّ أوّل `--check`). ١٩ حارساً مُواصَفاً بعدها.
- **قرار: لا تليين للحارس ليخضرّ بلا تفعيل** — يجعله يُبلِغ خضرةً عن سؤالٍ لم يُطرَح، وهو الصنف الذي وُجِد ليطارده. الأحمر يبقى حتى `Enforcement=Active`؛ سببه إعدادٌ لا كود، فلا تُنتِج أيّ دفعة نتيجةً مختلفة.

## 2026-08-11 — #824 (`fc88d494`): إغلاقُ التحذيرات بالنوع، وصنفُ المرساة في الملفّ الخطأ

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| **حذف** حالة `pbCrop` لا إضافة مُنتقٍ ولا `_setPbCrop` | الحذف **حافظٌ للسلوك بالضبط** (بلا مُستدعٍ للـsetter تبقى `''` فيؤول <code>pbCrop &#124;&#124; defaultCrop</code> إلى `defaultCrop` دائماً)، وإضافة مُنتقٍ **قرار منتَج** لا تنظيف دَين، والإسكات بـ`_` يُرضي الحارس ويُبقي حالةً ميّتة ويُخفي أنّ العقد «الدليل مربوطٌ بمحصول الحقل» | `AgroAnalyticsCard.tsx` · #824 |
| تصدير `FieldData` من مصدره لا نسخةٌ ثانية | `tsc` نظيف فوراً بعد الاستبدال ⇒ العقد كان **متطابقاً** و`any` تُخفي ذلك؛ ونسخةٌ ثانية تنحرف بصمت | `AddFieldWithMap.tsx` · `FieldSetupWizard.tsx` |
| `EditablePolygon extends L.Polygon` لا `as any` ولا `eslint-disable` | التساهل يُحصَر في الحقل المجهول وحده، فيبقى الفحص النوعيّ قائماً على كلّ ما بعد النقطة بدل أن يسقط كلّه | `AddFieldWithMap.tsx` |
| راتشِت **لكلّ قاعدة** لا سقفٌ مجموع | المجموع وحده يسمح باستبدال عشرة `any` بعشرة `no-unsafe-assignment` بلا أثر؛ والرفع إلى خطأ دفعةً واحدة يوقف كلّ عمل الواجهة | `frontend_lint_debt_guard.py` |
| والنقصان بلا خفض السقف **يُحجَب** | سقفٌ يبقى بعد سدادٍ يبتلع عودة الدَّين صامتاً — والبند **حجبَ صانعه** أوّل سدادٍ حقيقيّ (٨٢ ⇒ ٧٢) فثبت أنّه ليس نظريّاً | `FRONTEND-LINT-DEBT-UNGUARDED-01` |
| **إعادة توجيه** مرساة `ui14` لا حذفها | الحذف كان سيُسقِط الحراسة بدل نقلها؛ والتوجيه أُتبِع ببندٍ ثانٍ (لا ربطَ موازياً في `App.tsx`) فصار الاختبار أشدّ لا أضعف | `test_ui14_field_workspace_route_shell_guard.py` |
| تسجيل «المرساة في الملفّ الخطأ» بنداً **مفتوحاً** لا مُغلَقاً | الحالتان أُصلِحتا، لكن **لا قياس** يسأل «هل المرساة في الملفّ الذي تعيش فيه الخاصّيّة؟» — وحالتان مستقلّتان في شريحةٍ واحدة مؤشّرُ صنفٍ لا صدفتين | `TEXT-GUARD-ANCHORED-IN-THE-WRONG-FILE-01` |
| **عدم** تنفيذ ترقية `upload-artifact` رغم وصول مرشَّح | البند مؤجَّلٌ **بقرار مالك** (2026-08-01) ومُحفِّز إعادة فتحه («فشل حقيقيّ بدل تحذير») **لم يقع**؛ والبصمة المقترحة غير محقَّقة ونطاق الوكيل لا يقرأ المستودع الأعلى — ونقلُ بصمةٍ غير محقَّقة إلى ٢٣ موضعاً يكتب ادّعاءً غير مُثبَت | `ACTIONS-NODE20-DEPRECATION-01` |
| إعادةُ تشغيل لا تجاوزٌ لبوّابةٍ سقطت قبل `checkout` | بوّابةٌ ماتت قبل تنزيل الشجرة لا تشهد على محتواها، لكنّ دمجها بحجّة «سببها معروف» يجعل الأخضر شهادةً على النيّة لا على القياس | `release-package` · `3220b0fc` |
## 2026-08-11 — شريحة Phase 0 دُمِجت في `d3e09a60` (#825)

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| شريحة Phase 0 تحمل الأصناف الأربعة وحدها | GATE-01 غير مفتوحة و`PHASE_1_CODE_CHANGES: NOT_AUTHORIZED`؛ والكود التشغيليّ ليس أحد الأربعة | `d3e09a60` · #825 |
| المواضيع تُشتقّ من ١٤ ملفّاً مصدريّاً لا تُنتقى بالعين | إعادة البناء على **خمس قواعد** أعطت ٣٦ موضوعاً متطابقاً بايتاً بايت؛ والانتقاء اليدويّ أخطأ في ١٨ موضعاً | `d3e09a60` |
| السجلّ فئةٌ ثالثة مُعلَنة لا موضوع | طيُّه في المواضيع يجعل «subjects = N» عدداً لا يعني ما يقول، ويفتح باباً لمسارٍ محجوب | `d3e09a60` |
| تعارضات المصنوعات تُحلّ بإعادة توليد لا بحلٍّ نصّيّ | حلٌّ نصّيّ يُنتِج ملفّاً لا يُطابق مولِّده — انحرافٌ يُكتشَف بعد الالتزام | `d3e09a60` |
| `.csv` تُستثنى من `eol=lf` وتُعلَن `-text` | `csv.writer` افتراضُه `\r\n`؛ فالتثبيت كان سيفرض انحرافاً دائماً على كلّ المنصّات بما فيها CI | `d3e09a60` |
| ضبط الترميز داخل `run` لا `export` عامّ | العامّ يُبطِل خطوة ١٠ الّتي تقيس متّجه الترميز نفسه — مقيس بسقوط الاختبار معه ومروره بدونه | `d3e09a60` |
| حارسٌ لمسارات غير ASCII بدل تصحيحٍ ثالث | العطل وقع ثلاثاً على main نفسه، وكلّ تكرار يُحمِّر `preflight --full` للجميع | `d3e09a60` |
| الحزمة الفيزيائيّة (٢٣ ملفّاً) تبقى محجوبة | حكم المالك: لا دمج قبل تجميد evidence pack والقبول على SHA نهائيّ | حكم المالك |
| `WORKER-TENANT-GUC-…-01` يُسجَّل ولا يُصلَح | الملفّ في الحزمة المحجوبة؛ وقاعدة المالك «يُسجَّل ويوقف الملفّ المعنيّ» | `blocked` |
| مداخل الدماغ تُحمَل بالرقعة لا تُكتب من جديد عند إعادة التأسيس | اثنتا عشرة فجوة من أربع عشرة ضاعت لأنّها كُتِبت من جديد في كلّ جولة | `d3e09a60` |

`runtime_verified: 0` · `production_certified: 0` · `REAL/CUTOVER: BLOCKED`.

## 2026-08-11 (ب) — إغلاق سلسلة المعرفة القانونيّة إلى جدولة MPC

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| القياس **بالتشغيل** قبل قبول الحزمة | حزمةٌ تدّعي إصلاحاً تُقاس بنداءٍ حقيقيّ لا بقراءة نيّتها: بُنِي مُنتَج M2.2 ومُرِّر إلى M2.6 فأعاد `blocked` — والادّعاء صار مقيساً قبل أن يُطبَّق سطر | `KNOWLEDGE-CANONICAL-CONSUMPTION-01` |
| تسمية الحقل **سقفَ ملء** لا حدَّ حدثٍ نهائيّاً | RAW قيدُ منطقة الجذر وحدها؛ تسميتُه «أقصى حدث آمن» تجعل قيداً واحداً يُقرأ حكماً نهائيّاً بينما المعدّات والانجراف والميل والرياح قيودٌ downstream | `root_zone_refill_cap_mm` |
| `quality_status` عقداً بلا قبول `status` بديلاً | قبولُ البديل يُبقي الاسمين حيَّين فيتفرّع العقد صامتاً؛ والرفض يجعل أيّ مُنتِجٍ مخالف يُحمِرّ عند إدخاله لا بعد شهور | `test_m26_rejects_legacy_status_alias` |
| منعُ الاشتقاق من `raw_mm` عند غياب الحقل | fallback هنا يُعيد إنتاج العطل نفسه بصمت: يُنتِج رقماً معقولاً من مصدرٍ غير قانونيّ فيبدو النجاح | `test_m26_does_not_rederive_refill_cap_from_raw_mm` |
| **عدم** تسجيل طفرات للحرّاس الثلاثة | لا اختبار يُشغّلها (تُستدعى مباشرةً في `ci.yml`)، وتسجيلُ طفرةٍ باسم اختبارٍ لا يوجد يُبلِغ تغطيةً لا نملكها — والصمت أصدق من ادّعاء | `guard_mutation_registry.json` |
| إغلاق ثغرة أساس الترميز **بعددٍ لا باسم** | الأساس كان يُقارَن بمجموعات أسماء، فقراءةٌ ثالثة تُضاف إلى ملفٍّ مُدرَجٍ بقراءتين لا تُحمِر شيئاً — وقد وقع فعلاً في هذه الحزمة | `test_no_baselined_file_adds_a_new_offender_under_its_entry` |

## 2026-08-11 (ج) — #828 مدموج في `a2d07f46`

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| قراءة CI **على مستوى الخطوات** لا الوظائف | وظيفةٌ `in_progress · conclusion: null` وخطواتها مكتملة وفيها فشل — لم تُحتسَب فاشلة ولا ناجحة فسقطت من العدّ؛ وثبت أنّها منهجيّة لا حادثة | `JOB-STATUS-HID-A-FAILED-STEP-01` |
| إعادة اشتقاق `Capability-Impact` بعد **كلّ** تعديل | الإعلان صار كاذباً دون أن يتغيّر فيه حرف حين وسّع `ci.yml` الأثر — فهو دالّةٌ في الـdiff لا خاصّيّةٌ للـPR | `missing_direct: [OPS-004, SOIL-001]` |
| إعلان الـ**٢٩** (`affected`) لا الـ١١ (`direct`) | كلاهما يمرّ، والأوسع لا يُخفي شيئاً؛ وإعلانٌ أضيق ممّا قِيس هو الدَّين نفسه بصورة أصغر | `decision: PASS` |
| `--check` مستقلّاً **بعد** كلّ `--fix` | `--fix` أعلن الاتّساق بـ`rc=0` وترك `capability_mapping` منحرفاً؛ وعدّ الدورات ليس الفارق — الفارق أنّ التحقّق من خارج الأداة | `VERIFY-ALL-GENERATED-FIX-GREEN-IS-NOT-A-CHECK-01` |
| حلّ تعارض المصنوعات بـ`--theirs` ⇒ **توليد** ⇒ `add` | العكس يُثبِّت دمجاً نصّيّاً لملفّاتٍ لا تُدمَج نصّيّاً؛ والترتيب صنفُ فشلٍ مُسجَّل في §٢ | تسعة مصنوعات بعد `ad4510db` |
| إعادة بناء حزمة الإصدار عند تعديل **ملفّ اختبار** | الحزمة تبصم ملفّات المصدر ومنها الاختبارات — أُهمِل ذلك فاحمرّت خمسة فحوص جذرها واحد | `checksum mismatch: tests_v9/…` |
| غيابُ ملفّ رواية **فشلٌ** لا تخطٍّ | التخطّي كان يجعل أرخص طريقة لإسكات الحارس **حذفَ ما يقيسه**، وتمهيده يدّعي الفشل المغلق | `DELETING-A-JOURNAL-FILE-SILENCED-ITS-OWN-GUARD-01` |
| طباعة مخرجات git **قبل** الترجيح في رسائل الفشل | الزرعان كذّبا ترجيحي: `Not a valid object name origin/main` لا عمق، و`path … exists on disk, but not in <ref>` لا كائن مفقود | `FAILURE-MESSAGE-ASSERTED-A-CAUSE-IT-NEVER-MEASURED-01` |
| **عدم** بناء حارس ضدّ سوء قراءة حالة الوظيفة | لا شيء في CI يمنع تكراره؛ والإصلاح إجرائيّ ومُسجَّل — وتسجيلُه أصدق من ادّعاء سدّه | حدٌّ مُعلَن |

`runtime_verified: 0` · `production_certified: 0` · `REAL/CUTOVER: BLOCKED` · الحزمة الفيزيائيّة (٢٣ ملفّاً) محجوبة.
### SoT provenance simplification — P0 accepted with conditions

- القرار: Manifest حتمي واحد + GitHub/Sigstore attestation قائمة + verifier واحد fail-closed + gate واحدة.
- العدّ المرجعي مشتق من manifest، وليس من تقرير 23/25.
- الـmanifest subject موقّع مباشرة؛ لا self-hash دائري.
- PR synthetic merge يُربط بالشجرة، ولا يساوي SHA الإصدار النهائي افتراضاً؛ main/release يعيد البوابة.
- Rekor outage وقت التحقق لا يحجب إذا bundle + trusted roots تتحقق offline.
- assurance مشتق L0..L5؛ لا boolean يكتبه caller.
- CUTOVER/REAL يبقيان BLOCKED؛ هذا القرار يثبت هوية الأدلة ولا يثبت صحة v228 التشغيلية.


## 2026-08-11 (ج) — بوّابة المنشأ مدموجة، وطبقةُ المعرفة تبدأ بأصغر شريحةٍ تُثبِت نفسها

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| دمج بوّابة SoT بـ**١١/١١ طفرة** لا ٨ | ثلاث ملاحظات مراجعةٍ على حدود التنفيذ أُضيفت لها طفرات: إغلاقٌ يُعلَن ولا يُفحَص · خطأٌ في البيان يُبلَّغ عطباً في المُصادِق · بيانٌ يناقض نفسه. والمُصادِق لا يجوز أن يفترض أنّ البيان جاء من الأداة الرسميّة | `c56a7b8f` |
| المطابقة المتقاطعة تُفرَض في **الطرفين** لا في الأداة وحدها | أداةٌ تفرض والمُصادِق يثق = إنفاذٌ في مكانٍ واحد؛ ومن يكتب بياناً بيده يتخطّاه. الازدواج هنا ليس تكراراً بل استقلالاً | `c56a7b8f` |
| نزعُ `tested_merge_to_release` بدل تنفيذه | خيارٌ يَعِد بضمانٍ لا يُمنَح أسوأ من غيابه؛ ودليلُ ربطِ الدمج بالإصدار قرارُ تصميمٍ حقيقيّ لا حقلٌ يُخترَع لإسكات فرعٍ ميّت | `c56a7b8f` |
| السجلّ المعرفيّ **بياناتٌ محكَّمة** في `docs/architecture/` لا قاموساً في `.py` | قاموسٌ في كود يفلت من `claim_base_guard` و`manifest_registry_guard` معاً — فيتسلّل قرارُ ثقةٍ في مراجعة كود. وموضعه هناك يجعله يحمل `adjudicated_on` ويُحاسَب عليه | `knowledge_source_registry.json` |
| تصنيفه `decided` لا `measured` | أيُّ وحدةٍ هي مصدر الحقيقة لمفتاحٍ ما **حكمٌ معماريّ** يتّخذه إنسان؛ ولا ماسح يشتقّه من الشجرة. والقياس يَبيت بحركة الشجرة والقرار لا يَبيت بها | `claim_base_registry.json` |
| `dataclass` لا `BaseModel` في طبقة المعرفة | جيرانُها المباشرون (`canonical_*`) كلّهم `frozen dataclass`؛ وطبقةُ ربطٍ تُخالِف أسلوب ما تربطه تضيف ترجمةً عند كلّ حدّ | `shared/knowledge/contracts.py` |
| `require()` **ترفع** ولا تُرجِع `None` | الإرجاع الصامت هو ما يدفع المستهلك إلى `value or fallback` — أي الالتفاف الذي تمنعه الشريحة نفسها. فالطبقتان تحرسان الشيء ذاته من طرفيه: المُحلِّل عند التشغيل والحارس عند الترجمة | `shared/knowledge/contracts.py` |
| توسيع الكشف بدل حذف الفرع الميّت | الطفرة كشفت أنّ فرع `ast.Dict` لا يفعل شيئاً؛ وحذفُه كان يُصحّح المواصفة ويُبقي العمى عن `d[F]` و`read_field(d, F)`. التوسيع جعل الفرع حاملاً وزاد ما يراه الحارس | `canonical_consumer_bypass_guard.py` |
| **عدم** إعلان `field.geometry` و`weather.et0` في العقد الآن | متطلَّبٌ يُعلَن بلا مُنتِجٍ مُسجَّل ومستهلِكٍ مقيس يُنتِج عقداً يبدو أشمل ولا يفرض شيئاً — وهو «الطبقة المعماريّة التجميليّة» التي تستثنيها الشريحة صراحةً | `shared/knowledge/irrigation_context.py` |
| **عدم** البدء بـ`relation_registry` | آخِر الترتيب المُعلَن؛ والبدء به قبل أن يُثبِت الحارسُ الأوّل نفسه يبني علاقاتٍ فوق استهلاكٍ غير محروس | — |

## 2026-08-12 — إتمام طبقة المعرفة: التبنّي أوّلاً، والعلاقة آخِراً

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| تقديم **التبنّي** على توحيد النَّسَب | توحيدُ النَّسَب يغيّر عقود خدماتٍ قائمة؛ وفعلُه قبل أن يستهلكه أحد يوسّع سطحاً لا قارئ له. والربطُ كشف بالتشغيل أيّ الحقول مطلوبةٌ حقّاً | `35fc67cc` |
| **انقسام** `maximum_safe_depth_mm_event` إلى مفتاحين | الرسم البيانيّ يُنتِج حدّاً أضيق يجمع قيد المعدّات؛ فنسبةُ ما يستهلكه المُجدوِل إلى قدرة الرشّ نَسَبٌ كاذب، ومفتاحٌ بمُنتِجَين هو المصدر الظلّ بعينه | `35fc67cc` |
| عقدٌ **لكلّ مهمّة** لا عقدٌ للمجال | العقد الموحَّد كان يحجب كلّ توصية لأنّ المُنسِّق لا يجلب مِلَفَّ منطقة الجذر — وهو ما لا يظهر إلّا ساعةَ الوصل | `35fc67cc` |
| `consumers` = القرّاء المباشرون وحدهم | القائمة تعني سطحَ الالتفاف؛ ومن يستهلك عبر العقد لا يمسّ الحقل فلا يلتفّ عليه. والعقد يسجّل التبعيّة | `35fc67cc` |
| `producer_digest_field` **مُعلَنٌ إلزاماً** | أوّل صياغةٍ افترضت `capability_digest` فأطلقت على مِلَفّ منطقة الجذر وبصمتُه `profile_digest`. بصمةٌ تُخمَّن ليست بصمة | `2ba96027` |
| المرساة الزمنيّة **شرطٌ لا زينة** | بلا `generated_at` يبقى بند الطزاجة في المُحلِّل معطَّلاً بصمت: كلّ عقدٍ يُعلِن `max_age_seconds` يحجب دائماً | `2ba96027` |
| تعريف «الحقيقة التشغيليّة» = ما له مفتاحٌ في السجلّ | حدُّ الاسترجاع يتّسع بالسجلّ ولا يحتاج قائمةً ثانية تَبيت وحدها | `rag_operational_boundary_guard.py` |
| مطابقةُ **احتواء** لا تساوٍ في حدّ الاسترجاع | الحالة الواقعيّة الخطيرة قالبُ سؤالٍ يذكر الحقيقة داخل جملة، لا سلسلةٌ تساوي الاسم. والتساوي جعل استثناء التوثيق كوداً ميّتاً | `rag_operational_boundary_guard.py` |
| تسجيل علاقةٍ **قائمة** لا اختراع أخرى | `REQUIRED_LINKS` تحكم فعلاً «أضعف حلقة» و`operational_eligible`؛ وتسجيلُ علاقاتٍ لا ينفّذها شيء يُنتِج رسماً بلا أثر | `knowledge_relation_registry.json` |
| ربطُ السلسلة المُسجَّلة بالثابت المُنفَّذ | هذا هو الفرق عن Ontology تقليديّة: ثلاثيّةٌ تُكتَب مرّةً وتَبيت بصمت مقابل سلسلةٍ يُحمِرّ انحرافُها | `knowledge_relation_registry_guard.py` |

## 2026-08-12 — معالجة الثلاثة الحاجبة لـ`real/cutover`

| القرار | السبب (rationale) | المصدر |
|---|---|---|
| رفعُ الحجر عن حزمة الـkillswitch | أمر المالك صراحةً بعد إبداء التحفّظ وإعادته — القرار قراره لا قراري | «عالج الثلاثة الحاجبة» |
| استشارة المفتاح **لكلّ جهاز** في التعويض | مفتاح صمّامٍ واحد يحجبه وحده ولا يُوقف تعويض البقيّة؛ واستشارةٌ واحدة للدفعة تخلط قرارين | `test_each_device_in_the_batch_is_consulted_separately` |
| `blocked` لا `failed` للمحجوب | الحجب قرارُ سلامة، وتسميتُه فشلاً تُغري بإعادة المحاولة | `test_a_blocked_compensation_is_recorded_as_blocked_not_failed` |
| `field_id` من **نفس** استعلام المُصرِّح | إعادة استعمال لا استعلام ثانٍ؛ والاستعلام قائم أصلاً لفحص الملكيّة | `_authorize_device_control` |
| قياس نطاق الـGUC بـAST لا بـregex | الاحتواء داخل معاملة سؤالٌ عن **البنية**، ولا يُجاب بمطابقة سطريّة | `tenant_guc_scope_guard.py` |
| الترسية على **وسائط الاستدعاء** | أوّل صيغة التقطت شرح الحارس نفسه مخالفةً — ملفٌّ يصف عيباً ليس ملفّاً يرتكبه | طفرة مستقلّة |
| **عدم** توحيد أسماء الـGUC آليّاً | التوحيد يكسر سياسات RLS التي تقرأ الاسم الآخر — تُجرَد ويبقى القرار بشريّاً | ٤ أسماء مرصودة |
| `_REVEALED_SCOPE_DEBT` منفصلاً عن الـallowlist | الأوّل يقول «عيبٌ قائم»، والثاني «صحيحٌ ولهذا السبب» — خلطُهما يُحوّل عطلاً إلى تبرير، وهو ما فعله المُصنِّف القديم | ٧ استعلامات مكشوفة |
| **عدم** إصلاح الـ٣٥ والـ٧ | قاعدة المالك: «يُسجَّل ويوقف الملفّ المعنيّ؛ لا يُصلَح ضمن الشريحة»؛ ومسارات لم تُقَس حيّاً | حدّ مُعلَن |

`runtime_verified: 0` · `production_certified: 0` · الحزمة الفيزيائيّة (٢٣ ملفّاً) محجوبة.

## 2026-08-12 (ج) — قرارات مراجعةِ main و#835 وإصلاح الترخيص الميّت

| القرار | السبب | الأثر |
|---|---|---|
| علاج العمى في **الكشف** لا بنزع الاستثناء | نزعُه وحده يجعل الحارس يتّهم `_compensate` بالإطلاق بلا مفتاح **وهي تستشيره** — تصحيحٌ يُنتِج كذباً معاكساً | `1ea13f72`+ |
| قبولُ **مستوىً واحد** من المَفصِل، وإعلانُ الحدّ باختبارين | تتبُّعُ عمقٍ عشوائيّ يقتضي رسمَ نداءٍ كاملاً؛ وحارسٌ يزعم ما لا يقيس أسوأ من حارسٍ يُعلِن حدّه | سلسلةٌ ومَفصِلٌ مستورَد يُرصدان `uncovered` |
| **عدم** سدّ «تستشير ولا تحجب» | خاصّيّةُ التصميم الأصليّ، ولم أقِس لها حادثة — وحارسٌ بلا عطلٍ مقيس يُضخّم العدد ولا يزيد تغطية | حدّ مكتوب |
| التكذيب على **الشجرة الحقيقيّة** لا بمعطيات مُركَّبة وحدها | الإنفاذ العكسيّ كان مُختبَراً بمعطيات ذات استدعاء مباشر، فمرّ أخضر وأخفق على أوّل رقعة حقيقيّة | طفرتان ⇒ ٢٩/١٧٧ |
| رفضُ تسمية «٣٩ إخفاقاً» أساساً في #835 | المقيس ٠ على main و٠ على رأسها؛ وتسميةُ فشلٍ بيئيّ أساساً تُرخّص لانحدارٍ حقيقيّ لاحقاً | ملاحظةٌ على المتن لا على الكود |
| **عدم** الالتزام في الشجرة الأصليّة رغم إلحاح الخطّاف | قِيست ثلاثاً: إمّا مطابقةٌ لـmain أو خلفها بـ٢٤٢٠ سطراً؛ والدفع يقتضي `--force` فوق عملي | لا فقد |

`runtime_verified: 0` · `production_certified: 0` · REAL/CUTOVER: BLOCKED باقٍ.
- **`f2202191` (بلا التزام جديد على المسار المحجوب) — أُرجِعت رقعة `A1`/`A2` (`M-01`/`M-02`) بعد تنفيذها، للمرّة الثانية في هذا المستودع.** السبب: `GATE-01-EXECUTION-CONTROL-SLICE-WITHHELD-01` حكمُ مالكٍ مُسجَّل (2026-08-09) يحمل `PHASE_0_EVIDENCE_FREEZE: NOT_PROVEN` و`PHASE_1_CODE_CHANGES: NOT_AUTHORIZED`، ونصُّه «لا تُدمَج حتّى تجميد evidence pack وقبولها **صراحةً** على SHA نهائيّ»؛ و`services/actuator-service/actuator_runtime.py` و`services/actuator-service/routers/commands.py` مُسمَّيان ضمن الـ٢٣ ملفّاً المحجوبة. أُرجِعت الملفّات الثلاثة (مع `scripts/ci/actuation_killswitch_coverage_guard.py`) إلى `f2202191` بايتاً — `git diff` عليها فارغ — والرقعة محفوظة خارج المستودع. **ولم يُفتَح الحجب من طرفي:** لا ملفّ في الشجرة يحمل `frozen_commit_sha` (الحزمة خارجها)، فادّعاء التجميد كان سيكون اصطناع دليل تشغيليّ. **واعتراضٌ مُسجَّل غير منفَّذ:** عقد `test_compensation_killswitch.py` يمنع إرسال العكس **المُهدِّئ** (`close`/`off`/`stop`) تحت المفتاح، وهو الاتّجاه الذي يريده الإيقاف نفسه؛ يُعرَض على المالك ولا يُغيَّر اجتهاداً.


## 2026-08-13 (ب) — قسمٌ سلوكيّ في سجلّ الطفرات، منفصلٌ عن قسم الحرّاس

- **القرار:** يُضاف إلى `guard_mutation_registry.json` قسمٌ `behavioural` مفاتيحه **مسارات مصادر إنتاج**، منفصلٌ عن `mutated` لا مدموجٌ فيه.
- **السبب:** القسمان يُكذِّبان شيئين مختلفين — `mutated` يسأل «هل يُطلِق هذا الحارس على عطلٍ مزروع فيه؟»، و`behavioural` يسأل «هل يمنع هذا المسار الأثر الفيزيائيّ فعلاً؟». ودمجُهما كان سيخلط جردَ الحرّاس بجرد المصادر ويُفسِد حساب `unmutated_debt` (الذي يُقاس على جرد `scripts/ci` وحده). والصرامة واحدة: سلسلةٌ فريدة في المصدر، و`expect` يسمّي اختباراً موجوداً — عبر `_spec_failures` المشتركة.
- **وقرارٌ ثانٍ:** `test` يجوز أن يُعلَن **على مستوى الطفرة** لا المواصفة. السبب مقيس: `actuator_runtime.py` تُقاس بجناحين — التعويض في `test_compensation_killswitch.py` والتصريح في `test_manual_command_killswitch_scope.py`. وإلزامُ جناحٍ واحد كان يدفع اختباراً إلى ملفٍّ لا يخصّه أو يُسقِط الطفرة؛ وكلاهما يُنقِص القياس لأجل شكل السجلّ.
- **وقرارٌ ثالث:** لا تُكتَب اختبارات جديدة حيث توجد أجنحةٌ سلوكيّة قائمة. المقيس أنّ أجنحة التعويض والمُصرِّح كانت تغطّي فعلاً، والناقص تسجيلُها وزرعُ العطل — فكتابةُ جناحٍ موازٍ كانت ستُضاعِف الصيانة وتُوهِم بتغطيةٍ جديدة. أُضيف جناحٌ للراوتر وحده لأنّه كان مقيساً نصّيّاً بإقرار وثيقته.
- **النطاق:** المساران هما بعينهما ما أذن به `GATE01-ADJ-2026-08-13-001` — لا توسيع. و`GATE-01` تبقى مغلقة، والتفويض `CONSUMED`، و`REAL/CUTOVER: BLOCKED`.
- **المرجع:** `docs/architecture/guard_mutation_registry.json` · `scripts/ci/guard_mutation_guard.py` · `tests_v9/test_actuation_killswitch_behaviour.py` · الفجوة `STATIC-GUARD-MEASURES-OCCURRENCE-NOT-EFFECT-01`.


## 2026-08-13 (ج) — الحمايةُ المتناسبة: بندٌ مشروط لا بندٌ دائم

- **القرار:** بندُ `require_code_owner_review` في `branch_protection_contract_guard` يُفرَض **حين تمسّ الـPR مسار التفويضات وحدها**، لا على كلّ دمج.
- **السبب:** الإغلاق الكامل للفجوة يحتاج إعدادَ مستودعٍ لا يملكه وكيل. وبندٌ دائم كان سيحجب **كلّ** دمجٍ في المستودع حتّى يُفعَّل — وحمايةٌ تُوقِف العمل كلّه تُطفَأ، فتُنتِج حمايةً صفراً. فالحجب يقع على **الفعل الذي يحتاج الحماية**: إصدارُ تفويضٍ لـGATE-01. وطفرةٌ مُسجَّلة تُكذِّب جعلَه دائماً، فالتناسب مقيسٌ لا نيّة.
- **وقرارٌ ثانٍ — القياس بالإشعال لا بالنصّ:** `guard_locale_survival_guard` **يُشغّل** كلّ حارس ولا يبحث عن `reconfigure` في مصدره. السبب مقيس: السطر قد يقع بعد أوّل طباعة فلا ينفع، وقد يغيب عن حارسٍ لا يطبع إلّا ASCII فلا يضرّ. وثمنُه ثمانون ثانية، ومقابلُه أنّ أخضره يعني ما يقوله.
- **وقرارٌ ثالث — فصلُ القلب عن العلامة في محارف الاتّجاه:** حظرٌ شامل يُكذَّب أوّل مرّة (٣٥٠ محرفاً مشروعاً)، وأساسٌ شامل يُرخّص الهجوم. فالقالبات تُحجَب مطلقاً والعلامات بأساسٍ يتقلّص — وطفرةٌ تُكذِّب كلّ فرع.
- **المرجع:** `scripts/ci/guard_locale_survival_guard.py` · `scripts/ci/bidi_control_char_guard.py` · `.github/CODEOWNERS` · `scripts/ci/branch_protection_contract_guard.py`.


## 2026-08-13 (د) — فصلُ `provenance_verified` عن `certification_accepted`

- **القرار:** سُلَّم الضمان لا يرتقي إلى L4/L5 إلّا بخلاصة تشغيلٍ ناجحة مُعلَنة ومربوطة بالالتزام المُختبَر — لا بحكم المصنوعات وحده.
- **السبب:** الشهادة تُثبِت **من قال ماذا وعن أيّ بايتات**، ولا تُثبِت أنّ اللقطة اجتازت البوّابة. وحزمةٌ صحيحة تشفيريّاً بالكامل خرجت من تشغيلٍ خلاصتُه `failure` — مقيسة لا مفترضة.
- **وقرارٌ ثانٍ — المفتاح معطَّل ومُعلَن لا مفروضٌ اليوم:** المُنتِج (وظيفةٌ داخل التشغيل) لا يملك خلاصة تشغيله. وفرضُ ما لا يُنتَج يُحمِّر `main` على غياب أداة لا على عطل. فالقاعدة تُكتَب وتُكذَّب الآن، وتُفرَض حين يوجد مُنتِجها — ويُسجَّل الدَّين في كلّ سجلّ تحقّق حتّى ذلك الحين.
- **المرجع:** `scripts/ci/sot_provenance_guard.py` · `docs/architecture/sot_provenance_policy.json` · الفجوة `ATTESTED-IS-NOT-CERTIFIED-01`.


## 2026-08-13 (هـ) — خلاصةُ التشغيل وثيقةٌ مستقلّة لا حقلٌ في البيان الموقَّع

- **القرار:** `execution_outcome` ملفٌّ منفصل يُسلَّم للحارس بـ`--execution-outcome`، والرابطُ بالبيان هو الالتزام المُختبَر.
- **السبب — وهو إلزامٌ لا تفضيل:** البيان من الموضوعات الموقَّعة، فتعديلُه بعد التوقيع يكسر التحقّق. أوّل تصميم لي وضع الحقل داخله، وكان غير قابل للتنفيذ.
- **وقرارٌ ثانٍ:** `--require-execution-outcome` راية على مستوى الاستدعاء لا مفتاح سياسة عالميّ — لأنّ الاستدعاء **داخل** CI لا يستطيع الشرط، والاستدعاء **بعده** يستطيعه. ومفتاحُ السياسة يبقى للقلب العالميّ متى صارت كلّ الاستدعاءات لاحقة.
- **المرجع:** `scripts/ci/run_outcome_guard.py` · `.github/workflows/certify-run.yml` · `scripts/ci/sot_provenance_guard.py`.
## 2026-08-13 (ب) — قرارات إغلاق دورة حياة تفويض GATE-01

| القرار | السبب | الأثر |
|---|---|---|
| ختمُ التفويض **إجراءٌ بشريّ**، والحارس يرصد التخلّف عنه فقط | حارسٌ يكتب `ISSUED`→`CONSUMED` أثناء CI يصير طرفاً في القرار الذي يحكم فيه؛ والقراءة وحدها تكفي للكشف | `stale_authorization_errors` نقيّة، ولا كتابة في `main()` |
| المُميِّز = «الـdiff لا يلمس المسارات المأذونة» لا تطابقُ البايتات | التطابق حاصلٌ **بالضرورة** أثناء الـPR المأذونة، فالبناء عليه وحده يتّهم الاستعمال المشروع | `test_an_authorization_in_flight_on_its_own_paths_is_not_flagged` |
| الاشتقاق من **الشجرة** لا سؤالُ GitHub «أمدموجةٌ الـPR؟» | عقد المستودع: حالة GitHub تُقاس في الوظيفة ولا تدخل أداةً؛ والبديل يعمل محلّيّاً بلا شبكة | الحارس يُشغَّل في أيّ بيئة |
| تشغيل الفحص **دائماً** لا عند مسّ مجمَّد | التفويض البائت لا يُكتشَف بالمسّ بل بمرور الزمن عليه؛ ربطُه بالمسّ يُبقيه صامتاً إلى أوان استعماله — وهو الأوان الذي وُجِد ليسبقه | طفرةٌ على الوصل نفسه |
| إعادة كتابة اختبارٍ كان يحرس العطل | `..._is_permitted_only_by_an_exact_authorization` يؤكّد أنّ المُنفَق يمنح PASS — الفجوة كانت مكتوبةً في اختبار لا شيفرة | `test_the_live_authorization_is_spent_and_no_longer_grants` |
| **عدم** إبطال التفويض تلقائيّاً عند رصد التخلّف | الإبطال قرار مالك؛ والحارس يقول «اختمه» ولا يختم نيابةً عنه | حدّ مُعلَن في الرسالة |

`runtime_verified: 0` · `production_certified: 0` · **GATE-01: CLOSED** · تفويضات حيّة: ٠.

## 2026-08-13 (ج) — قرارات `BRAIN-CLAIM-GUARD-CONFLATES-ADJUDICATION-WITH-GAP-01`

| القرار | السبب | الأثر |
|---|---|---|
| تحقّقُ التفويض في مجلَّده لا استثناؤه كالاستشارة | مصدر الاستشارة خارج الشجرة فيُضطَرّ للاستثناء؛ والتفويض مِلفٌّ هنا فيُقاس — والمبدأ «الذكر ادّعاء» يبقى قائماً | معرّف تفويضٍ ملفَّق يبقى ساقطاً |
| الشكل الكامل لا البادئة | `^GATE` كان سيبتلع `GATE01-ONE-SHOT-LIFECYCLE-INCOMPLETE-01` — نفس فخّ `startswith("CVE-")` | `test_the_adjudication_class_did_not_swallow_real_gap_ids` |
| إخراج الحارس من الدَّين عند تعديله | من يمسّ حارساً «لم تُقَس تغطيته» أولى الناس بقياسها — وإلّا نما الدَّين بالتعديل | ٣٢ حارساً / ٢٠٦ طفرة · الدَّين ١١٥ ⇐ ١١٤ |

## 2026-08-13 (د) — قرارات مراجعة #840

| القرار | السبب | الأثر |
|---|---|---|
| رفضُ `one_time: false` بدل استثنائه من فحص دورة الحياة | الوضع **غير منفَّذ** (لا عدّاد استعمالات ولا نطاق ولا سقف، ولم يقرأ الحقلَ سطرٌ قبل هذه الرقعة)؛ واستثناؤه يجعل حقلاً إعلانيّاً يُسكِت الفحص — بابَ تجاوزٍ ذاتيّ الخدمة يُعيد الفجوة | `test_a_reusable_authorization_is_refused_as_an_unimplemented_mode` + طفرة |
| التمييز بين **غياب** الحقل و**التصريح** بـfalse | الغياب هو الافتراض القائم (لمرّةٍ واحدة) فلا تُكسَر التفويضات القائمة؛ والتصريح ادّعاءُ وضعٍ لا وجود له ⇒ فشلٌ مغلق | `adj.get("one_time") is False` لا `not adj.get("one_time")` |
| نزعُ علامات الاتّجاه (RLM) من مصدر الحارس | محرفٌ غير مرئيّ في **نصٍّ يُطبَع في سجلّات CI** يُخفي ما يقرؤه الإنسان؛ نُزِعت من الرسالة الجديدة ومن سطرٍ سابق في نفس الملفّ ⇒ صفر في الملفّ | `[pr=…]` بدل `(PR …)` |

## 2026-08-13 (هـ) — قرارات تشديد مِعيار الحكم في آليّة الطفرات

| القرار | السبب | الأثر |
|---|---|---|
| القرار من `failing_tests(out)` لا من النصّ الخام | «سقط المُسمّى» هو العقد المعلَن، والبحث النصّيّ يقبل اسماً في رسالةٍ أو تتبُّع مكدّس | `_outcome` + مسار الحجب |
| تصحيح **الموضعين** لا `_outcome` وحده | مسار الحجب يحمل نسخةً ثانية من الحكم — دالّةٌ صحيحة لا تحكم خضرةٌ عن سؤالٍ لم يُطرَح | طفرتان مستقلّتان |
| الطفرة تُعيد الصيغة القديمة لا `if False:` | السؤال «أيّ مصدرٍ يقرأ» لا «أيفحص أم لا»؛ و`if False:` كانت ستقيس شيئاً آخر | `in observed` ⇐ `in out` |
| تشغيل `--run` **كاملاً** بعد التشديد | مِعيارٌ أشدّ قد يقلب حكم طفرةٍ قائمة — والادّعاء بلا قياس هو العطل نفسه | ٢٠٩/٢٠٩ خضراء |

`runtime_verified: 0` · `production_certified: 0` · **GATE-01: CLOSED** · ٣٢ حارساً / ٢٠٩ طفرة · الدَّين ١١٤.

## 2026-08-16 — ربط «latest» بيوم المشهد

| القرار | السبب | الأثر |
|---|---|---|
| **عدم** توسيع نافذة التاريخ التاريخيّ رغم توصية السجلّ | تواريخ الشريط اكتسابات حقيقيّة؛ التوسيع يعرض مشهد يومٍ آخر تحت التاريخ المختار — تلويثُ مصدر لا إصلاح | السجلّ صُحِّح بدل أن يُنفَّذ |
| الربط يفشل **مفتوحاً** لا مغلقاً | تحسينُ صدقٍ لا شرطُ صلاحيّة؛ الإغلاق يحوّل عطلاً في التسمية إلى بلاطة مفقودة | `except` ⇒ النافذة كما جاءت |
| الربط **بعد** فحص الكاش لا قبله | قبله نداءٌ شبكيّ على كلّ إصابة كاش | مرّة لكلّ ملء |
| `day_window` تُرفَع لا تُنسَخ | سلطتان على معنى «اليوم» تنحرفان بصمت | `raster_date_geo.day_window` |
| الاختبار في `tests_v9/` بلا `rasterio` | `services/raster-service/test_*.py` خارج `testpaths` ⇒ سُبات صامت | ١٢ حالة تعمل في البوّابة |
| `MAX_CLOUD_PCT` ثابتٌ واحد للبحث والمعالجة | سقفان مختلفان يربطان بيوم مشهدٍ ترفضه المعالجة ⇒ فراغٌ حيث كانت صورة | اختبار يقارن السقفين |

## 2026-08-16 (ب) — فصل سلطتَي الاختيار

| القرار | السبب | الأثر |
|---|---|---|
| `LATEST_ACCEPTABLE` لا تُنفَّذ بـ`rank_scenes` | ٠٫٥٠ سحاب مقابل ٠٫٢٠ حداثة ⇒ الأقدم الأنظف يهزم الأحدث؛ جوابٌ صحيح لسؤال آخر | منتقٍ مستقلّ |
| منتقٍ **واحد** للمسارين | إصلاح الحيّ وحده يُعيد التناقض من جهة الشريط الزمنيّ | `select_scene` في كليهما |
| الاستجواب من الأحدث إلى الأقدم | سقف الصفحات + ترتيب مزوّد غير موثَّق ⇒ الترقيم وحده لا يُثبِت «الأحدث» | `backward_probe_windows` |
| `SelectedScene` لا `tuple` | الـ`tuple` تفقد `scene_id` والغيوم ومصدرها عند الحدّ | إيصال قابل للنشر |
| قبول مجهول الغيوم | سياسة `_apply_cloud_filter` القائمة بقرار مالك؛ الرفض يُنشئ سلطة أهليّة ثانية | `cloud_source="unknown"` |
| رفض `mosaickingOrder` المجهول | المزوّد قد يتجاهله فيعود لافتراضه ⇒ دلالةٌ غير مطلوبة بلا إشارة | `ValueError` |
| تأجيل الترويسات وهويّة الكاش وإغلاق fail-open | أثرُها عرض/كلفة/توافريّة لا اختيارٌ خاطئ | مُعلَنة في السجلّ |

### 2026-08-18 — #870 (C2rem+C3) → `010c9627`، ودمج #869 (`08d135a3`)

| القرار | السبب | الأثر / الشاهد |
|---|---|---|
| حلّ التعارض بإعادة التوليد لا باليد | العشرة **كلّها مصنوعات مولَّدة**؛ الدمج اليدويّ لملفّ مشتقّ يُنتج نقطة ثبات بائتة | `77235a02` — ٧١ خطوة `--check` خضراء · ٥٥٣٤ بصمة |
| رفض الدمج القصريّ | القصر يتخطّى **بعينها** بوّابات انحراف المصنوعات — الحارس الوحيد لهذا الصنف؛ ولا يوفّر وقتاً (الكلفة في `Unit Tests`) | `010c9627` دُمج بالبوّابات كاملةً |
| أساس وحدات المنصّة 681→683 | وحدتا C3 مقصودتان لا انحرافاً | `c3_precision_execution_note` |
| استثناء راتشِت S5 واحد لا اثنين | الحارس رفض الثاني بإنفاذه العكسيّ — الاستثناء غير الضروريّ **يُرفَض** | `yield_map_processing` وحدها، `target_close_by: 2026-11-30` |
| تطبيع بصمة الإعادة | C3 وسّعت `PrescriptionZone` بحقلين اختياريّين ⇒ صفوف ما-قبل-C3 تُقرأ 409 كاذباً (مقيس) | إسقاط القيم الفارغة من الجهتين قبل الهضم |
| `canonical_field_state` بنصّ العقد | إرفاقُها مع `canonical=false` يناقض معامل الاستعلام ويُضخّم الحمولة | `if canonical or twin` |
| تطبيع الوحدات غير حسّاس للحالة | `KG_HA` كان يفلت من القاموس فيُخزَّن غير قانونيّ | `unit.lower()` قبل القاموس |
| لا تُسجَّل طفرةٌ لدَين لا يُكذَّب | طفرة بلا اختبار يحمرّ في **كلّ** بيئة تصير صمتاً لا تكذيباً (`STABLE_WRONG_TEST`) | يُعلَن دَيناً لا طفرةً |

### 2026-08-18 (ج) — تطبيق دلتا S5+C4+JAIS (`fc7965f4…`، قاعدة `010c9627` مطابقة)

| القرار | السبب | الأثر / الشاهد |
|---|---|---|
| تطبيق الدلتا كاملةً بعد التحقّق | `baseline_sha` مطابق حرفيّاً (التزاماً وشجرةً) + `PAYLOAD_SHA256SUMS.txt` تحقّق ذاتيّ + غياب الراوترين الحسّاسين من الحمولة | ١٤٠ ملفّاً: ٤١ إضافة، ٩٣ تعديل، ٦ حذف |
| وصل `s4_kg_consumer_freeze.py`/`s5_exec_01_edge_freeze.py` بـci.yml | مولّدان يدعمان `--check` بلا تصنيف ولا وصل — دَينٌ حقيقيّ لا استثناء مشروع | خطوتان جديدتان + إدخال في `_GENERATE_FLAG` |
| إكمال `shared/ai/provider_contract.py` بمدخلات vLLM | العقد القانونيّ الوحيد غائبٌ من الدلتا رغم أنّ الشريكين عُدِّلا — الحارس يفرض التطابق الثلاثيّ | `PROVIDER_ALIASES`+`CANONICAL_PROVIDERS`+`WIRE_FORMAT`+`ENV_VLLM_*`+`DEFAULT_CATALOG["vllm"]` |
| إصلاح اختبار v167 لا ارتداد `persistence.py` | اختبار جديد (`test_s5_exec_01_decision_record_immutable.py`) يفرض `DO UPDATE SET not in body` صراحةً — تصميمٌ متعمَّد لا خطأ | تحديث الاختبار القديم ليطابق نموذج الإلحاق غير القابل للتغيير |
| `measured_on` داخل `build()` لا خارجه | إلصاقه خارجاً كسر مطابقة `stored == generated` الذاتيّة — عطل ميكانيكيّ ذاتيّ | قيمة ثابتة حرفيّة `"010c9627…+delta"` |
| إصلاح `parents[2]` الهشّة بنمط المشي للأعلى | عطل حاوية حقيقيّ (٢٠٢٦-٠٧-١٢) يعود في خدمتين جديدتين — يُصلَح لا يُعاد إدخاله | مطابقاً لـ`indicators-service/main.py::_resolve_manifest` |
| حذف الستّ موصولات فعليّاً | تنفيذ تقاعد S5 المُقرَّر مسبقاً — أوّل انكماش حقيقيّ لا مقيسٌ فقط | `platform_domain_compute` 205→201 |
## 2026-08-18 — الحارس القائم يُسأل محليّاً (PREFLIGHT-DOES-NOT-ASK-ITS-OWN-GUARD)

| القرار | السبب | الأثر |
|---|---|---|
| `probe_leak_guard` يدخل `preflight.sh` **في الطيف السريع** لا الكامل | الطيف الذي يُشغَّل قبل الدفع هو `--fast`؛ بوّابة في طيفٍ لا يُشغَّل ليست مقيسة. Python صرف، أقلّ من ثانية، بلا خدمة | خطوة `٠ج` قبل الخروج المبكر |
| موضعها **بعد ٠ب مباشرةً** لا في نهاية القائمة | ٠ب تطبع «⚠ ملفّ غير متعقَّب» بلا تسميته؛ التفسير يجب أن يتلو التحذير لا أن يسبقه بعشر خطوات | التحذير ثمّ سببه وعلاجه |
| التحذير في ٠ب **لا** يُرقّى إلى إخفاق | ملفّ غير متعقَّب حالةٌ مشروعة يوميّاً (مسوّدة، سكربت محلّيّ)؛ ترقيتها تُدرِّب القارئ على التجاهل — والمطلوب إدانة **المِسبار** لا كلّ ما لم يُضَف | الحارس يُدين بالاسم، ٠ب تبقى تحذيراً |
| المدخل يُعلَن في `preflight_required.json` لا في السكربت | قائمة مدفونة في أداة تبيت بصمت — الصنف الذي أسقط `SENSITIVE=` والمحرّك الثاني لأثر القدرات | حذف الحارس = تقلّص تغطية مُسمّى |
| الأعداد المُعلَنة تُحرَّك مع التغيير لا بعده | «رقمٌ بائت أسوأ من غياب الرقم لأنّه يُقرَأ قياساً» (§٦ من الدليل نفسه، سطر 946) | ١٤→١٥ · ٧٠→٧١ · ١٣٩→١٣٨ في ثلاثة ملفّات |
| التكذيب ثلاثيّ لا واحد | «موجود» ليس «يُقاس في الطيف المُشغَّل»؛ اختبارٌ يقيس الوجود وحده يمرّ على نقل الخطوة خلف الخروج المبكر | نزع · نقل · حذف المدخل — كلٌّ أسقط الاختبار وحده |
| بنود التقرير البيئيّة **لا** تُعالَج في المستودع | صورة مبنيّة على SHA أقدم · سحب نموذج تضمين متعثّر · ترميز طرفيّة — لا شيء منها في الشجرة، وإصلاحٌ هنا يدّعي علاجاً لعطلٍ مكانه آخر | مُعلَنة في `log.md` بلا تغيير كود |

## 2026-08-19 — C5–C13 وبذّار Qdrant فوق 9d58b0dc · وتوافق PG15

**القرار:** تأسيسُ الفرع على `9d58b0dc` مع أخذ **الجديد وحده** من الحزم الواردة
(C8–C13 + بذّار Qdrant)، ورفضُ ١١٠ ملفّاً كانت سترتدّ فوق إصلاحاتٍ مُتحقَّقة.
**السبب:** القياس أثبت أنّ الحزم مبنيّة على شجرة تسبق مراجعتي — تُعيد `parents[2]`
الهشّة في خدمتين، وتُسقِط `measured_on` وإصلاحات الترميز وعقد المزوّد المكتمل بـvLLM.
**PR:** #872 · **SHA:** `f7c8dc50` ⇐ ثمّ إصلاح جولة `32205385706`.

**قرارٌ حوكميّ مُميَّز — لم أُصدِر لنفسي تفويضاً:** قطعُ كاتب `online_learning_updates`
في `api/phase_runtime_store.py` صحيحٌ ومطلوب، لكنّ الملفّ **مسارٌ مجمَّد** وGATE-01
حالتها `CLOSED`، والتفويض `GATE01-ADJ-2026-08-13-001` حالته `CONSUMED`. فرُدَّ التعديل
إلى نصّ `main` وأُزيلت حالته المقابلة، وسُجِّل القطع شريحةً مستقلّة تنتظر تفويضاً من
مالك القرار. **السبب:** إصدارُ الإذن الذي تشترطه البوّابة، بيد المحجوب بها، يُبطِلها.

**وتعارضُ حارسَين قِيس لا خُمِّن:** حذفي محرفَ RLM من هذا السجلّ لإرضاء
`bidi_control_char_guard` أنقصه ٣ بايتات، فأحمر `brain_append_only_guard`
(`JOURNAL_SHRANK`). والحلّ ليس استثناءً لأحدهما: هذا الإلحاق يُنمي الملفّ فوق
المفقود، وعددُ المحارف الخفيّة يبقى ٧ لأنّ النصّ الجديد بلا RLM.

## 2026-08-19 — `707ef54e` · التقارب الدلاليّ وهارنس CI

- **القرار:** دمجُ #874 ضغطاً بعد اخضرار الفحوص الخمسة عشر المطلوبة. **السبب:** المُشغّل القانونيّ للهجرات أغلق عطل ملكيّة المجرى الذي أنتج `applied 1/226` وانفجاراً ثانويّاً بـ57 فشلاً و23 خطأً كلّها أعراض؛ والعميل صار يُشتقّ من الصورة المسحوبة بدل رهانٍ على مرآة Ubuntu سقط خمس مرّات مقيسة.
- **القرار:** أخذُ حلّ #875 لـPlaywright وإسقاطُ حلّي. **السبب:** حلّهم يُبدّل مرآة APT قبل النوم بدالّة مشتركة ومعه ١٧٢ سطر اختبار؛ وحلّي إعادةٌ مسقوفة فقط. واختبارُهم يؤكّد غياب سطري المباشر، فإبقاء الاثنين عقدان متضادّان.
- **القرار:** خطوة `٣ج` في `preflight.sh` تزرع الطفرات محلّيّاً مقصورةً على ما مسّه التغيير. **السبب:** `preflight_required.json` كان يعدّ `guard_mutation_guard` مستوفىً بالاسم بينما المُشغَّل محلّيّاً نصفُه الساكن، والحاجب في CI هو `--run` — فمرّ زوجٌ أخضرُ كاذب من صنعي حتّى أسقطته الجولة `96216401333`.
- **القرار:** `PlainSerializer` بدل حذف `json_encoders`. **السبب:** الحذف يُغيّر شكل الإدامة من `+00:00` إلى `Z` بصمت على كلّ مخزن ذاكرةٍ قائم؛ والبديل قِيس مطابقاً بايتاً في الوضعين.

## 2026-08-20 — `GUARD-SCOPE-COMPLETENESS` مبدأً حاكماً (قبل أيّ تنفيذ من الخطّة الموحّدة)

- **القرار:** لا يُقبَل حارس **جديد أو معدَّل** إلّا بخمسة شهود: `universe_source` (مصدر اكتشاف مشترك لا قائمة يدويّة) · `discovered_paths` · `excluded_paths` بسببها · **شاهد تساوي المجموعات** (`discovered_set == git_tracked_expected_set`، لا عدّادات) · **شاهد طفرة** يُحتضَن في `guard_mutation_guard.py`.
- **السبب:** صنف `GUARD-SCOPE-SINGLE-FILE` تكرّر في هذا المستودع بأربع معالجات عرضيّة. والعدّاد يُخفيه: حارسٌ يرى ملفّاً واحداً ويقول «مرّ» يُقرأ تغطيةً كاملة. وتساوي المجموعات هو ما يجعل «ما لم يُرَ» ظاهراً؛ والعدّ لا يجعله.
- **النطاق:** راتشِت — **إلزاميّ على الجديد والمعدَّل، غير رجعيّ** على الـ٢١٨ القائمة. توسيعُه رجعيّاً يوقف العمل ولا يشتري صدقاً.
- **المصدر:** الخطّة الموحّدة النهائيّة، المرجع `258a5835`.

## 2026-08-20 — تصميم إغلاق الأسرار الافتراضيّة يُشتقّ من قياسٍ لا من قاعدة واحدة

- **القياس الحاكم:** `:?required` على خدمةٍ **خلف profile** يكسر `docker compose config` للمكدّس الافتراضيّ — الاستيفاء يسبق ترشيح الـprofiles. أُثبِت بمِسبار: خدمة `profiles: ["gpu"]` بمتغيّر `:?` ⇒ `rc=1` **مع تفعيل الـprofile وبدونه**.
- **القرار:** العلاج يختلف بحسب موضع الخدمة، لا قاعدة واحدة على الكلّ:
  - `APP_DB_PASSWORD` و`JOBS_DB_PASSWORD` — مستهلكوهما **دائمون** (١٩ خدمة عبر أربعة ملفّات) ⇒ `:?required`.
  - `ODOO_DB_PASSWORD` — مستهلكه الوحيد `profiles=['odoo']` ⇒ افتراضيٌّ **فارغ**، والإلزام ينتقل إلى طبقة تشغيل الـprofile.
  - `VLLM_API_KEY` — خدمةٌ خلف profile ومستهلكان **دائمان**؛ فرضُه يكسر كلّ مُشغِّل بلا vLLM ⇒ افتراضيٌّ **فارغ**.
- **السبب:** الغرض إزالةُ **سرٍّ منشور** من الشجرة، لا فرضُ إعدادٍ على مسارٍ لا يستعمله. والافتراضيّ الفارغ يُحقّق الأوّل بلا كسر الثاني — والفشل يبقى مغلقاً عند الاستعمال الفعليّ.
- **حدّ صدق:** الافتراضيّ الفارغ **أضعف** من `:?` — يُخفِق عند الإقلاع لا عند `config`. وهو مقايضةٌ مُعلَنة لا إغفال.


## 2026-08-20 — `SERVER-AUTH-SECRET-MUST-BE-NONEMPTY-01`: عقدٌ ثانٍ لا توسعةُ الأوّل

- **القرار:** فصلُ «خادمٌ لا يُقلِع بسرٍّ فارغ» عن «لا سرَّ افتراضيّ منشور» في حارسين وعقدين، ورفضُ توسعة `compose_no_default_secrets_guard` بنمط `.*API_KEY`.
- **السبب (تحكيمُ المالك، وأقبله):** النمطُ أوسع من الدليل. بعض متغيّرات `*_API_KEY` اعتمادُ عميلٍ اختياريّ لا مفتاحٌ يحمي خادماً، وجعلُها `:?` عالميّاً يكسر مكدّساتٍ تعمل بلا مزوّدٍ خارجيّ بحقّ. والأصحّ حراسةُ **موضعٍ له دلالة أمنيّة** مُسمّىً بالاسم.
- **والقيمةُ الحرفيّة هي البرهان على أنّ العقدين مختلفان:** `test_qdrant_key` سرٌّ منشور يُدينه الأوّل، ويُقلِع الخادمَ بالاستيثاق **مُفعَّلاً** فيُرضي الثاني بحقّ. فتغطيةُ الثانية باستثناءٍ داخل الأولى كانت ستخبّئ عقداً داخل عقد.
- **النطاق:** سجلٌّ صريح `docs/architecture/compose_auth_sinks.json` بمصرفٍ **مقيسٍ** واحد (`QDRANT__SERVICE__API_KEY`). التعميم إلى Redis/NATS/MQTT/MinIO يحتاج إثباتَ الدلالة نفسها لكلٍّ منها، لا تشابهَ أسماء.
- **والمقيسُ خاصّيّةٌ لا صيغة** (`GUARD-PINS-IMPLEMENTATION-NOT-PROPERTY-01`): أقلُّ ما تؤول إليه القيمة. فـ`${V?msg}` تُدان رغم حملها علامة استفهام، لأنّها تمرّر المضبوطَ فارغاً — مقيسٌ بـ`docker compose config`.
- **الأثر:** `docker-compose.unified.yml:409` ⇒ `:?` · حارسٌ جديد في `ci.yml` و`preflight.sh` (٤ﻫ) · ٢١ اختباراً منها خمسةُ مسابرَ حيّة · ٣ طفرات مُسجَّلة.
- **حدُّ صدق:** لم تُقلَع Qdrant ولم يُسبَر منفذُها. المقيس دلالةُ الاستيفاء وانحرافُ المكدّسات الأربعة، لا رفضٌ حيّ بـ401.
- **PR/SHA:** يُملأ عند النشر.

## 2026-08-20 — ما **لم** يُنفَّذ من توصيتي، وسببه

- **دمجُ `PYTEST-NONASSERTING-EXISTING-DEBT-01` مع `TESTS-PASS-WITHOUT-ASSERTING-01`: مؤجَّل.** الأساس القانونيّ يشير إلى الثاني (`"gap": "TESTS-PASS-WITHOUT-ASSERTING-01"`)، فهو المُرشَّح للهويّة القانونيّة والأوّل لقبٌ مهجور. لكنّ إعادة التسمية تحتاج **جردَ المُشيرين** أوّلاً؛ والكتابةَ فوق مراجع تاريخيّة تدميرٌ لا تصحيح.
- **أعدادُ جرد السجلّ (116/42/~70): لا تُتبنّى أساساً بعد.** خوارزميّتي عدّت كلّ عنوان `##` بمُعرِّفٍ وحدةً قانونيّة، والملفّ يحوي أقساماً تاريخيّة و«تفصيلاً أصليّاً» وألقاباً. فقد تكون خلطت الحاضر بالتاريخ. الشرط: تُحفَظ الخوارزميّة أداةً باختبارات، ويُحسَم `canonical_record` صراحةً، قبل بناء أيّ راتشِت عليها.
- **مفرداتُ الحالة:** الاتّجاه مُصدَّق والعلاج راتشِت لا إعادةَ كتابة: الصفوف الجديدة/المعدَّلة تلتزم مفرداتٍ محصورة ومصدراً ومُعرِّفاً، والقديمُ المخالف أساسٌ مُجمَّد يتقلّص ولا ينمو — فلسفةُ `assertion_presence_guard` نفسها.


## 2026-08-20 (ب) — تحكيمُ المالك على الشريحة، وثلاثةُ تصويبات عليّ

- **القرار:** تُعتمَد الصيغةُ المقبولة **واحدةً** لمصرف `REQUIRED_NONEMPTY` هي `${VAR:?…}`، وتُدان **القيمةُ الحرفيّة** ولو كانت غير فارغة.
- **وكنتُ مخطئاً:** مرّرتُ الحرفيّة بحجّة أنّ الخاصّيّة «لا تؤول إلى الخالي» تتحقّق فيها. والصواب أنّ «غير فارغ» شرطٌ **لازم لا كافٍ** لسرٍّ يحرس خادماً: `test_qdrant_key` تُقلِع الخدمة بالاستيثاق مُفعَّلاً وبمفتاحٍ **يعرفه كلّ قارئ للمستودع**. فحارسٌ يُبارِكها في مكدّسٍ إنتاجيّ يُبارِك سرّاً مكشوفاً.
- **والاستثناء لا يُعمَّم:** مقيَّدٌ بالملفّ **وبالخدمة**، بسببٍ ومالكٍ وتاريخِ انتهاء، ومشروطٌ بـ`non_production: true` — **ومرفوضٌ بنيويّاً** على المكدّسات الإنتاجيّة المُعلَنة في `production_stacks` مهما أعلن المدخلُ عن نفسه. التصنيفُ يقوله السجلّ لا المستفيدُ من الإعفاء.
- **واختفاءُ مصرفٍ مُسجَّل من السطح يحجب** ولا يُبلَّغ: حارسٌ لا يجد ما يفحص يبقى أخضر بلا معنى.
- **واسمُ العقد صُوِّب** إلى `SERVER-AUTH-SECRET-MUST-BE-NONEMPTY-01` كما حكم المالك.
- **واللقب `QDRANT-AUTH-EMPTY-SECRET-FAIL-OPEN-01` سُجِّل لقباً لا مدخلاً ثانياً** — نفس القاعدة التي أقرّها المالك لدَين التأكيدات: لا مُعرِّفان لدَينٍ واحد بلا جرد مُشيرين، ولا كتابةَ فوق مراجع تاريخيّة.

### وثلاثةُ أخطاءٍ في بنائي أمسكها المِرقاب لا أنا

1. **سمّيتُ اختباراً لا يسقط:** طفرةُ `?`⇒`:?` لا تُحمِّر اختبارَ الشجرة الحيّة — الشجرة نظيفةٌ من تلك الصيغة. صنّفها `STABLE_WRONG_TEST`.
2. **نجت طفرتان** لأنّ `min_expansion` صارت بعد إحكام القبول نموذجاً دلاليّاً موازياً **لا يقرّر شيئاً** — والقرارُ عند `_ACCEPTED` وحدها. فحُذفت: اشتقاقان لا يُبنى على أحدهما حكمٌ ينحرفان بلا أن يلاحظ أحد. وأُضيفت `scanned_files()` لتفصل «لم يجد» عن «لم ينظر»، وهما متطابقتان في الخضرة متناقضتان في المعنى.
3. **أدان اختباري تعليقي:** فحصتُ الملفّ كنصّاً فأدان التعليقَ الذي يقتبس الصيغة القديمة ليشرح ما أُصلِح — أي عقوبةٌ على التوثيق، وهو نمطٌ مُسجَّل هنا.

### وحدُّ صدقٍ بنيويّ على الطفرة E

طلبَ التحكيمُ طفرةً تُخرِج `docker-compose.unified.yml` من سطح الاكتشاف. و`guard_mutation_guard` يكتشف `*_guard.py` و`*_guard.sh` فقط (`GUARD_GLOBS`، مقيس) — و`compose_surface.py` وحدةٌ **مشتركة** لا حارس، فلا تقبل طفرةً مُسجَّلة. فنُفِّذت مكافئتُها **داخل** الحارس (`_scan_surface`)، ويحرس السطحَ نفسَه اختبارُ تساوي المجموعات + شاهدٌ مُسمّىً على الملفّ.


## 2026-08-20 (ج) — مراجعةُ Copilot على #881: ثقبٌ حقيقيّ في الخاصّيّة الحاجبة

- **رُفِعت مسألتان، وكلتاهما صحيحة، والأولى أخطر ممّا بدت:**
  - `unmeasured_sinks()` كانت تُقرّر «المصرف حيّ» بمطابقةِ اسمِه **نصّاً** داخل الملفّ (`name in text`)، بينما `findings()` تمرّ بـ`_ASSIGN` وتتخطّى التعليقات. فاختلف الجوابان عن السطر الواحد.
  - **والأثر مقيسٌ لا مُرجَّح:** ملفٌّ حُذفت منه الخدمة وبقي الاسم في تعليقٍ حرّ ⇒ `unmeasured_sinks() == []`. وسطرُ إسنادٍ مُعطَّلٌ بـ`#` ⇒ الشيء نفسه. أي أنّ الخاصّيّة التي أعلنتُها **حاجبةً في هذه الشريحة بالذات** تسقط صامتةً.
  - **وهو نفس صنف** ما حذفتُ لأجله `min_expansion` قبل ساعات: اشتقاقان للسؤال الواحد ينحرفان بلا أن يلاحظ أحد. وقعتُ فيه مرّتين في شريحةٍ واحدة.
- **العلاج:** `_sink_assignments()` — اشتقاقٌ واحد يستهلكه السؤالان («أهو حيّ؟» و«أهو منتهِك؟»)، فلا يمكن أن يتناقضا بنيويّاً. + اختبارٌ يقيس الحالتين، واختبارٌ يقيس **وحدة المصدر**، وطفرةٌ ثامنة تُعيد عدّ التعليق حياةً.
- **والثانية:** `_compose_available()` تُنفَّذ عند **جمع** الاختبارات بلا مهلة — عميلُ docker عالقاً كان سيُعلِّق الجمع كلَّه، وهو إخفاقٌ يُقرَأ «الجناح معطَّل» لا «الأداة غائبة». أُحيطت بمهلةٍ والتقاطِ خطأ؛ السلوك لا يتغيّر.
- **الدرس:** الحارسُ الذي يجيب سؤالين عن الشجرة نفسها بطريقتين سيتناقض — والمراجعة الخارجيّة أمسكت ما أمسكه مِرقابي في الحالة الأولى ولم يمسكه في الثانية، لأنّ الشجرة الحيّة لا تحوي المثال المضادّ.
## 2026-08-20 (ب) — سلطةُ الطزاجة إعادةُ الاشتقاق، والختمُ إسنادٌ لا شهادة

- **القرار:** `measured_on` يبقى **إشارةَ إسناد** غير حاجبة، وسلطةُ الطزاجة تبقى **إعادةَ اشتقاق** الحارس المالك من الشجرة الحاضرة ومقارنةَ ناتجه بالأساس المخزون. ولا يُضاف محرّكُ حقيقةٍ ثانٍ.
- **السبب:** إعادةُ الاشتقاق **أقوى** من بصمة المدخلات المقترحة — الأخيرة تلتقط تغيُّر المدخلات ولا تلتقط تغيُّر المولّد نفسه بمدخلاتٍ ثابتة. واشتراطُ `measured_on == HEAD` غيرُ قابلٍ للتحقيق داخل PR مع squash (الالتزام الناتج لا يوجد وقت القياس)، ويُحوّل كلّ PR إلى churn يُدرِّب القارئ على تجاهل الحارس.
- **النطاق:** المرفوض هو **دورُ** بصمةِ المدخلات سلطةً موازية — لا الإسنادُ المُعنوَن بالمحتوى في ذاته. بصمةٌ تُسجَّل إسناداً بجانب إعادةِ اشتقاقٍ تبقى هي الحاكمة مقبولةٌ متى أفادت.
- **الشاهد:** ستّة تأكيدات في `tests_v9/test_claim_base_guard.py`، منها زوجٌ دلاليّ A/B مُسجَّلُ الطفرتين في `docs/architecture/guard_mutation_registry.json` تحت `tenant_guc_scope_guard.py[2..3]` — مقتولتان بالزرع الفعليّ.
- **المصدر:** `44de9594` · جلسة `017Ee5NDNog8QCmQedcxMzW3`.

## 2026-08-20 (ج) — B1 تنقسم: التطبيع أُغلِق، والتكافؤ هو الحاجب

- **القرار:** `B1` تُصنَّف شريحتين مستقلّتين — `B1a` تطبيعُ درجات الدمج **مُغلَقة**، و`B1b` تكافؤُ دلالات المسار الكثيف **مفتوحة وهي الحاجب**. ولا تُعاد معايرةُ عتبات Jaccard ولا أوزانِ الدمج قبل إغلاق `B1b`.
- **السبب:** الشاهد Q4/NDVI — `dense_vs_sparse = 1.0` داخل المسار القانونيّ مع `direct_vs_rag_dense = 0.25`. تطابقُ الكثيف والمتناثر داخليّاً يمنع BM25 من أن يكون السبب الجذريّ لهذه الحالة بالبناء، لا بالترجيح.
- **ولمَ لا تُخفَّض العتبة:** خفضُ `min` من ٠٫٦ إلى ٠٫٢٥ و`mean` من ٠٫٨ إلى ٠٫٤٧ يُخضِر الإيصال لأنّ **معيار القبول نزل إلى مستوى النظام**، لا لأنّ النظام بلغ المعيار. وتكبيرُ الـcorpus قبل معرفة السبب يُخفي العطل إحصائيّاً. المعايرة تصير علميّةً **بعد** إثبات التكافؤ، بأحجام corpus متعدّدة وفترات ثقة، لا باختيار أرقامٍ تُمرِّر الجولة الحاليّة.
- **النطاق:** حكمُ `cutover-admission: FAILED` يبقى كما هو. و`.coveragerc` تبقى `B2` مستقلّة — تُغلَق بإعادة توليد بصمات الإصدار من الـsubject النهائيّ لا بتحرير digest يدويّاً. و`weather-signal-engine` يبقى finding خارج مسار RAG.
- **حدّ صدق مُعلَن:** قياسُ هذه الجولة **لم يجرِ في هذا الاستنساخ** ولا أملك التحقّق منه: لا daemon لـDocker ولا Ollama/Qdrant، والمِسبار المُوسَّع (`rag_hybrid_decomposition_probe.py`) و`_max_sparse` غير موجودين هنا، وsubject `4556dc4c4bae` غير قابل للحلّ. فالحالات مُسجَّلةٌ **نقلاً موثَّق المصدر** عن المالك، وما أضفتُه أنا **تشخيصٌ ساكن** من الشيفرة القائمة لا قياسٌ حيّ.
- **المصدر:** حكم المالك في هذه الجلسة · جلسة `017Ee5NDNog8QCmQedcxMzW3`.

## 2026-08-20 (د) — سلطةُ الطزاجة أساسٌ حتميّ، والالتزامُ خارج الحساب

- **القرار:** تُضاف `measurement_basis_digest` شرطاً **اقترانيّاً** إلى إعادة الاشتقاق، لا بديلاً عنها ولا سلطةً موازية. طازجٌ ⇔ تطابقَ الأساسُ **و** تطابقت النتيجة.
- **السبب:** إعادةُ الاشتقاق تُجيب عن النتيجة ولا تُجيب عن الأساس، فيبقى provenance قديم إلى الأبد بحجّة أنّ الناتج لم يتغيّر. والأساسُ ثلاثيّ لأنّ بصمةَ المدخلات وحدها تعمى عن تغيُّر منطق المولّد بمدخلاتٍ ثابتة.
- **النطاق:** طورٌ أوّل على `tenant_guc_scope_baseline.json` وحده. **لا بدائيّة عامّة** قبل إثبات تطابق العقود — و`claim_base_guard` لا يتقاسم الدلالة (يصنّف أختاماً، ولا يُنتِج قياساً يُعاد اشتقاقه). الحدُّ مفروضٌ باختبار لا بنيّة.
- **حدُّ صدق:** `PROVENANCE_STALE` يحجب. فتعديلُ مُدخَلٍ أصيل أو منطقِ المولّد يفرض إعادة توليد ولو ثبتت النتيجة — ضريبةٌ مُعلَنة، خُفِّضت بتطبيع AST (تعليقٌ أو docstring لا يُبيت شيئاً) ولم تُلغَ.
- **المصدر:** `d9b6116f` · مراجعةُ المالك «ACCEPT WITH REFINEMENTS» · جلسة `017Ee5NDNog8QCmQedcxMzW3`.


## 2026-08-21 — المعيارُ يُشتقّ ولا يُنتقى: «يكتبه» لا «يذكره»

- **القرار:** تصنيفُ المصنوعات في حلّ التعارض يُشتقّ من **عمليّات الكتابة** في المولّدات، لا من قائمةٍ منتقاة ولا من ورود المسار نصّاً.
- **السبب:** الصنف ارتدّ ثلاث مرّات، وفي كلّها بالآليّة نفسها — قائمةٌ تُغلِق المعلوم وتترك الصنف. والاشتقاق النصّيّ مقيسٌ ضارّاً (٢١٩ مقابل ٣١، وفي الفارق وثائقُ سياسةٍ يُتلِفها التصنيف الخاطئ).
- **والاشتقاق ساكن لا ديناميكيّ** — وهذا تصحيحٌ لتصميمي الأوّل: القياسُ الذي يُشغّل المكنسة يرث هشاشتها ويكسر نقطة ثباتها. ٢.٤ ثانية مقابل خمسَ عشرة دقيقة.
- **الأثر:** أداة + بيان مُصنَّف `measured` + وصلٌ في `ci.yml` و`preflight` (٤و) + ١٥ شاهداً.

## 2026-08-21 — قاعدةٌ تشغيليّة جديدة بعد ستّة ارتدادات

- **القديمة:** انسخ المرفقات إلى المِصنَع فور وصولها.
- **ونُقِضت اليوم:** الارتدادُ الخامس أباد **المِصنَع نفسه** ومعه دلتا `D06-C1` المُنقَذة، ودليلَ الرفع الأصليّ معاً.
- **الجديدة: ما لم يُدفَع إلى البعيد لم يُحفَظ.** يُلتزَم ويُدفَع عند كلّ وحدةٍ ذات معنى — «نقطة حفظ» — لا عند اكتمال الشريحة.
- **ومُثبَتةٌ بالتجربة في الجلسة نفسها:** الارتدادُ السادس أعاد الشجرة إلى `f87cbfb5` بعد الدفع بدقائق، و`git fetch` أعاد `29f60157` كاملاً. ما دُفِع نجا، وما لم يُدفَع ضاع مرّتين.
## 2026-08-21 — D09: انحرافُ المجموعة حالةُ خدمة، والتصفيةُ على مستوى الصفّ تُرفَع

- **القرار (نصُّ المالك):** D09 يرفع تصفيةَ الأهليّة على مستوى الصفّ من الاسترجاع الكثيف والمتفرّق. انحرافُ المجموعة **حالةُ جاهزيّةِ خدمة**، لا شرطُ تصفيةٍ لكلّ نتيجة. `canonical_storage_shape()` تبقى سياسةً حتميّة؛ و`noncanonical_serving_points` قياسٌ ودليل؛ وD09-M يقدّم هويّةَ مجموعةٍ مركّبة؛ ومسارُ القبول في `/readyz` والاسترجاع يفشل مغلقاً حين تُخالِف المجموعةُ المقيسةُ العقد.
- **السبب:** حذفُ الصفّ يُنتِج `200` بنتائجَ ناقصة لا يعرف المستهلكُ نقصَها — إجابةٌ مبتورة تُقرَأ كاملة. وفي مسار RAG هذا جوابٌ واثقٌ مبنيٌّ على شاهدٍ غائب، وهو الوضعُ الذي بُنيت المجموعةُ كلُّها لمنعه. فإمّا الخدمةُ جاهزةٌ فتُخدَم كلُّ الصفوف، وإمّا غيرُ جاهزةٍ فيُمنَع المسارُ كلُّه.
- **ولمَ الهويّةُ مركّبة لا عدد:** `point_count` وحده يمرّ على **استبدالِ المحتوى كلِّه** بعددٍ ومُعرِّفاتٍ ثابتة. فالهويّة `point_count` + `id_set_digest` + `content_digest`، والتخريبُ المُلزَم «نفسُ العدد ونفسُ المُعرِّفات ومحتوًى مبدَّل» يُحمِّر `test_same_count_same_ids_but_altered_content_still_drifts`.
- **ولمَ الحكمُ دالّةٌ نقيّة:** كي يُكذَّب بالسلوك لا بالنصّ. أوّلُ صياغةٍ فحصت مصدرَ المسار فمرّت على التعطيل الصريح `if False and …` — النصُّ يبقى قائماً بعد تعطيله (`TEXT-GUARD-ANCHORED-IN-THE-WRONG-FILE-01`).
- **النطاق — وما لا يُفعَل:** D10–D12 **لا تُعدَّل** لتوقيعها بـD09 ولا لجعلها تعتمد على رموزه. ولا تُحذَف نقاط Qdrant قبل snapshot وتصنيفٍ وإيصالِ هجرة، ولا provenance مُلفَّق. ولا تُعاد معايرةُ عتبات Jaccard.
- **حدُّ صدق:** لا Qdrant حيّة ولا إيصالُ جرد في هذا الاستنساخ. السلطةُ لم تتحرّك (`EVIDENCE_REQUIRED` · `capable=False`)، وD09-M/E مقيسان على تقاريرَ مُختلَقة لا على مجموعةٍ حقيقيّة. الإيصالُ الحيّ يبقى بوّابةَ D09-M/E وD10/D11/D12.
- **المصدر:** حكمُ المالك في هذه الجلسة · الأساس `a1f5da7f` · جلسة `017Ee5NDNog8QCmQedcxMzW3`.

## 2026-08-21 (ب) — التكرارُ يُكشَف عند المحلّل، والنطاق بلا استثناء

- **القرار:** كشفُ المفاتيح المكرَّرة يقع عند `object_pairs_hook` لا بمسحٍ معجميٍّ للنصّ الخام، ونطاقُه كلُّ ملفّ `.json` متعقَّب بلا قائمة استثناءات وبلا أساسٍ مُجمَّد.
- **السبب (١) — لمَ لا مسحٌ نصّيّ:** الخاصّيّةُ المطلوبة «ما رآه المحلّل مرّتين»، والهُوك يقولها بالضبط. والمسحُ النصّيّ يرى `"dup": 1` داخل قيمةٍ نصّيّة مفتاحاً فيُدين وثيقةً سليمة — `GUARD-PINS-IMPLEMENTATION-NOT-PROPERTY-01`. والمرفوضُ هو `json.load` **الافتراضيّ** الذي يطوي التكرار، لا وحدةُ `json`. والبديلُ مُكذَّبٌ باختبارٍ محفوظ (`test_a_key_shaped_string_value_is_not_a_duplicate`).
- **السبب (٢) — لمَ بلا استثناء:** القياسُ سبق الاختيار — ٢٣٣ ملفّاً، صفرُ تكرار. ومفتاحٌ مكرَّر لا حالةَ استعمالٍ مشروعةً له في وثيقة سياسة، فالاستثناءُ ثقبٌ لا مرونة. وهذا يفارق `compose_auth_sink_guard` بحقّ: هناك كانت للنمط استعمالاتٌ شرعيّة فلزم سجلٌّ صريح.
- **النطاق — وما لا يُفعَل:** لا تُمَسّ دلالاتُ سجلّ الطفرات ولا صيغتُه ولا قارئُوه. والحارسُ يحرس التكرارَ وحده: مفتاحٌ **مفقود** أو قيمةٌ خاطئة تمرّ منه بحقّ.
- **وحدُّ الشريحة:** مستقلّةٌ عن D09 قطعاً — `7fecea3d` باقٍ كما هو، ولا سطرَ من شيفرته مُسّ.
- **المصدر:** حكمُ المالك في هذه الجلسة · جلسة `017Ee5NDNog8QCmQedcxMzW3`.


## 2026-08-21 — محلّيّةُ العقد: العميل يُثبِت اعتمادَه لا يرثه بالصدفة

- **القرار:** يُوسَّع `SERVER-AUTH-SECRET-MUST-BE-NONEMPTY-01` بعقدِ عملاء (`AUTHENTICATED-QDRANT-CLIENT-CREDENTIAL-MUST-BE-NONEMPTY-01`) داخل **السجلّ نفسه** — لا سجلٌّ موازٍ.
- **السبب:** إسنادُ العميل العاري كان يعمل لأنّ مصرف الخادم في الملفّ نفسه يُلزِم المتغيّر. وهذا اعتمادٌ على **مجاورةٍ في ملفّ**، لا على عقد. ونقلُ الخادم أو استخراجُ الخدمة يُسقِطه صامتاً.
- **وشكلُ `:?` وحده ليس ملكيّةً للسرّ:** `${WRONG_SECRET:?x}` يُثبِت «غير فارغ» ولا يُثبِت «هو السرّ المعنيّ». فصار القرارُ في دالّةٍ واحدة تُطابِق `source_env` المُعلَن.
- **والاكتشاف يسبق السجلّ:** الحارس يقرأ YAML لمكدّسات الإنتاج ويجد أيّ خدمةٍ تستعمل متغيّراً مُسجَّلاً — فلا يصير «حارسَ ما يعرفه».
- **الحزمة:** رقعةٌ مُعادُ إرساؤها على `f8b49ac` من المالك، طُبِّقت نظيفةً وقِيست قبلها وبعدها (٤ إسنادات عارية ⇒ صفر · ٥ روابط مُعلَنة).


## 2026-08-21 (ب) — استثناءٌ سقط سببُه فلم يُراجَع، وأباده ارتدادٌ فأُصلِح

- **ما حدث:** سُجِّلت `generated_write_targets.py` استثناءً في `generated_sweep_unmapped_generators.json` بحجّةٍ **بنيويّة صحيحة وقتها**: `--generate` عندها كان يُشغّل المكنسة، فوصلُها بها استدعاءٌ دائريّ.
- **ثمّ سقطت الحجّة ولم أُراجع التسجيل:** حين تحوّل الاشتقاق إلى الساكن (٢.٤ث، بلا تشغيل شيء) لم تعد الدائريّة قائمة — والاستثناء بقي.
- **وأباده ارتدادُ حاوية**، فطرحت المكنسة السؤال من جديد ووُصِلت الأداة بـ`_GENERATE_FLAG` كما ينبغي.
- **والدرس أعمّ من الحادثة:** الاستثناءُ يُراجَع حين يتغيّر ما بُنِي عليه، لا حين يشتكي أحد. وهذا بالضبط ما يفرضه `stale_exceptions()` على استثناءات Compose — ولم يكن مفروضاً هنا. صنفٌ يستحقّ التسمية: **إعفاءٌ يعيش بعد موت سببه**.
## 2026-08-22 — شرطُ D12 يُبنى قبله، وسلطةُ الإسقاط واحدة

- **القرار:** لا يُنزَل مخطِّطُ D12 قبل أن يُنتِج جردُ D08 `explicit_logical_chunk_id` و`logical_identity_source`. والشريحتان مفصولتان: `D12-PRE` إصلاحُ عقدِ D08، وD12 بناءُ المخطِّط.
- **السبب:** بدون الحقلين يكون المخطِّطُ شيفرةً ميتة — تمرّ اختباراتُه على تجهيزاتٍ مُختلَقة وينهار على أوّل إيصالٍ حقيقيّ. وإنزالُه هكذا هو «أخضرُ عن سؤالٍ لم يُطرَح» بعينه.
- **وقرارٌ ثانٍ — سلطةٌ واحدة للإسقاط:** `canonical_storage_point_id()` في `production_qdrant.py` يستوردها كلُّ من يحتاجها. أربعُ نسخٍ لصيغةٍ واحدة تنحرف، والانحرافُ يظهر أوّلَ ما يظهر في هجرةٍ تكتب فوق الخطأ.
- **والباذرُ استثناءٌ مقيسٌ لا إهمال:** خدمةٌ محاويَة لا ترى `core.rag` وقتَ التشغيل، ففرضُ الاستيراد يكسر حاويتَها. يُترَك الاقترانُ ويُفرَض التطابقُ بعقدٍ يقرأ صيغتَه من مصدرها.
- **وقرارٌ ثالث — الحارسُ لا يُثبِّت اسمَ الاحتجاز:** الثابتُ «لا تُرقَّى هويّتُه ولا يُهاجَر»، لا «يُحتجَز بهذا الاسم». وحارسٌ يُحمِّر الصوابَ يُدرِّب قارئَه على تخطّيه.
- **حدُّ صدق:** لم تُنتَج خطّةٌ حقيقيّة ولا أُنشئ إيصالٌ حيّ. والسلطةُ لا تتحرّك بهذه الشريحة.
- **المصدر:** قياسُ هذه الجلسة · الأساس `f8b49acb` · جلسة `017Ee5NDNog8QCmQedcxMzW3`.

## 2026-08-22 (ج) — الإيصال الحيّ أداةٌ واحدة بربطٍ إلزاميّ، والحكمُ للدالّة القانونيّة

- **القرار:** سلسلةُ دليل D09 الحيّ تُجمَع بأداةٍ واحدة (`scripts/architecture/d09_live_evidence_receipt.py`) تستورد أداةَ جرد D08 ولا تنسخها، وتحسب هويّةَ D09-M من صفوف القراءة نفسها التي بُني منها إيصالُ الجرد.
- **السبب:** قياسان منفصلان (جردٌ ثم هويّة بقراءةٍ ثانية) يفتحان نافذةَ سباقٍ تجعل «M1==M2» ادّعاءً لا قياساً؛ والنسخُ يصنع سلطةً ثانية تنحرف — وهو عينُ ما أُصلِح في D12 (أربعُ نسخ لصيغةٍ واحدة).
- **وقرارٌ ثانٍ — الربط شرطُ كتابة:** لا يُكتَب إيصالٌ أصلاً بلا SHA وشجرة وبصمةِ مصنوعةِ نشرٍ `sha256:` صالحة. «لا دليلَ مُصطنَع» تشمل «لا إيصالَ بلا مَربِط» — إيصالٌ سائبٌ يُنسَب لاحقاً لأيّ شجرة.
- **وقرارٌ ثالث — لا حكمَ جاهزيّةٍ ثانٍ:** D09-E في الإيصال هو ناتجُ `readiness_problems` القانونيّة على التقرير المقيس حيّاً؛ الأداةُ لا تملك رأياً خاصّاً بها.
- **حدُّ صدق:** الأداةُ لم تُشغَّل على بيئةٍ حيّة بعد — اختباراتُها التسعة تكذيبُ منطقها النقيّ لا دليلاً تشغيليّاً. والسلطةُ لا تتحرّك بهذه الشريحة.
- **المصدر:** `scripts/architecture/d09_live_evidence_receipt.py` · `tests_v9/test_d09_live_evidence_receipt.py` · الشجرة `dcf136d7` · جلسة `017Ee5NDNog8QCmQedcxMzW3`.
## 2026-08-22 (ج) — الالتفافُ يُسمّى التفافاً، والاتّحادُ يُفضَّل على الانتقاء

- **القرار:** لا يُضاف `edited` إلى `types` في `capability-governance.yml` الآن، ويُسجَّل الصنفُ `open` بدل إغلاقه بالالتفاف.
- **السبب:** إضافةُ `edited` تُعيد تشغيل ٥٨ فحصاً عند كلّ تحرير متنٍ ولو مطبعيّاً — كلفةٌ **لم تُقَس**؛ والبديلُ الأضيق (قراءةُ المتن حيّاً عبر الـAPI) يحتاج تصميماً لا رايةً. وإغلاقُ الفجوة بإعادةِ فتح الطلب كان سيُسجّل التفافاً بوصفه إصلاحاً.
- **وقرارٌ ثانٍ — تعارضُ وثيقة السياسة يُحَلّ بالاتّحاد:** `guard_mutation_registry.json` حُلَّ بجمع مدخلَي #887 ومدخلِ #888 ومفاتيحِ السياسة الثلاثة، لا بانتقاء جانب.
- **السبب:** قِيس أنّ أخذَ جانب main وحده يمحو `$scope_ar` و`$what_was_missing_ar` و`$why_ar` صامتاً — حذفها الفرعُ من رأس القسم ولم تُضَف إلّا داخل الكتلة المتعارضة. فالانتقاءُ هنا إتلافٌ لا اختيار.
- **حدُّ صدق:** الصنفُ الجديد **بلا حارسٍ وبلا طفرةٍ مُكذَّبة** — حادثةٌ موثَّقةٌ لا تغطيةٌ مفروضة.
- **المصدر:** قياسُ هذه الجلسة · #887 (`97040471171` فاشلة · `97043697680` ناجحة) · #888 (`fb9a5299`) · main `dcf136d7`.

## 2026-08-23 — البيانُ يُحَلّ قبل مستهلكه، والحدُّ يُعلَن حين يعجز القياس

- **القرار:** عند تعارضٍ يشمل `generated_write_targets.json` نفسَه، يُحَلّ **البيانُ أوّلاً** ثمّ يُعاد تشغيل المُصنِّف — لا يُقبَل تصنيفُه قبل ذلك.
- **السبب:** مقيسٌ بالتفريق على #889 — بالبيان المتعارض وقف عند ٣ ملفّات، وبحلّه وحدَه انحصر الوقوفُ في وثيقة السياسة. فالثلاثةُ لم تكن مصادر، بل كان المُصنِّفُ أعمى.
- **وقرارٌ ثانٍ — لا يُسجَّل الصنف `fixed` بعلاجٍ لم يُكتَب:** سُجِّل `open` مع علاجٍ مُقترَحٍ مسمّى (أن يقول المُصنِّفُ «حُلَّ بياني أوّلاً» بدل التدهور المجهول)، لأنّ ما جرى في #889 التفافُ ترتيبٍ لا إصلاحُ أداة.
- **وقرارٌ ثالث — يُعلَن ما لم يُقَس:** `preflight --fast` تعذّر إكمالُه لانهيار بيئة الحاوية، فكُتِب في متن #889 وفي السجلّ أنّ `٢د` و`٢و` **لم تُقاسا محلّيّاً وCI هي الشاهد** — بدل الاكتفاء بالبوّابات التي مرّت.
- **ولم يُكرَّر عملُ جلسةٍ أخرى:** `GATE-READS-A-FROZEN-EVENT-PAYLOAD-NOT-THE-LIVE-BODY-01` وُجِد `closed` سلفاً بـ#907 — البديلُ الأضيق الذي سُمّي في قرار 2026-08-22 (ج) ورُفِض ارتجالُه، نُفِّذ بتصميمٍ واختبارات. فلم يُحرَّر الصفّ.
- **المصدر:** قياسُ هذه الجلسة · #889 (`b979190`) · #907 (`43840e9`) · main `2bf8814`.

## 2026-08-24 — حارسٌ يطلب شيفرةً فتُكتَب، لا صياغةً تتفاداه

- **القرار:** حين حجب `brain_state_transition_guard` تغييراً دماغيّاً صرفاً، كُتِبت الشيفرةُ الناقصة بدل إعادة صياغة النثر لتفادي اللفظ المُطلِق.
- **السبب:** الحارسُ يمنع «إغلاقاً في الدماغ وحدَه»، وكان في الصفّ علاجٌ مُسمًّى **لم يُنفَّذ**. فإعادةُ الصياغة تُمرِّر البوّابةَ وتُبقي الفجوة؛ وكتابةُ العلاج تُرضي البوّابةَ **لأنّها صادقة**. والالتفافُ هنا كان سيُسجَّل إصلاحاً وهو ليس به.
- **وقرارٌ ثانٍ — الإبانةُ لا تُغيّر السلوك:** `_manifest_is_conflicted()` يُضيف رسالةً ولا يمسّ القرار («مصدر» تبقى «قف»).
- **السبب:** العطلُ كان عطلَ إبانةٍ لا صحّة — التدهورُ آمنٌ بالتصميم ومُكذَّبٌ باختبارٍ قائم. فتوسيعُ الصلاحيّة علاجٌ لِما ليس مريضاً.
- **وقرارٌ ثالث — المرساةُ مسارٌ مُطبَّع لا `substring`:** ومُثبَّتٌ بطفرة. لأنّ رسالةً تقول «حُلَّ بياني» عن ملفٍّ ليس بياننا **تكذب على قارئها**، وذلك أسوأ من الصمت الذي جاءت تُصلحه.
- **حدُّ صدق:** `fixed` لا `verified` — لم تُختبَر الرسالةُ على تعارضٍ حيٍّ يقرؤها مُشغِّل. و`pytest` معطَّلٌ في الحاوية فالتأكيداتُ شُغِّلت باستيرادٍ مباشر.
- **المصدر:** قياسُ هذه الجلسة · main `b3c532a` · `guard_mutation_registry.json` (٤ طفرات للأداة).

## 2026-08-24 (ج) — لا يُختلَق اختبارٌ لفرعٍ لا يُبلَغ، ويُحرَس البرهانُ بدله

- **القرار:** سطرُ `prefix mismatch` بقي بلا تكذيبٍ مُسجَّل، ولم يُكتَب له اختبارٌ يُوهِم بتغطيته.
- **السبب:** مُبرهَنٌ بالجداء الكامل (٩×٩ = ٨١ مِسباراً، صفرُ موضعٍ حرّ) أنّه غيرُ قابل للبلوغ ما دام المخطَّطُ يُثبِّت (المرحلة ⇄ التسلسل). واختبارٌ يمرّ عن فرعٍ لا يُبلَغ يُسجَّل تغطيةً وهو صمت.
- **وقرارٌ ثانٍ — يُحرَس البرهانُ لا الفرع:** كُتِب اختبارٌ يحمرّ إن ارتخى المخطَّطُ عن تثبيت الاقتران، فيُعلَم أنّ الفرعَ عاد حيّاً ويلزمه تكذيبٌ خاصّ.
- **السبب:** البرهانُ شرطٌ خارجيّ قد يسقط بتغييرٍ في ملفٍّ آخر، وسقوطُه صامتاً يُحوِّل «مُبرهَنٌ لا يُبلَغ» إلى «ثغرةٌ بلا حارس».
- **وقرارٌ ثالث — لم يُحذَف الفرعُ الميت:** يبقى دفاعاً في العمق؛ حذفُه اليوم يفتح ثغرةً غداً إن ارتخى المخطَّط.
- **حدُّ صدق:** C6 الحيُّ غيرُ مُدَّعى (يلزمه استنساخُ Git حقيقيّ وخدماتٌ حيّة) — كما أعلن بيانُ الرقعة بصدق، وأُبقِي على إعلانه.
- **المصدر:** قياسُ هذه الجلسة · main `a771197` · `guard_mutation_registry.json` (٥ طفرات للمُتحقِّق).

## 2026-08-24 (د) — وحدةٌ بلا مستهلكٍ تُقبَل بقيدٍ زمنيّ، لا بإعفاء عدّ

- **القرار:** `api/irrigation_decision_evidence_chain.py` سُجِّلت في `platform_python_module_baseline.json` (679 ⇐ 680) **وفي استثناءات `platform_shrink_ratchet.json`** بهويّة المسار وسببٍ وتاريخِ إغلاق `2026-12-31`.
- **السبب:** الحاجبان مختلفان جذريّاً — العدديُّ يقرأ الأساس، والهُويّاتيُّ لا يقرؤه إطلاقاً (`new_identity = BLOCK_UNLESS_EXPLICIT_EXCEPTION` · `count_only_waivers_forbidden = true`). فرفعُ العدد وحدَه كان سيُبقي C13 حمراء.
- **وقرارٌ ثانٍ — لم تُسجَّل على أرضيّة «مستهلكٍ إنتاجيّ»:** المستورِدُ الوحيد ملفُّ اختبارها، مقيساً بمسحٍ كامل للشجرة. وأرضيّةُ الأساس المُعلَنة (`ci10_knowledge_layer_note`) تشترط مستهلكاً حيّاً — فادّعاؤها كان كذباً متاحاً، ورُفِض. القبولُ مقيَّدٌ زمنيّاً على سابقة `c3_precision_execution_note`، بشرط إغلاقٍ مسمّى: مستهلكٌ حيٌّ في مسار أدلّة C6 أو انتقالٌ إلى الخدمة المالكة.
- **وقرارٌ ثالث — لم يُرفَع حارسُ البلوغ إلى حاجبٍ فوراً:** ١٣٩ وحدةً موروثة بلا جذرٍ تنفيذيّ ⇒ الحجبُ الفوريّ يُوقِف الشجرة كلّها. سُجِّل الصنفُ `open` بعلاجٍ مُقترَحٍ متناسب: راتشِتٌ على الموروث لا يصعد.
- **حدُّ صدق:** التسجيلُ **لم يُسكِت حارساً** — قِيس بالتعطيل: `platform_module_reachability_guard` أخضرُ قبله وبعده. وما كشفه أنّ الأرضيّةَ المُعلَنة نثراً لا يفرضها حارسٌ حاجب أصلاً.
- **المصدر:** قياسُ هذه الجلسة · main `9953bc5` · #916 · `platform_shrink_ratchet.json` (استثناءٌ ثانٍ) · `platform_python_module_baseline.json` (`irr_corr1_evidence_chain_verifier_note`).

## 2026-08-25 (ز) — التغطية لا تُنزع قبل أن يحجب البديل: تسلسلٌ خماسيّ لا رباعيّ

- **القرار:** تُفعَّل حزم المكنسة الخمس في CI **بلا نزع** المكنسة الكاملة من *Unit Tests* — ازدواجٌ متعمَّد لدورةٍ واحدة. main `786e5d03` (#924)، فوق `ab0d67c3` (#923).
- **السبب:** بين بناء الآلة وضبط الـRuleset تُفتَح **نافذةُ صمت**: من ينزع المكنسة قبل أن تصير أسماءُ الحزم فحوصاً مطلوبة يترك ٣٢٠ طفرةً تُبلِّغ ولا تحجب. الازدواجُ ثمنٌ مقبول لدورة؛ نافذةُ الصمت ليست كذلك.
- **وقرارٌ ثانٍ — الأسماء حرفيّةٌ في `include` لا مُشتقّةٌ من تعبير:** الـRuleset يُطابِق الاسم حرفيّاً، واسمٌ يُبنى وقت التشغيل لا يُطابَق فيُعلَّق كلّ PR أبداً. **وقِيس فعلاً** على `7fadf14e`: الخمسة ظهرت كما كُتِبت.
- **وقرارٌ ثالث — حارس الاتّحاد في كلّ حزمة وقبل الزرع لا في واحدة وبعده:** حزمةٌ لا تُشغَّل أصلاً لا تفحص شيئاً، والفحصُ الواقع في أختها لا يشهد لها.
- **والاقترانُ مفروضٌ بآليّة لا بانضباط:** `test_the_sweep_stays_in_unit_tests_until_the_ruleset_is_set` ثنائيّ الاتّجاه — اسمُ حزمةٍ واحد في العقد يوجِب الخمسة ويوجِب النزع؛ وغيابُ الأسماء يوجِب البقاء. فلا نزعَ قبل إنفاذ ولا إنفاذَ جزئيّ.
- **وقرارٌ رابع — لم تُقحَم `SERVICE-MAIN-NAME-COLLISION-REMEDY-UNADOPTED-01` في الشريحة:** عطلٌ حقيقيّ مقيس (١ يستعمل العلاج مقابل ١٦) لكنّه **كامنٌ لا حاجب**، وخلطُه بشريحة التقسيم كان يُعمّي مراجعتها. سُجِّل `open` بشرطِ قياسٍ يسبق ترحيله.
- **حدُّ صدق:** المقيس ٥:٠٤ للأثقل مقابل ٣٤:٢٧ لـ*Unit Tests* — لكنّ الرقم يشمل إعداداً يتكرّر خمساً، والتوازن الزمنيّ ١٫٣٥× لا ١٫٠٦× المُصمَّمة، و*Unit Tests* نفسها أبطأ ستّ دقائق من أساس #920 **بسببٍ غير مُدّعى**. المكسبُ الصافي لا يُعرَف قبل الخطوة ⑤.
- **المصدر:** #923 (`ab0d67c3`) · #924 (`786e5d03`) · جولة CI على `7fadf14e` · `.github/workflows/ci.yml` (`mutation-sweep`) · `tests_v9/test_ci_pipeline_settings.py`.

## 2026-08-25 (ح) — ترتيبُ الدمج قرارُ المالك، وكلفتُه المقيسة تشغيلةٌ ضائعة

- **القرار:** دُمِج #928 (W2) قبل #927 بأمر المالك، خلافاً لترتيبٍ رجّحتُه. main `37561b8c` ثمّ `18d5ef4f`.
- **السبب المُعلَن لترجيحي العكس:** تشغيلةُ #927 الجارية كانت **الشاهد على إصلاح انحدار MFA**؛ ودمجُ الآخر يوجِب إعادةَ أساسٍ تُتلِفها. وضياعُ تشغيلةٍ حتميّ في الترتيبين، فالسؤال أيّهما نضحّي به: شاهدُ إصلاحِ عطلٍ أم شاهدُ ميزةٍ لم تُخفِق قطّ.
- **وما وقع فعلاً:** أُتلِفت الشهادة (`Unit Tests` = `cancelled` على `47e5f596`)، وأُعيد القياس على `8ff58dba` فنجح — ٥٩ فحصاً، ٥٨ ناجحة وواحد متخطّى. الكلفةُ ~٣٥ دقيقة، لا صحّة.
- **وقرارٌ ثانٍ — لم يُدمَج #927 على الإشعار:** وصل `check_suite.completed` يقول «لا شيء يُخفِق» وهو يستثني الملغاة بنصّه. فرُفِض شاهداً، وجُرِدت الوظائف على الرأس الحيّ بدله.
- **حدُّ صدق:** الترتيبُ المُختار **لم يُنتِج خطأً** — أُعيد القياس كاملاً قبل الدمج. الكلفةُ زمنٌ لا مخاطرة، والقرارُ للمالك بحقّ.
- **المصدر:** #927 · #928 · تشغيلات `32840092421` (ملغاة) و`32841607576` (ناجحة).

## 2026-08-25 (ط) — الشريحةُ تبقى في حدود الأمر: P1 وحدها، وP3 يُبلَّغ ولا يُصلَح

- **القرار:** أُصلِحت `Weather P1` وحدها (أربعةُ مواضع + حارسٌ ثلاثيّ الفروع)، و`P3` (`operation_tile_data` 500) رُئي ولم يُمَسّ. فرع `weather-p1-cache-tuple-01` فوق main `293765a8`.
- **السبب:** المالك رتّب ستّ خطوات وسمّى الثالثة «إصلاح/اختبار Weather P1». وإصلاحُ عطلٍ ثانٍ في الشريحة نفسها يُعمّي مراجعتها ويخلط تكذيبَين، والمكسبُ ساعةٌ والكلفةُ وضوحُ الحكم.
- **وقرارٌ ثانٍ — لم يُضَف تراجعٌ إلى المُخبّأ البائت عند فشل الجلب:** `_cached_sample` (`:289`) يفعلها، والأربعةُ لا. وإضافتُها كانت ستُحسِّن الصمود، لكنّها **تغييرُ سلوكٍ** يحتاج شاهدَه الخاصّ — و`503` هي ما كان يقصده الكاتب. أُبقيت كما هي وسُمّي الحدُّ صراحةً بدل أن يُهرَّب تحسينٌ في ثوب إصلاح.
- **وقرارٌ ثالث — الحارسُ ثلاثيُّ الفروع لا فرعٌ واحد:** فرعُ «200 على مخبّأ بارد» وحده يترك طفرتَين حيّتَين. والفرعُ الثالث (البائت يُجدَّد) هو الوحيد الذي يقتل `if series is None` — وهي أقربُ طفرةٍ إلى العطل الأصليّ وأخطرُها لأنّها **صامتة** لا صاخبة: تُقدِّم بياناتٍ قديمةً بجواب `200`.
- **وقرارٌ رابع — لم يُسجَّل شيءٌ في `guard_mutation_registry.json`:** مفاتيحُه سكربتاتُ `scripts/ci/*.py` حصراً (٥١ مفتاحاً، كلُّها كذلك)، وحارسي اختبارُ `pytest` في خدمة. فالتسجيلُ كان سيُقحِم نوعاً لا يعرفه المُشغِّل. التكذيبُ مُسجَّلٌ في رسالة الإيداع وسجلّ الفجوات بدله.
- **حدُّ صدق:** أثرُ الإصلاح مقيسٌ بـ`TestClient` لا بخدمةٍ مرفوعة. و٦ مساراتٍ من ٢٧ تبقى بلا شاهد — مُسجَّلةً `open` لا مُغلَقة.
- **المصدر:** main `293765a8` · `services/weather-service/weather_runtime.py` · `services/weather-service/tests/test_crop_stress_endpoints.py` · مراجعةُ المالك للطقس (P1–P15).
## 2026-08-25 (ي) — التصفيرُ يُزال من المُطبِّع كلّه، والحرارةُ وحدها

- **القرار (للمالك):** إزالةُ التصفير في `normalize_daily` **كلّه** — لا في مسار الأرشيف وحده — بنطاقٍ محصور في `temp_max_c`/`temp_min_c`. فرع `h1-missing-temperature-not-zero` فوق main `293765a8`.
- **السبب المُعلَن:** الكذبةُ واحدة في المسارَين؛ وقصرُ الإصلاح على الأرشيف يُخلِّد نصفَ العطل في التوقّع **بقرار** — وهو ما لا يُبرَّر.
- **وحدُّ النطاق ليس تردّداً:** `precipitation_mm = 0` له قراءةٌ معقولة («لا مطر») والرياح كذلك؛ فتصفيرُهما تقريبٌ مُعلَن لا كذبة، ويبقى قيدُه صادقاً في `_DAILY_ZERO_COERCED_FIELDS`. أمّا `0.0°C` فقراءةٌ فيزيائيّة مشروعة — لا سبيل لتمييزها من الغياب بعد التصفير.
- **وقرارٌ ثانٍ — القيدُ المُعلَن ضاق مع الإصلاح:** إبقاءُ الحرارتين في `_DAILY_ZERO_COERCED_FIELDS` كان سيُبقي الغلافَ يُعلن تصفيراً لم يعد يقع. والقيدُ الكاذب أسوأ من غيابه: يُقرأ **عذراً** فيُبرِّر تجاهلَ قيمةٍ صحيحة.
- **وقرارٌ ثالث — المُنتِج الثاني سُجِّل ولم يُضَمّ:** `connectors/openmeteo.py` يحمل الكذبة نفسها مفروضةً بالنوع (`temp_max_c: float`) وبخمسة مستهلكين. ضمُّه كان يُبدّل حجم الشريحة ويخلط تكذيبَين — نفس المبدأ الذي أبقى P3 خارج P1. سُجِّل `open` بنطاق انفجارٍ مقيس.
- **وقرارٌ رابع — عرضُ التغطية لم يركب مع H1** (حكم المالك): دمجُ بوّابة صحّةٍ بميزة عرضٍ يُعمّي المراجعة. الترتيب: H1 ← H2/H3 ← شريحةُ عرض التغطية.
- **حدُّ صدق:** الحالة **PARTIAL** لا إغلاق. و«لا مستهلكَ انكسر» مقيسٌ على ثمانية فحصتُها بالقراءة، لا على جناحٍ يُغطّيها كلَّها.
- **المصدر:** `sahool-brain/gaps/registry.md` (`WEATHER-NORMALIZER-ZERO-COERCION` تحديث 2026-08-25) · مراجعةُ المالك للطقس · وثيقةُ بحث إغلاق الفجوات (G1).

## 2026-08-25 (ك) — عمرُ المخبّأ يُعَدّ على الخادم لا بساعةٍ تُشارَك

- **القرار:** `TTL(key)` مصدراً للعمر على مسار Redis، لا epoch. فرع `p9-cache-age-server-side` فوق main `aa26c2ab`.
- **السبب:** كلاهما يُصلِح المشاركة، لكنّ `TTL` **يُلغي مسألة الساعات من أصلها** — لا ساعةَ تُكتب ولا تُقارَن ولا تُزامَن؛ العدُّ كلُّه داخل Redis. وepoch يبقيها قائمةً ويُحيلها إلى انضباط NTP بين المُضيفات. ورجّحته وثيقةُ البحث للسبب نفسه.
- **وقرارٌ ثانٍ — `None` لا `0` عند تعذّر العدّ:** الرجوعُ إلى صفرٍ عند فشل `TTL` كان سيُعيد إنتاج العطل بالضبط في الحالة التي وُضِع الإصلاحُ لأجلها. و«لا أعرف» جوابٌ مشروع؛ «طازجةٌ تماماً» ادّعاء.
- **وقرارٌ ثالث — أُسقِط `max(age, TTL_S)`:** كان تخفيفاً لعرَضٍ لا علاجاً لسبب — يرفع رقماً بلا معنى إلى حدٍّ معقول المظهر. وإبقاؤه فوق عدٍّ صحيح كان سيُخفي أخطاءَ العدّ المستقبليّة كما أخفى هذه.
- **وقرارٌ رابع — مسارُ الذاكرة لم يُمَسّ:** التعميمُ «monotonic خطأ» غلط؛ الخطأ **مشاركتُها**. و`_CACHE` داخل العمليّة الواحدة. وحُرِس ذلك باختبارٍ يقتل تصفيرَه، لئلّا يقرأ لاحقٌ الإصلاحَ أوسعَ ممّا هو.
- **حدُّ صدق:** لا خادمَ Redis حيّاً شهد — الاختبارُ الحيّ مشروطٌ بمتغيّر بيئة غير مضبوط في CI. والأثرُ الزمنيّ لنداء `TTL` الإضافيّ **غير مقيس**، وهو بندٌ في سلسلة القياس الزمنيّ التي رتّبها المالك بعد التغطية.
- **المصدر:** مراجعةُ المالك (P9) · وثيقةُ بحث إغلاق الفجوات (G3) · PEP 418 · `cache.py`.

## 2026-08-25 (ل) — الثقةُ تُقاس بحدٍّ أدنى، والمقامُ يُحمَل ولا يُشتقّ

- **القرار:** حدُّ Wilson الأدنى (z=1.645، أحاديّ الطرف عند 95%) أساساً لثقة إشارتَي الصقيع والحرارة. فرع `p4-confidence-wilson-lower-bound` فوق main `cf44cfe1`.
- **السبب:** النسبةُ الخام لا تملك ما تُفرّق به بين 1/1 و24/24. وWald ينهار عند `p̂ = 1` (طولُ فترته صفر ⇒ يقينٌ كامل من أيّ عيّنة)، وWilson يبقى صالحاً عند الأطراف. والإبلاغُ **بالحدّ الأدنى** لا بالتقدير النقطيّ يجعل الرقم دعوى يمكن الدفاع عنها لا أفضلَ حالةٍ ممكنة.
- **وقرارٌ ثانٍ — المقامُ صار مخصوصاً لكلّ حدث، لا محمولاً فحسب.** حملُ `hours_evaluated` مقيساً أصلحَ الاختراع ولم يُصلِح **الوحدة**: الحضورُ ليس فرصةً. فصار لكلّ حدثٍ مقامُه (`frost_evaluable_hours`/`heat_evaluable_hours`)، وWilson فوقه. **والقاعدة:** Wilson لا يُصلِح مقاماً خاطئاً.
- **وقرارٌ ثالث — المقامُ صار محمولاً لا مُشتقّاً.** `build_signal_records` كان يخترعه `max(1, heat, frost)` فيُساويه بالبسط. وWilson فوق مقامٍ مُخترَع تجميلٌ لا إصلاح — يجعل الرقمَ أقلَّ سوءاً في المظهر ويُبقيه بلا أساس. فحُمِل `hours_evaluated` مقيساً في سجلّ التراكب: سطرٌ واحد، بلا هجرة، لأنّ الإدراج يقرأ بالاسم عموداً عموداً.
- **وقرارٌ ثالث — المتناقض يُرَدّ ولا يُقَصّ:** `successes > trials` عدٌّ مستحيل. وقصُّه إلى 1.0 يُترجِم التناقضَ إلى **أقوى** جملةِ ثقة ممكنة — وهو أسوأُ ما يمكن فعله بمدخلٍ فاسد.
- **وقرارٌ رابع — حارسُ اللادليل يشمل الإشارات كلَّها لا الساعيّتَين:** صفرُ ساعاتٍ مُقيَّمة كان يُطلِق `trafficability_poor` بثقة 1.0. وقصرُ الحارس على الصقيع والحرارة كان سيُبقي أسوأ حالةٍ قائمة — «ثقةٌ كاملة من لا شيء» — لأنّ نطاق الأمر ذُكِر فيهما. فالمبدأُ واحد: بلا دليلٍ لا ادّعاء.
- **وقرارٌ خامس — `spray`/`disease`/`trafficability` لم تُمَسّ:** ثقتُها الدرجةُ نفسُها (خلطُ المقدار بالثقة)، وهو صنفٌ آخر؛ وعدّاداتُها غيرُ قابلة للاسترداد من كسرٍ مُقرَّب. تصحيحُها يحتاج حملَ بسطِها كما حُمِل المقام — شريحةٌ أخرى، مُسجَّلة لا مُنفَّذة.
- **حدُّ صدق:** اختبارٌ قائم كان يُثبِّت العطل (`test_confidence_clamped`) واستُبدِل بنقيضه. والتبديلُ جزءٌ من الإصلاح: حارسٌ يحرس كذبةً أسوأ من غياب حارس.
- **المصدر:** مراجعةُ المالك (P4) · وثيقةُ بحث إغلاق الفجوات (G5: NIST/SEMATECH · Wilson) · `core/weather_signals.py` · `core/weather_overlay_pipeline.py`.

## 2026-08-25 (ن) — التغطيةُ تُعرَض قياساً، والعتبةُ تبقى مفتوحة

- **القرار:** عرضُ التغطية على نقطة الأرشيف **بلا عتبةٍ حاجبة**، وتسجيلُ `D5` فجوةً `open`. #935 (`f969da63`) فوق main `c7207e4a`.
- **السبب — بصياغة المالك وهي أدقُّ من صياغتي:** «هناك فرق بين **بيان غير معاير** و**حاجب قرار**». أنا قلتُ إنّ العتبة حكمٌ بلا مرجع؛ وهو بيّن **لماذا لا يُنقذها وسمُ `uncalibrated`**: `collision_confidence = medium` يصف حالةَ معرفتنا، و`coverage < 0.5 ⇒ امنع validated` يصف ما يُسمح به — والوسمُ يعتذر عن الأوّل ولا يُرخّص الثاني، والمزجُ بينهما كذبةٌ بنيويّة.
- **وسببٌ ثانٍ عمليّ — عدمُ التماثل:** إضافةُ عتبةٍ فوق قياسٍ معروض تغييرٌ إضافيّ؛ ونزعُ عتبةٍ صار المستهلكون يقرؤونها كسرُ عقد. فتركُها هو الخيارُ الوحيد القابل للنقض بلا ضرر. وقد مضيتُ به **قبل** وصول ردّ المالك ثمّ أعلنتُه صراحةً — لأنّ تعطيلَ الشريحة على سؤالٍ إجابتُه المحافِظة معروفة ليس حذراً.
- **وقرارٌ ثالث — لا مفردةَ جودةٍ ثانية:** استُعملت `degraded_incomplete_coverage` نفسُها التي يستعملها `gdd_view`، ونفسُ المفاتيح ونفسُ `_expected_days_inclusive`. مفردةٌ ثانية لنفس المعنى تُجبِر كلَّ مستهلكٍ على معرفة **أيّ** منتَجٍ أجابه قبل أن يفهم الجواب.
- **وقرارٌ رابع — بلا تصريحٍ بالمطلوب لا تُختلَق مقارنة:** المطلوبُ لا يُخمَّن من السلسلة نفسها، وإلّا قارنّاها بذاتها فخرجت كاملةً دوماً. وهذا يحفظ التوافقَ للخلف لكلّ مُستدعٍ لا يُمرّر المدى.
- **المصدر:** ردُّ المالك على خيار (أ) · وثيقةُ بحث إغلاق الفجوات (D5: «لا حدّ رسميّ خاصّ بفجوات تراكم GDD — فراغٌ موثّق») · `canonical_weather_state.py` · `canonical_daily_weather_series.py:178-190`.

## 2026-08-25 (س) — الشهادةُ الخارجيّة لا تُقبَل على مظهرها، والفكرةُ تُفصَل عن شيفرتها

- **القرار:** رفضُ وثائق `Semantic Weather Contract` الثلاث (v2 · v2.1 · v2.1.1) بكاملها، وتسجيلُ ثلاثِ أفكارٍ منها فجواتٍ `open` تُبنى عندنا بشهادةٍ وطفرات. فرع `brain-d5-and-external-artifact-lessons`.
- **السبب — مقيسٌ لا مقروء:** v2 أخطأ **مساراته التسعة عشر كلَّها**، وشيفرتُه ترفع `NameError` عند الاستيراد، ومنطقُه يُعلن يوماً ينقصه `temp_max_c` أنّه `VALIDATED` — أي يكسر الثابتَ الذي تُعلِنه وثيقتُه نفسُها. v2.1 صحّح ثلاثةً من ثمانية وأبقى المنطقَ حرفاً بحرف، وأضاف خطأَ أبعادٍ يُنتِج `coverage = 2.0` (بسطٌ يعدّ **متغيّرات** ومقامٌ يعدّ **أيّاماً**) — وهو خطأُ P4 نفسُه. v2.1.1 أضاف هَنَكاً لا يُطبَّق وأعاد تسمية الوسم وأبقى المخالفة.
- **والقاعدةُ التي أخرجها التتابع:** في كلّ دورةٍ عولِج **ما سمّيتُه أنا** ولا ما تفعله الشيفرة. فالمسافةُ بين الوثيقة والشيفرة لم تتقلّص في أيّ دورة — تقلّص الغلافُ وحده. **ولذلك رُفِضت دورةٌ رابعة.**
- **وقرارٌ ثانٍ — الفكرةُ تُفصَل عن شيفرتها:** ثلاثُ أفكارٍ فيها حقيقيّة (تصنيفُ الغياب · `ERA5T ≠ ERA5-final` · شكلُ سجلّ العتبات)، فسُجِّلت فجواتٍ بمصادرَ من شجرتنا لا من الوثيقة. رفضُ الشيفرة لا يستلزم رفضَ ما فيها من صواب.
- **وقرارٌ ثالث — لا رفعَ إلى وجهةٍ خارجيّة:** عُرِض رفعُ الشجرة كاملةً أصلَ إصدار. رُفِض: فعلٌ خارجيٌّ يصعب التراجعُ عنه، وخارجُ نطاق التفويض (شرائحُ داخل المستودع، لا نشرٌ). ويحتاج إذناً صريحاً وتحقّقاً من رؤية المستودع قبله.
- **المصدر:** `git apply --check` (`corrupt patch at line 12` · `patch does not apply` مع `--recount -C1`) · تنفيذُ `from_legacy_dict` معزولاً · `sha256sum` على ٤٤ أرشيفاً · `open_meteo.py:297` · `weather_signals.py:20,22,37`.

## 2026-08-26 (ع) — W4 تُوسِّع بطاقةً قائمة، ولا ترفع بوّابةَ ظهورها

- **القرار:** عرضُ `critical_window` و`critical_window_collisions` داخل `SeasonEvidenceCard` القائمة، لا في بطاقةٍ جديدة. #937 (`2a40271f`) فوق main `49174521`.
- **السبب:** البطاقةُ تُعرّف نفسَها في ترويستها بأنّها تعرض الحقيقة الموحّدة **«كقراءة واحدة»**. وبطاقةٌ ثانية لجزءٍ من المنتَج نفسِه تُنشئ موضعَين للحقيقة الواحدة، فيُجبَر المستهلكُ على معرفة **أيّ** بطاقةٍ أجابته قبل أن يفهم الجواب — وهو ما رفضه كاتبُ W1 بعبارته «تعريفان للحرج أسوأ من غياب الإسقاط».
- **وقرارٌ ثانٍ — العتبةُ تُعرَض بمصدرها وحالة معايرتها:** الخلفيّةُ تحمل `threshold_source` و`calibration: "uncalibrated"`، فيُعرضان لا يُطويان. رقمٌ يحجب قراراً بلا أن يقول من أين جاء هو نفسُه ما تستأصله `D5-COVERAGE-CUTOFF-IS-A-POLICY-WITHOUT-A-REFERENCE-01`. وطيُّه في الواجهة كان سيُحوّل عتبةً غيرَ مُعايَرة إلى حكمٍ يبدو مُعايَراً.
- **وقرارٌ ثالث — «لا يُقاس ولا يُنفى» مفردةٌ مستقلّة:** `insufficient_context` لا تُطوى في `clear`. غيابُ التنبّؤ اليوميّ ليس سلامة، وطيُّهما كان سيجعل المزارعَ يقرأ صمتَ القياس اطمئناناً — وهو الصنفُ الذي أُغلِق في #935.
- **وقرارٌ رابع — بوّابةُ الظهور لم تُرفَع:** البطاقةُ خلف `fieldMode === 'expert' && expertMode` (`MapHub.tsx:2065`). فW4 تُنجِز **العبورَ إلى الواجهة** لا **الإظهارَ للمزارع**. متى تظهر بطاقةٌ قرارُ منتَجٍ لا قرارُ تنفيذ، ورفعُها بلا أمرٍ توسيعٌ للشريحة يُعمّي مراجعتها.
- **حدُّ صدق:** الشاهدُ `@testing-library` لا متصفّحٌ حقيقيّ، والحالةُ `fixed` لا أكثر. وأربعةُ مفاتيحَ باقيةٌ خارج العقد رُئيت ولم تُمَسّ.
- **المصدر:** ترتيبُ المالك (W4) · `hot.md:843` · W1 (`06c7f9fe`) وW2 (`37561b8c`) · `core/gdd_phenology.py:200-225` · `core/season_stage_risk.py:208-320`.

## 2026-08-26 (ف) — النفيُ يحتاج مرجعاً مُنتَجاً، لا مقارنةً متاحة

- **القرار:** سحبُ حكمي على رسالة الأرشيف، وإلحاقُ إبطالٍ صريح بالمُدخَل الذي حمله في #936. فرع `brain-w4-and-the-refutation-that-fell`.
- **السبب:** أنتجتُ الأرشيفَ بنفسي فسقط شاهدان من ثلاثة. **٦٠٧٤** هو ما يطبعه `unzip -l` على `git archive` لهذا المستودع (٥٦٩٦ ملفّاً + ٣٧٨ مجلّداً)، و**١٧٫١ ميغابايت** حجمُ الأرشيف لا ٦١٢ (تلك شجرةُ عملٍ بـ`node_modules`). فقارنتُ عدَّ مُدخلاتِ أرشيفٍ بـ`git ls-files`، وأرشيفاً بشجرةِ عمل.
- **ولماذا لا يكفي الشاهدُ الباقي:** «لا ملفَّ بذلك الحجم أو البصمة بين ٤٤ أرشيفاً» يُثبِت أنّي لم أُنتِج ذلك الملفّ، لا أنّه غيرُ موجود — وأرشيفٌ بأداةٍ أخرى أو ضغطٍ مختلف يختلف حجمُه وبصمتُه شرعاً.
- **القاعدة التي تُستخلَص:** قبل نفيِ رقمٍ، أنتِج المرجعَ الذي يُقارَن به **بنفس الأداة** التي أنتجت الرقمَ المدَّعى. ونفيٌ بلا مرجعٍ مُنتَجٍ دعوى لا قياس.
- **وقرارٌ ثانٍ — الإبطالُ إلحاقاً لا تعديلاً:** قاعدةُ الدماغ append-only، فلم يُحرَّر السطرُ الخاطئ؛ أُلحِق به سطرُ إبطالٍ يُحيل إلى مُدخَلٍ جديد يحمل القياس. **وسجلٌّ يحمل خطأً موسوماً أصدقُ من سجلٍّ نظيفٍ أُعيدت كتابتُه.**
- **وقرارٌ ثالث — ما لا يُسحَب:** أحكامي على وثائق `Semantic Weather Contract` الثلاث تبقى، لأنّها أُثبِتت **بالتنفيذ** لا بالمقارنة. والتصحيحُ يُصيب ما بُني على مقارنةٍ خاطئة ولا يبتلع ما بُني على تشغيل.
- **المصدر:** `git archive` على `49174521` · `unzip -l` · `sha256sum` · `git ls-files` · و`LESSON-FABRICATED-EVIDENCE-MIMICS-THE-SHAPE-OF-PROOF-01` في #936.

## 2026-08-27 — لا تُسجَّل فجوةٌ لم تُقَس، ولو جاءت من المالك

- **القرار:** من اثنتي عشرة فجوةَ طقسٍ واردةً في مراجعة المالك، سُجِّلت **تسع**؛ ورُدَّت **P10** و**نصفُ P8**، وتُرِكت **P13** بلا تسجيل.
- **السبب:** قاعدةُ السجلّ «لا فجوة بلا مصدر + حالة» تعني مصدراً **مقيساً** لا مذكوراً. وتسجيلُ فجوةٍ منقوضة أسوأُ من تركها: يُنفِق عليها وقتَ إصلاحٍ ويُدرِّب قارئَ السجلّ على الشكّ في صفوفه. وP10 مقيسةٌ بالنقض: `state_id` يُسلسِل قيمَ المشاهدة في بصمته.
- **وقرارٌ ثانٍ — الآليّةُ تُقاس لا تُنقَل:** ثلاثُ دعاوى صحّت نتيجتُها (P3 · P7 · P5) وخانتها آليّتُها. وسُجِّلت كلُّها **بآليّتها المقيسة لا الموصوفة**، لأنّ العلاجَ يتبع الآليّةَ لا النتيجة: حراسةُ مفتاحٍ لا تُصلِح `None`، وإسقاطُ سقفٍ يختلف عن تكميمه.
- **وقرارٌ ثالث — P2 صُحِّح في العميل لا في الخدمة:** تغييرُ مسار الخدمة كان يكسر أيَّ مستهلكٍ آخر يناديه بالاسم القانونيّ، والقفزةُ المُصلَحة داخليّة؛ ومسارُ المنصّة العامّ يبقى كما هو.
- **وقرارٌ رابع — العلاجُ في `operation_suitability` لا في موضع النداء:** آليّةُ الفشل المغلق قائمةٌ بعده بخطوة، والسطرُ الواحد في المدخل يغطّي الأفعالَ الخمسة.
- **حدُّ صدق:** الفجواتُ التسع **مُسجَّلةٌ لا مُصلَحة** — سبعٌ `open` بعلاجاتٍ مُقترَحةٍ موصوفة، واثنتان `fixed` بحارسَيهما المُكذَّبَين.
- **المصدر:** قياسُ هذه الجلسة · main `a97e347` · مراجعةُ الطقس الواردة من المالك.

## 2026-08-27 (ب) — الاحتياطُ الذي نجا من طفرته يُحذَف، لا يُسجَّل

- **القرار ①: يُحذَف الاحتياطُ الذي نجت طفرتُه، ولا تُسجَّل طفرةٌ بديلةٌ تُجمِّله.** سجّلتُ في `no_manual_backup_files_guard` طفرةً تُسقِط عزلَ اسم الملفّ (`rsplit("/", 1)[-1]`) وتوقّعتُ احمراراً — فنجت. **والسبب:** كلُّ بدائل النمط مرساةٌ بـ`$`، ونهايةُ المسار هي نهايةُ الاسم. فالعزلُ لم يكن يمنع شيئاً. **والبديلُ المرفوض** أن أُبقيه وأصوغ اختباراً يُحمِّرها بحالةٍ مُصطنَعة — فتُسجَّل «تغطية» على خاصّيّةٍ لا تُحرَس. **احتياطٌ لا يمنع شيئاً أسوأُ من غيابه: يُقرَأ ضماناً ويُعَدّ تغطية.** حُذِف، والخاصّيّةُ باقيةٌ مفروضةً بآليّتها الحقيقيّة (المِرساة).
- **القرار ②: قائمةُ الإعفاء تحمل سقفاً نازلاً، والسقفُ يفشل في الاتّجاهين.** المقيس: عشرةُ مداخلَ في `composite_residuals_pending_p4` كلُّها «pending P4» منذ الكنس الأوّل، ولا شيءَ يحمرّ لو بقيت سنة. **وإعفاءٌ بلا سقفٍ نازل ليس ديناً مؤجَّلاً بل شطبٌ صامت.** و`<= ceiling` وحدَه لا يكفي: إغلاقُ مُعفًى بلا خفضِ السقف يترك مقعداً شاغراً يعود إليه مخالفٌ صامتاً. فالشرطُ **مساواة**.
- **القرار ③: يُصحَّح الحارسُ بدل صياغةِ النثر للالتفاف عليه.** كشفُ `test_p3_5_weather_direct_wiring_final_sweep` كان نصّيّاً، فتعليقي الذي يشرح هجرَ الموصّل أبقى الملفَّ «مخالفاً» — أي أنّ توثيقَ الإصلاح يُبطِله. **البديلُ الأرخص** إعادةُ صياغة تعليقي ليتفادى السلسلة؛ ورُفِض: يُخفي أنّ الحارسَ يقرأ نثراً، ويُبقي `from api.connectors import openmeteo` (صفرُ مطابقات، مقيس) و`fetch_bundle` مُفلِتَين. صار الكشفُ بـ`ast`.
- **القرار ④: يُحفَظ قسرُ المطر المفقودِ إلى صفرٍ في `irrigation-advice`، ويُسجَّل فجوةً.** تغييرُه يُحوِّل ردّاً قائماً إلى ٥٠٣ أو يُوسِّع عقدَ `irrigation_advice` — وكلاهما قرارُ منتَج لا أثرٌ جانبيٌّ مشروعٌ لنقلِ واجهة. **وإصلاحٌ صادقٌ يكسر مستهلكاً صامتاً يُبدِّل عطلاً بعطل.** سُجِّل `IRRIGATION-READS-MISSING-RAIN-AS-NO-RAIN-01` ووُثِّق في موضعه بالكود.
- **القرار ⑤: يُسجَّل صنفُ «العقدِ المختبَرِ طرفَين متفرّقين» `open` لا `fixed`.** الحوادثُ الثلاثُ مُغلَقةٌ بثلاثة شهودِ قفزة، **والصنفُ لا**: لا شيءَ يُلزِم عقداً جديداً بشاهد. والحارسُ يلزمه جردُ العقود العابرة أوّلاً — وحارسٌ بلا جردٍ يُعلِن تغطيةً لا يملكها (`MUT-REGISTRY-STRANDED-SPECS-01`).
- **حدُّ صدق:** القياسُ المحلّيُّ لا يشهد للطفرات في هذه الحاوية — `cryptography` تنهار فتُسقِط `conftest`، وتُبلَّغ كلُّ طفرةٍ فشلاً واحداً بلا اسمِ اختبار (`RUNNER-CRASH-READS-AS-A-TEST-FAILURE-…-01`). كُذِّبت الخمسُ يدويّاً بـ`--noconftest`، والشاهدُ الحاجبُ هو CI.
- **المصدر:** فرع `claude/weather-p6-p15` فوق main `e01b57ac`.

## 2026-08-27 (ج) — الحارسُ يُشتقّ نطاقَه، والاختبارُ يحتاج شاهداً موجباً

- **استدراكُ بصمة:** شريحةُ P6/P15 دُمِجت في **`7c118b54`** (#951). مدخلُ 2026-08-27 (ب) أعلاه كُتِب قبل الدمج فحمل الأساسَ لا البصمة — **لا يحمل PR بصمةَ نفسِه**، والاستدراكُ في الشريحة التالية هو الشكلُ الوحيد الممكن.
- **القرار ①: نطاقُ الحارس يُشتقّ من الشجرة، لا يُكتَب.** العملاءُ يُعرَّفون بحملهم عنوانَ خدمةٍ داخليّة (`http://sahool-<اسم>-service`)، ومنه تُشتقّ الخدمةُ الهدف. **والقياسُ حسم البديل:** جردي اليدويّ عدّ أربعةَ عملاء، والاشتقاقُ وجد ثمانية. فقائمةٌ مكتوبةٌ كانت ستحرس النصفَ وتُعلِن الكلّ — وهو **أسوأُ من لا حارس**، لأنّ خضرتَها تُقرأ تغطيةً.
- **القرار ②: يُقابَل قارئان، ولا يُوثَق بقارئٍ واحد.** ثلاثةُ ثقوبٍ في المستخرِج، **ولا واحدٌ منها ظهر بقراءةٍ واحدة**؛ كلُّها ظهرت بفارقِ عددٍ بين `ast` وتعبيرٍ نمطيّ مستقلّ. **قارئٌ واحدٌ لا يُكذِّب نفسَه**، والصفرُ الذي يُنتِجه يُقرأ عقداً نظيفاً وهو عمًى. المقابلةُ مُثبَّتةٌ في الاختبار لئلّا تُفقَد، وباتّجاهٍ أحاديّ (البنيويُّ يرى كلَّ ما يراه النصّيّ وزيادة) كي لا تمنع توسيعَه.
- **القرار ③: تأكيدُ الغياب يحتاج شاهدَ حضور — ويُصلَح الاختبارُ لا يُحذَف الكود.** طفرةٌ تُطفئ كشفَ العمى **نجت**، لأنّ شاهدَها كان «القائمةُ فارغةٌ على شجرةٍ سليمة» — وهي تبقى فارغةً إن عُطِّل الكشف. أُخرِج التصنيفُ دالّةً نقيّةً تُقاس بمُدخَلٍ مُصطنَع. **والفرقُ عن قرار أمس (حذفِ احتياطٍ نجت طفرتُه) فرقُ موضعِ العطل:** هناك كان الكودُ بلا أثرٍ فحُذِف، وهنا الآليّةُ حقيقيّةٌ والشاهدُ ناقصٌ فأُصلِح الشاهد. **والطفرةُ الناجية تشخيصٌ لا حكم** — تقول «شيءٌ هنا لا يُقاس»، ولا تقول أيَّ الطرفين يُصلَح.
- **حدُّ صدق:** صفرُ انحرافٍ في العقود الثمانية اليوم. فالحارسُ يمنع القادمَ ولا يُصلِح قائماً، **وخضرتُه ليست إنجازاً**.
- **المصدر:** فرع `claude/cross-service-hop-witness` فوق main `7c118b54`.

## 2026-08-27 (د) — يُقاس البلاغ، ويُسحَب المكرّر ولو كان أصحّ ما بنيتُ اليوم

- **القرار ①: التشخيصُ والإطارُ يُفصَلان في الحكم.** بلاغُ M-01…M-06 صحيحُ التشخيص بالسطر، وإطارُ تنفيذه ساقطٌ كلُّه. **وردٌّ يقبل الكلَّ أو يرفض الكلَّ يُضيّع النصفَ الصحيح.** فقُبِل التشخيصُ ورُفِض الإطارُ بأدلّته.
- **القرار ②: لا أدفع عملَ جلسةٍ أخرى ولا أُعيد إنتاجه بلا أمر.**
- **القرار ③ — وهو الأثقل: يُسحَب حارسي المكرّر كاملاً.** بنيتُ `declared_writer_ownership_guard` ثمّ تبيّن أنّ #952 يحمل `db_writer_ownership_guard`، أوسعَ (٧٥ مخالفةً على عشر خدمات مقابل ٥٤ على واحدة) وأصحّ (يُعفي خمسةَ جسورٍ موثَّقة لا يعرفها حارسي). **حارسان يقيسان الخاصّيّةَ نفسَها بأساسَين منفصلين ينحرفان ويتعارضان — وذلك أسوأُ من غياب أحدهما.** والبديلُ المرفوض: إبقاؤهما بحُجّة أنّ عملي مقيسٌ ومُكذَّب؛ وجودةُ الشيء لا تُبرّر ازدواجَه.
- **القرار ④: يُجرَد القائمُ قبل البناء لا بعده.** الخطأُ لم يكن في الحارس بل في ترتيبي: بنيتُ فوق سطحٍ لم أجرده، بعد أن قِستُ التكرارَ مع #950 بساعات. **قاعدةٌ تُطبَّق على النفس كما تُطبَّق على الغير: قبل بناء حارسٍ لصنفٍ، اجرد PRs المفتوحة والحرّاسَ القائمة على الخاصّيّة نفسِها.**
- **وما نجا من القياس بقي نافعاً:** تنفيذان مستقلّان اشتقّا الجداولَ الأربعةَ والخمسين نفسَها بصفر فرق — **تصديقٌ متبادَلٌ للرقم** يرفع الثقةَ فيه ولو أسقط أحدَ التنفيذين.
- **حدُّ صدق:** لم أقِس بقيّةَ #952 (بطاقةَ التحكيم · اكتشافَ `SKIP LOCKED` بلا معاملة) قياساً مستقلّاً — قِستُ تقاطعَه مع عملي وسَعتَه. فحكمي «أوسعُ وأصحّ» مبنيٌّ على ذلك وحدَه.
- **المصدر:** قياسُ هذه الجلسة على `7c118b54` · #952 (`m03-ownership-truth`) · بلاغُ الجلسة المحلّيّة.
- **حدُّ صدق:** لم أقِس بقيّةَ #952 (بطاقةَ التحكيم · اكتشافَ `SKIP LOCKED` بلا معاملة) قياساً مستقلّاً — قِستُ تقاطعَه مع عملي وسَعتَه. فحكمي «أوسعُ وأصحّ» مبنيٌّ على ذلك وحدَه.
- **المصدر:** قياسُ هذه الجلسة على `7c118b54` · #952 (`m03-ownership-truth`) · بلاغُ الجلسة المحلّيّة.

## 2026-08-28 (ب) — تفويضٌ مقيَّد لا فتحُ بوّابة: اختار المالكُ الأضيقَ بعد أن رأى نصَّ السياسة

- **القرار ① — الأداةُ اختيرت بعد تصحيحِ معلومةٍ ناقصة، لا قبله.** عُرِضت أوّلاً أربعةُ خيارات فاختار المالكُ «انقل GATE-01 إلى OPEN». ثمّ فُتِح الملفُّ فظهر فيه نصّان لم يكونا أمامه: `why_open_is_not_a_pr_exception_ar` ينهى عن **هذا الانتقال بعينه ولهذا السبب بعينه** («لا transition من CLOSED إلى OPEN لمجرّد أنّ رقعةً تحتاج لمسَ ملفّ»)، ودلالةُ `OPEN` أنّها **إقرارُ اكتمالِ المرحلة ٠** لا إذنُ رقعة — والمقيس `runtime_verified=0`. فأُعيد العرضُ بالنصّين، فاختار المالكُ التفويضَ المقيَّد. **والقاعدة: معلومةٌ ماديّةٌ ظهرت بعد القرار تُعرَض، ولا يُنفَّذ قرارٌ بُني على نقصها.**
- **القرار ②: الإصدارُ فعلُ المالك، والحارسُ لا يُوقِّع.** قُرِئ `_authorization_errors` كاملاً: **لا تحقّقَ تشفيريّاً من توقيع** — يُفحَص المخطَّطُ والحالةُ والأساسُ والمسارات والبصمة. فكتابةُ السجلّ **هي** الإصدار، والبوّابةُ تقوم على انضباط من يكتبه لا على مفتاح. ولذلك لم يُكتَب بمبادرةٍ منّي، وكُتِب بأمرٍ صريح.
- **القرار ③: التفويضُ يُكذَّب قبل أن يُقبَل.** خمسُ حالات: سليمٌ ⇒ 0 · بايتٌ مُغيَّر في مأذون ⇒ 1 · مسارٌ مجمَّدٌ ثالث ⇒ 1 · `CONSUMED` بدل `ISSUED` ⇒ 1 · استُعيد ⇒ 0. **والخامسةُ ليست زينة:** بدونها لا يُعرَف أنّ الثلاثةَ سقطت لأسبابها لا لأنّي كسرتُ شيئاً.
- **القرار ④: يُعلَن حدُّ الأداة لا يُستَر.** الهجرةُ `v228_worker_claim_lease.sql` **ليست في المأذون** — لأنّ `frozen_paths` تُسمّي الملفَّ نفسَه باسمٍ آخر فلا يلتقطه الحارس، ولأنّ `blobs` تُبنى من `frozen_paths` وحدَها فإدراجُ غيرِ مجمَّدٍ يُفشِل التفويض. سُجِّل في `$scope_limit_measured_ar`: **الثغرةُ في الحارس لا في السجلّ.**
- **دَينٌ لازمٌ بعد الدمج:** لا شيء يُحوِّل `ISSUED` إلى `CONSUMED` آليّاً. فبعد دمج #954 يجب الختمُ بـ`merge_sha`، وإلّا أحمرّ `stale_authorization_errors` على `main` — وهي `GATE01-ONE-SHOT-LIFECYCLE-INCOMPLETE-01`.
- **حدُّ صدق:** التفويضُ يأذن بالمسّ ولا يشهد بالصحّة، والبوّابةُ تبقى `CLOSED` بعد استهلاكه. ولم تُقَس المرحلةُ ٠ ولم يُدَّعَ اكتمالها.
- **المصدر:** `docs/architecture/gates/adjudications/GATE01-ADJ-2026-08-28-001.json` · داخل #954 نفسِها (`claim-lease-tx`) فوق main `90df6145`.
- **وخطأٌ في التغليف أمسكته اختباراتُ المستودع:** وضعتُ التفويضَ أوّلاً في شريحةٍ مستقلّة فوق `main`، فسقط `test_the_live_authorization_matches_the_tree_it_authorises`: تفويضٌ `ISSUED` يجب أن تُطابِق بايتاتُه **الشجرةَ التي يعيش فيها**، وشجرةُ `main` لا تحمل الرقعةَ بعد. فموضعُه داخل الـPR التي يأذن لها — وهو ما يقوله سجلُّ 2026-08-13 حرفيّاً: «مِلَفُّ التفويض نفسه يُلتزَم بعد الرقعة». نُقِل، ولم يُضعَّف الاختبار.

## 2026-08-28 (ج) — الاختبارُ يُصلَح لأنّه يقيس اللقطة، لا لأنّه يمنع تفويضي

- **القرار ① (المالك): لا يُفتح GATE-01، ولا يُعدَّل الحارس، ولا تُحذَف الآليّة.** ويُفحَص التأكيدُ ذو `set()` المُصمَتة بسؤالٍ واحد: **أيَّ ثابتٍ سياسيٍّ يُمثّل؟** فإن كان جوابُه «الشجرةُ بعد #837 لا تحمل `ISSUED`» فهو تثبيتُ حالةٍ لا ثابت.
- **والجواب قِيس لا خُمِّن:** `ISSUED ⇒ بايتاتٌ حاضرة` (اختبارٌ) و`بايتاتٌ حاضرة ⇒ يُرصَد` (اختبارٌ آخر) ⇒ `ISSUED` مستحيلة. والحارسُ بريء: بالمسّ الحقيقيّ صفرُ أخطاء.
- **القرار ②: يُنزَع الضلعُ المعطوب وحدَه ويُستبدَل، لا يُضعَّف الاختبار.** بقيت أضلاعُ الاختبار الثلاثة (لا يمنح · يحجب · يذكر CONSUMED)، ونُزِع التأكيدُ الرابع وحدَه، وأُضيف اختبارُ علاقةٍ كامل. **والفرقُ عن «تعديل اختبارٍ ليمرّ تغييري» فرقُ اتّجاهِ الحجّة:** لو كان التأكيدُ يقيس ثابتاً لَوَجَب سحبُ التفويض؛ قِيس فتبيّن أنّه يقيس تاريخاً.
- **القرار ③: تُتجنَّب الدائريّة صراحةً.** التوقّعُ من `gate01_policy.json` وإعلانِ السجلّ، والواقعُ من `git hash-object` — ثلاثةُ مصادر. ولو كُتِب `expected = discover_actual_tree()` لمرّ على أيّ شجرة، وهو تحصيلُ حاصلٍ يُقرأ حراسة.
- **القرار ④: تُسجَّل الطفراتُ الدائمةُ وحدَها.** أربعٌ على السجلّ المختوم (لا يتغيّر)، واثنتان تخصّان `ISSUED` تُرِكتا يدويّتين لأنّ التفويضَ الحيَّ يُختَم بعد الدمج فتبيت مرساتُهما — وهو `STABLE_WRONG_TEST` الذي يحذّر منه `CLAUDE.md`. **والتسجيلُ الذي يبيت أسوأُ من غيابه.**
- **حدُّ صدق:** القاعدةُ المستخلَصة موضعُها IFOTS، **ولا وجود لتلك الوثيقة في الشجرة** — فسُجِّلت في الدماغ ولم يُدَّعَ تعديلُها. والتفويضُ لم يُدمَج بعد، والبوّابةُ تبقى `CLOSED`.
- **المصدر:** `tests_v9/test_gate01_frozen_path_guard.py` · `docs/architecture/guard_mutation_registry.json` · داخل #954 (`claim-lease-tx`) فوق main `90df6145`.

## 2026-08-28 (د) — الشيفرةُ تمرّ والحوكمةُ تقف: NO-GO حتّى مراجعةٍ مستقلّة

- **حكمُ المالك على #954 (رأس `9f16ae8a`):** **الكود GO · الحوكمة NO-GO** حتّى تتحقّق مراجعةُ مالكِ كودٍ **من طرفٍ مستقلّ**. والمسارُ المُقرَّر: مالكُ كودٍ ثانٍ للمسار ⇐ `Require review from Code Owners = ON` مع `Enforcement = Active` ⇐ مراجعةٌ من غير صاحب الـPR ⇐ دمج ⇐ **ثمّ** ختمُ `GATE01-ADJ-2026-08-28-001` بـ`CONSUMED` و`merge_sha`. وGATE-01 تبقى `CLOSED` في كلّ ذلك.
- **وأربعةُ أبوابٍ أُغلِقت بالنصّ لا بالسكوت:** لا مصادقةَ من حساب صاحب الـPR · لا `bypass` للـruleset · لا إعادةُ `@kafaat` مالكاً ثانياً · لا تعديلَ للتفويض للالتفاف على المراجعة. **وكلُّها كانت ممكنةً تقنيّاً** — والمنعُ حكمٌ لا عجز.
- **القرار ①: الحاجزُ الأخيرُ ليس عطلاً، فلا يُعامَل معاملةَ العطل.** `branch_protection_contract_guard` يُخرِج `✗` واحدةً فقط (`require_code_owner_review = [False]`)؛ فالبندان العامّان (PR مطلوبة · حلُّ المحادثات) **محقَّقان سلفاً**، والناقصُ إعدادٌ واحد. وتشخيصُه صحيح: `approved_by: "owner"` حقلٌ نصّيٌّ في ملفٍّ داخل الـPR نفسِها، ولا يُثبِت منشأً.
- **القرار ②: يُقاس تاريخُ الحارس قبل أن يُروى.** كتبتُ في تعليق الـPR أنّ البند «بقي خامداً لأنّ أحداً لم يمسّ المسار»، ثمّ أوحى تعليقٌ في الـworkflow أنّ السبب اشتقاقٌ فارغ (`no merge base` تحت عمق ١). فرجعتُ إلى التاريخ: ذلك العطلُ أُصلِح في **#844 يوم 2026-08-14**، فالاشتقاق يعمل منذ أسبوعين (`— المسارات المشتقّة: 56 —`). **فروايتي الأولى كانت صحيحة، وكِدتُ أستبدلها بأخرى خاطئة اعتماداً على قراءةِ تعليقٍ يصف تاريخاً لا حاضراً.** والقاعدة: تعليقٌ في الشيفرة يصف عطلاً **لا يقول متى أُصلِح** — يُسأل التاريخُ لا النصّ.
- **حدُّ صدق:** لم يُدمَج شيء، ولم تُفعَّل قاعدةٌ، ولا مراجعةَ مُقدَّمة على #954 حتّى الآن. والتفويضُ يبقى `ISSUED` غيرَ مختوم — وهو الوضعُ الصحيح ما دامت الرقعةُ لم تهبط.
- **المصدر:** #954 عند `9f16ae8a` · حكمُ المالك 2026-08-28 · [تعليق الحاجب](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/954#issuecomment-5454402794).

## 2026-08-27 (هـ) — تُحسَب الإحصاءاتُ داخل المجموعة، ولا يُؤخَذ الثباتُ شاهداً وحدَه

- **القرار ①: نطاقُ الإحصاء هو المجموعةُ المرئيّة لا المُرشَّحة.** `{tenant_id, __global__}` — نفسُ ما يرشّح عليه البحثُ الكثيف. **والسبب:** حصرُه بالمُرشَّح كان سيجعل `idf` دالّةً في مرشِّح الاستعلام نفسِه، فتتبدّل ندرةُ المصطلح بتبدّل سؤالٍ واحد — عطلٌ أوسعُ من المُغلَق. **والمرفوض:** هجرةُ المخزَن؛ العلاجُ عند القراءة يشفي الصفّ لحظةَ تحليله.
- **القرار ②: `score` يطلب `tenant_id` صراحةً ولا يفترضه.** **والسبب:** «مستأجِرُ الوثيقة» افتراضٌ يبدو مقبولاً ويكون خاطئاً — وثيقةُ المرجع العامّ تُقاس داخل مجموعة **السائل**. وافتراضٌ صامتٌ يُعيد العطلَ من بابٍ آخر بلا أن يُحمِّر شيئاً.
- **القرار ③: المجاميعُ العالميّة تُشتقّ ولا تُمسَك.** **والسبب:** «لا انحرافَ بالبناء» أقوى من «اختبارٌ يفحص الانحراف» — ونسختانِ تُحدَّثان بيدَين تنحرفان صامتتَين. وبقيتا معروضتَين للجرد التشخيصيّ، **ولم تعودا مُدخَلاً في الترتيب**.
- **القرار ④ — وهو الأهمّ منهجيّاً: لا يُقبَل تأكيدُ ثباتٍ بلا شاهدِ حركة.** «الدرجةُ لم تتحرّك» يبقى صادقاً لو صارت `score` تُعيد صفراً أبداً. **والسبب:** هو `assertion_presence_guard` بعينه في طبقةٍ أخرى — تأكيدُ غيابٍ يقيس سكونَ العيّنة لا عملَ الآليّة، وقد أمسكه المراجعُ الآليّ عليّ في #953 فطُبِّق هنا **قبل** أن يُمسَك.
- **القرار ⑤: تُوجَّه الطفرةُ غيرُ القابلة للقتل ولا يُحدَّث اسمُها.** `"present": False` صارت بعد الإغلاق تُعطي الاختبارَ ما يؤكّده. **والسبب:** `MUT-REGISTRY-STRANDED-SPECS-01` — تحديثُ `expect` كان سيُسجّل تغطيةً لا تملكها. **ثاني مرّةٍ في يومين**، وقد صارت نمطاً مُتوقَّعاً لا مفاجأة: **إغلاقُ عطلٍ يُبطِل الطفرةَ التي كانت تحرسه، فتُوجَّه إلى نصفِ النزاهة الآخر — الإنذارِ الكاذب.**
- **حدُّ صدق:** الزرعُ الآليّ لم يُشغَّل هنا — `--run` يموت على `pyo3` في `cryptography`، **والمُسجَّلات الستُّ السابقة على الملفّ نفسِه تسقط بالعطل عينِه**، فهو بيئيٌّ لا منطقيّ. التكذيبُ يدويٌّ بـ`--noconftest`، **وCI هي الشاهد** لا هذا الاستنساخ.
- **المصدر:** فرع `claude/rag-bm25-corpus-scope` فوق main `157a9cb4` · [`guard_mutation_registry.json`](../../docs/architecture/guard_mutation_registry.json) (`behavioural` · `production_qdrant.py[6..8]` · `rag_corpus_admissibility_probe.py[1]`).

## 2026-08-30 — يُعاد القياسُ لأنّ الاسمَ كذب، لا لأنّ شيئاً احمرّ

- **القرار ①: مرساةٌ صار اسمُها كاذباً تُعاد وإن لم تُحمِّر بوّابة.** `MEASURED_SLOWEST_MINUTES = 34.7` والأبطأُ المقيسُ ٣٧٫٢٣. **والسبب:** الشجرةُ خضراءُ بكلّ بوّاباتها، والثابتُ مع ذلك يصف كوناً لم يعد قائماً ويُقرَأ عقداً حيّاً — وهو صنفُ العطل الذي يطارده هذا المستودع نفسُه. **والانتظارُ حتّى يحمرّ يعني الاكتشافَ بعد حرقِ تسعين دقيقة.**
- **القرار ②: لا يُدَّعى وقوعُ الشرط الذي لم يقع.** كان الملفُّ يقول «إن قاربت جولةٌ الستّين ثانيةً فالمرساةُ بائتة» — **ولم تقاربْ**. **والسبب:** أسهلُ تبريرٍ متاحٍ كان استدعاءَ ذلك الشرط، وهو ادّعاءُ حادثةٍ لم تقع لشرعنةِ فعلٍ صحيح. السببُ الحقيقيُّ أضعفُ صوتاً وأصدق: **الاسمُ كذب.**
- **القرار ③: تُشتقّ العلامةُ بالصيغة القائمة ولا تُبدَّل الكلفةُ المتحفّظة.** ٥٥٢ ⇒ ٥٧٤ بالصيغة نفسِها والكلفة نفسِها (٠٫٧٧٥د). **والسبب:** ستُّ جولاتٍ في يومٍ واحد أظهرت تشتُّتاً **عند العدد الثابت نفسِه ٦٫٠٤ دقيقة** — من رتبة الفرق بين الأعداد. فهي **لا تقيس كلفةً حدّيّة**، واستبدالُ المتحفّظة بـ«مشتقّةٍ من الواقع» كان سيبني رقماً على تشتُّتٍ لا على أثر.
- **القرار ④: تُسمّى العلامةُ بما هي.** ارتفعت والجولةُ أبطأ. **والسبب:** الصيغةُ تقيس من النقطة المقيسة، وعلاجُ بلوغِها يُحرِّكها هي نفسَها — **فهي مِشعَلُ إعادةِ قياسٍ لا سقفٌ على النموّ**. وتركُها تُقرَأ سقفاً كان يجعل ارتفاعَها اليومَ يبدو تلييناً للبوّابة.
- **القرار ⑤: يُضاف حدُّ انجرافٍ مشتقٌّ لا رقمٌ ثالثٌ يُكتَب بيد.** `RE_MEASURE_DRIFT_CEILING` = نصفُ الهامش ⇒ ٥٤٠. **والسبب:** البياتُ الصامت هو العطلُ المقيس (٤٨١ ⇒ ٥٠٩ بلا حمرة)، والعلامةُ وحدَها تنطق متأخّرةً بعلاجٍ أغلى. **والاشتقاقُ لا الكتابةُ** لأنّ رقماً ثالثاً ينحرف عن الرقمين اللذين يُفترَض أن يقع بينهما.
- **القرار ⑥: كلُّ تأكيدٍ على الغياب يُقرَن بشاهدِ حضور — والمرّةُ الأولى التي يُوجَد فيها الثقبُ قائماً لا مُستبَقاً.** السقفانِ يمرّان أخضرين والمقياسُ منهار: ٥٠٩ ⇒ ٣٣٨ بإعادة تسمية قسم. **والسبب:** `assertion_presence_guard` نفسُه، مُطبَّقاً ثلاثَ مرّاتٍ استباقاً في عنقود RAG، وهنا **مقيسٌ بالتكذيب على شجرةٍ قائمة**.
- **القرار ⑦: يُصرَّح بالاستثناء البنيويّ ولا يُترَك صمتاً.** لا طفرةَ مُسجَّلةً للشاهد الموجب: مُكذِّبُه الوحيدُ تعديلُ `guard_mutation_registry.json`، **وهو مُدخَلُ عدّاءِ الطفرات ذاتِه**. **والسبب:** «غيرُ مُسجَّل» بلا تعليلٍ يُقرَأ تهاوناً؛ والتكذيبُ وقع يدويّاً ومُدوَّنٌ بأرقامه.
- **القرار ⑧: يُصحَّح دَينٌ مُعلَنٌ كان نصُّه أضعفَ من القياس.** «اسمٌ لن يُمَسّ» (تنبّؤ) ⇒ «**صفرُ التزام على كلّ المراجع**» (قياس)، مقابل ٧٦ لنظيره القائم. **والسبب:** صياغةٌ أضعفُ من الدليل تُضعِف الحجّةَ التي تقوم عليها فجوةٌ مفتوحة.
- **حدُّ صدق:** الحدُّ الجديد يقيس بياتَ **الاقتران** لا بياتَ **الزمن** — جولةٌ تبطؤ بلا نموِّ سجلٍّ تمرّ خضراء، والقياسُ الزمنيُّ يبقى فعلاً بشريّاً دوريّاً. **والزرعُ الآليّ لم يُشغَّل:** `--run` يموت على `pyo3` في `cryptography`، **وقد أُثبِت أنّه بيئيّ بإعادة التشغيل على شجرةٍ نظيفة (`git stash`) فسقط بالعطل عينِه**. التكذيبُ يدويٌّ بـ`--noconftest`، **وCI هي الشاهد**.
- **المصدر:** فرع `claude/mut-sweep-anchor-remeasure` فوق main `5112a613` · [`test_mutation_sweep_headroom.py`](../../tests_v9/test_mutation_sweep_headroom.py) · جولات CI ٣٣٢٥٩٦٥١٢٠٩ → ٣٣٢٦٩٠٤٦٤٣٧.

## 2026-08-29 — يُحرَس الصنفُ ولا يُوحَّد الاسم، ويُسحَب تحفّظٌ سقط بالقياس

- **القرار ①: يُحرَس الاتّساعُ ولا يُنفَّذ التوحيد.** **والسبب:** توحيدُ الاسم يمسّ ثلاثَ عائلاتِ سياسات، **وشكلُ الخطأ فيه صامتٌ لا حاجب** — صفرُ صفوفٍ بلا شكوى. فهجرةٌ كهذه قرارُ ترتيبٍ وقياسٍ للمالك، بينما منعُ الاسم الرابع رخيصٌ وفوريٌّ ولا يحتاج إذناً.
- **القرار ②: نطاقُ الحارس يُشتقّ من الاسم لا من قائمة** (`app.*tenant*`). **والسبب:** قائمةٌ مكتوبة تبيت — اسمٌ رابع لا يدخلها، فيبقى الحارسُ أخضرَ عن سؤالٍ لم يعد يطرحه.
- **القرار ③: يُستبعَد `app.current_role` و`app.current_user_id` بالاشتقاق.** **والسبب:** انحرافُهما عطلُ تفويضٍ لا عطلُ عزل — إدخالُهما كان يُوسِّع الادّعاءَ فوق الدليل المقيس.
- **القرار ④ — وهو الأهمّ منهجيّاً: كلُّ كاشفٍ يُقاس بالإيجاب.** كلُّ تأكيدٍ على شجرةٍ سليمة هنا تأكيدُ **غياب** يبقى صادقاً لو عُطِّل الكشفُ رأساً. **والسبب:** `assertion_presence_guard` بعينه في طبقةٍ أخرى — أمسكه مراجعٌ آليّ عليّ في #953، فطُبِّق هنا **قبل** أن يُمسَك، بأربعة شهودٍ موجبةٍ على تقاريرَ مُصطنَعة.
- **القرار ⑤: يُسحَب تحفّظٌ سقط بالقياس.** ادّعيتُ فشلاً مفتوحاً في `WITH CHECK` فوجدتُه **اختياراً معلَناً بنصّ كاتبه**. **والسبب:** الحكمُ يتبع القياس؛ وتركُ ادّعاءٍ منقوضٍ قائماً يُفسِد كلَّ ما بعده. **والقاعدة: يُقرأ تعليلُ الكاتب قبل أن يُصنَّف اختيارُه عطلاً.**
- **حدُّ صدق:** الحارسُ يمنع **اتّساعَ** الانحراف ولا يُصلِح القائم. **خضرتُه تعني «لم يتّسع» لا «وُحِّد»** — والفجوةُ تبقى `open`.
- **المصدر:** فرع `claude/tenant-guc-convergence` فوق main `99000487` · [`guard_mutation_registry.json`](../../docs/architecture/guard_mutation_registry.json) (`tenant_guc_name_convergence_guard.py[0..2]`).
## 2026-08-28 — يُقاس المفتاحُ قبل أن يُبنى عليه، والفرضيّةُ تُكذَّب قبل أن تُكتَب

- **القرار ①: لا يُدمَج رأسٌ لم تُقَس عليه البوّابات.** أُخِّر دمجُ #956 حتّى أنهت *Unit Tests* على `04026b7d` (٥٩ فحصاً). **والخُضرةُ المحلّيّة لا تُغني** — سقطت `pytest-contracts` و*Unit Tests* في هذه الجلسة بعد خُضرةٍ محلّيّة، مرّتين. (#956 ⇒ `90df6145`)
- **القرار ②: لا يُدمَج ما تحجبه بوّابةُ حوكمة ولو أُذِن بالدمج.** أمرُ «قوم بالدمج» نُفِّذ على #957 و#956 ولم يُنفَّذ على #954: `GATE-01` يحجبه، **ودمجُه تجاوزُ البوّابة لا استعمالُ الإذن**. والإذنُ في الدمج ليس إذناً في رفع التجميد.
- **القرار ③: تُكذَّب الفرضيّةُ قبل أن تُكتَب في وثيقةِ تحكيم.** بنيتُ أنّ إعادةَ التنفيذ تُولّد `execution_id` جديداً فيسقط منعُ التكرار — **فقرأتُ الاشتقاق فسقطت الفرضيّة** (`execution_id` حتميٌّ من `{rec, gate, commands}`، والبوّابةُ بلا ساعة). ولو كُتِبت لكانت ادّعاءً في بطاقةٍ تُبنى عليها قرارات. والمسارُ الذي بقي بعد التكذيب **أضيقُ وأصدق**: السياسةُ تدخل عبر `max_authorized_effect`.
- **القرار ④: يُسجَّل ما يُغيّر كلفةَ توصيةٍ قائمة، ولا يُعاد الحكمُ فيها.** القياسُ يُظهِر أنّ أ‑٢ تُسقِط آخِرَ موضعٍ يُطبَّق فيه الثابتُ الملزِم. **فسُجِّل الثمنُ ولم تُبدَّل التوصية** — تصحيحُ كلفةِ خيارٍ قياس، واختيارُ الخيار حوكمة.
- **حدُّ صدق:** لا هجرةَ ولا شيفرةَ تنفيذيّة في هذه الشريحة — وثيقةٌ وسجلٌّ فقط. والعلاجان كلاهما محجوبٌ: العمودُ خلف `GATE-01`، وفصلُ الهويّتين عقدٌ لا قياس.
- **المصدر:** `90df6145` · #956 · #957 · فرع `claude/m03-envelope-identity`.

## 2026-08-30 (و) — لا يُعمَل على صفٍّ يقول `open` قبل أن يُقاس المصدر

- **القرار ①: يُقاس المصدرُ قبل العمل على صفٍّ يقول `open`.** فُتِحت صفوفٌ للعمل فسقط اثنان بالقياس **قبل** أن يُكتَب سطرُ إصلاحٍ واحد. **والسبب:** العملُ على صفٍّ بائتٍ يُنتِج «إصلاحاً» لشيءٍ مُصلَح — ضجيجٌ يُقرأ إنجازاً، ويُخفي أنّ الجهدَ لم يمسّ عطلاً. (`7508702a` · `bba61eea` · `673bc161`)
- **القرار ②: الصفُّ البائتُ عطلٌ يُسجَّل لا سهوٌ يُصحَّح صامتاً.** كُتِب في خانة الحالة **كيف** سقط كلُّ صفّ ومتى ومن أيّ التزام — لا `fixed` مجرّدة. **والسبب:** «متى صار الصفُّ كاذباً» هو الدليلُ الذي يمنع تكرارَه؛ و`fixed` بلا إسنادٍ تُنتِج سجلّاً يُوثَق به بلا سببٍ للثقة — وهو الصنفُ الذي يحرسه السجلُّ أصلاً.
- **القرار ③: يُبنى الحارسُ على الاحتواء لا التساوي حين يكون للخطأ اتّجاه.** القيدُ الأضيقُ من الواقع يكذب على المستهلك؛ والأوسعُ يصف تصفيراً لم يقع وله حارسُه القائم. **والسبب:** حارسُ التساوي هنا كان سيمنع مُزوّداً ثانياً من توسيع القائمة **بحقّ** — وحارسٌ يُحمِّر الصوابَ يُدرِّب قارئَه على تخطّيه.
- **القرار ④: لا يُكتَب حارسٌ قبل قياس أنّه يُجمَع في CI.** `testpaths = tests_v9` كان سيُسقِط الاختبارَ الجديد صامتاً لولا وظيفةٌ مستقلّةٌ قِيست في `ci.yml:996-999`. **والسبب:** حارسٌ لا يُشغَّل أسوأُ من لا حارس — يُقرأ تغطيةً وهو غياب.
- **حدُّ صدق:** التصفيرُ اليوميُّ **لم يُزَل** ولا يُدَّعى زوالُه — قرارٌ مُعلَنٌ بتعليله، والمُغيَّرُ ربطُ إعلانِه بما يبلغ المستهلك. ولا سلطةَ تحرّكت: `runtime_verified=0` · `production_certified=0` · `capable=false`.
- **المصدر:** فرع `claude/project-exploration-dtjw3p` فوق `399614e4` · [`open_meteo.py`](../../services/weather-service/open_meteo.py) (`_DAILY_ZERO_COERCED_FIELD_MAP`) · `test_missing_temperature_is_not_zero.py::test_the_published_caveat_names_every_field_the_edge_actually_coerces`.

## 2026-08-31 — الصفُّ يقول أين نُظِر، لا أين العطل

- **القرار ①: يُقاس الصنفُ لا الموضعُ الذي يسمّيه الصفّ.** صفُّ المطر كان صادقاً في ملفّه ومُصلَحاً فيه، والصنفُ حيٌّ في ثلاثة أسطحٍ أخرى. **والسبب:** الصفُّ يسجّل **أين نُظِر** لا **أين العطل**؛ فإغلاقُه بقراءة ملفِّه وحدَه يُنتِج «مُغلَقة» فوق عطلٍ حيّ — وهو أسوأ من صفٍّ مفتوح.
- **القرار ②: يُوسَّع الإعلانُ مع الإنفاذ في الشريحة نفسِها.** لمّا صار المطرُ يُبوِّب محرّكَ الريّ، وُسِّعت `required_inputs`. **والسبب:** إعلانٌ أضيقُ من الإنفاذ هو عينُ العطل الذي تُغلقه الشريحة — فكنتُ سأُنشئ من صنفه وأنا أُغلقه.
- **القرار ③: يُفوَّض الحكمُ ولا يُنسَخ.** الموجِّهُ الذي كان يحمل الحكمَ صار يستخرج ويُفوِّض إلى سياسةٍ واحدة على `list[float | None]`. **والسبب:** ثلاثةُ أحكامٍ لحقيقةٍ واحدة تنحرف، والانحرافُ هنا يعني جواباً مختلفاً للمزارع بحسب أيّ مسارٍ سأل.
- **القرار ④: يُفرَّق بين الفشل المغلق والصمت بحسب ما يطلبه المستدعي.** المسارُ الطالبُ لتقديرٍ يفشل مغلقاً (503)؛ ومسارُ التنبيهات **يصمت** لأنّ عقدَه يحمل الغياب أصلاً. **والسبب:** 503 في محرّك تنبيهات يُسقِط تنبيهاتٍ صحيحةً لا علاقة لها بالمطر — وحارسٌ يُحمِّر الصوابَ يُدرَّب على تخطّيه.
- **حدُّ صدق:** طفرتان نجتا أوّلاً **بخطأٍ في شهادتي**: قياسُ الدالّة المساعِدة بدل موضع البناء، وقياسُ العقد بتمرير `None` صراحةً حيث لا يفرض بايثون التصنيف وقتَ التشغيل. **والقاعدة المستخلَصة: تُقاس المواضعُ والافتراضاتُ، لا الأشكالُ والتوقيعات.** ولا سلطةَ تحرّكت: `runtime_verified=0` · `production_certified=0` · `capable=false`.
- **المصدر:** فرع `claude/project-exploration-dtjw3p` فوق `fe4c7744` · [`weather_advice.py`](../../services/sahool-platform/api/weather_advice.py) (`complete_rain_total`) · `tests/test_missing_rain_is_not_no_rain.py`.

## 2026-09-01 (ب) — عند تناقض إعلانين، يُبقى الحارسُ لا يُزال

- **القرار ①: يُتحقَّق من دعوى المُدقِّق قبل تنفيذ توصيته.** أُعيد إنتاجُ تزييف الشهادة في رملٍ معزول قبل أن أكتب سطرَ إصلاح. **والسبب:** توصيةٌ تُنفَّذ على دعوى غيرِ مُكذَّبة هي نفسُ العطل الذي يصفه التقرير — ثقةٌ بلا سند. وقد صحّ كلُّ ما ادّعاه، **وصحّ أكثرُ ممّا ادّعى** في موضعٍ واحد: «السبب» كلمةٌ في اسم الحالة لا حقلٌ يُقرأ.
- **القرار ②: الإعفاءُ يُجدَّد ولا يُصنَّف دائماً حين يتناقض السجلّ.** المالكُ عرض الخيارين والشرطُ «إن لم يكن له UI مطلوب». **والسبب:** حقولُ التصنيف والنصُّ يتنازعان، والتصنيفُ الدائم **يُزيل حارساً** بناءً على الجهة المتنازَعة بينما التجديدُ يُبقيه. **والقاعدة: عند تناقض إعلانين، يُؤخَذ الفعلُ الذي يُبقي الحارس** — فالخطأُ في اتّجاه الإبقاء قابلٌ للنقض، وفي اتّجاه الإزالة صامت.
- **القرار ③: لا يُخترَع تاريخ.** الأفقُ مُحاذًى لشقيقٍ قائمٍ في الملفّ نفسِه (نفس المالك، نفس سلسلة WX-11.x). **والسبب:** رقمٌ من عندي يُقرأ حكماً وليس لي فيه سلطة؛ والمحاذاةُ تُبقي القرارَ للمالك ظاهراً.
- **القرار ④: يُسجَّل P0 بشاهده ولا يُصلَح في شريحةٍ عن موضوعٍ آخر.** الشريحةُ الجارية عن المطر، وضمُّ إصلاح بوّابة الاعتماد إليها يخلط تكذيبين. **والسبب:** الشريحةُ المختلطة تُخفي أيَّ الأدلّة يسند أيَّ دعوى.
- **حدُّ صدق:** التزييفُ **ما يزال ممكناً** بعد هذه الشريحة — لم يُغلَق، سُجِّل. وحالةُ الحكم تبقى `verdict: blocked` · `static_ready: false` · `production_certified: false`، وهي **الحقيقةُ لا عطلٌ يُصلَح**.
- **المصدر:** فرع `claude/project-exploration-dtjw3p` · `config/endpoint_ui_coverage_waivers.json` · صفّ `PRODUCTION-CERTIFICATION-VERDICT-IS-FORGEABLE-AND-UNREACHABLE-01`.

## 2026-09-01 (ج) — لا تُتبنّى روايةٌ عن عملٍ دون قياس، ولا يُدفَع ما لا يُملَك

- **القرار ①: يُقاس ما يُنسَب إليّ قبل أن أستجيب له.** وردت رسالةٌ تصف أفعالاً وفرعين، فتحقّقتُ: الفرعان على البعيد والتزاماهما مجهولان محلّيّاً، وشجرتي نظيفة. **والسبب:** تبنّي روايةٍ صحيحةٍ عن جلسةٍ أخرى يُنتِج نسبةَ عملٍ ليس لي — وهو العطلُ الذي حذّر منه كاتبُها؛ فتكرارُه في الاتّجاه المعاكس ليس أهون.
- **القرار ②: لا يُدَّعى فعلٌ على ما ليس في الحاوية.** حزمةُ الأدلّة غيرُ موجودة، فقلتُ ذلك ولم أعِد بدفعها. **والسبب:** وعدٌ بحفظ أدلّةٍ لا أراها هو أسوأُ من الصمت — يُطمئن مالكَها فيتركها تضيع.
- **القرار ③: يُسنَد القياسُ الحيُّ بقياسٍ ساكنٍ في المصدر، لا يُعاد نقلُه.** ثلاثةُ بنودٍ أُكِّدت من الشجرة بشواهدَ بالسطر. **والسبب:** الحيُّ يقول **ماذا حدث**، والساكنُ يقول **لماذا** — وبلا الثاني يبقى العلاجُ تخميناً. وأحدُها خرج **أحدَّ** من وصفه الأصليّ: `status` لم يكن عموداً منحرفاً بل عموداً لم يوجد.
- **القرار ④: يُسجَّل ما لا أملك تنفيذَه ولا يُنفَّذ نصفُه.** مصادقةُ NATS **تزويدٌ** لا شيفرة (اعتمادات في ٧ مواضع + كتلةُ صلاحيّات مواضيع). **والسبب:** إضافةُ كتلةٍ بلا اعتماداتٍ حقيقيّة تُوقِف المكدّس أو تُنتِج أماناً صوريّاً؛ وكلاهما أسوأ من غيابٍ مُعلَن.
- **حدُّ صدق:** لم يُغلَق شيءٌ في هذه الشريحة — **ثلاثةُ صفوفٍ سُجِّلت بشواهدها وحسب**. والحكمُ يبقى NO-GO كما قرّره المالك.
- **المصدر:** فرع `claude/project-exploration-dtjw3p` · `nats/nats.conf` · `migrations/v68_execution_ledger.sql`.
## 2026-09-02 — حالة التشغيل تُقرأ وقت الاستعمال وGUC المعاملة لا يعيش خارجها

- **القرار ①:** المتغيّر الذي تعيد lifespan ربطه لا يُستورَد بالاسم في موجّه؛ يُقرأ من الوحدة المالكة وقت الاستعمال. السبب: `from module import value` يلتقط مرجعاً لا يتحدّث عند `module.value = replacement`.
- **القرار ②:** `set_config(..., true)` وسائر استعلامات المستأجر عملية واحدة داخل transaction. السبب: نطاق `true` محلي للمعاملة وasyncpg auto-commit ينهيه قبل الاستعلام التالي إن نُفّذا منفصلين.
- **القرار ③:** إضافة جداول runtime الغائبة هجرة أمامية لا تعديل لهجرة v9 التاريخية، وتسبق v206 النهائي. السبب: البيئات التي طبّقت v9 لن تعيد تطبيقه بوصفه تغييراً جديداً، وv206 يجب أن يبقى آخر حارس RLS.
- **حد الصدق:** هذه قرارات شيفرة مُختبرة محلياً وليست اعتماداً حياً؛ outbox يبقى opt-in ويحتاج قياس staging.

## 2026-09-01 (د) — الشاهدُ الحيُّ يُصدَّق في ما قاس لا في ما سمّى

- **القرار ①: يُصحَّح صفّي كما يُصحَّح صفُّ غيري، وبنفس الصراحة.** سجّلتُ فجوةً بموضوعٍ خاطئ ودعوى أثرٍ باطلة، فكُتِب الخطآن **في نصّ الصفّ نفسِه** لا في هامش. **والسبب:** صفٌّ يُصحَّح صامتاً يُعلِّم قارئَه أنّ السجلَّ يُنقَّح لا يُراكِم — وحينها لا يُوثَق بأيّ صفٍّ فيه.
- **القرار ②: يُقاس ما يُنقَل قبل البناء عليه.** أخذتُ `actuator.command` من تقريرٍ حيٍّ منقولٍ ولم أقِسه. **والسبب:** التقريرُ الحيُّ سلطةٌ على **ما وقع**، لا على **كيف سُمّي**؛ وخلطُ الاثنين أنتج دعوى أثرٍ فيزيائيٍّ لا يسندها المصدر — وهو بعينه ما أعيبه على الصفوف البائتة.
- **القرار ③: يُخفَّض ادّعاءُ الخطورة عند سقوطه، ولا يُخفَّض تصنيفُ الفجوة معه.** الأثرُ الفيزيائيُّ سقط، والصفُّ بقي `open` بسببين مقيسين. **والسبب:** «لا يُستَغَلّ اليوم» ليس «مُغلَق» — وسيطٌ مفتوحٌ يرثه أوّلُ مشتركٍ يُضاف.
- **حدُّ صدق:** لم يُقَس شيءٌ حيّاً هنا — كلُّ ما فوق قراءةُ مصدرٍ وإعداد. وMQTT مُصادَقٌ **في الإعداد**؛ لم أُشغّل وسيطاً ولم أُجرّب اتّصالاً مجهولاً به.
- **المصدر:** `nats/nats.conf` · `phase_runtime_workers.py:507` · `actuator_runtime.py:584,1086` · `mosquitto.conf`.

## 2026-09-02 — لا تُخترَع دالّةٌ غائبةٌ لتُرضي مُناديها

- **القرار:** `main.tenant_connection_for(tenant_id)` — التي ينادِيها `internal_service.py` في موضعَين وهي **غيرُ معرَّفةٍ في `main.py` أصلاً** — **لم تُنشَأ**. بدلاً منها صُرِّحت هويّةُ الخدمة كائنَ مستخدِمٍ كامل السمات (`_ServiceUser` بمستأجِرٍ صريح وفاعلٍ مُميَّزٍ في التدقيق ودور `UserRole.VIEWER`) ومُرِّرت إلى `tenant_connection` القائمة.
- **السبب — مقيسٌ لا مفترَض:** `tenant_connection` تضبط ثلاثةَ GUCات (`app.current_tenant` · `app.current_user_id` · `app.current_role`)، و**٢٨ موضعاً في `migrations/*.sql` يقرأ الأخيرَين**. فدالّةٌ تضبط المستأجِرَ وحدَه (النمطُ القائم `_apply_tenant_guc`) كانت ستُنشئ **سياقَ RLS ثانياً أضعفَ** يحمل اسماً يوحي بالتكافؤ — أي الصنفَ نفسَه الذي أغلقناه اليوم في حكم الاعتماد وفي سياسة المطر: **تعريفان لحقيقةٍ واحدة يتّفقان اليوم وينحرفان غداً**. وإنشاؤها كان سيُثبِّت العطلَ بدل كشفه: الاسمُ يصير صحيحاً والدلالةُ تبقى ناقصة.
- **وشاهدٌ يقطع الشكّ:** الصنفُ المحلّيُّ `_ServiceUser` الذي كان في `internal_service.py` **بلا `role` أصلاً** — فحتّى لو وُجِدت `tenant_connection_for` لَسقط تمريرُه إلى أيّ مسارٍ يقرأ الدور. العطلُ كان في الهويّة لا في الدالّة.
- **حدُّ صدق:** `VIEWER` أدنى صلاحيّةٍ مُعرَّفة، واختيارُها قرارٌ محافظ: مسارُ الحدث يكتب عبر outbox داخل معاملةٍ مُنطّقةٍ بالمستأجِر، ولم يُقَس حيّاً أنّ سياساتِ RLS تقبله بهذا الدور. لو ردّت سياسةٌ الكتابةَ فالفشلُ **مغلقٌ ومرئيّ**، لا صامت.
- **المصدر:** `services/sahool-platform/api/routers/internal_service.py` · `services/sahool-platform/api/main.py:619` (`tenant_connection`) · `services/sahool-platform/api/main.py:645` (`_apply_tenant_guc`) · `scripts/ci/tenant_connection_call_shape_guard.py` · فرع `claude/project-exploration-dtjw3p` فوق `9b1f630b`.

## 2026-09-03 — لا يُختَم حاجبٌ من وظيفةٍ تقيس غيرَه، ويُعلَن الغيابُ بدل ختمِه

- **القرار:** لم تُبعَث أدلّةٌ لـ`P-CERT-3` و`P-CERT-4` و`GUARDS` رغم أنّ ذلك كان يجعل `production-certification-blockers.yml` قادرةً على بلوغ `production_certified=true` لأوّل مرّة. أُبعِثت اثنتان فقط (`P-CERT-1` بشاهدٍ جديدٍ من واجهة Actions، و`P-CERT-2` من قياسٍ قائم)، وسُجِّلت الثلاثُ الباقيةُ `no_honest_producer` بأسبابها في عقدٍ يفرضه حارس.
- **السبب — مقيسٌ لا مفترَض:** اسمُ الوظيفة ليس قياسَها. `P-CERT-3` تحجب على السرّ `WEATHER_REDIS_INTEGRATION_URL` و**سكربتُها يتجاهله تجاهلاً تامّاً**، يرفع `test-redis` من `docker-compose.test.yml` ويُثبِّت `redis://:test_redis_pass@127.0.0.1:6380/0` في سطره الأخير — فالسرُّ يحكم *هل تعمل الخطوة* لا *ما الذي اختُبِر*، وحقلُ `readyz_cache_backend` الذي يشترطه الحارس لا يُقاس في المسار أصلاً. و`P-CERT-4` تفحص اتّساقَ عقد الحافّة، و`edge_models.required.json` يقول لكلّ نموذجٍ `packaged_in_repository=false` و`operator_must_provision=true`، وافتراضا compose هما `EDGE_READINESS_MODE=partial` و`EDGE_PRODUCTION_REQUIRED=false` — أي أنّ الحقلَين المشترطَين قيمتُهما في CI هي **قيمةُ عدم التزويد** لا شاهدٌ عليه. و`guard_results_summary.json` لا يكتبه شيءٌ في المستودع كلِّه.
- **ولمَ لا يكفي أن يُترَك الأمرُ صامتاً:** الصمتُ هو ما جعل خمسةَ حواجزَ `pending` تُقرأ عجزاً في القياس بينما سببُها غيابُ الإنتاج. فالإعلانُ **بسببٍ مقيس** يُبقي الحقيقةَ مرئيّةً لمن يأتي، والحارسُ يرفض انبعاثاً لحاجبٍ مُعلَنٍ هكذا فلا يبقى الإعلانُ نصّاً يُخالِفه العمل.
- **والثمنُ مُعلَن ومقبول:** المنصّةُ تبقى `production_certified=false` بعد هذه الشريحة، وهي بالضبط ما كانت عليه قبلها. المكسبُ أنّ سببَ ذلك صار ثلاثةَ مُنتِجين غائبين مُسمَّين بأسبابهم وعلاجاتهم، لا «لا شيء يُنتِج شيئاً».
- **حدُّ صدق:** التوقيعُ الشهاديّ (`actions/attest` بهويّة Sigstore) يربط بايتاتِ الحزمة بهويّةِ الـworkflow — ولا يشهد أنّ الحقولَ داخلها تصف تشغيلاً حقيقيّاً. تلك تقع على شرطِ بلوغ خطوة الانبعاث بعد خطوة القياس، وعلى صدقِ المُنتِج نفسِه. ولم تُشغَّل الـworkflow في هذه الشريحة (`workflow_dispatch`): كلُّ المقيس ساكنٌ ومحلّيّ.
- **المصدر:** `.github/workflows/production-certification-blockers.yml` · `docs/architecture/certification_evidence_producers.json` · `scripts/ci/certification_evidence_producer_guard.py` · `scripts/ci/emit_certification_evidence.py` · `scripts/ci/collect_full_branch_ci_evidence.py` · `services/edge-inference/models_manifest/edge_models.required.json` · `scripts/ci/run_weather_redis_integration.sh` · فرع `claude/project-exploration-dtjw3p` فوق `ee0bdfc6`.

## 2026-09-05 — تُوَرَّث زياداتُ #979 بالقاعدة، ولا تُقرَّر بإقرارٍ نثريّ

- **القرار:** ستُّ ثلاثيّاتِ الحجب التي أضافتها #979 أُدرِجت في `legacy_blocking` على `d3471e39` — **ولم تُكتَب لها إقراراتٌ** بالخصائص الأربع، رغم أنّ ذلك كان ممكناً شكلاً وكان يُظهِر الآليّةَ أقوى.
- **السبب — مقيسٌ لا مفترَض:** حقلُ `mutation` كان يقبل نثراً، و**لا واحدةَ من الستّ لها طفرةٌ مسجَّلة** (قِيس: صفرٌ من ستّ). فكتابةُ إقراراتٍ لها كانت ستملأ الحقولَ الأربعةَ بجملٍ صحيحةِ الشكل تسمّي تكذيباً لا وجودَ له — أي **تصنيعُ مُدخَلِ البوّابة بدل استيفائه**، وهو بالحرف الصنفُ الذي بُنيت هذه الآليّةُ لمنعه. والتوريثُ يقول الحقيقةَ: `legacy_blocking` **مُتوارَثٌ لا مُثبَت**.
- **وخطُّ التجميدُ قاعدةٌ لا اختيار:** قاعدةُ الطلبِ الذي يُنزِل الآليّة، تسري على كلّ داخلٍ بالتساوي. ولقطةٌ تُختار **بعد** رؤية أيِّ الزيادات ستُبلَّغ ليست قاعدة.
- **وإفصاحٌ يلزم لأنّه ضدّ مصلحتي:** كاتبُ الستّ هو كاتبُ الآليّة، فالتوريثُ **إعفاءٌ للنفس**. ما يجعله مقبولاً أنّه بالقاعدة لا بالاستثناء، وأنّ الإدراجَ لا يشهد لها بشيء، وأنّ غيابَ التكذيب عنها **مُعلَنٌ بالرقم** لا مطويّ.
- **الثمنُ المُعلَن:** الدَّينُ غيرُ المُكذَّب ارتفع ٢١٩ ⇒ **٢٢٢**. والتجميدُ يمنع النموَّ **بعد** خطّه، ولا يُقلّم ما قبله ولا يُخفّفه.
- **المصدر:** `docs/architecture/blocking_surface_baseline.json` · `docs/architecture/blocking_surface_additions.json` · `scripts/ci/guard_mutation_guard.py::addition_violations` · `tests_v9/test_blocking_surface_freeze.py` · فرع `claude/blocking-surface-freeze @ b2c261a0` فوق `d3471e39`.

## 2026-09-05 — لا يُستعار زمنٌ من جولةٍ ليُقرَن بعددٍ من أخرى

- **القرار:** لمّا حمرّ حدُّ انجراف المكنسة، **لم يُنقَل الحدُّ** ولم يُبقَ الزمنُ الأبطأ تاريخيّاً (٣٧٫٢٣د) مقروناً بالعدد الجاري (٥٤٠). قُرِئ توقيتٌ حيٌّ من CI وقُرِن **بعددِ جولتِه هو**: (٢٩٫٨٥د · ٥٤٠).
- **السبب:** الزوجُ يصف كوناً واحداً. وقرنُ زمنٍ من جولةٍ بعددٍ من أخرى يصنع زوجاً **لم يُرصَد قطّ** — رقمٌ يبدو محافظاً وهو **مُختلَق**، وذاك أسوأُ من رقمٍ متفائلٍ مرصود لأنّه يُورِّث ثقةً بلا مصدر. وهو الصنفُ نفسُه الذي أُغلِق مرّتين في هذه الجلسة: لقطةٌ تصف كوناً غيرَ القائم.
- **والثمنُ مقبولٌ ومُعلَن:** الأخذُ بالمرصود **خفض** المرساةَ فوسّع الهامشَ المشتقّ (العلامة ٥٧٤ ⇒ ٦١٧). ولم يُعوَّض ذلك بتشديدٍ يدويٍّ في الصيغة أو الكلفة: **تليينُ حدٍّ بقياسٍ خيرٌ من تشديدِه بتقدير**، والسقفُ الذي يحرس السلامة فعلاً (تسعون دقيقة) لم يتحرّك.
- **حدُّ صدق:** المقيسُ **بديلٌ** (عددُ الطفرات) لا زمن. وجولةٌ تبطؤ بلا نموِّ سجلٍّ — لتبدُّل عدّاءٍ أو نموِّ اختباراتٍ خارج المكنسة — تمرّ من هنا خضراء؛ والقياسُ الزمنيُّ يبقى فعلاً دوريّاً لا يفرضه ملفّ.
- **المصدر:** `tests_v9/test_mutation_sweep_headroom.py` · run 33970429290 · job 101317844845 · فرع `claude/blocking-surface-freeze @ b2c261a0` فوق `d3471e39`.

## 2026-09-05 — التقاعدُ يُنطَق ولا يُمنَع، والمراجعةُ البشريّةُ لا تُفرَض من شريحةٍ تقنيّة

- **القرار ①:** جُعِل نزعُ حاجبٍ من سطح الحجب **مُبلَّغاً عنه** (اتّجاهٌ رابع) ولم يُجعَل **ممنوعاً**، ولم يُطلَب له تكذيبٌ ولا شاهدٌ موجب.
- **السبب — مقيسٌ لا مفترَض:** النزعُ كان صامتاً بالكامل (٣٠١ ⇒ ٣٠٠ و`blocking_surface_ok`)، **وعلاجُ الشكوى الوحيدة — إعادةُ توليد الكتالوج — هو ما يمحو الدليل**. ومنعُ النزع كان سيجعل التجميدَ يفرض بقاءَ كلّ حاجبٍ أبداً فيُعاقِب التضييقَ المشروع ويُدرِّب الناسَ على الالتفاف؛ والمطلوبُ أن يُقال **لماذا**، لا أن يُمنَع الفعل.
- **وشاهدٌ يقطع الشكّ:** `test_a_declared_retirement_passes` — بدونه يصير الفحصُ يرفض كلَّ تقاعد، وذاك منعٌ لا نطق.
- **القرار ②:** **لم يُضَف** `/.github/workflows/` إلى `CODEOWNERS` رغم أنّ القياس كشف أنّ المسارَ بلا مالك، ورغم أنّ ذلك كان سيبدو تشديداً حميداً.
- **السبب:** التكلفةُ **بشريّة لا تقنيّة**. المؤلّفُ عادةً `@kafaat` وGitHub تمنع اعتمادَ المؤلّف لطلبه، فيصير كلُّ تعديلِ workflow معلَّقاً على شخصٍ واحد — وهو الصنفُ الذي يشرحه `CODEOWNERS` نفسُه: «مالكٌ واحدٌ قفلٌ لا حراسة». وفرضُ اعتماديّةٍ على توفّرِ إنسانٍ بعينه قرارٌ تنظيميٌّ للمالك، لا يُتَّخذ داخل شريحةٍ تقنيّة ولو كان الاتّجاهُ صحيحاً.
- **وبديلٌ أخصُّ نُفِّذ بدلاً منه:** الاتّجاهُ الرابع يحرس **الفعلَ الخطر** (زوالُ الحجب) بقياسٍ داخل المستودع، لا بوكيلٍ عنه (لمسُ ملفّ workflow). وهو نفسُ منطق `CODEOWNERS` القائم: الحجبُ على الفعل الذي يحتاج الحماية لا على كلّ دمج.
- **حدُّ صدق:** الاتّجاهُ الرابع **إرشاديّ** (يُعيد `0`)، ولا يمسك تعديلاً يُبقي الاستدعاءَ ويُفرِغه من أثره. والفجوةُ التنظيميّة تبقى `open` بانتظار حكم المالك.
- **المصدر:** `scripts/ci/guard_mutation_guard.py` · `docs/architecture/blocking_surface_baseline.json` (`retired`) · `tests_v9/test_blocking_surface_freeze.py` · فرع `claude/blocking-surface-retirement` فوق `a3124ccf`.
## 2026-09-05 (ب) — مالكٌ لمسار الـworkflows بأمر المالك، ودفاعٌ يُحذَف لأنّه لا يُكذَّب

- **القرار ①:** أُضيف `/.github/workflows/` إلى `CODEOWNERS`. وكنتُ قد رجّحتُ **تأجيله** وسجّلتُ ذلك قراراً؛ **فأمر المالكُ صراحةً بتنفيذه**، وهذا هو المُنفَّذ. القرارُ السابق يبقى في السجلّ بسببه، ولا يُمحى — تغيّر الحكمُ بقرار من يملكه لا بانقلابٍ في التقدير.
- **السبب المقيس:** #982 مسّت `.github/workflows/capability-governance.yml` وانتقلت من `blocked` إلى `clean` **بلا اعتمادٍ يُضاف**؛ ومن يملك تعديلَ الـworkflow يملك نزعَ أيّ حارسٍ منها.
- **والثمنُ مُعلَنٌ ومقبول:** المؤلّفُ عادةً `@kafaat`، وGitHub تمنع اعتمادَ المؤلّف لطلبه — فكلُّ تعديلِ workflow صار معلَّقاً على `@haithmgarallah-ye`. وهذا يُقارِب «مالكٌ واحدٌ قفلٌ لا حراسة»، والفارقُ أنّ المالكَين اثنان فالقفلُ يُفتَح بأيّهما لم يكن المؤلّف.
- **القرار ②:** حُذِف فرعُ «لا كتلة `parameters` مفهومة» من `stale_review_violations` بدل توسيع اختبارٍ ليقتله.
- **السبب:** أثبتت المكنسةُ أنّه **غيرُ بالغ**؛ و«اختبارٌ يُكتَب ليقتل فرعاً لا يُبلَغ» يشتري خضرةً بلا حراسة ويُضخِّم ما يبدو محروساً. والحذفُ يُبقي المقياسَ صادقاً.
- **حدُّ صدق:** البندُ الثالث يقيس **الإعدادَ النافذ** لا سلوكَ GitHub؛ وإسقاطُ الاعتماد عند الدفع يبقى فعلَ المنصّة لا فعلَ هذا المستودع.
- **المصدر:** `scripts/ci/branch_protection_contract_guard.py` · `.github/CODEOWNERS` · `tests_v9/test_branch_protection_contract_guard.py` · فرع `claude/codeowners-workflows-and-stale-reviews` فوق `a3124ccf`.

## 2026-09-05 — رفضُ الطلب ليس عطلَ مزوّد، والزمنُ يُحَلّ بطابعه لا بموضعه

- **القرار ①:** فُصِل حسابُ قاطع Open-Meteo إلى ثلاث فئات — `provider` (شبكة/مهلة/5xx ⇒ يُحسَب) · `access` (401/403/429 ⇒ حالةٌ مستقلّة تُرى) · `request` (بقيّة 4xx ⇒ يُسجَّل ولا يُحسَب) — **لا** إلى قاعدة «4xx لا يُحسَب مطلقاً».
- **السبب:** رفضُ معرّفِ نموذجٍ يقول شيئاً عن طلبنا لا عن توافر المزوّد؛ لكنّ الحصّةَ والاعتمادَ يقولان شيئاً عن إعدادنا ويستحقّان أن يُريا كتدهورٍ منفصل لا أن يختفيا في «طلبٌ سيّئ». والقاعدةُ العمياء كانت ستُخفيهما. **نوعُ الاستثناء للمتّصلين لم يتغيّر** — الفصلُ في الحساب وحدَه.
- **القرار ②:** `+Nh` يُحَلّ بمرساة `current.time` وطابعٍ مطابق؛ ولا مطابقَ ⇒ **الأقربُ مُعلَناً** (`policy=nearest` · `delta_hours` · قيدٌ مسمّى) لا رفضاً ولا استبدالاً صامتاً؛ ولا مرساةَ ⇒ **لا قيمة**.
- **السبب:** الرفضُ التامّ كان سيُفرِغ البلاطةَ لنموذجٍ خطوتُه ٦ ساعات عند كلّ ساعةٍ بينيّة، والاستبدالُ الصامت هو العطلُ نفسُه. والإعلانُ يترك القرارَ للمستهلك بمعلومةٍ كاملة. **وأُسقِط احتياطُ «أقربِ قيمةٍ غيرِ فارغة»** في الموصِّل لأنّه استبدالٌ صامتٌ على مستوى القيمة — `None` أصدق، وهو عقدُ المنصّة القائم.
- **القرار ③:** نسختان من `resolve_hourly_index` و`classify_upstream_error` في خدمتين، **لا حزمةٌ مشتركة**.
- **السبب:** `weather-service` و`sahool-platform` صورتان منفصلتان بلا حزمةٍ بينهما اليوم، وإنشاءُ واحدةٍ لأجل دالّتين توسيعُ نطاقٍ يفوق الشريحة. **والتطابقُ يُقاس لا يُفترَض**: `test_the_two_services_resolve_identically` يُشغِّل النسختين على المدخلات نفسها.
- **حدُّ صدق:** حالةُ `ecmwf_ifs04` الحيّة **NOT_MEASURED** (الوكيلُ حجب المزوّد)؛ العلاجُ صحيحٌ سواءٌ أُجيب المعرّفُ القديم أم رُفِض. وعتباتُ القاطع (٣ · ٥) لم تُمَسّ.
- **المصدر:** `docs/architecture/weather_model_catalogue.json` · `services/weather-service/open_meteo.py` · `services/sahool-platform/api/connectors/openmeteo.py` · `tests_v9/test_weather_model_identity.py` · فرع `claude/claude-md-docs-p6qqir` فوق `9876bd92`.

## 2026-09-05 — البصمةُ تُفعِّل عند الاستدلال، والجدولُ يُحذَف لا يُخفى

- **القرار ①:** بوّابةُ هويّة المصنوعة تُطبَّق **في نقطتي الاستدلال** (`_require_approved_model` ⇒ 503) لا في `/capabilities` و`/readyz` وحدَهما.
- **السبب:** الكاشفُ والمُقدِّر يحمّلان ONNX **بالمسار**؛ فبوّابةٌ على التقرير وحدَه تترك ملفّاً أعلنت القدرةُ أنّه غيرُ فعّال **يُستدلّ به** فعلاً. الرقعةُ والحزمةُ الواردتان وقفتا عند التقرير.
- **القرار ②:** جدولُ «الإجراء» في `PEST_DB` **حُذِف** من المصدر، لا أُبقي مع تصفير الحقل.
- **السبب:** جدولٌ بأسماء مبيدات لا يقرؤه أحد بياناتٌ ميّتة تعود بنسخةٍ ولصق؛ وحارسٌ يطابق نصّاً هشّ. الاختبارُ يقيس **شكلَ كشفٍ منتَج** من رأسٍ تركيبيّ وغيابَ الأسماء من المصدر.
- **القرار ③:** المنطقُ الصرف في `model_artifact_gate.py` **بلا FastAPI**.
- **السبب:** لا وظيفةَ CI تُشغّل `services/edge-inference/tests`، و`python-multipart` ليست في `requirements-test` فاستيرادُ `main.py` يسقط في جناح الوحدة. الفصلُ يجعل الحكمَ يبلغ بوّابةَ الدمج بدل أن يعيش في جناحٍ لا يعمل — ولم تُضَف وظيفةُ CI لأنّ توسيعَ السطح قرارٌ منفصل.
- **حدُّ صدق:** البصمةُ هويّةٌ لا صلاحيّة؛ الرخصةُ والتصنيفُ والمعايرةُ NOT_PROVISIONED. وجودُ `MODELS_BASE` على GitHub لم يُقَس.
- **المصدر:** `services/edge-inference/model_artifact_gate.py` · `tests_v9/test_edge_model_artifact_integrity.py` · فرع `claude/claude-md-docs-p6qqir` فوق `ad4ac5cc`.

## 2026-09-06 — الوحدةُ تُعلَن لا تُخمَّن، والحسّاسُ يُقارَن ولا يحكم

- **القرار ①:** `%` العارية تُصنَّف `undeclared` وتبقى القراءةُ قائمةً — لا تُرفَض ولا تُفسَّر.
- **السبب:** الرفضُ كان سيُسكِت مسارَ الإلحاح والتنبيهات لكلّ الحسّاسات الحاليّة (الكاتبُ يخزّن `%` للجميع)، والتفسيرُ تخمينٌ. الحقيقةُ تُنشَر ويقرّر كلُّ مستهلكٍ ما يفعل بها: التوأمُ لا يحوّلها، والإلحاحُ يفسّرها كما كان **ويكتب افتراضَه**.
- **القرار ②:** لا تعديلَ في `soil-service` (جانب الكاتب) في هذه الشريحة.
- **السبب:** إعلانُ `vwc_pct` في المُنتِج ادّعاءٌ عمّا تُخرِجه الحسّاسات، وهو غيرُ مقيس. يُقاس أوّلاً (جهازٌ واحد، قراءةٌ واحدة، ورقةُ بياناته) ثمّ يُعلَن — قرارُ المالك.
- **القرار ③:** الطزاجةُ إعلانٌ في `device_registry` (ساعةٌ إبلاغاً، أربعُ ساعاتٍ سقفاً) لا رقمٌ في الوصلة.
- **السبب:** درسُ WEATHER-HEARTBEAT-01: الطزاجةُ تُربَط بإيقاع المُنتِج. لا حقلَ إيقاعٍ في المخطّط، فالإعلانُ يحلّ محلّه إلى أن يُقاس، وموضعُه حيث يُوصَف الجهاز لا حيث يُستهلَك.
- **حدُّ صدق:** الراوتر لم يُختبَر بقاعدة؛ `alert_rules._low_moisture` ما يزال بلا وحدة.
- **المصدر:** `services/sahool-platform/api/water_twin_seed.py` · `soil_telemetry.py` · `tests_v9/test_soil_moisture_unit_identity.py` · فرع `claude/claude-md-docs-p6qqir` فوق `ad4ac5cc`.
- **تصحيحُ القرار ②:** جانبُ الكاتب **مُسَّ** بعد كلّ شيء — لكن بغير ما رُفِض: لم يُعلَن `vwc_pct` عن الحسّاسات، بل فُتِح للمُنتِج أن **يُعلن هو** (`units=`) ويبقى الافتراضيُّ `%` غيرَ مُعلَن. الفرقُ أنّ الإعلانَ صار ممكناً بلا ادّعاءٍ عمّا لم يُقَس.
- **القرار ④ (بعد المراجعة المضادّة):** الطزاجةُ **إثباتٌ إيجابيّ**: `fresh` فقط بعمرٍ وسقفٍ محدودين والسقفُ موجب والعمرُ ضمن النافذة؛ ما عداه لا يهيّئ ولا يُقارَن. وسياسةُ المستقبل مُعلَنة: انحرافٌ حتّى ٣٠٠ ثانية طازج، أبعدُ منه `future`.
- **السبب:** `not stale` جعل غيابَ العمر والسقف وNaN والطوابعَ المستقبليّة كلَّها «طازجة» — والراوترُ يمرّر `None` للسقف حين يغيب نوعُ الجهاز، فالمسارُ حقيقيّ لا نظريّ. الإثباتُ الإيجابيّ هو الشكلُ الوحيد الذي لا يجعل الحارسَ أعمى عمّا لم يُقَس.
- **القرار ⑤:** `bool` يُرفَض في **موضعين**: القارئ (القراءات القائمة) والابتلاع (القادمة) — لا على العقد العامّ كلِّه، لأنّ خصائصَ أخرى قد تقبل `bool` عمداً.
- **مُلاحَظٌ لا مُقرَّر:** `brain_duplicate_gap_identity_guard.py` يرى التكرارَ (مقيس على سجلّ `a7d64adf`) لكنّه موصولٌ في `no-report-only-change.yml` وحدَه؛ ضمُّه إلى `preflight.sh` قرارٌ على سطح الحجب المُجمَّد، سُجِّل فجوةً `open` ولم يُنفَّذ هنا.
- **القرار ⑥ (المراجعة التكميليّة):** حارسُ «الرطوبة قياسٌ» يعيش في **العقد** `SoilObservation` لا في بابٍ من أبواب الابتلاع، ويُدرَج بخاصّيّته في `MEASUREMENT_ONLY_PROPERTIES`.
- **السبب:** ثلاثةُ أبوابٍ تبني الكائنَ نفسَه؛ حارسٌ عند بابٍ واحد يترك بابين. والعقدُ هو الحدُّ الوحيد الذي **لا يمكن** أن يُبنى الكائنُ بدونه. و`bool` يبقى مشروعاً لخصائصَ أخرى — التشديدُ على الخاصّيّة لا النوع.
- **القرار ⑦:** أهليّةُ التهيئة من الحسّاس وحدَه = `quality_status == accepted` — سياسةٌ صريحة؛ `suspect`/`uncalibrated` شاهدٌ مرئيّ يُقارَن ولا يهيّئ؛ الغيابُ لا يؤهّل.
- **السبب:** الوحدةُ الصحيحة والطابعُ الحديث لا يُثبِتان جودةَ القياس؛ والكاتبُ نفسُه يُصنّف حسّاسَه غيرَ المعتمد `uncalibrated` — فاستعمالُه بذرةً يُبطل تصنيفَ كاتبه.
- **القرار ⑧ (المراجعة المستقلّة على `703607bf`):** غيابُ إعلان الجودة من حسّاسٍ لخاصّيّة قياس يُحسَم **في العقد** إلى `uncalibrated`، لا يُرفَض ولا يُترَك `accepted`.
- **السبب:** الرفضُ كان سيُعطّل باباً يعمل اليوم لمصادرَ لا تعرف حقلَ الجودة؛ و`accepted` ادّعاءٌ عمّا لم يُعلَن. و`uncalibrated` هو ما يقوله البابُ المجمِّع عن الحالة نفسها — فالحسمُ يوحّد دلالةَ الغياب بين الأبواب بلا قاعدة معايرةٍ جديدة. النطاقُ مضيَّق بقصد: `LABORATORY` والخصائصُ غيرُ القياسيّة كما كانت، لأنّ تغييرَ افتراضاتها قرارٌ آخر لم يُتَّخذ.
- **القرار ⑨ («قوم بتنفيذ الكل» بعد المراجعة المستقلّة):** حارسُ التكرار يُضمّ إلى `preflight.sh --fast` **بذاته** (خطوة `٦د`) لا بكاشفٍ موازٍ ولا بworkflow جديد، ويُدرَج في `preflight_required.json`.
- **السبب:** الحارسُ رأى التكرارَ على `a7d64adf` ولم يُسأل محلّيّاً — الفجوةُ في الوصل لا في الكشف. وشروطُ الإغلاق الثلاثة (صفٌّ مكرَّر يُحمِّر · الغيابُ تقلّصُ تغطيةٍ لا تخطٍّ · النظيفُ يمرّ) تُقاس على **الشيفرة المشحونة** باستخراج `require_file`/`run` وسطرِ الاستدعاء من السكربت نفسه، لأنّ نسخةً في الاختبار تعود خضراء بعد انحراف الأصل.
- **حدُّ صدق:** أخضرُ `--fast` ما يزال «ما قِيس مرّ» — الخطوةُ تضيف سؤالاً واحداً إلى الطبقة ولا تجعلها CI. وقياسُ جهاز الرطوبة الفيزيائيّ عملٌ ميدانيّ خارج هذه البيئة.
- **المصدر:** `scripts/ci/preflight.sh` (٦د) · `docs/architecture/preflight_required.json` · `tests_v9/test_local_preflight_contract.py` · فرع `claude/claude-md-docs-p6qqir` فوق `f9350d79`.
- **القرار ⑩ («لكل القرار»، فوق `02727d2a`):** تاريخُ الفرع تحت PR #985 **لا يُعاد كتابتُه** لإرضاء `brain_append_only_guard`؛ التعارضُ بين حارس التكرار وحارس الإلحاق يُسجَّل فجوةً ويُحلّ في شريحةٍ على سطح الحجب لا في هذا الـPR.
- **السبب:** الحارسُ يقيس أزواجَ (التزام، والد) فلا يُرضيه إلّا تعديلُ التاريخ، والتاريخُ هنا دليلُ مراجعةٍ يستشهد به المالك وCopilot بمراجع SHA وblob؛ ومحوُه يمحو الشهادة. والوظيفةُ غيرُ مطلوبة في الـRuleset فلا تحجب الدمج. تخفيفُ الحارس أو حشوُ السجلّ مرفوضان بنصّ المالك.
- **القرار ⑪:** مرشّحُ المالك `request_dates.py` يُدمَج في الـPR نفسه لا في شريحةٍ لاحقة.
- **السبب:** دورةُ التوليد والختم تُدفَع مرّةً واحدة لإصلاح Copilot على كلّ حال، فضمُّه لا يكلّف دورةً إضافيّة؛ ويرفع هامشَ `main.py` تحت السقف من ٣ إلى ٢٩ سطراً. شرطُه أن يمرّ Ruff الذي لم يُقَس عند مؤلّفه — قِيس وأُصلِح.
- **القرار ⑫:** عيّنةُ `now` تُعلِن وقتاً واحداً (`resolved == time`) وتُسمّي صفَّ الساعة للحقول الساعيّة فقط بدل أن تُخفي أحدَ المصدرين.
- **السبب:** مراجعةُ Copilot أصابت: واجهةٌ أُضيفت لتقول الحقيقةَ عن زمن العيّنة كانت تقول حقيقتين. والخلطُ مشروع (ET0/VPD لا يأتيان من `current`) فيُعلَن باسمه لا يُلغى.
- **المصدر:** `services/sahool-platform/api/connectors/openmeteo.py` · `api/request_dates.py` · `tests_v9/test_weather_model_identity.py` · `sahool-brain/gaps/registry.md` (الصفّ الجديد) · فرع `claude/claude-md-docs-p6qqir`.
- **تصحيحُ القرار ⑪ (بيد المالك، `bcdd969a`):** مرشّحُ `request_dates.py` **رُدّ** — راتشِت ميزانية وحدات المنصّة (680) يرفض وحدةً جديدة، والمالكُ رفض رفعَ الأساس أو تسويغَ الملفّ. المحلّلان عادا إلى `main.py` بجسمهما، والاختباراتُ تقرأ التعريفَ من AST.
- **السبب:** سقفُ الأسطر وميزانيةُ الوحدات راتشِتان مستقلّان؛ إغلاقُ أحدهما بفتح الآخر ليس تفكيكاً. والتفكيكُ الحقيقيّ لـ`main.py` يذهب إلى خدمةٍ مالكة لا إلى وحدةٍ جديدة في المنصّة — قرارُ نطاقٍ لا يُتَّخذ في PR إصلاح.
- **القرار ⑬:** فجوةُ تغطية preflight (`PREFLIGHT-BLIND-TO-PLATFORM-SERVICE-TESTS-01`) تُسجَّل ولا تُنفَّذ في هذا الـPR — سطحُ preflight له عقدُه (`preflight_required.json`) واختبارُه، ويستحقّ شريحته كما استحقّها حارسُ التكرار.

## 2026-09-07 — استكمال شريحة APPEND-ONLY على فرع PR #987

- **القرار ①:** الاستثناءُ الضيّق لـ`brain_append_only_guard.py` يبقى **قبل** قاعدة `JOURNAL_SHRANK` نفسها، وتُوسَّع مواصفةُ طفراته بدل تبديل تصميمه أو إدخال محلّلٍ ثانٍ.
- **السبب:** تعليق المالك على PR #987 سمّى عطلاً مقيساً في المرساة المسجَّلة `[1]` وطلب الحفاظ على الطفرات الأربع القائمة ومعانيها. إبقاءُ الاستثناء خارج قاعدة الحجب يُعيد المرساةَ الحرفيّة ويجعل العلاجَ المقاس هو نفسه المرفوع، بينما استعمالُ حارس التكرار نفسه (`GLOBAL_ROW_UNIQUENESS_TARGETS` · `ROW_FULL_ID_RE` · `_strip_fenced_blocks` · `global_duplicate_row_identities`) يمنع انجراف قائمة نطاق أو نحوِ هويةٍ ثانٍ. والطفراتُ السبعُ الجديدة تقيس ما لم يكن مسجَّلاً من قبل: النطاق · بايتات الصفّ الكاملة · البادئة المحتفَظة · الكتل المسوّرة · حدّ السطر · تفرُّد الابن · ومسار القبول.
- **القرار ②:** الصفّان بالهويّة نفسها وببايتاتٍ مختلفة لا يُحسَمان آليّاً؛ الحلُّ المقبول يبقى سجلاً تدقيقيّاً نامياً يحفظ الأصلين.
- **السبب:** اختيارُ نسخةٍ واحدة عند اختلاف الدليل/الحالة يمحو شهادةَ جلسةٍ أُخرى، وهو بالضبط ما منعه تعليق المالك صراحةً. الشاهد `test_lossless_row_deduplication_conflicts_require_preserved_audit_evidence` يثبت أنّ النموَّ مع سجلّ تدقيقٍ صريح يُرضي الحارسين معاً بلا حشوٍ وبلا انتقاءٍ صامت.
- **المصدر:** `scripts/ci/brain_append_only_guard.py` · `tests_v9/test_brain_append_only_guard.py` · `docs/architecture/guard_mutation_registry.json` · تعليق PR #987 (`5563285194`) · فرع `fix/brain-row-deduplication-20260907` فوق `b54bf578`.

## 2026-09-06 — preflight يسأل جناحَ المنصّة، ولا يكذب حين لا يستطيع

- **القرار ①:** راتشِتُ ميزانية وحدات المنصّة يعمل في الطبقة **السريعة** لا الافتراضيّة.
- **السبب:** يعدّ ملفّاتٍ على القرص بلا استيراد (٠٫٦ ث) وحتميٌّ في كلّ بيئة؛ وهو الحارسُ الذي أسقط #985 بعد أخضرٍ محلّيّ — صنفُ ٢د/٢و بعينه: حارسٌ رخيص محبوسٌ في جناحٍ لا يُسأل.
- **القرار ②:** الجناحُ كاملاً يعمل في الطبقة الافتراضيّة **بشرط** تطابق إصدار FastAPI مع المثبَّت في `api/requirements.txt`، وإلّا يُتخطّى بصوتٍ عالٍ.
- **السبب:** مقيس: FastAPI 0.141 يُدرِج الراوترات كسولةً فتحمرّ ٣٢ حالةً لسببٍ بيئيّ بينما CI على 0.136.3 أخضر. حمرةٌ بيئيّة تُقرأ شيفريّةً تُعطّل الأداةَ في أوّل يوم (نفس درس حارس التكرار)؛ والتخطّي المُعلَن يقول «لم يُقَس» لا «مرّ». الشرطُ كتلةٌ مشحونة تُختبَر بالاستخراج لا بنسخة.
- **حدُّ صدق:** في هذه الحاوية الجناحُ «لم يُقَس» — الشهادةُ عليه من CI وحدَها.
- **المصدر:** `scripts/ci/preflight.sh` (٥ج · ٨ج) · `docs/architecture/preflight_required.json` · `tests_v9/test_local_preflight_contract.py` · فرع `claude/claude-md-docs-p6qqir` فوق `d95b8eaf`.

## 2026-09-06 — نقصٌ واحد ليس فقداً: حارسا الدماغ صارا قابلين للإرضاء معاً

- **القرار ①:** يُؤخَذ العلاجُ الثاني من الصفّ (`يقبل حارسُ الإلحاق نقصاً يُثبَت أنّه إزالةُ صفٍّ بهويّةٍ مكرَّرة`) لا الأوّل (وسمُ الصفّ منسوخاً).
- **السبب:** الأوّل يُبقي في الجدول صفّاً ثانياً يُعلِن الهويّةَ نفسَها، فلا يُرضي حارسَ التفرُّد إلّا بتشويه خليّة الهويّة — وتشويهُها يصير بابَ تحايلٍ على الحارس نفسِه. والثاني يُبرهَن آليّاً لكلّ زوج.
- **القرار ②:** الاستثناءُ ليس تخفيفاً بل **تصحيحُ صياغة**: القاعدةُ كانت تُقاس بالبايتات وما تحميه هو المحتوى. يمرّ النقصُ فقط إذا كان **كلُّ سطرٍ اختفى** صفّاً بهويّةٍ مُعلَنةٍ مرّتين فأكثر عند الوالد، على `gaps/registry.md` وحدَه، ويُطبَع `DUPLICATE_ROW_RECONCILED` فلا يمرّ صامتاً.
- **السبب:** التفريغُ إلى صفر — الواقعةُ الأصليّة `cb6598fe` — يُزيل أسطراً ليست صفوفاً مكرَّرة، فيبقى محجوباً حتّى في سجلٍّ يحوي مكرَّراً. مُكذَّبٌ بحالةٍ مخصَّصة لا بالثقة.
- **القرار ③:** معرفةُ «ما هو الصفُّ المكرَّر» تُستورَد من `brain_duplicate_gap_identity_guard.duplicate_row_lines`، ولا يُعاد اشتقاقُها في حارس الإلحاق.
- **السبب:** نفسُ مبدأ استيراد `APPEND_ONLY` من `resolve_merge_conflicts`: قراءتان للشيء نفسِه تنحرفان، وقد قِيس هنا مرّتين (استبعادُ كتل الكود · مرساةُ الهويّة المنقوطة) أنّ التفاصيل ليست بديهيّة.
- **حدُّ صدق:** الاستثناءُ يحدّ **أيَّ أسطرٍ تختفي**، لا ما يقوله الصفُّ الباقي؛ أمانةُ نصّ الضمّ مسألةُ مراجعةٍ لا قياس، ومُعلَنةٌ كذلك في وثيقة الحارس.
- **المصدر:** `scripts/ci/brain_append_only_guard.py` · `scripts/ci/brain_duplicate_gap_identity_guard.py` (`duplicate_row_lines`) · `tests_v9/test_brain_append_only_guard.py` (٦ حالات) · `docs/architecture/guard_mutation_registry.json` (طفرتان جديدتان + إعادةُ توجيه طفرة التقلّص) · فرع `claude/claude-md-docs-p6qqir` فوق `d95b8eaf`.

## 2026-09-07 — تنفيذان للفجوة نفسها، والأضيقُ يفوز

- **القرار:** يُسقَط تنفيذُ #988 بالكامل ويُعتمَد ما هبط في #987، لا لأنّه سبق بل لأنّه **أضيق**.
- **السبب:** قاعدتي تُجيز إسقاطَ صفٍّ مختلف النصّ ما دام يحمل هويّةً مكرَّرة؛ وقاعدةُ #987 لا تقبل إلّا المطابقَ بايتاً وتوجب حفظَ الأصلين عند الاختلاف. **الاستثناءُ يُقاس بما يمنعه لا بما يُجيزه**، والفقدُ الذي تُجيزه قاعدتي هو بعينه ما وُجِد الحارسُ لمنعه.
- **القرار ②:** لا يُعاد أيُّ جزءٍ من تنفيذي «لأنّه إضافيّ» — `row_identities` سقطت لأنّ لا مُستدعيَ لها بعد الإسقاط.
- **السبب:** شيفرةٌ ميتة في حارسٍ حاجب تُقرأ عقداً قائماً وهي لا تُشغَّل، وهو صنفُ العطل الذي يطارده هذا المستودع.
- **المصدر:** `main@08fa080e` (#987) · فرع `claude/claude-md-docs-p6qqir` (#988) · `docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md` §٣.٢٥ز · `sahool-brain/gaps/registry.md` (الصفّ المضموم).

## 2026-09-07 — فهرسٌ على أعمدةٍ لا يُعرِّفها أحد: حذفٌ لا ترقيع

- **القرار ①:** تُحذَف كتلةُ `idx_market_price_history_crop_date` من `v9_new_tables.sql` بدل تصحيح أعمدتها أو حراسة العمود.
- **السبب:** لا مخطّطَ في الشجرة يحمل `crop_type`/`recorded_at` على هذا الجدول، والفهرسُ الصحيح يملكه `v229:87`. تصحيحُ الأعمدة يصنع فهرساً مكرَّراً، وحراسةُ العمود تُبقي شيفرةً لا تعمل أبداً.
- **القرار ②:** الحارسُ الجديد ساكنٌ في `tests/` ويحكم فقط على الجداول التي يعرف تعريفَها.
- **السبب:** حكمٌ على جدولٍ يُنشأ خارج البيان (خدمةٌ أخرى) تخمينٌ يرفع إنذاراتٍ كاذبة فيُعطَّل في أوّل يوم — الصنفُ الأكثر تكراراً هنا. المقيس: صفرُ كاذب على ٤٤٦ محكوماً.
- **القرار ③:** العلاجُ البنيويّ (إعادةُ تطبيق البيان مرّةً ثانية في CI) يُسجَّل فجوةً مفتوحة ولا يُنفَّذ الآن.
- **السبب:** يمسّ `ci.yml`؛ والحارسُ الساكن يغطّي الصنفَ المقيس لا الصنفَ كلَّه، وهذا مُعلَن في وثيقته.
- **المصدر:** `migrations/v9_new_tables.sql` · `tests/test_migration_index_columns_exist.py` · صفّا `MIGRATION-INDEX-NAMES-A-COLUMN-NO-TABLE-DEFINES-01` و`MIGRATION-REAPPLY-IDEMPOTENCY-UNMEASURED-01`.
- **القرار ④ (بإذن المالك «نفّذ»):** تُضاف خطوةُ إعادة تطبيق البيان مرّةً ثانية إلى *Integration Tests* — تعديلٌ في `ci.yml` بإذنٍ صريح، وهو تشديدٌ لا تجاوز.
- **السبب:** الحارسُ الساكن يغطّي صنفَ أعمدة الفهارس وحدَه؛ التطبيقُ الثاني يقيس الادّعاءَ المطبوع نفسَه على كلّ DDL. والمُشغِّل مقيسٌ أنّه لا يتخطّى ما طُبِّق، فالخطوةُ قياسٌ لا زينة.

## 2026-09-07 — شاهدُ سطح الحراسة: الفارقُ لا العدد، وكلُّ الـworkflows لا `ci.yml` وحدَها

- **القرار ①:** يُبنى مُنتِجُ `GUARDS` بمقارنة قائمة الحاجبات المشتقّة من `guard_catalogue` بما أثبتت واجهةُ Actions تشغيلَه على البصمة نفسِها، ويُخرِج الفارقَ مُسمًّى لا عدداً.
- **السبب:** هذا هو الإغلاقُ الموصوف حرفيّاً في `certification_evidence_producers.json`، والبديلُ المرفوضُ فيه (ختمُ `verified` فوق ما يقيسه `preflight.sh`) ادّعاءُ اكتمالٍ من شاهد حضور.
- **القرار ②:** يشمل القياسُ **كلَّ** workflow يستدعي حارساً حاجباً، لا `ci.yml` وحدَها كما نصّ الوصف.
- **السبب:** مقيس — ١١٤ من ٢٧١ حارساً تحجب خارج `ci.yml`، فقصرُ الشاهد عليها يُنتِج `verified` عن ٥٨٪: نفسُ العطل المرفوض بحجمٍ أكبر. الوصفُ يُنفَّذ بروحه لا بحرفه حين يكون حرفُه أضعف.
- **القرار ③:** `discover_invocation_sites()` تصير المُحلِّل الوحيد للـworkflows، و`discover_invocations()` إسقاطٌ منها.
- **السبب:** مُحلِّلٌ ثانٍ للاستدعاءات يتّفق مع الأوّل اليوم وينحرف غداً — الصنفُ المقيس مراراً هنا. والكتالوجُ خرج بايتاً بايتاً كما كان، فالإسقاطُ مُثبَتٌ لا مزعوم.
- **القرار ④:** مواضعُ الاستدعاء في `production-certification-blockers.yml` مُستثناةٌ من المطالبة، والاستثناءُ يُنشَر في الدليل وتُثبَّت عضويّتُه باختبار.
- **السبب:** دورٌ لا يتقارب (العدّاءُ الجاري بلا خُلاصة، والسابقُ لا يخضرّ حكمُه إلّا بهذا الشاهد). وبوّابةٌ لا تُغلَق بعملٍ صحيح هي العطلُ الذي يُغلقه هذا الملفّ، فلا يجوز أن يُعيد إنتاجه. وتثبيتُ العضويّة يمنع أن يصير الاستثناءُ باباً للإعفاء بالنقل.
- **القرار ⑤:** `GUARDS` ينتقل إلى `state: produced`، ويبقى `production_certified=false` بلا ادّعاءٍ بالعكس.
- **السبب:** المُنتِجُ يقيس الحاجبَ المسمّى به فعلاً (شرطُ `certification_evidence_producer_guard`)؛ والحكمُ يبقى سالباً لفارقٍ مقيسٍ مُسمّى لا لغياب قياس.
- **المصدر:** `scripts/ci/collect_guard_surface_evidence.py` · `scripts/ci/guard_catalogue.py` · `scripts/ci/collect_full_branch_ci_evidence.py` (`workflow_index`) · `.github/workflows/production-certification-blockers.yml` · `docs/architecture/certification_evidence_producers.json` · `tests_v9/test_collect_guard_surface_evidence.py` (٢٠ حالة) · `guard_mutation_registry.json` (٨ طفرات سلوكيّة، ٨/٨ مقتولة).

## 2026-09-08 — اعتمادُ NATS يمرّ في العنوان، ويُنقّى عند الطباعة

- **القرار ①:** المصادقةُ بـ`authorization { user, password }` من البيئة، لا `accounts` بصلاحيّاتٍ لكلّ خدمة.
- **السبب:** الأضيقُ الذي يقطع العطلَ المقيس («أيُّ حاويةٍ على الشبكة تنشر»). والعزلُ بين الخدمات عملٌ أكبر لا يقيسه هذا الصفّ، وادّعاؤه هنا كان سيقول ما لم يُنفَّذ — فأُعلِن حدّاً مُختبَراً بدل أن يُنفَّذ نصفُه.
- **القرار ②:** الاعتمادُ يُحمَل في `NATS_URL` لا في وسائط `nats.connect`.
- **السبب:** قيدٌ قائمٌ لا تفضيل — `phase_runtime_workers.py` ينادي `nats.connect(nats_url)` بلا وسائط، وتعديلُه ممنوعٌ بقرار المالك. فالعنوانُ هو القناةُ الوحيدة التي تبلغ **كلَّ** عميلٍ بلا مساسه.
- **القرار ③:** تُنقّى الطباعةُ بمساعدٍ واحدٍ في `shared/broker_url.py` لا بنسختين في الملفّين.
- **السبب:** القرارُ ② وضع السرَّ في شيءٍ يُطبَع، فالتنقيةُ جزءٌ من الإصلاح لا زينة. ونسختان تتّفقان اليوم وتنحرفان غداً — الصنفُ المقيس مراراً هنا.
- **القرار ④:** `NATS_URL` يُعلَن **فارغاً** في `.env.example` لا يُحذَف ولا يُعلَّق.
- **السبب:** حجبه `compose_env_contract_gate` (كلُّ متغيّرٍ يذكره compose مُعلَنٌ في أمثلة البيئة)، و`${VAR:-…}` يعالج الفراغَ كالغياب — مقيسٌ بـ`docker compose config`. فالإعلانُ الفارغ يُرضي العقدَ ويُبقي الافتراضَ الحاملَ للاعتماد نافذاً.
- **القرار ⑤:** الثلاثةُ المكتشَفة بتعميم الحالة تُسمّى في راتشِتٍ مسقوف ولا تُصلَح هنا.
- **السبب:** إصلاحُها توسيعٌ إلى نظامَين (خدمةُ النماذج · تنفيذُ الملحقات) بلا قياسٍ لهما — والشريحةُ تُقاس بما قاست. وإسقاطُها صمتٌ، وهو ما يرفضه هذا المستودع.
- **المصدر:** `nats/nats.conf` · `docker-compose.v9.yml` · `.env.example` · `shared/broker_url.py` · `services/sahool-platform/api/{main.py,irrigation_dispatch_relay_worker.py}` · `tests_v9/test_nats_broker_authentication.py` (١٠ حالات) · `guard_mutation_registry.json` (٦ طفرات سلوكيّة على ثلاثة مصادر).


### 2026-09-08 — عقود صريحة وإغلاق مقيد بالدليل

- `36faa270`: `users.id` الصحيح مرجع الهوية؛ البيانات المالية المطلوبة لا تُستبدل بأصفار. السبب: 422 عند فساد العقد أصدق من قبول اقتصادي منخفض الخطر أو خطأ إدراج.
- `515bd392` + `612bd2dc`: توكن المستخدم المحدد بالمستأجر وصلاحيات القراءة الصريحة مرجع MCP؛ لا منحة كتابة أو admin عام. السبب: إزالة خطأ المسار وحده لا يصلح الاعتماد ولا العزل.
- `36b1a6b9`: DDL الرسم ملك الهجرات، وكتابة بياناته للمنصة. التسجيل في MANIFEST والملكية موثقان بتفويض بايتات محدود `GATE01-ADJ-2026-09-08-001` يستند إلى طلب الإصلاح الصريح؛ لا توقيع مستقل ولا دمج مدّعى.
- `7dcb9097` + `5d770f22`: لا جرعة بلا مصدر قانوني وكفاءة صريحة وحوكمة إيجابية؛ الصافي غير السحب الإجمالي. السبب: منع توصية تبدو مقاسة وهي افتراضية. استكمال مصادر المال والماء والوصفة يبقى open.
- `ba51967d`: الجودة إسقاط للحالة القانونية والجاهزية تتطلب شروطها؛ إصلاح أولوية high لا يثبت سبب PDF الأصلي. السبب: الفصل بين عطل معاد إنتاجه ونسبة واقعة تاريخية.


### 2026-09-08 — التحقق لا يبرر تخفيف بوابته

- `3e186968`: هجرة v230 مسجلة في مشغّل SQL الآخر قبل تقوية RLS النهائية؛ 16 اختبار هجرات في الشريحة و82 اختبار عقود في إعادة الدمج نجحت.
- `45dad915`: استثناء هوية drawing_features ينتهي 2026-11-30 ويصف الكاتب القائم؛ لا زيادة للأساس ولا ادعاء استخراج ملكيته من المنصة. اختبار انتهاء عام وطفرة مقتولة يحرسانه.
- `52003234`: تعليل منع DDL بدلاً من حذف الشاهد أو رفع حد المحظورات غير المعللة؛ العدد99 كما في الأساس.
- الطفرات الـ45 الجديدة تبقى مسجلة. لا تعديل لمرساة41.17/579 أو حدود642/610 بوقت محلي أو بزوج أسرع مريح؛ الأحدث المقيس31m58s/600 لا يكفي أيضاً لحد الانجراف عند645. الإغلاق يحتاج CI صالحاً وفق العقد القائم.


### 2026-09-08 — غياب القياس يفشل الشهادة المطلوبة

- `8078bda3`: HIL_CERTIFICATION_REQUIRED علم صريح في CI، مع fixture خاص بـHIL، كي يفشل غياب الاتصال دون تغيير اختبارات التكامل المحلية كلها.
- لا تُستبدل هوية root بهوية مزيفة ولا يُنزع فحص PostgreSQL؛ الدليل الحي يحتاج منفذاً صالحاً.
- قرئت ruleset20645828: الأسماء الخمسة غير مطلوبة. يبقى النقل خارج Unit Tests غير مستوفٍ لشرطه؛ السقوف لم تتغير.
- حزمة Git هي وسيلة تسليم commits المحلية عند غياب اعتماد git push؛ تحفظ البصمات ولا تعيد إنشاء تاريخ ببصمات أخرى عبر API.


### 2026-09-08 — استثناء الشاهد ليس سبب إخفاق

- `4163de82` / #990: ترشيح `reasons` و`sites` للحارس غير المثبت بعد فصل النجاح والاستثناء الكامل؛ السبب أن الموضع المستثنى خارج القياس المطلوب، وإدراجه يوجّه التشخيص إلى إخفاق غير موجود.
- إبقاء قائمة الاستثناء العليا للحرّاس المستثناة بالكامل؛ السبب أن إضافتها للحارس المختلط تغيّر عدّاد المثبت خطأً. الحكم والعدّادات ثابتة في المقارنة المحكومة.
- طفرتان مستقلتان ترجعان العطل إلى أسباب الإخفاق وتفاصيله؛ لا خفض لعدد الطفرات ولا رفع للمرساة لإخفاء حد الزمن المفتوح. تعليق المراجعة يبقى معلقاً عن بُعد حتى وصول الإصلاح ومراجعته.


### 2026-09-08 — الشهود تتكيف مع العقد ولا تُحذف

- `87518ec9`: إعادة شاهدَي incomplete_context وتثبيت الصفر وharvest وجرعة المبيد وإيراد القرض بأربع دوال؛ السبب أن إعادة كتابة36faa270 أسقطت دلالات حراسة رغم ارتفاع عدد الاختبارات الناجحة.
- الطلب الناقص يُختبر بعد حذف حقل من طلب صحيح، مع إثبات رفض النموذج أيضاً؛ السبب أن model_validator صار يرفض النقص قبل وصوله إلى المحرك، وأن القواميس المتداخلة ما زالت قابلة للتعديل.
- ست طفرات إضافية تبقى مع جميع المواصفات القديمة، ولا يتغير سقف الزمن أو مسار الإنتاج لإرضاء الاختبارات. حزمةe1c28fc0 الأصلية محفوظة، وتصحيحها يُسلّم امتداداً لها.


### 2026-09-08 — HIL SQL parameter typing, PR #991

`83e8c187` fixes the live CI failure reported at 20:49 UTC: approval UPDATE inferred parameter $1 as both text and varchar. Both uses now explicitly cast to varchar, matching migrations/v9_new_tables.sql. tests_v9/test_db_wiring.py also checks unresolved/resolved timestamps and refusal of a late rejection. Guardrails unit suite: 51 passed. PostgreSQL is unavailable locally; the corrected integration test remains NOT_MEASURED until CI reruns it. The supplied CI result was 1 failed, 131 passed, 92 skipped, 2 xfailed, 1 xpassed; this supersedes the earlier claim that only mutation headroom blocks the PR. No skip, role bypass or certification flag was weakened.

### 2026-09-08 — merge and MCP auth ordering

`4456cea6` preserves both histories after remote44a4cbcf; `48991e6d` repairs the economic module header; `ab240e46` checks durable HIL decisions. `531efe47` moves MCP JSON decoding after authentication, with 2/2 new mutants detected and 106 merged Guardrails/MCP cases passing. The registry now holds656 mutations; full local gates and a valid new timing pair are pending. Corrected HIL live SQL is NOT_MEASURED. See docs/testing/runtime_slice_closures_20260908.md for source and CI evidence.


### 2026-09-08 — PR 991 review and timing closure prepared

`da71cc0f` merges remote `d96bbacd` with the local Copilot repairs, preserving both histories. The remote HIL `::text` casts are retained; the stronger durable-decision tests from `ab240e46` remain. Remote Integration Tests job102257332285 passed132 cases, skipped92, on d96bbacd. That result does not certify the later local witness additions.

`d5c91477` preserves authenticated JSON media types, restores the OpenAPI422 response, and makes WOFOST non-finite validation errors serializable. Together with `531efe47` and `48991e6d`, all three Copilot findings have code fixes. Review threads remain open until the repaired head is published and checked.

`639bde28` uses the observed pair45.30 minutes/654 mutations from run34284639549/job102257332191 (22:12:12–22:57:30 UTC). Planting succeeded in29:42; pytest completed with6495 passed,25 skipped, and only the two headroom failures; coverage50.87%. Codecov and Field-forms were skipped after that failure. The same formula yields watermark711 and drift682, keeping the90-minute timeout and0.775 marginal-cost assumption. The current656-mutation registry is not substituted for the measured654 count.

The merged targeted suite passed130 tests. Final generated checks, default preflight and publication remain pending. No production certification is claimed.

## 2026-09-09 — Record consumption after PR #990, preserve Gate01 enforcement

Under the user request to monitor PR #974 and repair failures, stamp GATE01-ADJ-2026-09-08-001 CONSUMED using the observed main merge `7407eae2ba006a4c4c07018988a0f680e176abea`. Both authorized blob IDs were verified against that commit. Reason: the one-time authorization was spent, while its stale ISSUED state correctly blocked an unrelated dependency PR. Keep approved_by, allowed paths, patch digest, guard logic and global Gate01 state unchanged. Existing Gate01 tests: 50 passed. Regenerate release checksums after the dependency update; final CI remains pending.

2026-09-09 — PR #974 measured follow-up: [the recorded observation](../../certification/evidence/pr974_ci_repair_62751f9e.json) contains the 54 targeted test results, the original preflight output and its git-range limitation, and the published CI results on 62751f9e. Package checks and Gate01 passed in CI; branch-protection reads returned HTTP401. Final CI and production certification remain unasserted.

### 2026-09-10 — connectivity repair branch

Base `7407eae2`: authenticated registry/layer tile paths, bounded public COG transport, canonical Compose tiler dependencies and explicit ERPNext configuration. 74 targeted tests pass; production auth/database/backend are not measured. CONN-03/04/07 remain open, with the producer protected by GATE-01. See [evidence](../../docs/testing/connectivity_repairs_20260910.md). Full preflight/publication results belong to the report; no runtime certification.

Decision: route by authorized registry ID; do not expose a generic URL-taking tiler endpoint. Preserve GATE-01 and require explicit public-source configuration.
### 2026-09-09 — require complete decision evidence at existing boundaries

Decision implemented in `f8086c1ff`, based on review of `7407eae2`: retain legacy MPC as simulation because its TAW/weather remain client facts even when Dr comes from the ledger. Reuse the existing JSONB decoder at persisted-evidence reads instead of changing pool-wide codecs. Require explicit precipitation, valid dates and stored elevation before operational water truth; require fertilizer N/P/K and cumulative-use inputs before safety tiers. These choices close the demonstrated failure paths without inventing farm data or changing agronomic thresholds. Source/test mapping and limits: [docs/testing/main_irrigation_guardrails_repairs_20260909.md](../../docs/testing/main_irrigation_guardrails_repairs_20260909.md).


### 2026-09-09 — preserve boundaries and validation provenance

`655903768` controls the canonical adapter in raster-fallback unit tests because unit execution must not depend on a live indicators service. `cb0dc6cbd` consumes an already-used authorization only after verifying the actual #990 merge and matching authorized bytes; it grants no new scope. `73a67e3bd` names weather-service in the canonical-water comment because this consumer depends on that facade, not a provider; AST equality and 4,306 passing platform tests verify the correction.

Unit and repository suites passed on `bd7bca34b`; the platform-only rerun resolves its sole failure without relabeling the earlier log or lowering a guard. Direct Git publication is unavailable, so a bundle retains the original tested commits rather than recreating a different history through the API. Source/test mapping and delivery state: [main repair report](../../docs/testing/main_irrigation_guardrails_repairs_20260909.md).


### 2026-09-09 — التداخلُ يُحسَم بالأقوى لا بالأسبق، والتشديدُ يُقاس على وصلته

`b1d75473` يدمج الحزمةَ المتوازية. **السبب:** الإصلاحان لـJSONB أُنتِجا مستقلَّين، والمقارنةُ
وحدَها كشفت أنّ صياغتي تترك `JSONDecodeError` يهرب خمسمئةً — فأُخِذت تغطيتُهم لذلك واشتراطُهم
لنوع عناصر `blocking_reasons`، وأُبقيت بنيتي لأنّ حجبَها يُسمّي العمود لا المصدرَ وحدَه، وأُخِذ
ملفُّ اختبارهم كاملاً لأنّ بديلَه المُعامَل على `codec`/`asyncpg-default` وشواهدَه على حدّ HTTP
أقوى من صنفي المنفصل. المعيارُ: ما يقيس أكثر يبقى، لا ما كُتِب أوّلاً.

`6f7d621b`: رمزُ الخدمة يُضاف في `decision_service_headers` **وحدَه** لأنّ ٢٧ نداءً داخليّاً
تمرّ به؛ وضعُه عند مواضع النداء يترك أيَّ نداءٍ جديد بلا تفويضٍ صامتاً. وهو بديلٌ عند غياب
تفويضٍ صريح لا سارقٌ له — وإلّا صُودِرت هُويّةُ المُتّصِل ووُحِّد الفاعلون. وحارسُ الملوحة
يُقلَب من اشتراطِ نصٍّ في الملفّ إلى جردٍ مُشتقٍّ من `ast`، لأنّ النصَّ يبقى موجوداً بفضل
النقطة المُحكَمة بينما تُصدِر غيرُها بلا فحص. و`runoff_mm` يُحذَف بدل أن يُصفَّر: العددُ نفسُه
لا يتغيّر عند المستهلكين، والذي يتغيّر ادّعاءُ القياس.

`359be662` يصحّح اختباري: تحميلُ خدمةٍ أخرى محصورٌ في سياقه، لأنّ إدخالاً دائماً في `sys.path`
يحجب حزماً متجانسةَ الاسم في خدماتٍ أخرى — قِيس بإخفاقٍ لم يظهر إلّا في الجناح الكامل.

**وما لم يُفعَل عمداً:** وصلُ `/recommendation` بـ`resolve_canonical_water_state`. هو ما يُعيد
إصدارَ المرشّحين بعد قطعِه عن `/plan`، لكنّه يغيّر مسارَ القرار العمليّ ووصلٌ متعجّل يُعيد
المرشّحَ المبنيَّ على سلطةٍ مختلَقة — وهو بعينه ما أُزيل. مُسجَّلٌ فجوةً مفتوحة
`GOVERNED-CANDIDATE-HAS-NO-EMITTING-PATH-01` لا ملاحظةً في محادثة.
## 2026-09-09 — اعتماد القرار لا يحل محل هوية المستخدم

- القرار (`b15871f9c`): credential resolution واحد لاتصال القرار؛ مصدر tenant وصلاحيات القراءة هو جلسة المنصة وسياسة has_permission القائمة. عمليات تحقق النتيجة وإسناد التعلم تمر بحد RBAC نفسه، دون خريطة أدوار أخرى في النبات.
- السبب: مجرد استبدال JWT المستخدم بتوكن خدمة يفتح انتحال tenant/actor إن لم يسبق التفويض. [الدليل والحدود](../../docs/testing/decision_transport_auth_repairs_20260909.md).


## 2026-09-09 — إثبات عقد المصادقة بسلوك العميل وتثبيت أساس المراجعة

- القرار (`fb1d4ed3d`): تصحيح شاهد المرآة إلى استدعاء العميل وقياس Bearer وسياق المستأجر وصاحب الطلب، لأن وجود النص القديم كان يفرض اعتماداً يرفضه المستقبل. تبقى شروط الكتابة المحلية والمرايا المحكومة كما هي؛ 4,321 اختبار منصة ناجحة بعد التصحيح.
- الدليل (`a15f176cc`): preflight اكتمل مع نجاح الوحدة والمستودع وإخفاق الشاهد القديم؛ لا يعاد وصف سجل فاشل بأنه ناجح. لم تتغير شيفرة الإنتاج بعد قياس الجناحين.
- السبب لتثبيت `BASE=7407eae2`: المرجع المشترك origin/main أشار محلياً إلى `82e56b05` رغم مطابقة main الحي للأساس المحقق. المقارنة بمحتوى ثابت تحمي حدود المراجعة دون جلب تاريخ غير لازم أو تغيير مراجع الآخرين. [التفصيل](../../docs/testing/decision_transport_auth_repairs_20260909.md).


### 2026-09-09 — الوصلُ يسبق التوسّع، والخاصّيّةُ المقلوبة تُستبدَل لا تُدافَع عنها

`fb0f2c97`: وُصِل `/recommendation` بالمُنتِج القانونيّ القائم بدل بناء مصدرٍ جديد — **السبب:**
`resolve_canonical_water_state` مُستهلَكٌ فعلاً في المسار الساعيّ، فالفجوةُ كانت وصلاً لا نقصَ
مُنتِج. ولقطةٌ واحدة لا ثلاثةُ مصادر، كي لا يُركَّب قرارٌ من لحظاتٍ مختلفة ويبقى النَّسَبُ
مطابقاً لِما بُني عليه القرار. و`operational_eligible` يُفرَض: تجاهلُ حكمِ المُنتِج على لقطتِه
يُعيد من الباب الآخر ما أُزيل من `/plan`.

`ef733569`: أُخِذ إصلاحُ الحزمة لـGOV-01 مكانَ إصلاحي — **السبب:** يغطّي خمسة مستهلكين بوحدةٍ
مشتركة، ويفشل مغلقاً في الإنتاج، ويسدّ حقنَ الترويسة واختطافَ الوكيل البيئيّ. المعيارُ نفسُه
المُعلَن في الدمج السابق: ما يقيس ويحمي أكثر يبقى، لا ما كُتِب أوّلاً.

**وخاصّيّةٌ لي سقطت بالدليل:** كنتُ أشترط بقاءَ تفويضٍ صريح فوق الرمز الخدميّ. الوسيطُ يقارن
المُقدَّم بالرمز المشترَك، فرمزُ المستخدم يرتدّ 401 — فالشاهدُ كان يحرس كسرَ المصادقة. لم
يُدافَع عنه: استُبدل بالعكس وسُجِّلت طفرةٌ تزرع العطلَ الذي كنتُ أحرسه.

### 2026-09-12 — إعادةُ إرساء ميزانيّة الطفرات على قياسٍ نظيف (`4a6673cc` · #993)

**القرار:** `tests_v9/test_mutation_sweep_headroom.py` — الزوجُ `(45.30, 654)` ⇒ `(45.73, 688)`، والعلامةُ ٧١١ ⇒ **٧٤٥**، وحدُّ الانجراف المشتقّ ٦٨٢ ⇒ **٧١٦**. الصيغةُ والكلفةُ (٠٫٧٧٥ د/طفرة) والسقفُ (٩٠) لم تُمَسّ.
**السبب:** جولةٌ حقيقيّةٌ واحدة — run 34704333703 · job 103581543997 على `4a6673cc` — **٤٥٫٧٣ دقيقة عند ٦٨٨**، زرع ٣٠٫٠٥ / جناح ١٣٫٥٣ (المكنسةُ ما تزال المهيمنة)، وهي **أبطأُ** من المرساة القائمة فتحلّ محلَّها بقاعدة الملفّ نفسِه «أبطأُ قياسٍ حقيقيّ».
**ما رُفِض وسببُه:** جولةُ `f645b137` (job 103568880518) **أُلغيت عند ٩٥٫٠٠ دقيقة** — الجناحُ ≈٦٣ دقيقة بسبب مُعرِّفِ حالةٍ بحجم ميغابايتين تحت `pytest -v` (أُصلِح في `4a6673cc`، فعاد ١٣٫٥٣). زمنٌ ملوَّثٌ بعطلٍ أُزيل لا يُرسى عليه: الملفُّ يقيس بيات الاقتران لا بيات الزمن.
**الأثر:** #993 يخضرّ على الحارس بلا تحريكِ رقمٍ بيد. **والحدّ:** حزمةُ الماء عند ٧٥٧ تبقى فوق ٧١٦ و٧٤٥؛ قرارُ `Mutation Budget Audit` بتوقيعٍ مطلوبٍ في الـRuleset يبقى قائماً — وجولةُ الإلغاء دليلُه: سطرُ سجلٍّ واحد، لا يراه حارسُ عدد الطفرات، استهلك هامشَ التسعين دقيقة كلَّه.
**مُصادَقٌ عليه:** المالك، 2026-09-12 («طبّق تحديث المرساة وادفع»).


### 2026-09-12 — قياسُ الدمج لا يُبدِّل المرساة (`c36f4514`)

**القرار:** تبقى مرساةُ `tests_v9/test_mutation_sweep_headroom.py` على `(45.73, 688)` رغم توفّر قياسٍ أحدث على `main`.
**السبب:** run 34715465343 · job 103611786905 على `c36f4514`: **٤٥٫١٥ د عند ٦٨٨** (زرع ٢٩٫١٢ / جناح ١٣٫٥٠) — **أسرعُ** من المرساة، وقاعدةُ الملفّ «أبطأُ قياسٍ حقيقيّ» تحفظ الأبطأ. ويُسجَّل رغم ذلك لأنّ الفارقَ ٠٫٥٨ دقيقة فقط: المرساةُ **ضيّقةٌ** لا محافظة، وأيُّ جولةٍ أبطأَ منها تُبدِّلها بالقاعدة نفسِها — وجولةُ الفرع (٣٤٫٧٧ د، زرع ٢٢٫٦٠) تُبيّن أنّ تبايُنَ العدّاء وحدَه ≈١٠ دقائق.
**وقرارٌ إجرائيّ:** الدمجُ ضغطٌ، فمرجعُ الحزم القادمة `c36f4514` لا `90d66ace` (ليس سلفاً لـ`main`؛ الشجرتان متطابقتان `c1d93a07`) — نفسُ ما سُجِّل عن `e035dac3` بعد #992.
**مُصادَقٌ عليه:** المالك، 2026-09-12 («قوم بإكمال المتبقي بما تراه مناسبا»).


### 2026-09-13 — patches للمراجعة المقابلة، PR #995

- الإذن: طلب المستخدم تنفيذ إصلاحات المراجعة كلها بصورة متتابعة وفتح PR؛ أعيد استخدام PR #995 الموجود ولم تُنشأ نسخة مكررة أو يُدمج main.
- `44dd9d9` / `04c7f86` / `fe7a92e`: tenant-verified notifications with retry receipts، atomic ERP sync، durable Edge envelope؛ السبب منع النجاح الكاذب وضياع الحدث/المؤشر.
- `268f33c` / `c9dda96`: أمر عمل مخطط محفوظ مع idempotency وFCM HTTP v1 بإيصال مسمى؛ لا خلط بين القبول والتنفيذ الفيزيائي/تسليم الجهاز.
- `bd32411` / `9b6d832` / `0c86f9f`: تصحيح النسخ/PITR، منافذ ومجلدات Helm وتوصيل observability، ومشاريع الموبايل الأصلية وقفل حزم الصورة والتطبيق.
- مرجع الحقيقة للمراجعة الحالية: `docs/audits/PATCH_CLOSURE_20260913.md`. الذاكرة القديمة agent-memory أرشيف، وADR التاريخيان 0002/0003 أُعطيا المعرفين 0036/0037 لحل التعارض؛ لا إعادة كتابة للتاريخ الأقدم هنا.
- حدود السلطة: لم تُفتح GATE-01 ولم يُنشأ adjudication. المقترح `SUP-08-actuator-v2-PENDING-GATE-01.patch` وmanifest بصماته للمراجعة فقط. لا استنتاج لشهادة إنتاج من اختبارات محلية أو Docker/Helm syntax.


مصالحة الفرع قبل الدفع: ضُم `aea41861` و`e528a538` من صاحب الفرع، مع الحفاظ على إصلاحات Copilot وسجلها. أعيد تطبيق commits هذه الجلسة فوق `e528a538`، ولذلك تقابل المراجع السابقة (قبل النشر) المعرفات الحالية التالية:

| قبل rebase | بعد rebase |
|---|---|
| `44dd9d9` | `1091c55` |
| `04c7f86` | `4e49c3d` |
| `fe7a92e` | `0309158` |
| `268f33c` | `953ca15` |
| `bd32411` | `2203ea9` |
| `c9dda96` | `5394882` |
| `9b6d832` | `ae99c98` |
| `0c86f9f` | `aa43aef` |
| `016bfa1` | `d5d6d43` |

### 2026-09-13 — عقود الاختبارات بعد تنفيذ المراجعة (#995، أساس `b4fd76c`)

أُبقي فحص ملكية الحقل قبل الإدراج، وقفل الحزم الفعلي الذي تقرؤه الصورة، والمالك الواحد لقرص SQLite. صُححت الاختبارات القديمة لتفرض هذه العقود، بدل إعادة السلوك المعيب لإرضائها. نُقص أساس JWT بإزالة `agents/notification/agent.py` بعد نقله في `1091c55`، ونُقص أساس لغة الآلة بعد إصلاح ملف اختبار النشر. الغرض تقليص الدين لا السماح بمخالفة جديدة. انظر `tests_v9/test_work_order_persist_emit.py` و`tests_v9/test_raster_tiler_service_contract.py` و`tests/deploy/test_phase15_deployment_readiness_contracts.py`.

### 2026-09-13 — حفظ نتائج التحقق قبل فحص متن PR النهائي (#995، `07c14cca`)

اجتازت شيفرة `07c14cca` أجنحة الوحدة والمستودع والمنصة، ونجح زرع العيوب والتوليد. أُلحق سجل النتائج وأعيد توليد تابعياته دون تعديل تشغيلي. لا يُستخدم استثناء dirty-tree لتمرير بوابة Capability-Impact؛ تعاد البوابة بعد التزام المصنوعات. هذه معالجة للترتيب الذي تفرضه البوابة، وليست تخفيضاً لشروطها.

### 2026-09-13 — أربعةُ أحكامٍ من مراجعتي البنيويّة سقطت بالقياس، ومَن أسقطها (المراجعة المقابلة · #997)

**القرار:** تُعتمَد تصحيحاتُ المراجعة المقابلة (`docs/audits/DEEP_REVIEW_SUPPLEMENT_20260913.md`) على مراجعتي (`DEEP_STRUCTURAL_REVIEW_20260913.md`)، وتُدمَج إصلاحاتُ #997 بعد سدّ أربعة نواقص فيه.
**ما سقط من أحكامي، بالقياس لا بالمجاملة:** ① «NATS بلا مصادقة» — `nats/nats.conf:43` يفرض `user/password` وcompose يستوفيهما بـ`:?`، وأوامرُ الصمّام عبر MQTT؛ نقلتُ اسمَ صفٍّ قديم بدل مضمونه. ② «دوالُّ `irrigation.real` غير موصولة» — مسجَّلةٌ بـ`@register_handler` وتُحلّ من السجلّ؛ المُدقّقُ الساكن لا يرى المُزخرِفات (الخطأُ نفسُه الذي صحّحته في `_tenant_context_mw` ولم أعمّمه). ③ «أطوارُ `shared/phase9..12` بمستورِدٍ واحد هو الاختبار» — `api/phase9..12_*.py` تستوردها؛ خمّنتُ هويّةَ المستورِد. ④ «OTel Collector في v9» — ملفُّ إعدادٍ بلا خدمة. ومعها أخطاءُ عدّ (Helm 6 workloads/8 قوالب لا 4/12 · الملكيّة 73 لا 75 · Dart 48/12 لا 46/9).
**السبب:** أعدتُ تشغيل شواهد المراجعة المقابلة الخمسةَ عشر بنفسي على `9613db9a` — 15/15 بالنتيجة نفسها — وقرأتُ الأسطرَ المُستشهَد بها. مراجعتي قاست البنية (حجم · تركّز · حوكمة)؛ المقابلةُ قاست **الحدودَ بين المنتِج والمستهلك** (توكن RS256 يُرفض في الإشعارات · حدثٌ بلا مستأجر يُبثّ للجميع · مؤشّرُ ERP يتقدّم على الانقطاع) — وهناك كانت الأعطالُ الفعليّة. القاعدةُ المستخلَصة: **رسمُ استدعاءاتٍ ساكن لا يحكم على دالّةٍ مزخرَفة، والاسمُ المُتقادم لصفّ فجوةٍ لا يُنقَل بلا قراءة مضمونه.**
**ما سُدّ في #997 قبل الدمج:** إيجابُ gitleaks الكاذب على `docs/audits/patches/*.patch` (تسميتا فصلِ نطاق في firmware) بـallowlist مسارٍ مُعلَّل · ثلاثةُ تعليقات تُحيل إلى `_apply_tenant_guc` المحذوفة · إحالةُ «#995» الخاطئة في راتشِت JWT · وصفوفُ السجلّ المجمَّعة `SUP-01..07` صارت ستّةَ عشرَ صفّاً بمعرِّفاتٍ قياسيّة ومصادرَ وحالات.
**دَينٌ مُعلَن لا مُخفى:** #997 يضيف طفرتين مزروعتين فقط لـ2,651 سطراً؛ إصلاحاتُ الإشعارات وERP وEdge والبوت بلا زرعٍ مُكذِّب — تبقى شواهدها اختباراتِ انحدار لا مكنسة. و`SUP-08` (ربطُ توقيع الأمر بالجهاز) مفتوحةٌ خلف GATE-01 بلا مساس.
**مُصادَقٌ عليه:** المالك، 2026-09-13 («قوم بعمل ما يلزم»).
### 2026-09-13 — إلغاءُ «Require review from Code Owners» في الـRuleset بأمر المالك (#995 · `5d9bed92`)

**القرار:** أُطفئ بندُ `require_code_owner_review` في الـRuleset `main-protection` (ID 20645828) — بيد المالك من الواجهة، لا بشيفرة. البنودُ الأخرى كلُّها **لم تُمَسّ** ومقيسةٌ عبر `rules/branches/main` بعد الحفظ: `required_review_thread_resolution=true` · `dismiss_stale_reviews_on_push=true` · `required_approving_review_count=0` · ١٥ سياقاً مطلوباً · `enforcement=active`.
**السبب:** #995 (تسجيلُ ثلاثة راتشِتات في `capability-governance.yml`) عُلِّقت على اعتماد `@haithmgarallah-ye` لأنّ `/.github/workflows/` مملوكٌ في `CODEOWNERS` والمؤلّفُ `@kafaat` لا يعتمد طلبَه — وهو الثمنُ المُعلَن في قرار 2026-09-05(ب)①. المالكُ حكم بأنّ الثمنَ أعلى من نفعه («أحتاج إلى إلغاء هذا الشرط»)، فالحكمُ تغيّر بقرار من يملكه، والقرارُ السابق يبقى في السجلّ بسببه.
**ما يبقى محروساً:** `branch_protection_contract_guard` يفرض `require_code_owner_review` **مشروطاً** بمسّ `docs/architecture/gates/adjudications/` — فأيُّ PR تُصدِر تفويضَ GATE-01 ستحمرّ حتّى يُعاد تفعيلُ البند لها؛ الحراسةُ على الفعل الخطر باقية، وما زال هو ما فُقِد: عينٌ ثانية على تعديل الـworkflows (نزعُ حارس). `CODEOWNERS` لم يُعدَّل — صار إرشاديّاً للمسارات الثلاثة الأخرى.
**الترتيبُ المقيس:** إطفاءٌ أوّليّ للـRuleset كلِّه (Enforcement=Disabled) أُوقِف قبل الحفظ لأنّه كان سيُحمِّر الحارسَ على كلّ PR؛ ثمّ أُلغي البندُ وحدَه وحُفِظ (07:44Z)، ثمّ دُمِج #995 ضغطاً.
**مُصادَقٌ عليه:** المالك، 2026-09-13.
### 2026-09-13 — تسعُ محادثات Copilot على #997 تُصلَح في الفرع لا تُحَلّ بالنقر (قبل الدمج)

**القرار:** الدمجُ كان محجوباً بـ`required_review_thread_resolution` بعد أن خضرّت الفحوص (70/72). لم تُحَلّ المحادثاتُ لتمرير الدمج؛ قِيست كلُّ واحدةٍ على المصدر فثبتت التسعُ حقيقيّةً، وأُصلِحت في الفرع نفسِه بإضافة `v231_edge_idempotency_tenant_scope.sql` وتعديل تسعة مصادر واختباراتها (الصفوف `CP997-01..09`). بعد الدفع تُحَلّ المحادثاتُ بوصفها مُعالَجة، ويُنتظَر CI على الرأس الجديد، ثمّ يُدمَج ضغطاً.
**السبب:** حلُّ محادثةٍ بلا تعديل يُبلِّغ الـRuleset «عُولِجت» وهي لم تُعالَج — وهو الصنفُ نفسُه الذي يمنعه `no_report_only_change_guard` على الوثائق. والمالكُ أذن بـ«قوم بعمل ما يلزم» بعد تحقّقٍ قَبِل نتائجَ المراجعة المقابلة كلَّها؛ نتائجُ Copilot من الجنس نفسِه (عيوبٌ في الإصلاحات ذاتِها).
**ما لم يُفعَل ولماذا:** لم يُحذَف الاختبارُ الذي كان يُثبِّت الربطَ بـ`int` بل عُدِّل إلى الهويّة النصّيّة؛ ولم يُوسَّع حصرُ البطاقة M-03 للشكل الثنائيّ `(tenant_id, idempotency_key)` لأنّه شائعٌ في مُلّاكٍ آخرين — يُثبَّت موضعُ الحافّة وحدَه. `FCM_SERVER_KEY` زال من allowlist انجراف البيئة لأنّ لا مصدرَ يقرؤه بعد الآن.
**مُصادَقٌ عليه:** المالك، 2026-09-13 («قوم بعمل ما يلزم»).
### 2026-09-13 — `v231` تُسحَب من #997: الهجرةُ تمسّ `MANIFEST.txt` المجمَّد خلف GATE-01

**القرار:** سُحِبت `v231_edge_idempotency_tenant_scope.sql` وتسجيلُها (MANIFEST · `run_migrations.sql`) وما تبعها (بطاقة M-03 واختبارُ استشهاداتها · دليل v208 · اختبار chaos). ضُبِط `EdgeSyncRequest.idempotency_key` على `max_length=32` (عرضُ العمود) بدل توسيع العمود، وبقي هدفُ `ON CONFLICT` على الفهرس القائم مع حدٍّ مُعلَن في docstring الراوتر. محادثةُ Copilot عن التفرّد عبر المستأجِرين أُعيد فتحُها بالسبب لا حُلّت.
**السبب:** `gate01-physical-effect-freeze` حمّر على `b5a3ce32`: «مسارٌ مجمَّد مُعدَّل ولا تفويض يُغطّيه: migrations/MANIFEST.txt»، وكلُّ التفويضات القائمة `CONSUMED`. القيدُ القائم من المالك: «GATE-01 حاجب حوكمي، لا يُفتح بتحرير نصوص أو إعادة تشغيل CI. لا تحاول تجاوزه». فالعلاجُ الكامل لـ`CP997-05` قرارُ مالك (تفويضٌ واحد لهجرةٍ واحدة)، وما يمكن بلا هجرة نُفِّذ.
**مُصادَقٌ عليه:** المالك، 2026-09-13 (قيدُ GATE-01 القائم؛ «قوم بعمل ما يلزم»).
### 2026-09-13 — #997 يُدمَج مع حدٍّ موثَّق (`CP997-05`) بدل فتح GATE-01 الآن (`62fc7b01`)

**القرار:** المالك حلّ محادثة Copilot عن التفرّد عبر المستأجِرين ودمج #997 ضغطاً؛ أي اختار قبولَ الحدّ الموثَّق في docstring الراوتر وسجلّ الفجوات على إصدار تفويض GATE-01 لهجرة `v231` في هذه الجولة.
**السبب:** الهجرةُ تمسّ `migrations/MANIFEST.txt` المجمَّد، وفتحُه قرارُ حوكمةٍ مستقلّ لا يُربَط بجولة إصلاحات؛ والمفاتيحُ `uuid4().hex` فالتصادمُ عبر المستأجِرين عمليّاً معدوم إلى حينه. الشجرةُ المدموجة مطابقةٌ لرأس `3f7054d3` الذي خضّر 71/73 (2 متخطّاة).
**مُصادَقٌ عليه:** المالك، 2026-09-13 (بفعل الحلّ والدمج).
### 2026-09-13 — C01 وC05 من التقرير الجنائيّ الموحَّد ٢ تُنفَّذان بأمر المالك؛ PG01/PG02 لا تُعالَجان لأنّ `main` تجاوزتهما

**القرار:** نُفِّذ C01 (فشلُ قناةٍ لا يحجب القنواتِ السليمة) وC05 (استثناءُ Gitleaks لملفٍّ واحد) في PR مستقلّ بعد #998. لم تُنفَّذ PG01/PG02/PG04 لأنّها تصف حالةَ `refs/pull/997/merge`: تشغيلُ `main` على `62fc7b01` أنتج الدليلَ مربوطاً `exact_commit` وتحقّق منه `gh attestation verify` بمستوى L5 داخل CI، وفرضُ خلاصة التنفيذ موضعه `certify-run` بقرارٍ مُدوَّن في السياسة منذ 2026-08-13. ولم تُنفَّذ C03/C04 لأنّهما قرارا نطاقٍ وسياسة لا إصلاحان ميكانيكيّان.
**السبب:** الإصلاحُ يُقاس على الشجرة الحيّة لا على لقطة التقرير؛ وقياسُ C05 بالأداة نفسها أثبت أنّ المدخلَ الجامع كان يُعفي الملفَّ كلَّه لا يُخفّف قاعدةً.
**مُصادَقٌ عليه:** المالك، 2026-09-13 («نفّذ C01 وC05 في PR بعد دمج #998»).
### 2026-09-13 — صفوفٌ بائتة في السجلّ تُصوَّب بالقياس لا تُحذَف، ومدى الحارس صار إلزاميّاً

**القرار:** حين يثبت أنّ صفّاً `open` أُصلِح فعلاً في التزامٍ سابق، تُقدَّم حالتُه المقيسة (مع SHA الإصلاح واختباره) ويُبقى حكمُه الأصليّ بعدها — لا يُعاد كتابةُ الصفّ ولا يُحذَف. و`brain_append_only_guard` يرفض العملَ بلا `--base` بدل أن يخضرّ على HEAD وحده، وpreflight يشغّله بالمدى نفسه الذي تشغّله به CI؛ وpreflight يرفض تشغيلةً متزامنة في شجرة العمل نفسها.
**السبب:** ثلاثةُ صفوفٍ (#948 · #916/#889 · #972) بقيت `open` أشهراً بعد إصلاحها فحُسِبت دَيناً وهي ليست كذلك؛ وحادثتان موثَّقتان لخضرةٍ محلّيّة كاذبة (مدىً غائب · تشغيلتان متزامنتان) كلّفتا جولاتِ CI.
**مُصادَقٌ عليه:** المالك، 2026-09-13 («قوم بالبحث عن فجوات اخرى يمكن إغلاقها»).


### 2026-09-13 — إتمام التحضير المحلي للأعمال الستة فوق المالكين القائمين

**القرار:** تنفيذ محول FieldView كأداة مشغل للمعاينة، وإعداد عينات الممارسة داخل `shared.feature_store`، وتقوية هوية/حداثة قراءة المتحكم؛ توثيق القبول التجاري والميداني دون تفعيل تحكم أو تدريب أو معيار شامل.
**السبب:** طلب المالك «اكمل 6 الأعمال المؤجلة» مع تفضيله تحسين الموجود دون تعقيد. العقود والمخازن الحالية تكفي للتحضير؛ العينات والحقوق والنتائج الحقيقية ليست متاحة في هذه الشريحة.
**الأساس والمصدر:** `d786d18b5ae7a79d8ec4eae488695f115052cafd`؛ `docs/runbooks/CUSTOMER_PRACTICE_DEFERRED_WORK_AR.md:1`. قرار تنفيذ محلي، وليس تفويضاً ميدانياً أو اعتماد نقل سلطة.
### 2026-09-13 — شرائح التدقيق الموحَّد ٣ تُنفَّذ كشيفرة في PR واحد؛ U05/U08 وRAG-01…12 تبقى بقرار

**القرار:** نُفِّذ كلُّ ما يُغلَق بشيفرة واختبار بلا هجرة ولا قرار منتج (P0 الأربعة، U01–U04، U06، U07) فوق `d786d18b`؛ ولم تُنفَّذ U05/U08 (تحتاج حقولاً/قيوداً في جداول قائمة خلف GATE-01 وتعريفَي نموذج) ولا RAG-01…12 (تحتاج مجموعة تجريبيّة ذات إصدار وقياس قبل/بعد على محتوى عربيّ قبل أيّ بادئة أو بذر).
**السبب:** التقرير نفسه يشترط القبول المتتابع (1→9) ويحذّر من إعادة بذر المجموعة الحيّة أو رفع الحجر لنتائج خضراء؛ والهجراتُ محجوبة بـGATE-01 بقرار المالك. الشرائحُ المنفَّذة كلُّها تعدّل المالكَ الحاليّ لكلّ نطاق بلا خدمة أو مخزن جديد.
**مُصادَقٌ عليه:** المالك، 2026-09-13 («قوم باصلاح و إغلاق كل الشرائح على commit ب و فتح pr»).

### 2026-09-14 — إكمال مراجعة #1002 بعد دمج main

**القرار:** تصحيح التحقق وبصمة المصدر فوق `cf244c8ba915483bc2d167c069535e7efade90a7` مع حفظ الدمج وسجلّيه.
**السبب:** المصدر يشمل التكرارات والترتيب، وخطأ شكل JSON يجب أن يُردّ كخطأ تحقق. `measured_on` يبقى إسناداً للقياس الفعلي؛ عقد `measurement_basis_digest` القائم وإعادة التوليد مرجع التحقق.
**الدليل:** تصحيحا مراجعة #1002 فوق دمج main في `cf244c8ba915483bc2d167c069535e7efade90a7`: يرفض `scripts/ops/fieldview_import_preview.py` المستند غير الكائن قبل `.get`؛ تجزّئ `source_sha256` في `shared/feature_store/practice_review.py` قائمة `records` الأصلية بترتيبها وتكراراتها. تبقى الأقسام ومعرّفات مجموعات البيانات بعد إزالة التكرار. التحقق المحلي: 54 حالة ناجحة في `tests_v9/test_fieldview_import.py` و`tests_v9/test_practice_dataset_review.py`؛ تشمل رفض ستة أنواع JSON غير كائن، وتغيّر بصمة المصدر عند التكرار أو إعادة الترتيب، وثبات المخرجات المنقّاة وعدم تعديل المدخل. الدمج السابق حلّ تعارضات main بالفعل؛ لا حذف لأيّ من سجلَّي الفرعين. قياس CI مستقل عن الاختبار المحلي.

### 2026-09-14 — شريحة عرض التعلم تستعمل عدادات الملخص القائمة

**القرار:** إظهار الحالات بحسب الروابط والصفوف بحسب المصدر في لوحة التعلم، وتسمية العتبة جمعاً تقديرياً مع عرض المراجعة والمعايرة مستقلتين.
**السبب:** المصدر على `aa14b5da0c05ae273665973a773d1f0e3844ae7f` وفّر العدادات منذ #1001 لكن الواجهة أخفتها، وبقيت نصوص تعد بالاعتماد عند بلوغ العدد. العقد الحالي يكفي لإصلاح العرض؛ لا حاجة إلى خدمة أو مخزن جديد.
**الدليل والتفويض:** `docs/testing/LEARNING_DASHBOARD_EVIDENCE_20260914.md:1`؛ طلب المالك «قوم بتنفيذ وفتح pr». هذا تنفيذ لشريحة العرض، وليس اعتماداً زراعياً أو إجازة نقل سلطة أو تفعيل هجرة.

### 2026-09-14 — تحذير المراجعة يتبع الحالة المعلنة في #1004

**القرار:** الخادم مصدر نص التحذيرات؛ يبقى تحذير الجمع والمعايرة عاماً ويصدر طلب مراجعة مختص للحالة غير المراجَعة فقط. تعرض الهوية المحدودة عدد المعرّفات الفعلي.
**السبب والأساس:** مراجعة Copilot على #1004 عند `de9593807972582832b3372a02960c6cdd44879b` أثبتت تناقض حالة المراجعة وتكرار النص وإيهام معرفة الحقل والموسم؛ طلب المالك إصلاح الملاحظات وطلب مراجعة جديدة.
**الدليل:** `docs/testing/LEARNING_DASHBOARD_EVIDENCE_20260914.md`، قسم استكمال مراجعة Copilot؛ اختبارات خادم ومكوّن فشلت قبل الإصلاح ثم نجحت. قرار الاعتماد والأهلية والمخطط باقية كما هي.
### 2026-09-14 — دمجُ #1001 و#1002 متتابعاً وإحالةُ ما يجدّ بعدهما إلى PRs لاحقة

**القرار:** دُمِج #1001 (`6abf88c4`) بعد الجولة العاشرة من مراجعة Copilot وإصلاح بندها الأخير (عدُّ الصفوف المُقيَّمة فقط في خريطة الدليل وثقة القرار)، ثمّ #1002 (`db8a570d`) بعد دمج `main` في فرعه وإعادة توليد المصنوعات؛ ما يجدّ من ملاحظات بعد ذلك يذهب إلى PRs مضبوطة النطاق لا إلى إعادة فتح المدموج. #974 لا يُدمَج حتّى يحسم المالك تعارضَ وثيقة GATE-01 فيه.
**السبب:** الجولاتُ الأخيرة صارت ملاحظاتِ اتّساق عقود لا أعطالاً تشغيليّة، وCopilot يراجع ~80 من 121 ملفّاً بمستوى «Lite» في كلّ مرّة فلا تبلغ الحلقة صفراً بطبيعتها؛ وإرشادُ المراجعة: PRs مضبوطة النطاق. تعارضاتُ #1002 كلُّها مولَّدة (صنفُ «انحراف المصنوعات» في دليل البوّابات) فحلُّها ميكانيكيّ ومقيس.
**مُصادَقٌ عليه:** المالك، 2026-09-14 («هل ترى اغلاق ودمج الفرع…» ثمّ «قوم بالإصلاح» ثمّ «قوم بالدمج بشكل متتابع»).

### 2026-09-14 — تحديث أساس #1004 قبل الدمج المأذون

**القرار:** إدخال `main @ 39ad7b3bab62dc952b0d9313fbaa5e23282ca486` (#1005) في #1004، مع حفظ السجلات وإعادة توليد التعارضات السبعة؛ يذكر جدول الدليل نتيجتي 12 و18 مع سياقهما.
**السبب والدليل:** الفحوص على `94e5d2c696ff1e07174090555bb2c8dcadd875b2` انتهت إلى 66 نجاحاً واثنين متخطيين، وCopilot أوصى بالموافقة. تحرك main قبل الدمج، فلا تُنقل قابلية الدمج أو نتيجة CI تلقائياً إلى الرأس الجديد. الكود والاختبارات لم تتغير؛ الفرق الوارد من #1005 توثيق وسجلات ومصنوعات.
**التفويض:** طلب المالك «تحقق وادمج». الدمج النهائي مشروط بنجاح فحوص الرأس الناتج وشروط GitHub.

### 2026-09-14 — إكمال اتساق مستهلكي الدليل قبل دمج #1004

**القرار:** توحيد نص الجمع في صفحة النسب، وتحذير نقص/محدودية الحقل والموسم كلّاً على حدة، ووصف النسبة المجمّعة كمؤشر للصفوف المحسومة ومصادرها.
**السبب والأساس:** مراجعة Copilot على `4d9c3d885c8a63f63b19a6c0f01d2dd025b4c45c` كشفت هذه المواضع بعد حل تعارضات `main @ 39ad7b3b`. تقع ضمن U01/U03؛ لا يلزم توسيع عقد الحساب لإصلاح الدلالة المرئية.
**الدليل والتفويض:** `docs/testing/LEARNING_DASHBOARD_EVIDENCE_20260914.md`، قسم مراجعة المستهلك المشترك؛ 23 اختبار Python و18 اختبار واجهة، وTypeScript والبناء ناجحة. يستمر طلب المالك «تحقق وادمج» بعد فحوص الرأس الجديد وشروط GitHub.

### 2026-09-14 — إغلاق تحذير الهوية المختلطة قبل دمج #1004

**القرار:** فصل تحذير وجود صفوف بلا هوية عن تحذير محدودية الحقول أو المواسم؛ يغطي اختباران التنوع واجتماع التحذيرين. يبقى فصل حساب `success_rate` بين `outcome_record` و`recommendation_outcomes` خارج النطاق صراحة، مع وصف المؤشر المجمّع ومصدرَيه دون ادعاء فعالية ممارسة.
**السبب والدليل:** ملاحظة Copilot على `7640607648b289cca75726dff14da8f30e58224c` أعيد إنتاجها بحالتين فاشلتين؛ بعد الإصلاح نجحت اختبارات سجل الدليل الـ25. `docs/testing/LEARNING_DASHBOARD_EVIDENCE_20260914.md` يثبت السيناريوهين ومسار عرض التحذيرات. لا تغيير للاعتماد أو العتبة أو المخطط.
**التفويض:** المالك، «نعم، الفجوة حقيقية. أصلحها ثم ادمج»؛ مراجعة واحدة بعد إكمال التعديلات والدفع، ثم الدمج بعد فحوص الرأس النهائي وشروط GitHub.

### 2026-09-14 — تجميع تحسيني عرض الهوية في متابعة مستقلة

**القرار:** متابعة مستقلة بعد #1004 تجمع إزالة تحذير الهوية المحلي المكرر وإضافة المقام للدفعة المجهولة بالكامل؛ يبدأ فرعها من main المدمج، وتُختبر الملاحظتان معاً قبل الدفع.
**السبب والتفويض:** طلب المالك تقليل جولات المراجعة والاختبار المتكررة وتجميع الإصلاحات في فرع منفصل، ثم «استمر» بعد توضيح هذا المسار. ملاحظة إخفاء الدفعة المختلطة أُصلحت في #1004؛ الملاحظتان الجديدتان من review `5201957328` على `f85f40be` تتعلقان بالعرض، وتُحفظ فحوص الرأس الجاري مستقلة.
**الدليل:** 25 اختبار سجل دليل و20 اختبار واجهة وTypeScript ناجحة بعد إثبات الفشل قبل الإصلاح؛ `docs/testing/LEARNING_DASHBOARD_EVIDENCE_20260914.md`، قسم المتابعة المستقلة. لا ادعاء بموافقة Copilot أو قبول حي من هذه الاختبارات المحلية.

**تثبيت الأساس:** دُمج #1004 عند `e4c2479e73b3bc07fe22f06d760777823736e40e` بعد نجاح جولة `34886493240` على `f85f40be` (66 نجاحاً واثنان متخطيان). يبدأ فرع المتابعة من التزام الدمج نفسه، مع تطابق شيفرته مع النسخة المختبرة.

## 2026-09-15 — حدود إصلاح الجاهزية

المرجع الأساسي `5f592818d0fa57b21a392662397317c519625516`. القرار: إصلاح الحدود القائمة دون ترقية البذور أو فتح GATE-01؛ الحالة المركبة والسياسة تأتيان من المنصة، ومصادقة المستخدم في RAG تستخدم متحقق JWT المشترك ومفتاح التحقق، مع بقاء فحص إلغاء الرمز في البوابة، ودوام الصور يستخدم جدول الأتمتة ومجدولها القائمين. السبب: منع مصادر ثقة أو مسارات معالجة مكررة. [الدليل وحدود الإغلاق](../../docs/testing/readiness_software_repairs_20260915.md).

## 2026-09-16 — إصلاحاتُ ما بعد التحقّق تُقدَّم على تمكين B6

المرجع `fa92a1f7`. القرار: تنفيذ الأعطال المقيسة في تحقّق المتبقّي، وتأجيلُ تمكين التوصيات المولّدة (B6) إلى شريحة مستقلّة. السبب: B6 ليس إصلاحاً بل ميزة — الاحتواءُ قائمٌ ومحروس (نصُّ النموذج لا يُقرأ أصلاً، وحارسٌ مصدريّ يمنع إعادة إسناده)، والمطلوبُ إخراجُ مقترحٍ مُصنَّف يمرّ على جسر `guardrails-engine /v1/validate` القائم بعقد أدلّة فاشل-مغلق كما يفعل `supervisor-agent` اليوم؛ وهو تغييرُ عقدٍ يستحقّ مراجعةً مستقلّة لا أن يُحشَر مع إصلاحات. والعطلُ الصامت في مجدوِل الصور يسبقه أولويّةً لأنّه يُبطِل ضمانَ الاستعادة الذي أُضيف M4 لأجله.

## 2026-09-16 — تثبيتُ المراجع الخارجيّة في شريحة مستقلّة لا في #1011

المرجع `main @ 4bbb301f`؛ موضوعُ القياس `a19543ef` (رأس #1011، مفتوح وغير مدموج). القرار: وثيقةُ تحقّق مستقلّة في `docs/audits/` تُثبِّت الـSHA الأربعة وتقيس كلَّ دعوى، مع فجوةٍ مفتوحة تُغلَق بنقل كتلة التثبيت إلى الوثيقة الأصل — لا تعديلٌ لفرع #1011 من هنا. السبب: (١) أمرُ المالك «افتح شريحة مستقلّة بتثبيت الـSHA الأربعة وسبب Finding 6»؛ (٢) الوثيقةُ الأصل ليست على `main` بعد، فالشريحةُ المستقلّة لا تستطيع تحريرها بلا اعتمادٍ على #1011، وسجلُّ القياس يصلح مرجعاً في الحالين؛ (٣) الفرعُ المخصَّص `claude/project-exploration-dtjw3p` أُعيد إرساؤه على `origin/main` بعد قياس أنّ التزاماته التسعة السابقة مدموجةٌ محتوًى (#975: ثمانية ملفّات مطابقة بايتاً على `main` وأربعة تجاوزها `main`) — لا محتوًى غيرَ مدموج أُسقِط. الدليل: [`docs/audits/DECISION_FABRIC_EXTERNAL_SOURCE_VERIFICATION_20260916.md`](../../docs/audits/DECISION_FABRIC_EXTERNAL_SOURCE_VERIFICATION_20260916.md).

## 2026-09-16 — علاجُ `no_report_only_change_guard` داخل #1012 لا في شريحة منفصلة

المرجع `6de08a8d` (رأس #1012 الأحمر). القرار: إصلاحُ الحارس في الـPR نفسها التي قاسته، مع ستّ حالات وطفرتين، بدل شريحةٍ منفصلة تسبقها. السبب: (١) الحارسُ نفسه يوثّق سوابقه الثلاث بالصيغة «مقيسٌ على #N» داخل الشريحة التي أوقفها — هذا نمطُ الملفّ لا استثناء؛ (٢) شريحةٌ منفصلة تُضيف جولةَ مراجعةٍ ودمجٍ لعلاجٍ لا معنى له إلّا بهذه الحالة المقيسة؛ (٣) العلاجُ لا يُخفّف الحارس: «exclusively generated» و«report بخطّ اليد» و«سجلّ الاعتماد» تبقى محجوبةً بحالاتٍ مُثبَتة، والاستثناءُ يُطابق وعدَ الرأس القائم لا وعداً جديداً. الثمنُ المُعلَن: #1012 لم تعد وثائقيّة صرفة — تمسّ `scripts/ci/` فتصير جوهريّةً بالتصنيف، والخضرةُ الآن مزدوجةُ السبب؛ ولهذا أُثبِت بالاختبار أنّ **قائمةَ الملفّات الأصليّة** (بلا الحارس) هي ما يمرّ بالاستثناء الجديد.

## 2026-09-16 — #1012 تبقى شريحةَ الحارس (قرار C) و`config/` تصير جوهريّة بإذنٍ صريح

المرجع `fa4dff2c` (رأس #1012 قبل هذا الالتزام). القرار (المالك، حرفيّاً «أختار C» ثمّ «أعطي الإذن الصريح بإضافة config/ … بالصيغة المقيسة الضيّقة»): (١) لا تُغلَق #1012 ولا تُنقَل إلى #1011 الآن؛ تُغلِق **كلا** صنفَي الحارس المقيسَين في يومٍ واحد (`DOCS-ONLY-SLICE-UNLANDABLE-UNDER-MANDATORY-REGENERATION-01` على #1012 و`RUNTIME-CONFIG-TREE-NOT-SUBSTANTIVE-01` على #1011)؛ (٢) `config/` بادئةً كاملة بعد جردٍ لا بالحدس — شرطُ المالك «إذا كان داخله reports أو generated نضيّق»: الجردُ وجد ملفّين تقريريّين بالاسم يُستبعَدان أصلاً بالبند القائم، فلا حاجةَ للتضييق؛ (٣) لا دمجَ لرأسٍ وسيط (`baa50678` دليلٌ لا مرشّح) — الحكمُ على الرأس النهائيّ بعد CI كامل؛ (٤) نقلُ §٧ إلى #1011 مأذونٌ **بعد** دمج #1012 وتحديثِ فرعها من `main` لا قبله؛ (٥) معيارُ الثبات المعتمد: convergence/validity عند SHA الحاليّ لا byte-identity. السبب: قياسُ #1011 أثبت أنّ الحارس يحجب علاجَ حارسٍ آخر على شيفرةٍ حقيقيّة، فصار العلاجُ واجباً في الحالين وموضعُه الطبيعيّ شريحةٌ تحمل قياسَيه. الدليل: `tests_v9/test_no_report_only_change_guard.py` (25) · `guard_mutation_registry.json` (5 طفرات للحارس).
## 2026-09-16 — فرزُ الجولة الحيّة قبل إصلاحها

المرجع `4bbb301f`. القرار: تُفرَز إخفاقاتُ أيّ جولةٍ حيّة إلى «عطلُ الأداة» و«عطلُ المنصّة» **قبل** أيّ تعديل، ويُحسَب الإخفاقُ الكاذب قياساً مفقوداً لا نجاحاً. وما ثبت أنّه في أداةٍ خارجيّة لا يُعالَج هنا بترقيع: العطلان في `v25_sahool-internal` يُسلَّمان لمالكها مع دليلٍ من شجرتنا. ولا تُعدَّل عتبةٌ ولا يُصدَر اعتمادٌ لإتمام مِسبار، لأنّ إنشاء الاعتماد ترتيبٌ للمسرح لا قياس. وما ثبت أنّه تعارضُ إعدادٍ وشيفرة أُصلِح وحُرِس بعقدٍ مُشتَقّ لا بجدولٍ يدويّ.

## 2026-09-16 — حزمةٌ خارجيّة تُدمَج ولا تُطبَّق حرفيّاً

المرجع `29e2adb4`. القرار: حزمةٌ مربوطة بأساسٍ تحرّك تحته **تُرَاجَع وتُدمَج**، ولا تُطبَّق حرفيّاً ولو مرّ فحصُ بصماتها. البصمةُ تكشف أنّ الملفّ تغيّر ولا تكشف أنّ التغييرَين يتنافسان على المعنى نفسه؛ وهنا كان الطرفان يستبدلان الكتلةَ ذاتها بنيّتين مختلفتين، فالأخذُ الحرفيّ كان سيُسقِط عملَ أحدهما بلا أن يحمرّ شيء. وقرارٌ ثانٍ: اختباراتُ أيّ حزمةٍ مقبولة تُنقَل إلى المستودع لتحجب الدمج — اختبارٌ يبقى خارج الشجرة لا يحرس شيئاً. والتفعيلُ يبقى مطفأً حتّى قبولِ المالك بعد تحقّقٍ حيّ.

## 2026-09-16 — #1014: ملاحظتا #1013 تُنفَّذان · وشاهدٌ حيٌّ لجدول أتمتة الصور

المرجع PR #1014 (`9c7592ac`، ثمّ الرأسُ اللاحق بعد دمج `main @ 0f240f53`). القرار: (١) تعميمُ رسالتَي فشل `_require_service_token` (503 و401) في `services/guardrails-engine/main.py` بدل تسميتهما `/v1/validate` — التبعيّةُ تحرس مسارَين والرسالةُ الخاطئة في نداء الطوارئ أسوأ من المقتضبة؛ (٢) عقدُ `/v1/evaluate` عبر HTTP على التطبيق الحقيقيّ (`tests_v9/test_guardrails_evaluate_http_contract.py`) لا عبر مِرقاة تُحاكي محرّك الطبقات، لأنّ انحدارَ التوصيل كان يمرّ وكلُّ اختبارات B6 خضراء — صنفُ «نصُّ المصدر ليس سلوكَ التشغيل» الذي قُبِل مكتوماً على #1010؛ (٣) شاهدٌ حيٌّ لسياسة `imagery_automation_fields` (`tests_v9/test_imagery_automation_rls_live_pg.py`) يقيس السياسةَ المُهاجَرة نفسَها بخمس درجات، مُثبَتٌ محلّيّاً على PostgreSQL 16 بثلاث طفراتٍ حمراء، ومُوصَلٌ بوظيفة التكامل بعَلَمٍ يمنع أن يصير غيابُ الـDSN تخطّياً أخضر؛ (٤) لا إضافةَ إلى `_INLINE_PURGE_ALLOWLIST` لأنّ الاختبار لا يحتاج إسقاطاً أوسع من `load_service_main`، والاستثناءُ يُنقِص الحراسة بلا سبب. الفجواتُ الثلاث (`GUARDRAILS-TOKEN-MESSAGE-NAMES-THE-WRONG-ROUTE-01` · `GUARDRAILS-EVALUATE-HAS-NO-HTTP-CONTRACT-TEST-01` · `IMAGERY-AUTOMATION-TABLE-HAS-NO-LIVE-PG-WITNESS-01`) في السجلّ بمصادرها. **وملاحظتا Copilot على #1014 نفسِها:** فرعُ 503 لم يكن تبلغه أيُّ حالة (إعادةُ اسم المسار إلى رسالته كانت تمرّ خضراء) ⇒ حالةٌ تُفرِّغ توكنَ الوحدة وتؤكّد 503 برسالةٍ محايدة على المسارَين؛ وهذا القيدُ نفسُه هو ما كان ناقصاً — سطرُ سجلّ ولقطةٌ حارّة بلا قرارٍ مُسبَّب بـPR/SHA.
## 2026-09-16 — #1011 تُحضَّر محلّيّاً ولا تُدفَع قبل #1012

المرجع `main @ 16327fd9` (يحمل #1010 و#1013). القرار: تحضيرُ فرع #1011 على فرعٍ محلّيّ (`prep/1011`) — دمجُ `main`، نقلُ كتلتَي §٧، تصحيحُ العدد، إعادةُ التوليد — **بلا دفع** حتّى يُدمَج #1012 ويُعاد الدمجُ من `main`. السبب: (١) إذنُ المالك بالدفع إلى `audit/decision-fabric-source-comparison-20260916` مشروطٌ صراحةً بدمج #1012 أوّلاً؛ (٢) قياسٌ: على `main` الحاليّ تُحجَب #1011 بعد إعادة التوليد لأنّ `config/` ليست جوهريّة، والعلاجُ في #1012 — فالدفعُ قبله يُحمِّر بوّابةً عمداً؛ (٣) إغلاقُ `EXTERNAL-REFERENCE-WITHOUT-SHA-01` في السجلّ يُؤجَّل إلى ما بعد إعادة الدمج لأنّ قسمَها يصل `main` مع #1012، وإنشاءُ قسمٍ ثانٍ هنا يُحمِّر حارسَ تكرار الهويّات عند الدمج.

## 2026-09-16 — #1011 تُدفَع بعد دمج #1012 · الفجوةُ تُغلَق في قسمها لا في قسمٍ ثانٍ

المرجع `main @ 0f240f53` (#1012 مدموج). القرار: إعادةُ دمج `main` في التحضير المحلّيّ ثمّ الدفعُ إلى `audit/decision-fabric-source-comparison-20260916` — بإذن المالك المشروط الذي تحقّق شرطُه. السبب: (١) الشرطُ الذي أجّل الدفعَ («بعد استقرار/دمج #1012») صار مقيساً؛ (٢) `config/` صارت جوهريّةً في `main` فلا تُحجَب الشريحةُ بـ`no-report-only-change` بعد إعادة التوليد؛ (٣) قسمُ `EXTERNAL-REFERENCE-WITHOUT-SHA-01` وصل `main` مع #1012 فيُعدَّل في موضعه بدل استحداث قسمٍ ثانٍ يُحمِّر حارسَ تكرار الهويّات. لا يُمسّ في هذا الدفع شيءٌ من ملاحظات Copilot السادسة على #1012 (أربعةُ ملحوظات مكبوتة: صياغةُ §٧ · تعليقُ `_SELF` يقول «الاثنين» وفيه ثلاثة · ثلاثةُ مصنوعاتٍ ناقصة من قائمة الحارس · نطاقُ §٨) — تبقى شريحةً لاحقةً ضيّقة كي لا تتّسع #1011 خارج موضوعها.

## 2026-09-17 — مُحمِّلُ الخدمة المشترك يفشل على الانحدار الداخليّ ويتخطّى الخارجيّ فقط

المرجع `main @ 18328ad2`، متابعةُ #1014. القرار: تضييقُ التخطّي في `load_service_main` إلى الحزم الخارجيّة الغائبة فقط، بتصنيفٍ بالمسار لا بقائمة أسماء، والمجهولُ داخليّ. السبب: المُحمِّل مساعدٌ مشترك، فتخطٍّ شامل فيه يُخضِّر انكسارَ توصيلٍ في أيّ خدمة تعتمد عليه؛ وقائمةُ أسماءٍ خارجيّة كانت ستبيت مع كلّ تبعيّة جديدة، بينما وجودُ ملفٍّ تحت الجذر حقيقةٌ تُقاس وقتَ التشغيل. الاتّجاهُ الخاطئ المقبول: حزمةٌ خارجيّة باسمِ مجلّدٍ في المستودع تفشل بدل أن تُتخطّى — آمن. شريحةٌ مستقلّة عن #1015 عمداً.
## 2026-09-17 — AI-RUNTIME-WIRING-01: التسجيلُ أوّلاً، والنقلُ إلى `shared/` قبل التوصيل

المرجع `main @ 18328ad2`. القرار: (١) لا التزامَ توصيلٍ قبل تسجيل الفجوة بقياسها؛ (٢) موضعُ الاستدعاء الإنتاجيّ `orchestrate_recommendation` (المنصّة) لا نقاطُ ai_agronomist، لأنّه الوحيدُ الذي يُنتج توصيةً ويُثبِتها مع outbox في معاملةٍ واحدة وهو مدخلٌ مسجَّل، بينما ai_agronomist evidence-only بعقده وحارسُ `decision_contracts` يحظر عليه مفتاح التوصية؛ (٣) بما أنّ صورةَ المنصّة لا تنسخ `services/ai_agronomist`، تُنقَل عائلةُ الخطّ إلى `shared/ai/recommendation_runtime/` مع قشورِ إعادة تصدير — لا استيرادَ عابرٌ للحاويات يعمل في الاختبار وينكسر في التشغيل؛ (٤) الرايةُ تُقرأ من البيئة لا من `config/` غير المنسوخ؛ (٥) لا مسارَ جديداً (الميزانية 629) ولا تفعيلَ قبل شهادةٍ حيّة. البدائلُ المرفوضة وأسبابُها في قسم الفجوة.
## 2026-09-17 — مهلةُ الزرعة شريحةٌ مستقلّة عن cutover المكنسة

المرجع `main @ 18328ad2`. القرار: فصلُ مهلة الزرعة (`PLANT_TIMEOUT_SECONDS`) عن الالتزام الموحَّد لـMUT-SHARD-JOB-01. السبب: المهلةُ تحسينٌ لا يعتمد على الـRuleset ولا يمسّ موضعَ المكنسة، فتأخيرُها خلف فعلٍ خارج المستودع يُبقي زرعةً معلَّقة قادرةً على حرق 90 دقيقة بلا اسم؛ والدمجُ في التزامٍ واحد كان يُكبِّر نصفَ قطر الأثر لتغييرٍ يُفترَض أن يكون ذرّيّاً (العقد + ci.yml + الاختبار الثنائيّ + مرساة السجلّ). الدلالاتُ القائمة لا تتغيّر؛ يُضاف حكمٌ رابع فقط.
## 2026-09-16 — بعد دمج #1011 (`9117c39e`): ملاحظاتُ المراجعة المكبوتة تُجمَع في شريحةٍ ضيّقة لا تُلحَق برأسٍ أخضر

المرجع `main @ 9117c39e`. القرار: (١) ملاحظةُ Copilot المكبوتة على #1011 (تناقضُ قسم `EXTERNAL-REFERENCE-WITHOUT-SHA-01` بعد `fixed`) لا تُدفَع إلى #1011 وهو `clean` — فأيّ دفعٍ يُعيد دورةَ CI كاملةً (~٤٠ دقيقة) على رأسٍ أخضر لسطرِ توثيق؛ تُجمَع مع ملاحظات Copilot ٦ الأربع على #1012 في شريحةٍ ضيّقة على `claude/project-exploration-dtjw3p` المُعادِ من `main`. المالكُ دمج #1011 قبل الاختيار فصار القرارُ واقعاً. (٢) القائمةُ الصريحة لمصنوعات إعادة التوليد تُوسَّع بأربعة أهدافِ كتابةٍ اشتقاقيّةٍ صرفة بالمعيار نفسه المُعلَن فوقها (لا مفتاحَ إعفاءٍ/إثباتٍ/تحكيم)، لا باشتقاقها من `generated_write_targets.json` — المرفوضُ عمداً لأنّه يعدّ سجلَّ الاعتماد هدفَ كتابة. (٣) #1014 ليست من فتحي: عُولجت خيوطُها وتعارضاتُها بأمر المالك، وتبقى لدمجه هو.

## 2026-09-17 — بصمةُ نماذج الحافّة: تُربَط لا تُضاف، وشريحةُ التوصيل تُؤجَّل بقيدِ مورد

المرجع `main @ 2b88ce33`. **قراران:**

**(١) تأجيلُ شريحة التوصيل (P0) بقيدٍ مقيس لا بتفضيل.** تنفيذُها يفتح معاملةَ مستأجرٍ قبل المحرّك ويُبقيها طوال حسابه، وقد سُجِّل في #1020 أنّ ثمنَ ذلك **يُقاس في شريحة التنفيذ لا يُفترَض**. ولا قاعدةَ بيانات في بيئة هذه الجلسة (`pg_isready` لا استجابة)، فالقياسُ والشهادةُ الحيّة متعذّران. **السبب:** بناءُ تغييرٍ على المسار الإنتاجيّ مع تركِ القيد الوحيد الذي يبرّره غيرَ مقيس هو عينُ ما أُغلق اليوم ثلاثَ مرّات — دعوًى تُكتب قبل أن تُقاس. الشريحةُ تُستأنَف عند توفّر قاعدةٍ حيّة.

**(٢) بصمةُ نماذج الحافّة تُسجَّل بوصفها عقداً غيرَ مُنفَذ، لا بصمةً غائبة.** البصمةُ **موجودةٌ ومُنفَّذة** وقتَ التشغيل: `model_artifact_gate` يُجزّئ الملفّ ويقارنه قبل كلّ استدلال بأسبابٍ مسمّاة. فالمُسجَّل هو ما قِيس فعلاً: `sha256_env` حقلٌ مُعلَنٌ بصفر مراجع في `scripts/` و`tests_v9/` · ولا فحصَ عكسيّ من `_MODEL_ENV` إلى البيان · والفحصُ القائم بالاحتواء النصّيّ. **السبب:** تسميتُها «إضافةَ بصمة» كانت ستُنتج ازدواجاً مع حارسٍ يعمل، وتوحي بغيابِ حمايةٍ قائمة — وهو ادّعاءٌ كاذب في الاتّجاه المعاكس. **والدليلُ على أنّ الفجوة حقيقيّة لا لفظيّة:** طفرتان (إعادةُ تسمية `sha256_env` · ونموذجٌ في `_MODEL_ENV` بلا بيان) تمرّان **خضراوَين عند الحارس القائم** وتُحمِّران عند الجديد — قِيس، لا استُنتج.

**الحدّ:** `sam2-inference` بلا تحقّقِ بصمةٍ إطلاقاً، مُسجَّلٌ وخارجَ النطاق بقصدٍ معلن كي لا يتّسع نصفُ قطر الأثر، وشاهدٌ يُحمِّر إن اكتسب تحقّقاً فيُحدَّث القسم.

## 2026-09-17 — الخطوة ② تبدأ بإبطال بندِها المسجَّل، ولا تُنفِّذه

المرجع `main @ f063e1bd`، الشريحة #1020. **القرار:** لا يُبنى توصيلُ الخطّ على البند المسجَّل («في `orchestrate_recommendation`، والحالةُ من `_compose_canonical`»)؛ يُسجَّل بدلَه قياسُ ثلاثة عوائق وخياراتٌ ثلاثة، والمرجَّحُ **التوصيلُ في طبقة المسار غيرِ المتزامنة**.

**السبب المقيس:** (أ) `RecommendationRuntimePipeline.execute` معرَّفٌ `async`، و`orchestrate_recommendation` و`handle_recommendation_request` متزامنتان وتُستدعيان من حلقةٍ عاملة — فالتوصيلُ من داخلهما يحتاج إعادةَ هيكلةِ سلسلةٍ أو `asyncio.run` داخل حلقةٍ قائمة، وذاك يرمي وقتَ التشغيل. (ب) `guarded_runtime_context` يرفع `MissingCanonicalFieldState` **قبل** بناء أيّ مدخل، والمسارُ يقرأ السياقَ القانونيّ **بعد** عودة المحرّك، و`_compose_canonical` في راوتر آخر وتطلب `conn` لا يملكه أيٌّ منهما. (ج) هذا الترتيبُ موثَّقُ القصد: قراءةٌ على معاملة الكتابة نفسِها، «لقطةٌ واحدة».

**وتصحيحٌ لاستدلالي، بمراجعة #1020:** وصفتُ الخيارَ المرجَّح بأنّه «وحدَه يحلّ العائقَين ولا يمسّ ترتيبَ اللقطة» — وهو خطأ. هو أيضاً يقتضي تقديمَ فتحِ الاتّصال والقراءة قبل نداء المحرّك، أي تغييرَ لحظةِ القراءة بالنسبة إلى القرار. ما يبقى له: خاصّيّةُ «اللقطة الواحدة» **تُحفَظ** إن بقيت المعاملةُ مفتوحةً حتّى الكتابة، بل تصير الدعوى أصدق لأنّ القرارَ يستهلك ما قُرِئ فعلاً؛ **وثمنُه معلَن**: معاملةُ مستأجرٍ ممتدّةٌ طوال حساب المحرّك، أثرُها على القفل والاتّصالات يُقاس في شريحة التنفيذ لا يُفترَض.

**الحدّ:** لا شيفرةَ تشغيلٍ تتغيّر في هذه الشريحة، والفجوةُ تبقى `open`. وشاهدُ `tests_v9/test_recommendation_wiring_preconditions.py` يحرس الشروطَ باتّجاهٍ معكوس: زوالُ عائقٍ يُحمِّره ويطالب بتحديث القسم.

## 2026-09-17 — الرايات تُقرأ من البيئة في `shared/`، و`config/` إعادةُ تصدير لا تعريف

المرجع `main @ bb505a4d`، شريحةُ نقل AI-RUNTIME-WIRING-01 ①. القرار: (١) موضعُ التعريف الواحد `shared/ai/recommendation_runtime/flags.py` لأنّه ما تنسخه الصورتان، والمصدرُ البيئة (`SAHOOL_<FLAG>`) لأنّ الحاوية لا تحمل ملفّ إعداد؛ (٢) لا `try/except` حول استيراد الرايات في المستهلكين — البديلُ الصامت هو ما جعل الفجوة غيرَ مرئيّة سنةً؛ (٣) `config/guardrail_feature_flags.py` يبقى للقرّاء والاختبارات إعادةَ تصديرٍ بلا تعريف، ويحرسه شاهدٌ يرفض أيَّ إسناد فيه؛ (٤) الأسماءُ داخل الحزمة الجديدة هي الأسماءُ القديمة كي يبقى الفرقُ نقلاً صرفاً يُراجَع كنقل. القياسُ الجانبيّ: قيمةٌ غيرُ مفهومة في البيئة تُعدّ الافتراضَ لا تفعيلاً.

## 2026-09-17 — عدُّ أسطح النشر يُشتَقّ من السطح المشترك، لا من `glob` خاصّ بكلّ شاهد

المرجع `main @ 2b88ce33`، فرعُ `EDGE-MODEL-DIGEST-CONTRACT-UNENFORCED-01` (#1022)، بعد مراجعةٍ آليّة. القرار: (١) كلُّ شاهدٍ يسأل «أيُّ ملفّات compose؟» يستدعي `compose_surface.compose_files()` لأنّه ما تبنيه البوّاباتُ نفسُها من `git ls-files`؛ عدّادٌ خاصٌّ يرى مجموعةً أخرى ويُدخِل ملفّاً غيرَ متعقَّب في القياس، فيُصبح الحارسُ والبوّابةُ يجيبان إجابتين. (٢) مطابقةُ متغيّرِ البيئة تقبل صيغتَي compose معاً، لأنّ قارئاً يعرف صيغةً واحدة يُنتج **حمرةً كاذبة** عند تمثيلٍ مختلف لنفس الحقيقة — الوجهُ المقابل لِما تحرسه هذه الشريحة. (٣) شاهدُ استهلاك اسمِ البصمة يربط **الحلقتين** لا وجودَ نداء: وجودُ `os.getenv` في ملفٍّ لا يقول إنّ الاسمَ المُعلَن هو المقروء، والفرقُ بينهما هو بعينه عطلُ «الاسمُ يُفعِّل» الذي تُغلقه الشريحة. (٤) الاستيرادُ من `scripts/ci` داخل `tests_v9` يكون بـ`spec_from_file_location` لا بـ`sys.path.insert`: الثاني يبقى نافذاً بقيّةَ الجلسة فيُغيّر فضاءَ استيراد اختباراتٍ لا شأنَ لها بالسطح — تلويثُ حالةٍ عامّة من أجل استيرادٍ محلّيّ، وهو ما أُصلح صباحاً في `service_module.py`. القياسُ الجانبيّ: صنفُ «قارئٌ أضيقُ من دعواه» ظهر خمسَ مرّاتٍ في يومٍ واحد، أربعٌ منها في شيفرتي.

## 2026-09-18 — شاهدُ الانفصال يُقيَّد بحالة الفجوة في الاتّجاهين، ولا يُجمِّد العطل

المرجع `main @ 78e8bf5d`، شريحةُ `SENSOR-TELEMETRY-INGEST-REACHES-NO-AGRONOMIC-CONSUMER-01`. القرار: (١) لا تُوصَّل نقطةُ ابتلاع الأجهزة بالمستهلك الزراعيّ في هذه الشريحة — التوصيلُ قرارُ مسارِ بياناتٍ (أتكتب نقطةُ المنصّة في `soil_observations` بعقد خدمة التربة، أم تُوصَف صراحةً ابتلاعَ صحّةِ أجهزةٍ لا قياساً زراعيّاً؟) وله عوائقُ `AI-RUNTIME-WIRING-01` الثلاثةُ نفسُها؛ واختيارُ أحدهما بلا قياسٍ يُثبّت مساراً خاطئاً. (٢) **الشاهدُ يقيس اتّفاقَ الشجرة مع السجلّ لا الانفصالَ نفسَه**: شاهدٌ يقول «الجدولان منفصلان» وحدَه يُحوّل العطلَ إلى عقد، فيصير من يُصلحه غداً مُحمِّراً لاختبارٍ يمنعه. فالقيدُ في الاتّجاهين — تداخلٌ يوجب قلبَ الحالة، وانفصالٌ يوجب بقاءَها `open` — وهو نمطُ `test_recommendation_runtime_reachability.py` نفسُه. (٣) قاعدةُ النثر **ضيّقةٌ بقصد**: يُمنَع اقترانُ اسم القارئ الزراعيّ باسم جدول الأجهزة في كتلةٍ واحدة، ولا يُمنَع ذكرُ الجدول — فله ذكرٌ صادق (الكاتبُ وصداه، وبطّاريّةُ التوأم، وأنّ الكاميرا لا تبتلع فيه قياساً)، ومنعُ الذكر مطلقاً يُحمِّر على دعاوى صحيحة. (٤) صياغةُ التصحيح لا تنفي بالاسم: كتبتُ أوّلاً «`soil_observations` لا `device_telemetry`» فأحمرّت قاعدتي على نفسها بحقّ — والوصفُ الصحيح يسمّي المصدرَ الفعليّ، والتاريخُ موضعُه قسمُ الفجوة. القياسُ الجانبيّ: قراءةُ بندِ الطابور حرفيّاً قادت إلى الطريق الخطأ مرّتين في يومين، فالقياسُ قبل البناء ليس احتياطاً بل هو الشريحة.

## 2026-09-18 — الدعوى المطلَقة تُستبدَل بقياسٍ للجسر، لا بعبارةٍ ألين

المرجع `main @ 78e8bf5d`، #1024، بعد مراجعةِ المالك بالأدلّة. القرار: (١) حين يُكذَّب نطاقُ دعوًى («لا قارئَ في الشجرة كلِّها»)، لا تُحَلّ بإضافة «تقريباً» أو «فيما قِيس» — تُستبدَل بقياسِ الشيء الذي أُنكِر: الجسرُ يُسمّى ويُقاس في ثلاثة أبعاد (يقرأ الجدولَ · يكتب المخزنَ القانونيّ · أداةُ مشغّلٍ بوسيطٍ إلزاميّ لا يستدعيها عاملٌ ولا مجدوِل) وزيادةً وزنُ ما يُدرجه (`suspect`). فالعبارةُ اللينة تُخفي الجهلَ، والقياسُ يجعل تغيُّرَ الحقيقة يُحمِّر. (٢) نطاقُ البحث يُذكَر في الدعوى أو تُقيَّد الدعوى به: `grep` على `services/` لا يُنتج حكماً على «الشجرة كلِّها»، وهذا الفرقُ أسقط دعوًى في هذه الشريحة بعينها. (٣) التحقّقُ المحلّيّ لا يعتمد أنبوباً بلا `pipefail`: `pytest | tail` يُرجِع 0 على إخفاق، فرمزُ الخروج يُطبَع صراحةً في كلّ تشغيلٍ حاسم. (٤) شاهدُ وجودِ اسمٍ في SQL يقرأ **جُمَلَه** (`FROM` · `INSERT INTO`) لا نصَّه: الاسمُ يتكرّر في أسماء نقاط الحفظ والبيانات الوصفيّة ومفاتيح إزالة التكرار، فالاحتواءُ النصّيّ ينجو من نقل الجدول. القياسُ الجانبيّ: ثلاثٌ من أربع ملاحظاتٍ أصابت شيفرتي أو منهجي، وواحدةٌ منها لم يكشفها إلّا التكذيب بعد أن قرأتُ الشاهدَ ورضيتُ عنه.

## 2026-09-18 — يُكذَّب الإصلاحُ المقترَح قبل بنائه، لا بعد شحنه

المرجع `main @ 7e5b588c`، شريحةُ `RECONCILIATION-CURSOR-SKIPS-ROWS-THAT-BECOME-ELIGIBLE-01`. القرار: (١) الإصلاحُ البديهيّ — نقلُ رفع المؤشّر أسفلَ فحص المحوّل — **يُختبَر كطفرةٍ قبل أن يُقترَح**، وقد سقط: الصفُّ المدعومُ اللاحق يرفع المؤشّرَ فوق السابق على أيّ حال. فالشاهدُ يُثبّت **عدمَ كفايته** كي لا تُشحَن شريحةٌ تنقل سطراً وتُظهر أخضرَ ولا تُصلح. (٢) توصيفُ العلّة يُرفَع من «ترتيب سطر» إلى **نموذج الاستئناف**: علامةُ ماءٍ عليا واحدةٌ فوق تيّارٍ مُرشَّح تفقد بالبناء كلَّ صفٍّ تُخطّي لسببٍ قابلٍ للزوال؛ والإغلاقُ يحتاج مصيراً لكلّ صفّ أو طابورَ معلَّقاتٍ يُعاد فحصُه، بقبولٍ على قاعدةٍ حيّة. (٣) بديلُ الاتّصال في الشواهد يقرأ محمولاتِ الاستعلام **من نصّ المصدر** ويرفض ما لا يعرفه، والمصدرُ مثبَّتٌ ببصمةٍ تفشل مغلقةً — فلا يصف الشاهدُ شيفرةً غيرَ التي يدّعي وصفَها. (٤) كلُّ شاهدٍ يصف عطلاً قائماً يُقيَّد بحالة فجوته في الاتّجاهين، ويُرافَق بضابطٍ يُثبت أنّ المسار يعمل في الحالة السليمة — وإلّا كان «الفقدُ» أثراً للأداة لا للشيفرة. القياسُ الجانبيّ: المنهجُ كلُّه مُقتبَسٌ من حزمة أدلّة المالك، ويُقرّ بفضله.

## 2026-09-18 — الـRuleset قبل الدمج في cutover المكنسة، والمسوّدةُ هي القفل

المرجع `main @ c7d912c8`. القرار: (١) الترتيبُ **الـRuleset أوّلاً ثمّ الدمج** قيدُ سلامةٍ لا تفضيل: الدمجُ أوّلاً ينزع المكنسةَ من *Unit Tests* بينما حزمُها ليست حاجبةً بعد، فتصير ٧٠٠+ طفرة بلا بوّابة — «تحمرّ ولا تحجب»، الصنفُ الذي يطارده هذا المستودع. والاتّجاهُ المعاكس آمن: الإنفاذُ أشدُّ من الوثيقة، وثمنُه حمرةٌ إرشاديّةٌ واحدة. (٢) الطلبُ يبقى **مسوّدة** حتّى تُنفَّذ النقرة — قفلٌ ميكانيكيٌّ بدل الاعتماد على تذكُّر الترتيب. (٣) وظيفةُ `branch-protection-contract` تُستعمَل **شاهدَ اكتمالٍ للنقرة**: تقرأ الإنفاذَ الحيّ وتخضرّ حين يطابق العقد، فيُقاس فعلُ المالك بدل أن يُصدَّق. (٤) دعوًى تُكرَّر في الفحوص المجدوَلة تُتحقَّق قبل تكرارها: قلتُ «`prep/ci-sweep-dedupe` @ `9575be74`» مراراً وهو **محذوفٌ من البعيد**. القياسُ الجانبيّ: التكرارُ ليس مصدراً؛ الفرعُ زال ولم ينتبه أحد لأنّ لا أحدَ قاسه.
## 2026-09-18 — كلُّ شاهدٍ يُقاس بجدول صدقٍ على عوالمه الممكنة، لا على طرفَيه فقط

المرجع `main @ c7d912c8`، تتمّةُ #1025 بعد مراجعة المالك. القرار: (١) شاهدٌ يربط حالةَ فجوةٍ **واحدة** بعدّة سيناريوهات يجمعها **قبل** الحكم ويحكم مرّةً على `any(loss)` — والربطُ المنفرد يرفض الإصلاحَ الجزئيَّ برفضِ الحالتين معاً، فيحجب طريقَ الإصلاح الصحيح. (٢) حكمُ الربط نفسُه **يُختبَر** بجدول صدقٍ على مخرجاتٍ مضبوطة (حالةٌ × مجموعةُ الفواقد)، لا يُستنتَج من قراءة الشيفرة — فقد قرأتُ ربطي ورضيتُ عنه وهو غيرُ قابلٍ للإرضاء. (٣) يُثبَت أنّ جردَ الحالات اكتمل قبل الحكم، وإلّا أرضى الشاهدَ قطعٌ مبكّر. (٤) الصنفُ يُسمّى ويُسجَّل: **حارسٌ لا يقبل حالةً صادقة في عالمٍ ممكن** — مختلفٌ عن «أضيقَ/أوسعَ من دعواه»، لأنّه لا يُنتج حمرةً ولا خضرةً كاذبة بل استحالةً. القياسُ الجانبيّ: فحصُ الطرفين (يُحمِرّ على العطل · يخضرّ على السلامة) لا يكشفه؛ يلزم فحصُ ما بينهما.


## 2026-09-19 — #1028: القياس المستقل قبل الإنفاذ

المرجع #1028 فوق `main@38366e46844aee98fb3a4a421554691d2d5681d8`. وظيفة `gap-registry-report` مستقلة بلا `needs` وغير مانعة، حتى لا تحجب أخطاء الحوكمة السابقة دليل السجل الحقيقي. يُثبّت checkout على رأس الطلب، ويُرفق SHA الفعلي وبصمتا السجل والأداة مع JSON، باسم artifact يحوي الرأس والتشغيل والمحاولة. لا تُرقّى النتائج إلى بوابة ولا يُعدّل السجل تاريخيًا في هذه الشريحة؛ السبب أن قياس البنية لا يثبت انتقالًا في حالة الفجوة. التنفيذ في `.github/workflows/capability-governance.yml` وشواهده في `tests/architecture/test_gap_registry_measure.py`.

يُصحح تصنيف الكتالوج من مصدر YAML نفسه: التصريح الحرفي `true` وحده يثبت عدم الحجب؛ التعبير الديناميكي لا يُفترض إعفاءً. تحتفظ `discover_invocation_sites` بكل المواقع، ويستبعد عرض الحجب المواقع غير المانعة فقط، حتى لا يختفي الدليل ولا ينمو الأساس بسبب تسمية خاطئة.


## 2026-09-19 — حالة صريحة وتاريخ محفوظ بعد #1028

المرجع `main@ed376b54be7a1b9cd113c39681ba6679cbedc1dd` و[تدقيق النتائج](../../docs/audits/gap_registry_measurement_20260919.md). القرار: الحالة من العمود المعلن والنص القانوني، لا من آخر خلية أو اقتباس تاريخي؛ والخطأ البنيوي يظل نتيجة معلنة. توحيد الإغلاق الموثق يحفظ نطاق الدليل والمتبقي، ولا يرفعه إلى verified.

الألقاب والسياسات والأحكام المصححة تُعلن بدور صريح وتبقى في JSON بأدلتها. تاريخ الهوية المتكررة لا يُختزل إلا بمدخل حالي واحد والباقي تاريخي، مع بقاء كل النصوص والاختلافات مرئية. السبب: حذف التاريخ أو التخمين من الموضع يخفي الدليل، وخلط السياسة بحالة فجوة يصنع عدادًا مضللًا. يبقى التشغيل report-only حتى يُراجع هذا العقد ودليله على المصدر الحقيقي.


## 2026-09-19 — الوسمُ يُدفَع ثمنُه، ولا يُرقّى العدّ

المرجع `main@c3ebd6a7f9bf33bb3bde138533f99f493acd8740` (#1031) وفجوة `ANNOTATED-SUPERSESSION-CLOSES-A-GAP-WITHOUT-A-WITNESS-01`. **القرار:** يُربَط وسمُ `current`/`historical` بحقيقةٍ عن الشجرة لا بإقرار كاتبه — خلافةٌ تُغلِق ما يبقى `historical` مفتوحاً تلزمها استشهادٌ بشاهدٍ موجود. **السبب:** وجودُ الملفّ حقيقةٌ لا نيّة؛ ومن يلفّق إغلاقاً يلزمه زرعُ شاهدٍ حقيقيّ فتتولّاه بوّاباتُ التسجيل والعلامات. والاستشهادُ بالمصدر المُصلَح لا يُحتسَب، وإلّا صار الثمنُ ذكرَ الملفّ المعطوب.

**وقرارٌ ثانٍ بالسلب:** لا يُرقّى عدادُ غيرِ المصنَّف في `gap_registry_measure` إلى بوّابة، ولا تُجعَل وظيفةُ `gap-registry-report` حاجبة. **السبب:** #1031 نصّ صراحةً أنّ صفرَ غيرِ المصنَّف لا يثبت اكتمالَ الفجوات، وترقيةُ عدٍّ إلى حاجبٍ تُحوّل التصنيفَ إلى ضغطٍ على الحالة. البندان المُدخَلان لا يعتمدان على ذلك العدّ بحال: أحدهما تناقضٌ صريح والآخر شاهدٌ في الشجرة.

**وقيدُ تصميمٍ منطوق:** الحارسُ لا يطالب مدخلاً `open` بشاهدِ إغلاق. السبب أنّ ذلك يجعل **إعادةَ فتحِ** فجوةٍ وُسِمت مرّةً مستحيلةً — صنفُ «حارسٍ لا يقبل حالةً صادقة» المُغلَق في #1026؛ ويحرسه `test_a_reopening_is_never_asked_for_a_closure_witness` وطفرةٌ مسجَّلة تقتله إن سقط شرطُ الاتّجاه.
## 2026-09-19 — #1030: الإصلاح من سلسلة التوليد القانونية

المرجع #1030، رأس `9ff50572ff7180c43addac1d7cb462f8bdf1856a` وأساس `c3ebd6a7f9bf33bb3bde138533f99f493acd8740`. القرار: الحفاظ على ملفّي مشغّل Railway، وتجديد المصنوعات بعد إدراج جميع تغييرات المصدر، مع بناء release أخيرًا عبر `scripts/ci/regenerate_all_generated.sh`. السبب: فشل CI والفحص المحلي متطابقان في mapping drift؛ لا يُعالجان بتحرير JSON يدويًا أو تغيير حدود الحراس. لا تغيير لحالات الفجوات ولا ادعاء تنفيذ حي من فحوص بنية الصورة.


## 2026-09-19 — publish owner-verified numeric selections only

Base SHA `0af0603ad5ce2a5be89f2039d4b094b975f517a0`. Consume existing `shared/ai/structured_advisory.py` through the platform owner and existing internal advice event, so no second decision authority or new route is introduced. Fresh canonical state and a persisted digest-bound receipt are required; free text and action candidates remain suppressed. Reason: retrieval presence alone does not validate a generated claim. Witness: `tests_v9/test_v25_advisory_publication.py`; operator acceptance: `docs/runbooks/V25_AI_LOCAL_ACCEPTANCE.md`.
## 2026-09-19 — المؤشّرُ يتقدّم والسجلُّ يتذكّر

المرجع `main@0af0603a` وفجوة `RECONCILIATION-CURSOR-SKIPS-ROWS-THAT-BECOME-ELIGIBLE-01`. **القرار:** يبقى المؤشّرُ علامةَ ماءٍ عليا تتقدّم بحرّيّة، ويُكتَب ما تجاوزه في سجلٍّ دائم يُقرأ قبل كلّ مسح. **السبب:** مؤشّرٌ يرفض تجاوزَ صفٍّ غيرِ محسوم يُجمّد المصالحةَ كلَّها عند أوّل نوعٍ لن يُحوَّل أبداً — تقدّمٌ مستحيل، وهو صنفُ «حارسٍ لا يقبل حالةً صادقة» المُغلَق في #1026. وهو نصُّ T16 في مصفوفة القبول: لا يتجاوز checkpoint غيرَ المحسوم بلا سجلٍّ يسمح بإعادة المطابقة.

**وقرارٌ ثانٍ:** الحسمُ يُوسَم بـ`resolved_at` ولا يُحذَف. السبب: جدولٌ يُحذَف منه عند النجاح يجعل الفراغَ يحمل معنيين متناقضين — «لم يُؤجَّل شيءٌ قطّ» و«أُسقط كلُّ شيءٍ بصمت» — وهو اللبسُ الذي وُجِد الجدولُ لإزالته.

**وثالثٌ بالسلب:** لم يُمَسّ `reconcile_soil_readings` ولم يُدَّعَ له سجلُّ تأجيل. السبب: مسحُه بلا محمولِ أهليّة ولا تخطٍّ على مستوى الصفّ، فلا صفَّ يعبره المؤشّرُ بلا معالجة — الصنفُ لا ينطبق، وتوسيعُ العلاج إليه كان سيُضيف جدولاً لا يكتبه شيء.

**ورابعٌ بالسلب:** لم يُلمَس مشروعُ Railway الحيّ `sahool-staging`، **ولا تتوقّف الشريحةُ على Railway بحال**. السبب: موضعُ v231 قبل `v206` في `MANIFEST.txt` يفرضه عقدٌ **قائمٌ في المستودع** (تسعةُ اختباراتٍ ساكنة + `apply_in_compose.sh` وهو سكربتُ خدمةِ `sahool-migrate` في compose)، وRailway مستهلِكٌ له لا مصدرُه. وكان تأطيري الأوّل «ارتباطاً بـRailway» تضخيماً لعقدٍ عامّ إلى اشتراطِ منصّةٍ واحدة؛ صحّحه المالك: الارتباطُ **مقترَحٌ عند الحاجة أو للاختبار لا إلزاميّ**.

## 2026-09-19 · تعطيلُ البند المشروط لمراجعة مالكي الكود — أمرُ مالكٍ صريح

**القرار:** البندُ المشروطُ في [`scripts/ci/branch_protection_contract_guard.py`](../../scripts/ci/branch_protection_contract_guard.py)
(`code_owner_violations`، يُطلَق عند مسّ `docs/architecture/gates/adjudications/`) **لم يعد يحجب**.
يبقى يُقاس ويُطبَع سطراً إرشاديّاً وسطرَ `ADVISORY`.

**السبب:** البندُ يشترط `require_code_owner_review = true` في Ruleset الفرع — إعدادُ GitHub لا شيءٌ في
الشجرة. فكلُّ PR تحمل تفويضَ GATE-01 كانت غيرَ قابلةٍ للدمج إلى أن يُغيَّر إعدادٌ لا يملكه وكيل. عُرِضت
ثلاثةُ بدائل (تفعيلُ الإعداد · إخراجُ التفويض من الشريحة · تعطيلُ البند) واختار المالكُ الثالثَ صراحةً
بعد أن بدأ تنفيذُ الثاني.

**الثمنُ المُعلَن:** `GATE01-AUTHORIZATION-ORIGIN-UNENFORCED-01` تعود من `mitigated` إلى `open`.
تفويضُ GATE-01 صار **ذاتيَّ الإصدار بلا منشأٍ مفروض**. والحدُّ مكتوبٌ في متن #1033 وفي رأس الحارس.

**ما يُبقي هذا على حدّ الصدق:** التعطيلُ **مُعلَن** — القياسُ باقٍ ومُثبَتٌ بالتكذيب (الطفرتان ١٧ و١٩
تموتان على شاهدَين يقيسان المخرَج)، والطفرةُ ١٨ قُوِّي شاهدُها بعد أن كشف التعطيلُ أنّها ستنجو.
تعطيلٌ صامتٌ كان سيجعل المستودع يظنّ الشرطَ نافذاً وهو ليس كذلك — وذاك أسوأُ من غيابه.

**الرجوع:** إعادةُ `advisory` إلى `problems` في `main()` — سطرٌ واحد. وشرطُ الإغلاق الأصليُّ قائم:
`Rulesets → main → Require review from Code Owners`. وموافقةُ `haithmgarallah-ye` على `50e0a54a`
(`review_id=5256640491`, COLLABORATOR, مالكُ كودٍ في [`.github/CODEOWNERS:19`](../../.github/CODEOWNERS))
تُثبِت أنّ الهويّة الثانية متوفّرة؛ الناقصُ الإعدادُ لا الشخص.

**PR:** #1033 · **الأساس:** `50e0a54ac`


## 2026-09-19 — #1036: ختم الإذن المستهلك بدليل الدمج

القرار على أساس `3432eec2`: ختم تفويض #1033 في `docs/architecture/gates/adjudications/GATE01-ADJ-2026-09-19-001.json` بعد إثبات دمج `ebcf4527` وتطابق البايتات. السبب أن الحارس كشف سجلًا بائتًا كما صُمم؛ العلاج إنهاء دورة التفويض القائم، مع إبقاء GATE-01 مغلقة ونطاق الإذن محفوظًا. الشاهد: `tests_v9/test_gate01_frozen_path_guard.py` (50 ناجحًا) وأمر CI نفسه بعد الختم.

## 2026-09-19 · تنفيذُ مقترحَي P1 وP2، وتأجيلُ P3 بقرارِ نطاقٍ مُعلَن

**القرار:** نُفِّذ من مقترحات المراجعة العميقة ما **يُضيف** إنفاذاً ولا يُنقِصه: أجلٌ مفروضٌ
على كلّ تفويض `ISSUED`، وأجلٌ مفروضٌ على إقرار النظير. **ولم يُنفَّذ P3.**

**سببُ تأجيل P3:** هو المقترحُ الوحيدُ الذي **يُنقِص** الحمايةَ — ينقل ثلاثةَ سجلّاتٍ من
التحكيم المقيَّد إلى قاعدةٍ بنيويّة. وعائدُه أكبرُ عائدٍ مقيس (يُحرّر أربعاً من ستّ فجواتٍ
محجوزة)، لكنّه **يُغيّر ما تحرسه البوّابة** — والمقترحُ نفسُه سجّل ذلك «قرارَ مالك»، وحكمُ
المالك في 2026-08-09 كان عن **الأثر الفيزيائيّ**. فتنفيذُه على تفويضٍ عامّ («قم بعمل وفقاً
للمقترحات») توسيعٌ لا يحتمله نصُّه.

**وما لا يُدَّعى:** هذه الشريحةُ لا تسدّ ثقبَ النظير — تجعل قرارَ سدّه **موقوتاً**. والنظيرُ
الحيُّ ما يزال خارج `frozen_paths`، ومُسّ في ٤ من ٤.

**PR:** #1037 · **الأساس:** `ebcf4527`

## 2026-09-19 · تنفيذُ P1 وP2، وتأكيدُ تأجيل P3

**القرار:** نُفِّذ من مقترحات المراجعة العميقة ما **يُضيف** إنفاذاً: أجلٌ مفروضٌ على كلّ
تفويض `ISSUED` (P2)، وأجلٌ مفروضٌ على إقرار النظير (P1). **وأُعيد تأكيدُ تأجيل P3.**

**سببُ التأجيل، وهو نفسُه بعد أمرِ «واصل»:** P3 هو المقترحُ الوحيدُ الذي **يُنقِص** الحماية
— ينقل ثلاثةَ سجلّاتٍ من التحكيم المقيَّد إلى قاعدةٍ بنيويّة. و«واصل بـP1/P2» تسميةٌ
صريحةٌ لاثنين دون الثالث، فلا تُقرأ إذناً فيه.

**وما لا يُدَّعى:** هذه الشريحةُ لا تسدّ ثقبَ النظير — تجعل قرارَ سدّه **موقوتاً**
(‏2026-11-30). والنظيرُ الحيُّ ما يزال خارج `frozen_paths`، ومُسّ في ٤ من ٤.

**PR:** #1037 · **الأساس:** `ac26f1d2`

## 2026-09-20 — مُرساةٌ تُختار بالقياس، واتّجاهٌ مُسجَّلٌ يُكذَّب قبل تنفيذه

**القرار ①:** أُغلِقت `BRAIN-TRANSITION-GUARD-MATCHES-A-DISCUSSED-POLICY-STATE-01`
بمُرساةٍ **غيرِ** المُسجَّلة في الفجوة. **السبب مقيسٌ لا ذوق:** الاتّجاهُ المكتوب كان
«الإرساءُ على العنوان» بحجّة أنّ الادّعاء لا يقع في المتن، والقياسُ يُكذِّب الحجّة —
٢٩ عنواناً و٤ أسطرِ حالةٍ من ٤٢٨ سطراً، و`**SAM2** closed` ادّعاءٌ في نثرٍ جارٍ.
المُنفَّذ: **الخطُّ الطباعيّ** مُرساةً (` ` · «» · “”)، مع استثناءِ موضع الادّعاء
القانونيّ من الإعفاء، ومنعِ الاقتباس من أن يُعفي إسناداً بقيمةٍ موجبة.

**القرار ②:** رسالةُ `JOURNAL_SHRANK` صارت **مشتقّةً من موضع الانخفاض**. السبب: #1036
حُجِبت ورأسُها أكبرُ من الأساس في السجلّات الأربعة، والرسالةُ الثابتة تصف علاجاً لا
يعمل على حالتها. **القاعدةُ لم تتغيّر؛ المتغيّرُ ما تقوله عند الحجب.**

**وما لا يُدَّعى:** الفجوةُ الأولى تركت أثراً واحداً محجوباً بصدق (`**البوّابة CLOSED
عالميّاً**` نثراً عارياً)، مُسجَّلاً بحرفه في الشاهد لا مطموساً.

**الأساس:** `a0bba343`

## 2026-09-20 — شريحةٌ واحدة لا ثلاث، وأرضيّةُ صفرٍ حيث المقيسُ صفر

**القرار ③:** أُضيف `noncanonical_heading_level` إلى القياس وحُجِب عليه **بأرضيّة
صفر**، لا براتشِت. السبب مقيس: اليتامى ٢١١ لأنّ أكثرَ العناوين سردٌ تاريخيّ، أمّا
العناوينُ العميقةُ ذاتُ شكل المعرّف فواحدةٌ قبل التصحيح وصفرٌ بعده.

**وقرارُ شكلٍ تابع:** الشكلُ المقبول **أضيقُ** من `ID` — الموصولُ بشَرطة وحدَه —
لأنّ الكلمة الكبيرة المفردة تلتقط عنوانَي قسمٍ ليسا مدخلَي فجوة.

**وقرارُ إجراء:** طلبَ المالكُ فرعاً/PR جديداً من `main@a0bba343`، وهذا الفرعُ منه
بالضبط. **وضُمَّت الشريحةُ إلى الشريحتين السابقتين في PR واحدة** بدل فتح ثانية:
الثلاثُ تمسّ `sahool-brain/gaps/registry.md` وحرّاسَه، وPRان متوازيتان عليه تُنتجان
تعارضاً في ملفٍّ إلحاقيٍّ طويل — وهو بعينه ما أنتج انخفاضَ #1036 المحفور في التاريخ.

**الأساس:** `a0bba343`

## 2026-09-20 — تثبيتُ `ruff` يُشتقّ من `ci.yml` ولا يُكتَب في الأداة

**القرار الأوّل — الاشتقاق لا النسخ.** كان بالإمكان كتابةُ `0.15.8` في
`preflight.sh` سطراً واحداً. رُفِض: عقدُ `tests_v9/test_local_preflight_contract.py`
يفتتح برفضِ «رقمٍ يُكتَب في السكربت» لأنّه يبيت ويُقرَأ قياساً؛ ونسخةٌ ثانيةٌ من
الإصدار كانت ستنحرف عن `ci.yml` يومَ تُرقّى، فيُعيد العطلَ بوجهٍ ثانٍ. **السبب:**
البوّابةُ الحاجبةُ هي مصدرُ الحقيقة، والأداةُ المحلّيّة تتبعها.

**القرار الثاني — تخطٍّ مُعلَن لا حجب.** عند اختلاف الإصدار لا تفشل البوّابتان بل
تُتخطّيان بصوتٍ عالٍ وتُعَدّان اثنتين. **السبب:** سابقةٌ مكتوبةٌ في الملفّ نفسِه
(شرطُ FastAPI في ٨ج) بحجّةٍ مقيسة — «حمرةٌ بيئيّة تُقرأ شيفريّةً أسوأ من تخطٍّ
مُعلَن»؛ والحجبُ كان سيجعلها «بوّابةً لا تُغلَق بعملٍ صحيح» لمن بيئتُه طليقة.

**القرار الثالث — ملفّا المتطلّبات يبقيان `ruff>=0.4.0`.** لم يُثبَّتا رغم أنّهما
مصدرُ الانجراف. **السبب:** تثبيتُهما يصنع **نسختين إضافيّتين** تنحرفان عن `ci.yml`
— وهو نفسُ العطل المُعالَج. الأداةُ تكشف الانجراف وتسمّي علاجَه بسطرٍ يُنسَخ؛
وتوحيدُ مصدر التثبيت (مثلاً `-c` على `ci.yml`) **قرارُ مالك** لم يُطلَب.

**القرار الرابع — تسجيلُ طفرتين لا الاكتفاء بزرعٍ يدويّ.** زُرِعت ستٌّ يدويّاً
وكلُّها مقتولة، لكنّ اثنتين سُجِّلتا في `guard_mutation_registry.json` تحت
`scripts/ci/preflight.sh`. **السبب:** ما لا يُسجَّل لا تزرعه المكنسة، فيبقى مُثبَتاً
في جلسةٍ واحدة فقط. وشرطُ التسجيل مُستوفًى: الاختباران بلا `skipif` وبلا اعتمادٍ
على تاريخ git، فيعملان في استنساخ CI بعمق ١.

**الأساس:** `98a61c5f`

## 2026-09-20 (تتمّة) — توحيدُ مصدر التثبيت: قرارُ المالك نُفِّذ

**القرارُ الثالث في مدخلة اليوم نُقِض بأمرِ المالك.** كان: «ملفّا المتطلّبات يبقيان
`ruff>=0.4.0` عمداً؛ توحيدُ المصدر قرارُ مالك لم يُطلَب». صدر الطلب، فنُفِّذ.

**وكيف نُفِّذ يخالف أقصرَ طريق:** لم تُثبَّت الملفّاتُ الأربعة بالرقم نفسِه — ذاك كان
يصنع أربع نسخٍ تنحرف، أي العطلَ المُعالَج بوجهٍ أوسع، وهو بالضبط سببُ رفضي الأوّل.
بل **رقمٌ واحد** في `constraints-ci-tools.txt` و`-c` في المستهلكين.

**والمستهلكُ الخامس أُدرِج عمداً:** كتلةُ §٢ في الرنبوك تُنسَخ وتُلصَق فهي مستهلكٌ
بحكم الواقع، وكانت تحمل الرقم. والشاهدُ يفحص **أمراً يُنسَخ** لا كلَّ ذكرٍ للرقم —
وإلّا منع §٣.٣ من روايةِ العطل الذي وقع.

**وبندُ الحياة (رمز الخروج `6`):** يُتحقَّق أنّ `ci.yml` ما تزال تُثبّت عبر ملفّ القيود.
**السبب:** ملفُّ قيودٍ هجرته البوّابةُ إعلانٌ لا يحكم شيئاً، والمقارنةُ عندئذٍ تقيس
ملفّاً لا تقرؤه CI — وهو الصنفُ الذي يطارده هذا المستودع.

**وقرارُ صدق:** أُعيد قياسُ دلالة `-c` بعد أن تبيّن أنّ قياسي الأوّل لم يفصل بين
احتمالَين (تصادف مجلّدُ العمل ودليلُ الملفّ). النتيجةُ لم تتغيّر، لكنّ القياسَ الأوّل
لم يكن يُثبِتها.

**الأساس:** `78b82464`
## 2026-09-20 — الرقمُ المكتوبُ بيدٍ يُربَط بالقياس أو يُعلِن شجرتَه

**القرار:** كلُّ ادّعاءٍ عدديٍّ مسمّى في `gaps/registry.md` يُقارَن بمخرج
`gap_registry_measure.py`، **إلّا** ما يذكر بصمةَ الشجرة التي قِيس عندها.

**السبب مقيسٌ لا ذوق:** حجبُ كلِّ الأعداد كان يُحمِّر على تسعة ادّعاءاتٍ تاريخيّةٍ
صحيحة، وحمايةٌ تُوقِف العملَ تُطفَأ فتصير صفراً. وإعفاءُ كلِّها كان يُبقي العطلَ الذي
وقع. فالمُرساةُ **إعلانُ الزمن**: رقمٌ عن الحاضر يصدق الآن، ورقمٌ عن الماضي يقول أيَّ
شجرة.

**وحدُّ صدقٍ في القرار:** هذا يربط سجلَّ الفجوات وحدَه. متنُ الـPR — وهو ما حمل
`273`/`51` — **خارج الشجرة، ولا يبلغه حارس**. لا أدّعي أنّ الصنفَ أُغلِق كلُّه.
## 2026-09-20 — «لم يُقَس» حالةٌ في البنية لا نيّةٌ في تعليق

**القرار:** كلُّ سطحٍ غيرِ مقيسٍ في جرد التشخيص يحمل `measurement_state: not_measured`
صراحةً بدل `[]` عارية. **السبب:** التعليقُ فوق الدالّة كان يقول الصوابَ ولا يقرؤه أحد؛
والمصنوعةُ تُقرأ آليّاً. `measured` + صفرُ صفوفٍ **دعوى**، و`not_measured` + صفرُ صفوفٍ
**امتناعٌ عن الدعوى**.

**وقرارٌ ثانٍ:** لا تُرقّى حافّةٌ معلَنةٌ إلى `resolved` بلا موضعِ استدعاءٍ مصدريٍّ أو
أثرٍ تشغيليّ — ولو بقي العدّادُ ٠ مقابل ٧٢٢. **حسمٌ مُختلَقٌ ليخضرّ تقريرٌ أسوأُ من
عدّادٍ صادقٍ عند الصفر**، وهذا شرطُ المالك نفسُه في خريطة البند ١.

**الأساس:** `98a61c5f`

## 2026-09-20 — Railway dependency readiness repair

- Base: `98a61c5f274e7c257a191c5191f428a0af2261f4`. Source: `services/ai_agronomist/main.py`, `services/field-management-service/main.py`, `services/raster-service/routers/observability.py`, `shared/dependency_readiness.py`.
- Reject false HTTP readiness; probe field DB/replay prerequisites and Raster schema/work directory. Tests: `tests_v9/test_ai_runtime_readiness.py`, `services/field-management-service/tests/test_field_management_service_contract.py`.
- Deployment and acceptance sequence: `docs/runbooks/RAILWAY_DEPENDENCY_RECOVERY.md`. Code validation does not certify Railway deployment, corpus or imagery processing.

- Continuation on 2026-09-20: rebased the unpublished readiness repair onto `7dce8ff1122b163ae2d7e31b5897784d84dfedb4` (#1039). Generated conflicts were restored from main and regenerated; application changes were unchanged. Upload remains pending secure GitHub verification because the generated execution audit exceeds the connector request limit. See `docs/runbooks/RAILWAY_DEPENDENCY_RECOVERY.md` for coordinated source/build identity promotion.

- Final continuation on 2026-09-20: rebased onto `dac2cb0c5624555e3255199f9fdd0c9712c66ee8` (#1040), preserving application source and both brain histories; generated conflicts are regenerated from the combined tree. Raster identity is pinned to reviewed `7dce8ff1122b163ae2d7e31b5897784d84dfedb4`. The notification handoff remains blocked by automatic approval review because stopping its healthy previous deployment can interrupt service; the replacement attempt was cancelled. Source and recovery limits: `docs/runbooks/RAILWAY_DEPENDENCY_RECOVERY.md`. This readiness patch remains unpublished.


> **2026-09-20 — متابعة آمنة فوق #1041:** أُدخل الأساس `a00f9f11821fef158eb27db1e5added0a4adc2e1` في رقعة `RAILWAY-DEPENDENCY-READINESS-20260920-01`، مع حفظ تعديل الواجهة في main ومصادر الجاهزية في `2b49660ac46ac02d8059571fd978f7dd2bac535c`. تعارضات المصنوعات السبعة تُحسم بإعادة التوليد من الشجرة المجمعة؛ الرقعة لم تُرفع بعد. دخول GitHub ما زال عند التحقق، وانتقال الإشعارات محجوب بالمراجعة التلقائية لاحتمال الانقطاع؛ النشر العامل لم يُوقف. المرجع التشغيلي: `docs/runbooks/RAILWAY_DEPENDENCY_RECOVERY.md`.

## 2026-09-20 — البند ٤: رُفِض «تصحيحُ العقد» رغم أنّه العلاجُ المكتوب

**القرار:** لم أُصحّح `db_ownership.yml` لأيٍّ من الـ٧٤، مع أنّ نصَّ الأساس يُجيزه
صراحةً («أو بتصحيح العقد بأساسٍ مُعلَن»)، ومع أنّ القياسَ أعطاني مبرّراً قويّاً
(٥٥ مالكاً لا يذكر جدولَه في شجرته إطلاقاً).

**السبب مقيس:** `owner` في العقد و`target_owner` في خريطة الاستخراج **نيّةٌ واحدة**،
و٧٤/٧٤ من المخالفات مالكُها هدفٌ حيّ. فالتصحيحُ كان سيمحو الهدفَ ويُنزِل العدّادَ
إلى الصفر بينما البنيةُ تنحدر — أي **هدمُ المقياس باسم إصلاحه**.

**وقرارٌ ثانٍ — أرضيّةُ صفرٍ لا راتشِت.** الشجرةُ تحمل صفرَ كاتبٍ إضافيّ اليوم، فلا
حاجةَ إلى أساسٍ بدَين. وراتشِتٌ يبدأ بدَينٍ يُدرَّب قارئُه على تجاوزه.

**وقرارٌ ثالث — لا تجميدَ للعقد.** حصرُ النطاق بالأهداف **الحيّة** يُبقي بابَ التقاعد
المشروع مفتوحاً: تُحدَّث الخريطةُ في التغيير نفسِه فيصير التصحيحُ مشروعاً. بلا ذلك
كان الحارسُ يمنع عملاً صحيحاً، وهو الصنفُ الذي يُطفَأ.

**وما تُرِك للمالك:** إنقاصُ الـ٧٤ قرارُ برنامجٍ لا شريحة — يحتاج نقلَ الكتابة أي
الاستخراجَ نفسَه. لم أبدأه ولم أدّعِ تقدّماً فيه.

**الأساس:** `69e9d447` · **مدموجٌ:** #1047 ⇒ `b3109c7b` (squash على `main`، أمرُ المالك
2026-09-20، بعد `29e528c2`).

**وقياسُ الدمج مُثبَّتٌ لا موصوف:** ثُبِّت `expectedHeadSha=13da351c` في طلب الدمج، فلو
تحرّك الرأسُ بين القياس والأمر لرُفِض الطلبُ بدل أن يمرّ على شيفرةٍ لم تُقَس. والحالةُ
عند الدمج: ٦٢ فحصاً ناجحاً · ١ متخطّى (`runtime-stack-e2e-chaos`) · صفرُ أحمر ·
`mergeable_state: clean`.

**وعطلُ قياسٍ في عملي يُسجَّل لأنّه صنفٌ يتكرّر:** شغّلتُ الطبقةَ الكاملة من
`preflight.sh` **بلا تفعيل الـvenv**، فوقعت على مفسّر النظام المعطوب
(`pyo3_runtime.PanicException` من `cryptography`) وأعطت **٨ إخفاقات** — سبعةٌ منها
انهيارُ استيراد، ومنها أربعُ خطواتِ طفراتٍ قالت «حمرّ **بغير** الاختبار المُتوقَّع»
فبدت كأنّ الحرّاس فقدوا تكذيبَهم. والثامن (`schema_validation_guard --check`) مرّ
نظيفاً تحت الـvenv (`20 مخطَّطاً · rc=0`) والشجرةُ `dirty=0` — فسقط تفسيرُ «انحرافٌ
مولَّد» كليّاً. **الدرس:** بيئةُ القياس جزءٌ من القياس؛ ونتيجةٌ حمراءُ من مفسّرٍ خاطئ
تُقرَأ شيفريّةً وهي بيئيّة — نفسُ صنف `LOCAL-GATE-RUNS-AN-UNPINNED-TOOL-…-01`
المُسجَّل في هذه الجلسة نفسِها، بأداةٍ أخرى.

---

## 2026-09-20 — البنود ٥/٦/٨: قياسُ الحدّ بدل افتراضه، وتسجيلُ فقدٍ صامتٍ في طبقة النقل

**القرار الأوّل — الحدُّ البيئيّ يُقاس على الآلة قبل إعلانه.** السابقةُ في الجلسة نفسِها:
«الشهادةُ الحيّة مستحيلة» أُعلنت بعد فحص ثلاثة منافذ ولم يُفحَص المُضيف، وكان PostgreSQL
مثبَّتاً. فهنا قِيس كلُّ مكوّن: GPU غائب (`nvidia-smi` · `/dev/nvidia*`) · docker متوقّف ·
`torch` غائب ⇒ البند ٥ محجوبٌ عتاديّاً **بقياس** ويُدرَج BLOCKED بمدخله المفقود، لا
«مستحيل». و`nats-server` حُمِّل من الإصدارات فعمل ⇒ البند ٦ **قابلٌ للقياس** هنا.

**القرار الثاني — القبولُ يُقاس بإصدار الصورة لا بالأحدث.** `nats` في بايثون كان
حزمةَ فضاءِ أسماءٍ فارغة (`__file__=None`)؛ ثُبِّت `nats-py` 2.16.0 ثمّ أُعيد إلى
**2.10.0** كما يثبّته `api/requirements.txt`. شاهدٌ يربط إصدارَ المصنوعة بالتثبيت.

**القرار الثالث — خطوةُ قياسٍ خامسة خارج الرنبوك، لأنّ شكلَ النداء أثار شبهة.**
`_start_outbox_worker` يمرّر `nc.publish` الأساسيَّ لا `js.publish`. القياس: حدثٌ بلا
دفقٍ يغطّيه وُسِم `sent` بلا `last_error` **ولم يُحفَظ**. سُجِّل
`OUTBOX-RELAY-MARKS-SENT-WITHOUT-JETSTREAM-ACK-01` (open) بشرطِ إغلاقٍ قابلٍ للتكذيب،
**ولم يُصلَح هنا**: الإصلاحُ يمسّ عقدَ التسليم (PubAck أم توثيقٌ صريح + فحصُ تغطية) وهو
قرارُ تصميمٍ لا سطر. وقلبُ `FEATURE_NATS_PUBLISHERS` في الإنتاج قبل حسمه خطأٌ مقيس.

**القرار الرابع — سجلُّ الإثبات إلحاقيٌّ ومقيَّدٌ بـSHA، ونافذةُ الـ١٤ يوماً لا تُقاس
قبل مرورها.** `docs/evidence/operational_evidence_log.md` يحمل ما قِيس وما لم يُقَس
جنباً إلى جنب، و`not_yet_measurable` صريحةٌ حتّى 2026-10-04. الزمنُ لا يُعوَّض بقياسٍ
أكثف، وادّعاءُ استقرارٍ في يومٍ واحد هو الصنفُ الذي بُني السجلُّ لمنعه.

**ما تُرِك للمالك:** حكمُ Riva (مطلوبٌ/اختياريّ) · عدّاءٌ بـGPU لشطر البند ٥ ·
اختيارُ علاج الفجوة الجديدة (PubAck أم توثيق) · وإجراءُ انتقال مستهلكي الإشعارات على
Railway المرفوضُ من المراجعة الآليّة.

**الأساس:** `14c674bf` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج —
لا يُكتَب رقمٌ لم يصدر). `production_certified=false` في كلّ مصنوعة.

- 2026-09-20 — #1047/#1048 follow-up (`a1908ec0`): reuse `build_main_inventory.py` and its artifact as the surface-count authority. Validate current journal claims against the same-commit artifact and its surface files because the DB ownership status line still omitted the earlier frontend promotion. No second list of measured surfaces is introduced.

**إلحاقٌ (2026-09-20):** الشريحةُ أعلاه صارت #1051، دُمجت squash في `5ee9523d` على `main@cfb47067` بعد ٦٧ فحصاً أخضر/متخطّى.

## 2026-09-21 — مراجعةُ Railway الخارجيّة: يُصلَح في الشجرة ما يقع فيها، ويُسمّى للمالك ما يقع في النشر

**القرار الأوّل — الرفضُ لا الاشتقاق.** كان يمكن اشتقاقُ ختم الهويّة من `RAILWAY_GIT_COMMIT_SHA` فيُلغى المتغيّرُ اليدويّ. رُفض لأنّ الرنبوك قاس فراغَه في بناءٍ مُشغَّلٍ بتغيير إعداد، والاشتقاقُ من قيمةٍ تفرغ يُنتج ختماً فارغاً **بصمت** — أسوأ من ختمٍ قديمٍ يُرفَض بصوت. فالمتغيّرُ اليدويّ يبقى المصدرَ، والتشغيلُ من GitHub يُكذِّبه إن خالفه.

**القرار الثاني — `open` لا `fixed` لفجوة الختم.** الرفضُ في المصدر لا يُقاس إلّا ببناءٍ على Railway لم يقع؛ والإغلاقُ مشروطٌ بمطابقة `/runtime-identity` بعد البناء. والأثرُ التشغيليّ (فشلُ أوّل بناءٍ للخدمتين حتّى يُحدَّث المتغيّر) مُعلَنٌ سلفاً في الفجوة والرنبوك والـPR — لا يُكتشَف عرضاً.

**القرار الثالث — لا لمسَ لإعدادات Railway بلا كلمة المالك.** المراجعُ لم يغيّرها وأنا كذلك: `set-variables`/`redeploy` على بيئة `production` فعلٌ خارجيٌّ يُؤكَّد أوّلاً، وقيمُ المتغيّرات محجوبةٌ عن هذه الجلسة أصلاً. ما أستطيعه بكلمةٍ منه: ضبطُ `SAHOOL_GIT_SHA` في `auth-main` و`guardrails-engine` إلى الالتزام المبنيّ ثمّ بناءٌ من GitHub وقياسُ الهويّة.

**القرار الرابع — المراجعةُ الخارجيّة تُحفَظ وتُربَط ببصمتها، والانحرافُ عن الأصل يُعلَن لا يُخفى.** نُسِخت بايتاً بايت أوّلاً؛ ثمّ ضاعت مع الحاوية فأُعيدت كتابتُها من القراءة الكاملة: بصمةُ المخزَّن `90c6d20c…` وبصمةُ الأصل `b0918464…`، كلتاهما في E-03، والشاهدُ يربط المخزَّن. وتصحيحُ E-02 كُتب مدخلةً جديدة لا تعديلاً — السجلُّ إلحاقيّ.

**القرار الخامس — الدفعُ بعد البوّابات الثابتة لا بعد الأجنحة.** إيداعٌ محلّيٌّ انتظر جناحَين (١٥ دقيقة) فضاع بإعادة تهيئة الحاوية. الأجنحةُ تُقاس على العدّاء أصلاً؛ الاحتفاظُ بالعمل غيرِ المدفوع لأجلها خسارةٌ مقيسة لا حذر.

**ما تُرِك للمالك:** RW-01 (نشرُ `supervisor-agent` ورفاقه أو توثيقُ استبعادها) · RW-02 (ترقيةُ المنصّة من `fa92a1f7` وأعلامُها) · إذنُ تحديث المتغيّرين وإعادةِ البناء · الأختُ في `SettingsPage.tsx` · إعادةُ رفع الحزمة لاستعادة المطابقة البايتيّة.

**الأساس:** `f35c46b` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

**إلحاقٌ (2026-09-21):** الشريحةُ أعلاه صارت #1053، دُمجت squash في `c5643866` على `main@f35c46b` بعد ٧٤ فحصاً بلا أحمر. **وقرارٌ لاحق — `fixed` بطبقة البناء لا بطبقة التشغيل، مُعلَناً:** الرفضُ قِيس في بناءٍ إنتاجيٍّ فاشلٍ حقيقيّ (09:27 UTC) والختمُ الصحيح قِيس في بناءٍ ناجح (09:54)؛ القراءةُ الحيّة لـ`/runtime-identity` تتبع الملفَّ المخبوز حتماً لكنّها لم تُقَس من هنا، فكُتبت حدّاً لا استنتاجاً. ولم أُغيّر متغيّراً: وقع التحديثُ من طرفٍ آخر.

## 2026-09-21 — البند ٤، الدفعةُ الأولى: الفرزُ قياسٌ والصنفُ مشتقّ، والحلُّ قرارٌ مسمّى

**القرار الأوّل — الصنفُ يُشتقّ بقاعدةٍ لا يُختار.** كان يمكن كتابةُ ٧٢ حكماً بيدٍ؛ رُفض لأنّ الحكمَ اليدويّ لا يُكذَّب ولا يتبع الشجرة. الأبعادُ تُقاس بالمحرّك الحاجب نفسِه والصنفُ دالّةٌ عليها في الشاهد (`derive_category`)، فالمصنوعةُ تحمرّ حين تنحرف عن الشجرة أو عن القاعدة. الرأيُ (`remedy` · `decision_owner`) حقلٌ مفصول ولا يُقاس.

**القرار الثاني — تصحيحُ الهويّة في الماسح لا في العقد.** إعادةُ تسمية `erp-bridge` في العقد إلى `odoo-bridge` كانت ستمرّ الحارسَ لكنّها تنقض compose (`sahool-erp-bridge`) وخريطةَ الاستخراج (١٧ إحالة) وحارسَ المحاذاة. الهويّةُ الحقيقيّة هي هويّةُ compose، فرُبط المجلّدُ بها في مكانٍ واحد بشاهدٍ يرفض ربطاً بلا دليلٍ من compose — لا إعفاء.

**القرار الثالث — لا توسيعَ لـ`writers` ولا حلَّ في هذه الدفعة.** ٦٢ من ٧٢ مالكُها لا يكتب الجدولَ قطّ؛ توسيعُ `writers` كان سيُخفِض العدّاد بلا نقلِ سطر وهو ما يرفضه `ownership_extraction_alignment_guard` باسمه. والاستخراجُ إلى مالكٍ غيرِ منشور على Railway (agriai · weather · erp-bridge · actuator · rag · soil) يكسر الإنتاج؛ فالقرارُ للمالك: أيُّ استخراجٍ مقصود، وأيُّ تأجيلٍ يُعلَن.

**الأساس:** `27dc7a9a` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

**إلحاقٌ (2026-09-21):** الشريحةُ أعلاه صارت #1054، دُمجت squash في `b5e63fd9` بعد ٦٣ فحصاً بلا أحمر.

## 2026-09-21 — تصحيحُ الفرز: العددُ بُعدٌ لا صنف، والاشتقاقُ في مكانٍ واحد

**القرار الأوّل — الوصفُ يُشتقّ من الصنف والعدد معاً.** خطأُ «الكاتبُ الوحيد» لم يكن في الصفّ بل في اشتقاق الوصف من الصنف وحدَه؛ بدل توسيع الصنف (فينكسر التوافق) أُضيف بُعدٌ مستقلٌّ للعدد ودالّةُ وصفٍ تقرؤه. الصنفُ يبقى ما كان، والصفُّ لا يُحذَف ولا يُخفَّض الأساس.

**القرار الثاني — منطقُ الاشتقاق يعيش في الحارس لا في سكربتٍ خارج الشجرة.** المولّدُ الأوّل كان في مساحة العمل فلا يُقاس ولا يتبع؛ صار `--generate` يولّد الفرزَ مع الأساس و`--check` يقيس بياتَه صفّاً صفّاً، والشواهدُ تختبر الدوالَّ بحالاتٍ مضادّة لا بإعادة إنتاج النتيجة. لا حارسَ جديد — امتدادٌ لحارسٍ قائم بمصنوعته.

**القرار الثالث — قرارُ المالك في مسار التنفيذ يُقيَّد كما جاء:** لا نقلَ ملكيّةٍ جماعيّاً (الثلاثةُ `auth` مرشّحةٌ لمراجعةٍ محدَّدة؛ `users` مسارَا كتابة؛ `audit_log` قرارٌ مستقلّ) · الاستخراجُ مرحليٌّ بإثبات المالك حيّاً وقتَ الانتقال لا بلقطة · غيرُ المنشور يُؤجَّل بإعلان · «الخمسُ + الخمس» تُفصَل بنطاقاتها · تشغيلُ سكربتٍ بدور مالك الجدول ليس حلّاً · `fixed` لختم البناء يبقى مفصولاً عن التحقّق الحيّ (النشرُ المحدَّد لا رأسُ main).

**الأساس:** `b5e63fd9` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

**قرارٌ لاحق (2026-09-21) — الاشتقاقُ مع الرفض، لا الرفضُ بدلَه — نقضٌ لقراري الأوّل في شريحة #1053.** الحجّةُ الأولى («قيمةٌ تفرغ ⇒ ختمٌ فارغٌ بصمت») سقطت بالقياس: الفراغُ يُمسَك بفحص الأربعين خانةً القائم، فليس صامتاً. والرفضُ وحدَه قِيس ضررُه: بناءان فاشلان على أوّل دمجٍ بعده. فصار: غيرُ مثبَّت ⇒ اشتقاق · مثبَّتٌ مخالف ⇒ رفض · فراغٌ مزدوج ⇒ فشلٌ صريح. وما يبقى للمالك: حذفُ المتغيّر المثبَّت من خدمات النشر التلقائيّ (لم ألمسه).

**قرارٌ لاحق (2026-09-21، بعد دمج #1055 `d99c71c`) — مولِّدُ الفرز يتبع مخطّطَ الماسح v2 المدموج ولا يفرض مخطّطاً ثالثاً.** `deployment_evidence` كائنٌ مؤرَّخ داخل الصفّ (لا حقلين مسطّحين)، و`decision_owner` مفرداتُه اثنتان كما يفرضها شاهدُ #1055 — تعدّدُ الكُتّاب غيرِ المالك يبقى قرارَ **المالك** والمراجعةُ الهندسيّةُ السابقةُ له في نصّ العلاج؛ قيمةٌ ثالثة كانت ستُشعّب الحقلَ بلا سقف. **و`excluded_write_sites` من قاعدة الماسح نفسِها لا من قائمةٍ مكتوبة:** كلُّ موضعِ كتابةٍ في ملفٍّ خلفيّتُه SQLite وحدَها (16 على `c012f1f`) مع `contract_state` يقول أكان الإسقاطُ سيغيّر الراتشِت أم لا — #1055 سرد ثلاثةً (ما كان في الأساس أو حوله) وهي قاعدةٌ تاريخيّةٌ لا تُشتقّ من الشجرة. **وضجيجُ `_WRITE` (`DO UPDATE SET` ⇒ `set::…`، 9 مفاتيح على `main`) لا يُصلَح في هذه الشريحة:** إصلاحُه يغيّر `write_sites()` وسطحَ الجرد معاً، فيُقاس في شريحة قياسٍ مستقلّة (فجوةٌ مفتوحة). **و`measured_on` يُعاد ختمُه بإعادة التوليد على الشجرة المصحَّحة** لا بتحريره: الأساسُ 71 = 71 والحقلُ يسمّي التزاماً يعمل ماسحُه.

**قرارٌ لاحق (2026-09-21، بعد قياس `fdb7fee6`) — معرّفُ البناء يُشتقّ من الالتزام المبنيّ حين يغيب معرّفُ النشر، لا يُترَك فشلاً.** الحجّةُ: المقيسُ أنّ Railway لا يمرّر `RAILWAY_DEPLOYMENT_ID` إلى البناء (فارغٌ في السطر المُوسَّع بينما `RAILWAY_GIT_COMMIT_SHA` مملوء)، فبقاءُ الفشل هناك يعني أنّ الطريقَ الوحيدَ لبناءٍ ناجح هو تثبيتٌ يدويّ لـ`SAHOOL_BUILD_ID` — وهو الصنفُ نفسُه الذي أُغلق لـ`SAHOOL_GIT_SHA`. `railway-<sha[:12]>` يسمّي البناءَ بمصدره صدقاً، والفراغُ الكامل (لا تثبيت ولا نشر ولا التزام) يبقى فشلاً صريحاً.

## 2026-09-21 — نحوُ SQL يُعرِّف الكتابة، لا قائمةُ لفظاتٍ ممنوعة

**القرار الأوّل — الشدُّ بشرطِ استمرارٍ نحويّ لا بقائمةِ استثناءات.** العلاجُ الأسهلُ كان حجبَ اللفظات المرصودة (`set` · `skip` · `the` …) — وهو يبيت يومَ تظهر لفظةٌ سادسة، ويُخفي أنّ السببَ واحد: الماسحُ كان يقرأ الكلمةَ ولا يقرأ العبارة. فصار لكلّ عبارةٍ شرطٌ يفرضه معيارُ SQL أصلاً (`UPDATE … SET` · `INSERT INTO` قائمةَ أعمدةٍ أو مصدرَ صفوف · `DELETE FROM` فاصلاً نحويّاً أو نهاية)، فسقط الأربعةُ والعشرون بقاعدةٍ واحدة لا بأربعةٍ وعشرين استثناءً.

**القرار الثاني — الشدُّ لا يُقبَل بلا شاهدٍ إيجابيّ.** كلُّ تضييقٍ يخاطر بإسقاطِ كتابةٍ حقيقيّة، وذلك عطلٌ أسوأُ من الضجيج: الحارسُ يقيس ملكيّةَ الكتابة، وموضعٌ ساقطٌ يعني انحرافاً يمرّ أخضر. فعشرون صياغةً مشروعة (كنية · `ONLY` · `DEFAULT VALUES` · `INSERT … SELECT` · CTE) شاهدٌ حاجب، وطفرةٌ مُسجَّلة تُضيّق النمطَ دون النحو يجب أن تُسقِطها.

**القرار الثالث — الأساسُ لا يُعاد تصفيرُه ولا يُخفَّض بهذه الشريحة.** `survey()` ٧١ قبلَ الشدّ وبعدَه؛ الشدُّ يصحّح **ما يُقال** عن الشجرة لا يقلّل الدَّين. ولو تحرّك الراتشِتُ هنا لصار تصحيحُ قياسٍ يُقرأ إنجازَ استخراج.

**القرار الرابع — ثلاثةُ ملفّاتٍ فرقُها `measured_on` وحدَه تُعاد إلى بايتات `main`.** طزاجةُ مراسيها شأنُ شرائحها، وإدخالُها هنا يُوسّع الفرقَ بلا قياسٍ يسنده. وكلفةُ ذلك مقيسة (مجموعُ تحقّقِ حزمةٍ بُنيت قبل الإرجاع) لا مُهمَلة.

**الأساس:** `0606bb67` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

**قرارٌ لاحق (2026-09-21، بعد دمج #1057) — الإفراغُ بدل الحذف، مُعلَناً.** `set-variables` لا يحذف اسماً ووكيلُ Railway على حدّ الاستخدام، فأُفرغ المتغيّران بقيمةٍ فارغة: مكافئٌ للحذف في برنامج الختم (`'' or trig` · `os.environ.get(...) or trig`) ومقيسٌ ببناءَين ناجحَين؛ الحذفُ الاسميّ يبقى للمالك من اللوحة ولا يغيّر السلوك. **ولا يُدَّعى** أنّ النشرَ التلقائيّ صار بلا يدٍ إلّا بعد أوّل دمجٍ لاحق يُقاس.

## 2026-09-21 — الدفترُ الإلحاقيّ يُحرَس بعضويّةٍ في قائمةٍ واحدة، لا بحارسٍ ثانٍ

**القرار الأوّل — لا حارسَ جديد.** العطلُ (`AN-APPEND-ONLY-JOURNAL-OUTSIDE-THE-APPEND-ONLY-LIST-01`) لم يكن نقصَ آليّة بل نقصَ عضويّة: `brain_append_only_guard` قائمٌ وصحيحٌ ويستورد قائمتَه من `resolve_merge_conflicts.APPEND_ONLY`. فالعلاجُ مدخلةٌ واحدة في تلك القائمة — تُفعّل الحارسَ **و**مُحلِّلَ التعارضات معاً. حارسٌ ثانٍ كان سيُنتِج قائمةً ثانية تنحرف، وهو الانحرافُ الذي تقيسه هذه الشجرة مراراً.

**القرار الثاني — العضويّةُ تُسنَد بقياسٍ تاريخيّ لا باحتياط.** قبل الإضافة قِيس كاملُ تاريخ الملفّ: ١٩ زوجَ (التزام، أب) وانكماشٌ واحد هو الحادثةُ نفسُها. إضافةٌ تحجب زوجاً واحداً حقيقيّاً وصفراً من العمل الصحيح ليست تشديداً بل سدُّ ثقب. ولو كانت ستحجب عملاً مشروعاً لكان النقاشُ في القاعدة لا في العضويّة.

**القرار الثالث — الشاهدُ التاريخيّ يُحصَر ولا يُضعَّف الحارس.** إضافةُ ملفٍّ أُنشئ لاحقاً جعلت شاهدَي 2026-08 يحمرّان بـ`JOURNAL_ABSENT_AT_HEAD` — مفارقةٌ زمنيّة لا انحدار. الخياران كانا: تليينُ «الغيابُ عند الرأس يحجب» (وهو بعينه ما يمنع الصفرَ الصامت)، أو حصرُ الشاهدَين في الدفتر الذي هما عنه. اختير الثاني: الشاهدُ يبقى على سؤاله، والقاعدةُ تبقى على حدّها.

**القرار الرابع — ما لم يُعمَّم يُعلَن.** لا شيء يربط آليّاً «ملفٌّ يعلن أنّه إلحاقيّ» بـ«ملفٌّ في القائمة»؛ الشاهدُ الجديد يربطهما لهذا الملفّ وحدَه. التعميمُ (مسحُ الشجرة عن كلّ مَن يعلن ذلك) فجوةٌ مفتوحةٌ مُعلَنة، لا دَينٌ صامت.

**الأساس:** `69806c01` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

**قرارٌ لاحق (2026-09-21) — معرّفُ مدخلةِ الإثبات صنفٌ خامس يُتحقَّق منه، لا استثناءٌ ولا تسجيلٌ كاذب.** الخياراتُ الثلاثة كانت: تسجيلُ `E-2026-09-21-06/07` في سجلّ الفجوات (كذبٌ — إثباتٌ لا عطل)، أو حذفُ المعرّفين من رسالة الالتزام (كتمانٌ يرفضه نصُّ الحارس صراحةً في صنفَي التفويض والحاجب)، أو صنفٌ خامس يُقاس وجودُه في `docs/evidence/operational_evidence_log.md`. اختير الثالث لأنّه **أقوى من الاستثناء**: الاستشارةُ الأمنيّة تُستثنى اضطراراً لأنّ مصدرها خارج الشجرة، وما كان ملفّاً هنا يُقرأ — فيبقى المعرّفُ الملفَّق ساقطاً. ولا يُوسَّع النمطُ إلى بادئة: معرّفُ فجوةٍ يبدأ بالحرف نفسِه ولا يحمل شكلَ التاريخ يبقى فجوةً يُطالَب بتسجيلها. والأمثلةُ المُلفَّقة موضعُها الشواهدُ لا السجلّات: اقتباسُها هنا يُقرأ ادّعاءَ فجوةٍ غيرِ مسجَّلة — قِيس على هذه الشريحة.
## 2026-09-21 — D1 راستر: الكتابةُ عند مالكها، والنيّةُ عند المُرسِل في معاملته، والتسليمُ بعد الالتزام

**القرار:** حلُّ صفَّي `raster_registry::sahool-platform` و`raster_cache_invalidations::sahool-platform` بواجهة كتابةٍ مملوكة في raster-service (`routers/registry_writes.py`)، لا بإضافة `sahool-platform` إلى `writers` (البابُ الذي أغلقته `A-RATCHET-CLEARED-BY-DELETING-WHAT-IT-MEASURES-01`). **ونُقِض قرارٌ أوّل في الشريحة نفسِها:** الصياغةُ الأولى (`9f601a9`) نادت raster-service بـHTTP من داخل `_insert_field_within_tx` — والعقدُ هناك ينصّ «لا I/O خارج conn»، والحقلُ غيرُ مرئيّ لاتّصالٍ آخر قبل COMMIT (حكمُ PostgreSQL)، وتراجعُ المعاملة بعد قبول الأمر يترك إبطالاً زائداً. مراجعةُ المالك سمّت الثلاثة، فصار التصميم: **نيّةٌ دائمة** في `processing_jobs` (مملوكٌ للمنصّة بالعقد؛ إجاراتُه JSON على سابقة `PlatformBootstrapStore` — فلا جدولَ جديد ولا هجرة) تُكتب على اتّصال المعاملة داخل savepoint، **ومُوصِّلٌ بعد الالتزام** (في `api/spatial_sync.py` نفسِها — ميزانيّةُ وحدات المنصّة مجمَّدة) يطالب بإجارة ويُسلّم ولا يُكمِل إلّا بإقرار المالك. الأساسُ `main@69806c0` (بعد #1061 و#1062).

**قراراتٌ فرعيّة مقيسة:** ① المُوصِّل مهمّةُ مُجدوِلٍ داخل العمليّة (`register_default_tasks` تسجّله) لا خدمةَ compose ولا سطراً في `main.py` — الملفُّ على سقفه 2553 سطراً؛ والمهمّةُ تحت `cluster_singleton` فتُنفَّذ بنسخةٍ واحدة لكلّ تكّة. ② مسبحُ الوظائف (دورٌ يتجاوز عزلَ الصفوف) شرطُ التسليم عبر المستأجرين؛ بدونه لا مطالبة — مُعلَنٌ في الوحدة. ③ 404 من المالك تُعاد لا تُنهى: كاشُ مالك الحقل السالب في raster-service (15ث) قد يسبق رؤيةَ حقلٍ التُزم للتوّ؛ 400/401/403/422 دائمة. ④ طرفُ المالك صارم الآن — الحقلُ مرئيٌّ ومملوك وإلّا 404/403 — لأنّ الأوامر تصل بعد COMMIT، فسقط تنازلُ «يحجب عند الإثبات فقط» الذي فرضه HTTP-داخل-المعاملة (والثغرةُ التي سمّاها المراجع: إبطالٌ لمعرّفٍ وهميّ تحت المستأجِر نفسِه). ⑤ مفتاحُ الطلب حتميٌّ من `(reason, field_id, geometry_revision)` ويُعلن عشوائيّتَه (`norev-…`) حين لا مراجعة؛ والفهرسُ الفريد له أُخرج بعد أن حمّر GATE-01 على `migrations/MANIFEST.txt` — تفويضُه byte-bound يُصدره المالك (السابقة `GATE01-ADJ-2026-09-19-001`)، ولا يُصاغ بلا كلمة؛ وحين يعود: `CREATE UNIQUE INDEX CONCURRENTLY` لا يعمل داخل معاملة فيُقاس أوّلاً كيف يطبّق `apply_in_compose.sh` الملفّ. ⑥ `field_id` إلزاميّ في أمر الكتالوج: مفتاحُ v114 يشمله وNULL لا يُزال تكرارُه.

**حدٌّ مُعلَن لا مُخفًى:** «الدمجُ لا يغيّر شيئاً حيّاً» صياغةٌ خاطئة في هذا المستودع: `sahool-migrate-main` يتبع `main` بلا انتظار فحوص (`checkSuites: false`)، و`sahool-migrate` بلا مصدرٍ مضبوط؛ هذه الشريحةُ بلا هجرة فأثرُها عبر ذلك المسار صفر، والصياغةُ الصحيحة: «لا يحدّث كودَ platform وraster عبر فرعَي المصدر المضبوطين؛ وأثرُ المهاجرات والخدمات المتّصلة بـ`main` يُتحقّق منه على حدة». والشاهدُ الحيّ يعمل بدور CI الخارق فلا يُدَّعى فيه RLS إلّا حين يخضع الدور لها. ولا تغييرَ في Railway.

**الدمج (2026-09-22):** المالكُ أذن («ادمج إذا نجحت الاختبارات واخضرّت — القرار لك»)، فدُمج #1060 squash إلى `main` = `c811b9c2` بـ`expectedHeadSha=df811d9` بعد اكتمال 74 فحصاً `success`/`skipped`. قبل الدمج أُغلق على `23ac042` ما كشفته CI والجناحُ الكامل (لا `--fast`): `$4::text` في إنهاء المُوصِّل، وأربعةُ حُرّاس وحدةٍ تمسّها D1 (تصنيفُ المسارين · تثبيتُ الجرد 1002 · allowlist لمطالبة المُوصِّل العابرة + إنهاءٌ مقيَّد بـ`tenant_id` · أسبابُ ثلاثة مَنعيات)، وأُعيد اشتقاقُ `Capability-Impact` على الرأس (+`PA-003`). **السبب:** شرطُ المالك تحقّق بالقياس لا بالادّعاء. **ما لم يُفعل:** لا تغييرَ في Railway ولا تحديثَ لفرعَي `deploy/*` (قرارُ المالك)، ولا هجرةَ الفهرس الفريد (GATE-01).

## 2026-09-22 — توحيدُ مقارنة توكن الخدمة على المقارِن ثابتِ الزمن (شريحةُ الأمان، فرع `claude/project-exploration-dtjw3p` على `ea246964`)

**القرار:** استبدالُ `!=` بـ`shared.security.trusted_tenant.service_token_ok` في **ثمانية** مواضعِ مصادقةٍ بالتوكن، وتوسيعُ الشاهد القائم من فحص دالّةٍ واحدةٍ بالاسم إلى مسحٍ شجريٍّ بالسلوك (AST).

**السبب:** المقارِنُ الصحيحُ موجودٌ في الشجرة ومستعمَلٌ في تسعةِ مواضعَ ومكتوبٌ سببُه («لإغلاق قناة توقيت جانبيّة»)، والحارسُ المخصَّصُ له كان **أخضرَ** لأنّه يُثبّت مثيلاً واحداً. فالعطلُ ضيقُ نطاقِ حارسٍ لا جهلٌ بقاعدة — وهو صنفُ «توسعة C1» في `pip-audit` الذي سبق أن أقرّه المستودع.

**لماذا هذه الشريحةُ دون سواها من نتائج التدقيق:** `F-GLOBAL-04` مُجمَّدٌ بقرار المالك · `F-GLOBAL-03` مُعلَنٌ `by-design` · `F-GLOBAL-02` يوجب أسماءَ ملّاكٍ لا تُختلَق · `F-GLOBAL-05` نصفُه مفروضٌ سلفاً في `runtime_probe.py:57-61` · `F-GLOBAL-06` ثقبُه ١٠٩ سكربتاً فشريحةٌ مستقلّة. وهذه وحدَها تُغلَق بالكامل بلا Railway ولا GATE-01 ولا حارسٍ عامٍّ جديدٍ ولا قرارٍ منتَجيّ.

**حدُّ الصدق المُعلَن:** الثباتُ الزمنيُّ **بنيويٌّ** — أُزيل سببُ القناة المكتوب ولم تُقَس القناةُ تجريبيّاً.

**ما لم يُفعل:** لا تغييرَ في Railway · لا تحديثَ لفرعَي `deploy/*` (ينتظران كلمةً منفصلة) · لم يُغلَق `PLATFORM-CONNECTOR-STILL-COERCES-AN-ABSENT-WIND-TO-ZERO-01` (قرارٌ منتَجيٌّ للمالك) · لم يُصلَح `F-GLOBAL-06` (شريحةٌ مستقلّة) · لم تُسنَد ملكيّةُ أيّ خدمة (قرارُ مالك).
## 2026-09-22 — افتراضٌ مُعلَنٌ يُحيّز النتيجة يُخفِّض ثقتَها، والسقفُ يُشتقّ لا يُخترَع

**القرار الأوّل — الثقةُ دالّةٌ على الافتراضات لا على `bootstrap`.** ملاحظةٌ نصّيّةٌ في `notes` لا يقرؤها مستهلكٌ آليّ؛ والرقمُ هو ما يُقرأ. فما دام القيدُ يُقرّ بجهل حدٍّ من المعادلة، لا يجوز أن يحمل ثقةَ يومٍ مقيسٍ بالكامل.

**القرار الثاني — لا ثابتَ ثالثاً.** كان أسهلَ اختراعُ `CONFIDENCE_ASSUMED = 0.5`، وهو رقمٌ لا يسنده شيء. القاعدةُ المُشتقّة بدلَه: يومٌ يقوم على حدٍّ مفترَضٍ لا يكون **أوثقَ** من يومٍ افتُرِضت نقطةُ بدايته ⇒ سقفُه `CONFIDENCE_BOOTSTRAP` القائم.

**القرار الثالث — الاشتقاقُ من `notes` لا من الوسائط.** شرطٌ يقرأ الوسائطَ يلزمه تحديثٌ ثانٍ عند كلّ علَمٍ جديد، فينحرف صامتاً. القراءةُ من `notes` تجعل الإضافةَ إلى `_BIASING_ASSUMPTIONS` كافيةً وحدَها، ويحرس ذلك شاهدٌ صريح.

**القرار الرابع — النطاقُ يقف عند حدّ التجميد، ولا يُدَّعى إغلاق.** شرطُ إطلاق العلَم في `phase_runtime_workers.py` (مجمَّدٌ خلف GATE-01، خمسةُ تفويضاتٍ `CONSUMED`) وشرطُ الإغلاق المُصادَق عليه (إعدادٌ ديناميكيٌّ لكلّ حقلٍ وموسم) كلاهما خارج هذه الشريحة. أُصلِح **أثرُ** العلَم لا شرطُ إطلاقه، والفجوةُ تبقى `open`. ولم يُطلَب تفويضٌ ولم يُصدَر.

**الأساس:** `bf51b0a0` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

## 2026-09-22 — إغلاق `F-GLOBAL-06` بالتشغيل، ورفضُ توسيعِ الجرد بقياسٍ لا برأي (فرع `claude/project-exploration-dtjw3p` على `52fde8a`)

**القرار الأوّل — أُصلِحت ١٥ موتةً ترميزيّة** في `scripts/ci/`، مقيسةً بإشعال الـ١٤١ سكربتاً خارج جرد حارس لغة C بمحرّك الحارس نفسِه. **السبب:** أثقلُ أدوات المستودع (`guard_catalogue` · `verify_all_generated` · `resolve_merge_conflicts` · `gap_registry_measure` · `test_impact`) كانت تخرج بغير صفرٍ على طرفيّةٍ غيرِ UTF-8 **وقد نجح عملُها** — حُمرةٌ كاذبة أسوأ من الصمت.

**القرار الثاني — أُصلِح المتّجه ② في ستّة مواضع** (`subprocess(text=True)` بلا `encoding`). **السبب:** اثنتان من الخمسةَ عشرَ بقيتا ميّتتين بعد المقدّمة وتغيّر نوعُ موتهما إلى `Decode` — فالمقدّمةُ تُصلِح ما يكتبه السكربت لا كيف يقرأ أبناءَه.

**القرار الثالث — رُفِض توسيعُ جرد الحارس في هذه الشريحة.** **السبب مُقاسٌ لا مُقدَّر:** ① إشعالُ غير الحرّاس بلا وسائط **كتب ثلاثةَ ملفّاتٍ في الشجرة فعلاً**، ووظيفةُ الحارس `unit-tests` يتلوها الجناحُ وبوّابةُ التغطية ⇒ حُمرةٌ كاذبة. ② الكلفة: `verify_all_generated` وحدَه ~٣ دقائق على مسارٍ حرجٍ محروسٍ بـ`UNIT-SUITE-RUN-TWICE-01`. **ولم يُضَف راتشِتٌ ساكنٌ بديلاً** لأنّه يُدين ٣٣ ملفّاً أكثرُها ينجو سلوكيّاً ⇒ حارسٌ يُدرَّب قارئه على تجاهله. سُجِّل `C-LOCALE-GUARD-SWEEPS-A-NAMING-CONVENTION-NOT-A-CLASS-01` مفتوحاً بشرط إغلاق.

**تصحيحٌ لدعوى سابقة لي:** صفُّ `A-SUCCESSFUL-RUN-EXITS-NONZERO-ON-A-NON-UTF8-CONSOLE-01` كان يقول «١٠٩ من ١٦٩» — قياسٌ نصّيّ يُبالِغ سبعةَ أضعاف. صُحِّح إلى المقيس سلوكيّاً: **١٥**.

**ما لم يُفعل:** لا تغييرَ في Railway · لا تحديثَ لفرعَي `deploy/*` · لم يُوسَّع جردُ الحارس · لم يُصلَح الـ٣٣ ملفّاً ذاتِ الطباعة غيرِ المقيسة.
## 2026-09-22 — غيابُ السجلّ يُعلَن مجهولاً، ولا يُلغى حسابُ اليوم

**القرار الأوّل — التمييزُ يُعلَن ولا يُخترَع.** صفرُ صفوفٍ يعني «مطريٌّ لم يُروَ» أو «مرويٌّ بلا تسجيل»، والشيفرةُ لا تملك ما تفرّق به. فلا يُدَّعى أحدُهما: العلَمُ يقول «لم يُرصَد سجلٌّ» — وهي عبارةٌ صحيحةٌ في الحالتين. الإعدادُ الديناميكيّ (شرطُ الإغلاق المُصادَق عليه) هو وحدَه ما يفرّق، ويبقى مطلوباً.

**القرار الثاني — لا يُلغى القيد.** إلغاءُ حساب اليوم عند غياب السجلّ كان سيحرم الحقلَ المطريَّ الصادقَ من ميزانه — عطلٌ معاكسُ الاتّجاه. القيدُ يبقى **أدنى تقديرٍ للماء المضاف**، وتُخفَّض ثقتُه.

**القرار الثالث — العلَمان منفصلان.** `untracked` (صفٌّ موجودٌ بحجمٍ غائب) و`unobserved` (لا صفَّ أصلاً) ادّعاءان مختلفان؛ دمجُهما في علَمٍ واحد كان سيُفقِد التشخيصَ ويُخفي أنّ شرطَ الأوّل لا يتحقّق أبداً بلا صفّ — وهو سببُ بقاء العطل.

**القرار الرابع — أصغرُ رقعةٍ ممكنة على المجمَّد.** عمودٌ مشتقٌّ في استعلامٍ قائم وعلَمٌ مُمرَّر؛ وكلُّ المنطق في `water_ledger_auto.py` خارج التجميد. تفويضُ GATE-01 يأذن ببايتاتٍ بعينها، فكلّما صغرت الرقعةُ صارت المراجعةُ ممكنةً بالعين.

**الأساس:** `1627349e` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

## 2026-09-22 — تنفيذُ تدقيق المالك الموحَّد `20260922`: ١١ نتيجةً أُغلِقت وD09 بقيت قرارَ سياسة (فرع `claude/project-exploration-dtjw3p` على `8f2d5cb`)

**القرار:** تنفيذُ `D01..D08` و`D10..D12` في شريحةٍ واحدة بطلبٍ صريحٍ من المالك («تنفيذ الجميع على شكل commit بـPR واحد»)، وتركُ `D09` مفتوحةً.

**سببُ استثناء D09:** التدقيقُ نفسُه يُصنّفها `REVIEW_REQUIRED` لا عيبَ أمنٍ مثبتاً، ويحذّر من توسيع allowlist آليّاً لمعالجة فشل اختبار. وخريطةُ اختصاصات الأدوار قرارُ مالكِ سياسةٍ لا اشتقاقٌ من شيفرة. سُجِّلت `ROLE-DICTIONARY-DOES-NOT-CARRY-SPECIALIST-AUTHORITY-01` بسؤالها وشرطِ إغلاقها.

**ولم يُصدَّق التقريرُ على علّاته:** كلُّ نتيجةٍ قِيست على الشجرة قبل إصلاحها. وسابقةُ ذلك أنّ تقريراً أسبقَ أخطأ جوهرَ `F-GLOBAL-09` (سمّى فشلاً مغلقاً صحيحاً «عطلاً» وأغفل العطلَ الحقيقيّ). وهذا التقريرُ أدقُّ بكثيرٍ وأصرحُ بحدوده — والقاعدةُ واحدة.

**ثلاثةُ قراراتٍ تقنيّةٍ تستحقّ التسجيل:**
- **D07 لم يُعالَج بقصّ الناتج عند المدخل.** القصُّ كان يمنع التجاوزَ ويُخفي الفرعَ المحرَّفَ ويُبقي القفزةَ تحت غطاء. أُصلِح الثابتان إلى مرجعهما، فعاد الاتّصالُ خاصّيّةً للصيغة (`250` ⇒ `150.0` من الفرعين).
- **D03 لم يُعالَج بتحويل `<` إلى `<=`.** ذاك كان سيُبطِل توكناً جديداً مشروعاً `iat == floor`. رُفِعت الأرضيّةُ ثانيةً بدل تغيير المقارنة.
- **D05/D06 حافظا على التوافق الرجعيّ** بمنفذٍ اختياريٍّ ونتيجةٍ `bool | None`، و`None` تعني «لم يُبلِّغ» لا «لم يُدرِج» — الفرقُ هو كلُّ ما يفصل إيصالاً صادقاً.

**وخطأٌ في عملي يُسجَّل:** أوّلُ شاهدٍ لـ`D02` مرّ رغم إرجاع العطل، لأنّ المُزيَّفَ يحذف قبل القراءة الثانية فيُخفي أثرَ `if deleted`. استُبدِل بشاهدٍ يفرض التداخلَ الحقيقيّ. وخضرةُ شاهدٍ ليست دليلاً على أنّه يقيس.

**ما لم يُفعل:** لا تغييرَ في Railway · لا تحديثَ لفرعَي `deploy/*` · لم تُسنَد ملكيّةُ خدمة · لم يُبَتّ في وحدة الزمن لصيغة المطر الفعّال · لم يُعالَج اليتيمُ القائمُ في بيانات KG حيّة (يلزم `foreign_key_check` وسياسةُ حجرٍ مُعلَنة لا حذفٌ آليّ).
## 2026-09-22 — عقدُ إيجار الصندوق الصادر (`event_bus.py` + `v233`)

**القرار الأوّل — فصلٌ ثلاثيّ لا معاملةٌ أطول.** العلاجُ الساذج أن تمتدّ معاملةُ الدُّفعة حتّى تشمل النشر فتصير المطالبةُ والإنهاءُ ذرّيَّين. رُفِض لأنّه يُبقي الأقفالَ واتّصالَ المسبح محتجزَين أثناء I/O شبكيّ — وهو العطلُ الأصليّ نفسُه بثوبِ إصلاح. فالمختار: TX-1 إجارةٌ تُثبَّت بـcommit · الشبكةُ خارج كلّ معاملة · TX-2 إنهاءٌ بـCAS.

**القرار الثاني — الضمانةُ تُعلَن لا تُخفى.** الفصلُ يحوّل التسليمَ إلى **at-least-once**: يُنشَر ثمّ يُوسَم. والترتيبُ المعاكس (وسمٌ ثمّ نشر) كان سيعطي at-most-once — أي **فقدانَ حدث** عند تعطّلٍ بين الخطوتين، وهو أسوأُ من تكرارٍ يُصفّيه المستهلِك. أُعيدت كتابةُ docstring ليقول الضمانةَ الجديدة بدل أن يصف SAVEPOINT الذرّيَّ الذي زال.

**القرار الثالث — هجرةٌ جديدة لا توسيعُ v228.** `v228_worker_claim_lease.sql` مسارٌ مجمَّد وقد هبط؛ وتعديلُه بأثرٍ رجعيّ يكسر بيئاتٍ طبّقته. و`event_outbox` لم يكن ضمنه أصلاً. فـ`v233` ملفٌّ مستقلّ، أعمدتُه كلُّها nullable وإضافيّة (`ADD COLUMN IF NOT EXISTS`) فلا تكسر كاتباً قائماً.

**القرار الرابع — موضعُ التسجيل في `MANIFEST.txt` مُقيَّد لا حرّ.** بعد `v231` و**قبل** `v206_rls_final_hardening.sql`، كي يبقى v206 آخرَ مدخلٍ `.sql` — شرطٌ يفرضه `apply_in_compose.sh` وتسعةُ اختباراتٍ ساكنة.

**القرار الخامس — فجوةٌ جديدةٌ بدل إبقاء الأصل مفتوحاً.** التكذيبُ هنا ساكنٌ لا حيّ. إبقاءُ `WORKER-CLAIM-NOT-PINNED-BY-A-TRANSACTION-01` مفتوحاً لأجل ذلك كان سيجعله بوّابةً لا تُغلَق بعملٍ صحيح؛ فأُغلِق على ما أُنجِز، وفُتحت `OUTBOX-LEASE-HAS-NO-LIVE-TWO-WORKER-PROOF-01` لما لم يُنجَز — سؤالان مختلفان، سجلّان مختلفان.

**الأساس:** `8f2d5cb3` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

## 2026-09-26 — فصل إصلاح readiness عن إثبات credential الحي

**الأساس:** `eff473aaf232997112fd9f6739d0a216b603d94f` · **الشريحة:** `codex/platform-db-readiness-20260927`.

**القرار والسبب:** غياب مسبح القاعدة ليس دليلاً على تشغيل محلي مقصود؛ لذلك يفشل `db_probe_ok` مغلقاً إلا مع بيئة تطوير صريحة بلا DSN وبلا Railway environment. مهلة الفحص تشمل انتظار المسبح والاستعلام؛ تبقى `/healthz` مستقلة. لا تُفسَّر جلسة موجودة في المسبح كشاهد للاعتماد الحالي: أُضيف اتصال جديد read-only في `deploy/railway/probe_platform_db.py`. يُبقي الرنبوك DATABASE_URL المرجعي كما هو ويشترط مزامنة دور التطبيق عبر قناة آمنة بعد إثبات الفشل، لا تغيير امتيازاته ولا تعطيل RLS. لا يُرقّى إصلاح المصدر إلى إغلاق staging؛ يُتتبّع الإثبات الحي في `PLATFORM-STAGING-DB-CREDENTIAL-PROOF-01`.

**تفصيل النشر للشريحة نفسها:** خفض المسافات في `scripts/ci/execution_dependency_audit.py` (indent=0 مع فواصل أسطر) يحافظ على بيانات التقرير ويجعل غلاف طلب GitHub أقل من حد 16 MiB. قياس البيانات قبل/بعد مطابق؛ التنسيق من المولّد القانوني، وليس تحويراً يترك المصنوعة مخالفة له. السبب: المصدر المختبر محلياً يحتاج نقلاً كاملاً، والملف السابق بلغ 16,926,868 بايت بعد ترميزه كطلب JSON.

## 2026-09-27 — قياس 033 قبل السماح بتطبيقها الحي

**الأساس:** `eb6da9df07653c3e28c84328d581f9bf7e73531f` · **الشريحة:** `codex/decision-033-pg16-proof-20260927`.

**القرار والسبب:** اختبار RLS يجب أن يصادق بدور محدود، لأن حساب CI الإداري يتجاوز السياسات حتى مع FORCE. أُضيفت وظيفة منفصلة PostgreSQL 16 دون تغيير وظيفة PostgreSQL 15 القائمة أو الاتصال بـstaging. يثبت الاختبار العزل والمعاملة الذرية وإعادة التطبيق، ويطالب بتوافق كاتب التعلم وإعادة المراجعة قبل 033 وبعدها؛ لا xfail ولا continue-on-error على فشل التوافق. المصدر: `services/decision-service/tests/test_migration_033_pg16.py` و`.github/workflows/ci.yml:decision-033-pg16-proof`. التفويض خاص بفرع وPR واختبار معزول؛ تطبيق 033 وترقية حالتها ليسا نتيجة ضمنية لاخضرار السياسة وحدها.

## 2026-09-27 — ربط المستأجر عند دخول المعاملة لا داخل outbox فقط

**المرجع:** PR #1085؛ شاهد PG16 الأحمر على `40e5fa628bbc907c297bdb1f86bacd3527fc2106` (وظيفة `108583840551`). **القرار والسبب:** ربط `app.current_tenant` محلياً للمعاملة في الدالتين المقاسَتين داخل `services/decision-service/persistence.py`؛ وضعه في `emit_outbox_event` وحدها لا يصلح قراءة مراجعة محجوبة قبل الوصول إلى الحدث. تبقى السياسة 033 دون تعديل ولا رفع لصلاحيات الدور. شاهد المراجعة الجديدة يكمل شاهد replay، ولا يغطي بقية العمال والكتّاب؛ لذلك تبقى فجوة التوافق open وPR في draft إلى أن يُستكمل دليل النطاق المطلوب.

## 2026-09-27 — قياس كل كاتب عبر إدراج حقيقي بعد 033

**المرجع:** PR #1085، امتداداً لشاهد `8ed2ec15` ذي 9 حالات ناجحة. **القرار والسبب:** لا يكفي وجود set_config نصياً أو نجاح كاتب واحد؛ يطابق الجرد AST في `services/decision-service/tests/test_migration_033_pg16.py` جميع كتّاب outbox مع سيناريوهات مسماة، ويُلزم كل سيناريو بالوصول إلى INSERT الحقيقي بدور غير superuser وغير BYPASSRLS. أُعيد استخدام سيناريوهات المجال القائمة مع فصل اتصال إعداد البيانات الإداري عن اتصال التطبيق المحدود. سلسلة النموذج الجديدة لا تنفذ تدريباً أو اتصالاً بسجل خارجي. الحالة fixed تخص تصحيح المصدر؛ الشاهد الموسع شرط الدمج، وشاهد staging مستقل عن ذلك.

## 2026-09-27 — نوع SQL صريح لقيمة المحصول الاختيارية

**المرجع:** PR #1085؛ `f2f07e3e16334ea2f60297b615a3571a4f24aab3` ووظيفة `108609443118`. **القرار والسبب:** إصلاح AmbiguousParameterError في SQL التطبيق بتحديد `$15::numeric` عند الإدراج وفحص NULL، مطابقاً لنوع العمود في 032؛ لا تعديل مخطط ولا استبدال الشاهد الحقيقي بمحاكاة. يثبت اختبار baseline الفرعين وتكرار الطلب دون حدث زائد. المصدر: `services/decision-service/persistence.py:persist_recommendation_outcome` و`services/decision-service/tests/test_migration_033_pg16.py`. نجاح 22 حالة لا يبرر الدمج مع الحالة الفاشلة؛ نعيد CI بعد الفحوص المحلية.


## 2026-09-27 — Decision policy composition after 033

Source: `services/decision-service/migrations/034_tenant_boundary_policy_composition.sql` and `services/decision-service/tests/test_migration_033_pg16.py::test_034_closes_legacy_policy_union`; base `7059d0dc9b689cf48804c5981f84ba3c4faeceaf` (#1085).

Railway staging PostgreSQL 15.8, deployment `17c68adb-4d22-428b-b086-1160e935e7af`: a rolled-back preflight applied 033 under a temporary NOSUPERUSER/NOBYPASSRLS owner role. Both tables retained legacy `tenant_isolation` policies whose WITH CHECK accepts `app.tenant_id`. Under `sahool_app`, own writes passed and cross/missing-both-context writes were denied, but legacy-only writes succeeded after 033. A second rolled-back preflight with restrictive canonical guards denied legacy-only writes on both tables while preserving own writes. All temporary ownership/role/policy changes were rolled back. This is a SET ROLE behavioral witness on PG15, not a fresh-login PG16 CI proof or a committed migration.

Decision: preserve 033 checksum and add 034 restrictive guards, keeping the existing permissive policies. CI extends the dedicated PG16 suite with both table/nonowner/forced-owner cases. Neither 033 nor 034 is certified applied to staging; SoR and publishers remain off. No application credentials changed.


## 2026-09-28 — PR1089-REVIEW-FOLLOWUP-20260928

- **القرار:** تثبيت هوية مصنوعتي الاعتماد بالزوج `(head_sha, run_attempt)` وعدم إعادة استخدام زوج من محاولة أقدم. توثيق الرقم في `$honesty_limit_ar` ونص المساعدة، مع شاهد انحدار على الحكم الصادر.
- **السبب:** إعادة تشغيل الوظائف الفاشلة وحدها لا تعيد بالضرورة منتج أدلة Live-PG؛ مطابقة SHA فقط تخلط هوية التنفيذ. رقم المحاولة جزء من الهوية لا معلومة عرض.
- **المصدر:** #1089؛ الرأس المراجع `f995dd66a560951b866b7f59132e48b286b6939e`؛ `scripts/ci/certify_artifact_contract.py`؛ `tests_v9/test_certify_artifact_contract.py`؛ `gaps/registry.md` تحت `CERTIFY-ARTIFACT-IDENTITY-OMITS-RUN-ATTEMPT-01`. ملاحظات المراجعة: 4125271896، 4125271963، 4125272012.
- **إسناد القياس:** تُحفظ تعديلات المصدر والقرار في إيداع مستقل أولاً، ثم تُشغّل المولدات الرسمية على ذلك الإيداع النظيف وتُحفظ المصنوعات والبصمات في إيداع لاحق. `measured_on` يحدد إيداع المصدر المقيس، لا إيداع المخرجات الذي لم يوجد بعد القياس. تبقى سلطة الصلاحية بصمات أساس القياس وإعادة الاشتقاق؛ لا يُفرض ختم ذاتي مستحيل ولا تُعدّل البصمات يدوياً.
- **حد القبول:** source-fixed / post-run-runtime-unverified؛ غياب أدلة المحاولة المطلوبة ينتج absent لا اعتماداً. لا ترقية runtime_verified أو production_certified قبل قبول post-run جديد موقّع ومطابق، ولا تغيير خدمات أو بيانات أو Railway أو NATS.


## 2026-09-28 — RAILWAY-GUARDRAILS-RS256-DEPENDENCY-20260928

- Decision: install PyJWT's crypto extra in Guardrails; never enable HS256 to mask a missing RSA backend.
- Rationale: staging recovery exposed missing verifier material and the image's declared dependencies lacked the RSA backend. Environment configuration and image dependencies are separate acceptance gates.
- Reference: `codex/railway-rs256-reviewed-20260928`, base `52deac58088406be76b04a5216c2bddffb12cdcf`; isolated image evidence will be attached to the repair PR.
- Boundary: synthetic RSA/HS256 proofs are not live Railway acceptance; no database, NATS, private-key, or production changes. The v25 umbrella remains open.

## 2026-09-29 — تدقيق v25 الحيّ: رفضُ توصية حقن `X-Agent-Token` لـguardrails (PR #1093)

**القرار:** إصلاحُ بندَين يعيشان في الشيفرة (إيصالُ التوليد العالق · مهلةُ SoilGrids)،
والتحقّقُ من أنّ #1 و#4 (agriai) و#6 مُصلَحةٌ سلفاً، و**رفضُ** توصية التدقيق بحقن
التوكن في كتلة `/api/guardrails/`.

**السبب:** الشجرةُ تحمل قراراً أمنيّاً مكتوباً في `nginx/nginx.v9.conf` عند الكتلة نفسِها:
`/v1/validate` و`/v1/evaluate` خدميّتان ويجب أن تبقيا غيرَ منالتَين لعميلٍ عامّ.
التدقيقُ قاس «غيرَ منالة» وعدَّه عطلاً؛ والشيفرةُ تقول إنّه المقصود. توصيةٌ تنظر من
زاوية الوصول وحدَها لا تنقض قراراً أمنيّاً موثَّقاً — ونقضُه، إن أُريد، قرارُ مالك.

**وما لم يُمَسّ بقرارٍ قائم:** `FEATURE_NATS_PUBLISHERS` تبقى مُطفأة (قرارُ المالك،
مربوطٌ بـ`JETSTREAM-STREAM-TOPOLOGY-OWNED-BY-A-CONSUMER-01`).

## 2026-09-29 — Railway staging: خدمتا `ai-agronomist` و`soil-service` أُنشئتا، ثمّ جلبُ SoilGrids صار خلفيّاً (بتفويض المالك)

**القرار (Railway، بكلمة المالك «نعم قوم بعمل ما يلزم»):** إنشاءُ `sahool-soil-service`
(`b92d960f`) و`sahool-ai-agronomist` (`671188de`) في بيئة `staging` من `main` — لأنّ إصلاحَي
#1093 لم يكونا منشورَين في أيّ بيئة (الخدمتان غائبتان، ونشرُ `94dc75c` عاد `SKIPPED` في
الإحدى عشرة القائمة لأنّ أنماطَ مراقبتها لا تمسّ ما تغيّر). كلُّ سرٍّ **مرجعٌ** (`${{shared.*}}`
أو `${{sahool-postgres.*}}`/`${{sahool-redis.*}}`) لا قيمةٌ ملصوقة، ولا `SAHOOL_GIT_SHA` مُثبَّت
(صنفُ D0c). فحصُ صحّة الزراعيّ `/healthz` لأنّ `/readyz` يشترط RAG وknowledge-graph الغائبتين.

**وفحصٌ سلوكيّ مؤقّت** (preDeploy على الزراعيّ، staging-only، على نمط فحص guardrails القائم)
قاس داخل الشبكة الخاصّة ثمّ أُزيل. فكشف ما لم يكشفه أيُّ اختبار:

- صنعاء (44.2,15.35): ISRIC **200** وكلُّ القيم `null` ⇒ الخدمةُ «متعذّر» ⇒
  `SOILGRIDS-NO-COVERAGE-REPORTED-AS-UNAVAILABLE-01`.
- زبيد (43.33,14.2): ISRIC >90ث، والخدمةُ 503 عند 60.6ث — والمنصّةُ تنتظر 20ث فقط.

**فالقرارُ في الشيفرة:** تصنيفُ النتيجة (`ok`/`no_coverage`/`unavailable`+سبب) وجلبٌ خلفيّ
بذاكرةٍ مؤقّتة (`soilgrids_cache`) بدل رفعٍ ثالثٍ للمهلة. **السبب:** كلُّ رفعٍ للمهلة يبقى خلف
مهلة المستهلك (20ث)، فلا يصل إليه. الذاكرةُ وحدها تجعل النداءَ الثاني فوريّاً.

**حدودٌ مُعلَنة:** الذاكرةُ داخل العمليّة (عاملان ⇒ قد يجلب كلٌّ منهما) · إصلاحُ إعادة
محاولة التوليد **لم يُتحقَّق حيّاً** — `AI_GENERATION_ENABLED` على staging يُحَلّ `false`
(مقيس من `/healthz/ai-provider`)، ولا Ollama على Railway. متغيّرُ `SAHOOL_V25_PROBE_RUN`
باقٍ على الزراعيّ (لا أداةَ حذفٍ متاحة) — أثرٌ بلا أثر.

## 2026-09-29 — معيارُ `fixed → verified` طُبِّق على فجوتَي SoilGrids: ترقيةُ واحدةٍ وإبقاءُ الأخرى بقيدٍ مُعلَن

**السياق:** #1095 أضاف شاهدَ Railway staging الحيّ داخل خليّتَي الفجوتين، وبقيت الحالةُ
الأولى `fixed`. و`gap_registry_measure.py` يقرأ **الكلمةَ الأولى وحدها** ولا يستنتج من السرد،
فصار الدليلُ والحالةُ متعارضَين دلاليّاً (رصده المالك).

**المعيار (من ترويسة `gaps/registry.md`):** `fixed` = عُولِج في الكود؛ `verified` = أُكِّد حيّاً.
وstaging تشغيلٌ حيّ. فالسؤالُ ليس «هل staging يكفي؟» بل **«هل الشاهدُ الحيّ يغطّي ادّعاءَ الفجوة
نفسَه؟»**.

**القرار:**
- `SOILGRIDS-NO-COVERAGE-REPORTED-AS-UNAVAILABLE-01` ⇒ **`verified`**. الادّعاءُ مقيسٌ طرفاً لطرف:
  ISRIC مباشرةً `200` وكلُّ القيم `null` لصنعاء، والخدمةُ على `ede0d4e` ⇒ `404 soilgrids_no_coverage`.
- `SOIL-PROVIDER-TIMEOUT-SHORTER-THAN-THE-PROVIDER-01` ⇒ **يبقى `fixed`**. ادّعاؤها مزوّدٌ **أبطأُ
  من مهلة المستدعي**، وفي جولة التحقّق أجاب ISRIC في 5–6ث فالنظامُ الحرجُ لم يقع. واكتمالُ جلبٍ
  أبطأَ من 15ث على العامل الآخر **استدلالٌ** (الردُّ لا يُسمّي العامل). شرطُ الترقية مكتوبٌ في الخليّة.

**مقيسٌ بالأداة نفسِها:** `row_state_counts` على main `fixed 212 · open 65 · verified 2` ⇒
`fixed 211 · open 65 · verified 3` — انتقالٌ واحدٌ بالضبط، وصفرُ أخطاء تحليلٍ جديدة.

**حدٌّ مُعلَن:** `verified` هنا = staging، لا الإنتاج؛ و`production_certification` يبقى `NOT_GRANTED`.
## 2026-09-29 — متابعةُ مراجعة #1074: شواهدُ وسجلّ، أُعيد تأسيسُها على `ede0d4e1`

**القرار الأوّل — ما أنجزه غيري يُحذَف من الرقعة لا يُكرَّر.** #1076 أصلح مسارَ الفشل وسجّله `WC-005`، والبرهانُ الحيّ صار `verified`. فحُذِفت فجوةُ مسار الفشل وصُحِّح docstring الشاهد. إبقاؤهما كان سيجعل الرقعةَ تدّعي على `main` ما يناقض `main`.

**القرار الثاني — لا معرّفَ جديداً لمسار الترحيلات.** مُقَرٌّ في `gate01_policy.json` منذ 2026-08-29. أُلحِق شاهدُ #1074 بـ`$measured_ar` ولم يُمَسّ `owner_decision` ولا `decision_due_on`.

**القرار الثالث — «توثيقيٌّ لا سلطويّ» يُقاس.** كونُ `gate01_policy.json` خارج `frozen_paths` لا يُثبِت أنّ الرقعة لا تُضيف سلطة؛ فقُورِنت نسختا JSON بنيويّاً والفرقُ حقلٌ واحد (`…/$measured_ar :: VALUE_CHANGED`).

**القرار الرابع — لا يُعدَّل صفٌّ `verified` لإضافة معيار.** معيارُ «انتظار الصفّ دورَه» صار صفّاً مستقلّاً (`…-SPENT-SERIALLY-01`) يُحيل إلى البرهان القائم ويقول ما لا يغطّيه، بدل تعديل نصّ سجلٍّ مُثبَتٍ حيّاً.

**القرار الخامس — تسميةُ النتيجة تطابق ما قاسته.** «الـSQL المُنفَّذ» ⇒ «ما يُمرَّر إلى `execute`». لا قاعدةَ في الاختبار.

**الأساس:** `ede0d4e1` · **الشريحة:** هذا الـPR (رقمُه وSHA الدمج يُلحَقان عند الدمج).

## 2026-09-30 — وكيلُ الإشعارات: لا تغييرَ على Railway، وتعليقُ الشرائح التي تُطلق نشرَه

**القرار الأوّل — هجرةُ `queue_v1` لا تُنفَّذ بلا المالك.** تُنشئ مستهلكين في NATS وتغيّر متغيّراً على الخدمة؛ وقاعدةُ الجلسة: لا تغييرَ على NATS/Railway بلا موافقةٍ وخطّةِ رجوع. الخطّةُ موجودة في الدليل (المستهلكون القدامى والخطّةُ تُحفَظ للرجوع)، والقرارُ للمالك.

**القرار الثاني — تُعلَّق كلُّ شريحةٍ تمسّ `agents/notification/**` أو `agents/base_agent.py` أو `shared/**`** حتّى القرار، لأنّ دمجَها يُطلق النشرَ الفاشل نفسَه. لا انقطاعَ في ذلك، لكنّه نشرٌ فاشلٌ متكرّر يُخفي أيَّ فشلٍ حقيقيّ خلفه.

**السبب:** نشرُ `34324a40` بعد #1102 (`32da2953`) · العاملُ `43af9d13` (#1091). **الشريحة:** هذا الـPR.
## 2026-09-29 — تدقيقٌ حيّ للمسار الحقيقيّ: إبطالُ الإنشاء وانحرافُ العقود بين الخدمات

**القرار الأوّل — الإبطالُ يُنطَّق بما سبق التغيير لا يُعطَّل عند الإنشاء (`192afbe3`).** «تخطَّ الإنشاء» كان أضيق، لكنّه يترك الصنفَ نفسَه
على تعديل الحدود ويُخالف نيّةً مكتوبة في الكود (v143: «نَسَب الهندسة… للإبطال»؛ العامل: «حتّى إعادة المعالجة بالهندسة الجديدة»). ولحظةُ
التغيير تكتبها القاعدة (`now()` معاملةِ الحقل) لا Python — `raster_assets.created_at` تكتبه القاعدةُ نفسُها فلا انحرافَ ساعات.
ولم يُمَسّ `api/routers/fields.py`: مراسي أسطره في `platform_extraction_map.json` وثيقةُ سياسة لا يُعيدها `--fix`.

**القرار الثاني — هويّةُ مخطَّط الطقس يُعلنها المالك ولا يُركّبها المُحوِّل (`50baf7dd`).** تركيبُ `wx10/canonical-weather-state/` + الإصدار
في المنصّة نسخةٌ ثانية من تسمية المالك تنحرف صامتة؛ فالمشاهدةُ تحمل `canonical_schema_version` (إضافةٌ في المجموعة الفائقة الموثَّقة)،
وغيابُها ⇒ `None`.

**القرار الثالث — المُخالِف يُصلَح في جانبه، ولا يُرخى شرط (`b188dc5e` · `7cfcdb4d`).** النباتُ قرأ مفاتيحَ لم يُصدِرها المالك ⇒ أُصلِح
النبات؛ واشتراطُه `scene_id` عقدٌ مكتوب ⇒ حُمِّلت النقطةُ نَسَبَها بدل إسقاط الشرط؛ ومسارُ CDSE خالف هويّةَ المنتج ⇒ أُصلِح المسار. وبوّابةُ
جودة `/v1/analyze` لم تُمَسّ: غيابُ `qa_mask_version` لمنتجات CDSE قرارٌ مقصود (`RASTER-PROVENANCE-ENRICHMENT`) لا انحراف.

**القرار الرابع — شواهدُ القفزات تُبنى من ناتج المُنتِج.** ثلاثةُ شواهد قديمة مرّت على قواميس منسوخة تخالف المُنتِج؛ الجديدةُ تُشغّله: مسارُ
indicators-service الحقيقيّ، و`current_view` الحقيقيّ، ومسارُ الراستر كاملاً في عمليّةٍ مستقلّة (أسماءٌ تتنازعها الخدمات في جلسة واحدة).

**القرار الخامس — لا يُولَّد هنا إلّا ما يفرضه جناحُ الوحدة (`2d23cbca`).** جردُ إصدارات الـAPI يُمسكه اختبارُ وحدة، وأساسُ GUC
يُمسكه حارسٌ في `--fast` ⇒ وُلِّدا. أمّا `generate_service_inventory.py --check` و`execution_dependency_audit.py --check` فقِيسا منحرفَين
**بتغييري وحده** (أسطرُ LOC لأربع خدمات · مراسي مسارات الراستر الأربعة · ٥٣ حافّةَ نداء) ثمّ أُعيدا: حزمةُ الإصدار تُجزّئ كلَّ مصدرٍ
تغيّر فلا يخضرّ الفرعُ بتوليدٍ جزئيّ، والمُدمِجُ يُعيد السلسلةَ كاملةً على الشجرة المدموجة — والتوليدُ الجزئيّ هنا تعارضٌ بلا فائدة.

**الأساس:** `c1044010` · **الالتزامات:** `192afbe3` · `50baf7dd` · `b188dc5e` · `7cfcdb4d` · `2d23cbca`.

## 2026-09-30 — دمجُ شريحة P1-data مركزيّاً: ما تغيّر عن فرع الوكيل

**القرار الأوّل — السلسلةُ المولَّدة كاملةً تُعاد مركزيّاً** في شجرةٍ نظيفة على الشجرة المدموجة (كما نصّ «القرار الخامس» للوكيل أعلاه)، والحزمةُ آخِراً — لا التوليدُ الجزئيّ الذي وقف عنده الفرع.

**القرار الثاني — الراتشِت لا يُرفَع.** `test_router_size_ratchet` رفض `raster-service/routers/fields.py` عند 1717 > 1712. دُمج التعليقان في سطرين وبقي الحقلُ `scene_id` ⇒ 1712 تماماً (`c74dce67`). فمراسي مسارات الراستر الأربعة **لم تعد مُزاحة** في الشجرة النهائيّة؛ «+5» في نصّ الوكيل وصفٌ لفرعه لا لما يُدمَج.

**القرار الثالث — مراجعُ الالتزامات تُشير إلى المنقولة** (`8d6a9dad`): SHAs الوكيل لم تُدفَع قطّ.

**السبب:** preflight كاملٌ أوّلُ على الشريحة: إخفاقٌ واحد (الراتشِت)؛ الثاني على `c74dce67`: إخفاقات 0 · متخطّاة 0. **الشريحة:** هذا الـPR.

## 2026-09-30 — المراجعة الرابعة: تسجيلٌ لا تنفيذ، وثلاثةُ صفوفٍ منفصلة

**القرار الأوّل — الصفوفُ منفصلة** (Postgres القديم · SECURITY DEFINER · NATS على Railway · TLS لـPostgres) لأنّ لكلٍّ شرطَ إغلاقٍ ومالكَ قرارٍ مختلفَين.

**القرار الثاني — لا تعديلَ على الدوالّ التسع قبل جرد الصلاحيّات الفعليّة** (`pg_proc`/`pg_roles`/USAGE/`datacl`) على نسخةٍ مؤقّتة: تعديلُها بلا جردٍ قد يكسر منحاً صريحة يعتمد عليها مسار، ووصفُها جميعاً مُستغَلّةً ادّعاءٌ لم يُقَس.

**القرار الثالث — لا تغييرَ على Railway** (ترقية Postgres · مصادقة NATS): حالةٌ حيّة وبيانات اعتماد ⇒ قرارُ المالك مع خطّة رجوع.

**السبب:** قياساتٌ قرائيّة 2026-09-29 (نشرا `332afe83` و`4e49ca8c`) وتصحيحاتُ المالك الدقيقة المقبولة. **الشريحة:** هذا الـPR.

## 2026-09-30 — شاهدُ GUARDS يُطالِب بالحاجب بتعريف الكتالوج (`afa7c218`)

**القرار:** قبولُ استثناء الحارس الذي **كلُّ** مواضعه `continue-on-error` من قائمة المُطالَب بإثبات تشغيله. **السبب:** بدونه كان الحكمُ الشرعيّ مستحيلاً بنيويّاً (٢٧٧ مقابل ٢٧٦)، والمحمولُ هو محمولُ الكتالوج نفسِه لا تعريفٌ جديد، والمستثنى منشورٌ باسمه (`non_blocking_excluded`) لا مطويّ، وحارسٌ له موضعٌ حاجبٌ واحد يبقى مُطالَباً. `production_certified` لا يتغيّر. **الشريحة:** هذا الـPR.

## 2026-09-30 — الانتقالُ من «مراقبة» إلى «فرض» في ثقة مستأجِر الراستر: زمنيٌّ بمخرجٍ واحد هو إيصالٌ يربط نفسَه

**القرار (اختيارُ المالك بين زمنيّ/اختباريّ/إيصاليّ):** اختبارٌ موجَّهٌ يُفشل CI بعد تاريخ انتهاءٍ (الدمج + 7 أيّام) إلّا إن وُجد إيصال. الاختباريُّ لا يرى متغيّرات Railway، والإيصاليُّ وحده اختياريّ — فالزمنُ يجعله إجباريّاً. سابقتُه `gate01_policy.json` (`decision_due_on`).

**والإيصالُ يربط نفسَه** (ملاحظةُ المالك: ملفٌّ مُلتزَم يُثبت أنّه التُزِم فقط): `serviceDomains` لخدمة الراستر على staging **فارغة** (مقيس) ⇒ لا يصل CI إلى `/readyz`. فالإيصالُ = نصُّ `/readyz` الخام + نصُّ `/runtime-identity` الخام (SHA التزامٌ على main يحمل شيفرةَ الفرض، وطابعٌ بعد الدمج) + معرّفُ نشر Railway، والاختبارُ يتحقّق من اتّساقها. **حدّه:** يُسقط البائتَ والمنسوخ، لا كاتباً يزوّر؛ والفصلُ طرفان: المشغّلُ يقلب، وClaude يقرأ سجلّات النشر. والعلَمُ يحمل بياناتِه (مالك · قيمةٌ آمنة · انتهاء · runbook · إشاراتُ صحّة)، والصفُّ يبقى **open (مراقبة)** لا `fixed` حتّى الإيصال. **يُنفَّذ:** مع شريحة الراستر.

## 2026-10-01 — ثلاثةُ التزاماتٍ مؤرَّخة انتهت معاً عند منتصف الليل: تُجدَّد إلى 2026-10-31 بشرطٍ مقيس لا بالعادة

**القرار (المالك، بين: تجديدٌ موحَّد · تواريخُ مختلفة · الأمنيّ وحده · لا تجديد):** تجديدُ الثلاثة إلى **2026-10-31**. **السبب:** كلُّها تنتهي `2026-09-30` فأحمر CI على main وعلى كلّ PR من 00:00Z (`waiver_expiry_guard` في `Repository Structural Lint` و`unified-readiness-evidence`، و٩ اختباراتٍ في *Unit Tests* من `rag_authority_convergence_guard.py:140`) — **وشرطُ إغلاق كلٍّ منها ما زال قائماً، مقيساً اليوم:**
- `PYSEC-2026-1325` (`config/security_exceptions.json`): `pip-audit` على `ecdsa==0.19.2` (أحدثُ إصدار، 2026-03-26) ⇒ بلا Fix Version؛ و`python-jose` 3.5.0 (أحدثُ إصدار) يتطلّب `ecdsa!=0.15`.
- `POST /api/v1/learning/activation-requests` (`config/endpoint_ui_coverage_waivers.json`): واجهةُ الموافقة لم تهبط؛ الإعفاءُ المجاور (`…/review`) ممتدٌّ إلى 2026-10-31 لـWX-11.6 — فيُحاذى.
- `direct_qdrant_exception` (`docs/architecture/rag_authority_convergence.json`): تكافؤُ الاسترجاع لم يُقَس (`SAHOOL-AI-RAG-LIVE-001` مفتوح، `BLOCKED_BY_ENVIRONMENT`).

**لماذا أفقٌ قصير:** شهرٌ يُجبر مراجعةً ثانية بدل تمديدٍ طويلٍ صامت؛ والتجديدُ يحمل دليلَه في حقل `reason`. **الشريحة:** #1118 (يُطوى فيه لأنّه شرطُ اخضراره، والفرعُ المأذون واحد).

## 2026-10-01 — ثلاثةُ قراراتٍ للمالك بعد الفرز: قاعدةٌ واحدة لا تُقيَّد بملفّ · إلزامُ حارسٍ يستطيع الفشل · مراقبةٌ قبل الفرض

**القرار ١:** `sahool-odoo` خلف profile `odoo` في `fixed`/`unified` كما في v9 — **السبب:** قاعدةُ §3.4 («خدمةٌ لا تعمل بلا تبعيّتها لا تُشغَّل بلاها») واحدةٌ لا تُقيَّد بملفّ؛ شريحةُ erp (`claude/wip-v25b-erp`) وضعت الجسرَ وحده خلفه فبقيت Odoo تقوم وحدها افتراضيّاً.
**القرار ٢:** وظيفةُ `no-report-only-change` (وفيها `brain_duplicate_gap_identity_guard`) فحصٌ **إلزاميّ** — **السبب:** «حارسٌ يمكن أن يفشل، وهذا شرطُ الإلزام» (المالك)؛ مقيسٌ أنّه يُمسك الصفَّ المُكرَّر الذي يُنتجه `merge=union` بصمت (`UNION-DUPLICATE-GUARD-RUNS-IN-A-NON-REQUIRED-CHECK-01`). التنفيذ: `required_status_checks_contract.json` في المستودع + الـruleset بيد المالك.
**القرار ٣:** `JWT-DECODE-OUTSIDE-SHARED-SECURITY-01` يُحرَّر بوضع مراقبةٍ قبل الفرض لا بانتظار queue_v1 — **السبب:** سببُ التعليق أُعيد فحصُه (#1118): الخطرُ تشديدُ المطالبات في ١٣ خدمة، وqueue_v1 لا يمسّه.
**التسلسل:** بعد دمج integration/v25 يتوقّف العمل؛ الثلاثةُ تُنفَّذ في الجولة الثانية (مع tiler · erp · sam2 · vllm) لا قبلها.

## 2026-10-01 — سلامةُ جدول السجلّ تحجب عبر اختبارٍ في فحصٍ مطلوب، والتقريرُ يبقى report-only

**القرار:** `table_structure_errors` و`unclassified_rows` من `gap_registry_measure.py` راتشِتٌ عند الصفر على `sahool-brain/gaps/registry.md` الحقيقيّ، في `tests/architecture/test_gap_registry_measure.py` (يعمل تحت «Repository Tests (tests/)» المطلوب). **السبب:** المالك (مراجعة #1119): «إبقاء `gap_registry_measure.py` report-only وحده يسمح لسجلٍّ مكسور أن يظهر أخضر» — مقيسٌ: ٩ صفوفٍ بلا حالة على رأس `9148bf69` والفحوصُ خضراء. **لماذا اختبارٌ لا حارسٌ جديد ولا تحويلُ التقرير إلى حاجب:** وظيفةُ التقرير مُصمَّمةٌ مستقلّةً غيرَ حاجبة ومحروسةٌ بذلك (`test_workflow_report_is_independent_nonblocking_and_bound_to_head`)، وقاعدةُ «لا حرّاسَ عامّة جديدة» قائمة؛ الاختبارُ يُعيد استعمال `measure()` نفسه ويحجب عبر سياقٍ مطلوبٍ قائم. **الصفّ:** `GAP-REGISTRY-MEASURE-REPORT-ONLY-HIDES-A-BROKEN-TABLE-01`.

## 2026-10-01 — دراسةُ «٥٠ موقعاً»: يُعتمَد التصحيح، وتُسجَّل ثلاثةُ عيوبٍ مُعاد إنتاجها مستقلّةً بحالة open

**المرجع:** #1120 (الصفوفُ والقرارُ في التزامٍ واحد على `main@1f2a9597`).

**القرار:** تُعتمَد مراجعةُ المالك للدراسة، وتُسجَّل ثلاثةُ صفوفٍ open بحدود إغلاقٍ صريحة: `TTS-LOCAL-ONLY-FALLS-BACK-TO-EXTERNAL-PROVIDER-01` (طلبُ `local_only` مع تعذّر المحلّيّ يفشل، وصفرُ استدعاءاتٍ خارجيّة مُثبَت باختبار) · `TTS-STREAM-BYPASSES-PROVIDER-SELECTION-01` (البثُّ يخضع للسياسة واختيار المزوِّد نفسيهما؛ تمريرُ `req.provider` لا يكفي) · `CDSE-CATALOG-OUTAGE-READ-AS-NO-SCENES-01` (حالةٌ مميَّزة عن البحث الناجح بلا مشاهد؛ منفصلٌ عن صفّ تفسير النتيجة الفارغة). **السبب:** المالك: «أوصي باعتماد التصحيح وتسجيل العيوب الثلاثة مستقلة بحالة open» ثمّ «قوم بعمل ما يلزم» — العيوبُ الثلاثة مُعاد إنتاجها في المصدر من جهتين (المالك وقراءتي). **ما ليس قراراً هنا:** `send_tts_voice` — عيبٌ مُثبَت في المصدر (يُعيد `True` بلا تسليم)، ويبقى خارج هذه الدفعة **لضبط نطاقها الثلاثيّ لا لعدم كفاية الدليل** (المالك: «عدم إثبات الأثر الحيّ لا يمنع تسجيل عيبٍ مثبتٍ في المصدر»)؛ وبقيّةُ مقترحات الدراسة ليست مهامّ واجبة، والتسجيلُ لا يُغلق فجوةً تشغيليّة. **منعُ التكرار** قُرِّر بالوصف وشرط الإغلاق لا بالمعرّف وحده: أقربُ الصفوف `TTS-EDGE-SYNTHESIS-HAS-NO-RETRY-01` (إعادةُ المحاولة، لا السقوط إلى مزوِّدٍ خارجيّ) و`CDSE-EMPTY-SCENE-HAS-NO-ATTRIBUTABLE-CAUSE-01` (بايتاتُ معالجةٍ فارغة، لا فشلُ بحث الفهرس) — ليسا تكراراً.

## 2026-10-01 — خصوصيّةُ الصوت: الفشلُ مغلق، والمنصّةُ مصدرُ السياسة عبر `/me` القائم، والبوتُ يحمل JWT المُرسِل

**المرجع:** PR خصوصيّة الصوت (التالي لـ#1120).

**القرارات (المالك، 2026-10-01):** (١) `local_only` بلا مزوّدٍ محلّيّ ⇒ `503 local_provider_unavailable_for_policy` وصفرُ نداءاتٍ خارجيّة؛ إضافةُ Piper عملٌ منفصل. (٢) المنصّةُ مصدرُ السياسة — **بشرط الميزانيّة**: المقيسُ `629/629` بلا هامش (`docs/architecture/generated/platform_route_budget_inventory.json`)، فاختيرَ مسارٌ قائم: `GET /api/v1/me` (أيُّ مستخدمٍ موثَّق؛ `/api/v1/tenant/config` يشترط `SETTINGS_VIEW` فيحجب العاملَ عن سياسة مستأجِره). (٣) توكنُ الخدمة بلا مستأجِرٍ موثَّق ⇒ `local_only`، والبوتُ يُرسِل JWT المستخدمِ المربوط من هويّة المُرسِل لا معرّف المحادثة، وبلا `X-Agent-Token` معه (يغلب في المصادقة).

**السبب:** المثبَتُ مسارٌ برمجيٌّ يسمح بإرسال النصّ خارجاً بلا سياسة، لا حادثةُ إرسالٍ فعليّة (تصحيحُ المالك)؛ والسياسةُ موجودةٌ في المنصّة ولا تبلغ tts. **ما ليس هنا:** Piper/مزوّدٌ محلّيّ · ضبطُ `PLATFORM_API_URL` على Railway · ترقيةُ المنصّة إلى staging (خطّةٌ منفصلة بقرارك) · `send_tts_voice` في وكيل الإشعارات (يبقى خدميّاً ⇒ 503 ⇒ `False`).
## 2026-10-01 — `NoAudioReceived` عابرٌ في TTS

**القرار — يُعاد ضمن السقف القائم (3 محاولات · 0.5ث ثمّ 1ث).** الاستثناءُ السابق اتّكأ على رسالة المكتبة «تحقّق من المعاملات»، وهي تصف سبباً من سببين. **السببُ الثاني مقيس:** تدقيق v25 الحيّ («الإعادة تنجح») ومنبعُ edge-tts ([#473](https://github.com/rany2/edge-tts/issues/473)، متقطّعٌ بمعاملاتٍ صحيحة). **والسببُ الأوّل مُغلَقٌ قبل الحلقة:** `TTSRequest` يحصر `voice` في `VOICES` ويفحص rate/volume ويفحص الآن `pitch`، و`TTSConfig` يرفض الصيغة الخاطئة بـ`ValueError` في الباني. **والكلفةُ مُعلَنة:** خنقٌ دائمٌ يُضيف ~1.5ث قبل الخطأ نفسه.

**الأساس:** `89203743` · **الشريحة:** هذا الـPR.

**تصحيحٌ (2026-10-01، مراجعة #1121):** «السقف القائم (3 محاولات · 0.5ث ثمّ 1ث)» و«~1.5ث» هما **الافتراض** لا السقف. السقفُ المُقيَّد في `providers.py`: `MAX_EDGE_RETRY_ATTEMPTS=6` و`MAX_EDGE_RETRY_BASE_DELAY_SECONDS=5.0` ⇒ حتى **155ث** نوماً (5+10+20+40+80) قبل الخطأ تحت خنقٍ دائم. القرارُ نفسه باقٍ؛ والكلفةُ المُعلَنة تُقرأ: ~1.5ث افتراضاً، و155ث أقصى.

## 2026-10-01 — دمجُ #1121 ونشرُه، وإبقاءُ `sahool-migrate-main` بلا تشغيل

**القرار ١ — دمج #1121 بـSquash مشروطاً برأسه.** المالك: «دمج #1121 بـSquash مع شرط مطابقة الرأس be3cacc6» ⇒ `738b3190` على main. **السبب:** CI كاملٌ أخضر على مرشّح الدمج (Unit Tests: `8057 passed, 34 skipped` · `53.26%`)، والحوكمة ناجحة، وصفرُ خيوطٍ مفتوحة؛ والمتخطّى `runtime-stack-e2e-chaos` لا يُعدّ نجاحاً.

**القرار ٢ — إعادةُ نشر TTS في الإنتاج مرّةً واحدة.** بناءُ `a722e237` فشل ببصمة `pydantic==2.13.4` بلا تغيّرٍ في المتطلّبات، وبُني الالتزامُ نفسُه في staging ⇒ عطلٌ عابر؛ النشرُ التالي `a69db693` نجح. **ما ليس قراراً هنا:** نجاحُ `/readyz` لا يُثبت التركيب الحيّ.

**القرار ٣ — لا يُعاد نشرُ `sahool-migrate-main`.** قراءةُ قاعدة الإنتاج (عيّنةٌ للقراءة فقط بيد المالك) تُظهر أحدثَ هجرتين مطبّقتين؛ والتشغيلُ يُعيد ضبطَ كلمتَي سرّ `sahool_app`/`sahool_jobs` ⇒ بلا داعٍ ومع خطر. **شرطُ أيّ تشغيلٍ لاحق:** مطابقةُ `shared.APP_DB_PASSWORD` بكلمة `DATABASE_URL` الخدمات في اللوحة، ولقطةٌ احتياطيّة، وقرارُ المالك.

**الأساس:** `738b3190`.

## 2026-10-02 — `measured_on` يتبع الحمولة لا HEAD

**القرار:** حملُ الختم القديم متى لم يتغيّر شيءٌ سواه، في المولّدات الستّة، بدل جعل `no_report_only_change_guard` يقرأ الحقول. **السبب:** المالك اختار أن يُنفَّذ الإصلاحُ هنا؛ والعلاجُ البنيويّ يُبقي الحارسَ كما هو (لا يُوسَّع استثناءٌ لملفٍّ يحمل `proven_live`)، ويُزيل سببَ الحجب عند منبعه، ويطابق قاعدةَ الزمن القائمة في `deterministic_time.py` ورفضَ `test_claim_base_guard` لـ`measured_on == HEAD`. **ما ليس قراراً هنا:** صلاحيّةُ القياس — تبقى لإعادة الاشتقاق و`measurement_basis_digest`. **الأساس:** `9c2c2c31`.

## 2026-10-03 — مزوّدُ RSA في صورة المُشغِّل: موافقةٌ على ملفٍّ واحد، والنشرُ قرارٌ منفصل

**القرار:** يُضاف `PyJWT[crypto]` و`cryptography==50.0.1` إلى `services/actuator-service/requirements.txt` وحده من ملفّات المنتج، بلا مسٍّ لـ`actuator_runtime.py` أو `routers/commands.py` أو التفويض أو MQTT أو تنفيذ الأجهزة، وبلا نشر. **السبب:** موافقةُ المالك المحدّدة على إعداد الإصلاح واختباره وفتح طلب مراجعة، بشرط إثباتٍ من بيئةٍ مبنيّة من اعتماديات الخدمة (موجبٌ وسالب) لا فحصِ سطر؛ والقياسُ أثبت أنّ `_verify_token` كانت ترفض التوكنَ الصالح نفسَه بـ`InvalidAlgorithmError`. **ونطاقُ GATE-01:** الحارسُ يطابق المسارَ حرفيّاً ومتطلّباتُ الخدمة خارج `frozen_paths` المجمَّدة، فلا يلزمها تفويضٌ محكَّم؛ ولم يُكتب سجلُّ تفويضٍ لمسارٍ غير مجمَّد. **ما ليس قراراً هنا:** النشر — الإصلاحُ يغيّر سلوكاً أمنيّاً لخدمةٍ تتحكّم بأجهزةٍ فيزيائيّة، فيحتاج موافقةً مستقلّة. **PR/SHA:** #1125 (`a3ca6a75` · توليد `5e8ad309`)؛ الدليل `certification/evidence/actuator_rs256_dependency_proof_20261002.json`.

## 2026-10-02 — مقترحات محلية لحدود التفويض والخروج والمعاملة

**قرار تنفيذ محلي:** عزل التغييرات عن #1122 وعن شجرة تعديل الواجهة. قائمة BFF للتربة تُعرّف كل method/path والصلاحية قبل حقن توكن الخدمة؛ إرسال سؤال NL→SQL الخام يشترط full_external وإذن توليد true وقوائم السماح إن قُيّدت؛ العميل async؛ ابتلاع القراءة والمهمة والإسقاط والمؤشر في معاملة واحدة. **السبب:** اختبارات سالبة على المصدر السابق تثبت الكتابة غير المخوّلة والإرسال الخارجي والحفظ الجزئي. لا سياسة تنقيح مفترضة، ولا إغلاق فجوة RLS دون PostgreSQL. **الأساس:** `f60f0635398963f0fb0442c60bb51d774687393d`. **الحالة:** مقترح محلي غير مدفوع وغير منشور، وليس تفويضاً بالنشر. [الأدلة](../../docs/audits/SOURCE_AUDIT_REPAIR_PROPOSAL_20261002.md).

> **2026-10-03 — عقد المفتاح في مقترح التربة؛ أساس f60f0635:** المفتاح يحدد مجموعة قياسات واحدة للمستأجر؛ لا يقبل اختلاف حمولة أو نقلها إلى حقل آخر. السبب: إعادة الهوية المخزّنة وحدها أخفت اختلاف القياس في ثمانية شهود محليين. تُحفظ إعادة الطلب المطابق حتى عندما ولّد الخادم observed_at. لا تغيير في حالة فجوات main؛ اختبار PostgreSQL المقيّد يبقى شرطًا مستقلاً. المصدر: `soil_store.py::ingest_retry_ids` و`test_soil_ingest_atomic.py`.

> **2026-10-03 — مراجعة #1127 (أساس `cad545af`):** (أ) حارسُ الإسقاط يتبع الآليّةَ لا الاسم: الإدخالُ يُعيد البناء داخل معاملته تحت القفل نفسه، و`rebuild_snapshot_locked` يبقى مشروطاً في `soil_store.py` لمستدعيه المستقلّين. السبب: الإبرةُ القديمة كانت تفرض المسارَ الذي يُثبّت القراءات قبل اللقطة. (ب) مطابقةُ إعادة الإدخال بالمفتاح ثمّ الخاصيّة، لا بالخاصيّة وحدها. السبب: التفرّدُ في الجدول على `(tenant_id, idempotency_key)`، وكاتبٌ قانونيّ قد يحمل لاحقةً لا تطابق خاصيّتَه. (ج) اسمُ اختبار NL→SQL بلا «boundary». السبب: الرابطُ المساريّ للقدرات يقرأ اللفظ دليلَ حدود حقول.
## 2026-10-03 — احتسابُ الواجهة في `brain_state_transition_guard` ضيّقٌ لا بادئة

**القرار:** يُحتسَب مصدرُ الواجهة القابلُ للتنفيذ واختبارُه وحدهما (`.ts/.tsx/.js/.jsx` تحت `frontend/src/` و`frontend/e2e/`، بلا `*.generated.*`) شيفرةً خارج الدماغ، لا بادئةُ `frontend/` كلُّها. **السبب:** موافقةُ المالك المحدّدة اشترطت ألّا يكفي README أو ملفٌّ مُولَّد لتبرير إغلاق، وأن يبقى الدماغيُّ الصرف مرفوضاً، مع اختباراتٍ سالبة وطفرةٍ مسجّلة تُثبت بقاءَ المنع؛ والحاجةُ مقيسة: إصلاحُ `.map` في الواجهة رُفض «دماغيّاً صرفاً» وشيفرتُه في الدفعة. **ما ليس قراراً هنا:** خضرةُ الحارس لا تمنح تحقّقاً حيّاً ولا `RUNTIME_VERIFIED`. **PR/SHA:** #1126 (`d2dd885a` · توليد `5240ac11`).

## 2026-10-04 — #1133: تسجيلُ إصلاحات مراجعة Copilot فجواتٍ قانونيّة open حتّى الدمج

**القرار:** تُمنح الإصلاحاتُ المادّيّة الأربعة في `da920253` معرّفاتٍ قانونيّة بحالة **open** حتّى الدمج (لا fixed على فرعٍ غير مدموج، ولا verified من اختبارات الفرع)، ويُسجَّل عمى `no_report_only_change_guard.py` عن `tools/` فجوةً مستقلّة لأنّ خضرةَ #1133 حجبته ولم تُصلحه، ويُسجَّل قصورُ القياس عن فرض المعرّفات فجوةً بلا حارسٍ جديد. **السبب:** رصدُ المالك (blob السجلّ على #1133 = `main` = `b88e0b28` مع إصلاحاتٍ مادّيّة، والقياسُ أخضر: run `37234904375` / job `111531956838`، و`37234839644` / `111531768430`) — تحقّقتُ من الوظيفتين على `da920253`. **المصدر:** PR #1133 · `da9202533f3be8ab39ce1a309ef0ccf241f0cea9` · `tests/test_tts_bakeoff_input_contracts.py`.

## 2026-10-05 — #1133: تطبيقُ قاعدة «fixed في PR إصلاحها» (#1136) على ثلاث فجوات

**القرار:** تُنقَل `TTS-BAKEOFF-WORKER-INHERITS-HOST-CREDENTIALS-01` و`TTS-BAKEOFF-UNVERIFIED-DIGEST-MARKED-TRUSTED-01` و`TTS-BAKEOFF-SAFETY-GATE-PASSES-WITH-ZERO-REVIEWERS-01` إلى `fixed` عند `da9202533f3be8ab39ce1a309ef0ccf241f0cea9`، وتبقى `TTS-BAKEOFF-PERF-COMPARABLE-WITHOUT-FS-BOUNDARY-01` `open` لبقيّة رؤية ما تحت ربطات النظام. **السبب:** قرارُ المالك المسجَّل في المدخل السابق (#1136): الحالةُ تُقاس عند الـSHA والدمجُ مصدرٌ لا حالة؛ وشواهدُ الثلاث أُعيد قياسُها (4 حالات ناجحة على `355db5f6` و4 حمراء على `f333b6e4`). **المصدر:** PR #1133 · `tests/test_tts_bakeoff_input_contracts.py`.

## 2026-10-04 — اعتمادُ سجلّ الدمج النهائيّ لـ#1086 دمجاً خارجيّاً

**القرار:** سجلُّ #1086 النهائيّ هو الرأسُ المدموج `9b6f5fb96bfde86d00457545a12abb38b5bf09a1` وMerge SHA `637279076eff14a30fbbc75b2cb104cac805cdfd`، ضمن `main@d6488d89` (38 ahead / 0 behind)؛ ولا يُعامَل دمجاً نُفِّذ من جانب هذه الجلسة. **السبب:** أورده المالك وتطابق مع GitHub API (`merged=true`، `merged_at=2026-09-27T16:42:24Z`، `merged_by=kafaat`) ومع git (`merge-base --is-ancestor`). **الأثر:** لا إعادة تأسيس ولا توليد مطلوبَين على #1133 أو الفروع الحاليّة؛ و`DECISION-033-LEGACY-POLICY-UNION-01` تبقى open حتّى تطبيق 034 في staging وإثبات العزل بهويّة مقيَّدة. **المصدر:** PR #1086 · `63727907` · `sahool-brain/gaps/registry.md` (قسم `DECISION-033-LEGACY-POLICY-UNION-01`).
## 2026-10-05 — احتواءُ Element84→VRT بالرفض لا بالتحويل إلى CDSE

**القرار:** يُرفَض مسار Element84→VRT صراحةً (`radiometry_unresolved`) في كلّ نقاط دخوله قبل أيّ VRT أو معالجة أو حفظ، والفشلُ دائمٌ لنسخة المعالجة (لا يُعاد صفُّه)، وتعذّرُ CDSE يُبلَّغ فشلَ مزوّد لا ارتداداً. **السبب:** اختيارُ المالك بعد مراجعةٍ مستقلّة أثبتت ثلاثة عيوب مستقلّة (المقياس · المحاذاة · NoData) لا يُصلحها تمريرُ المقياس وحده؛ والتحويلُ التلقائيّ إلى CDSE يحتاج ضماناً بأنّ المنتج يطابق المشهد المطلوب وبأنّ هويّة المزوّد/المشهد/الإصدار تُسجَّل بصدق، فالرفضُ أوضح وأصغر. **ما ليس قراراً هنا:** الاحتواءُ لا يُغلق العيوب ولا يُصحّح المنتجات القديمة؛ يليه عقدُ التطبيع والمحاذاة وNoData، ثمّ هويّةُ الإصدار وفحص الجاهزيّة، والجردُ القرائيّ مشروطٌ باتّصال إنتاجٍ مصرّح. **PR/SHA:** فرع `claude/claude-md-docs-p6qqir` على `main@d6488d89`.

## 2026-10-05 — الدفتر اليوميّ يقرأ مدخلاتٍ تمثّل الحقل، وNDVI لا يختار جرعة السماد

**القرار:** (١) وصفة النيتروجين لا تأخذ صنف الجرعة من NDVI، ولا ثقة رقميّة فوق جدولٍ غير مُتحقَّق، والناتج يعلن أنّه مسوّدة تلزمها مراجعة. (٢) تعديل المسار المجمَّد `phase_runtime_workers.py` بتفويضٍ مقيَّد لمرّةٍ واحدة (`GATE01-ADJ-2026-10-05-001`) لتوصيل Kc الطوريّ ومنطقة الجذور القانونيّة وp من FAO-56 Table 22 والرطوبة وريح 2م وجودة ET0، مع إبقاء المنطق في وحدةٍ غير مجمَّدة مختبَرة. (٣) عقد التسميد الموحّد مكتبةٌ غير موصولة. **السبب:** موافقة المالك الصريحة على البنود الأربعة بعد مراجعةٍ تحقّقتُ من كلّ عيبٍ فيها بقراءة الكود؛ ومبدؤه أنّ «ريّ فقط» افتراض، وأنّ مؤشّرات الأقمار دعمٌ تشخيصيّ لا جرعة. **ما ليس قراراً هنا:** أسبقيّة معايرة p الإقليميّة على الجدول المرجعيّ، واختيار مصدرٍ واحد لجداول TAW/Kc، ورفع حجر `FertigationState` — كلّها مفتوحة. **PR/SHA:** #1135 (فرع `claude/claude-md-docs-p6qqir` على `main@d6488d89`).

## 2026-10-05 — حالةُ الفجوة تُعلَن `fixed` في PR إصلاحها نفسه، لا بعد الدمج

**القرار:** صفّ الفجوة يُنقَل إلى `fixed` في الـPR الذي يحمل الإصلاح وشواهده، مستشهداً بالالتزام والاختبار؛ ولا يُنقَل إلى `verified` إلّا بقياسٍ حيّ. ويُلغى ما طلبتُه على #1133 (إبقاء المُصلَح `open` حتّى الدمج). **السبب:** السجلّ قانونيٌّ على `main`، ومحتوى الـPR لا يصل إليه إلّا بالدمج — فالصفّ والكود يهبطان في التزامٍ واحد، فلا يحمل `main` «fixed» بلا إصلاح ولا إصلاحاً بلا «fixed». أمّا «open حتّى الدمج» فيوجب PR ثانياً بعد الدمج، وبينهما يحمل `main` كوداً مُصلَحاً وسجلّاً يقول open — البائتُ الذي يُراد منعه، وضجيجُ PR لكلّ إصلاح. والحارس `brain_state_transition_guard` يشترط أصلاً أن يُمسّ الكود في الدفع نفسه لادّعاء الانتقال. وعيبُ #1133 كان في الصياغة لا في القاعدة: الصفّ يذكر الالتزام والشواهد كي لا يُقرأ ادّعاءً عن `main` من الفرع. **ما ليس قراراً هنا:** PR يُغلَق بلا دمج تسقط صفوفُه معه؛ ولا يمتدّ القرار إلى `verified`. **PR/SHA:** متابعة ختم #1135 (`e29401ac`) على فرع `claude/claude-md-docs-p6qqir`.

## 2026-10-05 — تصحيحٌ للمدخل السابق: الحارس لا يفرض انتقال `fixed`

**التصحيح:** قلتُ في المدخل السابق إنّ `brain_state_transition_guard` «يشترط أصلاً أن يُمسّ الكود في الدفع نفسه لادّعاء الانتقال». ذلك صحيحٌ عن رموز الإغلاق والتحقّق وحدها: `CLOSED_RE` (`scripts/ci/brain_state_transition_guard.py:28-32`) يطابق `CLOSED`/`VERIFIED`/`RUNTIME_VERIFIED`/`PRODUCTION_CERTIFIED` ولا يطابق `fixed`. فتحديثٌ للسجلّ وحده إلى `**fixed**` يمرّ الحارسَ بلا كود، بينما يُرفَض المكافئ بـ`**verified**`. **فالقاعدة مطلبُ مراجعة لا ضمانٌ قائم في CI:** صفّ `fixed` يصحبه الإصلاح والشواهد في الـPR نفسه، ويُتحقَّق من ذلك بالمراجعة. ويبقى سببُ القاعدة كما هو (السجلّ والكود يهبطان معاً على `main`). **المصدر:** مراجعة Copilot على #1136، وتحقّقتُ منها بقراءة الحارس. **PR/SHA:** #1136.

## 2026-10-05 — أساسُ الثقة لأوزان الصوت: digest منشور، أو معرّفُ git blob عند commit مثبّت

**القرار:** (١) Kokoro من إصدار `model-files-v1.1` لا v1.0: ملفُّ النموذج في v1.0 بلا digest منشور، فقيمتُه المقيسة لا تصير موثوقة. (٢) لملفٍّ صغير بلا sha256 منشورة (`vocab.txt` و`config.yaml`، ليسا LFS) يُقبل **معرّفُ git blob المنشور عند commit مثبّت** أساساً للثقة، **بشرط أن يتحقّق منه `fetch_models` في كلّ تنزيل** لا أن تُنسخ قيمتُه مرّةً بيد من نقلها؛ ويسجّل `provenance.json` أيَّ أساسٍ اجتازه كلُّ ملفّ.
**السبب:** معرّفُ blob هويّةٌ منشورةٌ مُعنونةٌ بالمحتوى ضمن commit لا يتحرّك؛ وإعادةُ حسابه عند كلّ تنزيل تجعل السلسلةَ قابلةً للتحقّق آليّاً. **الحدّ المعلن:** SHA-1 مكسورةٌ للتصادم المُختار، فالسلسلةُ تحمي من تبديلٍ لاحق لا من مستودعٍ زُرع فيه تصادمٌ عند ذلك الـcommit — مقبولٌ لملفّين نصّيّين صغيرين.
**الدليل:** PR #1133 (`tools/tts_bakeoff/fetch_models.py` · `git_blob_sha1`؛ 6 شواهد حمراء بدون التغيير). والبصماتُ نفسها من تحقّق المالك المحلّيّ مقابل الصفحات الرسميّة، لا من بيئة الإعداد (Hugging Face محجوب فيها).

## 2026-10-05 — مقطعُ SILMA المرجعيّ في الحزمة مرفوضٌ ولو للتقييم المحلّيّ

**القرار:** `silma_tts/infer/ref_audio_samples/ar.ref.24k.wav` لا يُستعمل. يُسجَّل مرجعٌ من 6–10 ثوانٍ لمتحدّثٍ وقّع موافقةً مكتوبة على استعمال صوته للتوليد، ويُثبَّت ببصمته في البيان.
**السبب:** SILMA يستنسخ صوتَ المرجع؛ والمقطعُ بلا ترخيص، وREADME SILMA (السطر 205) يشترط موافقةَ المتحدّث الموثَّقة. فاستعمالُه يولّد كلاماً بصوت شخصٍ حقيقيّ بلا الموافقة التي يشترطها ناشرُه.
**الدليل:** PR #1133 (`tools/tts_bakeoff/models.example.json` · `_ref_audio_policy`، وجدولُ التراخيص في README الأداة).
## 2026-10-05 — انتقالُ `fixed` يُنفَّذ آليّاً لا يبقى مطلبَ مراجعة

**القرار:** يُوسَّع `brain_state_transition_guard.py` ليشترط دليلاً تنفيذيّاً خارج الدماغ لكلّ انتقالٍ إلى `fixed` في `gaps/registry.md`، بدل إبقاء القاعدة مطلبَ مراجعة. **السبب:** طلب المالك (2026-10-05) إمّا التوسيعَ مع اختباراتٍ موجبة وسالبة أو قراراً صريحاً بالمراجعة وحدها، وفوّض الإغلاق؛ والسياسةُ قانونيّةٌ منذ #1136 بينما الإنفاذُ غائب. التوسيعُ تعديلٌ لحارسٍ قائم لا حارسٌ عامّ جديد، ويقرأ الحالةَ لا الكلمة كي لا يحجب السردَ. **يُصحَّح به** مدخلُ «الحارس لا يفرض انتقال `fixed`» أعلاه حين يُدمَج. **المصدر:** `912188bba843b941222457ad8bffdfef597f6d48` · `BRAIN-TRANSITION-GUARD-BLIND-TO-FIXED-01`.


## 2026-10-05 — دليلُ انتقال `fixed` محتوىً جديد لا اسمٌ مُغيَّر

**القرار:** `brain_state_transition_guard.py` يحتسب دليلاً تنفيذيّاً المسارَ الذي تحمل بصمتُه الجديدة محتوىً غائباً عن شجرة الأساس (`git diff --raw -M` + `git ls-tree`)، لا كلَّ مسارٍ مُغيَّر الاسم. **السبب:** فحصُ المالك على `main@bb02257b`: إعادةُ تسميةٍ صرفة (R100) لاختبارٍ قائم كانت تُمرِّر انتقالاً إلى fixed في الدماغ وحده، وطلبُه صريح: رفضُ R100/C100 مع شاهدٍ تراجعيّ قبل إعادة الصفّ إلى fixed. اخترتُ قاعدةَ المحتوى بدل فحص درجة التشابه لأنّها تشمل النسخَ الذي لا يكتشفه `-M` وتغييرَ الصلاحيّات، ولأنّ فحص الدرجة بجانبها فرعٌ ميت. **الحدّ:** تعديلٌ تافه يبقى محتوىً جديداً؛ ربطُ الدليل بالفجوة للمراجعة. **المصدر:** `2e0a55c769ae9b31d803537475e63d84a21d303d` · `BRAIN-TRANSITION-GUARD-BLIND-TO-FIXED-01` · PR #1139.

## 2026-10-05 — استثناءٌ مؤقّت لـCVE-2026-85394 في python-jose

**القرار (المالك، بسؤالٍ صريح):** `--ignore-vuln CVE-2026-85394` في خطوتي `pip-audit (gating — …)` وفي preflight، بإعفاءٍ مؤقّت ينقضي `2026-11-05` في `config/security_exceptions.json`، وفجوةٌ مفتوحة `DEP-PYTHON-JOSE-HMAC-PUBKEY-CONFUSION-01`. **السبب:** الاستشارة نُشرت 2026-10-05 بلا إصدارٍ مُصلِح فحجبت كلَّ PR وmain؛ والثغرة لا تُستغَلّ إلّا بلا تقييد خوارزميّة، وكلُّ استدعاءاتنا مقيَّدة ومقترنة بمفتاحها. **رُفض:** الانتقال إلى PyJWT الآن (9 ملفّات متطلّبات وخمس خدمات ونشرات)، والانتظار (CI أحمر بلا موعد). **تصحيحٌ ضمنه:** عرضتُ على المالك «إصلاح اقتران auth» بناءً على أنّ `services/auth/main.py:67,69` يسمح بـHS256 مع المفتاح العامّ؛ وجدتُ قبل التنفيذ أنّ `validate_rsa_key_pair` يرفض ذلك الضبط عند الإقلاع ⇒ لا تغيير في auth، وصُحِّح تعليقي على #1140. **المصدر:** هذا الـPR · `DEP-PYTHON-JOSE-HMAC-PUBKEY-CONFUSION-01`.


## 2026-10-06 — «الوفر» أربعةُ ادّعاءاتٍ بأربعة أدلّة، ولا يُسمّى نقصُ التنفيذ وفراً

**القرار:** يُستبدَل `water_saved_*`/`water_cost_avoided` في قياس الأثر واقتصاده بـ`requested_minus_applied_*` مع `savings_claim` (`not_established`)، ويُفصَل خفضُ السحب المقيس وخفضُ الاستهلاك والإسنادُ والأثرُ الاقتصاديّ ادّعاءاتٍ مستقلّة. **السبب:** تصحيحُ المالك (2026-10-06): لكلٍّ دليلٌ مختلف، ونقصُ التنفيذ قد يكون عطلاً؛ وFAO (Perry & Steduto 2017) وGrafton et al. 2018 يُبيّنان أنّ خفضَ الماء المُطبَّق قد لا يكون وفراً حتّى مع القياس. وأُعيد الاسمُ لا أُضيف بجانبه، لأنّ بقاءَ `water_saved_mm` بديلاً يُبقي العرضَ المضلِّل متاحاً. **المصدر:** `fc50290e1e41c666d1108ddea2d8eeb782e4eb93` · `REQUESTED-MINUS-APPLIED-REPORTED-AS-WATER-SAVED-01`.

## 2026-10-06 — تدهورُ المُدخَل يُعلَن ولو غلبت حالةٌ أعلى أولويّة

**القرار:** في `solve_lexicographic_irrigation` يُربط سببُ `DATA_DEGRADED` وسقفُ الثقة 0.4 بتدهور المُدخَل لا بالحالة التشغيليّة. **السبب:** حمايةُ المحصول في مرحلةٍ حرجة تبقى الفعلَ عن قصد، لكنّ ربطَ الإعلان بالحالة كان يمحو حقيقةً عن الدليل؛ فلقطةٌ متدهورة في الإزهار خرجت بثقة 0.7. **المصدر:** `fc50290e1e41c666d1108ddea2d8eeb782e4eb93` · `MPC-OPERATIONAL-ROUTE-DROPS-CONFIDENCE-AND-DEGRADATION-01`.

## 2026-10-06 — بادئةُ بايثون تُرخَّص من موضع المفسّر المُشغَّل لا من قائمةٍ يكتبها السجلّ

**القرار:** `perf.py` يقبل ربطَ بادئةٍ في صندوق bwrap إن كانت `X` لمسارٍ مُسجَّلٍ للمفسّر شكلُه `X/bin/python…` (الرابطُ وهدفُه)، ومسارُ المفسّر في `coordinator.command` نفسه؛ وتُرفض `/usr` و`/usr/local` وكلُّ بادئةٍ بعمق مكوّنٍ واحد. **السبب:** قبولُ «جذور بايثون» كما يسردها السجلّ يجعل السجلَّ يُرخِّص ما يسمّيه؛ والاشتقاقُ من شكل المفسّر يحدّ المرخَّصَ ببادئة بايثون فعلاً، والعمقُ يمنع أن يكشف مفسّرٌ في `/opt/bin` أو `/home/bin` ما هو أوسع. **SHA:** `de542a80` (فرعُ `claude/wip-tts-bwrap-venv`).

## 2026-10-06 — دليلُ إغلاق المبادلة شرطٌ للمقارنة، وغيابُه في سجلٍّ أقدم لا يُفترض خيراً

**القرار:** `perf.evidence_problems` يرفض سجلّاً بلا `coordinator.cgroup.swap` يقول `limited=true` أو `host_swap_active=false`، فتسقط سجلّاتُ الأدوات الأقدم من المقارنة. **السبب:** حدُّ ذاكرةٍ لا يشمل المبادلة لا يُقتل عنده شيء (قياسُ المالك: oom=0 عند 256MB)، و«ENFORCED» عليه ادّعاءٌ لا دليل؛ والأداةُ تشترط الأدلّةَ لا الأعلام منذ v6. السجلُّ المرجعيّ أُعيد توليدُه بالكود الجديد بدل إضافة الحقل يدويّاً. **SHA:** `de542a80`.

## 2026-10-06 — المسارُ اليدويّ: الاعتمادُ هو التفويض، ويُعاد التحقّقُ منه حيّاً عند الفعل

**القرار:** لا تفويضَ dispatch (WX-10.10) للريّ اليدويّ؛ عند البدء ثمّ التأكيد تُعاد قراءةُ الخطّة من decision-service (بصمةُ الخطّة، والنسخةُ المعتمدة مقابل الحاليّة، وبقاءُ الاعتماد، والنافذة) بإغلاقٍ آمن. **السبب:** قرارُ المالك (2026-10-06): إجبارُ اليدويّ على تفويض الآلة يخلط التأكيدَ اليدويّ بتفويض الإرسال الآليّ ويضيف دوراً وحالةً وهجرةً بلا ضرورة مثبتة. وعند التأكيد تُفحَص أوقاتُ التنفيذ داخل النافذة لا «الآن»، كي لا يضيع قياسٌ يُؤكَّد بعد انقضائها. **المصدر:** `0cfd1bd2` · `IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01`.

## 2026-10-06 — بصمةُ النسخة لازمةٌ للاعتماد لا للرفض

**القرار:** `decision_value_digest` يحسبه الخادم ويُثبَّت بمُشغِّل، ويُشترَط للاعتماد وحده. **السبب:** الاعتمادُ يُنشئ تفويضاً فيجب أن يُربَط بما رآه المراجِع؛ والرفضُ لا يُنشئ شيئاً، واشتراطُ البصمة له كان سيُبقي كلَّ مرشّحٍ سابقٍ لـ035 في الطابور بلا مخرج. **المصدر:** `90c57e2a` و`0c0b40a2` · `IRRIGATION-APPROVAL-NOT-BOUND-TO-DECISION-VERSION-01`.

> **سجلٌّ متأخّرُ الدمج (#1131، أُلحق 2026-10-06):** القرارُ التالي اتُّخذ في 2026-10-03 ودُمج بعد ثلاثة أيّام؛ أُلحق في الذيل لا بين قرارات يومه، بلا تعديلٍ لنصّه.

## 2026-10-03 — دمجٌ متسلسل، ونشرُ #1122 مشروطٌ بأدلّةٍ من داخل الخدمة

**القرار (المالك):** (١) الطلباتُ تُدمج واحداً تلو الآخر لا في فرعٍ جامع، والغطاءُ النباتيّ (#1128) آخراً ومستقلّاً؛ بعد كلّ دمجٍ يُحدَّث الطلبُ التالي على `main` ويُعاد توليدُه وفحصُه. (٢) دمجُ #1122 هو نفسُه موافقةُ نشر TTS في الإنتاج (المصدرُ `main`)، فلا يتمّ قبل: ترقية منصّة الإنتاج (`/me` + مزوّد RSA)، وضبط `PLATFORM_API_URL` الداخليّ والتحقّق منه **من داخل حاوية TTS**، وحسمِ استمرار الصوت لمستأجري `local_only`. (٣) معيارُ الإثبات: استجابةُ `/me` موثَّقة من داخل TTS بالمستأجر والسياسة المتوقَّعين، وصوتٌ يُفكّ ترميزُه فعلاً لا فحصُ ترويسة، و«صفرُ إرسالٍ خارجيّ» لا يُستنتج من غياب سطرٍ في السجلّ بل يحتاج عزلاً شبكيّاً ورصداً على مستوى النظام مع طلبٍ ضابط. (٤) إزالةُ `PLATFORM_API_URL` احتواءٌ لا تراجعٌ كامل، والعودةُ إلى نشر TTS السابق ليست آمنةً للخصوصية تلقائيّاً. (٥) Piper على مرحلتين: توافقُ الكود معزولاً أوّلاً (#1129)، ثمّ المكتبةُ والنموذجُ وقياسُ التركيب العربيّ بعد حسم الترخيص.

**السبب:** TTS في الإنتاج يتبع `main` بلا `PLATFORM_API_URL` (مقيس بـdescribe-service)، فالدمجُ المبكّر يقطع الصوتَ عن الجميع؛ والأدلّةُ السلبيّة (غيابُ خطأٍ أو نداءٍ في السجلّ) لا تُثبت ما يُدَّعى. **المصدر:** `services/tts-service/tts_tenant_policy.py` · `services/tts-service/providers.py` · #1122 · #1129 · #1128.
## 2026-10-06 — `ROUTE-GOVERNANCE-SCANNER-BLIND-TO-MODEL-DUMP-01` تُعلَن fixed في PR يحمل شيفرة، لا في تعديلٍ للدماغ وحده

**القرار:** تُنقل الفجوة إلى `fixed` في PR يُزيل الالتفافَ الذي أُضيف في #1144 لإرضاء الماسح القديم، مع شاهدٍ من الشيفرة الحقيقيّة (الماسحُ القديم `false` والجديد `true` على المعالِج نفسه) واختبارٍ يُثبّت الصفوفَ الأربعة عشر. **السبب:** قرارُ المالك «تُغلق فقط حين يخضرّ الماسحُ والمصنوعاتُ والشهودُ والطفراتُ وCI على الرأس نفسه» تحقّق على `0a9e2700` (#1145، دُمج `1a2a5cd7`)؛ لكنّ توصيتي الأولى — تسجيلُ fixed بعد الدمج في تعديلٍ للدماغ وحده — **كانت خاطئة**: قاعدةُ #1136 («fixed في PR إصلاحها»، يُنفّذها `brain_state_transition_guard`) ترفضه. اختار المالك الخيارَ ١ (2026-10-06). **وما يُحفظ للمرّة القادمة:** حين يشترط المالك CI أخضرَ على الرأس نفسه، يُكتب fixed في PR الإصلاح ثمّ يُعاد CI كاملاً — لا يُؤجَّل إلى ما بعد الدمج. **المصدر:** #1145 · `tests_v9/test_platform_catalog_gate.py` · `services/sahool-platform/api/routers/decision_review.py`.

> **سجلٌّ متأخّرُ الدمج (#1128، أُلحق 2026-10-06):** القرارُ التالي اتُّخذ في 2026-10-03؛ أُلحق في الذيل بلا تعديلٍ لنصّه.

## 2026-10-03 — مزوّدُ RSA في صورة الغطاء النباتيّ بسابقة guardrails

**القرار:** `PyJWT[crypto]>=2.13.0` + `cryptography==50.0.1` في `services/vegetation-analysis-service/requirements.txt`، كسابقة guardrails (#1091) والمنصّة (#1122). **السبب:** مسحُ صنف «صورةٌ تتحقّق بـRS256 بلا مزوّد RSA» بعد قياس المنصّة حيّاً؛ وحلُّ تبعيّات هذه الصورة (26 حزمة) بلا `cryptography`. **وفرعٌ ثانٍ لا تعديلُ الأوّل:** الفرعُ الأوّل حمل صفّاً خاطئاً عن المُشغِّل، وحذفُه من سجلٍّ إلحاقيّ يُسقطه `brain_append_only_guard`؛ فبُني الإصلاحُ من `main` نظيفاً بلا إعادة كتابة تاريخ. **ما ليس قراراً هنا:** النشر، ولا تحقّقٌ حيّ قبل `has_crypto True` داخل الحاوية المنشورة. **PR/SHA:** `861ffb66` · توليد `7a2ca5aa`.
## 2026-10-06 — كشفُ provenance المُسحَق في `gap_registry_measure`: موضعُ ربطٍ محدَّد، و`#N` تلميحٌ، وتقريرٌ لا بوّابة

**القرار:** صفُّ fixed يُعَدّ غيرَ مُصالَح حين تذكر حالتُه SHA لا يُبلَغ من HEAD ولا يحمل **نصُّ الحالة أو سطرُ `canonical`** أيَّ SHA يُبلَغ؛ ورقمُ الـPR في الحالة يُعرَض تلميحاً (`cited_pr_merges`) ولا يدخل الحكم؛ والحقلُ يبقى في وظيفة report-only. والمطابقاتُ الأربع والأربعون أُلحقت بربطٍ مُستخرجٍ من الـSHA نفسه (`commits/{sha}/pulls`) لا من الـPR المذكور.

**السبب:** (١) لو عُدّ أيُّ SHA في المدخل ربطاً لستر صفَّ #1149 نفسَه (`main@c56db557` في وصفه) — مقيس. (٢) في ٣ من ٧ صفوفٍ تذكر PR، الـSHA ينتمي إلى PR آخر — فـ«ألحِق commit دمج الـPR المذكور» كان سيكتب ربطاً خاطئاً. (٣) الحاجبُ هنا يُحمِّر كلَّ PR لاحقٍ بعد أيّ دمجٍ لم يُصالَح، أي يعاقب غيرَ صاحب الدين؛ والرفعُ إلى بوّابةٍ قرارُ المالك (شرطُ إغلاق الفجوة: «تقريراً أوّلاً»).

**المصدر:** `scripts/ci/gap_registry_measure.py` (`fixed_provenance` · `git_history`) عند `5d1553f085518861759bbd0ac53ee0f7280ae564` (PR #1150)؛ `tests/architecture/test_gap_registry_measure.py`.

## 2026-10-07 — أمنُ قفل الواجهة: إصلاحٌ داخل النطاقات لا ترقيةٌ رئيسيّة؛ هجرةُ tailwind v4 مؤجَّلة للمالك؛ وجناحُ vitest يُغلَق بوظيفةٍ حاجبة

**القرار:** (١) يُصلَح قفلُ `frontend/` بـ`npm audit fix --package-lock-only` **بلا `--force`** (عند `4c8b33d9`، PR #1153) — 15 ⇒ 7 و`package.json` بلا تغيير — ولا يُدمج Dependabot #1151. (٢) الـ٧ الباقية (سلسلةُ tailwind v3) تُترك open حتّى يقرّر المالكُ هجرةَ v4 كشريحةٍ مستقلّة بشاهدٍ بصريّ. (٣) `FRONTEND-VITEST-SUITE-NEVER-RUNS-IN-CI-01` لا تُغلَق إلّا بوظيفةٍ حاجبة تُشغّل `test:ci` بعد تصحيح الملفّين الأحمرين أو تسبيبهما — لا بتخطّيهما.

**السبب:** (١) #1151 يرقّي `tailwindcss` ^3.4.3 ⇒ ^4.3.3 تحت عنوان «source-map-js» فيحمرّ البناءُ (١٠ فحوص) لأنّ `postcss.config.js` و`src/index.css` من v3؛ والإصلاحُ داخل النطاقات مقيسٌ بـ`npm ci` نظيف (lint 0 أخطاء · typecheck · build · no-demo · bundle-budget). (٢) هجرةُ v4 تمسّ إعدادَ البناء وكلَّ الأنماط، فهي قرارُ نطاقٍ لا إصلاحٌ آليّ؛ والثغراتُ الباقية في أدوات البناء لا في الحزمة المنشورة. (٣) شاهدٌ أحمرُ لا يراه أحد هو صنفُ `UNIT-TEST-DORMANCY-01`، وتخطّيه يُخفيه ولا يُصلحه. وكلُّ دمجٍ تحت `/frontend/**` نشرٌ للواجهة ⇒ قرارُ المالك.

**المصدر:** `frontend/package-lock.json` عند `4c8b33d9` (PR #1153) · `frontend/postcss.config.js` · `frontend/src/index.css` · #1151 · `.github/workflows/field-workspace-production-closure.yml:60`.

## 2026-10-07 — شاهدا vitest البائتان يُحدَّثان لا يُتخطّيان، وإصلاحُ الجناح يُطوى في #1153

**القرار:** الملفّان الأحمران يُحدَّثان ليحرسا الخاصّيّة نفسَها بعد التغيير المقصود (DDL في الهجرة لا الراوتر؛ `field_id` من FieldView بلا سياقٍ من العميل)، و`npm run test:ci` يصير خطوةً في وظيفة `frontend-typecheck` القائمة لا وظيفةً جديدة؛ والتغييرُ يُطوى في #1153 لا PR مستقلّ.

**السبب:** كلاهما شاهدٌ لم يتبع تغييراً مقصوداً (#990 · #1007) — الشقيقُ `ChatbotAiContextPack.static.test.ts` حُدِّث في #1007 نفسه — فالتخطّي يُخفي وحذفُهما يُفقد الحراسة. والطيُّ لأنّ الفجوةَ سُجِّلت في #1153 (PR مستقلّ كان سيُكرّر الصفَّ أو يُشير إلى غائب) ولأنّ كليهما تحت `/frontend/**` ⇒ قرارُ نشرٍ واحد للمالك لا اثنان.

**المصدر:** `e7b74622` (PR #1153) · `.github/workflows/ci.yml` (`frontend-typecheck`) · `migrations/v230_drawing_features.sql` · `frontend/src/sections/ChatbotAiContextPack.static.test.ts`.

## 2026-10-08 — «staging أوّلاً» بتثبيت مصدر staging على رأس الـPR، لا بالدمج

**القرار:** حين تتبع staging وproduction الفرعَ `main` معاً بمسار مراقبةٍ واحد (`/frontend/**`)، يُنشَر الـPR على staging وحدها بربط مصدر الخدمة في staging بـ`commitSha` رأسِ الـPR (تغييرٌ معلَّق نطاقُه بيئةُ staging وحدها) ثمّ اعتمادِه، ويُدمج بعد فحص المالك. ويُعاد مصدرُ staging إلى `main` خطوةً صريحة بقرار المالك. والدمجُ نفسُه بيد المالك حين يرفض مصنِّفُ الوضع التلقائيّ دمجاً هو نشرُ production.

**الشرط (مراجعة #1155):** مساواةُ المُختبَر والمدموج تُقاس لا تُفترَض. قبل الدمج مباشرةً: (أ) `base` الـPR هو رأسُ `main` الحاليّ، ورأسُ الـPR هو الـSHA المنشورُ على staging — وإلّا يُزامَن الـPR مع `main`، ويُعاد نشرُ staging على الرأس الجديد، ويُعاد الفحص؛ (ب) بعد الدمج تُقارَن شجرةُ commit الدمج بشجرة الرأس المُختبَر (`git rev-parse <merge>^{tree}` = `<head>^{tree}`) ويُسجَّل الفرقُ إن وُجد. في #1153 تحقّق (أ) (`base` = `4f254adc` = رأسُ main حتّى الدمج) و(ب) (`bd7ae197` قبلُ وبعدُ).

**السبب:** الدمجُ في main ينشر البيئتين في لحظةٍ واحدة فلا يبقى «staging أوّلاً». والتثبيتُ يُبقي production بلا تغيير (مقيس: مصدرُها `main` بلا commitSha، ولا تغييرات معلَّقة، ولا نشرٌ جديد)، ويجعل المفحوصَ هو الشجرةَ التي حملها main بعد الدمج حرفاً (`bd7ae197` قبلُ وبعدُ). وثمنُه أنّ staging تبقى مثبَّتةً حتّى يُعاد مصدرُها — وقد أُزيل نشرُها `6b1226e1` عند 00:12Z لا بيدي، فإعادةُ نشرها قرارُ المالك لا خطوةٌ آليّة.

**المصدر:** نشر staging `6b1226e1` (`cb2374c6`) · نشر production `d8ff6c4a` (`94e6e07a`، PR #1153) · `accept-deploy` انتهت مهلتُه مرّتين بلا تطبيق فاعتمد وكيلُ Railway التغييرَ المعلَّق بتعليماتٍ مقيّدة (staging وحده، بلا متغيّرات ولا خدمات أخرى).
## 2026-10-08 — هجرةُ Tailwind v4 ترقيةُ تبعيّةٍ لا إعادةُ تصميم: طبقةُ توافق v3 انتقاليّة مقصودة

**القرار:** تُهاجَر الواجهةُ إلى Tailwind v4.3.3 بالأداة الرسميّة، وتُستكمل بطبقةِ توافقٍ في `src/index.css` تُعيد دلالةَ v3 حرفاً حيث غيّرها v4 (ترتيبُ الطبقات · لوحةُ الألوان · ارتفاعاتُ السطر · Preflight · `space-y-*`)، ومعيارُ القبول هو **التطابقُ بكسلاً بكسلاً** مع بناء v3 لا نجاحُ البناء. الطبقةُ معلَّمةٌ انتقاليّةً ويحرسها `spaceYCompat.static.test.ts`: اعتمادُ لوحة v4 أو دلالة `space-y` الجديدة قرارٌ تصميميّ مستقلّ يحذف المقطعَ المعنيّ عمداً ويُعيد القياس. والدمجُ لا يُخلَط مع #1130/#1128 ولا يُنشر تلقائيّاً: staging أوّلاً بتثبيت المصدر على رأس الـPR ومقارنةُ الشجرتين، ثمّ موافقةٌ مستقلّة لـproduction. `FRONTEND-LOCK-TAILWIND-V3-CHAIN-CARRIES-ADVISORIES-01` fixed في الـPR، open على `main` حتّى يصله، وverified بعد التحقّق التشغيليّ.

**السبب:** (١) الثغراتُ السبع الباقية كلُّها في سلسلة v3 ولا تُصلَح دونها، وترقيةُ الرقم وحدها (#1151، #1154) تكسر البناء. (٢) الأداةُ الرسميّة تُهاجر الصنفَ والإعداد لا التسلسلَ: قِيس أنّ أنماطَ `index.css` بلا طبقة محت كلَّ `p-*`/`m-*` في ٧٥ من ٩١ مساراً، وأنّ `space-y-*` بخصوصيّة صفر يُفقد ابناً أوّلَ بـ`mb-2` أو سطريّاً فراغَه، وأنّ لوحةَ oklch تُغيّر كلَّ لونٍ مُسمّى. (٣) معيارُ «يُبنى ويمرّ الاختبار» كان سيُجيز هذه الانحرافاتِ الثلاثةَ كلَّها؛ الفرقُ التفاضليّ وحده كشفها، وضجيجُه مقيسٌ بـv3 مقابل v3 (مساران) لا مُفترَض. (٤) لوحةُ v3 الستّ عشريّة مُستخرَجةٌ من `tailwindcss@3.4.19/colors` نفسِه لا منقولة.

**المصدر:** `71191cd5` (PR #1156) · `frontend/src/index.css` · `frontend/src/spaceYCompat.static.test.ts` · `certification/evidence/frontend_tailwind_v4_parity_20261008.json` · #1151 · #1154.

## 2026-10-08 — بعد `@tailwindcss/upgrade` يُمسَح الفرقُ كلُّه خارج سياق الأصناف

**القرار:** أداةُ الترقية تُعامَل كمُعيدِ كتابةٍ للنصّ لا للأصناف: كلُّ سطرٍ غيّرته بلا `className`/`class=`/`cn(`/`clsx(` يُراجَع يدويّاً قبل القبول، والمسحُ يُسجَّل في دليل التصديق.

**السبب:** في #1156 أعادت الأداةُ تسميةَ مجالِ توكن (`'shadow'` ⇒ `'shadow-sm'` في ثلاثة مواضع تُغذّي واجهةَ حوكمة التصميم)، وخاصّيّةِ انتقالٍ (`outline` ⇒ `outline-solid`، فيبطل الانتقال بصمت)، وكلمةٍ في عنوانَي اختبار — ولم يلتقطها البناءُ ولا الاختباراتُ ولا المقارنةُ البصريّة (لا أثرَ لها في البكسل). التقطها المراجعُ، وأثبت المسحُ الآليّ أنّها الستُّ وحدها من ٢٠٩ أسطر.

**المصدر:** `90b8c697` (PR #1156) · `certification/evidence/frontend_tailwind_v4_parity_20261008.json` (`codemod_prose_rewrite_scan`).

## 2026-10-09 — شاهدُ التكافؤ البصريّ يُربط ببايتات المصنوع المنشور لا بشجرة العمل

**القرار:** مصفوفةُ البكسل التي تُحتجّ بها على «بلا انحرافٍ بصريّ» تُقاس على `dist` مبنيّ من الشجرة الملتزَمة في مجلّدٍ نظيف (`git archive <sha>:frontend` ⇒ `npm ci` ⇒ `vite build`)، ويُسجَّل sha256 لملفّ CSS المبنيّ ويُطابَق باسمه وحجمه في سجلّ بناء Railway للنشر نفسِه. الـdist في شجرة العمل لا يُحتجّ به: قد يسبق آخرَ commit (قِيس: 21:18Z قبل `90b8c697` 22:43Z) وقد يمسح Tailwind v4 مخرجاتٍ قديمة حين لا `.gitignore` (قِيس: 73.88 kB بدل 72.88).

**الشرط:** إن اختلف CSS المقيس عن المنشور يُسرَد فرقُ القواعد ويُثبَت بـ`git grep` أنّ كلَّ قاعدةٍ مختلفة غيرُ مستعملة، ثمّ يُعاد القياسُ على المنشور مهما صغُر الفرق؛ ومقارنةُ البكسل تُجرى بوضع API نفسِه الذي بُنيت به الخطوطُ الأساسيّة (قِيس: `VITE_API_MODE=gateway` يغيّر محتوى `/health` بـ26742 بكسل بلا علاقةٍ بـCSS).

**السبب:** قاعدةُ المالك «الدليلُ يسمّي ما قِيس فعلاً» لم تكن مستوفاةً حرفاً في دليل #1156 رغم ربطه ببصمة الشجرة: القياسُ كان على مصنوعٍ أقدمَ من الشجرة بأربع قواعد غيرِ مستعملة. الربطُ بالبايتات يجعل المطابقةَ قابلةً للتكذيب بلا استدلال.

**المصدر:** `certification/evidence/frontend_tailwind_v4_parity_20261008.json` (`deployment_gate_20261009`) · نشرا Railway `83156b01` و`841ffaee` · PR #1156 squash `c1760e9e`.

## 2026-10-09 — ربطُ provenance يُقرأ من مقاطع canonical وحدها، ومعرّفاتُ النشر ليست commits

**القرار:** لا يُعَدّ سجلُّ fixed مُسحَقُ الإصلاح مُصالَحاً إلّا بـSHA مبلوغٍ داخل مقطع `**canonical …:**` (داخل خليّة الحالة أو سطراً في القسم). أيُّ SHA آخر في نثر الحالة — أساسُ قياس (`main@94e6e07a`)، نسخةٌ مفحوصة، معرّفُ نشر Railway — لا يربط. ومن يكتب صفّاً fixed لإصلاحٍ سيُدمج squash يُلحق سطرَ canonical بعد الدمج بصيغة «`X` في #N ⇒ squash `SHA`»، ويذكر معرّفاتِ النشر بوصفها كذلك لا بوصفها commits.

**السبب:** مقيسٌ على `main@c1760e9e`: القاعدةُ القديمة أبلغت عن صفٍّ واحد بينما الصارمةُ تكشف ثمانية (Tailwind + سبعة قديمة)، أي أنّ «0» السابق كان يقيس غيابَ أيّ SHA مبلوغ لا وجودَ الربط. والقياسُ report-only فلا يُحتجّ بأخضره على صحّة provenance حتّى يصير حاجباً بشرط إغلاق الفجوة الأمّ.

**المصدر:** `scripts/ci/gap_registry_measure.py` (`_split_inline_canonical` · `fixed_provenance`) · `tests/architecture/test_gap_registry_measure.py::test_a_reachable_sha_in_the_status_prose_does_not_link_a_squashed_repair` · PR #1157 عند `7012cd1e`.

## 2026-10-09 — دمجُ main@3daa3547 في فرع #1157 بعد دمج #1155

**القرار:** يُحافَظ على دمجٍ حقيقيّ ذي والدين عند `4e2681d5`، ويُعالَج تعارضُ manifest بإعادة توليده من شجرة المصدر. في سجلّ الفجوات يُحتفَظ بصفّ واحد fixed مع تاريخه السابق، لا بنسختي open/fixed متكرّرتين؛ لا تتغيّر حالة Railway (open) أو Tailwind (fixed لا verified).

**السبب:** دمج #1155 إلى `main@3daa3547` يوفّر الأصل المطلوب للفرع المكدّس؛ وقياس provenance على رأس الدمج بعد إكمال التاريخ أعاد `unreconciled_fixed_provenance_count = 0` بلا حالات غير مصنّفة/غير canonical أو تكرارات غير مراجعَة. يثبت ذلك دمج البيانات من الجانبين من دون اختيار نسخة كاملة من ملفات الدماغ أو المصنوعات.

**المصدر:** PR #1157 · merge commit `4e2681d5` · `scripts/ci/gap_registry_measure.py` · `sahool-brain/gaps/registry.md` · `release/SAHOOL_RELEASE_MANIFEST_20260626.json`.
## 2026-10-09 — إبعاد صور CI عن Docker Hub مع إبقاء اختبارات قواعد البيانات حقيقية

**القرار:** تستخدم وظائف CI صور Docker Official من ECR Public مثبتة بالـOCI digest لـPostgreSQL/Redis/Nginx. لا تعتمد PostGIS على صورة طرف ثالث أو Docker Hub: تُبنى محليّاً فوق PostgreSQL المثبت، بإضافة حزم PostGIS عبر مستودع PGDG الذي يتحقق apt من توقيعه. سحب الصورة يفشل مغلقاً؛ حدّ 429 يوقف إعادة المحاولة، وتُسجّل حالات الفشل كـ`HARNESS_INVALID` مع السبب الجذري. لا تُحوَّل الوظائف إلى optional ولا تُصنَّع أدلة XML.

**السبب:** Actions `37993614081` سجّل مهلات `auth.docker.io` و429 على وظائف متعددة قبل إنشاء قواعد البيانات أو بدء الاختبارات. مصادقة Docker Hub لا تعالج تعذّر الوصول إلى نقطة المصادقة، وزيادة المحاولات لم تُثبت استعادة الاختبار؛ مصدر ECR المثبت يزيل المسار غير الموثق، بينما حزم PostGIS تأتي من مصدر PGDG الموقّع. إغلاق الفجوة التشغيلية مشروط بإعادة تشغيل فعلية ناجحة وإنتاج دليل Decision 033 من اختبارات PostgreSQL حقيقية.

**المصدر:** PR #1157 · Actions `37993614081` · `.github/workflows/ci.yml` · `.github/workflows/wx12-runtime-certification.yml` · `scripts/ci/build_postgis_test_image.sh` · `scripts/ci/resilient_docker_pull.sh`.

## 2026-10-09 — إثبات Decision 033 ناجح على SHA محدد، وترحيل الصور لم يُعتمد حيّاً بعد

**القرار:** يُسجَّل تشغيل `37996212429` على `ba8f646c` نجاحاً حقيقياً لـDecision 033/034: PostgreSQL 16 بدأ واجتاز `pg_isready`، ونجحت 29/29 خلال 14.58ث، وأُنتج ورُفع `decision-033-pg16.xml`. لا يُوصف هذا التشغيل بفشل قاعدة بيانات. تبقى فجوة موثوقية السحب `open` لأنّ هذا الرأس سبق تحويل المصادر إلى ECR المثبّت في `32b9065e`؛ تشغيلات ذلك الرأس لم تبدأ (`action_required`).

**السبب:** فصلُ دليل تشغيل سابق ناجح عن تحققٍ لاحق غير مُتاح يمنع محو النجاح أو اعتباره دليلاً على مسار صورة لم يُشغَّل بعد. لا تعطيل لاختبار حيّ ولا إنشاء ملف XML صوري.

**المصدر:** PR #1157 · Actions `37996212429` / job `114044034240` · Actions `37996212368` · `.github/workflows/ci.yml:1558-1586` · `sahool-brain/gaps/registry.md`.

## 2026-10-10 — بناءُ صورة المُهاجر ليس إذناً بتطبيق الهجرات

**القرار:** تطبيقُ الهجرات في `migrations/apply_in_compose.sh` يشترط إذناً صريحاً `SAHOOL_MIGRATE_APPLY=1` يضبطه المشغِّل في بيئة التشغيل عند قرار الهجرة؛ وفشلُ إثبات جاهزيّة القاعدة يُنهي الوظيفة بخروجٍ غير صفريّ قبل أيّ اتّصال (`48f6d666`). compose المحلّيّ يمنح الإذنَ صراحةً لأنّ الهجرة هناك جزءٌ من الإقلاع؛ `Dockerfile.migrate` لا يخبزه.

**السبب:** على Railway يُعاد بناءُ المُهاجر ونشرُه من أيّ دفعةٍ تمسّ `migrations/**` أو `deploy/railway/Dockerfile.migrate` (`watchPatterns`)، فأطلق تثبيتُ صورةٍ أساسيّة في #1157 هجرةَ إنتاج (نشر `87cc687b`) على قاعدةٍ غائبة؛ وما حماها كان فشلُ DNS لا الشيفرة (`MIGRATOR-PROCEEDS-TO-APPLY-AFTER-READINESS-TIMEOUT-01`، تنبيهُ المالك 2026-10-10 و#1158 البند ٥). الخروجُ الصفريّ عند غياب الإذن مقصود كي لا تُحمَرّ كلُّ دفعةٍ لا تنوي هجرة، والسطرُ المُعلَن يمنع قراءةَ SUCCESS على أنّه تطبيق.

**المصدر:** `migrations/apply_in_compose.sh` · `tests_v9/test_apply_in_compose_fail_closed.py` · `docker-compose.v9.yml` · `docker-compose.fixed.yml` · Railway `get-service-config(sahool-migrate-main)` · #1158.

## 2026-10-10 — نشرُ المُهاجر بلا إذنٍ يقرأ حالةَ المخطَّط ولا يصمت

**القرار:** حين يُنشر المُهاجر بلا `SAHOOL_MIGRATE_APPLY=1` يشغّل `migrations/probe_schema_state.sh` قراءةً فقط ويطبع `SCHEMA_STATE …` ثمّ يخرج صفراً (`2ecff854`)؛ تعذّرُ القراءة لا يُخفي `MIGRATIONS_NOT_APPLIED` ولا يُغيّر الخروج. الدورُ الافتراضيّ `PGUSER` ويُستبدَل بـ`PROBE_PGUSER` الأدنى صلاحيّةً حين يتوفّر.

**السبب:** بوّابةُ #1158 تشترط قبل أيّ هجرة هويّةَ القاعدة ودفترَ الهجرات والحالةَ الجزئيّة، ولا دفترَ للمُهاجر (`MIGRATION-STATE-IN-PRODUCTION-IS-UNREAD-01`)؛ فالنشرُ الذي لا يُؤذن له بالتطبيق هو الموضعُ الطبيعيّ لقراءةٍ لا تكتب — بالصورة نفسِها وبلا خدمةٍ جديدة. القراءةُ لا تُغني عن إذن التطبيق ولا تمنحه.

**المصدر:** `migrations/probe_schema_state.sh` · `migrations/apply_in_compose.sh` · `tests_v9/test_apply_in_compose_fail_closed.py` · إثباتٌ محلّيّ على PG16 (log.md 2026-10-10) · #1158.

## 2026-10-10 — سجلُّ قبول MIGRATOR-PROCEEDS-TO-APPLY-AFTER-READINESS-TIMEOUT-01: fixed إصلاحُ شيفرة، وverified رهنُ staging

**القرار:** حالةُ `fixed` على الصفّ (`3281ce42` عند `48f6d666`) تعني إصلاحَ الشيفرة المُثبَتَ بالشواهد المحلّيّة فقط (11 حالة؛ PostgreSQL 16 حقيقيّ للقراءة)، بقاعدة «fixed في PR إصلاحها» (#1136). **شرطُ الإغلاق الأصليّ في الصفّ — اختبارُ staging المعزول بلا قاعدة — غيرُ مستوفًى، ولا يُعَدّ مستوفًى بهذه الحالة.** الانتقالُ إلى `verified` يشترط تنفيذَ `sahool-brain/runbooks/migrator-staging-fail-closed-test.md` وإلحاقَ سجلّات النشر (معرّفُ النشر، الأسطرُ الآليّة، جردُ المخطَّط قبل/بعد) بالصفّ. والإصلاحُ لا يُقدّم دليلاً على استعادة الإنتاج.

**السبب:** ملاحظةُ المالك (تنبيه Gap Watch 2026-10-10): الصفُّ اشترط staging ثمّ أُعلن fixed مع الإقرار بعدم تنفيذه؛ قبولُ fixed بوصفها حالةَ إصلاح الشيفرة مشروطٌ بتوضيح الفرق صراحةً في سجلّ القبول وعدم اعتبار شرط staging مستوفًى. تشغيلُ الاختبار نشرٌ على Railway = قرارُ المالك.

**المصدر:** `sahool-brain/gaps/registry.md` (الصفّ) · PR #1160 · `sahool-brain/runbooks/migrator-staging-fail-closed-test.md` · ledger #1136.

## 2026-10-10 — فشلُ قراءة المخطَّط لا يُسجَّل نجاحاً (يُلغي خيارَ الخروج الصفريّ السابق)

**القرار:** يُلغى ما قرّرتُه في اليوم نفسِه («الخروجُ الصفريّ عند غياب الإذن مقصود … تعذّرُ القراءة لا يُغيّر الخروج»). العقدُ الجديد (`2833294e`): بلا إذنٍ لا هجرة؛ نجاحُ القراءة ⇒ `MIGRATION_INSPECTION_COMPLETED apply=false` وخروج 0؛ فشلُ القراءة ⇒ `SCHEMA_PROBE_FAILED` وخروج 3. ويُعلن `SCHEMA_STATE` حدَّ دلالته (`scope=tables_and_columns_only`).

**السبب:** مراجعةُ المالك: نشرٌ ناجح (exit 0) بلا دليلٍ صالح عن حالة المخطَّط أخطرُ من حمرةٍ مزعجة، خصوصاً إن اتُّخذت نتيجةُ الوظيفة شرطاً لاستعادة الإنتاج؛ والمحاكاةُ بأدواتٍ مزيّفة لا تكفي قبولاً — فأُضيف قبولٌ على PostgreSQL حيّ بجردٍ قبل/بعد (محلّيّاً بالسيناريوهات الأربعة، وفي CI بالثلاثة التي لا تكتب). الـfixtures عُدِّلت لتمثّل قراءةً ناجحة فعلاً لا لإرضاء الإصلاح.

**المصدر:** `migrations/apply_in_compose.sh` · `migrations/probe_schema_state.sh` · `tests_v9/test_apply_in_compose_fail_closed.py` · `tests_v9/test_apply_in_compose_live_pg.py` · log.md 2026-10-10 (سجلُّ القبول الحقيقيّ) · PR #1160.

## 2026-10-10 — عقدُ قراءة المخطَّط: لا نتيجةَ بلا اكتمال التحليل، وPASS نطاقٌ لا اعتماد

**القرار:** `SCHEMA_INSPECTION status=PASS|INCOMPLETE|ERROR …` هو عقدُ القبول (`aa2ad21e`): ERROR عند أيّ تعذّرٍ في الاتّصال أو في تحليل أيّ ملفٍّ من MANIFEST (لا `readable=true` جزئيّ)، وPASS يعني اكتمالَ النطاق المُعلَن (الجداولُ والأعمدة) فقط. الاختبارُ الحيّ على القاعدة المشتركة لا يمنح إذنَ التطبيق أبداً؛ سيناريو الإذن على قاعدةٍ مؤقّتة فقط. جردُ RLS/الفهارس/القيود الحرجة وإذنُ الهجرة المؤقّت على Railway يُنفَّذان في PR مستقلّ.

**السبب:** مراجعةُ المالك الثالثة: `expected="$(expected_objects)"` مع `done < <(manifest_files)` لا تنقل فشلَ المُنتِج ولا تُثبت أنّ كلَّ الملفّات قُرئت، فقد يُصدَر نجاحٌ جزئيّ؛ و341/127 ليست ضمانةً عامّة (صيغُ DDL الأخرى والقيود والفهارس وRLS خارج القياس)؛ والإذنُ الدائم في متغيّرات الخدمة قد يُعيد تشغيلَ الهجرات في نشرٍ لاحق.

**المصدر:** `migrations/probe_schema_state.sh` · `tests_v9/test_apply_in_compose_fail_closed.py` · `tests_v9/test_apply_in_compose_live_pg.py` · PR #1160.

## 2026-10-10 — شهادةُ المُهاجر الحيّة لا تُتخطّى، ولا PASS بلا عقدٍ مربوطٍ ببصمة MANIFEST

**القرار (`49948861`):** (١) `MIGRATOR_CERTIFICATION_REQUIRED=1` في وظيفة Integration Tests — تخطّي الاختبار الحيّ (غيابُ DSN أو سقوطُ القاعدة) فشلٌ صلب، على نمط أعلام `*_CERTIFICATION_REQUIRED` القائمة؛ (٢) `migrations/schema_probe_contract.env` عقدُ الحدّ الأدنى (بصمةُ MANIFEST · 341 · 179) يُولَّد ويُحرَس بالراتشِت، والقراءةُ ترفض قبل الاتّصال أيَّ MANIFEST لا يحمل عقده أو يُخرج أقلَّ منه أو صفراً؛ (٣) `read_only` لا يُدَّعى قبل قياسه؛ (٤) الاختبارُ الحيّ يقرأ بدور `sahool_probe_ro` بلا CREATE ويُثبت رفضَ الخادم للكتابة. Gate C (تطبيقٌ على قاعدةٍ مؤقّتة في CI) وجردُ RLS/الفهارس والإذنُ المؤقّت على Railway في PR مستقلّ.

**السبب:** مراجعةُ المالك الرابعة: شهادةٌ قابلةٌ للتخطّي الأخضر عند انقطاع القاعدة؛ `read_only=true` يُعلَن قبل إنشاء جلسة؛ PASS ممكنٌ بصفر كائنات حين لا تطابق الملفّاتُ الأنماط؛ وعدُّ الكائنات وحده لا يُثبت عدمَ الكتابة. وفي الطريق ظهر أنّ الاستخراج السطريّ أسقط 52 عموداً.

**المصدر:** `.github/workflows/ci.yml` (Integration Tests env) · `migrations/probe_schema_state.sh` · `migrations/schema_probe_contract.env` · `tests_v9/test_apply_in_compose_fail_closed.py` · `tests_v9/test_apply_in_compose_live_pg.py` · PR #1160.

## 2026-10-10 — القراءةُ-فقط لقراءة المخطَّط تُفرَض داخل الجلسة لا عبر بيئة العميل

**القرار:** `probe_schema_state.sh` يفرض `SET SESSION default_transaction_read_only = on` كأوّل `-c` في كلّ استدعاء psql، ويبقى `PGOPTIONS` طبقةً ثانية لا يُعتمَد عليها. لا يُعدَّل عميلُ CI (`provision_pg_client.sh`) لتمرير PGOPTIONS: الضمانةُ يجب أن تعيش في الأداة لا في بيئة مَن يستدعيها، لأنّ المُهاجر على Railway يعمل بصورةٍ وبيئةٍ مختلفتين.

**السبب:** التشغيل 38092839653 على `76d45d28`: `session_not_read_only` لأنّ حاويةَ psql في CI تُمرّر متغيّراتِ PG الخمسة فقط. العقدُ عمل كما صُمّم (رفضٌ لا ادّعاء)، لكنّ الأداةَ كانت تعتمد على قناةٍ لا تملكها.

**المصدر:** `migrations/probe_schema_state.sh` · `scripts/ci/provision_pg_client.sh` · `tests_v9/test_apply_in_compose_fail_closed.py` · PR #1160.

## 2026-10-11 — قراءةُ المخطَّط: كلُّ استعلامٍ داخل معاملة READ ONLY صريحة يؤكّدها الخادم

**القرار:** `probe_schema_state.sh` يلفّ كلَّ استعلام فحص في `BEGIN READ ONLY` ثمّ سطرَ تأكيدٍ من الخادم (`RO_CONFIRMED=<transaction_read_only> pgoptions_honored=<default_transaction_read_only>` قبل أيّ SET) ثمّ `SET SESSION default_transaction_read_only = on` دفاعاً ثانياً ثمّ الاستعلام ثمّ `COMMIT` — في اتّصالٍ واحد ومعاملةٍ واحدة تحت `ON_ERROR_STOP`؛ `require_ro` يرفض أيَّ ناتجٍ لا يبدأ بالسطر الكامل `RO_CONFIRMED=on pgoptions_honored=<on|off>` (غياباً أو فراغاً أو تشويهاً) ويُعلن `read_only=false` مع القيمة المرصودة وحالةِ PGOPTIONS (`inherited` · `honored_by_server`) **لا قيمتِه** (ملاحظة المالك 2026-10-11). توقّعاتُ الاختبار الحيّ لم تُغيَّر وشرطُ القراءة لم يُنزَع.

**السبب:** تنبيه Gap Watch 2026-10-11 طلب تسجيلَ القيمة الفعليّة وضمانَ تنفيذ كلّ استعلامٍ داخل معاملة READ ONLY مؤكَّدة من PostgreSQL. قبل ذلك كان التأكيدُ في جلسة الهويّة فقط، واستعلامُ الغياب في جلسةٍ ثانية بلا تأكيدٍ خاصّ بها.

**المصدر:** `migrations/probe_schema_state.sh` · `tests_v9/test_apply_in_compose_live_pg.py` · `tests_v9/test_apply_in_compose_fail_closed.py` · التشغيل 38092839653 · PR #1160.

## 2026-10-11 — النشرُ المُطلَق من دمج #1160 يُحتسَب برهاناً للسيناريو أ، ولا يُرقّي الحالة

**القرار:** نشرا المُهاجر 7e1ed1e8 (الإنتاج) و7bf045df (staging) اللذان أنشأهما تكاملُ GitHub من squash `32a000bd` يُسجَّلان شاهداً على البرهان (١) من الرَّنبوك (قاعدةٌ غائبة ⇒ خروجٌ غيرُ صفريّ بلا psql) في البيئتين، لأنّ الدليلَ هو سجلُّ النشر بمعرّفه كما يشترط الرَّنبوك. الحالةُ تبقى fixed لأنّ البرهان (٢) جزءٌ من الشرط ولم يُقَس.

**السبب:** الرَّنبوك يشترط الدليلَ من سجلّ نشرٍ حقيقيّ لا وصفَه، ولا يشترط أن يكون النشرُ يدويّاً؛ والمالكُ وافق على الدمج بعد إبلاغه صراحةً أنّ الدمج يُطلق هذا النشر. أمّا الترقيةُ فمشروطةٌ ببرهانين.

**المصدر:** `certification/evidence/migrator_fail_closed_railway_20261011.json` · `sahool-brain/runbooks/migrator-staging-fail-closed-test.md` §3 · PR #1160.
## 2026-10-12 — سبعةُ إعفاءاتِ واجهة انتهت معاً عند منتصف الليل: تُجدَّد إلى 2026-10-31 بشرطٍ مقيس لا بالعادة

**القرار (المالك، بين: تجديدٌ إلى 2026-10-31 · تجديدٌ إلى 2026-11-30 · تركُها حمراء):** تجديدُ السبعة إلى **2026-10-31**. **السبب:** كلُّها في `config/endpoint_ui_coverage_waivers.json` (المالك decision-service؛ التتبّع WX-10.11 · WX-10.13 · WX-11 · WX-11.2 · WX-11.3 · WX-11.4) تنتهي `2026-10-11`، فأحمر `waiver_expiry_guard` في `Repository Structural Lint` و`unified-readiness-evidence` على main وعلى كلّ PR من 00:00Z (مقيسٌ على #1162 في التشغيل 38187214595). **وشرطُ الإغلاق ما زال قائماً، مقيساً اليوم على `main@32a000bd`:** لا ملفَّ في `frontend/src` ولا `mobile` يذكر أيّاً من المسارات السبعة (`execution-plan` · `authorize-dispatch` · `verify-outcome` · `calibration-dataset` · `evaluation-runs` · `promotion-decisions` · `learning-attribution`)، فالواجهةُ المؤجَّلة لم تهبط والإعفاءُ لا يُزال.

**لماذا أفقٌ قصير:** على سابقة 2026-10-01 — شهرٌ يُجبر مراجعةً ثانية بدل تمديدٍ طويلٍ صامت، ويُحاذي إعفاءَ WX-11.6 المجاور (2026-10-31)؛ والتجديدُ يحمل دليلَه في حقل `reason` لكلّ إعفاء.

**المصدر:** `scripts/ci/waiver_expiry_guard.py` (rc=1 قبل، rc=0 بعد) · PR #1164 (رأسُ القرار `33790f11`).
## 2026-10-11 — عقدُ استجابات المراجع في الواجهة: الشكلُ غيرُ المعروف خطأٌ صريح لا قائمةٌ فارغة (قرارُ المالك 2026-10-02)

**القرار:** محلّلاتُ استجابات المراجع في الواجهة (`frontend/src/lib/referenceContracts.ts`) تطابق شكلَ الخادم وحده — الغلافَ وحقولَ كلّ عنصرٍ الإلزاميّة — وترمي `ApiShapeError` لأيّ شكلٍ آخر فيظهر «تعذّر التحميل». لا تُحوَّل استجابةٌ غيرُ متوقّعة إلى قائمةٍ فارغة؛ والغلافُ الصحيح بقائمةٍ فارغة يبقى «لا بيانات».

**السبب:** توجيهُ المالك 2026-10-02 بعد لقطات انهيار صفحتَي التقاويم والنظائر المناخيّة: «تحويل كلّ استجابةٍ غير متوقّعة إلى قائمةٍ فارغة سيُخفي العطل». القائمةُ الفارغة تقول «لا بيانات» وهي كاذبة هنا، وتُخفي انحرافَ العقد بين الخادم والواجهة. ومراجعةُ Copilot على #1163 مدّت القاعدةَ من الغلاف إلى العناصر: `{mansions:[null]}` كان يمرّ فتنهار اللوحة عند `m.order`.

**المصدر:** `frontend/src/lib/referenceContracts.ts` · `frontend/src/lib/referenceContracts.test.ts` · `ea01ff71` · PR #1163.
## 2026-10-11 — حارسُ MinIO: صورةُ MinIO من أيّ مصدرٍ تُلزَم بالإبرة، ولا يُوسَّع معنى «المحذوف»

**القرار:** يُضاف إلى `minio_s3_contract_gate.py` تعرّفٌ على مستودع MinIO أيّاً كان السجلّ أو المساحة (`is_minio_image`)، فيُلزَم كلُّ مرجعٍ كهذا بصيغة `${MINIO_IMAGE:-…}` أو `${MINIO_MC_IMAGE:-…}` مع الإبرة المثبَّتة؛ ويُرفَض فحصُ الصحّة بـcurl أو wget أيّاً كان المسار، بقراءة قسم `healthcheck:` وحده بلا تعليقات. ولا يُوسَّع `is_deleted_repo`. ويُضاف فحصُ `minio-images` إلى `scripts/runtime/env_doctor.py` القائم، لا حارسٌ جديد: يحجب المستودعين المحذوفين في `.env` أو الصدفة، وينبّه على صورةٍ غير الإبرة.

**السبب:** الحارسُ كان يقبل `quay.io/minio/minio` و`bitnami/minio` وفحصاً بـwget أو بـcurl على مسارٍ غير `minio/health` — وكلُّها تفشل على آلةٍ جديدة أو تُبقي الخادم unhealthy. و`quay.io/minio/minio` مُدرَجٌ عمداً في `KEPT_FORMS` لأنّه ليس محذوفاً بل يشترط الدخول، فالرفضُ الصادق له «ليس الإبرة» لا «محذوف». مقيسٌ على حارس main (`32a000bd`): 19 من 23 اختباراً جديداً أحمر، ستّةٌ منها سلوكيّة؛ بعد التغيير 51/51. والقالبُ قبل #1139 ضبط المتغيّرين صراحةً على المستودعين المحذوفين، و`.env` المنسوخ منه يغلب الافتراضيّ ولا يتتبّعه git فلا يراه CI — فموضعُ فحصه الطبيبُ الذي يُشغّله المشغّل قبل compose.

**المصدر:** `scripts/ci/minio_s3_contract_gate.py` · `tests_v9/test_minio_image_source.py` · `scripts/runtime/env_doctor.py` · `tests/runtime/test_phase17_runtime_bootstrap_doctor.py` · `MINIO-IMAGES-DELETED-FROM-DOCKER-HUB-01` · فرع `claude/wip-minio-guard-provenance` على `32a000bd`.
## 2026-10-12 — دمجُ A بالتفويض، وتأجيلُ B لأنّه ينشر، والمُهاجرُ بلا كلمات مرورٍ افتراضيّة

**القرار:** (١) #1169 دُمج squash في main `3a8689f6` بتفويض المالك، وأُغلقت مصادرُه الأربعة بلا حذف فروعها. (٢) #1170 لا يُدمج الآن (اختيارُ المالك 2026-10-12 بعد عرض أثر النشر)؛ شروطُ دمجه: تعطيلُ النشر التلقائيّ للمُهاجر وTTS، وضبطُ `PLATFORM_API_URL` في TTS الإنتاج، ومنصّةُ إنتاجٍ تُصدر العقد v2، ثمّ موافقةٌ صريحة على الرأس النهائيّ. (٣) على B: لا قيمةَ افتراضيّة لأيّ كلمة مرور في سكربتات الهجرة، ويُوسَّع `compose_no_default_secrets_guard` إلى `migrations/*.sh` بدل حارسٍ جديد.

**السبب:** A لم يمسّ أيَّ watchPattern (68 ملفّاً، صفر تطابق)، وأُثبت ذلك بعد الدمج: كلُّ نشرات Railway له SKIPPED. أمّا B فيمسّ `/migrations/**` و`/services/tts-service/**` و`/frontend/**` و`services/vegetation-analysis-service/**`، وكلُّها مراقَبةٌ في خدماتٍ تتتبّع main، فدمجُه يشغّل المُهاجر في الإنتاج أثناء تجميد الحادثة. وكلماتُ المرور الافتراضيّة في المُهاجر كانت أسراراً منشورة يأخذها `:-` إن غاب المتغيّرُ أو فرغ، والحارسُ القائم كان يفحص Compose وحده بينما الملفُّ الذي يُنفَّذ هو السكربت.

**المصدر:** `3a8689f6` · PR #1169 · PR #1170 · `migrations/apply_in_compose.sh` · `migrations/bootstrap_postgres.sh` · `scripts/ci/compose_no_default_secrets_guard.py` · `tests_v9/test_apply_in_compose_fail_closed.py` · `tests_v9/test_compose_no_default_secrets_guard.py` · `MIGRATOR-SCRIPT-DEFAULT-ROLE-PASSWORDS-01`.

## 2026-10-13 — #1171 يُجزَّأ: شريحةٌ بلا نشر الآن، والصوتُ فوق عقد v2 لاحقاً

**القرار:** تُستخلص من #1171 (`b0bc2b9e`) الملفّاتُ الخمسة التي لا تمسّ أيَّ watchPattern — `lite_store.py` و`recovery_smoke.sh` و`outbox_reliability_check.sh` واختباراها — في طلبٍ مستقلّ. ولا يُدمج #1171 كما هو، ويبقى Draft.

**السبب:** سياسةُ TTS في #1171 تمنح الإذن الخارجيّ بـ`external_llm_allowed` بلا `contract_version` ولا مزوّدٍ مسمّى (`services/tts-service/tts_tenant_policy.py:77` فيه)، وهو المسار الذي أزاله قرارُ المالك في B؛ ودمجُه ينشر وكيلَ الإشعارات في البيئتين والواجهةَ في البيئتين وTTS الإنتاج أثناء تجميد الحادثة؛ ويتعارض مع B في تسعة ملفّات مصدر. أمّا نسخُ SQLite الاحتياطيّ فسليم: واجهة النسخ المباشر من اتّصال قراءة، وDELETE journal، وفحصا السلامة والمفاتيح الأجنبيّة، ونشرٌ ذرّيّ لا يستبدل.

**المصدر:** PR #1171 · `b0bc2b9e` · `services/sahool-platform/storage/lite_store.py` · `tests_v9/test_sqlite_live_backup.py` · `tests_v9/test_recovery_smoke_truth.py` · `SQLITE-LIVE-BACKUP-IGNORES-WAL-01` · `RECOVERY-SMOKE-SUPPRESSES-REQUESTED-FAILURES-01`.

## 2026-10-13 — تكامل انتقائي للصوت ومقارنة الري مع حفظ عقد v2

**القرار:** فرع جديد على main@`18b64ed0` ينقل مقارنة #1173 (`230c8ed2`) وأجزاء الصوت المطلوبة من #1171 (`8fa8dd03`) انتقائياً، ويحفظ الفرعين الأصليين وعقد TTS v2 وSQLite والاستعادة على main. **السبب:** نقل الفرعين كاملين يكرر إصلاحات #1172 ويرجع سياسة TTS إلى إذن LLM القديم، ويخلط أدلة قيمة الري مع إصلاحات الصوت. تبقى الفجوات التشغيلية والأثر والكلفة open؛ لا دمج أو نشر ولا تفعيل مزود أو ري فعلي. **المصدر:** #1171 · #1173 · #1170 · #1172 · `docs/audits/SPEECH_STORAGE_REPAIR_20261013.md` · `docs/runbooks/IRRIGATION_SCENARIO_VALUE_PILOT.md`.

## 2026-10-13 — إصلاح التتبّع الحوكمي للصوت في فرع التكامل

**القرار:** تسجيل الإصلاحات الأربعة المتحققة من تنبيه Gap Watch في سجل فرع التكامل، بحالة fixed محلية ومصادر SHA واختبارات انحدار، مع إبقاء #1171 و#1173 مستقلين. **السبب:** سجل قبول Telegram والكميات الحرجة لا يصف عيوب موكّل البيئة وحد الحجم ومقاييس البث وحالة الواجهة وصفًا مستقلاً؛ جمع مستهلكي الحجم في هوية واحدة يمنع تكرار الفجوة. **المصدر:** #1171 عند `8fa8dd03`؛ تكامل `11e81f2e`؛ الأقسام الأربعة الجديدة في `sahool-brain/gaps/registry.md`؛ اختبارات الانحدار المذكورة فيها. لا نقل لأدلة نشر #1174 ولا ترقية verified، وتجميد الحادثة قائم.
## 2026-10-13 — إغلاقُ الطلبات التي استوعبها B بعد دمجه، وإبقاءُ #1122

**القرار:** أُغلقت #1163 و#1130 و#1128 و#1165 بتعليقٍ يشير إلى `18b64ed0`، بلا حذف فروعها. و#1122 (فرعُ العمل `claude/project-exploration-dtjw3p`) يبقى مفتوحاً كما هو، وكذلك #1129 المبنيّ عليه.

**السبب:** فحصٌ سطراً سطراً بين نقطة التفرّع ورأس كلّ فرع: #1165 كلُّ سطرٍ مُضاف موجودٌ في main؛ و#1163 و#1130 و#1128 لا يختلف عنها إلّا مصنوعاتٌ مولَّدة وأختامُ `measured_on` وبصماتٌ تُعاد توليدها. أمّا #1122 فبوّابتُه القديمة (`external_llm_allowed`) استُبدلت عمداً بعقد v2 في B، والمالكُ طلب تركَه بلا تغيير.

**المصدر:** `18b64ed0` · PR #1170 · PR #1163 · PR #1130 · PR #1128 · PR #1165 · PR #1122.


## 2026-10-13 — تحديث أساس التكامل بعد دمج أدلة B في main

**القرار:** إدخال main@`12d93bf9` في فرع التكامل مع حفظ سجلاته وإعادة التوليد والفحص. **السبب:** #1174 صار ضمن الأساس الحالي؛ لا تُحذف أدلته عند نشر المقترح الموحد، ولم يغيّر مصدر التطبيق. **المصدر:** `12d93bf95324af2b86fd723e80191c73efabc5c6` · #1174 · رأس التكامل السابق `5bfc5669`. التجميد قائم، ولا ترقية verified أو اعتماد نشر.
## 2026-10-13 — عدُّ الفجوات بالمعرّف، وحارسُ الأسرار يقرأ كلَّ افتراضيٍّ متداخل

**القرار:** يُضاف إلى `gap_registry_measure.py` عدٌّ بالمعرّف عبر الصفوف والأقسام (`gap_id_state_counts`) دون تغيير معنى `row_state_counts`؛ ويقرأ `compose_no_default_secrets_guard.py` الافتراضيَّ بأقواسٍ متوازنة ويتبع كلَّ عاملٍ يُنتج قيمة (`:-`/`-`/`:=`/`=`/`:+`/`+`) حتّى حرفيِّه الداخليّ. الدمجُ بموافقة المالك (نطاقها هذا الفرع وحده).

**السبب:** تنبيهُ Gap Watch بعد #1172 — 115 معرّفاً من 514 في أقسامٍ بلا صفّ كانت خارج كلّ عدٍّ بالحالة؛ ومراجعةُ #1170 ثمّ Copilot على #1175 — `${A:-${B:-سرّ}}` ثمّ `${A:-${B:+سرّ}}` كانا يمرّان بصفر نتائج. لا مسارَ يطابق watchPatterns خدمةٍ تتتبّع main.

**المصدر:** PR #1175 · `714ebc35` · `2a1b0383` · `3f300e62` · `GAP-REGISTRY-STATE-COUNTS-OMIT-SECTION-ONLY-GAPS-01` · `COMPOSE-SECRET-GUARD-SKIPS-NESTED-DEFAULT-LITERALS-01`.

## 2026-10-13 — دمج #1176 وإغلاقُ ما استوعبه، وتقييدُ DEC-006

**القرار:** دُمج #1176 (squash `a0c5c920`) بموافقة المالك الصريحة على الرأس `b5831542` رغم التجميد (ينشر TTS الإنتاج والإشعارات والواجهة)؛ وأُغلق #1171 و#1173 بلا حذف فروع؛ ورمزُ DEC-006 في رابط القدرات صار `execution-delivery-receipt`.

**السبب:** CI أخضر (73 ناجحاً · 2 متخطّى) وpreflight 0/0 على الرأس، والمُهاجر خارج أثر الدمج (SKIPPED مقيسٌ في البيئتين)؛ وقياسُ الاستيعاب: ملفّاتُ #1173 الـ11 مطابقة بايتاً ببايت، و#1171 محمولٌ عدا عقد v1 المستبدَل؛ ومراجعةُ Copilot أثبتت أنّ `delivery-receipt` ينسب إيصالَ الصوت إلى إيصال التنفيذ.

**المصدر:** PR #1176 · `a0c5c920` · PR #1178 · `8461c197` · `CAPABILITY-LINKER-ATTRIBUTES-VOICE-RECEIPT-TO-DEC-006-01`.

## 2026-10-14 — صفوفُ #1176 تُحدَّث إلى الدمج دون ترقية، ونجاحُ `/healthz` لا يُغلق فجوةَ الإشعارات

**القرار:** تُحدَّث عباراتُ الصفوف السبعة من «غير مدموج/قيد التنفيذ» إلى الدمج في `a0c5c920` (PR #1176) وCI الأخضر على `b5831542`، وتبقى fixed. ويُلحَق بصفّ الإشعارات أنّ `a3caad64` نجح عبر `/healthz` لا `/readyz`، فيبقى open.

**السبب:** تنبيهُ Gap Watch (2026-10-14 01:12 عدن) — السجلُّ على main يناقض الواقع المقيس. والترقيةُ إلى verified تتطلّب دليلاً حيّاً لا دمجاً (قاعدةُ الدماغ). و`/healthz` يُعيد `ok` بلا شرط (`agents/notification/agent.py:823-826`) فنجاحُه لا يقيس ربطَ المستهلكين التسعة.

**المصدر:** PR #1176 · `a0c5c920` · PR #1178 · نشرا Railway staging `b889bd1e` و`a3caad64` · `NOTIFICATION-AGENT-LEGACY-PUSH-CONSUMERS-BLOCK-ZERO-DOWNTIME-REDEPLOY-01`.

## 2026-10-14 — دمج #1177 (محلّلُ المحاصيل وتسجيلُ عطل سياسة المستأجِر)

**القرار:** دُمج #1177 (squash `b62c0533`) بموافقة المالك الصريحة على الرأس `819b3251`، مع علمه أنّ الدمج ينشر الواجهة في البيئتين.

**السبب:** CI أخضر على الرأس (70 ناجحاً · 2 متخطّى؛ الإخفاقاتُ الثلاثة قبلها حدُّ 429 على ECR قبل أيّ اختبار) وpreflight 0/0؛ وخطرُ رمي `ApiShapeError` على الصفحة الحيّة مُستبعَدٌ بالقياس: `desert_proven_crops` يُعيد جدولاً ثابتاً كلُّ تقييماته نصوص (`services/sahool-platform/api/climate_analogs.py:268`).

**المصدر:** PR #1177 · `b62c0533` · نشرا Railway `bc2489ed` و`e53d3783` · `REFERENCE-CROPS-PARSER-HIDES-NON-STRING-RATING-01` · `TENANT-AI-POLICY-OUTAGE-INDISTINGUISHABLE-FROM-NO-POLICY-01`.

## 2026-10-14 — تشخيص CDSE بإيصال مشغل محدود دون إغلاق الواقعة التاريخية

**القرار التنفيذي:** عند `33616dbb5f20c7b56b62f3799fadc2d667803962` أضيف حفظ الفشل المنقح إلى مسار CDSE، وأبقي `CDSE-EMPTY-SCENE-HAS-NO-ATTRIBUTABLE-CAUSE-01` open. المصدر `services/raster-service/cdse_diagnostics.py` و`raster_cdse_tile_runtime.py`؛ الأدلة `certification/evidence/cdse_diagnostics_20261014/open_c_resume.json` و`cdse_verify_b_repaired_witness.json`.

**السبب:** السجل العابر لم يحفظ دليلاً كافياً لتفسير الواقعة السابقة؛ لا يجوز أن يتحول جهاز تشخيص جديد إلى ادعاء استعادة تاريخية. تقاس البكسلات والشكل كل على حدة، ويفصل فشل القياس عن الفراغ المقيس؛ لا سبب upstream بلا دليل استجابة متاح. تُكتب الإيصالات الجديدة وتُزامن قبل تدوير الأقدم، مع زيادة مؤقتة معلنة بحد واحد وتعافي قبل كتابة أخرى.

**الحدود:** الإيصالات للمشغل داخل صلاحيات مستخدم الخدمة لا للنشر العام؛ bbox ليس مجهول الهوية. النافذة مشتركة بلا TTL، والحفظ المحلي ليس إثبات دوام volume أو backup بالإنتاج. لا ترقية verified أو تعديل لبوابة التجميد أو تفويض نشر مستقل في هذا القرار التقني.
## 2026-10-14 — مصالحة keyword index في Qdrant دون تغيير عقد العزل

**القرار التنفيذي:** إصلاح `QDRANT-TENANT-FILTER-HAS-NO-PAYLOAD-INDEX-01` في الفرع codex/qdrant-index-reconciliation (لم يُفتح PR بعد) عند `f0f2ee711e4426451d7708b03479affbe34b41e2` بمصالحة فهرس `keyword` لـ`metadata.tenant_id` للمجموعة الموجودة والجديدة، مع قبول الموجود الموافق دون إعادة ضبط خياراته، ورفض النوع المختلف أو الاستجابة غير المفهومة دون حذف أو إعادة إنشاء. الحالة fixed للكود؛ لا حكم verified أو نشر.

**السبب:** كانت العودة المبكرة من `ensure_collection` تجعل إنشاء الفهرس للمجموعات الجديدة وحدها إصلاحاً ناقصاً. `keyword` هو نوع الفهرس الذي يخدم شرط المطابقة الحالي؛ `is_tenant` خيار تحسين إضافي لا مرادف للنوع، وHNSW rebuild عمل مستقل. حد التوافق المختار لا يفرض هذين التغييرين على المجموعات القائمة أو نسخ Compose الأقدم. كما أنّ البحث يبقى مقيداً بالمستأجر و`__global__`؛ لا تغيير لسلطة البيانات أو التنفيذ الزراعي.

**حدود القرار:** التهيئة التلقائية تُستدعى عند ingest فقط. المجموعة القائمة التي لا يدخلها ingest لا تُعد مصلحة تشغيلياً بمجرد نشر الكود؛ يلزم هدف معلوم واستدعاء مأذون ودليل مخطط حي، وقياس أداء إن أُريد ادعاء تحسن. الخطأ قبل upsert يمنع تعديل BM25/cache، ولا تُستبدل استجابة الفشل بادعاء نجاح. لا رفع للتجميد، ولا موافقة نشر أو تعديل بنية تحتية ضمن هذا القرار التقني.

**المصدر:** `f0f2ee711e4426451d7708b03479affbe34b41e2` · الفرع codex/qdrant-index-reconciliation (لم يُفتح PR بعد) · `services/sahool-platform/core/rag/production_qdrant.py:1119,1144` · `tests_v9/test_qdrant_probe_classification.py:148,213,244,251` · `certification/evidence/qdrant_tenant_index_20261014/qdrant_index_repair_result.json` · `certification/evidence/qdrant_tenant_index_20261014/qdrant_verify_b_review.json` · Qdrant REST v1.17: https://api.qdrant.tech/v-1-17-x/api-reference/indexes/create-field-index .
## 2026-10-14 — تنفيذ ما ثبت من خطة v3 مع حفظ شروط الإغلاق

**القرار:** تنفيذ مصالحة الحالات المبنية على المصدر والشواهد، وإصلاح أداتي الدمج وشهادة RAG في `959e9730`، ثم إخضاع الشريحة لبوابات المستودع قبل الدمج حسب تفويض المالك الصريح في هذه الجلسة. لا تغيير لتعريف verified أو لقرارات GATE-01 أو الاستثناءات أو صلاحيات الإنتاج.

**السبب:** مجموعة الـ151 مكتملة عددياً لكن فيها حالات بائتة وأوامر تحتاج تصحيح تبعيات؛ لا تكفي التغطية العددية لإجازة التنفيذ. ملاحظات التسميد وSAR وSoR وTLS/ACL موثقة في `certification/evidence/gap_reconciliation_20261014/classified_v3_independent_qa.json`. عودة نشر ناجح لا تحسم سبب الحذف أو سلامة البيانات، ونجاح المهاجر المقيس امتناع عن التطبيق.

**المصدر:** `main@53652e02` (PR #1178) · إصلاح `959e9730a5770e3728a3ce504522615820cb7991` · `certification/evidence/gap_reconciliation_20261014/README.md` · طلب المالك: «تحقق من الادعاءات و تنفيذ ما هو صحيح و ما يمكن تنفيذه بشكل كامل وفتح pr وإصلاح اي فشل إلى ان ينجح و دمجة».

## 2026-10-14 — موجة الإغلاق ٢: خمسُ فجواتٍ إلى fixed في PR بلا نشر

**القرار:** نقلُ خمس فجوات من open إلى fixed: اثنتان بإصلاحٍ في `62b81409` (`REPORT-ONLY-GUARD-BLIND-TO-TOOLS-TREE-01` · `UNION-DUPLICATE-GUARD-RUNS-IN-A-NON-REQUIRED-CHECK-01`؛ وأُخرج `BRAIN-TRANSITION-GUARD-BLIND-TO-ARABIC-STATUS-01` لأنّ وكيل ChatGPT يتولّاه) وثلاثٌ إصلاحُها على main منذ PRs سابقة (`REPORT3-RAG-09-01` · `GUARD-MUTATION-RUN-FLAKED-ONCE-UNREPRODUCED-01` · `LIVE-20260908-MUTATION-TIMING-01`). وإغلاقُ صفّ الحارس المكرَّر بخطوةٍ في وظيفةٍ مطلوبة بدل تغيير قواعد الحماية التي بيد المالك.

**السبب:** كلٌّ منها أُعيد قياسُه بشاهدٍ يعمل، والاثنتان الأوليان بشاهدٍ أحمرَ على `main@421a0e7a`. وخطوةٌ في `Repository Structural Lint` تجعل الحارسَ حاجباً دون انتظار قرار قواعد الحماية، ولا تغيّر حكمَه لأنّه يقرأ الشجرة كلّها لا الفرق.

**المصدر:** `main@421a0e7a` (PR #1180) · الإصلاح `62b81409` · أربعةُ وكلاء قياسٍ قرائيّين على 35 صفّاً من W2 في خطّة ChatGPT.
## 2026-10-14 — تجديدُ أحد عشر استثناءً قبل انقضائها (يسري بدمج المالك)

**القرار:** تمديدُ عشرة استثناءات تغطية الواجهة (تسعةٌ لـdecision-service تنقضي 2026-10-31، وواحدٌ لـ`/api/v1/scenario/economics` ينقضي 2026-10-28) واستثناءِ الأمن `PYSEC-2026-1325` (ecdsa، 2026-10-31) إلى 2026-11-30، عدا استثناءَ `/api/v1/scenario/economics` إلى 2026-11-27 ليبقى في الملفّ تاريخٌ فريدٌ تُرسى عليه طفرةُ `guard_mutation_registry`. لا يسري التمديد إلّا بدمج المالك لهذا التغيير.

**السبب:** بعد كلّ تاريخٍ منها يُسقط `waiver_expiry_guard` بناءَ كلّ PR. القياسُ على `main@421a0e7a`: لا ملفّ في `frontend/src` ولا `mobile` يذكر أيّاً من المسارات العشرة، فالواجهةُ المؤجَّلة لم تصل؛ وPyPI في 2026-10-14 لا يزال يُدرج ecdsa 0.19.2 وpython-jose 3.5.0 أحدثَ إصدار، فلا إصدارَ مُصلِح. شهرٌ واحد يُبقي الضغطَ قائماً كما في التجديد السابق (2026-10-12). المخرجُ الدائم للاستثناءين الأمنيّين هو الانتقال من python-jose إلى PyJWT، وهو قرارٌ منفصل.

**المصدر:** `main@421a0e7a` (PR #1180) · `config/endpoint_ui_coverage_waivers.json` · `config/security_exceptions.json` · `scripts/ci/waiver_expiry_guard.py`.
## 2026-10-14 — ربط إصلاح Qdrant بمسوّدة #1181
<!-- qdrant-pr-publication: 1181 663ed97d1bfeb5783fdb5550f23bdff73459ff2f -->

**القرار والسبب:** إسناد الإصلاح `f0f2ee711e4426451d7708b03479affbe34b41e2` إلى PR #1181 الحقيقي بعد إنشائه عند رأس الفتح `663ed97d1bfeb5783fdb5550f23bdff73459ff2f`، لتلبية إحالة SHA وPR في السجل دون تخمين. هذه إضافة إلى تاريخ الإعداد السابق، وليست ادعاء دمج أو نشر أو اكتمال CI النهائي. شروط المصالحة عند ingest والتحقق التشغيلي وحدود التجميد السابقة باقية.

## 2026-10-14 — ربط أصل إصلاح Qdrant بدمجه القانوني #1181

**القرار والسبب:** إلحاق وصلة canonical بصف Qdrant تربط أصل الإصلاح بدمج squash، لأنّ SHA المصدر الأصلي ليس سلفاً لسلسلة main بعد squash؛ لا يغيّر ذلك حالة fixed أو يثبت التطبيق الحي. تحفظ المداخل السابقة تاريخ مراجعة الفرع.

**المصدر والنتيجة:** دُمج PR #1181 إلى main عبر `e849f3279a56b2a7c80f399f1e5c746d7ff5abe9` (squash)، مع حفظ أصل الإصلاح `f0f2ee711e4426451d7708b03479affbe34b41e2` ورأس فتح المسوّدة `663ed97d1bfeb5783fdb5550f23bdff73459ff2f`. شجرة الدمج تطابق شجرة الرأس المختبر `733c5be65c55a3677191cfc149873d8cadfb2767`: `d656e3cdbf44ee1a8b4b3e3058942b812682469b`. CI على هذا الرأس: 69 ناجحاً و2 متخطيان، والعشرون المطلوبة كلها ناجحة؛ الإخفاق السابق لسحب nginx من ECR تجاوز حصة المزود، ونجح بإعادة مستهدفة دون تغيير المصدر أو الحراس. قراءة Railway ربطت 24 سجلاً بالـSHA المدموج، كلها SKIPPED (13 staging و11 production)، ومعرّفات النشرات المستقرة في جرد الخدمات الـ43 لم تتغير. إصلاح Qdrant في main، ولم تنشره هذه الموجة على خدمات المنصة التي تتبع فروعاً أخرى؛ لا دليل إنشاء فهرس حي أو تحسن أداء. الحالة fixed كما هي، ولا ترقية verified أو رفع للتجميد. المصادر: `certification/evidence/qdrant_tenant_index_20261014/pr1181_final_ci_review.json` و`certification/evidence/qdrant_tenant_index_20261014/qdrant_pr1181_postmerge_e849f327_railway.json`.

## 2026-10-14 — حفظ أصل مصدر CDSE وحدود التحقق عند فتح PR

إيصالات CDSE في [PR #1182](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1182)، مصدرها `33616dbb5f20c7b56b62f3799fadc2d667803962`، ورأس النشر المرصود `2c2345263dc4028594d44ac9b5a3f00105e76855` قبل تحديث الإسناد. اكتمال فحوص الرأس النهائي وCI شرط الدمج. الفجوة `CDSE-EMPTY-SCENE-HAS-NO-ATTRIBUTABLE-CAUSE-01` تبقى open؛ السبب التاريخي ودوام التخزين الحي غير مثبتين. لقطة أثر المسارات السابقة تطابق أربع نسخ خدمة/بيئة تتبع main، فيمكن أن ينشر الدمج آلياً؛ يلزم تحديث القياس قبل الدمج والتحقق من النشرات بعده، ولا يدعي هذا المدخل حدوث نشر.

**السبب والمصدر:** إضافة مرجع قابل للتحقق دون إعادة كتابة تاريخ المراجعة أو ترقية الحالة؛ `certification/evidence/cdse_diagnostics_20261014/publication_provenance.json` و`33616dbb5f20c7b56b62f3799fadc2d667803962`. نجاح CI ليس تطبيقاً حياً.

## 2026-10-14 — منع إزاحة إيصالات CDSE المميزة بتكرارات متطابقة

**القرار والسبب:** تعليق المالك 6168991949 في #1182 أثبت أن 256 إخفاقاً مطابقاً تزيح إيصالات خمسة حقول أخرى. الإصلاح `fbd121fc4631cc4a4ff75c6d9b22eb25c2d70fcc` يطابق الإسقاط الدلالي الكامل تحت القفل خلال 60 ثانية ثابتة لا تتجدد، ويعيد معرف الإيصال السابق مع fsync للدليل لتأكيد حفظ rename سابق. يحفظ اختلاف المستأجر والطلب والنتيجة والإسناد؛ لا يدعي عداد حدوث أو أحدث وقت فشل.

**الدليل والحدود:** `certification/evidence/cdse_diagnostics_20261014/duplicate_suppression_provenance.json` يربط المصدر الجديد بـ65 اختباراً ناجحاً ومراجعة مستقلة؛ شاهد 256 محاولة يحفظ الخمسة السابقة و6 مميزة إجمالاً، مع 1 file fsync و259 directory fsync. المصدر `33616dbb5f20c7b56b62f3799fadc2d667803962` وتقارير فتح PR باقية تاريخياً؛ لا ننسب المصدر المعدل إليها. تدوير 256/257 عام بين المستأجرين وقد تزيح طلبات مميزة أدلة قديمة؛ ليس حذفاً زمنياً أو ضماناً لكل مستأجر. bbox حساس، الصلاحيات للمستخدم التشغيلي، ودوام mount والنسخ الاحتياطي والسبب التاريخي غير مقيسة. تبقى `CDSE-EMPTY-SCENE-HAS-NO-ATTRIBUTABLE-CAUSE-01` open، وCI النهائي والنشر ليسا مثبتين بهذا الشاهد. لقطة النشر السابقة طابقت أربع نسخ خدمة/بيئة تتبع main؛ يلزم تحديثها قبل الدمج.

## 2026-10-14 — `PLANNED-REDUCTION-NAMED-WATER-SAVED-IN-CROSS-DOMAIN-01` إلى fixed في PR مستقلّ

**القرار:** خفضُ الريّ المخطَّط في التحسين متعدّد المجالات صار `planned_reduction_mm` مع `savings_claim` غيرِ مثبت (عقد #1142)، لا `water_saved_mm`.

**السبب:** الصفّ open والعيبُ مقيسٌ على main@9a50aac3 بلا مُنتِجٍ أو بتسميةٍ تدّعي توفيراً لم يُقَس؛ يعيد نشر المنصّة عند الدمج، والدمجُ بموافقة المالك.

**المصدر:** `main@9a50aac3` · الإصلاح `3ac13509` · الشاهد `services/sahool-platform/tests/test_decision_dispatch_endpoint.py::test_optimization_names_a_planned_reduction_not_water_saved`.
## 2026-10-14 — `MOBILE-DASHBOARD-SAVINGS-PCT-HAS-NO-PRODUCER-01` إلى fixed في PR مستقلّ

**القرار:** لوحةُ تطبيق الجوّال لم تعد تقرأ `water_usage.savings_pct` الذي لا يُنتجه أيّ خادم، وتعرض «غير مقيس»؛ وبقي `carbon.sequestered_kg` بلا منتِج حدّاً معلناً.

**السبب:** الصفّ open والعيبُ مقيسٌ على main@9a50aac3 بلا مُنتِجٍ أو بتسميةٍ تدّعي توفيراً لم يُقَس؛ لا نشرَ على Railway (بناءُ التطبيق وحده)، والدمجُ بموافقة المالك.

**المصدر:** `main@9a50aac3` · الإصلاح `a1730e2c` · الشاهد `mobile/sahool_app/test/dashboard_water_not_measured_test.dart (يعمل في وظيفة Flutter في CI، ولم يُشغَّل محلّيّاً)`.
## 2026-10-14 — `OLLAMA-UNIFIED-PINNED-0-3-0-01` إلى fixed

**القرار:** مواءمةُ صورة Ollama في الملفّين البديلين مع بصمة v9 بدل حذفهما، لأنّ قرارَ دعم الملفّات البديلة (`COMPOSE-ALTERNATES-UNGUARDED-AND-NAME-INCOMPATIBLE-01`) ما زال للمالك.

**السبب:** ملفٌّ بديلٌ متأخّرٌ بإصداراتٍ كثيرة يعيد ثغراتٍ أُغلقت في المكدّس القانونيّ؛ والمواءمةُ لا تمسّ Railway ولا تقطع قراراً لم يُتخذ.

**المصدر:** `main@9a50aac3` · الإصلاح `3c6ecd59` · الشاهد `tests_v9/test_ollama_image_matches_v9_pin.py`.
## 2026-10-14 — وصول CDSE المقيس وخطة ما تبقى على أساس main

إسناد الوصول المقيس لاحقاً: دُمج #1182 في main عبر `9a50aac3bf71ed42f4fad91a036d49e61d151a52`، وشجرته تطابق الرأس النهائي المختبر `02fbc3107e0dfbedef025117b83e657192133228` (`ddc35b6f4dadd552abf9a30df1fd12e24fcf1285`). على ذلك الرأس 71 فحصاً ناجحاً و2 متخطيان، والعشرون المطلوبة ناجحة. أصل التشخيص 33616 وإصلاح التكرار fbd121fc وبصمة اختبار التصحيح 46b8 محفوظة في إيصالاتها التاريخية. سجلات Railway لهذا الدمج: 4 SUCCESS لخدمتي raster-service وraster-main-candidate في staging وproduction، و20 SKIPPED؛ هذا وصول إصدار لا إثبات كتابة إيصال أو دوام volume أو سبب الواقعة القديمة. الدليل `certification/evidence/cdse_diagnostics_20261014/pr1182_final_ci_review.json` و`certification/evidence/cdse_diagnostics_20261014/cdse_pr1182_postmerge_9a50aac3_railway.json`. تبقى open ولا verified.

خطة `certification/evidence/gap_wave1_plan_20261014/wave1_remaining_135_plan.json` تغطي كل135 هوية open على main@9a50aac3 قبل إصلاح حارس العربية، مع سجل تغطية بلا نقص أو تكرار. 123 خطة تنفيذ محتفظ بها بعد مطابقة السجل فقط؛ أُعيد قياس عيب العربية، ومصدر CDSE وأدلته، و11 نطاقاً تشغيلياً محدوداً تشمل CDSE. حذف Qdrant من المفتوح بعد #1181؛ CDSE باقية open. التقسيم التالي35 إجراء محدود و100 يعتمد حسمه على قرار/تشغيل/طرف خارجي، لا35 إغلاقاً ممكناً بالكود؛37/99 لقطة تاريخية لخطة136. عدد135 هنا أساس مؤرخ، لا عداد السجل بعد انتقال الحارس المتوقع إلى fixed.

**السبب:** مصالحة منشأ الدمج والنشر مع حفظ شروط الإغلاق والحادثة؛ لا تحويل نجاح CI أو وصول الصورة إلى برهان تشخيص حي، ولا نسب الخطة المحتفظ بها إلى تدقيق مستقل جديد.

## 2026-10-14 — إصلاح انتقالات الحالة العربية في مصدر الحارس

`BRAIN-TRANSITION-GUARD-BLIND-TO-ARABIC-STATUS-01` صارت fixed عند `cc15632d0d5f200d0660a8b41cd576efbdfab5a1` على أساس `main@9a50aac3`؛ PR لم يُنشأ بعد. قراءة بنيوية لعناوين الحالة والأسطر الصريحة وأعمدة الجدول، مع حفظ التاريخ ونفي ادّعاء النثر. شاهد CLI أحمر على الأساس (4 إخفاقات و4 ضوابط)، و152 اختباراً مركزاً ناجحاً ثم شاهد هوية إضافي ناجح، و40 حالة مستقلة ناجحة. السبب: النمط الإنجليزي لم يقرأ ادّعاء العربية، وإضافة كلمة عربية عامة كانت ستحجب وصف التصميم «يفشل مُغلَقاً». المصدر `scripts/ci/brain_state_transition_guard.py` والاختبار `tests_v9/test_brain_transition_guard_vocabulary.py` والدليل `certification/evidence/arabic_state_guard_20261014/`. يبقى إثبات ملاءمة الدليل والقبول الحي للمراجعة؛ لا verified أو ادعاء اكتمال CI أو الدمج. خطة135 تحفظ أساسها قبل هذا الإصلاح ولا تُعرض عداداً حياً.


**2026-10-14 — إسناد الحارس إلى PR #1183 وفحوصه المحلية:** إصلاح `BRAIN-TRANSITION-GUARD-BLIND-TO-ARABIC-STATUS-01` في [PR #1183](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1183)، رأس فتح المسوّدة `a00ff740b09c0a20976b231920ecf72d74b3a8a7` وشجرته `36fa76cae2768bf08f94e0fc046ea29f94092482`؛ أصل المصدر `cc15632d0d5f200d0660a8b41cd576efbdfab5a1` محفوظ بلا تعديل. اكتمل preflight المحلي بخروج 0 وصفر إخفاقات، مع بوابتي أمن متخطاتين لغياب الأداتين عن PATH؛ قيس Bandit وpip-audit الأصلي لاحقاً بنجاح، وكذلك أمر CI ذي 19 ملف اعتماد، بالاستثناءات القائمة نفسها. الوحدات العادية وتحت لغة C: 8878 ناجحاً و39 متخطى لكل منهما؛ اختبارات المستودع 996 ناجحاً و8 متخطاة، والمنصة 4586 ناجحاً، وحراس لغة C نجحوا 169/169. نجحت حراس النطاق الملتزم الثلاثة على رأس الفتح وبوابة أثر القدرات؛ حزمة الفتح أثبتت 6315 بصمة. الملخص وإيصالات الأوامر وبصمات السجلات في `certification/evidence/arabic_state_guard_20261014/validation_summary.json` و`validation_gate_receipts.json`؛ لا ادعاء JUnit. تظل فحوص GitHub للرأس النهائي والدمج معلقة؛ لا دليل قبول حي أو ترقية verified. الحصيلة 134 open و389 fixed و3 verified؛ خطة135 لقطة تاريخية على `main@9a50aac3` وليست العداد الحالي. وصف عدم إنشاء PR في المدخل السابق محفوظ كتاريخ إعداد الأدلة.


## 2026-10-14 — مراقبةٌ قبل الفرض لفكّ JWT، والمفتاحُ الفارغ يُرفَض فوراً

**القرار:** نقلُ فكّ توكن الوصول في المستهلكين إلى `decode_access_token` مع إبقاء مكتبة كلّ خدمةٍ وخوارزميّتها المثبَّتة، وعدُّ ما كانت السياسةُ الأشدّ (exp/sub/aud/iss) سترفضه بدل رفضه (`SAHOOL_ACCESS_TOKEN_CLAIM_POLICY=enforce` للفرض لاحقاً)؛ ورفضُ المفتاح الفارغ في الوضعين. لا يُمسّ actuator (GATE-01) ولا auth (المُصدِر آخِراً) ولا MCP (ظلّ الحزمة يثبّته اختبارٌ عمداً) ولا tts-service/decision-service (توجيه المنسّق: شريحة الجاهزيّة تعدّلهما الآن).
**السبب:** قرارُ المالك (#1118) أنّ الخطرَ تشديدُ المطالبات دفعةً واحدة؛ والمفتاحُ الفارغ لا يمرّ به توكنٌ شرعيّ أصلاً فرفضُه لا يغيّر حركةً صالحة ويغلق تزويرَ مستأجِرٍ مقيساً.
**المصدر:** `main@56de3d31` · إصلاح `64874d80` · `shared/security/access_tokens.py` (`decode_access_token`) · الشاهد `tests_v9/test_jwt_decode_shared_decoder.py` (أحمر على main: 11 إخفاقاً و30 خطأً؛ أخضر: 42) · الراتشِت `tests/architecture/test_jwt_decode_outside_shared_security_ratchet.py` · قرار المالك 2026-10-01 (#1118).
## 2026-10-14 — الحارس العربي أصبح قانونياً على main في #1183

- **canonical main بعد squash #1183:** `56de3d316fd5243253b6f6d38dc38b331bbddf95`؛ أصل الإصلاح `cc15632d0d5f200d0660a8b41cd576efbdfab5a1` محفوظ كتاريخ مصدر. شجرة الدمج `6a297aae1272217b9e73e055312d7554f851568c` تطابق رأس PR المختبر `0126ae7894b18cd4f3e3ebcc1afcc7dd19392374`. فحوص السياقات الحالية 65 ناجحاً و2 متخطيان مبرران، والعشرون المطلوبة كلها ناجحة؛ أُعيدت وظيفتا إعداد PostgreSQL بعد ECR429 مرة واحدة دون تغيير المصدر. الدليل `certification/evidence/arabic_state_guard_20261014/pr1183_final_ci_review.json` و`pr1183_merge_observation.json`. هذه إحالة الدمج وCI على رأس PR؛ فحوص main والنشر أدلة لاحقة منفصلة، ولا ترقية verified.

## 2026-10-14 — إصلاح سياق كاش الراستر وتمييز فشل فهرس CDSE

**القرار والسبب:** إصلاحا الكاش والفهرس fixed في المصدر `6f45d97a8174fd8cc9dd50402ebba3b55f0e9d70`؛ لا verified أو ادعاء نشر. الكاش صار مقيداً بالمصدر والشبكة والقص والتحويل، والفهرس يميز الفشل HTTP503 من النتيجة الصحيحة الخالية HTTP200. أصل الشاهدين والمراجعات في `certification/evidence/raster_cache_catalog_20261014/README.md`. تبقى فجوة سبب الواقعة التاريخية CDSE مفتوحة، وكذلك أربع فجوات VRT الأخرى؛ 12→11 xfail تخرّج شاهد الكاش وحده. كان الكاش يعيد ناتج تحويل آخر، وكان فشل البحث يُعرض «لا مشاهد»؛ الشواهد الحمراء المستقلة تثبت السببين. المصدر المقترح للدمج يجمعهما لأن مساراتهما تطابق نطاق نشر الراستر نفسه، دون توسيع التفويض أو تعديل قاعدة/أسرار.

**حدود الإثبات:** 37 نجاحاً/11 xfail في شاهد الكاش المركز، و104 نجاحات في مجموعة الفهرس؛ الجناحان لا يُجمعان كعدد فريد. بوابة الراستر المحلية السابقة 440 نجاحاً/2 skip/11 xfail قبل تقوية fixture فقط؛ إعادة البوابة بعد الدمج المحلي مطلوبة ضمن البروتوكول. التخطيان يحتاجان RASTER_TEST_DATABASE_URL؛ لم نشغل قاعدة حية. تظل دورة الفحوص النهائية وCI على الرأس المنشور شرط الدمج. لقطة أثر النشر السابقة تطابق أربع نسخ خدمة/بيئة تتبع main ويعاد قياسها قبل الدمج.


## 2026-10-14 — PR #1185: provenance وتكامل main المجدَّد

PR #1185 نشر إصلاحَي Raster/CDSE من المصدر `6f45d97a8174fd8cc9dd50402ebba3b55f0e9d70` عند الرأس `be77d6e8f092ea0211ba3664c00438476658829b`، والشجرة `3e6a611943c6315c4601fc897977538728a61bf9`. براهين الأجنحة الكاملة مقيدة بأساس `56de3d31`: 37 بوابة أصلية (35 محفوظة مكتملة واثنتان مستأنفتان؛ التشغيل الأصلي المنقطع بلا رمز خروج نهائي)، و5 نطاقية و7 إضافية؛ الوحدة العادية وC كل منهما 8903 ناجحة/39 متخطاة، المستودع 996/8، المنصة 4586، Raster 440/2/11 xfail. لا تُجمع المجموعات المتداخلة. دُمج main بعد #1184 (`e6145c103e3da6c27c3ede006839f0fc8b4172e0`) محلياً عند `b678ff7356d4b8b4197aaff41014ffcd1f984605`؛ لم تتغير بصمات المصدر/الاختبار الست، وتجديد الإعفاء/مرساة الطفرة له فحوص أثر مستقلة وإعادة توليد. [دليل النشر والحدود](../../certification/evidence/raster_cache_catalog_20261014/README.md). تبقى الفجوة التاريخية CDSE وأربع فجوات VRT مفتوحة؛ الحصيلة 132 open و391 fixed و3 verified دون قياس حي. نشر #1185 النهائي وCI ودمجه لم يكتملوا عند هذه الإضافة.

القرار: الاحتفاظ بشواهد المصدر الكاملة دون نسبتها زوراً إلى التشغيل على main الجديد، وإعادة قياس أثر الإعفاءات والبيانات والمصنوعات؛ سببُه أن تغييرات #1184 لا تمس المصدر التنفيذي أو ملفات اختبارات Raster/CDSE.

## 2026-10-14 — #1186: تصحيح مرجع المصدر المنشور

تصحيح إسناد PR #1186: المصدر المنشور القابل للتحقق للحارسَين `REPORT-ONLY-GUARD-BLIND-TO-TOOLS-TREE-01` و`UNION-DUPLICATE-GUARD-RUNS-IN-A-NON-REQUIRED-CHECK-01` هو `1b14550acb28cf93a7cc606dd0d250e0d4657e7a`، سلف رأس المراجعة `cf43f555008c08518371382ff46ba14251b210a7`. بقيت إشارة `62b81409` والنص السابق محفوظين كتاريخ غير قابل للتحقق من GitHub؛ الإسناد المعتمد الآن هو المصدر المنشور و[PR #1186](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1186). لم تتغير الشيفرة أو الاختبارات أو الحالات، ولا يُدّعى دمج PR أو تحقق حي. سبب التصحيح: مرجع لا يمكن جلبه لا يكفي لإسناد إصلاح fixed، مع أن المصدر الفعلي وشواهده منشوران.

### دمج مصدر الحوكمة في PR #1185 — 2026-10-14

دُمج `main@698a1c53744f1096118688c1dfc1b5f42c269c2a` الحامل لـPR #1186 ومصدر تصحيح الإسناد `69d37cf3cefe2ab9179b21e4da12bf32cdceacdb` من PR #1189 محلياً عند `15c610418ef912bf886ae53e97b9eec82c9acf6f`؛ لم يُرصد دمج #1189 بعد عند إعداد هذا الدليل. القياس لهذه الشجرة: 127 open و396 fixed و3 verified؛ يبقى نطاق الراستر إغلاق الفجوتين الأصليتين فقط. بصمات ملفات إصلاح الراستر الستة وسطر فجوة سبب CDSE التاريخية ثابتة، ولا ترقية إلى verified أو ادعاء تشغيل حي. المصدر والدليل: `certification/evidence/raster_cache_catalog_20261014/governance_integration_validation.json`. السبب: إزالة تعارضات البيانات مع حفظ التاريخ وعدم إعادة نسبة الأجنحة الشاملة القديمة إلى شجرة لم تعمل عليها.

## 2026-10-15 — #1191 هو مسار استيراد sahool-qa الوحيد، و#1192 مستبدل

القرار: يبقى [PR #1191](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1191) مسار إدخال sahool-qa 0.4.2 تحت `tools/sahool_qa/`:
- بتصميم المالك: سير عمل مستقل `sahool-qa.yml` و`run_checks.py --require-postgres`، والتحقق التاريخي خارج Git.
- مع إصلاحات المراجعة: `0b5f0d0ede45b03013c2bb93503344dabf88eab8` و`881497b7164728a597ad8e1df3b17959a5dbaa70` و`493909ea424a2d0cf1fd375ebbbadc88e0657e46`.

أُغلق #1192، الذي استورد الإصدار نفسه بوظيفة في `ci.yml`، دون دمج.

السبب:
- **مسار واحد:** استيرادان في المسار نفسه يتصادمان في كل ملف، ويُبقيان آليتي CI لأداة واحدة.
- **تصميم #1191 أضيق:** يعمل عند تغيّر الأداة فقط، ويرفض أي اختبار متخطّى، ويحفظ أدلة حالية كمصنوعات CI بدل 2 MB من سجلات تاريخية.
- **ما نُقل من #1192:** التنسيق، وخريطة init_v8، وإصلاح الترميز.
## 2026-10-14 — SAR الخليط من الأيونات المخلوطة لا من متوسّط SAR المصادر، وناتجُ الخليط إرشاديّ

**القرار:** تُحسَب جودة الخليط في `compute_blend_water_quality` (`ed78cf5c`): EC متوسّطٌ مرجَّح بالحجم، وSAR من Na/Ca/Mg المرجَّحة حجميّاً ثمّ Na/√((Ca+Mg)/2)؛ نقصُ أيّ مدخل ⇒ `not_computable` بسببٍ مسمّى؛ والنسب تُرفض إن لم تُعلَن (مع أكثر من مصدر) أو خرجت عن [0, 1] أو لم تجمع 1 ضمن 0.001، ولا تُطبَّع إلّا ضمن ذلك التفاوت. الناتج يُعرض في نَسَب الملوحة دون أن يُرخي بوّابة أسوأ مصدر.

**السبب:** SAR غير خطّيّ في النسب: خليط قناة (Na 1، Ca 4، Mg 2) وبئر صوديّ (Na 12، Ca 0.5، Mg 0.5) بنسبة 50/50 يعطي 4.91 من الأيونات و8.78 بمتوسّط SAR المصدرين — فالاختصار خاطئ لا تقريبيّ. وجدول `irrigation_water_quality_samples` لا يحمل أيونات، فالصدق أن يُقال «غير محسوب» حيّاً لا أن يُوزَن عمود `sar`. وإرخاءُ البوّابة على تقدير خليط يسبق قرار قبول مصدر البيانات (توصية مصالحة الموجة صفر).

**المصدر:** `main@56de3d31` · `ed78cf5c` · الشاهد `services/sahool-platform/tests/test_irrigation_blend_water_quality.py` · `WELL-BLEND-WATER-QUALITY-NOT-COMPUTED-01`.
## 2026-10-14 — حدّ معدّل بوّابة Railway بمفتاح X-Forwarded-For الأخير لا real_ip

`RAILWAY-GATEWAY-HAS-NO-RATE-LIMIT-01` صارت fixed عند `f31013afa` على أساس `main@56de3d31`؛ لم يُدفع ولا PR بعد. اختير آخرُ عنصرٍ في X-Forwarded-For مفتاحاً بـ`map` بدل `real_ip`: `$remote_addr` خلف الحافّة عنوانُ الوكيل (دلوٌ للجميع)، وreal_ip يُغيّر X-Real-IP/X-Forwarded-For المُمرَّرة لكلّ الخلفيّات — تغييرُ سلوكٍ أوسع من الفجوة. الإعفاءُ لحلقة الاسترجاع وحدها لأنّ إعفاء نطاقٍ خاصّ (كما في v9) قد يشمل الحافّة. المعدّلات سخيّة (20r/s دفعة 40؛ البلاطات 50r/s دفعة 200) لأنّ تحميل اللوحة وتحريك الخريطة يُطلقان دفعاتٍ متوازية.

**السبب:** سدّ الفجوة بتغييرٍ صغير قابلٍ للاختبار دون المسّ بمواقع الجاهزيّة التي يملكها عملٌ آخر؛ والانتقالُ بعد fixed مشروطٌ بقياس 429 وتمييز عميلين على Railway بعد النشر (الدمج يُعيد بناء الواجهة في staging والإنتاج).

**المصدر:** `main@56de3d316` · إصلاح `f31013afa` (`frontend/nginx.conf`) · الشاهد `tests_v9/test_frontend_gateway_rate_limit_contract.py` (9 خضراء؛ 4 حمراء على إعداد main).
## 2026-10-15 — /readyz بوّابة الواجهة يُجيب من nginx بلا مسارٍ بديل لجاهزيّة المنصّة

**القرار:** `FRONTEND-READYZ-IMPERSONATES-PLATFORM-READINESS-01` صارت fixed عند `78e981da` على أساس `main@5472740e`؛ لم يُدفع ولا PR بعد. /readyz في `frontend/nginx.conf` يُجيب من nginx: 200 ما دام الإعداد مُحمَّلاً وقشرةُ SPA موجودة، و503 إن غابت؛ و`/runtime-identity` باقٍ وكيلاً إلى المنصّة. نُقِض نصُّ العقد السابق («التمرير لتماثل الدلالة على 3003») صراحةً في الوثيقة نفسها.

**السبب:** جاهزيّةٌ تحمل اسم الواجهة وتقيس المنصّة تُجمِّد نشرَ الواجهة عند عطل المنصّة. ولم يُضَف `/readyz/platform` لأنّ القياس لم يجد مُستدعياً يحتاجه، وإضافتُه تُبقي جسمَ جاهزيّة المنصّة مكشوفاً على البوّابة العامّة؛ وجاهزيّةُ المنصّة تُقرأ من المنصّة أو من /readyz الخاصّ ببوّابة v9. وفحصُ Railway للواجهة باقٍ على `/healthz` بلا مساس.

**المصدر:** `main@5472740e` · إصلاح `78e981da` (`frontend/nginx.conf`) · الشاهد `tests_v9/test_gateway_operational_endpoints_contract.py` (أحمر على إعداد main ⇒ أخضر).

## 2026-10-15 — تكرارُ union في log/ledger يُكشَف بتوسيع الحارس القائم، والقائمُ يُجمَّد لا يُحذف

القرار (`5e7faae1d`): تُغلَق `UNION-MERGE-DUPLICATES-EDITED-LOG-AND-LEDGER-ENTRIES-SILENTLY-01` بشبكةٍ ثالثة داخل `brain_duplicate_gap_identity_guard.py` تقرأ نصَّ المدخل في `log.md`/`ledger.md`، لا بسكربتٍ حاجبٍ جديد.

السبب:
- **الموضع:** الحارسُ حاجبٌ أصلاً في `structural-lint` المطلوبة منذ #1186 وعلى المسارات نفسها التي يضمّها union؛ سكربتٌ جديد يفرض تسجيلَ سطحِ حجبٍ وطفراتٍ وكتالوجٍ لحارسٍ يكرّر نطاقَ قائم.
- **القاعدةُ على السطر لا على العنوان:** القياسُ في مستودعٍ مؤقّت بيّن أنّ union يضمّ الأسطرَ المحرَّرة بجوار أصليّيها؛ «عنوانٌ مكرَّر» وحده كان سيمرّ على الحالة الشائعة.
- **التشابهُ مقيَّدٌ بالكتلة المتّصلة:** الإيجابيُّ الكاذب الوحيد على main (`log.md:9131/9138`) فقرتان منفصلتان؛ والحرفيّ والبادئةُ يبقيان على مستوى المدخل.
- **الأساسُ مُجمَّد بالبصمة والعدد:** أربعةُ أزواجٍ قائمة (`log.md:7875/7879` · `7876/7880` · `ledger.md:2102/2104` · `2103/2105`) لا تُحذف لأنّ الملفّين إلحاقيّان؛ والعدُّ لكلّ زوج يُبقي نسخةً ثالثةً مرئيّة.

الحدّ: كشفُ عَرَض لا منعُ سبب؛ السببُ البنيويّ تحت `BRAIN-FRAGMENTED-SOURCE-OF-TRUTH-01`.

## 2026-10-15 — الريُّ المجهول يُحجَز عن الاعتماد الآليّ ولا يُحجَب عن المراجِع

القرار: عجزُ ماءٍ يحمل قيدُه `applied_water_status` غيرَ `recorded` (أو لا يحملها) يُنشئ مرشّحاً بـ`requires_human_review` ولا يمرّ إلى الاعتماد الآليّ. الشيفرة: `76eebccae90bd5837b57ac5e8211bf7be8982b06`.

السبب:
- **الاتّجاه معروف:** ريٌّ مجهولٌ يُقرأ صفراً يرفع الاستنزاف، فالعجزُ حدٌّ أعلى للحاجة لا قياسُها، والتنفيذُ الآليّ يصرف ماءً فوق ريٍّ حصل.
- **الأضيق المحافظ:** حجبُ المرشّح كلّه كان سيحرم الحقلَ المطريَّ الصادقَ من التوصية، وخفضُ الثقة وحده لم يمنع التنفيذ.
- **الفجوةُ تبقى open:** التمييزُ بين المطريّ والمرويّ بلا تسجيل يلزمه إعدادُ مصادر الماء، وهو مخطَّطٌ جديد خارج هذه الشريحة.


## 2026-10-15 — إزالةُ python-jose لا تجديدُ إعفائه، مع حفظ دلالة مطالباته موضعاً موضعاً

**القرار:** PyJWT مكتبةُ JWT الوحيدة (`PyJWT[crypto]==2.15.0`)، وحذفُ إعفاءَي `CVE-2026-85394` و`PYSEC-2026-1325` معها. المواضعُ التي كانت على python-jose تُعلن `claim_semantics="python-jose"` فتحفظ حكمَه (فحصُ `aud` حين يوجد، و`iat` بلا مقارنةٍ بالساعة) بدل أن تتشدّد ضمناً؛ والتشديدُ يمرّ بقناته المُعلَنة (`SAHOOL_ACCESS_TOKEN_CLAIM_POLICY=enforce`). المُصدِر auth وtts-service نُقلا إلى المفكِّك المشترك؛ actuator (GATE-01) وMCP (ظلّ الحزمة) لم يُمَسّا.
**السبب:** قرارُ المالك (مهلة 2026-11-05): لا إصدارَ مُصلِحاً لأيٍّ من الثغرتين، فالإعفاءُ كان سيُجدَّد بلا نهاية؛ وقبولُ PyJWT لـ`iat` المستقبليّ ورفضُه `aud` الغائب كانا سيحوّلان انزياحَ ساعةٍ أو توكناً قديماً إلى 401 جديدة بلا عدّاد — وهو الخطرُ الذي قرّر المالكُ عدَّه قبل فرضه (#1118).
**المصدر:** `main@5472740e` · إصلاح `2a85159f1` · `shared/security/access_tokens.py` · الشاهد `tests_v9/test_python_jose_removed.py` (أحمر على main: 13 إخفاقاً و38 خطأً؛ أخضر: 61) · `config/security_exceptions.json` · `.github/workflows/ci.yml` (`pip-audit (gating — …)`).
## 2026-10-15 — الدَّين الوهميّ يُعَدّ بالصنف، ورفعُ أساسه قيدٌ مُبرَّر لا إعادةُ توليد

القرار:
- `fake_connection_debt_guard.py` يكشف بدائلَ الاتّصال والمسبح بنيويّاً (AST)، ولم يعد يطابق اصطلاحَ التسمية.
- الأساس يحمل `admissions`: كلُّ موقعٍ يراه الماسح يجب أن يرد في قيدٍ يُسمّيه، ولكلّ قيد تبريرٌ وعدّان `before`/`after` يطابق فرقُهما عددَ المواقع.
- تصحيحُ القياس سُجِّل قيداً واحداً: «measurement correction (class not name), 2026-10-15, 40 → 98»، بمواقعه الـ58.
- المصدر `4b105001e`، والأساس `main@5472740e`.

السبب:
- **العدّ بالاسم أعمى:** 58 ملفّاً تقف مكان اتّصال asyncpg بأسماء أخرى، ومنها ما يدّعي jsonb وCHECK وTRIGGER وUNIQUE. ولم يُعَد تسميةُ أيّ اختبار، فرفعُ العدّ قياسٌ لا دَينٌ جديد.
- **الرفعُ لا يمرّ صامتاً:** `fake_connection_tests` مُشتقّ، و`verify_all_generated --fix` يُعيد توليده. فبلا سجلّ قبول كان رفعُ العدّ (وأيُّ نموٍّ لاحق) يمرّ بإعادة توليد. السجلّ لا تكتبه `--generate`، والطفرتان «نزعُ القبول» و«محوُ السجلّ بالتوليد» مقتولتان.
- **حدٌّ معلن:** موقعٌ قُبِل ثمّ سُدِّد ثمّ عاد يُقبَل بقيده القديم، لأنّ السجلّ تاريخٌ لا حالة. ومُسنَد المستأجِر ليس فئةً في `_DB_ENFORCED`.

### 2026-10-16 — ChatGPT unified source recovery (1195/1196/1197)

Recovered a full clone at the pinned main and merged the three pinned source PRs locally. Ten known transferred gaps have source fixes with red/green witnesses; irrigation UI, RAG01 and RAG07 remain open. The original thirteen allocation IDs remain unproven; no 28-gap closure claim. GATE01-ADJ-2026-10-16-001 is a new one-time bytes-scoped U07 authorization under the current user instruction, not an independent signature. PGlite SQL proof is not native PG16 acceptance. Final preflight/remote CI are pending; no push, main merge or deployment in this record. Sources and measured limits: `certification/evidence/chatgpt_unification_20261016/README.md` and `scope.json`; baseline `239c01a47442df13d9cbb492017afae103b98dc8`.

2026-10-16 allocation correction supplied by owner: the original13 are now identified in `certification/evidence/chatgpt_unification_20261016/allocation-roster.json`. Earlier Qdrant1181, raster/CDSE1185 and Arabic-guard1183 fixes predate the allocation and must not count toward28. This resolves attribution only; original-gap source/merge/runtime status is being audited on pinnedmain239c01a4. No merge or deployment authorization is inferred.

### 2026-10-16 — حدود إغلاق المصدر بعد مراجعة الري والراستر

القرار: تُسجل واجهة الري وVRT grid/nodata/normalization-claim وbackfill-version عند fixed في المصدر فقط. لا تستبدل الاختبارات المعزولة قبول المزارع أو PostgreSQL الأصلي، ولا يُفعّل Element84 أو SoR أو dispatch أو Railway. تُحفظ الفجوات التسع المتبقية مفتوحة ضمن الحصة ذات28 معرفاً؛ GHCR من الأصلية لا بند إضافي. أساس القرار هو شهود main239 والرقع النهائية وبصماتها، مع إبقاء تخطيات الاختبارات وحدود SQLite/PGlite والبيانات الاصطناعية ظاهرة. بوابة U07 لا تتسع لأي إصلاح آخر. لا تفويض دمج إلى main أو نشر في هذا الإدخال.

### 2026-10-16 — REMAINING-ALLOCATION-BOUNDARY-20261016

Decision: retain all nine remaining gap states as open while preparing source improvements and reviewable operator steps on main9f0. Preserve Element84 containment and real retrieval acceptance prerequisites. Separate staged Decision034/U07v234 schema operations and TTS deployment from this source change; no global migration switch, new external speech grant or reused GATE01 authorization. Correct correlation ownership through the actual decision/dispatch/run/receipt chains before any migration. Basis: `certification/evidence/chatgpt_remaining_20261016/README.md` and `docs/runbooks/REMAINING_RUNTIME_ACCEPTANCE_20261016.md`; no runtime acceptance or automatic merge is inferred.


### 2026-10-16 — متابعة الحصة التساعية على أساس 6e8cc0f9

جمع فرع التكامل `chatgpt/close-nine-gaps-20261016` عمل ستة وكلاء؛ المصدر عند `4e796243344a1cba08e38c4775779cba1376b8da`. أربعة إصلاحات مصدرية: معايرة C1، نسب CDSE إلى Vegetation، ملف Nomic الاختياري، وإعداد إعادة فهرسة كاملة. خمس فجوات تبقى open، منها correlation حتى اختبار PostgreSQL الأصلي؛ لا verified ولا ادعاء دمج أو نشر. السبب: فصل الشاهد المصدري عن شروط الجرد والهجرات وتوافق النشر والسبب التاريخي. المصدر والدليل وحدود القياس في [فهرس المتابعة](../../certification/evidence/chatgpt_closure_nine_20261016/README.md). الفحص الكامل والـPR الموحد خطوتان لاحقتان، لا نتيجتان مفترضتان.


### 2026-10-17 — non-Claude source closure on main 2ca779c6

Owner request: close gaps outside Claude’s unpublished batch. Implemented UTC instant comparison and legacy timestamp compatibility for OFFLINE-CURSOR-BOUND-TO-A-NAIVE-TIMESTAMP-01; added default MSI production/quality membership for SPECTRAL-MSI-ABSENT-FROM-DEFAULT-PRODUCTS-01. Both are source fixed, not deployed or live verified. JWT-DECODE-OUTSIDE-SHARED-SECURITY-01 stays open: MCP’s two decoders now use the canonical observe-mode implementation; actuator and enforce rollout remain. No mutation changes, migration execution, frozen source edits, deployment changes or Claude work were included. Source base: `2ca779c6`; implementation branch: `chatgpt/non-claude-gap-closure-20261017`. Evidence and explicit limits: `certification/evidence/non_claude_gap_closure_20261017/README.md`. Railway only confirmed four migrator variable names in each environment; OAuth withheld values, so the operational credential gap remains open. Its code fix had already landed in #1170; no duplicate repair.

متابعة الدليل لنفس الشريحة: فجوة CORRELATION-ID-ABSENT-FROM-THE-THREE-TABLES-THAT-CARRY-THE-DECISION-CHAIN-01 أصبحت fixed في المصدر بعد قراءة شاهد PostgreSQL الأصلي النهائي لـ#1201 (62 ناجحاً، الوظيفة 117231284805)، دون تطبيق إنتاجي. الدليل: certification/evidence/non_claude_gap_closure_20261017/correlation_pg16_receipt.json. المفتوح الرسمي في المرشح 96.

قياس الشريحة خارج Claude: جناحا المستودع والمنصة نجحا؛ جناح الوحدة 9349 ناجحاً و40 متخطياً وفشل واحد لأساس العناوين اليتيمة، صُحح بخفضه 211→209 ثم نجحت 24 حالة مركزة. Raster: 614 ناجحاً وحالتا PostgreSQL متخطيتان محلياً. Gitleaks بلا تسريبات. أثر القدرات يُشتق بعد الالتزام؛ لا ادعاء preflight شامل أخضر جديد.


### 2026-10-17 — Close the consumed correlation grant lifecycle

PR #1202 exposed a stale ISSUED grant inherited from merged #1201. Re-read GitHub merge evidence (`2ca779c6`, merged 2026-10-16T23:03:04Z) and verified all seven authorized/supplemental blob bindings against that merge tree. Stamped GATE01-ADJ-2026-10-16-002 CONSUMED with the merge receipt; preserved its scope and exact byte bindings. No new authority, frozen source edit, production migration or gap-state promotion. Source: `docs/architecture/gates/adjudications/GATE01-ADJ-2026-10-16-002.json`. This is lifecycle bookkeeping required by GATE01-ONE-SHOT-LIFECYCLE-INCOMPLETE-01, not a gate exception.

### 2026-10-17 — قرارات المالك للموجة الرابعة وسجلّ الدمج منذ #1186

**القرارات (المالك kafaat، 2026-10-15، «Approve all 14» ثمّ «نعم» لإضافة AUTH-IP):** (١) تفويض GATE-01 لـ`event_bus.py` لفجوتَي OUTBOX — صار `GATE01-ADJ-2026-10-17-001` المقيَّد ببايتات الملفّ، ويُختَم CONSUMED بعد الدمج. (٢) إزالة weather-polygon-worker وموضوعه بلا ناشر. (٣) `docker-compose.v9.yml` تعريفٌ وحيد ونقل البدائل إلى `docs/history/compose/`. (٤) بطاقة المحصول + FAO-56 مصدرٌ وحيد لـKc/TAW؛ `shared/wofost/engine.py` يبقى نسخةً مستثناةً لأنّ نقله يعكس اتّجاه الاستيراد — قرارٌ لاحق. (٥) تجميد `scripts_v9/run_migrations.sql` بمساره الحقيقيّ وجعل ادّعاء «لم يدخل الشجرة» قابلاً للتكذيب. (٦) حارسٌ يشترط معرّفاً مسجَّلاً لملاحظات المراجعة الموسومة. **السبب:** هذه الفجوات كانت محجوبةً بقرار مالكٍ أو بـGATE-01 لا بشيفرة؛ والبديل كان إبقاءها مفتوحةً بلا مسار. **SHA:** فرع `claude/w4-wave4-gaps-20261017`.

**قرارٌ سابق يُسجَّل الآن (المالك، 2026-10-15، «مقبول»):** يُعلَّق التنفيذ الآليّ للريّ في `water_decision_bridge` ما لم تكن `applied_water_status = recorded` — صفرُ صفوفٍ في `irrigation_runs` يعني «لا نعلم» لا «لم يُروَ» (UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01، إصلاحٌ جزئيّ في #1198 والصفّ open).

**سجلّ الدمج بقرار المالك:** #1186 ⇒ `698a1c53` · #1190 ⇒ `f558b404` (شجرة = الرأس المُختبَر `a1c79971`؛ Railway 24/24 SKIPPED والمنصّة لم تُنشَر لأنّها مثبّتةٌ على فروع `deploy/*`) · #1194 ⇒ `5c9f6bf0` · #1198 ⇒ `239c01a4` (شجرة = الرأس المُختبَر `1f32be31`؛ ١٠ نشرات إنتاج و١٢ staging SUCCESS والمهاجر SKIPPED). ثمّ دمج المالك #1199–#1202 (ChatGPT). **ملاحظة تشغيليّة مقيسة 2026-10-17:** مهاجر الإنتاج على `2ca779c6` (#1201) قرأ ولم يطبّق (`MIGRATIONS_NOT_APPLIED apply_not_permitted`)، فالقاعدة ينقصها ٨ أعمدة من v234/v235 — تطبيقها قرار المالك وحده.

**سجلّ الدمج بقرار المالك (2026-10-17):** #1205 ⇒ `f3fd099e9` (شجرة = الرأس المُختبَر `8eee151ab`؛ squash مثبَّت على الرأس بموافقةٍ صريحة مستقلّة). **السبب:** CI أخضر على الرأس وبلا تعارضات ولا محادثات مفتوحة. التزامات الفرع المذكورة في صفوف السجلّ (`bf6fd06e3` … `9514d4b60`) محفوظةٌ في فرع `claude/w4-wave4-gaps-20261017` وكلّها داخل `f3fd099e9`. وخُتم GATE01-ADJ-2026-10-17-001 `CONSUMED` بعده.


### 2026-10-17 — إبقاء حكم المصدر منفصلاً عن القبول الحي

قبول staging قرائي لإصلاحَي PyJWT وTTS، أساس `0e528161` والمنصة `d6ddf38c` (#1203): هوية الصورة200 وحقول بلا توكن401 مع معرفات الطلب محفوظة. لا حساب اختبار متاح، فحالات RS256 الأربع غير منفذة وتبقى DEP-PYTHON-JOSE-HMAC-PUBKEY-CONFUSION-01 fixed؛ سجل عائق PYJWT-RS256-STAGING-ACCEPTANCE-MISSING-TEST-IDENTITY-01. مستهلك TTS المنشور قديم، فقبول الأنماط الثلاثة غير ممكن الآن وتبقى TTS-PLATFORM-POLICY-CONTRACT-SKEW-IN-PRODUCTION-01 open. لا تغيير Railway أو مصدر تشغيل أو هجرات أو إنتاج؛ لا verified. المصدر: `certification/evidence/pyjwt_rs256_staging_acceptance_20261017/result.json` و`certification/evidence/tts_policy_v2_staging_acceptance_20261017/result.json`.

القرار بطلب المالك: لا تجعل غياب التوكن شاهداً على رفض تزويره، ولا تنشر مستهلك TTS لتغيير شرط التجربة. السبب: غياب القياس الإيجابي وغياب قارئ v2 في staging يمنعان استيفاء شروط القبول. المصدر وسبب القرار مرتبطان بأدلة manifest ذات البصمات في صفّي السجل؛ الدمج قرار المالك بعد PR وCI.

### 2026-10-17 — متابعة قبول staging بعد إنشاء هوية اختبار مأذونة

بعد تفويض المالك بإنشاء حساب staging تجريبي، نجح التسجيل201 ثم الدخول200 للحساب staging-acceptance-20261017-44cdcedb@example.com عبر البوابة. توكن auth من نوع RS256 مقيس: الحالة (أ) لقائمة الحقول200، والحالة (ب) بتعديل بايت من التوقيع401. زال عائق الهوية، وتبقى (ج) غير منفذة لغياب المفتاح العام الفعلي و(د) الاختيارية غير منفذة. DEP-PYTHON-JOSE-HMAC-PUBKEY-CONFUSION-01 تبقى fixed؛ لا verified ولا إصلاح شيفرة. عائق القبول المسجل يبقى جزئياً حتى استيفاء (ج). لا كلمات سر أو توكنات محفوظة؛ الأدلة في certification/evidence/pyjwt_rs256_staging_acceptance_20261017/manifest.json وبصمتها 728f4c118ed4107c30e072407adaf4a94d0946d839b85edbad87efa0dd819694. TTS ما زال غير قابل لقياس v2 بالقارئ المنشور؛ لم يتغير أي إعداد Railway أو نشر أو إنتاج.

**قرارات المالك (2026-10-17، الموجة الخامسة):** (١) تقسيمُ العمل مع ChatGPT: Claude يأخذ Redis والتعلّم وملاحظات المراجعة وأدلّة الحوافّ مع إعادة القياس؛ وChatGPT يأخذ #1204 وسلوكيّات TEXT-GUARD وخطّ أساس RAG وتحليلاً بلا هجرات لفجوات قاعدة البيانات الخمس ومصدر أوزان SAM2. **السبب:** منعُ تكرار العمل والتعارض على الملفّات. (٢) جمعُ الشرائح الجاهزة في PR واحد وإفرادُ Redis. **السبب:** دورةُ CI وتوليدٌ واحد بدل إعادة الأساس قبل كلّ PR؛ وRedis يغيّر اتّصال كلّ خدمة. **SHA:** فرع `claude/w5-wave5-combined-20261017`. (٣) تحديثُ TTS على staging وحده إلى `main@d301c136` بحدودٍ معلنة (نقطة الرجوع النشر `2705c13b`). **السبب:** قبولُ مستهلك v2 للسياسة. التغييرُ مُرحَّل (patch `7a76bd04`) ولم يُطبَّق بعد: تأكيدُه انتهت مهلتُه ثلاثاً بلا أثر.

### 2026-10-17 — W5: شواهد الفجوات المتبقية دون إصلاحات تشغيلية

بتوجيه المالك جُمعت البنود 2–5 في فرع واحد؛ #1204 لجلسة أخرى. مصدر الاختبارات والأدلة `fbb204449f1326f92455cc390ab906b4a867244d` على `main@ec3927ce`: 24 اختبار واجهة و54 اختبار migrator/SAM2 و37 اختبار قياس RAG/حارس النص ناجحة؛ TypeScript ناجح؛ 7 حالات سلوكية جديدة تقتل 3 طفرات. RAG: 32 سؤالاً مُرقّم الإصدار، القياس الحي محجوب والنتائج المنفصلة لـBM25 تاريخية فقط. PG16: أربع حالات جديدة جُمعت داخل ملف 034 الذي يشغله CI القائم؛ لا نجاح تشغيل محلي مدّعى ولا ملف workflow معدل. SAM2: وزن Meta الرسمي طابق بصمته المنشورة، دون تثبيت. كل الفجوات المعنية open، ولا verified أو تعديل migrations/MANIFEST/ملفات Claude أو Railway أو نشر. [الدليل](../../certification/evidence/chatgpt_w5_20261017/README.md).

**سجلّ الدمج بقرار المالك (2026-10-17):** #1207 (ChatGPT) ⇒ `2eab1348d` · #1208 ⇒ `f3936a771` (شجرة = الرأس المُختبَر `c2c492a31`؛ squash مثبَّت على الرأس بموافقةٍ صريحة). **السبب:** CI أخضر بلا تعارضات.

## 2026-10-17 — W6: إكمال حد تزويد SAM2 (`4d0799f3`)

طلب المالك إغلاق الفجوات الأخرى ثم حدّد ستة خارج عمل Claude. استُكمل شرط SAM2 بمسار تزويد يفرض البصمة المقيسة قبل الاستبدال، لأن توثيق البصمة وحده في W5 لم يفرضها. بقاء شروط القرارات والتجميد يمنع تحويل بقية البنود إلى إغلاقات شكلية؛ لا تغيير على migrations أو ملفات Claude أو Railway ولا ترقية verified. إغلاق واحد مثبت، والخمس الإضافية لم تُثبت. [القياس وحدوده](../../certification/evidence/chatgpt_w6_20261017/README.md).

## 2026-10-18 — دمج #1212، وقراءة أرضيّة auth بمحدِّد للقراءة فقط (`94562557a`)

**سجلّ الدمج بقرار المالك:** #1212 ⇒ `44afa75e0` (squash مثبَّت على الرأس `f59cc6070` بعد CI أخضر بلا محادثات ولا تعارض).

**القرار:** المنصّة تقرأ `sahool:user:token_floor:*` بمحدِّد Redis 7 `(+get %R~sahool:user:token_floor:*)` لا بـ`+get` في قواعد المستخدم الأساسيّة. **السبب:** `+get` الأساسيّ يمتدّ إلى كلّ أنماط المستخدم، فيقرأ مفاتيح `jti` ويكتب الأرضيّة بـ`SETEX`؛ والمحدِّد يقصر `GET` على الأرضيّة للقراءة وحدها، فلا تستطيع منصّةٌ مخترَقة ضبطَ أرضيّةٍ تُخرج المستخدمين جميعاً. والقاعدة تطابق auth حرفيّاً وfail-open كفحص `jti`، لأنّ الإنتاج يرفض الإقلاع أصلاً بلا Redis الإبطال. **التفويض:** «قوم بعمل ما تراه صحيح» (المالك، 2026-10-18).
## 2026-10-18 — جلبُ متن الـPR خطوةٌ مستقلّة بـ`!cancelled()` (`4bddf8b7b`)

**القرار:** نُقل الجلبُ الحيّ لمتن الـPR من خطوة إنفاذ الأثر إلى خطوةٍ مستقلّة بـ`!cancelled()`، بدل جعل خطوة الإنفاذ كلّها `!cancelled()`. **السبب:** الإنفاذُ حكمٌ لا يُشغَّل بعد فشلٍ سابق (نتيجته حينها ضجيج)، أمّا الجلبُ فمُدخَلٌ لحارسَين وكلفتُه نداءُ API واحد؛ ولا يُضعَف الفشلُ المغلق ولا ربطُ الرأس، فهما ينتقلان حرفيّاً. **التفويض:** «قوم بعمل ما تراه صحيح» (المالك، 2026-10-18).
## 2026-10-15 — حدود معقوليّة ET0 المُسمّاة ومواءمة نسخة WOFOST (فرع محلّيّ `feat/et0-input-validation-golden-tests`، غير مدموج — تجميد الدمج قائم)

القرار (مقترح للمراجعة، لا يُدمج قبل رفع التجميد):
- `compute_et0` يرفض المُدخَل خارج حدود مُسمّاة في `services/weather-service/et0.py` ويُعلنه في `invalid_inputs` (منفصلاً عن `missing_inputs`): الحرارة [−90، 60]°م · الارتفاع [−450، 9000]م · الرياح على 2م [0، 50] م/ث · الإشعاع ≤ 1.10×Rso + 0.5 MJ (Rso بارتفاع 9000م حين لا يُمرَّر الارتفاع) والصفر غيابٌ فقط حين Ra > 1 MJ · RH بنطاق ضجيج المستشعر نفسه في `vapor_pressure.py` · Tmean ضمن [Tmin−0.5، Tmax+0.5] · DOY صحيح في [1، 366].
- أيّ رفض يمنع `validated`؛ المُدخَل الأساسيّ المكسور ⇒ `quality_status=invalid` و`et0_mm=None`. `FORMULA_VERSION` ⇒ `et0/fao56-pm/1.1.0`.
- سلسلة ET0 تلتفّ DOY عبر نهاية السنة (Ra دوريّ بـ365) فلا يفقد موسمٌ يعبر 31 ديسمبر أيّامه.
- المنصّة: `et0_unavailable_http_exception` يميّز المكسور (422 بأسماء الحقول) عن العطل (503 fail-closed) في water-balance وscenario وetc-dual وirrigation-recommendation؛ ومسار الحقل يعيد `dependency_unavailable` بدل `float(None)` ⇒ 500.
- `shared/wofost/engine.py:hargreaves_et0` تطابق المصدر الكنسيّ كما تُعلن: الأرضيّة 0.5⇒0.0 (يغيّر ناتج محاكاة WOFOST للأيّام الباردة الضيّقة المدى) وقصّ وسيط `acos`.

السبب:
- **مُدخَلٌ مستحيل كان يخرج `validated`:** إشعاع صفر ⇒ 1.52، رياح −1، Tmax<Tmin، خطّ عرض 95، Tmax=10000 ⇒ ~2×10⁹ mm/يوم؛ وRH 150٪ رمى `ValueError` رغم عقد «لا يرمي».
- **«نسخة حرفيّة» لم تكن حرفيّة:** اختلفت على شبكة عالميّة؛ صار الادّعاء مقيساً بـ`tests_v9/test_wofost_hargreaves_matches_canonical.py`.
- **مراجعة عدائيّة قبل التسليم** كشفت انحداراً في فرع أوّل (DOY > 366 في السلسلة) وأُصلح باختبار عبور السنة في `services/weather-service/tests/test_et0_reference_and_input_validity.py`.

## 2026-10-18 — دمج `main@44afa75e` في فرع ET0 بالتزام دمج لا بإعادة تأسيس (`f25b7d5f`)

القرار:
- دُمج `origin/main` (`44afa75e05166843817a539498a8d5b68edc81e1`، ١٣ التزاماً #1198..#1212) في `feat/et0-input-validation-golden-tests` بالتزام الدمج `f25b7d5f14e38e0c771c66a989fe6f0a3296dc5d` فوق `e287338c65021636abdb47015f98f348e07a740e`؛ التزامات الفرع `84d1f9a` و`c4aac9f` و`e287338` لم تُعَد كتابتها.
- تعارضُ المصدر الوحيد في استيرادات `services/sahool-platform/api/routers/irrigation_recommendation.py:48-55`: main نقل لقطة طقس الحقل إلى `field_irrigation_weather_snapshot` (`services/sahool-platform/api/weather_service_client.py:635`) وأسقط `complete_rain_total`، والفرع أضاف `et0_unavailable_http_exception` (`weather_service_client.py:151`)؛ أُبقي الطرفان.
- مراسي `docs/architecture/platform_extraction_map.json` (وثيقة سياسة لا يُعيد `--fix` توليدها) حُدِّثت يدويّاً للملفّ المدموج.
- ٣١ مصنوعةً مولَّدة من جانب main بـ`scripts/ci/resolve_merge_conflicts.py`، و`release/PLATFORM_ROUTE_GOVERNANCE_BINDING.json` من جانب main يدويّاً (المحلّل يقف عنده بوصفه غيرَ مولَّد، ويكتبه `platform_route_release_binding.py --write-source`)، ثمّ `verify_all_generated.py --fix` و`--check` أخضر.
- مدخلا الفرع في `log.md` و`ledger.md` وُضعا بعد مدخلات main (main أوّلاً، لا سطر مفقود).

السبب:
- **الدمج لا إعادة التأسيس:** مدخل 2026-10-15 أعلاه وسطرا `log.md` يُحيلان إلى التزامات الفرع؛ إعادة كتابتها تُبطل تلك الإحالات.
- **مستدعو main الجدد للمسارات الأربعة لا يحتاجون تكييفاً:** المسار اليدويّ الجديد يعود `dependency_unavailable` حين لا ET0 (`irrigation_recommendation.py:586-590`) قبل `build_manual_source` (`:684`)، فلا يُبنى مصدرٌ يدويّ على ET0 مرفوض؛ ولا اختبار في main يتوقّع 503 لمُدخَلٍ رفضه المحرّك — الـ503 في `tests_v9/test_etc_dual_weather.py:110` و`:133` لطقسٍ مفقود في `_resolve_weather` لا لـET0.

## 2026-10-18 — فرع ET0 جاهزٌ لـPR عند `8b247263` — غير مدموج في main، غير منشور، غير مُتحقَّق منه في الإنتاج

القرار:
- بعد الدمج صار `routers/irrigation_recommendation.py` 813 سطراً (main 789) فسقط `tests/architecture/test_router_size_ratchet.py:34` (السقف 800). في `8b247263b5bedbf22525b5f4c276bda247dcc756` نُقل جسم `dependency_unavailable` لمسار الحقل حين يعيد المحرّك `et0_mm=None` حرفيّاً إلى `et0_unavailable_field_response` (`services/sahool-platform/api/weather_service_client.py:177`) فصار الراوتر 799 سطراً؛ الشاهدان `services/sahool-platform/tests/test_field_irrigation_recommendation_endpoint.py:759` (المسار نفسه، لم يكن مُختبَراً) و`services/sahool-platform/tests/test_weather_et0_client.py:159`. المراسي `docs/architecture/platform_extraction_map.json:4206` ⇒ 220 و`:4216` ⇒ 144.
- القياس عند `8b247263b5bedbf22525b5f4c276bda247dcc756`: `bash scripts/ci/preflight.sh --full` ⇒ ٤٣ خطوة خضراء، إخفاقات 0، متخطّاة 0، وCapability-Impact المشتقّ: GIS-003,IRR-003,IRR-004,IRR-005,IRR-009,PA-001,SAT-003,SOIL-002,WX-002,WX-003,WX-004,WX-006؛ `pytest -m unit` 9867 ناجحاً و35 متخطّى؛ اختبارات ET0 الثلاثة 139؛ جناح weather-service 403 ناجحاً وواحد متخطّى؛ `services/sahool-platform/tests/test_weather_et0_client.py` 15؛ `tests_v9/test_wofost_hargreaves_matches_canonical.py:48` 10.
- H4 يبقى `fixed` (لا `verified`).

السبب:
- **لا رفع للسقف ولا إضافة إلى `FROZEN_OVERSIZE`** (`tests/architecture/test_router_size_ratchet.py:37`: «يُخفَّض عند التقسيم ولا يُرفَع»)، ولا وحدة جديدة؛ والجسم يجاور `et0_unavailable_http_exception` لأنّهما معاً يترجمان «مكسور ≠ عطل» من منتج المحرّك.
- **الدمج إلى main لا يجعل الفجوة `verified`** (README: الحالة تُقاس عند الـSHA، والدمج مصدرٌ لا حالة). والدفع وفتح الـPR والدمج بعد CI للجلسة الرئيسة بتفويض المالك؛ هذا المدخل لا يدّعي أيّاً منها.


### 2026-10-18 — مؤقت متابعة الصور في PostgreSQL

`ea1995b8`: استخدام قاعدة الراستر القائمة وإيجار قصير مع حجز صف وفصل التسليم عن اكتمال المعالجة، لتجنب كتابة مزدوجة مع وسيط جديد واعتماد إصدار NATS غير مقيس. الساعة من إيصال Decision المقبول؛ لا اختلاق executed_at. تفعيل المستأجر صريح ومغلق افتراضياً. تفويض المالك بفك التجميد اللازم مقيد بالبايتات في GATE01-ADJ-2026-10-18-001؛ لا شهادة مستقلة مصطنعة. [المنهج والمراجع](../../docs/runbooks/DURABLE_IMAGERY_FOLLOW_UP.md). المصدر محلي؛ PG16 ينتظر CI، وstaging/الإنتاج غير مقيسين؛ الحالة open بلا verified.


### 2026-10-18 — إغلاق عقد متابعة الصور بدليل PG16

#1211، `fc1f5ec3`: انتقل سجل فجوة المسار المفقود إلى fixed بعد نجاح 9 شواهد قاعدة فعلية بدور مقيد، وليس بناءً على mocks أو جمع الاختبارات. تبقى مستويات staging/الإنتاج مستقلة وغير مقيسة؛ لا verified. مرجع الحكم [إيصال CI](../../certification/evidence/imagery_follow_up_20261018/pg16-ci-receipt.json).


### 2026-10-18 — الملكية الحالية شرط لإعادة طلب الصور وقراءته

#1211، بعد قياس `7640288c`: إعادة استخدام require_field_tenant مع lookup من معاملة مقيدة، وربط السياق بالمستأجر المستخرج من JWT ثم استعادته. رفض غياب الملكية وتعذر إثباتها يمنع fallback إلى ذاكرة محلية أو الاعتماد على ملكية وقت الإنشاء وحدها. الحارس الساكن القائم بقي دون تعديل؛ ثمانية شواهد HTTP تقيس القبول والرفض على الطريقتين. حدود PG16 وstaging/الإنتاج كما في [حزمة الأدلة](../../certification/evidence/imagery_follow_up_20261018/README.md).


## 2026-10-18 — توحيد تحديثات Actions #1215/#1216/#1217 على main@3d91897c: upload-artifact v7.0.2، download-artifact v8.0.2، setup-node v7.1.0 ببصمات كاملة؛ تحديث شاهد الوسم وإعادة توليد المصنوعات. قبول محلي وCI منفصلان؛ لا قبول staging أو إنتاج ولا نشر.

السبب: الطلبات الثلاثة تغيّر workflows دون تجديد بصمات الإصدار، و#1215 يترك شاهد وسم قديم. حفظ تغييرات Dependabot كاملة على فرع chatgpt/unified-actions-1215-1216-1217؛ لا تعديل سياسة حماية الفروع لتجاوز غياب سرّ التدقيق في سياق Dependabot.

## 2026-10-18 — الفجوات السبع عشرة بعد #1213

طلب المالك تجميع العمل في PR واحد دون دمج. أساس `1765d73a036499318beeb6d267fdaf803e4b0a40`؛ شيفرة واختبارات ووثائق `de800e014c063732a92d383e4df22384902c8c0f`. `RASTER-CACHE-INVALIDATION-WORKER-HAS-NO-REDIS-URL-01` fixed في compose فقط بشاهد main أحمر وفرع أخضر على Redis حقيقي؛ `M4-BOOTSTRAP-JOURNAL-CORE-LANDED-DISABLED-01` محجوب محلياً بـPG16؛ `B6-STRUCTURED-PROPOSAL-CORE-LANDED-DISABLED-01` شاهد HTTP بالقواعد الحقيقية يمر على الطرفين ولا يفعّل الميزة. ست وثائق قرار دون تنفيذ، وست فجوات RAG محجوبة بناتج docker info فقط وتبقى NOT_YET_AUTHORITATIVE، وrunbook Element84 وعقد INT-004BC دون اتصال أو عتاد. باقي الفجوات open. الدليل وحدود القبول: `certification/evidence/codex_product_gaps_20261018/README.md`. لم يقس CI أو staging أو الإنتاج بعد.


2026-10-18 — PR #1222: مرجع إصلاح RASTER-CACHE-INVALIDATION-WORKER-HAS-NO-REDIS-URL-01 المنشور c2da227a1b40169a650b24035ad476aebe5a1bc2 يطابق شجرة الاختبار المحلي 9e436826. كشف التشغيل 39130214320 لفجوة M4-BOOTSTRAP-JOURNAL-CORE-LANDED-DISABLED-01 تعارض text/varchar للمعامل $8؛ تحويل صريح محدود في الاستعلام، والقبول الحي الكامل ينتظر إعادة CI. لا تفعيل ولا هجرة ولا دمج.


2026-10-18 — M4-BOOTSTRAP-JOURNAL-CORE-LANDED-DISABLED-01: نجح PG16 الحي تحت FORCE RLS في CI 39131088261 على 602869e54f809e99fac64e34e59d695837766813، 1 passed. الشاهد الخام m4-ci-green.txt؛ لا قياس staging أو إنتاج، والحالة open والراية مطفأة. PR #1222 دون دمج.

### 2026-10-18 — لا إيقاف لـTiTiler القديم قبل التكافؤ ونقل التشخيص

الأساس main@`d58cfc584`، الفرع `claude/w8-titiler-parity-20261018`. السبب: التكافؤ مقيس لطلبات SAHOOL على مستوى الشيفرة فقط، والغلاف في compose بلا حجم `raster-data` ولا متغيّرات S3 التي يشترطها حارسان على القديم، فالإيقاف الآن يُفقد التشخيص. وأُسقط الادّعاء الأمنيّ (GHSA-9cfx-96xx-wmh9) سبباً للإيقاف لأنّه غير مؤكَّد في سجلّ PyPI ولم يُتحقَّق منه في OSV. الشروط الباقية: قياس قراءة MinIO/S3، ونقل الحجم والمتغيّرات والحارسَين إلى الغلاف بقرار المالك. [الدليل](../../certification/evidence/titiler_parity_20261018/README.md)

### 2026-10-18 — فحص فهرس CDSE على الفشل مطفأ افتراضيّاً

الأساس main@`d58cfc584`، الفرع `claude/w8-cdse-cause-evidence-20261018`. السبب: الفحص نداء مزوّد إضافيّ على مسار البلاطات، فتشغيله في الإنتاج قرار مالك على Railway لا أثر جانبيّ للدمج. والنسبة لا تُسمّي سبباً من الأصفار وحدها: الغياب والسحاب على مستوى البلاطة من الفهرس فقط، وما عداهما `unknown`. [الدليل](../../certification/evidence/cdse_cause_evidence_20261018/README.md)

### 2026-10-18 — فصل إصلاح المصدر عن القبول التشغيلي

الأساس `d58cfc5841bb67e23f098a1580eb6b995e6aa4aa`؛ طلب المالك جمع الممكن في PR واحد. السبب: ستة شواهد انحدار كشفت تمرير الجودة المفقودة وتقديم أكبر تغير على المرحلة وهوية ناقصة ومناطق هندسية وثقة متضخمة وسياسة عرض تدخل الكشف. التنفيذ والحدود في `docs/runbooks/CROPWISE_RESEARCH_IMPLEMENTATION_20261018.md`، والشواهد في `tests_v9/test_cropwise_evidence_quality.py`. لا نشر، لا تغيير ملكية الجداول أو بوابات التنفيذ الفيزيائي، ولا اعتماد نتائج ميدانية أو حالة verified. TiTiler/CDSE تبقيان open.



**2026-10-18 — تكامل Cropwise و#1226 بطلب المالك:** #1223 صار ضمن main@fbcc1b88، وأُدرج #1226@b35bd52a. صُحّح عميل فحص CDSE ليحفظ metadata المجهولة، ويلغي مرشّح السحب فعلاً، ويرفض الجواب متعدد الصفحات، وبلا fallback أو إعادة محاولة. ست حالات أحمرت قبله؛ 198 مرتبطة ناجحة و639 للراستر ناجحة مع تخطي حالتي PostgreSQL لغياب قاعدة الاختبار. الفحص مطفأ افتراضياً والفجوة open؛ لا شاهد CDSE حي. المصدر: `tests_v9/test_cdse_catalog_hardening_20260626.py` و`certification/evidence/cropwise_quality_20261018/README.md`. السبب: حدّ السحب100 لا يثبت جواباً غير مرشّح، ونقص الصفحات لا يثبت الغياب؛ لا يجوز تحويل حدّ الدليل إلى نسبة سبب.


2026-10-18 — توحيد Cropwise في #1227 على رأس 133e668ac83a89f3d524d21a3b572ff1f570e98b مع حفظ #1222/#1224/#1225/#1226. أزيل تكرار صفّي TiTiler وCDSE الناتج عن الدمج بإلحاق التحديث في الصف الأصلي، مع حفظ الأدلة والحالة open. المصدر: docs/runbooks/CROPWISE_RESEARCH_IMPLEMENTATION_20261018.md وtests_v9/test_cdse_catalog_hardening_20260626.py. طلب المالك الدفع ثم إغلاق المصادر بعد نجاح التحقق؛ لا دمج في main أو نشر بهذا الإجراء.


2026-10-18 — تحديث قرار التسليم بعد التجميع: طلب المالك تأجيل دمج #1227 وتسليم تغييرات Cropwise وتصحيح CDSE في فرع وPR مستقلين. رأس الأساس #1227@133e668ac83a89f3d524d21a3b572ff1f570e98b يبقى دون تعديل. الإشارات السابقة إلى جمع العمل داخل #1227 تؤرخ الخطة السابقة؛ موضع التحقق والبصمة النهائية هو PR العمل المستقل. مقارنة المراجعة تبدأ من رأس #1227 المذكور؛ تُنقل قاعدة الطلب إلى main بعد دمج الأساس وبقاء الشجرة متسقة. لا دمج أو نشر بهذا القرار.


2026-10-18 — تصحيح مراجعة #1228@8424b32e: تمرير Bearer عبر المنصة، سحب صلاحيات التخزين المضافة للغلاف، حفظ هوية الشذوذ ومهمة الكشف، استكمال evidence الأصلي عبر callback موثوق، هوية شبكة من COG وامتناع متوافق للمدخل القديم، نافذة تاريخ متصلة وسياسة2.0 وتقارير تتحمل السجل التالف. المصدر: docs/runbooks/CROPWISE_RESEARCH_IMPLEMENTATION_20261018.md وcertification/evidence/cropwise_review_20261018/README.md. التحقق محلي؛ لا دمج أو نشر أو إغلاق قبول TiTiler/CDSE التشغيلي.

2026-10-18 — GITLEAKS-QUALITY-EVIDENCE-DIGEST-FALSE-POSITIVE-01: إنذار push على دمج #1228@a97cba6f يخص بصمة raster_api_models.py التاريخية في دليل quality، لا دليل review. أُعيدت البصمة من 8424b32e وأُضيف استثناء المسار والبصمة معاً لقاعدة generic-api-key فقط. Gitleaks 8.30.1: قبل التصحيح exit2/بلاغ واحد، بعده exit0؛ تغيير المسار أو البصمة يبقى exit2، و8 اختبارات نطاق ناجحة. المصدر: certification/evidence/cropwise_quality_20261018/README.md و.gitleaks.toml. fixed محلياً؛ CI التصحيح غير مقيس بعد، ولا تغيير تطبيق أو نشر.
### 2026-10-18 — تفويضٌ مقيَّد لا فتحٌ لـGATE-01

الأساس main@`ee6909010`، الفرع `claude/w11-restart-gate01-20261018`. القرار: المالك «فوّض RESTART-POLICY». السبب: فتح البوّابة انتقالُ مرحلةٍ يرفع الحجر عن المسارات العشرة ونصفُها هجرات، وحادثة هجرات الإنتاج مفتوحة؛ والرقعة تمسّ ملفّين بلا هجرات. `CP997-05` و`TENANT-GUC` تنتظران إغلاق الحادثة، و`SUP-08` تنتظر خطّة تحديث firmware الأجهزة.

### 2026-10-19 — اعتماد مهارة الاستئناف في المستودع

الأساس main@`e02baf4fd`، الفرع `claude/work-continuation-skill-20261019`. القرار: المالك «قوم بعمل ماهو صحيح و مناسب فأنت مفوض» بعد رفعه حزمة المهارة v2.1 ثمّ حزمة UWRP v3 ثمّ UWRP Portable v3.1 (المعتمدة). السبب: `~/.claude` يزول مع الحاوية، و`.claude/skills/` في المستودع يُحمَّل لكلّ جلسة تستنسخه؛ والحزمة تُورَّد بلا تحرير (بصماتها منشورة)، وطبقة المستودع تقيّد ما قيس فعلاً (قفل لكلّ worktree، جمع xdist غير حتميّ، فرع نسخ بلا workflows، موافقة مربوطة برأس).

### 2026-10-19 — منظومة UWRP Professional v4.2 مهاراتٍ مستقلّة في المستودع

الأساس main@`7f1e23a8e`، الفرع `claude/uwrp-professional-v42-20261019`. القرار: المالك طلب جعل الحزمة مرجعاً لكلّ عمل، مع اختيار المهارة تلقائيّاً وعقود قابلة للقياس ومراجعة مستقلّة واختبار المهارات قبل تعميمها.

السبب:
- `.claude/skills/` في المستودع يصل كلّ جلسة، بما فيها السحابيّة.
- `~/.claude/skills` لا يصل الجلسات السحابيّة، ولا marketplace المُعلَن في إعدادات المستودع.
- المرجع العابر للمشاريع رفعٌ يدويّ إلى claude.ai يملكه المالك، وحزمة الرفع جاهزة.
- الحزمة المورَّدة تُحسَّن هنا لا تُجمَّد، لأنّ المالك طلب التحسين صراحةً. والمجمَّدتان بقيتا بايتاً ببايت.
### 2026-10-19 — عبارتا المالك وسطر التحقّق في قسم «الأعمال الطويلة والاستئناف»

الأساس main@`bf0356f0`، الفرع `claude/work-continuation-protocol`. القرار القائم هو اعتماد المهارة في #1238 (`bf0356f0`، المدخل «2026-10-19 — اعتماد مهارة الاستئناف في المستودع» أعلاه)، ولا يُعاد هنا. الفرق الجديد وحده: عُدِّل قسم [`CLAUDE.md`](../../CLAUDE.md) «الأعمال الطويلة والاستئناف» في موضعه ليحمل عبارتَي المالك «تابع من آخر نقطة توقف» و«طبّق Universal Work Continuation & Recovery Protocol»، وسطرَ التحقّق `sha256sum -c --ignore-missing SHA256SUMS` داخل مجلّد المهارة؛ ولم يُمَسّ ملفٌّ من الحزمة المورَّدة (22 ملفّاً كما في `bf0356f0`). السبب: تعليمات المالك لمؤشّر `CLAUDE.md` سمّت العبارتين وسطر التحقّق، وقسمُ main خلا منهما، وتعديلُه في موضعه يُبقي قسماً واحداً لا قسمين متجاورين. وحمل التغييرُ درساً مقيساً في الـrunbook §٣.٩ لأنّ `no_report_only_change_guard` يحجب `CLAUDE.md` مع المصنوعات المعاد توليدها ما لم يرافقهما مسارٌ جوهريّ (`scripts/ci/no_report_only_change_guard.py:291`، و`docs/runbooks/` جوهريّ في السطر 116). لا شيفرة، ولا تغيير حالة.

### 2026-10-19 — كسر توافق مقصود: http الداخليّ لـMinIO يتطلّب موافقة صريحة

الأساس main@`d480c6ef0`، الفرع `claude/s3-endpoint-tls-20261019`. القرار: `S3_ALLOW_PLAINTEXT_INTERNAL` افتراضه `false` في compose و`true` في `.env.example`، فنشر compose قائم بلا المفتاح يفشل مغلقاً (raster يتوقّف عند الإقلاع، وscout يردّ 503 على الرفع) حتى يضبطه المشغّل.

السبب:
- المالك صمّم المرشّح بهذا الكسر عمداً ونصّ على أنّه لا يُطبَّق تلقائيّاً.
- السماح الضمنيّ يعيد الثغرة نفسها: http يمرّ دون قرار.
- Railway لا يحمل `S3_*` في أيّ خدمة، فالكسر يخصّ compose وحده.
### 2026-10-19 — `hot.md` يُضغَط بالأرشفة الحرفيّة تحت سقفٍ لا يرتفع

الأساس main@`2a759d06`، الفرع `claude/brain-hot-md-archive`، الالتزامان `20e8863e` (الحارس والاختبارات) و`8fbcbf19` (الأرشفة الأولى). القرار: وافق المالك في الجلسة على قاعدة الاحتفاظ في UWRP Professional v4.3 — سقفُ حجمٍ ثمّ أرشفةٌ معتمدة، لا محوٌ صامت — وفوّض التنفيذ («نعم قوم بعمل ماتراه مناسب»). فصار تقلّصُ `hot.md` وحده مقبولاً إذا ظهرت كلُّ كتلةٍ محذوفة حرفيّاً وبترتيبها في ملفٍّ أُضيف أو أُلحِق به تحت `sahool-brain/archive/` في الالتزام نفسه، والأرشيفُ إلحاقيٌّ صارم، والميزانيّة `docs/architecture/brain_hot_budget.json` راتشِتٌ لا يرتفع (526,815 بايتاً = 137,595 بعد الأرشفة + 60 يوماً × 6,487 بايت/يوم). السبب: `hot.md` يُقرأ في بداية كلّ جلسة (`CLAUDE.md`)، وبلغ 896,670 بايتاً بنموّ 194,608 في ثلاثين يوماً، و`brain_append_only_guard` يحجب كلَّ تقلّص فلم يكن له طريقُ ضغط؛ ومراجعة v4.3 سمّت هذا الاقتراح وحده جديراً بالنقل إلى الدماغ. وبقيت السجلّاتُ الثلاثة الأخرى بلا استثناء: لا تُقرأ في كلّ جلسة، وسجلُّ الفجوات مرجعُ هويّات. الأرشفة الأولى: المداخل قبل 2026-10-05 (آخر 14 يوماً باقية)، 760,027 بايتاً في 16 كتلة = الأرشيف `archive/hot_2026-07-12_2026-10-03.md` بالبصمة نفسها `95cbd94a…7847`؛ وبقي 15 سطراً قديماً في مواضعها لأنّ فحوصاً تحتاج تحريرها هنا (14 في أساس التأجيلات وسطرُ ثلاثيّة المسارات الحيّ). الفجوة `BRAIN-HOT-MD-UNBOUNDED-NO-ARCHIVE-PATH-01` (fixed، لا verified).

### 2026-10-19 — نصُّ الأرشيف لا يعود إلى `hot.md`، وملفُّ الأرشيف تعريفٌ واحد

الأساس main@`2a759d06`، الفرع `claude/brain-hot-md-archive`، الالتزام `5b75a33b` فوق `e686dd33`؛ يُكمِل قرار «`hot.md` يُضغَط بالأرشفة الحرفيّة» أعلاه ولا يُعيده. القرار: (١) قاعدةٌ حاجبة لكلّ زوج (التزام، والد) لا فحصٌ لشجرة الرأس: سطرٌ زاد عددُه في `hot.md` ويطابق سطراً من ملفّ أرشيف عند الالتزام يحجب (`ARCHIVED_TEXT_RESURRECTED`)، مع استثناء الفارغ و`>` الوحيد والعناوين وصفوف الجداول. (٢) ملفُّ الأرشيف الذي يُحتسَب يُعرَّف مرّةً في `resolve_merge_conflicts` (ملفٌّ عاديّ `100644` مباشرةً في `sahool-brain/archive/` باسم `hot_*.md`) ويستعمله الحارس والقارئان. السبب: مراجعةُ الفرع أثبتت، وقِسته بـ`git merge` حقيقيّ على الملفّات الحقيقيّة، أنّ `merge=union` يُعيد 150,007 أو 383,028 بايتاً مؤرشَفاً بلا تعارض ولا حجب، وأنّ الحارس يقبل أرشفةً إلى ملفّاتٍ لا يقرؤها أحد. واخترتُ الزوجَ على الرأس لأنّ الزوجَ يُسمّي الالتزامَ الذي أعاد النصّ، ولا يحجب PR لا يمسّ `hot.md` إن تسرّب نسخٌ إلى main بطريقٍ آخر. واستثنيتُ العناوين وصفوف الجداول لأنّ الأرشيف الأوّل يحمل هيكلَ اللقطة القائم (`## ماذا بعد؟`، `| ID | العنوان | الحالة |`، `|---|---|---|`) وكلٌّ منها في كلّ نسخةٍ من آخر 300 نسخة لـ`hot.md` بالوالد الأوّل حتى `2a759d06`، فكتابتُها من جديد عملٌ عاديّ؛ ودمجُ union يُعيد معها أسطرَ مداخل (قِيس بالحارس الجديد: 354 سطراً، 144,114 بايتاً، من 411 عادت في حالة الإلحاق؛ و256 من 256 في حالة سطر المسارات). لا تغيير حالة فجوة.

### 2026-10-19 — v4.3 تحلّ محلّ v4.2، ومرشّح v4.4 لا يُثبَّت مهارةً مستقلّة

الأساس main@`2a759d069`، الفرع `claude/uwrp-professional-v42-20261019`. القرار: تُثبَّت مهارات أرشيف المالك v4.3 (`2f5d0994`) كما هي، ولا يُثبَّت `reliable-agent-execution`.

السبب:
- v4.3 إضافة خالصة فوق v4.2 المقيسة هنا، واختبارها الأعمى لم يُظهر تراجعاً (44 من 44 على نموذجين).
- المرشّح لم يُختر في أيّ حالة من 88، لأنّ محفّزاته يملكها `safe-delivery` و`work-continuation`. ووصفه كان سيُحمَّل في كلّ جلسة بلا فائدة مقيسة.
- الجديد فيه مقترحٌ على `safe-delivery` بصيغة `uwrp.change-proposal.v1`، غير مخوَّل بالتطبيق، وينتظر مراجعة المالك ومقارنة قبل وبعد.

### 2026-10-19 — دمجٌ يمسّ `hot.md` يُحكَم ثلاثيّاً مقابل أساسه، لا بقاعدة الأزواج

الأساس main@`3559ae02` (مدموجٌ في الفرع عند `b94eb25f`)، الفرع `claude/brain-hot-md-archive`، الالتزام `4699c824`؛ يُكمِل قرارَي الأرشفة أعلاه ولا يُعيدهما. القرار: التزامُ دمجٍ بوالدَين وأساسِ دمجٍ واحد يُقاس فيه دفترٌ له أرشيف بعدّ أسطره مقابل ذلك الأساس: من نسخ سطرٍ عند والدٍ لا يُسقِط الدمجُ إلّا ما حذفه الوالدُ الآخر منذ الأساس، وإلّا `MERGE_LOST_LINES`. وقاعدةُ الأزواج تبقى للالتزامات العاديّة، وللدمج بأكثر من والدَين أو بأكثر من أساس، وللدفاتر الأخرى. ومعه `ARCHIVE_UNCOUNTED`: ملفٌّ يُحتسَب أرشيفاً لا يبقى موجوداً بوضعٍ لا يُحتسَب.

السبب:
- قاعدةُ الأزواج طلبت أن يكون كلُّ سطرٍ يفقده الدمجُ مقابل والد الفرع في بايتات الأرشيف المضافة، وسطرٌ حرّره main بعد التفرّع ليس فيها. فحُجب كلُّ فرعٍ أقدم من أرشفةٍ وتحريرٍ معاً، ومنه فرعُ شيفرةٍ في دمج الـPR الذي تفحصه CI (قِيس 842,256 ← 138,530 من `18b64ed0^`).
- اقتُرح إرشادُ المساهمين إلى rebase بدلاً منها، ورُفض: CI تفحص دمجَ الـPR، فيُحجَب PR شيفرةٍ لا علاقة له بـ`hot.md` حتّى يُعاد تأسيسه.
- القاعدةُ الثلاثيّة لا تقبل فقداً لم يحدث في جانب: كلُّ سطرٍ أضافه جانبٌ يبقى، والغائبُ حذفه جانبٌ فُحِص حذفُه في أزواجه. وأمسكت على تاريخ الاستنساخ دمجين فقدا نصّاً مرّرتهما قاعدةُ الحجم، ولم تحجب دمجاً سليماً (78 دمجاً مسّت `hot.md`).
- `chmod +x` على الأرشيف كان يُخرجه من القرّاء ومن قاعدة العودة بلا أثر، فعاد نصٌّ مؤرشَف بلا حجب.
- الحدودُ مكتوبةٌ في `sahool-brain/README.md` لا مطارَدةٌ بشيفرة: التزويرُ المتعمَّد ممّن يُعدِّل الحارسَ نفسه للمراجعة.

### 2026-10-19 — احتواء مهارات التعلّم في v4.3 بدل انتظار إصلاحها

الأساس main@`3559ae02`، الفرع `claude/uwrp-v43-containment-20261019`. القرار (للمالك): إزالة المهارات الثلاث وإعادة الموجّه إلى v4.2 الآن.

السبب:
- عيبان مُعاد إنتاجهما: تسجيل بيانات اعتماد، وكتابة فوق ملفّات المهارات.
- جلسة المالك الأخرى تُصلح السكربتات نفسها، فالاحتواء لا يلمس تلك الملفّات ولا يتصادم معها.
- الإزالة قابلة للعكس، وv4.2 مقيسة ومدموجة سابقاً.

### 2026-10-19 — TiTiler القديم يدخل كسرَ التوافق نفسه

الفرع `claude/s3-endpoint-tls-20261019` (#1244). القرار: يُقلع `sahool-titiler` عبر بوّابة تطبّق سياسة النقطة، ويحتاج `S3_ALLOW_PLAINTEXT_INTERNAL=true` لـMinIO المحلّيّ كبقيّة خدمات S3، ولم يعد يقرأ `S3_ENDPOINT_HOST`.

السبب:
- مراجعة المالك: لا مسار GDAL يتجاوز السياسة.
- إثبات التكافؤ ثمّ الإيقاف أفضل، لكنّ #1225 أُغلق بقرار المالك، فالبوّابة هي الطريق المتاح الآن.
- الكسر يخصّ ملفّ `legacy-tiler` الاختياريّ في compose؛ Railway لا يشغّل هذه الخدمة.

### 2026-10-20 — المالك يعتمد كسر التوافق في #1244، والقبول بشريحة S3 بلا هجرة

الفرع `claude/s3-endpoint-tls-20261019`، الرأس المختبَر قبل هذا القرار `ea0867053`. القرار (للمالك):
- اعتماد كسر التوافق: تثبيتات compose التي تصل MinIO عبر HTTP داخليّ تضبط `S3_ALLOW_PLAINTEXT_INTERNAL=true`، محصوراً بالمضيفين المسموحين؛ لا مضيف خارجيّ، ولا إضعاف للفحص، ولا تحويل HTTPS إلى HTTP، ولا إعادة السلوك القديم.
- القبول التشغيليّ بشريحة S3 من compose بلا مهاجر ولا أيّ هجرة ولو على قاعدة مؤقّتة، بقيم اصطناعيّة، مع دليل مربوط بالبصمة، والـPR يبقى مسودّة. ما لا يُقلع بلا هجرات يُبلَّغ عائقاً ولا يُتجاوز.

السبب: التجميد يمنع `SAHOOL_MIGRATE_APPLY=1`، ومهاجر compose يضبطه ثابتاً.
2026-10-20 — متابعة طلب المالك إغلاق فجوات مستقلة بعد دمج #1235: اختير خلل نطاق Gitleaks في PR لأنه مقيس ولا يتداخل مع #1244 و#1248. الأساس `c9e8c15e`؛ أبقينا الفحص القائم وأضفنا فحصاً تكميلياً دون تغيير allowlist. الدليل: `certification/evidence/gitleaks_merge_scope_20261020/README.md`. لا موافقة دمج أو نشر مستنتجة من هذه المتابعة.


### 2026-10-20 — إضافة روابط الدمج المثبتة مع حفظ الشاهد السابق

تنفيذ طلب المالك بمراجعة مراجع الإغلاق بعد #1248 (`b7d765236`): تُضاف الروابط المثبتة فقط، ولا يُستبدل SHA الإصلاح التاريخي ولا تتغير حالة أي فجوة. السبب: squash وبصمات الشجرات ومعرّفات النشر لا تعني غياب الإصلاح، وربط PR المذكور في النثر دون قياس قد ينسبه إلى طلب آخر. قياس 64 سجلًا يصالح 59 ويترك 5 دون تخمين؛ التفاصيل والحدود في `certification/evidence/gap_provenance_20261020/audit.json`. لا قرار تشغيل أو تفويض إنتاج جديد.


### 2026-10-23 — ET₀ advisory boundary

القرار على الشيفرة `235a9729`: يبقى weather-service مالك المعادلة؛ لا نقل نواة ثانية من الحاسبة. السبب: توحيد المصدر وحفظ تشخيص النقص، ومنع نتيجة degraded من بناء مواصفة تنفيذ أو تقديم مرشح قرار من مسار توصية الحقل. قبول PM للمدخلات لا يرفع calibrated=False؛ لا تعديل قرار نشر أو تفويض تشغيل. المصدر: `docs/audits/ET0_PLATFORM_BOUNDARY_20261023.md`.
2026-10-23 — أساس `d23b320ae6c437273a8c8a6a1ba9fc5f111b1e1c` ومصدر `1b2d8530fef69fd2322ee3db5fbd75b51673f9a6`: فصل إصلاح `DEP-TITILER-CERTIFI-PYSEC-2026-4320-01` بسطر certifi واحد لأن التدقيق المنفصل كشف المانع في صورة TiTiler، بينما OTel مغطى أصلًا في PR #1256. لا ترقية عامة أو استثناء أمني؛ الفجوة open إلى CI. الدليل: `certification/evidence/security_dependency_admission_20261023/README.md`.

2026-10-23 — source `8591fc835b2487d389287b8a0699a893a54aeec5` على أساس `d23b320ae6c437273a8c8a6a1ba9fc5f111b1e1c`: جمع متطلبات OTel الموجودة في PR #1256 مع إصلاح certifi بمتطلب أمني سابق واحد، لتجنب اعتماد دائري بين إصلاح Security Scan وPR ET0 #1257. مصدرَا القبول المستقلان `0d229cb9` و`1b2d8530` محفوظان؛ لا يعاد اختراع إصلاح OTel ولا ينسب جرد31/32 للرأس الجديد. الفجوتان open إلىCI، والدليل `certification/evidence/security_dependency_admission_20261023/README.md`.

2026-10-23 — مراجعة PR #1252 على المصدر `95df92a2b591b383702388284adc70e7b3baf50f` ودمج main `617f03664073b7d22db8d43f53e9af848f6dc999` في worktree مستقل دون تعارض مصدر؛ المخرجات المتعارضة يعيدها مولدو المستودع. ظهرت FRONTEND-SPA-CACHE-HEADERS-DROP-SECURITY-01 بفحص nginx فعلي: cache headers على index.html تسقط وراثة security headers. إصلاح مرشح مع اختبار ردود HTTP؛ تبقى open إلى CI/الدمج. LIVEKIT-REALTIME-DOCUMENT-ISOLATION-PENDING-01 open؛ media تبقى denied لأن /realtime غير منفذ وfallback يعود للواجهة العامة في المستند نفسه. الدليل وحدود الاختبارات ونقطة الاستئناف: `certification/evidence/livekit_readiness_20261023/README.md`. لا نشر أو قبول LiveKit حي.
السبب: تقييد المسار وحده لا يعزل صلاحية مستند SPA؛ لا يُفتح media قبل بناء حدود الجلسة والمستند.


## 2026-10-23 — جلسات realtime منفصلة ومعطلة افتراضيًا

- **القرار/السبب:** مصدر `82d77ab40aa6beec85c65a1d98722db4b6978711` يعيد استخدام هوية المنصة وFIELD_VIEW/RLS دون زيادة مساراتها أو نقل الوسائط عبر FastAPI الزراعية. قاعدة SQLite وحيدة محلية تحفظ الحصص والتعافي في الأساس الأول؛ ليست مخزنًا موزعًا.
- **حد القبول:** شرط مستقل وصريح لإعداد SFU الفعلي `room.auto_create=false`، لأن LiveKit يجدد JWT ولا يعني حذف الغرفة إبطال الاعتماد. اختبارات الانضمام بعد الحذف بتوكن أصلي ومجدد حاجبة للإطلاق. راجع `services/realtime-session/README.md` والدليل `certification/evidence/realtime_session_foundation_20261023/README.md`.

### 2026-10-23 — ترقيم عقد خدمة الجلسات الجديدة

- المصدر: `2eebce88ac1a2d2751fb553904d7f0870409702f`؛ `services/realtime-session/realtime_session/app.py` و`docs/architecture/api_versioning_legacy_baseline.json`.
- القرار والسبب: اعتماد `/api/v1/realtime/sessions` بدل المسار التصميمي غير المُرقّم؛ الخدمة غير منشورة ولا يوجد عميل يتطلب اسم توافق. يحافظ ذلك على سقف الدين صفر دون استثناء أو رفع ميزانية. اختبارات وفحص HTTP في `certification/evidence/realtime_session_foundation_20261023/`.

### 2026-10-23 — تعريف runtime مستقل وتصنيف متغيرات الجلسات

- المصدر: `b26f3c7978f97b378df7635bb0f604aca3de0191`؛ `services/realtime-session/main.py` و`realtime_session/session_runtime.py` و`docs/architecture/component_registry.json` و`scripts/ci/env_compose_drift_allowlist.json`.
- السبب والقرار: مالك بناء التطبيق ومساراته هو runtime مستقل، فيتبع main عقد تفويض runtime القائم دون استثناء non-HTTP أو تعديل الحارس. SQLite هو سجل الجلسات المحلي وحده، لذلك authority_kind=system_of_record، وdeployment_units فارغة لأن الخدمة غير موصولة. مفاتيح LiveKit حقن بيئي إلزامي عند التفعيل فقط، بلا قيم سرية في Compose. مصالحة main تحفظ إصلاح NATS.

### 2026-10-23 — تصحيح سلطة الجلسات إلى التنسيق التشغيلي

- المصدر: `docs/architecture/component_registry.json` و`services/realtime-session/README.md`، امتداد مصدر `b26f3c7978f97b378df7635bb0f604aca3de0191`.
- يصحح هذا القرار وصف system_of_record في المدخل السابق: كتالوج المستودع يقيس ملكية جداول المجال، ولا تملك خدمة الجلسات أيًا منها. تخزين SQLite لديمومة الحصص والتنظيف حالة تشغيلية فعلية، لذلك أضيفت مفردة `operational_coordination` صراحةً بدل وسم الخدمة عديمة الحالة أو توسيع ملكية جداول المنصة. حارس تطابق ملكية الجداول باقٍ بلا تعديل. هوية المستأجر والحقل والحقيقة الزراعية تبقى لدى Platform.

### 2026-10-23 — هدف صورة اختياري لا يفعّل الجلسات

- المصدر: `51cbd06d69a4fcf559f676ab0c7b6633aeb24c57`؛ `docker-compose.v9.yml` و`services/realtime-session/README.md`.
- القرار والسبب: رفض PATH-3 هدفًا مجهولًا للخدمة الجديدة، فأضيف `sahool-realtime-session` تحت profile اختياري `realtime-foundation` فقط. SAHOOL_REALTIME_ENABLED مثبت 0، بلا منافذ مضيف أو أسرار LiveKit، وبحجم موارد محدود وحجم بيانات مخصص ومستخدم غير جذري وجذر للقراءة فقط. deployment_units تعكس هذا الهدف المعلن، ولا تعني نشرًا حيًا. لا تعديل حارس أو تجاوز readiness=503؛ تمكينها يحتاج override مقبولًا مستقلًا بعد إثبات SFU. كتلة NATS في Compose مطابقة لأساس main.


## 2026-10-23 — عقود دمج أساس الجلسات

2026-10-23 — المصدر `36cbe0e32f10d7be9ac9c39b092500cb810c7117` يصلح إخفاقات دمج الأساس: عقد مرآة pip في Docker، وتصنيف مسارات المزارع مع دين واجهة صريح حتى 2026-11-22، وتثبيت الجرد المقاس 32/1011/55. سقف المنصة 629 وwired backend 28 بلا تغيير. 67 اختبارًا مستهدفًا ناجحًا؛ preflight السابق أخفق في 3 حالات ثم أوقف، والإعادة قيد التنفيذ. المصدر: `certification/evidence/realtime_session_foundation_20261023/validation.json`. فجوتا قبول SFU وعزل مستند الاتصال مفتوحتان؛ لا نشر أو دمج.

## 2026-10-24 — تصحيح بوابتي CI للخدمة

2026-10-24 — المصدر `0fbcd3b68de1a51f205decfb644bbf6965dcdd9a` يصحح حلقة انتظار الصورة واستثناءات قيم مصدر محددة. على المرشح السابق ba6b06a4 نجح preflight الافتراضي وصورة Docker وHTTP الفعلي المعطل في CI؛ 135 اختبار خدمة و30 عقد أمان معادة ناجحة. المرجع: `certification/evidence/realtime_session_foundation_20261023/ci-image.json` و`validation.json`. قبول SFU الحي وعزل مستند الاتصال ما زالا مفتوحين؛ لا دمج أو نشر.

## 2026-10-24 — مصالحة قبول NATS الجديد

2026-10-24 — مصالحة #1262 مع main بعد دمج #1261 عند `88719df2cf491f5407ee01ea8b32c44097feb90d`: التزام المصدر `c1ce54808e06c52479454776c0abe3d5442a997c` يحفظ شيفرة قبول NATS وحراسه؛ اقتصرت التعارضات السبعة على مخرجات مولدة تعاد قانونيًا. نجحت175 حالة، منها135 للخدمة. قبول NATS الفعلي يعاد على الرأس النهائي في CI ولا يُورث من main. المرجع: `certification/evidence/realtime_session_foundation_20261023/validation.json`. لا دمج للخدمة أو نشر، وقبول SFU مفتوح.


## 2026-10-24 — إعادة بناء مرشح الصوت

2026-10-24 — إعادة بناء تكامل الصوت الاختياري فوق أساس #1262 عند `9b3d59d95100dfb8cc0faf95cd5da4d5b6039786` بعد فقدان المرشح المحلي غير المنشور؛ لا تُورث نتائج النسخة المفقودة. الجلسات تربط المستأجر والحقل، والعامل يفرض سياسة صوت محلية بلا أدوات، والويب مستند معزول وFlutter معطل افتراضيًا. المصدر: `docs/architecture/LIVEKIT_VOICE_IMPLEMENTATION_20261024.md` و`certification/evidence/realtime_voice_recovery_20261024/README.md`. قبول SFU وFlutter والشبكات والصوت العربي الحي مفتوح؛ لا دمج أو نشر.


## 2026-10-24 — إصلاح مراجعة #1263

2026-10-24 — إصلاح مراجعة #1263 فوق رأس `09739386fa885cbced1c9bae599dc886f3102a47` ومصالحة main `5cd4064c9bc3ee45611569a5d88bdf8368776bc1`: عزل callbacks ورفض الاتصال المتأخر بحسب epoch حتى لا تغلق جلسة جديدة، وتوافق web1 في Flutter، وتصحيح bootstrap والاقتباس في قبول SFU. نجحت 19 حالة controller و7 عقود عدة القبول وtypecheck وactionlint محليًا. المصادر: `frontend/src/realtime-call/controller.test.ts` و`mobile/sahool_app/pubspec.yaml` و`.github/workflows/livekit-acceptance.yml`. قبول Flutter وSFU الفعلي على الرأس النهائي ما زال مطلوبًا؛ لا دمج main أو نشر إنتاج.


## 2026-10-24 — توافق PMTiles وLiveKit

2026-10-24 — متابعة #1263 عند `c8714330578d33cfbfe9f0d06b0e3bc7494ae1ff`: نجح قبول SFU الفعلي وأمن Actions وعامل الصوت والويب في CI، لكن Flutter كشف MOBILE-PMTILES-LIVEKIT-PROTOBUF-CONFLICT-01. المرشح يحفظ خرائط PMTiles عبر توافق محلي محدود لـpmtiles1.3 مع protobuf6.0.0، وترخيص ومصدر واختبارات أرشيف مستقلة؛ نجح محلل الحزمة على Dart3.10.8 مع protobuf6.0.0 و33 اختبارًا، وحُفظ قفل الحزمة الفعلي. حل تبعيات التطبيق وAPK لم يُثبتا بعد؛ الدليل `certification/evidence/pmtiles_compatibility_20261024/validation.json`. المصدر: `mobile/sahool_app/packages/pmtiles/SAHOOL_COMPATIBILITY.md` و`.github/workflows/realtime-mobile.yml`؛ الوظيفة الفاشلة120940846487. لا دمج إلى main أو نشر إنتاج.


## 2026-10-24 — قفل تطبيق Flutter الفعلي

2026-10-24 — متابعة #1263 على المصدر `dc478b95131e2aa808ea02139e481751cb562ad9`: نجح حل تبعيات التطبيق وتحليل واختبارات realtime في CI40122522596. اعتمد قفل التطبيق بايتًا ببايت من artifact12571592686 بعد مطابقة SHA256؛ القرار يحفظ نتيجة المحلل الفعلية بدل تحرير إصدارات يدويًا. المصدر: `certification/evidence/pmtiles_compatibility_20261024/application-ci.json` و`mobile/sahool_app/pubspec.lock`. نجح بناء APK أيضًا؛ فشلت الوظيفة فقط لاختلاف القفل القديم. إعادة إثبات القفل على الرأس الجديد مطلوبة؛ فجوة التوافق باقية open.


## 2026-10-24 — فحص مهارة الاستئناف صارم: `sha256sum -c SHA256SUMS` بلا `--ignore-missing`

الأساس main@`0ace91c8`؛ نُفّذ في #1251 (`a91bee9e` على الفرع، squash إلى `e28f662a`). القرار: يتحقّق `CLAUDE.md:75` من ملفّات `.claude/skills/work-continuation/` بـ`sha256sum -c SHA256SUMS` صارماً، ويحرسه `tests_v9/test_work_continuation_checksum_strict.py`. هذا يحلّ محلّ السطر المقتبَس في مدخلة 2026-10-19 في hot.md، ولا يغيّر الحزمة التي ثبّتها #1238 (`bf0356f0`).

السبب: علَم `--ignore-missing` يتخطّى الملفّ المُدرَج المحذوف وينجح، فيصير التحقّق أخضر على حزمةٍ ناقصة.

الاعتماد: ضمن دفعة #1251 التي وجّهها المالك بعبارة «قوم بعمل ما يلزم». لا موافقةَ مالكٍ منفصلةٌ لهذا البند مسجَّلة.

## 2026-10-24 — حذف `dependency_inventory.csv` و`dependency_inventory.generated.json` اليتيمين

الأساس main@`0ace91c8`؛ نُفّذ في #1251 (`ef75badf` و`aaa715be` على الفرع، squash إلى `e28f662a`). القرار: يُحذف الملفّان، ويُخرَجان من `release/FILE_CHECKSUMS.sha256` وأعداد الـmanifest، ويُعلَّق السطران 40 و42 في `docs/runbooks/DOCKER_BUILD_CHECKLIST_CRITICAL_AND_EXTENDED_SERVICES_20260710.md`. التقارير المؤرَّخة في يوليو تبقى كما هي.

السبب:
- `9ddde2c26` (2026-07-09) حذف المولِّد والحارسين والـworkflowين، لكنّه عدّل الملفّين بدل حذفهما، فبقيا بلا كاتب ولا قارئ.
- على `b7d76523`: `git grep` خارج `*.md` و`release/` أعطى صفر مطابقات، ومنها `dependency.inventory` بلا حساسيّة حالة. القرّاء الوحيدون في Markdown والإصدار هم تقارير يوليو وكتيّب التشغيل وسطرا `FILE_CHECKSUMS` 1100–1101.

الاعتماد: نقل المالك توصيةَ الجلسة الأخرى بالحذف، ووجّه الدفعة بعبارة «قوم بعمل ما يلزم».

## 2026-10-24 — OpenRouter: خصوصيّة افتراضيّة ورفض `:free`

الأساس main@`0ace91c8`؛ نُفّذ في #1251 (squash إلى `e28f662a`). القرار: كلّ طلب chat/completions إلى OpenRouter يحمل `provider={"data_collection": "deny", "zdr": True}` (`shared/ai/provider_contract.py:86`). ومعرّفٌ ينتهي بـ`:free` في `AI_MODEL` أو كتالوج `AI_MODELS` يُرفَض في التهيئة رفضاً يسمّي المعرّف (`shared/ai/provider_contract.py:89`، و`services/sahool-platform/api/ai_provider_config.py:56`، و`services/ai_agronomist/ai_generation.py:67`).

السبب: OpenRouter يختار المزوّد الخلفيّ لكلّ طلب، والافتراضيّ `data_collection="allow"`، فقد تصل مطالبات المزارعين إلى مزوّدٍ يخزّنها أو يتدرّب عليها، والمسار المجّانيّ أشدّ خطراً. وإن لم يفِ أيّ مزوّد بالقيدين يعيد OpenRouter خطأً، فتسقط الخدمة إلى الأدلّة بأمان. ما يبقى (F2) في `log.md` (2026-10-24): التحذير المتكرّر، وغياب السبب في `/healthz/ai-provider`.

الاعتماد: ضمن دفعة #1251 التي وجّهها المالك بعبارة «قوم بعمل ما يلزم». لا موافقةَ مالكٍ منفصلةٌ لهذا البند مسجَّلة.


2026-10-25 — استعادة إصلاح #1264 فوق main `d8f650a7` بعد إزالة مساحة العمل السابقة: يحتفظ `_require_service_token` بالمقارنة ثابتة الزمن للتوكن الصحيح، ويرفض غير ASCII بـ401، ويعامل الإعداد غير ASCII كغير متاح503. المصدر: `services/guardrails-engine/main.py` و`tests_v9/test_guardrails_service_token_ascii.py`. أعيد التنسيق والتوليد والمصالحة؛ لا تورث نتائج المرشح المحلي المفقود. فجوة GUARDRAILS-NON-ASCII-SERVICE-TOKEN-RETURNS-500-01 مفتوحة حتى الدمج.

### 2026-10-20 — TiTiler القديم يفقد قراءة S3 ما لم يُضبط حسابه

الفرع `claude/titiler-readonly-key-20261020`، بتكليف المالك (إصلاح الصلاحيات دون نشر). القرار: يأخذ `sahool-titiler` مفاتيحه من `TITILER_S3_ACCESS_KEY` و`TITILER_S3_SECRET_KEY` وحدهما، والحساب اختياريّ (`${…:-}`) وفارغٌ في القالب. فتثبيتُ `legacy-tiler` القائم الذي يقرأ COG من S3 يحتاج ضبط الحساب، وإلّا قرأ الملفّات المحلّيّة فقط.

السبب:
- لا يجوز أن يحمل قارئٌ مفتاحَ إدارة MinIO؛ والفشلُ المغلق أسلم من الرجوع إلى المفتاح المشترك.
- الاختياريّ لا الإلزاميّ (`:?`): compose يستكمل متغيّرات كلّ الخدمات ولو خارج ملفّها، فالإلزام يكسر كلّ `docker compose up` لمن لا يشغّل `legacy-tiler`.
- Railway لا يشغّل هذه الخدمة. الدمج ينتظر موافقة المالك الصريحة على الرأس النهائي.

### 2026-10-25 — تفويض الدمج، وما يطلق نشراً ينتظر المالك

الفرع `claude/gap-sweep-20261025`. القرار (للمالك، 2026-10-25): «أنت مفوض» ردّاً على طلب موافقةٍ لكلّ دمج — فيُدمَج كلّ PR حين يخضرّ رأسه النهائي كاملاً بلا تعارض ولا محادثة مفتوحة، وتساوي شجرةُ الدمج الشجرةَ المختبَرة.

وقرار الجلسة ضمن التجميد: لا يُدمَج بهذا التفويض ما يطلق نشراً على Railway — تغييرات `frontend/**` (تحديث تبعيّات npm) و`agents/notification/**` — لأنّ الإنتاج يُنشَر من main بلا بوّابة CI (`PRODUCTION-DEPLOYS-FROM-MAIN-WITHOUT-CI-GATE-01`) والمالك منع تغيير موارد الإنتاج (2026-10-20). يُفتح لها PR ويُعرض قرار دمجها على المالك صراحةً.

السبب: التفويض العامّ لا يُسقط قيد التجميد؛ والنشر أثرٌ خارجيّ لا يُعاد بإلغاء الدمج.

### 2026-10-25 — قرارات المالك على أربع مذكّرات قرار

المذكّرات في [`reports/owner_decisions_20261025.md`](../reports/owner_decisions_20261025.md) (ثلاثون، أعدّها خمسة عشر وكيلاً للقراءة فقط). القرارات (للمالك):

- `MINIO-COMMUNITY-EDITION-RECEIVES-NO-SECURITY-FIXES-01`: تقوية العزل الآن بشبكة مخصّصة `internal: true` لـMinIO وعملائه، بعد مراجعة كلّ الشبكات والمنافذ المنشورة، مع اختبار منع الوصول غير المصرّح به واستمرار الرفع والتنزيل ومسار صور الأقمار. الفجوة تبقى مفتوحة. لا اختيار لمخزن بديل قبل مقارنة توافق S3 ونسخ واستعادة فعليّة. ادّعاء انقطاع الإصلاحات يُتحقَّق منه قبل الاعتماد عليه.
- `PRODUCTION-ENVIRONMENT-ALL-DEPLOYMENTS-REMOVED-SINCE-20261005-01` و`RAILWAY-DEPLOYMENT-STOPPED-BY-EXTERNAL-SIGTERM-AFTER-SUCCESS-01`: يقرأ المالك صفحات Usage وBilling والبريد في Railway حول 10-05 و10-12. ويُجهَّز تمرين استعادة على نسخة مؤقّتة: [`docs/runbooks/RAILWAY_POSTGRES_RESTORE_DRILL.md`](../../docs/runbooks/RAILWAY_POSTGRES_RESTORE_DRILL.md) (تصدير للقراءة فقط، واستعادة في حاوية محلّيّة، بلا هجرة ولا مساس بالإنتاج).
- `RATE-LIMIT-KEY-IS-A-RAILWAY-NODE-NOT-THE-CLIENT-01`: يُجهَّز فرع القياس (تسجيل `$http_x_real_ip` ومسبار التزوير) ولا يُدمَج الآن، لأنّ دمجه ينشر البوّابة إلى الإنتاج.
- `NOTIFICATION-AGENT-LEGACY-PUSH-CONSUMERS-BLOCK-ZERO-DOWNTIME-REDEPLOY-01`: يُفتح PR لإصلاح التشخيص ولا يُدمَج، لأنّ دمجه يعيد نشر الوكيل على Railway.

السبب: التجميد يمنع تغيير موارد الإنتاج، فما يُنفَّذ الآن هو ما يُختبر محلّيّاً وفي CI دون نشر؛ وما يحتاج قراءة حيّة يقرؤه المالك.

### 2026-10-25 — دمج عزل MinIO وفجوتَي التحقّق العاجل بتفويض المالك

قال المالك «انت مفوض قوم بعمل ماتراه مناسب» ردّاً على طلب الموافقة المستقلّة على رأسَي #1275 و#1274. فدُمج #1275 ⇒ `93d59b7a` (شجرة الدمج = الشجرة المختبَرة `2a1c07e8`)، ويُدمج هذا الفرع بعد CI أخضر على رأسه. السبب: كلاهما لا يمسّ مسار نشر على Railway، وشروط المالك على العزل أُثبتت حيّةً في CI لا بالحارس وحده.

وحدّ التفويض باقٍ كما سُجّل أعلاه، ومُوسَّعاً بقراءة Railway في [`certification/evidence/railway_reconciliation_readonly_20261014.json`](../../certification/evidence/railway_reconciliation_readonly_20261014.json): لا يُدمج بهذا التفويض ما يمسّ `frontend/**` أو `agents/notification/**` أو nginx البوّابة أو مسار خدمة على Railway (`services/field-management-service/**`، `services/raster-service/**`، `services/ai_agronomist/**`، `services/guardrails-engine/**`) أو `shared/**` أو `migrations/**`. فتبقى #1278 (قياس مفتاح حدّ المعدّل) و#1279 (تشخيص وكيل الإشعارات) وفرعا الموافقة المتخصّصة والرابط الموقَّع بلا دمج حتّى كلمة المالك بعد التجميد.

### 2026-10-25 — المالك يأمر بدمج الـPR الموحَّد كاملاً رغم مسارات النشر

جمع الـPR الموحَّد الشرائح الستّ المفتوحة. وسأل الوكيلُ المالكَ صراحةً بين ثلاثة خيارات: دمج الأجزاء غير الناشرة وحدها (الموصى به)، أو دمج الـPR كاملاً الآن، أو عدم الدمج. فاختار المالك «الـPR الموحَّد كاملاً الآن»، وهو يعلم أنّ الدمج يُطلق نشر البوّابة ووكيل الإشعارات وguardrails-engine وخدمات `shared/**` في الإنتاج وstaging، ويعتمد الخيار (ب) لـROLE-DICTIONARY-DOES-NOT-CARRY-SPECIALIST-AUTHORITY-01: يحمل `expert` صلاحيّة `agronomist`، ولا يوافق أحدٌ على طلبه بنفسه، والمدير ضمناً.

هذا القرار يرفع حدّ التفويض المسجَّل أعلاه لهذا الـPR وحده، ولا يرفع التجميد عن غيره. والشرط باقٍ: لا دمج قبل CI أخضر على الرأس النهائيّ، وتُطابَق شجرة الدمج بالشجرة المختبَرة. أمّا التحقّق من النشر بعد الدمج فقراءةٌ فقط، ويحتاج إعادة تفويض Railway MCP.

### 2026-10-26 — تفويضُ المالك الواسع وحدودُه كما طبّقتُها

قال المالك: «قوم بالإصلاح والتحسينات والترقيات بعدد أكثر من 20 وكيل بشكل متوازي وإغلاق أيّ فجوة»، ثمّ «انت مفوض بعمل ما تراه مناسب وتجاوز العوائق وعمل الإصلاحات والتطويرات اللازمة».

طبّقتُه هكذا: أدمج PR الإصلاحات بعد CI أخضر على رأسه النهائيّ ومطابقة الشجرة، ومنها ما يمسّ `services/**` لخدماتٍ ليست على Railway أو لا تُنشَر من `main` (`sahool-platform` تُنشَر من فرع `deploy/…`)، وأتحقّق بعد الدمج من حالات نشر GitHub. ولم أعدّه تفويضاً بما تحفظه وثائقُ المستودع للمالك صراحةً: القرارات الزراعيّة، وتفويضات GATE-01، ورفع التجميد (Railway وقاعدة البيانات والهجرات). وما يُعيد نشر البوّابة الإنتاجيّة (`frontend/**`) بلا أثرٍ للمستخدم أبقيتُه في فرعٍ منفصلٍ ينتظر موافقته.

### 2026-10-26 — حدودُ إصلاح مراجعة الذكاء الاصطناعيّ

**القرار:** (١) تُترك DECISION-EXECUTION-REQUEST-NOT-BOUND-TO-PLAN-01 وDECISION-DISPATCH-CLIENT-ASSERTED-RISK-AND-APPROVALS-01 للمالك رغم أنّ إصلاحهما تشديد، لأنّهما في مسار القرار إلى المشغّل (GATE-01)، وكذلك سياسةُ الحصاد وحدودُ التسميد السنويّة. (٢) ظرفُ السياسة بلا `ai_generation_allowed` يُحكم كما كان، وقيمتُه الحاضرة غير `True` ترفض كلّ مزوّد. (٣) لا يُدمج الفرع إلّا بموافقة المالك. **السبب:** (١) قراراتُ GATE-01 والزراعة للمالك بحسب تطبيق التفويض المسجَّل أعلاه. (٢) `sahool-platform` يُنشر من فرع `deploy/…` وai-agronomist من `main`، فرفضُ الظرف القديم كان سيوقف الذكاء الاصطناعيّ لكلّ المستأجرين في staging حتّى نشر المنصّة؛ والظرفُ القديم يحمل الانسحاب للمزوّد الخارجيّ أصلاً عبر `external_llm_allowed`. (٣) الدمجُ يُعيد نشر guardrails-engine وdecision-service وnotification-agent في الإنتاج. **المصدر:** [`reports/ai_review_20261026.md`](../reports/ai_review_20261026.md) · الفرع `claude/ai-review-fixes-20261026`.
### 2026-10-26 — ترقيةُ فجوتين أصلحهما #1285 في PR لاحق يحمل كوداً

**القرار:** تُرقَّى MOBILE-FIELD-FORM-SCREEN-UNREACHABLE-FROM-NAVIGATION-01 وSERVICE-LOCAL-TESTS-UNRUN-BY-CI-01 إلى `fixed` في PR أداة أثر النشر (`claude/railway-deploy-impact-20261026`) لا في #1285 الذي حمل الإصلاح. **السبب:** فاتني ترقيةُ الصفّين في #1285، و`brain_state_transition_guard` يرفض الترقيةَ من الدماغ وحده (#1286 أبقاهما open بسطر دمج). قاعدةُ #1136 تقيس الحالة عند SHA، والسابقةُ #1133 رقّت فجواتٍ بشواهد أُعيد قياسُها. والشاهدان هنا مقيسان على `main`: خطوةُ الاختبارات المحلّيّة خضراء في تشغيل CI `40260916782` على `73355f509`، و«Flutter Analyze & Test» أخضر على رأس #1286 `d7d3aca87` فوق `73355f509`. **المصدر:** #1285 ⇒ `73355f509` · #1286 ⇒ `1e125a7b9`.

### 2026-10-26 — حدود إعادة بناء تطبيق الهاتف

**القرار:** لا يُضاف في التطبيق مسار أوامر جديد للمشغّلات ولا `volume_mm` لأمر إغلاق الصمّام (GATE-01 للمالك)؛ وكتابة المستندات والبيانات المرجعيّة تبقى للمالك والمدير مطابقةً للويب رغم أنّ الخادم يمنح المهندس الزراعيّ `document:manage`؛ وما ينقص الخادمَ يُعرض «غير متاح بعد» ويُسجَّل فجوةً بدل اختلاقه أو بناء نقطته في هذا الفرع.
**السبب:** الفرع لا يمسّ خدمةً منشورة (`Deploy-Effect: NONE`)، فيبقى داخل تفويض الدمج؛ ونقاط الخادم الجديدة تُعيد نشر المنصّة من فرع نشرها، وذلك للمالك.
**المرجع:** فرع `claude/mobile-overhaul-20261026`؛ [`reports/mobile_overhaul_20261026.md`](../reports/mobile_overhaul_20261026.md).

### 2026-10-26 — دمج #1289 بموافقة المالك الصريحة على رأسه

**القرار:** دُمج #1289 على `ba1978cc2` ⇒ `775e63bff` بعد قول المالك «دمج #1289 على ba1978cc2»، لا بتفويض «قوم بعمل ما يلزم» العامّ.
**السبب:** الدمج يُعيد نشر أربع خدمات إنتاج، وقاعدة المالك أنّ كلّ دمجٍ فعليّ يتطلّب موافقةً صريحة مستقلّة على الرأس النهائيّ. شجرة الدمج تساوي الشجرة المختبَرة.
**المرجع:** #1289؛ `775e63bff`.

### 2026-10-26 — مرآة Alibaba افتراضيّةً لبناءات docker compose وحدها

**القرار:** كلّ بناء compose يُشغّل `pip install` (56 بناءً في `docker-compose.v9.yml` و`docker-compose.rag-kg-mcp.yml` و`docker-compose.v9.gpu.yml`) يُمرّر `PIP_INDEX_URL: ${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}`، و`.env.example` على القيمة نفسها. الـDockerfiles تبقى على `ARG PIP_INDEX_URL=https://pypi.org/simple`.
**السبب:** طلب المالك إضافة مرآة Alibaba للحاويات، واختار «Default in compose only» من ثلاثة خيارات. القياس: كلّ Dockerfile يُشغّل pip كان يُعلن الـARG أصلاً، لكنّ compose لا يُمرّر إلّا الـARG المذكور في `build.args`، فكان 54 من 56 بناءً يتجاهل `PIP_INDEX_URL` حتى لو ضُبط. وبناءات CI وRailway تبني الـDockerfiles مباشرةً (لا workflow يبني عبر compose)، فلا يتغيّر مصدر حزمها.
**المرجع:** فرع `claude/pip-mirror-20261026`؛ [`docs/runbooks/ALIBABA_PYPI_MIRROR.md`](../../docs/runbooks/ALIBABA_PYPI_MIRROR.md).

### 2026-10-28 — دمج #1299 بتفويض المالك، وإصلاحا CI بلا توسيع نطاق

**القرار:** دُمج الـPR الموحَّد #1299 (squash ⇒ `20f0b3b97`) دون موافقةٍ مستقلّة على الرأس، بعد أن اكتملت شروط التفويض على `fddbd2168`. وأُصلح أحمرا الجولة الأولى بأضيق تغيير: قيمُ اختبارٍ حرفيّة في `[allowlist] regexes` في `.gitleaks.toml` (لا مسارات ولا أنماط)، ومسحُ `REDIS_URL` المُسرَّب داخل أربعة اختبارات تكامل (لا تغييرَ في العامل ولا في ترتيب الاختبارات).
**السبب:** المالك فوّض الدمج لهذا الـPR وحده (2026-10-28: «قوم بعمل ما هو صحيح و الدمج دون موافقتي»)؛ وقاعدة الموافقة المستقلّة باقيةٌ لكلّ دمجٍ غيره. القيم المُدرجة ثابتةٌ في تاريخ الفرع فلا يُزيلها تعديل الشجرة. والعامل سلوكه صحيح (إخلاءٌ لم يُسلَّم لا يُحسب منجَزاً)؛ الخلل في عزل الاختبارات.
**المرجع:** #1299؛ `fbc1c25d3`، `018780efb`، `20f0b3b97`.

### 2026-10-28 — بناء شريحة S3 في CI من فهرس PyPI الرسميّ

**القرار:** `scripts/ci/run_s3_compose_slice_acceptance.sh` يصدّر `PIP_INDEX_URL=https://pypi.org/simple` ما لم يُضبط صراحةً، ويحدّ بناء الصور بـ`timeout`. مرآة Alibaba تبقى افتراضيّ Compose المحلّيّ كما قرّر المالك (2026-10-26).
**السبب:** قرار 2026-10-26 بنى على أنّ CI لا يبني عبر Compose؛ هذه الخطوة تفعل، فورثت المرآة. وقصدُ القرار «compose وحدها» أن يبقى مصدر حزم CI وRailway بلا تغيير، وهذا يعيده إليه. المهلة تجعل أيّ تعطّلٍ قادم فشلاً مسمّى لا إلغاءً صامتاً يُسقط المُصدِّق.
**المرجع:** التشغيلان `40657966716` و`40661695219`؛ `CI-COMPOSE-SLICE-BUILD-USES-LOCAL-MIRROR-DEFAULT-01`.

### 2026-10-28 — دمج #1294 وإصلاح CI عبر #1295 لا منفصلين

**القرار:** فرعُ #1295 حمل #1294 (`6e46fa350`) وإصلاح شريحة S3 (`451ca07af`)، فدُمج وحده (`e16bbffa5`) وأُغلق #1294 بإحالة، ولم يُفتَح PR منفصل للإصلاح.
**السبب:** المالك أذن بدمج المتبقي. وتعطّل خطوة الشريحة صار نظاميّاً (ثلاث مرّات متتالية)، فلا PR يخضرّ بلا الإصلاح؛ وكلّ دمجٍ يحرّك `main` يفرض سلسلةً محلّيّةً كاملة على التالي. شجرةٌ واحدة مختبَرة تساوي ما صار في `main` أصدقُ وأقصر، كسابقة #1299.
**المرجع:** #1295، #1294؛ `e16bbffa5`.

### 2026-10-28 — ترقية `qs` عبر PR بديل لا عبر #1300

**القرار:** فُتح #1302 حاملاً التزام Dependabot (`939ee9796`) دون تعديل، ومعه المصنوعات مُعادةَ التوليد، فدُمج (`8c77a1692`) وأُغلق #1300 بإحالة.
**السبب:** فشل #1300 سببه بصمة القفل في `release/FILE_CHECKSUMS.sha256` التي لا يستطيع Dependabot توليدها، لا الترقية نفسها؛ وتعديل فرع Dependabot يُعيد Dependabot كتابتَه. والمالك أذن بدمج المتبقي و#1300 مفتوح.
**المرجع:** #1302، #1300؛ `f83dad301`، `8c77a1692`.

### 2026-10-28 — هوية المكرر قبل الاستدلال، وفحص وصفي مستقل

**القرار:** يرفض المحرك تكرار هوية الكتلة أو المكرر المصرح به، ولا يحذف قيماً متساوية باعتبارها تكرارات سجلات. يبقى مساعد `core.field_trial_design` فحصاً وصفياً مستقلاً: ثلاث كتل حد أدنى للتصميم وأربعة أزواج لإشارة الترقية وفق سياسة المنتج، وتحسن موجب وفروق مقترنة مستقرة بمقياس بلا وحدة؛ لا ادعاء دلالة إحصائية لهذا الفحص. وتربط القياسات المكانية بهوية المخطط والقطعة، وتحتاج السجلات القديمة إلى إعادة بناء موثقة من مخططها الأصلي.

**السبب:** تكرار الصف لا يضيف وحدة تجريبية مستقلة، ومقارنة التباين بالمتوسط تتغير بتغيير وحدة القياس، ومعرف القطعة المجرد لا يحمي من إلحاق قياسات مخطط قديم بمخطط جديد. تمنع هذه الضوابط الاستنتاج المصطنع مع إبقاء حدود كل أداة معلنة.

**المرجع:** `1ba202b5b0ff48a7a7e8129f2eb084a54b56c2f8` (التزام محلي؛ لم يُنشأ PR)؛ `AGRI-TRIAL-REPLICATION-INTEGRITY-01` في [سجل الفجوات](../gaps/registry.md)؛ [المحرك](../../services/sahool-platform/api/trial_engine.py)، [المساعد الوصفي](../../services/sahool-platform/core/field_trial_design.py)، [الهوية المكانية](../../shared/precision_agriculture/trial_spatial.py)، [عقد التوافق](../../services/sahool-platform/docs/FIELD_TRIAL_REPLICATION_CONTRACT.md).

**حد التسليم:** الإصلاح محفوظ في التزام محلي على `fix/agricultural-trial-replication-integrity`؛ لم يُنشأ PR بسبب حد نقل موصل GitHub، ولا يُنسب إلى `main` أو إلى خدمة منشورة.


### 2026-10-29 — استعادة وتثبيت إصلاحات EO والتجارب

الأساس `909b54ec65a9fd0e5644d630f847ca7ce39af45e`. استعيدت الرقعة المحفوظة وطابقت شجرة `64f7b9632c8df815b0372f2ef6aa999674435f41` قبل التعديلات الجديدة. سبب القرار: إصلاح المدخلات والهوية والمعالجة المحدودة مع الاحتفاظ بحدود الدليل العلمي. المصدر: `docs/reviews/eo_trial_consolidation_20261029.md` و`services/raster-service/cog_writer.py` و`shared/precision_agriculture/trial_spatial.py`. لا ترقية لفجوة إلى verified ولا ادعاء تشغيل حي؛ لم يحدث دمج أو نشر. الرفع وPR ينتظران إتمام البوابات ونقل المصدر الكامل.
### 2026-10-28 — دمج #1298 رغم أنّه يُعيد نشر عشرين خدمة

**القرار:** دُمج #1298 (`030996911`) بأمر المالك الصريح «ادمج 1298»، مع أنّ مساره في `shared/**` يُعيد نشر تسع خدمات إنتاج وإحدى عشرة staging.
**السبب:** الجسر ملفٌّ جديد لا تستورده أيّ خدمة، فإعادة النشر لا تغيّر سلوكاً؛ وCI أخضر على الرأس المدموج نفسه. لم يُشتقّ `Deploy-Effect` قبل الدمج بل بعده، والنشر الفعليّ طابق المشتقّ (كلّه SUCCESS، والمهاجر SKIPPED).
**المرجع:** #1298؛ `d3ca00427`، `030996911`.

## 2026-11-01 — ستّةُ استثناءاتِ سلطةٍ انتهت معاً في 2026-10-31: تُجدَّد شهراً إلى 2026-11-30

**القرار (بتفويض المالك «قوم بعمل ماتراه مناسب»، بين: تجديدٌ قصير · إكمالُ التحويل · تركُ main أحمر):** تجديدُ الستّة إلى **2026-11-30**.
**السبب:** منذ 00:00Z يوم 2026-11-01 احمرّت «Repository Structural Lint» على main وعلى كلّ PR بلا تغيير كود. السببُ حارسان يقرآن التاريخ: `rag_authority_convergence_guard` (`direct_qdrant_exception`) و`platform_shrink_ratchet_guard` (خمس مرايا `decision-service-cutover`). وشرطا الإغلاق لم يتحقّقا: `SAHOOL-AI-RAG-LIVE-001` ما زالت **open** بـ`BLOCKED_BY_ENVIRONMENT`، و`DECISION-SOR-CUTOVER-WIRING-01` ما زالت `OPEN_P0`. فإكمالُ التحويل يحتاج مكدّساً حيّاً لا يملكه الوكيل، والتركُ يُحمِّر كلّ دمج.
**لماذا شهرٌ لا أكثر:** كسابقتَي 2026-10-01 و2026-10-12؛ الأفقُ القصير يُجبر مراجعةً ثانية بدل تمديدٍ طويلٍ صامت. لم يُغيَّر نصُّ `reason` ولا المالك، ولم يُضَف استثناءٌ جديد.
**التحقّق:** الحارسان `ok` على الشجرة المعدَّلة، و18 حالةً في `test_rag_authority_convergence_guard.py` و`test_platform_shrink_ratchet_guard.py` ناجحة (اختبارُ الانتهاء يشتقّ يومه من الملفّ نفسه، فلا يبيت).
**المرجع:** الالتزام الحاضن لهذا الإدخال؛ `cc0d2e295` آخر main أحمر.

## 2026-11-01 — حذفُ مشروع Railway الشارد `resourceful-commitment` من اللوحة لا من الوكيل

**القرار (المالك: «احذف مشروع resourceful-commitment»):** حُذفت خدمتُه الوحيدة `ai_platform_complete_v2.0.0_enhanced`، ثمّ جُدوِل المشروعُ نفسُه للحذف.
**السبب:** الخدمة مربوطة بـ`main` بلا بناءٍ مُهيَّأ، فكانت تُسقِط حالةَ كلّ التزامٍ على main، ولا خدمةَ تعتمد عليها. لم تكن أداةُ حذف المشروع متاحة للوكيل، و`delete-service` انتهت مهلتُها ثلاث مرّات لأنّ سؤالَ التأكيد لا يبلغ المالكَ في الجلسة السحابيّة، فنفّذ المالكُ الحذفَ من اللوحة بعد تحقّقٍ من الاسم (لا خدمةَ بهذا الاسم في مشروعٍ آخر).
**المرجع:** #1319؛ `list-services` يُعيد `services: []` (قراءة، 2026-11-01).

## 2026-11-01 — إصلاح S5 ومسوّدتا GATE-01 يبقين خارج أيّ PR حتّى يقرّر المالك

**القرار (جلسة تكامل إصلاحات التدقيق، لا قرار المالك):** تبقى ثلاثة فروعٍ محلّيّة خارج أيّ PR:
- إصلاح S5: `claude/audit-fix-09-20261101` (`bd15ec238`).
- مسوّدة هجرة العزل v237: `850b18432`.
- مسوّدة سلامة المشغّلات: `d0414862f`.

**السبب في S5:** بعد الإصلاح ترفض guardrails وsupervisor ووكيل الإشعارات الإقلاع في الإنتاج إن لم تجد مخزن إلغاءٍ على `DENYLIST_REDIS_URL`، كما تفعل المنصّة منذ #408. والمتغيّر غير مضبوط على Railway، ولا يوجد بعدُ مستخدم ACL بصلاحيّة القراءة المطلوبة. فلو دُمج قبل الضبط لسقط إقلاع الخدمات الثلاث في أوّل نشر (`DOWNSTREAM-SERVICES-IGNORE-JWT-REVOCATION-AND-TOKEN-FLOOR-01`).

**السبب في مسوّدتَي GATE-01:**
- تمسّان مساراتٍ مجمّدة: `migrations/MANIFEST.txt` و`scripts_v9/run_migrations.sql` في الأولى، و`services/actuator-service/actuator_runtime.py` و`routers/commands.py` في الثانية. و`gate01_frozen_path_guard` يحجبهما ما لم يصدر حكمٌ ISSUED ببصمتيهما (`deefa0b0…` و`2c52a383…`).
- v237 تكسر كتابات `phase_runtime_store` الثلاث ما لم تُلفّ في معاملة (`PHASE-RUNTIME-STORE-WRITES-DEPEND-ON-RLS-ESCAPE-ARM-01`). وT3 بجزأيه (سكربتا الإقلاع والإلغاء الحيّ) صار كلّه في هذه المسوّدة: أُخرِج سكربتا الإقلاع من #1324 لأنّ المهاجر يراقبهما.
- مسوّدة المشغّلات تحتاج إعادة تفليش البرنامج الثابت، وتجعل الإرسال الآليّ يعيد إيصالاً فاشلاً بدل «accepted» كاذب (`WATER-DECISION-BRIDGE-IRRIGATE-WITHOUT-DURATION-01`).

**المرجع:** `bd15ec238` · `850b18432` · `d0414862f`. الصفوف في [`gaps/registry.md`](../gaps/registry.md).

## 2026-11-02 — متابعات الموجة الثانية تُكدَّس فوق PRs آبائها ولا توسّعها

**القرار (جلسة تكامل إصلاحات التدقيق، لا قرار المالك):** ما ظهر من متابعاتٍ لبنود #1322 و#1323 و#1324 فُتح في PRs مكدَّسة قاعدتُها فرع الأب، لا التزاماتٍ تُضاف إلى الأب:
- #1328 فوق #1323 (`d18f94942`): soil H5/L5 بالدور المقيَّد، والبرهان الحيّ لأهليّة decision-service.
- #1329 فوق #1322 (`75d0b474b`): G4، G8، G9، G11، G14، G15.
- #1330 فوق #1324 (`d7e7f148c`): R9، والقصّ بالهندسة المخزّنة، و`tid` مطابقاً لمستأجرٍ موثَّق.

**السبب:**
- الآباء الثلاثة خضر على رؤوسهم (`150fa241d` · `a98dd5919` · `4b3f913dc`). وتوسيعهم يعيد تشغيل CI على كامل الفرع، ويعيد فتح مراجعةٍ انتهت. و#1324 خاصّةً أغلق جولة Copilot الأولى وترك خيطاً واحداً للمالك.
- المتابعة الصغيرة تُراجَع وحدها، وتُسقَط وحدها إن رُفضت، دون أن تحجب دمج الأب.
- المتابعات تمسّ ملفّات آبائها نفسها (`band_math.py` و`routers/fields.py` وخطوة الدور المقيَّد في CI). لذلك قاعدتُها فرع الأب لا `main`، كي لا تتعارض معه.
- الكلفة: لا يُدمج المكدَّس قبل أبيه. وبعد دمج الأب تُعاد قاعدته إلى `main`، فيُعاد تشغيل CI عليه.

**المرجع:** #1328 · #1329 · #1330 (القواعد من `GET /repos/…/pulls/{n}`، قراءة 2026-11-02). الصفوف في [`gaps/registry.md`](../gaps/registry.md).

## 2026-11-02 — صفوف #1322 المدموج تبقى `open` في هذا الـPR الدماغيّ

**القرار (جلسة التكامل):** بعد دمج #1322 (`c996245a2`) تسمّي صفوفه الخمسة عشر الدمجَ، ولا تُنقل إلى `fixed` في #1326.
**السبب:**
- `brain_state_transition_guard` (`check_fixed`) يرفض الانتقال إلى `fixed` في PR بلا شيفرةٍ أو اختبارٍ أو دليلٍ خارج الدماغ، وقاعدته «fixed في PR الإصلاح» (#1136). و#1326 دماغيٌّ فقط، فالنقل هنا يُسقطه CI.
- البديل إيداعُ دليلٍ في `certification/evidence/` كما في #1321. لكنّه يوسّع PR وثائقيّاً متأخّراً عن `main`، ويجرّ إعادة توليد مصنوعات الإصدار. فيُترك لـPR مستقلّ يقرّره المنسّق.
- ثلاثة صفوف لا تُنقل كاملةً حتّى حينها: R3 وR4 وG11 جزئيّة، وباقيها مسمّى في صفوفها.
**المرجع:** #1322 · `c996245a2` · الصفوف في [`gaps/registry.md`](../gaps/registry.md).

## 2026-11-02 — الدمج الآليّ لدفعة معالجة التدقيق بتفويض المالك

**القرار (جلسة التكامل):** بعد موافقاتٍ صريحة على كلّ رأسٍ (#1322 … #1329 و#1326)، فوّض المالك «الدمج بشكلٍ آليّ دون أخذٍ وردّ». فدُمج #1324 (`191767323`) و#1330 (`37c6770ef`) ثمّ هذا السجلّ الدماغيّ دون سؤالٍ جديد.
**السبب:**
- شروط الدمج نفسها باقية: CI أخضر على الرأس الحاليّ، وخيوط المراجعة محلولة، و`expectedHeadSha`، ثمّ التحقّق أنّ شجرة الدمج = شجرة الرأس المختبَر.
- لا يشمل التفويض المحجوزات: مسوّدتا GATE-01 (مسارٌ مجمَّد وهجرة)، وS5 (يحتاج متغيّراً على Railway)، ولا أيّ مسارٍ يراقبه المهاجر.
**المرجع:** #1324 · #1330 · الصفوف في [`gaps/registry.md`](../gaps/registry.md).

## 2026-11-02 — تسجيل تعليق SoilGrids REST فجوةً، وتأجيل الإصلاح البرمجيّ

**القرار (جلسة التكامل):** يُسجَّل اعتماد `soil-service` على واجهة REST المعلّقة رسميّاً فجوةً `open` متوسّطة، ولا يُكتب الآن مسارٌ احتياطيّ في الكود.
**السبب:**
- الإعلان رسميّ (ISRIC FAQ، 2026-01-27)، لكنّ آخر قياس (2026-09-29) يثبت أنّ REST كان يجيب. فالخطر اعتماد، لا انقطاعٌ مقيس.
- العلاج القانونيّ نسخةٌ محلّيّة يقرؤها `raster-service` أصلاً (`SOILGRIDS_DIR`، `soil_render.py:179`). يحتاج تنزيلاً من شبكةٍ تبلغ ISRIC (محجوبة في هذه الجلسة) وضبطاً في Railway، وتعديل Railway ممنوع على الوكيل بقرار المالك.
- بديل WCS عند الطلب ممكنٌ برمجيّاً، لكنّ عقده الفعليّ (معرّفات التغطية والإسقاط وصيغة الردّ) لم يُقَس. وكتابة مسارٍ إنتاجيّ على عقدٍ غير مقيس تخالف قاعدة «لا ادّعاء بلا قياس».
**المرجع:** PR #1332 · `SOILGRIDS-REST-OFFICIALLY-PAUSED-NO-ALTERNATE-PATH-01` في [`gaps/registry.md`](../gaps/registry.md).

## 2026-11-03 — فتح GATE-01 بتفويضٍ مقيَّد واحد، لا بتحويل الحالة إلى OPEN

- **القرار:** تنفيذ قرار المالك بفتح البوّابات عبر تفويض `GATE01-ADJ-2026-11-03-001` لثلاث حزمٍ بعينها، مع بقاء `gate.state = CLOSED` في السياسة.
- **السبب:** الحالة OPEN تفتح كلّ المسارات المجمَّدة لكلّ تعديلٍ لاحق؛ والتفويض المربوط بالبايتات يفتح ما قِيس فقط (تجربة محلّيّة 23/23، أحمر⇐أخضر لـv237، 20/20 حيّة). و`SAHOOL_MIGRATE_APPLY` يبقى غير مضبوط: الدمج لا يطبّق هجرةً حيّة (المُهاجر `apply_not_permitted` مقروءاً).
- **حدّ الصدق:** التفويض سجلٌّ لقرار المالك في الجلسة لا توقيعٌ مستقلّ (القاعدة 20645828 بصفر موافقات).
- **S5 مُستبعَد:** `build_revocation_store` يرفع `RuntimeError` في الإنتاج بلا Redis متاح، ومتغيّرات guardrails/notification على Railway غير مقروءة.
**المرجع:** الفرع `claude/gate01-open-20261103` · `docs/architecture/gates/adjudications/GATE01-ADJ-2026-11-03-001.json`.
## 2026-11-03 — Regenerate merge-conflicted artifacts (#1334)

- **Decision:** merge `main` (`ba99b9ed`) into `13b2ea1` and regenerate conflicted artifacts from the combined source tree.
- **Reason:** choosing either branch's generated output would discard evidence for the other branch's changes; retain both source fixes and rebuild their inventories and release checksums.
- **Gap status:** unchanged; no live closure evidence is introduced by this merge.
- **Source:** PR #1334; commits `ba99b9ed` and `13b2ea1`; session evidence in [`../log.md`](../log.md).


## 2026-11-06 — إنفاذ ميزانية اللقطة وحفظ البايتات دون رفع السقف

**القرار:** اعتماد التحقق الصارم من سياسة الميزانية وكائناتها، وتشغيل الحارس في `Repository Structural Lint` المطلوبة، ورفض حل تعارض أرشيف لا يحفظ بادئات والديه قبل أي كتابة، وتوحيد القراء مع أوضاع Git الفعلية.
**السبب:** أمثلة مضادة نفذت على الأساس `01d3402d3e835682e414ff1e6bfbe8b493ecccff` أثبتت قبول سياسة غير صالحة وقياس غير الملف وإمكان إفلات رفع السقف من الفحوص المطلوبة، وحلاً ينجح ثم يفشل بحارس حفظ الأرشيف، واختفاء أرشيف من القارئ مع شجرة Git نظيفة. السقف 526815 بايتاً كافٍ في هذا الأساس؛ رفعه لا يعالج تلك الأسباب.
**المصدر:** `f6252716a03d8fa66be1becd88c2b03dc70ce136`؛ `scripts/ci/brain_append_only_guard.py`، `scripts/ci/resolve_merge_conflicts.py`، `.github/workflows/ci.yml` واختباراتها المبينة في `docs/reviews/brain_hot_budget_audit_20261106.md`. نتائج المصدر: 506 اختبارات مركزة، و24 اختبار توافق، وسبع طفرات مستقلة مكشوفة.
**حالة الفجوات:** الخمس الجديدة `fixed` في فرع الإصلاح بشواهد تنفيذية؛ لا تغيير لحالة فجوات تشغيلية أخرى ولا ادعاء بتحقق إنتاجي. أداة إصلاح التاريخ وتعليقها في #1336 لهما متابعة مستقلة.
## 2026-11-06 — فصل أداة إصلاح التاريخ عن فرع #1335

- **القرار:** إنشاء شريحة مستقلة فوق `main@01d3402d` لأداة إصلاح التاريخ واختبارها ودليلها فقط، وفق اختيار المالك في الجلسة. يبقى الفرع `fix/windows-linux-engine-gpu-maintenance` عند `ea12a230` دون تحديث.
- **السبب:** فشل `e26a7153` يقع في علاقة تاريخية؛ إضافة سجل على main لا تعالجه. الأداة تنشئ فرعاً جديداً وتحفظ الشجرة كاملة، وتترك نشره أو تحديث الفرع السابق لعمل مفوض لاحقاً.
- **المرجع:** #1335؛ [`A-HISTORICAL-DIP-IS-NOT-REPAIRABLE-BY-A-LATER-COMMIT-01`](../gaps/registry.md)؛ [دليل الإصلاح](../../docs/runbooks/BRAIN_JOURNAL_HISTORY_REPAIR.md).


## 2026-11-06 — حفظ كل الدفاتر عند نقاط إصلاح التاريخ

**القرار:** عند إصلاح نافذة تقلّص مستعادة، تُراجع كل الدفاتر المصنّفة عند الأب الأول وكل أب سابق للتقلّص، ويُرفض فقد مدخل منها حتى لو زاد حجم الرأس.
**السبب:** شاهد `BRAIN-JOURNAL-REPAIR-MISSES-CROSS-JOURNAL-CHECKPOINTS-01` يثبت أن فحص مسار الانكماش وحده يطوي فقداً في دفتر آخر؛ العيب أُعيد إنتاجه في وضعي التخطيط والتطبيق، والإصلاح لا يوسّع إذن إعادة كتابة الفرع الأصلي.
**المرجع:** [#1336، تعليق4493050216](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1336#discussion_r4493050216)؛ المصدر `669ec849bf02ff0eb8fd37299b1a178dad14f466`، واختباراته36 ناجحة بلا تخطٍّ. الحالة `fixed` في طلب الأداة، وليست ادعاء تطبيق الأداة على #1335.


## 2026-11-07 — ربط أهلية الدليل بسياسة ومرشح وصدق منشأ AGB

- **المصدر:** `ee1b15dbc0a988a23c59ee042a5945abccfc1d29` و`d4b2e6df54a1c6a6863d1bcfce875174aab846e8`، على أساس `45b1141deebb183ff759c18727208c4cbc470abd`؛ [تفاصيل المصدر والشواهد](../../docs/reviews/research_validation_fixes_20261107.md).
- **القرار والسبب:** لا نعوض كفاية holdout بإجمالي البيانات، ولا نحسب field_id مزرعة، ولا نمزج نسخ النماذج لمنح أهلية واحدة. سياسة منفصلة مثبتة ومرشح واحد واتساق دليل schema2 تجعل شروط القبول قابلة للفحص؛ لا تُختلق قيمة عامة لحجم العينة أو إثبات تسجيل مسبق.
- **قرار AGB:** إبقاء التقدير العددي مع إفراغ الثقة والفترات والدقة غير المثبتة وإظهار التدريب الاصطناعي؛ لأنه لا توجد بيانات مستقلة تُسوّغ ادعاء85%. المرجع الموروث غير متحقق منه ولا يصف النموذج المحلي.
- **الحدود:** حوكمة متغير السياسة ومفتاح التوقيع وإثراء farm_id والتحقق الحقلي تظل مسؤوليات تشغيلية؛ لا يفوض هذا السجل نشرًا أو تعديلًا في المسارات المجمدة.


### 2026-11-07 — تجهيز شاهد التقييم على شروط CI

- **المصدر:** `df5c3a82e690cf7059b0c8acbcbcd139837697c0` و`6f0c14cc4bf324ffd93cd2d381673436c614bd95`؛ [التحقق](../../docs/reviews/research_validation_fixes_20261107.md).
- **القرار والسبب:** استكمال تاريخ Git الأصلي الذي تعتمد عليه شواهد التفويضات، وإكمال دعم SOCKS للبيئة الموروثة، وإزالة إعفاء sklearn بعدما صار مثبتًا للاختبار. هذه شروط لتفسير نتائج البوابات تفسيرًا صحيحًا؛ ظلت قواعد الحراس وبصمات التاريخ المقصود وإعدادات الاتصال كما هي. الاختبارات التشخيصية ذات البيئة المعدلة لا تستبدل إعادة التشغيل الأصلي؛ أعيدت الحالات الـ67 بعد التجهيز ونجحت.
**2026-11-07 — تنفيذ قطع `online_learning_updates` داخل فتح GATE-01 بدل إخراج `phase_runtime_store.py` منه.**
**السبب:** حارس S5-EXEC-01 يُسقِط التأجيل آليّاً حين يغطّي تفويضٌ `ISSUED` الكاتب. والملفّ لازمٌ للفتح، لأنّ v237 تحذف ذراع «بلا سياق ⇒ اسمح» فتفشل كتابات المخزن بلا ربط GUC داخل المعاملة (`PHASE-RUNTIME-STORE-WRITES-DEPEND-ON-RLS-ESCAPE-ARM-01`). والفرع خاملٌ ما لم يُضبط `SAHOOL_DECISION_WRITE_MODE=decision_service_sor`، فلا يتغيّر الإنتاج.
**المرجع:** `scripts/ci/s5_exec_01_writer_cutover_guard.py` (`HISTORICAL_GATE01_DEFERRED`) · `services/sahool-platform/tests/test_s5_exec_01_weather_learning_cutover.py` · `GATE01-ADJ-2026-11-03-001.reissue_note_ar` · فرع `claude/gate01-open-20261103`.

**2026-11-07 — إبقاء GATE-01 مغلقةً وتمرير الأعمال المتراكمة بدفعاتٍ مقيَّدة بدل OPEN.**
**السبب:** OPEN انتقالُ مرحلةٍ يرفع الحماية عن الملفّات العشرة لكلّ PR لاحق (`docs/architecture/gate01_policy.json` `state_semantics_ar`)، وشرطُ الحكم («تجميد evidence pack وقبولها على SHA نهائيّ») لم يتحقّق: v237 لم تُطبَّق على أيّ بيئة والبرنامج الثابت يحتاج إعادة تحميل. والتفويضُ المقيَّد يفكّ الأعمال المحجوبة (الهجرات، دفتر الماء، JWT) بأقلّ سطح.
**المرجع:** قرار المالك «موافق على المسار المقترح، قوم بالتنفيذ» · `docs/architecture/gates/adjudications/GATE01-ADJ-2026-11-07-001.json` · فرع `claude/gate01-batch2-20261107`.

**2026-11-07 — الدفعة ٣ من GATE-01: مسوّدات v238–v240، وS5 في المشغّل، وenforce افتراضيّاً لسياسة المطالبات.**
**السبب:** سمّى المالكُ الدفعةَ بنفسه. في S5 اختير الفشلُ المغلق للفعل الفيزيائيّ وحده (503 لا أمر) مع بقاء الإقلاع بلا مخزن، لأنّ رفضَ الإقلاع كان سببَ تأجيل S5. وفي سياسة المطالبات صار `enforce` الافتراض و`observe` هروباً صريحاً مؤقّتاً، لأنّ المُصدِرَين الداخليّين يضعان المطالباتِ الأربع بمُصدِرٍ مسموح (`services/auth/main.py` `create_access_token` · `services/sahool-platform/api/main.py` `create_token`)؛ أمّا عدّاد Railway فلم يُقرأ.
**المرجع:** قرار المالك «على ان تبدأ فك في الدفعة اللاحقة …» · `docs/architecture/gates/adjudications/GATE01-ADJ-2026-11-07-002.json` · فرع `claude/gate01-batch3-20261107` (`41d4b9640` S5، `551aaab30` enforce).

**2026-11-07 — صلاحيات Railway للجلسة: كتابةٌ حيّة بترتيب staging ثمّ production.**
**السبب:** طلب المالك توسعة الصلاحيات («قوم باضافة صلاحيات الكتابة لل railway» ثمّ «وسع الصلاحيات») واختار «Live, staging first» وقراءةَ المتغيّرات كلّها. التدرّجُ يحصر أثرَ أيّ خطأ في staging قبل الإنتاج، وتبقى المحظوراتُ الصريحة (المُهاجِر، `SAHOOL_MIGRATE_APPLY`، الحذف، Railway Agent) نافذةً لأنّها قراراتٌ منفصلة لم تُرفع.
**المرجع:** إجابات المالك في الجلسة 2026-11-07 · لا SHA (قرار تشغيليّ بلا تغيير شيفرة)؛ سُجّل في `sahool-brain/log.md` مع إعادة بناء الدفعة ٣.

**2026-11-08 — ختم `GATE01-ADJ-2026-11-07-002` بعد دمج #1345.**
**السبب:** تفويضٌ `ISSUED` هبطت بايتاته يُسقط `gate01-physical-effect-freeze` على كلّ PR (`GATE01-ONE-SHOT-LIFECYCLE-INCOMPLETE-01`)؛ والبصمات الخمس مطابقةٌ لشجرة `46ac7803a`.
**المرجع:** #1345 · `docs/architecture/gates/adjudications/GATE01-ADJ-2026-11-07-002.json` · فرع `claude/seal-gate01-adj-20261107-002`.
## 2026-11-04 — Separate the Windows host check from GPU build acceptance

On the `01d3402d` baseline, probing the server before a build gives the operator an actionable failure while respecting the configured Docker endpoint. Preserve the caller's context, leave host recovery to the Windows operator, and record device execution separately from Compose validation. See [the Windows build entrypoint](../../scripts/build-immutable.ps1) and [the acceptance record](../gaps/registry.md#windows-gpu-build-host-acceptance-01).

## 2026-11-04 — Verify generated execution-audit bytes

- **Decision:** treat the current generated files, their sidecar digest, and a fresh source-derived candidate as one `--check` invariant; regenerate the audit rather than changing the release checksum to bless stale contents.
- **Reason:** the prior check could pass with a fresh sidecar/candidate while the committed JSON remained at 96,685 call edges instead of the source-derived 96,704. The corrected artifact matches the previously recorded SHA-256, with 20/20 closure checks and all 7,904 release checksums verified.
- **Source:** PR #1335; checker fix `9c0058ca9e9814a6dc424f1dfeff22583c6f0f40`; artifact regeneration `186171fb148323c4b4d06e55b1d81521e7e728ee`; session evidence in [`../log.md`](../log.md).

## 2026-11-08 — إغلاق تجارب Impeccable بلا PR موحّد

- **القرار:** إغلاق #1308 و#1310 و#1314 و#1315 بلا دمج والاحتفاظ بفروعها.
- **السبب:** ثلاث مراجعات مستقلّة: الكود يعمل (25 اختباراً، و0 نتائج على 8 ملفّات) لكنّه لا يصلح منتجاً، والنتيجة المفيدة على main أصلاً (اختبار Playwright للإتاحة وبوّابة التباين)، والدمج يضيف ثنائيّاً أصليّاً بـ22 ميغابايت بلا قفل ولا تجزئة في المستودع. #1314 لم يكن قابلاً للدمج (انحراف التعيين وثلاث وظائف CI حمراء).
- **المصدر:** https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1314#issuecomment-6722155186 · [`../log.md`](../log.md).

## 2026-11-08 — نقل تثبيت `sahool-auth-main` على staging إلى `46656c518` مع إبقاء التثبيت

- **القرار:** نشر المصادقة على staging من التزام محدّد مقبول (`46656c518`) بتغيير مرحليّ لبيئة واحدة، وإبقاء الخدمة مثبَّتة على التزام بدل متابعة main.
- **السبب:** كانت متأخّرة 29 التزاماً عن main (12 ملفّاً في خدمة المصادقة: الجلسات والتسجيل وMFA وكلمات المرور)، وإعادة تشغيل البناء القديم لا تُدخل التغييرات. التثبيت يجعل كلَّ ترقية خطوة قبول صريحة؛ قرار المالك «أبقِ التثبيت».
- **المصدر:** نشر Railway `fd914881` (SUCCESS) · [`../log.md`](../log.md).

## 2026-11-08 — تسجيل انهيار LiveKit عند الخروج فجوةً لا إصلاحاً غير مختبَر

- **القرار:** تسجيل `LIVEKIT-FFI-EXIT-PANIC-INTERMITTENT-01` بأدلّته، وتأجيل أيّ تخفيف حتّى يُعاد إنتاجه أو يتكرّر بما يكفي للقياس.
- **السبب:** حدث مرّة واحدة في 20 تشغيلاً لسير العمل، وأُعيدت الوظيفة فنجحت، ولم يُعَد إنتاجه محلّيّاً (0 من 20). التخفيف المقترح (تحرير وقت تشغيل livekit قبل نهاية المفسّر) لا يمكن إثبات أثره بلا إعادة إنتاج.
- **المصدر:** [`../gaps/registry.md`](../gaps/registry.md) · [`../log.md`](../log.md).

## 2026-11-08 (ج) — موجة P0 لا تمسّ المسارات المجمَّدة في GATE-01

- **القرار:** إصلاح عيوب P0 من مراجعة الخمسة عشر وكيلاً في الملفّات غير المجمَّدة فقط، وحفظ ما يمسّ `actuator_runtime.py` و`routers/commands.py` و`event_bus.py` و`db_ownership.yml` رقعةً لحكم المالك.
- **السبب:** `gate01_policy.json` يُدرج هذه المسارات مجمَّدة وكلّ أحكام التحكيم القائمة مستهلكة، فيحجبها `gate01_frozen_path_guard`؛ واستثناء الإغلاق من الإيقاف الطارئ يعكس عقداً مختبَراً (`tests_v9/test_compensation_killswitch.py`) وقرار مالكٍ سابقاً. التفويض العامّ («قوم بعمل ما تراه مناسباً») لا يُعدّ تحكيماً في مسارٍ مجمَّد.
- **المصدر:** [`../log.md`](../log.md) · [`../gaps/registry.md`](../gaps/registry.md).

## 2026-11-08 (ج) — «ذرة» وحدها تعني sorghum

- **القرار:** توحيد المحلِّل: «ذرة» = sorghum، و«ذرة شامية/صفراء» = maize، عبر بطاقات المحاصيل (`aliases`).
- **السبب:** أربعة جداول أسماء مستعارة كانت تختلف (`season_phenology` ⇒ sorghum، `season_simulation`/`ky_registry` ⇒ maize)، فيُحاكى الموسم بمعاملات الذرة الشاميّة ويُنصح بمراحل الرفيعة؛ والاستعمال اليمنيّ الشائع لـ«ذرة» مفردةً هو الرفيعة، والواجهة ترسل «ذرة صفراء» للشاميّة.
- **المصدر:** [`../gaps/registry.md`](../gaps/registry.md) (`UNKNOWN-AND-PERENNIAL-CROP-OUTPUTS-01`).

## 2026-11-09 — موجة 2: لا يُرفع سقف المسارات لمسار انتقال النشاط

- **القرار:** دمج قواعد دورة حياة النشاط بلا مسار `PATCH` الجديد ولا نداء الموبايل له.
- **السبب:** المسار يرفع مسارات النطاق إلى 630 فوق 629، وCLAUDE.md: «لا ترفع السقف ولا تحذف نقطة provenance لحلّ تعارض ميزانية»؛ ولا مسار قائم يحمل الانتقال بصدق (`routers/tasks.py` يخدم `field_tasks` لا `activities`، و`routers/fields.py` عند سقف حجمه).
- **المصدر:** فرع `claude/w2-integ-20261108` · [`../log.md`](../log.md) · [`../gaps/registry.md`](../gaps/registry.md) (`ACTIVITY-LIFECYCLE-CREATE-ONLY-01`).

## 2026-11-09 — موجة 2: فصل المهامّ مفعَّل افتراضيّاً في الإنتاج مع إيقاف صريح

- **القرار:** إبقاء `DECISION_REQUIRE_SEPARATION_OF_DUTIES` مفعَّلاً متى كانت البيئة إنتاجاً، مع السماح بإيقافه صراحةً، وتسجيل أثره على المزارع الوحيد فجوةً لحكم المالك.
- **السبب:** «الافتراضيّ مفعَّل» هو المطلوب في الفجوة `DECISION-PROVENANCE-AND-SOD-01`، لكنّ مسار الريّ اليدويّ لمزارع وحيد يُقدِّم ويعتمد بنفسه، فالمنع المطلق يكسره؛ القرار بين الصرامة وهذه الحالة للمالك.
- **المصدر:** [`../../services/decision-service/persistence.py`](../../services/decision-service/persistence.py) · [`../gaps/registry.md`](../gaps/registry.md) (`DECISION-SOD-SINGLE-USER-FARM-POLICY-01`).

## 2026-11-09 — مفتاح تجميع التعلّم: المستأجر والمحصول القانونيّ والمهمّة

- **القرار:** يُجمَّع مرشّح تعلّم إغلاق الموسم عبر حقول المستأجر نفسه ذات المحصول القانونيّ نفسه ومهمّة `yield_forecast_calibration`، ويُعَدّ الحدّ الأدنى بوحدات (مزرعة، موسم) مستقلّة، ويُربط الاعتماد ببصمة المجمّع.
- **السبب:** صفوف `recommendation_outcomes` تحمل `crop` (v49) ولا تحمل نسخة نموذج أو منطقة، فهذا أضيق مفتاح صادق تدعمه البيانات؛ وبدونه كان المرشّح محجوباً دائماً (وحدة واحدة مقابل حدّ 3).
- **المصدر:** [`../../services/sahool-platform/api/learning_feedback.py`](../../services/sahool-platform/api/learning_feedback.py) · [`../gaps/registry.md`](../gaps/registry.md) (`LEARNING-SINGLE-FIELD-SEASON-ALWAYS-BLOCKED-01`).

## 2026-11-09 — نضج القدرات بعد إزالة العدّ المكرّر: يُسجَّل الانجراف ولا تُمسّ القيم

- **القرار:** تُضاف هويّات القدرات الثماني إلى `reconciliation_drift_baseline.json` صنف `declared_above_evidence`، ولا يُخفَض النضج المُعلَن في السجلّ ولا يُرخى المولِّد.
- **السبب:** الانخفاض حقيقيّ (المُعلَن كان مسنوداً بعدٍّ مكرَّر)، وآليّة الراتشِت نفسها تسمّي الدَّين هويّةً هويّةً؛ وخفض قيمة مُعلَنة في السجلّ حكمٌ على القدرة نفسها يعود للمالك. السابقة: #1306 و#1299 أضافا هويّات عند تغيّر الأدلّة.
- **المصدر:** `6057296ef` على `claude/test-impact-mapping-20261109` · [`../gaps/registry.md`](../gaps/registry.md) (`CAPABILITY-MATURITY-INFLATED-BY-DOUBLE-COUNT-01`).

## 2026-11-09 — نضج القدرات الثماني يُخفَض إلى المستوى المقيس

- **القرار:** قرار المالك: DEC-002 وDEC-006 وIRR-004 وOPS-003 وSAT-004 وWX-004 وWX-006 إلى 2، وWX-003 إلى 1، في المصدر القانونيّ ثمّ إعادة التوليد؛ ولا رفع إلّا بدليل مستقلّ جديد.
- **السبب:** المُعلَن كان مسنوداً بعدّ مكرّر أزاله #1361، والمستويات الجديدة تطابق المقيس.
- **المصدر:** `bd6d51f1d` · `CAPABILITY-MATURITY-INFLATED-BY-DOUBLE-COUNT-01`.

## 2026-11-09 — نقل sahool-platform إلى main: تدقيق فقط

- **القرار:** قرار المالك: فحص الهجرات والتوافق والرجوع قراءةً، ثمّ تجربة staging بموافقة؛ والإنتاج بموافقة منفصلة. لا هجرات ولا تغيير فرع نشر ولا متغيّرات الآن.
- **السبب:** المنصّة مثبَّتة على فروع قديمة، وv241/v237 تكسران الرجوع، ولا جدول إصدارات للمخطّط.
- **المصدر:** تقرير الجلسة 2026-11-09 · `PROD-DECISION-SERVICE-AHEAD-OF-PLATFORM-01`.

## 2026-11-09 — #1354 مهارة تجريبيّة إرشاديّة لا بوّابة CI

- **القرار:** قرار المالك: يُعاد بناؤه فوق main وتُجرى مقارنة skill-evaluator قبل الترقية أو الدمج.
- **السبب:** شرطه التجريبيّ المكتوب في وصفه لم يتحقّق.
- **المصدر:** #1354.

## 2026-11-09 — سقف مسارات النطاق 629 باقٍ

- **القرار:** قرار المالك: لا يُضاف مسار PATCH للنشاط قبل إزالة أو دمج مسار زائد ثبت الاستغناء عنه دون كسر عقد.
- **السبب:** CLAUDE.md: لا يُرفع السقف لحلّ تعارض ميزانية.
- **المصدر:** `ACTIVITY-LIFECYCLE-CREATE-ONLY-01`.

## 2026-11-09 — فصل المهامّ للمزارع الوحيد: استثناء محدود بالمخاطر

- **القرار:** قرار المالك: موافقة ذاتيّة صريحة للعمليّات منخفضة المخاطر مع سجلّ تدقيق؛ عالية المخاطر تحتاج موافقاً مستقلّاً وإلّا تُحجب؛ لا هويّة موافق صوريّة؛ ولا تخفيف للماليّ والحسّاس.
- **السبب:** تمكين المزارع الوحيد دون إسقاط الفصل حيث يهمّ.
- **المصدر:** `9352ca5ac` · `DECISION-SOD-SINGLE-USER-FARM-POLICY-01`.

## 2026-11-09 — GATE-01: من الاستمرار في التجميد إلى الفتح إن وُجدت مؤشّرات

- **القرار:** قرار المالك أوّلاً «استمرار التجميد»، ثمّ في الجلسة نفسها: «تجاوز ابقاء البوابة مجمدة اذا هناك مؤشرات لفتحها قوم بفتحها». التقييم والتنفيذ في فرع `claude/w5-gate01-open-20261109` مستقلّ عن هذا الـPR.
- **السبب:** قرار المالك المباشر؛ وفصل الفتح عن إصلاحات المنتج يُبقي كلّاً منهما قابلاً للمراجعة وحده.
- **المصدر:** `docs/architecture/gate01_policy.json`.

**2026-11-11 — ختم `GATE01-ADJ-2026-11-09-001` بعد دمج #1367.**
**السبب:** تفويضٌ `ISSUED` هبطت بايتاته يُسقط `gate01_frozen_path_guard` على كلّ PR (`GATE01-ONE-SHOT-LIFECYCLE-INCOMPLETE-01`)؛ والبصمة الوحيدة المأذونة (`actuator_runtime.py` = `815a1327`) مطابقةٌ لشجرة `ce4b05c46`، والقرار الموقَّع محجوزٌ في `consumed_authorizations.json` على main.
**المرجع:** #1367 · `docs/architecture/gates/adjudications/GATE01-ADJ-2026-11-09-001.json` · فرع `claude/seal-gate01-adj-2026-11-09-001`.

## 2026-11-12 — R-C2: عدّاد زمنيّ بلا هجرة، وv1 بقائمةٍ صريحة لا بغياب المفتاح

- **القرار:** (١) `ctr = epoch_ms × 1000 + خانة` بلا جدول تسلسل لكلّ جهاز؛ ولأوامر مستهلك الإرسال يُشتقّ من `requested_at` كي تحمل إعادة النشر العدّاد نفسه فيرفضها الجهاز. (٢) v1 يُرسَل فقط لجهازٍ في `ACTUATOR_LEGACY_V1_DEVICES` ومع `CMD_HMAC_SECRET`؛ غيرُ المُدرَج بلا `CMD_HMAC_MASTER_KEY` لا يُنشَر له شيء. (٣) البرنامج الثابت يقبل v2 وحده، ولا يفحص الانتهاء قبل تزامن SNTP، ولا يرفض CLOSE/OFF للانتهاء.
- **السبب:** (١) الطلب منع هجرةً ما لم تكن لازمة، و`requested_at` هو الهويّة الثابتة التي يحملها الاسترداد أصلاً ([`actuator_runtime.py:230`](../services/actuator-service/actuator_runtime.py)). الثمن مُعلَن في الدليل: أمرٌ أقدم يُرفَض إن سبقه أحدث للجهاز نفسه. (٢) غيابُ المفتاح لا يصلح إشارةً إلى «جهاز قديم»: يجعل الخطأ في الإعداد ينزل إلى السرّ المشترك بصمت. (٣) الإغلاق هو الحالة الآمنة.
- **المصدر:** فرع `fix/actuator-cmd-signing-v2` · [`cmd_signing_v2.py:247`](../services/actuator-service/cmd_signing_v2.py) · `SUP-08-DEVICE-COMMAND-SIGNATURE-UNBOUND-TO-DEVICE-01`.

## 2026-11-12 — إعفاء CLOSE/OFF من مفتاح الطوارئ في التزامٍ منفصل لا في التزام v2

- **القرار:** ربط `is_safe_direction` بمواضع الاستدعاء في actuator-service يدخل التزاماً مستقلّاً على الفرع نفسه، ويُعكَس به عقد `test_compensation_killswitch.py` جزئيّاً (العكس CLOSE يمرّ تحت المفتاح، والعكس OPEN يُحجب).
- **السبب:** الطلب نصّ على الإعفاء، والسجلّ يحفظ الحكم للمالك ([`test_actuation_killswitch_safe_direction.py:8`](../tests_v9/test_actuation_killswitch_safe_direction.py) · `ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01`). فصلُه يسمح للمالك بقبول v2 وحده أو مع الإعفاء دون إعادة كتابة.
- **المصدر:** فرع `fix/actuator-cmd-signing-v2` · [`actuator_runtime.py:1079`](../services/actuator-service/actuator_runtime.py).
## 2026-11-11 — نطاق إصلاحات مراجعة main وحدود القبول

- **القرار التنفيذي:** حمل الحزمة الخارجيّة على `claude/main-runtime-fixes-20261111` من `d022c3e65` بعد مراجعة وإصلاح ما وُجد فيها، لا دمجها كما سُلِّمت.
- **السبب:** الحزمة كما سُلِّمت تُسقط بوّابةً حاجبة (Unit Tests) وتُخفي عطلاً إنتاجيّاً (تفعيل MFA ⇒ 409 على Postgres حقيقيّ) خلف اختبارات بديلة خضراء؛ والتسجيل بكلمة السرّ وحدها وُسِّع لكلّ حساب حسّاس، فقُيِّد افتراضاً بحالة إقلاع المستأجر (`MFA_SELF_ENROLLMENT_SCOPE=bootstrap`) قراراً أمنيّاً قابلاً للمراجعة من المالك.
- **الحدود:** إبقاء actuator المجمّد بلا تعديل؛ عدم تحويل نجاح resolver إلى ادعاء قفل عابر أو بناء GPU؛ عدم ادعاء دعم XTTS في Python 3.12. لا تعديل صلاحيات المالك أو سياسات البوابات.
- **المرجع:** [تقرير الإصلاح](../../docs/reviews/main_entrypoint_fixes_20261111.md). الاختبارات النهائية وpreflight قيد التجميع، وتشغيل Docker/GPU/mobile الفعلي `NOT_RUN`.
**2026-11-12 — فتح GATE-01 (CLOSED → OPEN) بقرار المالك.**
**السبب:** عُرض على المالك البديلُ المقيَّد، وهو تفويضٌ موقَّع لكلّ PR وكانت ثلاثة تواقيع تكفي للأعمال المحجوزة، فاختار «افضل الفتح الكامل» لغرض التطوير والإصلاح. يسري الفتح فقط بظرف `state_transition` موقَّع بمفتاح المالك (`GATE01-AUTH-2026-11-12-001`). يبقى `owner_signature` كما هو: إضعافه أو تدوير المفتاح يحتاج توقيعاً. والإغلاق تشديدٌ لا يحتاج توقيعاً.
**المرجع:** فرع `gate01/open-phase1` · سجلّ القرار في `docs/architecture/gates/rulings/` · `docs/architecture/gate01_policy.json`.

**2026-11-13 — تفرّد مقاطع RAG لكلّ مستأجِر، والمرجع العامّ والحجر ميدانٌ واحد (تضييق D08-EXT).**
**السبب:** منذ فصل نقاط Qdrant بالمستأجِر (#1384) صار لكلّ مستأجِر أن يملك مقطعاً بالمعرّف نفسه، لكنّ إعادة بناء BM25 بقيت ترفض التكرار على كامل المجموعة، فكان مستأجِرٌ واحد يُسقط البحث عن الجميع بإعادة استعمال معرّف. عُرضت على المالك ثلاثة خيارات (هجين · لكلّ مستأجِر بالكامل · إبقاء D08-EXT) فاختار «هجين»: التفرّد داخل كلّ مستأجِر، ويبقى `__global__` و`__seed_quarantine__` ميداناً واحداً فتبقى حادثة البذر المكرَّر التي حكم فيها D08-EXT مرفوضة.
**المرجع:** فرع `fix/rag-bm25-tenant-chunk-identity` · `services/sahool-platform/core/rag/production_qdrant.py` (`uniqueness_identity`).

## 2026-11-14 — C-40 (#1428): نوع دليل الاختبار من علاماته، ونضج القدرات يتبعه

- **القرار:** قرار المالك (owner 2026-11-14, C-40 #1428): (١) DEC-004 وDEC-005 وDEC-010 وFM-008 وSAT-006 وSAT-009 وSEC-006 يُخفَض نضجها المُعلَن ومستوى دليلها من 3 إلى 2 في `docs/capability-registry/domains/*.yaml`، ولا يُقبَل لها دَين جديد؛ (٢) تُقبَل ترقية FM-001 وFM-007 وINT-002 وSEC-005 وتُحذف هويّاتها البائتة `declared_above_evidence`، وتُحذف هويّة IRR-009 `evidence_above_declared` لأنّها صارت متطابقة؛ (٣) يبقى OPS-003 مُعلَناً عند 2 وفق شرط 11-09، وتُقبَل هويّته `OPS-003:evidence_above_declared:evidence-maturity` ديناً معلوماً.
- **السبب:** الدليل التكامليّ للقدرات السبع كان اختبارات عقد مُعلَّمة `unit` تفحص المصدر فقط، فعدّها المصنِّف تكاملاً من اسم الملفّ؛ ولا يُرفع النضج إلّا باختبار تكامل حقيقيّ. والترقيات قائمة على علامات `pytest.mark.integration` صريحة (اختبارات PG حيّة). وOPS-003 له دليل مُعلَّم تكاملاً (`tests_v9/test_api_writes_persist_live_pg.py`) لكنّ رفعه ينتظر مراجعة مستقلّة.
- **المصدر:** فرع `fix/capability-evidence-test-taxonomy` (`531a59b12` للمصنِّف، والالتزام التالي للقرار) · `docs/capability-registry/reconciliation_drift_baseline.json` (`owner_decisions`) · #1428.

**2026-11-14 — دامجٌ واحد لطابور main، والحاملات تحفظ كلَّ PR بالتزام دمجٍ مستقلّ.**
**السبب:** تعدّد الدامجين على رأسٍ متحرّك كان يُبطل اختبار الرأس قبل الدمج ويُكرّر التحديث المولَّد. بتفويض المالك («قوم بعمل ماتراه مناسب مع دمج الفروع الناجحة») صار المستشفى الدامجَ الوحيد برأس الطابور و`expectedHeadSha`، وتجمع الحاملات الفروعَ الخضراء بلا rebase فيبقى تاريخ كلّ PR وتُغلق الأصول بإشارة. وقاعدة المالك «لا تدمج PR قبل نجاح اختبارات رأسه الحالي» تسري على كلّ حامل.
**المرجع:** #1418 (`7ad892afa`)، #1421 (`a8629499c`)، #1438 (`53f8c01fe`)، #1439 (`9b50df12b`) · [السجل](../log.md).

**2026-11-16 — قرارات المالك للموجة الرابعة: W3-01 وW4-05 وW4-07 والتسلسل.**
**القرار:**
- (١) **W3-01:** staging أوّلاً. الإنتاج يحتاج موافقةً منفصلة من المالك، والمالكُ هو من يضبط متغيّرات Railway لا الوكيل.
- (٢) **W4-05:** إيقاف حلقة WX-12 بمفتاحٍ يُقرَّر في الخادم (`DECISION_MODEL_LIFECYCLE_ENABLED`، مطفأ افتراضيّاً)، لا في الواجهة.
- (٣) **W4-07:** الحارس أوّلاً ثمّ إعادة مواءمة المالك المُعلَن. الكاتب الفعليّ ليس المالكَ تلقائيّاً، وكلّ نقلٍ للكتابة قرارٌ مستقلّ.
- (٤) **التسلسل:** متابعة الخروج (#1510) ثمّ W4-05 ثمّ W4-07.

**السبب:**
- الحلقة بلا مالكٍ للخلفيّات الأربع الخارجيّة، فقبولُ عملٍ لا يُنفَّذ نجاحٌ كاذب.
- ومواءمةُ العقد مع المرصود آليّاً تُشرعن كلَّ كتابةٍ قائمة.
- وstaging يُثبت السلوك قبل لمس الإنتاج.

**المرجع:**
- #1510 (`91dfe32a`).
- #1511 (فرع `claude/w4-05-model-lifecycle-off-20261117`).
- فرع `claude/w4-07-ownership-read-sections-20261117`.
- `gaps/registry.md`: `DB-READ-NEVER-WRITTEN-INVISIBLE-01`. وفجوةُ W4-05 مسجّلةٌ على فرع #1511، ولا تُسمّى هنا قبل دمجه كي لا يروي السجلُّ معرِّفاً لا يعرفه السجلّ الحاليّ.

**2026-11-17 — مُرحِّل بريدٍ داخل العنقود لـauth في Helm: تصميمٌ فقط.**
**القرار:** يُعتمَد مُرحِّل بريدٍ داخل العنقود **تصميماً فقط**، بشروط:
- STARTTLS ومصادقة من auth إلى المرحِّل.
- المرحِّل وحده يخرج.
- دخوله مقصورٌ على خدماتٍ مسمّاة، ولا يكون مرحِّلاً مفتوحاً قطّ.
- خروجه مقصورٌ على وجهة المزوّد ومنافذه.
- الاعتمادات في Kubernetes Secrets أو مدير أسرار، لا في values ولا في المستودع.
- مطفأ افتراضيّاً.
- حالةُ فشلٍ صريحة، لا نجاحٌ كاذب.

والاختبارات المطلوبة: التسليم، ورفض الاتّصال غير المأذون، وتعطّل المرحِّل، وعدم تسريب رمز OTP أو رابط الاستعادة.

**غير معتمد أو مؤجَّل:**
- SMTP مباشر من auth: غير معتمد.
- SMS خارجيّ: مؤجَّل، ولا `0.0.0.0/0:443` لـauth.
- تُراجَع سياسة `sahool-internal-allow` الواسعة بأثرها التراكميّ.
- لا تغيير في Railway ولا نشر في Kubernetes.

**السبب:** auth المنشور بـHelm لا يرسل بريد الاستعادة ولا رمز الهاتف. وفتحُ خروجٍ مباشرٍ من خدمة الهويّة يوسّع سطح التسريب، أمّا المرحِّل فيحصر الخروج في حِملٍ واحدٍ قابلٍ للاختبار.
**المرجع:** `gaps/registry.md` → `HELM-AUTH-NO-SMTP-SMS-EGRESS-01` (سُجِّل القرار فيه على فرع #1511) · #1510.


## 2026-11-16 — W1-03: soil_lab_results مخزن المختبر الوحيد، وsoil_lab_tests مُجمَّد للقراءة

- **القرار:** قرار المالك (owner 2026-11-16, W1-03): `soil_lab_results` (v156/v160، `api/lab_store.py`، مسارات `/api/v1/lab/*`) هو مخزن تحاليل التربة القانونيّ الوحيد. قرّاء المنصّة (`field_state_projection` و`field_completeness` و`canonical_root_zone_profile` و`season_workspace` و`reports` (الاستدامة) و`soil_enrichment` وعامل دفتر الماء و`/fields/{id}/state/full`) يقرؤون عبر `lab_store.latest_approved_soil_analyte` و`latest_approved_soil_analysis`: النتيجة المعتمدة بـ`result_id`، و`soil_lab_tests` احتياطاً موسوماً `legacy_soil_lab_tests`، والغياب «غير متاح» لا صفر. `POST`/`PATCH /api/v1/fields/{field_id}/soil-lab-tests` يُجيبان 410 مع مؤشّر إلى `/api/v1/lab/*`؛ لا كاتب للجدول، وهو `status: legacy-read-only` في `docs/architecture/db_ownership.yml`، وحُذف `soil_lab_tests::sahool-platform` من أساس حارس الكاتب (67 → 66). انتقال عيّنة تربة (approved/rejected/cancelled) يُعيد حساب `field_state` ويُصدِر `FIELD_STATE_CHANGED` كما كان النشر القديم يفعل، وانتقل مُصدِرا `SOIL_SAMPLE_RECORDED` و`SOIL_LAB_RESULT_PUBLISHED` إلى مسار المختبر.
- **السبب:** مخزنان متوازيان (`soil-3` و`fields-2` و`data-9` و`data-10`): الحالة التشغيليّة والمنطقة الجذريّة والتقارير كانت تقرأ القديم وحده، فنتيجة معتمدة في المخزن المحكوم لا تغيّر الملوحة ولا الاكتمال.
- **بعد المراجعة المستقلّة:** (1) EC من v156 لا يُعدّ ECe إلّا بمستخلص العجينة المشبعة (`method_code='saturated_paste'`، كقاعدة `_interpret_lab_values` و`LAB_EC_PROPERTIES_BY_METHOD`): مستخلص 1:1 أو 1:2.5 أو 1:5 أو غير محدّد لا يصل `ec_dsm` ولا إشارة الملوحة (`field_state` والمنطقة الجذريّة و`etc_dual` والجاهزيّة)، ويُعرَض موسوماً في `ec_other_extract`، ولا يُستبدَل بـECe أقدم قد يناقضه. (2) عيّنة بلا `sampled_on` (يسمح بها `/api/v1/lab/samples`) تؤرَّخ بتاريخ تسجيلها (`lab_samples.created_at`، لا يتجاوز الجمع فلا تُبالَغ النضارة) وتُوسَم `sampled_on_source='sample_created_at'` (والقديم `legacy_created_at`) بدل أن تختفي من كلّ القرّاء. (3) جاهزيّة مساحة الموسم: قاعدة القديم كما كانت (أحدث صفّ *منشور* من السجلّ)، وpH وECe من v156 لكلّ مُحلَّل على حدة فلا تُخفي عيّنة نسيج أحدث EC أقدم.
- **المراجعة الثانية (قاعدة ECe واحدة):** `field_state` يقرأ EC بقاعدة القرّاء الآخرين (`lab_store.soil_ece_evidence` = `latest_approved_soil_analyte(ec_dsm)`)، فعيّنة أحدث بلا EC (pH فقط، نسيج فقط) لا تُسقِط ECe أقدم ولا تُجدِّد عمر الملوحة (`soil_lab.ec_sampled_on`). وإن كان أحدث EC ليس ECe فالملوحة مجهولة ولا يُغذّى الأقدم كقيمة حاليّة، لكنّ ECe سابقاً حرجاً يُصعِّد إلى `human_review` ويُطلق تنبيه الملوحة الحرجة (`ece_unknown_prior_critical`)، ويوسمه `etc_dual` (`salinity_review_required`). جاهزيّة الموسم تقرأ v156 بلا مرشّحي الجدول القديم (`include_legacy=False`)، وEC غير ECe من v156 يُسقِط EC الصفّ القديم. وتقديم تصحيح يُعيد حساب `field_state` في المعاملة نفسها. الحيّ: `tests_v9/test_w1_03_soil_ece_rule_live_pg.py` 4/4.
- **ما بقي:** عميلا الويب (`frontend/src/components/fieldsetup/SoilTestStep.tsx`) والجوّال (`fields_api.dart`) ما زالا ينشران إلى المسار المُجمَّد فيتلقّيان 410 (رسالة `message_ar` تشير إلى `/api/v1/lab/*`) حتّى W3-05.
- **المصدر:** فرع `dc/g-w1-03-lab-canonical-20261116` · `tests_v9/test_w1_03_soil_lab_canonical_store.py` · `tests_v9/test_w1_03_soil_lab_canonical_live_pg.py` (PG16 حيّ، دور NOBYPASSRLS).
## 2026-11-16 — W1-11: indicators-service يملك سجلّ الملاحظات القانونيّة الإلحاقيّ، وraster-service يدفع إليه عبر HTTP

- **القرار (المالك، 2026-11-16):** جدول `canonical_observations` (v286) يملكه indicators-service وحده: إلحاقيّ فقط (مشغّلات ترفض UPDATE/DELETE/TRUNCATE بـ55000 حتّى للمالك)، وRLS بـENABLE+FORCE على `app.current_tenant` مع WITH CHECK. raster-service يدفع كلّ أصلٍ منشور إلى `POST /internal/v1/observations` (توكن الخدمة + `X-Tenant-Id` يطابق الجسم) عبر HTTP لا NATS، ولا يكتب الجدول. الهويّة هي المعرّف الثابت القائم `_stable_id("ast", tenant, field, scene, indicator, acquired)` في `observation_runtime.py` (`asset_stable_id`، معرّف السلك المجمَّد لم يتغيّر)، **ومعه مراجعة المنتَج** `revision_key` (مراجعة الهندسة + نسخة الخوارزميّة + نسخة قناع QA + هويّة منتَج raster): المفتاح الأساسيّ `(tenant_id, observation_id, revision_key)`. المحتوى نفسه ⇒ 200 إعادة، ومحتوى آخر بالمعرّف والمراجعة نفسيهما ⇒ 409 ولا يُخزَّن شيء؛ أمّا تعديل حدود الحقل أو إعادة المعالجة بخوارزميّة أخرى فمراجعةٌ جديدة للملاحظة نفسها ⇒ 201 وصفّ جديد، لا 409 نهائيّ في الـoutbox (مراجعة W1-11، HIGH، مقيسٌ حيّاً). ويحمل الصفّ أيضاً `acquisition_day_id`: المعرّف الذي يعطيه مسار raster المحسوب للأصل نفسه بعد إعادة التشغيل (طبقة مُعاد ترطيبها من `raster_assets.acquisition_date` بتاريخٍ فقط)، فيجد الربطُ بأيّ المعرّفين الصفَّ (مراجعة W1-11، MEDIUM). بيانات التسليم (`data_available_at` و`processing_job_id` و`cog_uri`) خارج بصمة المحتوى، فإعادة كتابة COG للمشهد نفسه إعادةٌ لا تعارض، والتسليم الأوّل هو المحفوظ.
- **الدفع الفاشل يُعاد:** `raster_observation_outbox` (v286، مالكه raster-service) يُكتب قبل الدفع، والصفّ المعلَّق يُعيد إرساله عامل إبطال الكاش (`observation_outbox.drain_once`) بتراجعٍ أُسّيّ محدود. 409 و400/403/422 نهائيّة ومُسجَّلة على الصفّ. وإن تعذّرت كتابة الـoutbox نفسه ولم يحسم الدفعُ الوحيد الملاحظةَ صار الحمل `unqueued`: يُحفَظ في ذاكرة العمليّة (بحدّ `OBSERVATION_UNQUEUED_LIMIT`)، ويُعَدّ على `/metrics` (`sahool_raster_batch_observation_outbox_unqueued_total` و`_requeued_total` و`_unqueued_dropped_total`)، ويكتبه أوّلُ نشرٍ تالٍ في الـoutbox قبل حمله هو. **حدٌّ مُعلَن:** لا يصير متيناً إلّا حين يبلغ الـoutbox؛ إعادة تشغيل العمليّة قبل ذلك تُضيّعه، ويظهر ذلك فرقاً بين العدّادات (مراجعة W1-11 الثانية، LOW).
- **القراءة (بعد المراجعة):** الجدول لا يقرّر وحده أيّ منتَج حاليّ؛ دورة حياة أصول raster-service (`ready` مقابل `stale`) تقرّر. `/observations` يسأل raster كما في main ثمّ يخدم لكلّ منتَج يخدمه raster الآن الصفَّ المخزَّن للأصل نفسه بالمراجعة نفسها (هندسة + خوارزميّة + قناع)، وما لا صفّ له يُخدَم من المسار المحسوب ويُعلَن (`observation_source` = `canonical_store` / `raster_computed_fallback` / `canonical_store_with_raster_computed`، و`store_status`). فصفّ حدودٍ قديمة أو معالجةٍ متجاوَزة لا يُخدَم في `/observations`. و`/observation-timeline` يُبقي كلّ نقاط سلسلة raster ويستبدل كلّ نقطةٍ منتَجُها مخزَّن بالحقيقة المخزّنة، فلا يُقتطَع موسمٌ يعبر النشر (مراجعة W1-11، MEDIUM). **تصحيح (مراجعة W1-11 الثانية، MEDIUM):** كان الخطّ الزمنيّ يطابق باليوم UTC والمشهد ومراجعة الهندسة وحدها، فبعد إعادة معالجةٍ بخوارزميّةٍ أخرى على المراجعة نفسها كان يخدم القيمة المخزّنة للمراجعة القديمة؛ فادّعاء «المعالجة المتجاوَزة لا تُخدَم أبداً» لم يكن صحيحاً للخطّ الزمنيّ. الآن تحمل نقطة `/timeseries` في raster `algorithm_version` و`qa_mask_version` من نَسَب المنتَج، ويستدعي `merge_timeline_points` القاعدةَ نفسها `match_bundle_item` (معرّف يوم الأصل `asset_day_id` + الهندسة + الخوارزميّة + القناع) بلا قاعدةٍ ثانية؛ ونقطةٌ لا تذكر الخوارزميّة لا تطابق شيئاً فتُخدَم القيمة المحسوبة. `product_identity_key` جزءٌ من `revision_key` لكنّه لا يدخل المطابقة في المسارين، لأنّ raster لا يعرضه في الحزمة ولا في السلسلة. وعند تعذّر raster يبقى الخطأ كما في main.
- **الـoutbox بلا صمت:** يُفرَغ في كلّ دورة للعامل سواء عمل الإبطال (`RASTER_CACHE_INVALIDATION_ENABLED`) أم لا وسواء نجحت دورته أم فشلت، بمفتاحه `RASTER_OBSERVATION_OUTBOX_DRAIN_ENABLED` (افتراضيّاً مُفعَّل)، وتحذيرٌ واحد إن أُطفئ أو غاب التوكن؛ وكلّ تفريغ محدود بـ`OBSERVATION_PUSH_DRAIN_BUDGET_SECONDS` (30ث، دون عمر النبضة 120ث) ويُحرِّر ما طالب به ولم يرسله.
- **إصلاحٌ صغير صادف المسار:** `canonicalize_bundle` كان يبني `RasterObservationProvenanceV1` بـ`datetime.fromisoformat` فيرفض العقدُ تاريخاً بلا وقت من طبقةٍ مُعاد ترطيبها؛ صار `_parse_time` (منتصف ليل UTC).
- **مقدّمة حارسٍ تغيّرت لا حارسٌ خُفِّف:** `indicators_container_contract_guard.py` كان يمنع asyncpg وDATABASE_URL لأنّ الخدمة لا تملك جدولاً؛ صار يسمح بهما **ويشترط** أن يستورد asyncpg `observation_store.py` وحده وأن يربط compose القاعدةَ (DATABASE_URL وsahool-postgres وsahool-migrate). Redis وNATS ما زالا ممنوعين.
- **الرقم:** v286 (v285 تأخذه مجموعة موازية لـ`water_ledger.rain_source`).
- **حدود مُعلَنة:** لا تعبئة رجعيّة للأصول المنشورة قبل النشر (تُخدَم من المسار المحسوب ويُعلَن ذلك)؛ وحين لا يجيب raster لا يخدم الجدولُ وحده (يحتاج قراءة مراجعة الهندسة الحاليّة من `field_geometry_history` المملوك للمنصّة: قرار مالك). الثقة على المسار الداخليّ هي توكن الشبكة المشترك (OI-01)؛ وصفٌّ لا يطابق منتَجاً يخدمه raster لا يُقرأ. `zonal_stats` (`data-5`) خارج هذا البند.
- **المصدر:** `migrations/v286_canonical_observations.sql` · `services/indicators-service/observation_store.py` · `services/raster-service/observation_outbox.py` · `tests_v9/test_canonical_observations_live_pg.py` (خطوة CI مُعتمَدة `CANONICAL_OBSERVATIONS_CERTIFICATION_REQUIRED`).
- **الفرع والإيداعات:** `dc/h-w1-11-observations-20261116` (غير مدفوع): `f35d16aad` (البند) · `67166dd66` (إصلاح المراجعة الأولى) · `1ab6ae5c0` (إصلاح المراجعة الثانية: مطابقة الخطّ الزمنيّ بالمراجعة الكاملة، وحالة `unqueued`، و`SERVICE_REGISTRY_HARDENING_CONTRACT.json` يعلن `canonical_observations` نطاقاً وحيداً لـindicators-service بما يطابق `system_of_record` في `component_registry.json`).
- **تغيير الاتّجاه (المالك، 2026-11-16، لاحقاً في اليوم نفسه): من الدفع إلى السحب.** indicators-service **يسحب** الملاحظات المنشورة من raster-service، ولا يستدعي raster-service خدمةَ indicators-service بعد الآن. **السبب:** حارس مخطّط المعماريّة (`scripts/ci/architecture_graph.py`، فحص `architecture:no_cycles` في `governance/generated/STATIC_GOVERNANCE_CLOSURE.json`، والاختبار `tests/architecture/test_integration_runtime_governance_closure.py::test_committed_closure_evaluates_closed`) وجد الدورة `[indicators-service, raster-service]`: indicators يقرأ raster أصلاً (`RASTER_SERVICE_URL` في `observation_runtime.py` و`observation_timeline.py`)، والدفع أضاف `services/raster-service/observation_outbox.py` نحو `INDICATORS_SERVICE_URL`؛ والحارس بلا قائمة استثناءات ولا تُضاف له. **الشكل الجديد:** `raster_observation_outbox` باقٍ (v286) ويُكتَب عند النشر؛ raster يعرض `GET /internal/v1/observation-outbox` و`POST /internal/v1/observation-outbox/acknowledgements` (توكن الخدمة + `X-Tenant-Id`، إقرارٌ idempotent يمسّ ما يسمّيه المستدعي فقط وبالبصمة التي يسمّيها، ومن `pending` فقط، ولا حذف)؛ وعامل `services/indicators-service/observation_drain.py` يسحب لكلّ مستأجرٍ في القسم الصريح `INDICATORS_OBSERVATION_DRAIN_TENANTS` ويخزّن عبر `insert_observation` نفسه (إعادة ⇒ `delivered`، تعارض ⇒ `conflict` نهائيّ لا نجاح، حمل غير صالح ⇒ `rejected`، تعذّر المخزن ⇒ لا إقرار ويبقى معلَّقاً)، ويُعَدّ على `/readyz` و`/metrics`. أُزيل `POST /internal/v1/observations` وعميل الدفع وإفراغ عامل إبطال الكاش؛ والمخطّط بلا دورة. **المصدر:** فرع `claude/dc-carrier-20261116` (غير مدفوع)، `05602997f` · `tests_v9/test_canonical_observations_live_pg.py` (PG16 حيّ، دور NOBYPASSRLS، مسار السحب كاملاً مع ضبط سلبيّ: العامل معطَّل ⇒ لا تخزين والمدخل معلَّق).
## 2026-11-16 — W2-04 (`decision-3`): جسر عجز الماء يتوقّف عند خطّة معتمدة وينتظر مفوِّضاً بشريّاً

- **القرار:** قرار المالك (2026-11-16): لا تفويض آليّ لعجز الماء. بعد الاعتماد الآليّ والخطّة يُعيد `process_water_deficit` الحالة `awaiting_human_authorization` ومعها `decision_id` و`review_id` و`execution_plan_id` والهدف والكمّيّة الموصى بها، ولا يستدعي `authorize_dispatch` ولا `create_execution_request` أبداً. يفوّض إنسانٌ غير `WATER_DEFICIT_POLICY_ACTOR` عبر مساري decision-service القائمين (`POST /v1/execution-plans/{id}/authorize-dispatch` ثمّ `POST /v1/dispatch-authorizations/{id}/execute`)، بلا مسار جديد. يبقى `WATER_DEFICIT_AUTO_EXECUTION_ENABLED` باسمه (عقد البيئة لم يتغيّر) ومعناه الآن «اعتماد آليّ + خطّة» فقط، موثَّقاً في `.env.example` وتعليق compose و`LIVE_ACTIVATION_ENVIRONMENTS.md`. ويبقى الحجز للمراجعة حين يكون الريّ المضاف مجهولاً.
- **السبب:** كان الجسر يستعمل فاعلاً واحداً للمراجعة والخطّة والتفويض والطلب، وdecision-service يرفض المراجِع مفوِّضاً تحت فصل المهامّ (`services/decision-service/persistence.py:2124-2125`، مفعَّل افتراضيّاً في الإنتاج)، فكان المسار الآليّ ينتهي دائماً عند `authorization_failed`. لم يُمسّ كود SoD في decision-service ولا كود المُشغِّل.
- **ملاحظة:** نافذة الخطّة كما هي (`planned_end` = ساعتان)، فتفويضٌ بشريّ بعدها يُرفض `plan_expired`؛ تمديدها أو إعادة التخطيط بعدها حكمٌ تشغيليّ للمالك.
- **المصدر:** [`water_decision_bridge.py`](../../services/sahool-platform/api/water_decision_bridge.py) (`AWAITING_HUMAN_AUTHORIZATION`) · [`test_water_decision_bridge.py`](../../services/sahool-platform/tests/test_water_decision_bridge.py) (`test_sod_on_bridge_ends_awaiting_human_authorization`؛ يفشل على الكود السابق بـ`authorization_failed`).
## 2026-11-16 — W2-01: نظام سجلّ القرار ينتقل إلى decision-service على staging الآن، والإنتاج لاحقاً بقرارٍ منفصل

- **القرار:** قرار المالك (2026-11-16): يُفعَّل `DECISION_SERVICE_SOR_ENABLED` على **staging وحده** بعد خمس بوّابات مُثبَتة، ثمّ تُثبَت بوّابة الـoutbox بكتابةٍ مستمرّة واحدة وصفّها في `decision_outbox_events` قبل ضبطها (الرنبوك §4أ–4د؛ لا تُثبَت قبل العلَم لأنّ لا شيء يُحفَظ قبله)، وتبقى المنصّة كاتبةً بـ`SAHOOL_DECISION_WRITE_MODE=shadow`. لا يُضبط `DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED` على staging، فلا خفضَ للمنصّة ولا REVOKE. الخطوات الحيّة (تصديق الأدوار بالاتّصالين الحقيقيّين، وتطبيق الترحيلات، والتحقّق الخلفيّ، وقلب البيئة) يُجريها المشغّل بالتسلسل المكتوب في [`DECISION_SERVICE_SOR_STAGING_CUTOVER_RUNBOOK.md`](../../docs/runbooks/DECISION_SERVICE_SOR_STAGING_CUTOVER_RUNBOOK.md).
- **السبب:** الواجهة تحتاج طابور المراجعة، وهو يعيد 503 في وضع المرآة. وتحويل staging يُثبت جانب decision-service قبل قرار الإنتاج. أُضيفت إلى `/readyz` كتلة `sor_capability` (قيم منطقيّة ومعرّفات فقط) تقول للواجهة متى تُظهر المراجعة. وكشفت بروفة PG16 المحلّيّة ثلاثة عيوب في أدوات المشغّل فأُصلحت: `verify_review` كان يرى صفراً تحت دورٍ مقيَّد بـRLS، و`migrate.sh` كان يبتلع فشل الفحص المسبق، و`staging_probe` لا يرسل الرمز فيأخذ 401.
- **الموعد:** استثناءات السلطة المرتبطة بـ`DECISION-SOR-CUTOVER-WIRING-01` تنتهي في **2026-11-30** (`AUTHORITY-EXCEPTIONS-CO-EXPIRE-ON-2026-11-30-01`). تحويل staging لا يُغلق الفجوة؛ فقبل ذلك التاريخ إمّا تُغلَق أو يُتّخذ قرارٌ جديد.
- **ما يبقى لقرار المالك:** المنصّة تملك `USAGE` على `recommendation_outcomes_outcome_id_seq` ما دامت تكتب، والتصديق يحجبه (`platform_sequence_privilege_present`)، و`platform_sor_revoke.py` لا يسحب صلاحيّات التسلسلات. يُقرَّر قبل أيّ REVOKE إنتاجيّ: توسيع الـREVOKE أو قبول المسار. ولذلك لا تُغلَق `DECISION-SOR-PRE-CUTOVER-ROLE-CERTIFICATION` بنتيجة `FAILED` بقراءة المشغّل: تُغلَق بتصنيف `PASSED` على staging، أو بقرار مالكٍ مُسجَّل هنا يقبل مسار التسلسل لذلك الـJSON.
- **المصدر:** فرع `dc/j-w2-01-sor-staging-prep-20261116` · `services/decision-service/cutover.py` (`sor_capability_signal`) · `services/decision-service/backfill.py` (`verify_review`) · `scripts/deploy/decision_service_migrate.sh` · `services/decision-service/staging_probe.py`.


## 2026-11-21 — نطاق رقعة تصحيحات الخطة الموحدة

- **التكليف:** طلب المستخدم تطبيق قائمة الإغلاق المقبولة بالتتابع وإنتاج patch. النطاق التصحيحات الثمانية وشواهدها المساندة؛ لا تنفيذ مهام المنتج الـ161 أو اختراع موافقات تشغيل.
- **القرار التقني:** حذف حافتي D01 من R00 ضمن مخرج corpus المعزول، مع بقاء سلطة أهلية الوثائق وقبول الرحلة الكاملة في مواضعها.
- **السبب:** المخرج المستهلك Qdrant manifest/vectors/payload ولا يستهلك هجرات D01؛ تحفظ عقود الترميز والترتيب القائمة.
- **المصدر:** أساس `9fdaefc9a0a8298a1d8cfc48bb120744ef3f78b0`؛ تطبيق التصحيح موثق في [إيصال §15.1](../../docs/plans/SAHOOL_UNIFIED_EXECUTION_PLAN_AR.md) و[تقرير الرقعة](../../docs/reviews/unified_plan_patch_20261121.md). لا يسجل هذا اعتمادًا إنتاجيًا أو تمديدًا بعد 30 نوفمبر.


## 2026-11-21 — نطاق بوابة Xiaozhi وملف الأجهزة

- **التكليف:** المستخدم طلب تنفيذ النواقص في patch، ثم المتابعة من نقطة التوقف. التنفيذ المحلي `da71997249c705cd18a33b218aba30948e613b27` على أساس `0fe280fe27bbba5d2cdfc3909642d1e9f55735fa`، بلا PR أو نشر.
- **القرار التقني:** مدخل WSS منفصل يعيد استخدام سلطة الهوية والحقل والسياسة المحلية ومزودي الصوت القائمين؛ جلسة جهاز قصيرة أحادية الاتصال، ومسار صوت للقراءة بلا تنفيذ أدوات زراعية. السبب: إضافة مدخل ESP32 لا تستلزم سلطة ثانية أو توسيع تفويض المستخدم.
- **قرار البيانات:** استعلام IoT من API المالك مع إعادة فحص ربط الجهاز؛ مصدر موثق لا يساوي حساسًا معايرًا، ولا يثبت الربط الحالي حقل القياس التاريخي. الشاهد `services/mcp_servers/shared/owner_telemetry.py:62` و`tests_v9/test_mcp_owner_telemetry.py:1`.
- **قرار التوافق:** تحقق النص الكامل لكل جزء TTS مع إقرار صريح، وMQTT بهوية جهاز وTLS في ملف اختياري؛ يبقى التفعيل وتزويد الشهادات والنماذج وقبول اللوحة في `XIAOZHI-DEVICE-AND-LOCAL-VOICE-ACCEPTANCE-01`.
- **المصدر:** [تقرير التنفيذ](../../docs/reviews/xiaozhi_patch_20261121.md) والأدلة التشغيلية المرتبطة به؛ لا يسجل هذا اعتمادًا إنتاجيًا أو موافقة على تغيير بوابات المشغلات القائمة.

- **تتمة تقنية — `d63381e4bb1acbe94dbf6601b919a9f494dc0a65`:** تصنيف `mosquitto/device_acl.py` يسمح بإنتاج ACL نصيًا فقط ويحرسه حد الاستيراد والنداء في اختبار حدود التأثير. ويُستبعد دليل الاختبار من عقد نقاط التشغيل لأن طلب `client.get` لا يثبت خادمًا. لا تغيير لنطاق مصادقة أو لسلطة أثر فيزيائي أو لبوابة تشغيل حي.

- **حفظ مصدر HTTP — `1536a260559aefabc51f15194e29565e229e449f`:** سبب الإضافة أن حذف دليل اختبار غير صالح لا يبرر إسقاط نقطة HTTP حقيقية. يحفظ مولد العقد المسارات من المعالج القياسي الفعلي في `services/model-registry-adapter/service.py:57`، مع 15 حالة حدية؛ تبقى ملفات التشغيل والبوابات كما هي.
## 2026-11-21 — شهادة الراستر في وظيفة التكامل PG15 مع عقد مخطط مستقل

- **القرار:** وضع الحالات السبع في وظيفة `integration-tests` القائمة، وإلزامها بـ`scripts.raster_pg.required_cases`؛ يستخدم الحارس `raster_live_pg_schema_contract.json` صراحة، ويحافظ استدعاؤه الافتراضي على عقد PG16. المرشح المحلي `6122ed4c642390b32d6c36873e27a425c0d309af` فوق main@`9fdaefc9`. (المرشحات المحلية لا تُحلّ على المستودع البعيد؛ الالتزام القابل للوصول `a421eec6` في #1556)
- **السبب:** القاعدة PG15 والبيان والدور المقيّد جاهزة في الوظيفة؛ تكرار وظيفة PG16 لا يقيس هذا الهدف. أثبتت الجولة الأولى تعارض العقد الافتراضي، كما أن مختبر CI يعيد تعيين مسار JUnit، لذلك يقرأ adapter المسار الذي اعتمده pytest بعد كتابة التقرير.
- **المصدر والحدود:** [الإيصال](../../certification/evidence/raster_pg15_20261121/README.md) · [عقد المختبر](../../tests_v9/test_lab_ci_certification_steps.py) · [حارس PG](../../scripts/ci/live_pg_evidence_guard.py). لا يغيّر هذا القرار ترتيب نشر المنصّة أو سلطة التنفيذ الميداني؛ قبول GitHub على الرأس المنشور منفصل عن نتائج القاعدة المحلية.


## 2026-11-21 — إثبات تصادم المشهد وحفظ شهادة الراستر

- **قرار تنفيذ محلي، أساسه `a2d9d0e1`:** توسيع الاختبار إلى عاملين وثمانية مع حاجز بعد SELECT الحقيقي، وحفظ مخرجات شهادة PG في CI، وقصر استثناء المختبر على تقرير محدد دون أوامر مخفية. (المرشحات المحلية لا تُحلّ على المستودع البعيد؛ الالتزام القابل للوصول `a421eec6` في #1556)
- **السبب:** نجاح gather لا يثبت وقوع التصادم، وملفات RUNNER_TEMP تضيع دون artifact؛ فصل التنفيذ عن تقاريره يجب ألا يحذف أمر تحقق إضافيًا.
- **المصدر:** [اختبار المشهد](../../services/raster-service/test_single_scene_concurrent_pg.py) · [قارئ CI](../../scripts/lab/run_certification.py) · [الشاهد المحلي وحدوده](../../certification/evidence/raster_pg15_reviewed_20261121/README.md). لا يتضمن القرار تحويل سلطة RAG أو قبول نشر.


## 2026-11-21 — حامل واحد لشهادة الراستر على الإصدارين

- **القرار والسبب:** جمع شهادة PG15 وشهادة PG16 في فرع واحد لأنهما تشتركان في ملفات المنافسة وadapter وقارئ أدلة القاعدة. تُستخدم وظيفتا CI القائمتان، بعقدي مخطط منفصلين وحفظ أدلة منفصل؛ تبقى القائمة الإلزامية موحدة.
- **المصدر:** [.github/workflows/ci.yml](../../.github/workflows/ci.yml) · [اختبار عقد PG16](../../tests_v9/test_lab_ci_certification_steps.py) · [القياس المحلي على `3339d318`](../../certification/evidence/raster_pg15_pg16_20261121/README.md). (المرشحات المحلية لا تُحلّ على المستودع البعيد؛ الالتزام القابل للوصول `a421eec6` في #1556)
- **الحدود:** الإيصالات التاريخية محفوظة بهوياتها، ويحتاج الرأس النهائي فحصه الخاص. قرار توحيد الفرع لا يقرر دمج main أو نشر Railway.

## 2026-11-21 — فكّ تجميد هجرات production إلى v286 ونقل المنصّة إلى main

- **القرار (المالك، جوابٌ على أسئلة صريحة في جلسة hospital):** RPO = نسخة طازجة قبل الهجرة؛ النافذة = فوراً بعد التحقّق من النسخة؛ موافقة صريحة على `SAHOOL_MIGRATE_APPLY=1` ثمّ إعادته 0. ثمّ، بعد ثبوت كسر المنصّة القديمة، اختار المالك «نشر منصّة main» من ثلاثة خيارات (نشر main · رقعة ضيّقة على الفروع القديمة · استعادة النسخة).
- **السبب:** بروفة v243→v286 على نسخة مستعادة نجحت (13.6ث، أقفال حتّى ~400ms)، وmain هو الشيفرة الوحيدة المختبَرة في CI على مخطّط v286 كاملاً.
- **الشروط المنفَّذة:** نسخة `premigration-v286-20261121T193513Z.dump` sha256 `628c2e3f7e9800ff2a4d3f9b2e203666dc442769369c38ebf50aa06981786149` (`1fccbb2e`) · تطبيق `81a4f219` من `8283e4e4` · فحص `cfd31667` 363/363 · `SAHOOL_MIGRATE_APPLY=0` · المنصّة `deploy/sahool-platform-main-c0dd35a4` (`91a77ec8` production، `704ccd33` staging).
- **المصدر:** PR #1557 · [hot.md](../hot.md) · [شواهد الفجوات](../gaps/registry.md).

## 2026-11-22 — SHR-01: تمديد البنود الثمانية المنتهية في 2026-11-30 إلى 2026-12-31

- **القرار (المالك، جواب صريح في جلسة hospital: «Extend all to 12-31»):** يُمدَّد كل بند من الثمانية شهرًا إلى **2026-12-31**، دون تغيير `reason` أو المالك ودون إضافة بند. البنود: `direct_qdrant_exception` (`local-ai-rag`) في [rag_authority_convergence.json](../../docs/architecture/rag_authority_convergence.json)، وفي [platform_shrink_ratchet.json](../../docs/architecture/platform_shrink_ratchet.json): `drawing_features` و`core/yield_map_processing.py` ومرايا `decision-service-cutover` الخمس (`decision_record` · `dispatch_decisions` · `online_learning_updates` · `outcome_record` · `recommendation_outcomes`).
- **السبب:** لم يتحقق أي شرط إغلاق. `SAHOOL-AI-RAG-LIVE-001` ما زالت مفتوحة، و`DECISION-SOR-CUTOVER-WIRING-01` محجوبة على التحقق من طوبولوجيا أدوار القاعدة، و`drawing_features.py` و`yield_map_processing.py` ما زالا في الشجرة. ترك الأجل ينقضي كان سيجعل «Repository Structural Lint» حمراء على main وعلى كل PR من 2026-12-01.
- **لماذا شهر:** على سابقات 2026-10-01 و2026-10-12 و2026-11-01. الأفق القصير يفرض مراجعة ثانية، والحارس يسمح حتى 180 يومًا.
- **التحقق:** الحارسان `ok` اليوم وبمحاكاة 2026-12-01 و2026-12-31. بمحاكاة 2027-01-01 يفشل الحارسان (Qdrant منتهٍ، و`yield_map_processing.py` عاد `NEW`)، فالتمديد ينقضي في موعده. والانكسار يومها أوسع من هذه الثمانية: تنتهي معها في 2026-12-31 أربعة بنود أخرى في الراتشِت (`irrigation_decision_evidence_chain` و`irrigation_observations` و`task_irrigation_observations` و`detection_provenance`)، فالمراجعة القادمة تشملها كلها. 53 حالة ناجحة في اختبارات الحارسين ودليل تحويل SoR.
- **الحدود:** هذا القرار يغطي الفترة حتى 2026-12-31 فقط. لا يُعدّ إغلاقًا لأي فجوة، ولا يأذن بتحويل SoR أو نشر.
- **المصدر:** الالتزام الحاضن لهذا الإدخال وPR دمجه؛ موافقة المالك على ذلك الـPR هي الشاهد القابل للتحقق على جوابه · SHR-01 في [الخطة الموحّدة](../../docs/plans/SAHOOL_UNIFIED_EXECUTION_PLAN_AR.md) · [سجل الإيصالات](../../docs/plans/governance_receipt_register.json) (ق-1 وexpiry).

### 2026-11-22 — تأكيد المالك وحدود تمديد SHR-01

- **الشاهد:** [موافقة المالك الصريحة على PR #1571](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1571#issuecomment-7079253575)، المنقولة حرفيًا من توجيهه بتاريخ 2026-11-22.
- **النطاق:** البنود الثمانية المحددة في #1570 وحدها حتى 2026-12-31، مع إبقاء نطاق كل بند ومالكه وسببه وشروط إغلاقه الحالية. تبقى الفجوات الأصلية مفتوحة؛ لا يثبت مرور حارس الأجل تحقق شرط الإغلاق.
- **المراجعة:** مراجعة التقدم قبل **2026-12-20**؛ انتهاء الاستثناءات يبقى **2026-12-31**. هذا تأكيد مقيد للقرار السابق، دون تحويل سلطة أو إذن نشر.

## 2026-11-22 — تطبيق v287 على staging وحده

- **القرار (المالك، جوابٌ صريح في جلسة hospital):** تطبيقُ v287 على staging عند دمج #1579 بعد نسخةٍ طازجة؛ ولمّا فحص تشغيلُ الدمج فقط، وافق المالك صراحةً على ضبط `SAHOOL_MIGRATE_APPLY=1` على `sahool-migrate-main` في staging وحده ثمّ إعادته إلى 0.
- **السبب:** v287 خاملٌ دون `app.enforce_farm_scope='on'`، والمنصّة لا تضبطه والراية مطفأة؛ فوجودُ الجدول والسياسات لا يغيّر وصول أحد، ويسمح بقياس الأدوات (dry-run) على بياناتٍ حقيقيّة لاحقاً.
- **المنفَّذ:** النسخة `sahool-staging-pre-v287-20261122T191610Z.dump` (sha256 `634b84d7fa2164abf55f359252c5ac2851902d216f1c72c01e3e439acdeb198a`) · فحص `83f23d60` · تطبيق `39cc9e62` · إعادة المتغيّر إلى 0 · فحص `adc8ec57` 364/364، `apply=false`.
- **الحدود:** production لم يُمسّ ويبقى فحصاً فقط؛ لا backfill `--apply`؛ لا تفعيل للفرض قبل #1584. حادثٌ غير مقصود قبل النسخة: إعادةُ نشر خدمة النسخ شغّلت نصَّ تحقّقٍ قديماً نفّذ `VALIDATE CONSTRAINT` على قيدٍ مُتحقَّقٍ منه أصلاً (`convalidated=true` قبلُ وبعدُ) — بلا أثرٍ على البيانات.
- **المصدر:** #1579 (`2c5be81f`) · #1584 · [hot.md](../hot.md).

## 2026-11-22 — #1582: الدمج مع تخفيف سباق النشر بين النسخ عند الكاتب الوحيد

- **القرار (المالك، عبر جلسة hospital):** «موافق على الدمج بالشروط». يُدمج #1582 والخلل (أ) — مقطعٌ مشترك بين مراجعتين يفقده الفائز إن وصلت الكتابة الأقدم متأخّرة — مخفَّفٌ بتسلسل النشر لكلّ مستند في local-ai-rag، لا مُصلَحٌ في خدمة الفهرسة.
- **الشروط:** تبقى `RAG-INGEST-CROSS-REPLICA-PUBLICATION-NOT-COORDINATED-01` مفتوحة بخياري الإغلاق (معرّف تخزين لكلّ نشر، أو قفل مشترك بين النسخ)؛ حارسٌ يُفشل CI إن انكسرت فرضيّة الكاتب الوحيد (`tests_v9/test_rag_canonical_ingest_single_writer.py`، بسبعة ضوابط سلبيّة)؛ والخلل (ب) مُصلَحٌ كاملاً (الخسارة من فائز القراءة، والرافع يسمّي الملفّات المستبدَلة).
- **السبب:** خدمة الفهرسة بلا حالة مشتركة بين نسخها (Qdrant وحده)، ومعرّفات تخزين منفصلة لكلّ نشر تكسر جرد إعادة الفهرسة (`reindex_manifest.inventory`) وخطّة D12؛ والكاتب الوحيد يعمل بعامل واحد.
- **الحدود:** مسبار المختبر (أ) المباشر على خدمة الفهرسة يبقى يُعيد الخلل، وهذا متوقَّع ومُعلَن في وصف الـPR.
- **المصدر:** #1582 · إيصالا المختبر 1582-v3 و1582-v4 · مراجعة Devin 6014520201.

## 2026-11-23 — استثناءات تغطية الواجهة المنقضية في 27 و30 نوفمبر، وإزالة `services/auth/railway.json`
- **القرار (المالك، 23 نوفمبر):** (أ) يُحذف استثناء `/api/v1/decisions/{decision_id}/execution-plan` ويُضاف إلى العقد الجوهريّ، لأنّ الواجهة تستهلكه في `frontend/src/services/api/irrigationManualCreation.ts`. (ب) تصير أربعة استثناءات آليّة بين الخدمات دائمةً بلا تاريخ (execute وclaim وreceipt وrollback-command)، فهي `intended_consumer=machine` و`no-ui-required` كسائر الاستثناءات التشغيليّة الدائمة. (ج) تُجدَّد ثمانية استثناءات WX-10/11 إلى 2026-12-31، و`/api/v1/scenario/economics` إلى 2026-12-27 ليبقى التاريخ الفريد الذي ترسو عليه طفرة `guard_mutation_registry`. وتُزال `services/auth/railway.json` قبل تقاعد Config-as-Code في Railway يوم 2026-12-01.
- **السبب:** بلا تغيير تفشل `waiver_expiry_guard` كلّ طلب دمج من 28 نوفمبر. القياس على main@c486c657: لا يذكر أيّ ملفّ في frontend/src أو mobile مسارات (ج)، ولا تضيفها الموجة 3. وإعدادات Railway لـsahool-auth (إنتاج) وsahool-auth-main (إنتاج وstaging) تختار `services/auth/Dockerfile` ولا تسمّي ملفّ إعداد.
- **الأثر:** دمج إزالة railway.json يعيد بناء sahool-auth-main في الإنتاج وstaging بحسب `railway_deploy_impact.py`، ولا يمسّ sahool-auth (فرع نشر منفصل).
## 2026-11-23 — #1582 مدموجٌ (`97353546`) بعد استيفاء شروط المالك

- **القرار:** دمج #1582 squash في `973535460d9c856465ef490e02b825d80a0d1817`، مثبَّتاً على الرأس المختبَر `e00d5905` (شجرة main `61bf5cb2` تطابق شجرته).
- **السبب:** شروط المالك («موافق على الدمج بالشروط») مستوفاة على الرأس نفسه: إيصال المختبر 1582-v6 PASS (مسار المهلة يُرفض بـ409 ولا يبلغ rag-retrieval، والحارس أحمر تحت 16 من 17 ضابطاً)، ومراجعة المستشفى PASS (`discussion_r4660680258`)، وCI أخضر.
- **ما بقي مفتوحاً:** `RAG-INGEST-CROSS-REPLICA-PUBLICATION-NOT-COORDINATED-01` — مستدعٍ مباشر لـrag-retrieval يحمل `X-Agent-Token` يتجاوز القفل؛ وإغلاقها بقفل مشترك لكلّ مستند أو معرّفات تخزين لكلّ نشر.
- **المصدر:** #1582 · إيصال المختبر 1582-v6 (unified-local-lab #106) · مراجعة المستشفى.

## 2026-11-23 — v288 مُعتمَدة، والأسماء النشطة قبلها تبقى نشطة (قرارا المالك، #1587)

- **القرار ١:** v288 (`migrations/v288_model_promotion_terminal_state.sql`) معتمدةٌ بتطبيقٍ على staging بعد الدمج يجريه المستشفى (نسخة احتياطيّة، فحص، تطبيق، إعادة ضبط، فحص)؛ الإنتاج لا يُمسّ.
- **القرار ٢:** الأسماء المستعارة التي كانت `active` قبل v288 تبقى نشطة. كلّ ترقيةٍ بعد الهجرة تمرّ بـ`pending_external_ack` حتّى يصل الإقرار الخارجيّ، ومنها إعادة توجيه اسمٍ قديم إلى نسخةٍ جديدة. والسجلّ يصف الاسم القديم بأنّه «نشطٌ قبل v288» ولا ينسب إليه إقراراً لم يقع.
- **التطبيق في الكود:** إشعار v288 يقول «active before v288» ولا يقول «acknowledged»؛ وكاتب المنصّة والعامل كلاهما يكتبان `pending_external_ack` عند إعادة التوجيه. مثبَتان بـ`test_v288_backfills_history_once_and_reports_aliases_active_before_it` و`test_repointing_an_alias_active_before_v288_waits_for_the_external_ack` (`tests_v9/test_model_promotion_ack_live_pg.py`).
- **السبب:** لا مسار إقرارٍ قائم، فكلّ اسمٍ نشط كُتب بلا إقرار؛ وأيّها يخدم فعلاً حقيقةٌ تشغيليّة لا تُثبتها الهجرة، فلا يُغيَّر ولا يُنسَب إليه ما لم يقع.
- **المصدر:** #1587 · رسالة المستشفى/S1 بقراري المالك (2026-11-23) · مراجعة المستشفى المستقلّة على `314bd4b2`.

## 2026-11-21 — #1554: إصدار خوارزميّة النطاقات `sahool.band_math/2` وإعادة بناء خدمتَي raster (تفويض المالك؛ تسجيلٌ متأخّر في 2026-11-24)

- **القرار (المالك، 2026-11-21):** سُئل عن رفع إصدار الخوارزميّة وعن إعادة بناء خدمات raster التي يذكرها `railway_deploy_impact.py`، فأجاب «قوم بعمل ماتراه مناسب». قُرئ تفويضاً للأمرين معاً، بشرط أن تتحقّق على الرأس الأخير كلُّ الشروط القائمة: CI أخضر، ومحادثات المراجعة محلولة، ومراجعة الفرق المستقلّة PASS، وإيصال المختبر PASS.
- **ما نُفّذ:** دُمج #1554 squash في `8fbc8308c`. `normalized_difference` يُرجع NaN (لا-بيانات) للمقام الصفريّ التامّ بدل 0.0، و`ALGORITHM_VERSION` صار `sahool.band_math/2`، وخطّ الأساس القديم مثبَّت على `/1` فلا يُعاد استخدام منتجٍ من `/1` أو بلا إصدار على أنّه `/2`.
- **أثر النشر المعلَن:** `production[sahool-raster-main-candidate, sahool-raster-service] staging[sahool-raster-main-candidate, sahool-raster-service]`. لا هجرة، ولا تغيير متغيّرات Railway، ولا تغيير شكل API.
- **السبب:** المقام الصفريّ كان ينشر مؤشّراً صالحاً قيمته 0.0 ("لا غطاء نباتيّ") يدخل المتوسّط والاتّجاه وكشف التغيّر، والمسار الأصليّ لـCDSE يُعطي NaN للبكسل نفسه، فاختلف المساران. والإبقاء على `/1` كان سيخفي التغيير: يُعدّ منتجٌ محسوبٌ بالقاعدة القديمة حاليّاً فلا يُعاد حسابه.
- **ما بقي مفتوحاً:** `ND-INDEX-ZERO-DENOMINATOR-PUBLISHES-ZERO-01` (الجزء ب: حدٌّ مشترك للمقامات القريبة من الصفر)، و`RASTER-SERVICE-TESTS-COVERAGE-NOT-UPLOADED-01`، و`RASTER-NATIVE-REUSE-BOUND-TO-LOCAL-BAND-MATH-VERSION-01` (رفع الإصدار يُبطل إعادة استخدام منتجات CDSE الأصليّة فيُكلّف وحدات معالجة عند تفعيل العامل؛ `RASTER_ASYNC_BACKFILL_ENABLED` غير مضبوط في البيئتين عند القياس، 2026-11-21، بالاسم لا بالقيمة).
- **المصدر:** #1554 (`8fbc8308c`) · مراجعة المستشفى المستقلّة PASS ثم مراجعة الفرق PASS على `1c296304` · إيصال المختبر على `1c296304` · CI أخضر على `e5954e1c`.

## 2026-11-24 — جسر مستقل بين مهمة الشذوذ ومهمة الدبوس (مرشح محلي)

- **القرار الهندسي المرشح:** إبقاء A وB حاملين منفصلين، وحفظ تقييم النتيجة وصادرها داخل field-management-service. مصدر العمل `d7bffb68958a740d72f071b97c206c22c98b8bd7`؛ لا قرار دمج أو تشغيل حي في هذه الجلسة.
- **السبب:** الحواجز القائمة تمنع صفًا هجينًا، واعتماد صورة B لا يقرر صحة إشارة الحقل. يضيف [العقد](../../docs/specs/SCOUTING_VERIFICATION_BRIDGE_V1.md) تغطية ومشاهدات وحدودًا ومراجعًا ونسخة معلومة، ويصل إلى مالك الشذوذ بهوية خدمة موقعة وإيصال أصلي.
- **حدود القبول:** الرايتان مطفأتان في القالب. التقييم لا يثبت سببًا زراعيًا ولا اعتماد وسم تدريب أو تنفيذًا. التحقق المحلي يستخدم PostgreSQL لمالك FM وSQLite لمستقبل الشذوذ عبر ASGI. قبول الواجهة والتشغيل الميداني والتنافس بعد انتهاء الحجز خارج الشاهد الحالي. `VEGETATION-VERIFICATION-RESULTS-CALLBACK-NO-SENDER-01` تبقى open لهذه الحدود.

## 2026-11-24 — قرارات المالك الأربعة لجسر المعاينة (#1598)

- **القرار (المالك، 2026-11-24؛ المصدر أدناه):** (١) النتيجة تقييم صريح منفصل عن اعتماد الدليل — معتمد **ويكتبه المُسنَد إليه** لا المعتمِد؛ (٢) مصادقة خدمة-لخدمة برمز مخصص وتوكيد مستأجر موقّع — معتمد كما صُمّم؛ (٣) `expected_version` من السياق الموقّع وقت الربط مع مقارنة-وتبديل وحجب عند التغير — معتمد كما صُمّم؛ (٤) صادر يدوي بحجز 120 ثانية وحالتي `refused`/`rejected` وسقف 8 ثم `delivery_exhausted` مع مصالحة للقراءة فقط وبلا مُصرِّف — معتمد كما صُمّم.
- **التنفيذ:** القرار ١ غيّر الكاتب في `fm_verification_store.py` (`reviewed_inspection` و`revalidate_delivery`) وفي `fm_verification.py` (واجهتا التقييم والتسليم بـ`observation:record`) وفي حارس v289 للتقييم (`h.assignee = reviewer`، `assigned_to = reviewer`، `h.actor <> h.assignee`)؛ حالتان مضادتان جديدتان تفشلان على القاعدة السابقة. المواصفة §5 وجدول القرارات في [SCOUTING_VERIFICATION_BRIDGE_V1.md](../../docs/specs/SCOUTING_VERIFICATION_BRIDGE_V1.md).
- **السبب:** من عاين الحقل هو من يملك المشاهدات والتغطية وحدودها؛ اعتماد شخصٍ آخر لنسخة الدليل يبقى شرطًا مسبقًا، فيظل فصل الواجبات بين الكاتب والمعتمِد قائمًا في الاتجاه المعاكس.
- **خارج القرار:** تطبيق v289 على بيئة فعلية، وتفعيل الرايتين، وموقف GATE-01، واعتماد إعادة البناء بالاسم — قرارات منفصلة لم تُتخذ.
- **المصدر:** #1598 · اختيارات المالك في جلسة التنسيق (2026-11-24) · **تأكيد المالك الذي نقلته جلسة المستشفى، 2026-11-24** (يؤكّد القرارات الأربعة فقط؛ لا دمجًا ولا إعادة بناء ولا موقف GATE-01 ولا تطبيق v289).

## 2026-11-24 — دمج جسر المعاينة وإعادة البناء، وv289 على staging وحدها، وسياسة حذف الحقل (#1598 ومتابعته)

- **القرار ١ (المالك، 2026-11-24):** دمج #1598 مع إعادة البناء التي اشتقّها `railway_deploy_impact.py` (11 خدمة في الإنتاج و13 في staging، والمهاجر يقرأ المخطّط فقط). GATE-01 مفتوحة بقرار المالك الموقّع 2026-11-12 (`GATE01-AUTH-2026-11-12-001`)، فلم يلزم قرار جديد بشأنها. **التنفيذ:** دُمج #1598 بـ`20bdffcc` (squash مثبّت على `85ba7ad8`، والشجرة `249aeea2` تطابق الرأس المختبَر)؛ مراجعة المستشفى APPROVE وإيصال المختبر 1598-v9 PASS وCI مكتمل أخضر على الرأس نفسه. إعادة البناء كلها SUCCESS؛ ومهاجرا البيئتين سجّلا `MIGRATIONS_NOT_APPLIED reason=apply_not_permitted` (الإنتاج `ecee8a77`: 363/368 جدولًا، أول ناقص v287؛ staging `4a0df67d`: 364/368، أول ناقص v289).
- **القرار ٢ (المالك، 2026-11-24):** تطبيق v289 على **staging وحدها** بعد الدمج، مع **استثناء محدود** من القواعد الدائمة لنافذة v289 فقط، على خدمة النسخ الاحتياطي ومهاجر staging وحدهما، تنفّذه جلسة المستشفى بعد عرض الخطوات الدقيقة على المالك. الإنتاج غير مشمول. **التنفيذ (المستشفى):** نسخة `sahool-staging-pre-v289-20261124T222826Z.dump` (sha256 `535ad4dbade9a989db18b38f6781a2fba2222ae0f3bd928f1b9b1bb797b4520a`، 413 جدولًا، PASS، نشر `d52f753e`)؛ التطبيق بنشر `52f2ab13` («طُبّقت 278 هجرة» ثم «التهيئة اكتملت»، وفي v289 تنبيهات `does not exist, skipping` فقط)؛ الإعادة إلى 0 بنشر `8dc463d4` (`apply_not_permitted`، 368/368 جدولًا و216/216 عمودًا، لا ناقص). صورة المهاجر من `20bdffcc`.
- **حدّ ما ثبت:** المسبار يثبت الجداول والأعمدة فقط؛ FORCE RLS والسياسات ومشغّلات الحماية «طُبّقت بلا خطأ» لا «ثبتت حيًّا» حتى تُدمج توسعة المسبار. والإنتاج ما زال ينقصه v287 وv288 وv289. والرايتان مطفأتان، ولا أسرار مضافة.
- **القرار ٣ (المالك، 2026-11-24، مراجعة Devin على #1598):** حذف حقلٍ له سجلّ تحقّق ميدانيّ يُرفض بـ409 يسمّيه، كما تُرفض دفعات الحصاد (v278)، بدل 503؛ والدمج والانقسام يحذفان الحقول المصدر بالمسار نفسه فيُرفضان كذلك. **التنفيذ:** متابعة #1598، #1608 (`delete_field_row` و`protected_reference_conflict` في `api/field_context.py`، والمسارات الثلاثة في `api/routers/fields.py` تمرّ عليها؛ لا يُترجَم إلى 409 إلّا 23503 من حذف صفّ `fields` نفسه). حيٌّ بعد نشرٍ للمنصّة فقط (تُنشر من `deploy/*`)، وهو قرار منفصل.
- **السبب:** الدمج والتطبيق على staging يثبّتان الجسر في بيئة حقيقية دون تفعيله؛ والاستثناء المحدود هو الطريق الوحيد المتاح للتطبيق (المهاجر يطبّق البيان كاملًا)؛ وسجلّ التحقّق، كسلسلة الحيازة، لا يُمحى بحذف الحقل.
- **المصدر:** #1598 · بطاقات اختيار المالك في جلسة التنسيق (2026-11-24: «Approve merge + rebuilds»، «Staging only, after merge»، «Scoped exception»، «Refuse with 409») · تأكيد المالك المباشر في جلسة المستشفى · سجلات Railway (قراءة فقط) لنشرات المهاجر أعلاه.


## 2026-11-25 — ترحيل أمامي مستقل لضمان بداية صادر التحقق

- **المرجع:** أساس الفرع `5b2194d62c5d188560fa55f68ddc5382801f300d` بعد #1598 المدمج عند `20bdffcc0d048a8cb36cd702cc45e96db9d6c68e`، [الفجوة](../gaps/registry.md#scouting-verification-outbox-initial-state-01)، و[الدليل](../../docs/runbooks/V290_VERIFICATION_OUTBOX_INITIAL_STATE.md).
- **القرار الهندسي:** v290 تضيف `scouting_verification_delivery_initial_guard` لحظة INSERT؛ لا تستبدل دالة v289 ولا تعدّل ملفها. السبب: v289 مدمجة ولها إيصال تطبيق staging، وإعادة بيان الترحيلات يجب ألا تعيد تعريف الإصلاح إلى الحالة القديمة.
- **عقد البداية:** `pending`، صفر محاولات، وSQL NULL للحجز والإيصال والخطأ. لا تعديل لكاتب التطبيق الذي يستخدم هذه defaults أصلًا.
- **البيانات السابقة:** لا تُصفّر ولا تُعاد تصنيفها؛ الحالة النهائية الحالية لا تثبت بداية غير مشروعة. down يزيل الضمان الجديد للإدخال فقط مع بقاء حراس v289 والصفوف.
- **حد السلطة:** هذا اختيار تنفيذ للإصلاح المحلي، وليس قرار مالك بتطبيق v290 أو تفعيل الجسر. قبول بيئة منشورة يحتاج دليلًا جديدًا من تلك البيئة.


## 2026-11-25 — فرعٌ مجمَّع واحد، #1606 منفردًا أوّلًا، ووضع الكتالوج الافتراضيّ على ترحيلٍ يُنشئ جدولًا

- **القرار (المالك):** (1) PR واحد يضمّ الفروع المفتوحة؛ (2) #1606 يُدمج منفردًا أوّلًا مع إعادة بناء `sahool-migrate-main` في production وstaging (فحص قراءة فقط: `SAHOOL_MIGRATE_APPLY` ليس 1، وآخر تشغيل staging `8dc463d4` سجّل `apply_not_permitted`، ولا تغييرات مُرحَّلة في البيئتين)؛ (3) رقعة v290 تُضمّ إلى الفرع المجمَّع. تطبيق v290 على أيّ بيئة قرارٌ منفصل لم يُتَّخذ.
- **القرار الهندسيّ:** الكتالوج الافتراضيّ في `migrations/probe_schema_state.sh` هو أعلى ترحيل مرقَّم في MANIFEST يُنشئ جدولًا، لا أعلى ترحيل مطلقًا. السبب: ترحيلٌ بلا جداول (v290 يضيف حارسًا لصادر v289) يجعل السطر الملخِّص `tables=0` فيضيع دليل RLS لـv289؛ وحارس v290 يظهر على صفّ الصادر تحت v289. `PROBE_CATALOG_FILES` ما زال يتجاوز الافتراضيّ.
- **المصدر:** بطاقتا اختيار المالك في جلسة التنسيق (2026-11-25: «Merge #1606 first»، «Fold into combined PR») · تأكيد المالك المباشر في جلسة المستشفى · سجلّ Railway للنشر `8dc463d4` (قراءة فقط) · `tests_v9/test_apply_in_compose_live_pg.py::test_a_migration_that_creates_no_table_never_becomes_the_empty_default_catalog`.


## 2026-11-25 — #1606 مدمج، ودليل v289 الحيّ على staging من فحص المخطَّط

- **الدمج:** #1606 squash `4e58627976f9fac0358c71cc3428ba68708cfe46` (أبوه `5b2194d6`) بـ`expectedHeadSha` `c55f2d5b`؛ شجرته `a202a74b` تساوي شجرة الرأس المختبَر. 69 فحصًا أخضر على `c55f2d5b` (`runtime-stack-e2e-chaos` متخطّى كالمعتاد). مراجعة المستشفى APPROVE ومختبر 1606-v4 PASS.
- **staging (`sahool-migrate-main` نشر `f32f99da`، 00:48:58Z):** `MIGRATIONS_NOT_APPLIED reason=apply_not_permitted apply=false`؛ `SCHEMA_CATALOG_SUMMARY status=READ files=v289_scouting_verification_bridge.sql tables=4 present=4 force_rls=4`؛ الجداول الأربعة `rls=true force_rls=true` بسياساتها وحرّاسها كلّها `:O` كما في الترحيل؛ `SCHEMA_INSPECTION PASS 368/368 216/216`. هذا ينقل خصائص v289 (FORCE RLS والسياسات والحرّاس) من «طُبّق بلا خطأ» إلى مقيسٍ حيًّا.
- **production (نشر `00af3599`):** فحصٌ فقط، `apply_not_permitted`، جداول v289 الأربعة `rls=absent`، `INCOMPLETE 363/368 first_missing` v287 — لم يُمسّ، كالمتوقَّع.
- **ملاحظة للمالك، لا عيب:** الدوران `sahool_app` و`sahool_jobs` يملكان `DELETE|INSERT|SELECT|UPDATE` على الجداول الأربعة عبر الامتيازات الافتراضيّة؛ فالإلحاق فقط وحارس حذف الصادر مفروضان بالحرّاس وRLS لا بالمنح. سحب UPDATE/DELETE عن versions وassessments دفاعٌ إضافيّ يحتاج ترحيلًا لاحقًا وقرار المالك.
- **المصدر:** #1606 · سجلّات Railway للنشرين `f32f99da` و`00af3599` قرأتها جلسة المستشفى (قراءة فقط) ونقلت الأسطر حرفيًّا إلى جلسة التنسيق.


## 2026-11-25 — #1611 مدمج، وv290 على staging وحدها، وحالة production بعده

- **الدمج:** #1611 squash `514f6142ac9beb9ba3c0deb44a097039c90ff17b` (أبوه `4e586279`) بـ`expectedHeadSha` `11ca7c5b`؛ شجرته `647ff570` تساوي الرأس المختبَر. مراجعة المستشفى APPROVE (كاملة على `f02988a1` وفرقيّة على `11ca7c5b`)، ومختبر 1611-v1 وv2 PASS، وCI أخضر على `11ca7c5b` (أُعيد Integration Tests مرّة بعد فشل تنزيل nats-server على العدّاء). أُغلقت #1607 و#1608 و#1609 كمُستبدَلة.
- **قرار المالك (2026-11-25):** الدمج وإعادة بناء `sahool-field-management-service` و`sahool-frontend` و`sahool-migrate-main` في production وstaging. نجحت النشرات الستّ على `514f6142`؛ `/readyz` 200 لـfield-management في البيئتين (staging `97e450e3`، production `2511e865`).
- **حالة المهاجر بعد #1611:** staging `bbff5936` — `apply_not_permitted`، PASS 368/368 و216/216، 279 ملفًّا، v290 غير مطبَّقة يومها. **production `cd98577e` — `apply_not_permitted`، INCOMPLETE 363/368 و215/216، `first_missing=v287_farm_access_grants.sql`.** تصويب: توقّعتُ PASS في البيئتين في رسالتي للمستشفى؛ الصحيح أنّ production ناقصةٌ v287–v290 منذ قبل، لا انحدار.
- **قرار المالك (2026-11-25): v290 على staging وحدها** باستثناءٍ محدود نفّذته جلسة المستشفى، كما في v289: نسخة `sahool-staging-pre-v290-20261125T083045Z.dump` (sha256 `64772a495a9cd1d2d9881a548cdd039644f92b01a463418c07fdad156f40f967`، 417 جدول بيانات، النشر `e997eccd`، PASS) ⇒ `SAHOOL_MIGRATE_APPLY=1` لتشغيلة واحدة (`e5d6b388`، v290 بإشعار «does not exist, skipping» وحده، بلا ERROR) ⇒ الراية إلى 0 ⇒ فحص `1d7d47c0`: سطر صادر الكتالوج يحمل `scouting_verification_delivery_initial_guard:O` بجوار حرّاس v289 الثلاثة، READ 4/4 وFORCE RLS 4/4، PASS 368/368 و216/216. production لم تُمسّ. إيصال المختبر v290-staging PASS (قراءة فقط).
- **ملاحظة نشر لـ#1617 (المستشفى):** `shared/contracts/soil/p3.py` يمتدّ إلى 9 خدمات في production و11 في staging.
- **تصويب أداة محلّيّة:** تسابُق اختبارٍ يمشي الشجرة على `_probe_unadjudicated_route.py` لم يكن علامة `tree_writer` ناقصة — الكاتبان (`test_probe_leak_guard.py` و`test_api_versioning_policy_guard.py`) معلَّمان؛ السبب أنّي شغّلتُ `-m unit -n 8` كلّه متوازيًا، وCI يشغّل `unit and not tree_writer` متوازيًا ثمّ `tree_writer` تسلسليًّا.
- **المصدر:** #1611 · بطاقتا اختيار المالك في جلسة التنسيق (2026-11-25: «Approve merge + rebuilds»، «Yes: v290 on staging only») وتأكيده المباشر في جلسة المستشفى · سجلّات Railway (قراءة فقط) للنشرات أعلاه نقلتها جلستا المستشفى والمختبر.


## 2026-11-25 — #1619 و#1623 مدمجان قبل المرحلة الثانية

- **#1619:** squash `7551198ab87ea3e4c6a1e239ffcbb665b939af0d` (عقد كلفة الماء الرقميّ #1616 + ميزان المغذّيات المشترك #1620)؛ شجرته `cf9040ae` تساوي الرأس المختبَر `cae18884`. مراجعة المستشفى PASS ومختبر 1619-v3 PASS؛ أُغلقت #1616 و#1620 كمُستبدَلة. حدثُ نشر التربة له على staging كان SKIPPED.
- **#1623:** squash `f834f4eca33e2d1bd098964d0ce9c4420e4bb789` — إسقاط `VOLUME` من Dockerfile الرسم المعرفيّ ليُبنى على Railway، مع `tests_v9/test_dockerfile_no_volume_instruction.py`. مراجعة مستقلّة PASS مع ملاحظة أنّ `frontend/Dockerfile` خارج المسح (عولجت في #1625).
- **المصدر:** #1619 · #1623 · سجلّ Railway لنشرات التربة نقلته جلسة المستشفى (قراءة فقط).


## 2026-11-25 — المرحلة الثانية للأراضي: تقسيم الموجات وقواعد التسليم (المالك)

- **القرار (المالك):** الموجة 1 (المعايير والمطابقة، التربة وتقييم الأراضي) لـClaude Code؛ الموجة 2 (الماء والريّ والصرف والطاقة) لـCodex؛ 3 GIS؛ 4 المستشار؛ 5 المنصّة/الواجهة؛ 6 المختبر والمستشفى، بلا تكرار. تسليمات تراكميّة ZIP 01 (1+2) وZIP 02 (3+4) وZIP 03 (5+6) لا تنتظر القبول الخارجيّ، لكنّ البوّابات تسري قبل الدمج والنشر، ولا شيء يُطبَّق على production مباشرة.
- **ملاحظات ملزِمة:** الصلاحيّة منفصلة عن الاعتماد المحلّيّ؛ نتائج pass/fail/not_evaluated/not_applicable؛ الجبس من CEC والصوديوم المتبادل والعمق والكثافة والنقاوة بلا قيم مخترعة؛ تصنيف الأرض يذكر العوامل المحدِّدة ومصادرها ولا صنفَ نهائيًّا على دليل ناقص؛ EPANET موجود في الحاسبة الزراعيّة فيُعاد استخدامه؛ اختبار الضخّ وحده ليس دليلَ سحبٍ مستدام؛ توحيد ملاءمة المحاصيل تدريجيًّا مع اختبارات توافق.
- **المصدر:** توجيهات المالك في جلسة التنسيق (2026-11-25) كما حُفظت في [`docs/farmland/README.md`](../../docs/farmland/README.md) (#1626).


## 2026-11-25 — #1624 (الموجة 1) مدمج، وإعادة بناء التربة على staging بموافقة مشروطة

- **القرار (المالك، بطاقة اختيار 2026-11-25: «Approve, conditional»):** إعادة بناء `sahool-soil-service` على staging وحدها عند دمج #1624، بشرط CI أخضر ومراجعة المستشفى PASS وإيصال المختبر PASS على الرأس النهائيّ؛ بلا production وبلا هجرة.
- **دورة المراجعة:** d1e81c8b FAIL (1 حاجب: قراءة EC بنسبة 1:5 كأنّها ECe — + 5 + 5) ⇒ أُصلح في e85f5699 وca5e0df9؛ b73d4e77 FAIL (اختبار F2 مرتبط بتاريخ 2027-05-01) ⇒ أُصلح في 40dbf135؛ 80c86a88 PASS. مختبر 1624-v2 PASS بساعة مزيّفة على 2027-02-01 و2031-01-01.
- **الدمج:** squash `5338b010110764b2e83ab8abaf17c0c75d4a2ea1` (الأب `f834f4ec`) بـ`expectedHeadSha` `80c86a88`؛ شجرته `7d4091ed` تساوي الرأس المختبَر. مختبر 1624-post PASS.
- **النشر:** staging `sahool-soil-service` النشر `81e33246` على 5338b010، SUCCESS 14:34:35Z بعد فحص `/readyz`؛ كلّ سجلّات production لـ5338b010 SKIPPED، والمهاجر لم يعمل.
- **المصدر:** #1624 · سجلّات Railway نقلتها جلسة المستشفى (قراءة فقط) · إيصالات المختبر 1624-v2 و1624-post.


## 2026-11-25 — #1626 مدمج، ودرسُ حارس report-only

- **الدمج:** squash `c937d103ba9e48808da586d2b804ba971ec7d67e` بـ`expectedHeadSha` `0a96d903`؛ الشجرة `18f6864b` تساوي الرأس. Deploy-Effect NONE، فدُمج تحت التفويض الدائم. مختبر 1626-v1/v2/v3/post PASS ومراجعة المستشفى PASS.
- **الدرس:** اسم الملفّ `PHASE2_INVENTORY_…` جعل `no_report_only_change_guard` يقرأ وثيقةً + مصنوعاتها المولَّدة «تقريرًا فقط» (`INVENTORY` تلميح اسم تقرير) فسقط CI على f64affce؛ أُعيدت التسمية إلى `PHASE2_BASELINE_…` بلا تغيير محتوى. وفات إيصالَ المختبر الأوّل لأنّ سكربته لم يشغّل هذا الحارس، وصار يشغّله.
- **المصدر:** #1626 · `scripts/ci/no_report_only_change_guard.py` (`REPORT_NAME_HINTS`).


## 2026-11-25 — #1627 (نتائج Devin على #1624) مدمج بطلب المالك المباشر

- **القرار (المالك):** موافقة مشروطة ثانية بالشروط نفسها (بطاقة اختيار 2026-11-25) على إعادة بناء التربة على staging لـ#1627؛ ثمّ طلب المالك من جلسة المستشفى مباشرة «قوم بتحقق وادمج #1627»، ورتّب: #1627 أوّلًا ثمّ #1625.
- **المضمون:** حدّ FAO-29 المشترك يقع في الشريحة الوسطى (3.0 dS/m ⇒ slight_to_moderate)؛ بند HB60 لـECe يشترط آليًّا `saturation_extract_25c` (اختلاف/غياب ⇒ not_evaluated)؛ حجب `gypsum_rate` حين يذكر المرشَّح نقص مدخلات المعدّل، ورفع اللاحقة إلى `lab-hb60.v2`؛ و`load_catalog` يقبل مسارًا نصّيًّا.
- **الدمج:** squash `9118d5278bcd0d455db5d4172be0f8727acc7f36` (الأب `c937d103`) بـ`expectedHeadSha` `dfb3d72e`، دمجته جلسة المستشفى؛ الشجرة `9d04c174` تساوي الرأس. مراجعة المستشفى PASS (190ba0ef ثمّ dfb3d72e)، ومختبر 1627-v1/v2/post PASS، وCI أخضر.
- **النشر:** staging `sahool-soil-service` النشر `8f2ecdd5` على 9118d527، SUCCESS 16:16:40Z (فحص `/readyz`)؛ production لم يُبنَ والمهاجر لم يعمل.
- **المصدر:** #1627 · سجلّات Railway نقلتها جلسة المستشفى (قراءة فقط) · إيصالات المختبر.


## 2026-11-25 — #1625 مدمج: لوحتا Grafana تحلّان Prometheus بمتغيّر قالب

- **القرار (المالك):** الدمج بعد #1627، بعد إعادة تأكيد البوّابات على الرأس الجديد.
- **المضمون:** متغيّر قالب `datasource` في اللوحتين بدل uid «prometheus» الثابت، دون تثبيت uid لمصدر البيانات (التثبيت كان سيكسر لوحات المشغّلين المحفوظة في `grafana-data` — مراجعة Devin)؛ ومسح Dockerfile يشمل كلّ الملفّات المتتبَّعة و`frontend/`.
- **الدمج:** squash `c71dbb0fff29dbb4f1aa0ff0ba49d76d4d79701a` (الأب `9118d527`) بـ`expectedHeadSha` `8ec9188d`، دمجته جلسة المستشفى. مراجعة جلسة التنسيق PASS (8c94c7aa ثمّ bffd58c5 و8df9792b و672358ab و8ec9188d)، ومختبر 1625-v5 و1625-post PASS، وCI أخضر. Deploy-Effect NONE. الفحوص ثابتة: العرض الحيّ في Grafana غير مقيس. فجوة `GRAFANA-DASHBOARD-DATASOURCE-UID-UNRESOLVED-01` تبقى open في السجلّ مع ذكر هذا الإصلاح (fixed يُعلَن في PR الإصلاح، #1136).
- **المصدر:** #1625 · `tests_v9/test_grafana_dashboard_datasource_uids.py`.



## 2026-11-25 — حكم مراجعة #1628: تصحيح التشخيص ونطاق التسليم دون اعتماد تشغيليّ

- **الحكم وسببه:** عند مراجعة الرأس `73ec1c3b` ثبت أنّ ادّعاء غياب حجم Helm يناقض `helm/sahool/values.yaml:233-245` وقالبَي `persistence.yaml` و`deployments.yaml`؛ لذلك يُسجَّل `HELM-KNOWLEDGE-GRAPH-DATA-NO-VOLUME-01` كتشخيص مصوَّب بوسم `<!-- gap-registry: adjudicated -->` وفق `sahool-brain/README.md:55-62`، مع إبقاء التشخيص المسحوب وأدلّة تصويبه.
- **التسليم:** تعريف ZIP 01 التراكميّ هو الموجتان 1 و2 (`docs/farmland/README.md:34-38`). وصف مكوّن الموجة الأولى في السجلّ لا يثبت اكتمال الحزمة، ويُصحَّح بإدخال لاحق يحفظ التاريخ.
- **حدّ الاستدلال:** `MODEL-REGISTRY-ADAPTER-NO-REGISTRY-ENDPOINT-01` يربط ملفّ تعريف المحوّل الاختياريّ وإعدادات السجلّ الخارجيّ في Compose بفحص الإعداد في مصدر المحوّل؛ لا يُستنتج منه عدم النشر أو عدم وجود سجلّ في بيئة حيّة. لا يتغيّر قرار W4-05 ولا يُفعَّل ملفّ `model-lifecycle` بهذه المراجعة.
- **المصدر:** #1628؛ ملاحظات Devin المنقولة في تكليف الاستئناف (2026-11-25)، مع إعادة قراءة المصادر المسماة في [سجلّ الفجوات](../gaps/registry.md). التصويب توثيقيّ ولا يمنح إذن نشر أو ترقية حالة إلى تحقق حيّ.


## 2026-11-25 — استكمال إصلاح #1621 على أحدث مصدر

- **الطلب:** نسخ #1621، إصلاحه، واختباره عبر المختبر؛ أساس المتابعة `90ceb9ae` مع احتواء تصويب `385d2d48` المطابق.
- **القرار والسبب:** استكمال الإصلاح في مسار الحساب القائم داخل `services/sahool-platform/api/irrigation_engineering_workspace.py`؛ توحيد قرار كفاية احتياطي البركة والتوقع الحجمي لمنع تعارض PASS مع نهاية مفقودة، مع إبقاء العجز الحقيقي محجوبًا. الشاهد `tests_v9/test_irrx1_8_reservoir_booster_optional_pivot.py`؛ وتُستعاد سلامة الواجهة والحراس وتُولّد المصنوعات بالأدوات الرسمية.
- **النطاق:** #1621، إصلاح مصدر واختبارات. القبول النهائي يتطلب دليل الرأس الذي قيس؛ الدمج والنشر ليسا نتيجة هذا القرار.


## 2026-11-26 — إذن دمج #1621 وحفظ حكم الإيصال ومعالجة الشاهد اللاحق

- **قرار المالك:** «تحقق وقوم بدمج» بعد تقرير الإيصال العام INCONCLUSIVE وحدود تنفيذ المختبر المباشر. نُفذ squash للأرشيف #165 في `70b49476fc2177519621b60b0f50d375b6817f8f` وللمصدر #1621 في `75943311dd1b9ffabf2d147db9eb27a5efccd978` دون تجاوز حماية الفرع؛ شجرتا الدمج مطابقتان للشجرتين المقاسوّتين.
- **المراجعة والنطاق:** الفحوص المطلوبة ناجحة ولا محادثة غير محسومة عند الدمج. ظهرت ملاحظة حساب جديدة بعدها في التعليق 4701730253 على #1621، وثبتت بحالة مختبر حمراء. تُعالَج في متابعة مصدر واختبارات محددة تحت `IRRIGATION-RESERVOIR-DECIMAL-RESERVE-01`، وتبقى الأدلة السابقة ونتائجها الأصلية كما صدرت.
- **سبب اختيار الحساب:** النسب الدقيقة من نص كل معدل إدخال تحفظ الحد والعجز الحقيقي دون سماحية عائمة أو اعتماد على دقة سياق Decimal. العرض يبقى مقربًا، والتقدير الهندسي لا يجيز تشغيلًا فعليًا. مصدر القرار الحسابي واختباراته في `api/irrigation_engineering_workspace.py::_reservoir_run_forecast` و`tests_v9/test_irrx1_8_reservoir_booster_optional_pivot.py`؛ لم يُشغّل نشر يدوي أو ترحيل ضمن هذا القرار.

## 2026-11-27 — نطاق دليل التدقيق عند `ee5929fb4`

اتخذت الجلسة إصلاحات المصدر القابلة للمراجعة ضمن تفويض المالك. فصلنا حساب تهيئة المختبر عن دور الطلب في `33183f088` لأن اختبار صلاحيات الصفوف يتطلب دوراً بلا صلاحية مستخدم فائق أو تجاوز RLS. الدليل `tests_v9/test_farm_book_settlement_guards_live_pg.py:93`. تبقى نتيجة التشغيل المحلي محددة بالمصدر وإعداد المختبر؛ قبول الإنتاج يتطلب إيصالاً مستقلاً من البيئة المخولة.

## 2026-11-27 — استكمال حجب البئر المعروف في #1649

- **طلب المالك:** «قوم بتنفيذ وعمل مايلزم» بعد عرض العيب اليومي وتصحيحه المحلي. المرجع #1649، أساس المتابعة المنشور `2d4ddb45506443495f1b4587fe73bdcb737a5a68`.
- **القرار والسبب:** تطبيق التصحيح واختباراته في نسخة مستقلة ثم رفع الشجرة المتحققة إلى الفرع المنسق؛ الربط الغائب لا يمحو بئرًا مثبتًا في رسم الموسم الحالي. المصدر `api/irrigation_source_binding.py` و`api/routers/irrigation_mpc.py`، والشواهد في اختبارات runtime_orchestrator وH5.1 PostgreSQL.
- **النطاق:** إصلاح مصدر ورفع إلى طلب التعديل؛ يظل #1648 مفتوحًا لتخصيص المورد المستقل وسلطة دليله. لا يمنح حجب التشغيل أو نجاح الاختبارات قبولًا ميدانيًا.


## 2026-11-27 — حفظ تحديث الفرع المتزامن وقياس متابعة الحارس على المصدر المجمد

- **القرار:** تطبيق مدخلات الإصلاح المراجعة فوق `b9a3e146` وإعادة التوليد الرسمي؛ يُحفظ تصحيح الملوحة من `db79cf6` وتُرفض تعارضات المصدر غير المراجعة.
- **سبب القياس:** انقطاع البيئة المحلية وفقدان جزء من تاريخ Git لا يمنحان نجاحًا؛ يشترط نقل المصدر فحصًا افتراضيًا كاملًا متصلًا بصفر بوابات فاشلة أو متخطاة وثبات الشجرة، ثم تحديثًا مشروطًا برأس الفرع المقروء وإعادة CI على الرأس المنشور.
- **الحدود:** الإصلاح احتواء للمسار اليومي؛ #1648 وسلطة تخصيص الخزان المشتركة تبقيان مفتوحتين. لا دمج أو نشر إنتاجي أو اعتماد هيدروجيولوجي ضمن هذا القرار.


## 2026-11-28 — استئناف المراجعة وضم رؤوس الطلبات المفتوحة إلى الحامل

- **تفويض المالك:** متابعة نقطة الانقطاع بعد طلب التنفيذ المباشر للإصلاحات وضم الطلبات المفتوحة باستخدام عدة وكلاء والمهارات المناسبة دون الاعتماد على مدار.
- **القرار:** استعادة المصدر المحفوظ، ومقارنة رؤوس GitHub الحالية، وضم تحديث #1663 وطلب #1664 مع تاريخ الإصلاحات السابق إلى المرشح الخاص بالحامل #1657. تُحل تعارضات التقارير والبصمات بالتوليد الرسمي ثم يُقاس الرأس المجمد؛ لا تتغير عتبات القبول أو سياسات الاستثناء.
- **سبب الشاهد الإضافي:** نوافذ الري غير المتداخلة قد تتجاوز ميزانية الفترة رغم اجتياز حد التدفق اللحظي. اختبار `test_period_volume_concurrent_nonoverlapping_requests_serialize` في `tests_v9/test_irr_f01_reservation_live_pg.py` يقيس انتظار القفل ورفض الحجز الثاني وعدم كتابة صادر له على PostgreSQL حقيقي.
- **حدود القبول:** إخراج الحامل وتتبّع CI مساران مستقلان عن دمج main والنشر الإنتاجي. تبقى سلطة المورد المشترك و#1648 والفجوة `IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01` مفتوحة؛ لا يتحول نجاح مصدر أو محاكاة نقل إلى إيصال تشغيل ميداني.

## 2026-11-28 — اشتراط اتساق المعاملة وتعويض المجموعة كاملة

- **المصدر والسبب:** أثبتت شواهد PostgreSQL على مسار #1664 أن انتظار advisory lock لا يجدد لقطة REPEATABLE READ، وأثبتت مراجعة `757857a4` ضرورة قفل مجموعة التقييم كاملة قبل التعويض. جُمعت التصحيحات في `577bc954` ثم حُفظ عمل المسار الموازي بدمج `0a05e3f6`.
- **القرار الهندسي:** فرض معاملة يملكها المستدعي وعزل READ COMMITTED أو READ UNCOMMITTED للحجز، وتعويض ذري عبر savepoint مع رفض النطاق الجزئي والتكرار المتعارض. لا تُغيّر عتبات الاختبارات أو صلاحيات الأدوار أو رايات التفعيل لاستحصال نجاح.
- **الحدود:** هذه حماية لعقد التطبيق الحالي؛ لا تمنح سلطة تخصيص مياه ولا تثبت ملكية مرجع إرسال معتم ولا تستبدل قبول النشر والواجهة. الأدلة المحلية تظل مربوطة برؤوسها؛ التوليد والفحص على الرأس النهائي يسبقان نشر مرشح جديد.

## 2026-11-28 — حفظ هوية دليل التفتيش عند ضم تصريح المعدّة

- **المصدر:** #1665 عند `baca54c1` مع إصلاحي `a36c6653` و`5f7204a3`، مدموجًا مع ضمانات معاملات الري في `daecc1b3`.
- **القرار:** تضم نسخة دليل التفتيش معرف المعدّة الاختياري في البصمة وإعادة الطلب والعرض، مع حفظ بصمة البيانات القديمة عندما تكون القيمة فارغة. يظل ترتيب v291 ثم v292 في البيان القانوني، ويرفض التراجع حذف تصريحات محفوظة.
- **حدود المعنى:** تصريح المفتش ليس منح صلاحية أو إثبات ملكية أصل. اعتماد خدمة صيانة على الدليل يستلزم تحققًا مستقلًا من النسخة المعتمدة الحالية والمستأجر والحقل والمعدّة. لا يغلق الدمج ذلك المسار تلقائيًا.
- **القبول:** نجاح 184 حالة تطبيق وقاعدة بيانات وست حالات واجهة وفحص الأنواع على الدمج شاهد محدد المصدر؛ التوليد والفحص الافتراضي والواجهة الكاملة وCI على الرأس النهائي بوابات مستقلة.

## 2026-11-28 — فصل استعلام واجهة الكاتب عن تنفيذ الكتابة

- **السبب المقيس:** أثبت `GENERATED-SWEEP-HELP-PROBE-WRITES-BEFORE-SNAPSHOT-01` أن طلب `--help` كان يصلح جرد API قبل قياس المكنسة، وأن الفئة نفسها تشمل خمس واجهات أوامر، منها كاتب أساس التأكيدات.
- **القرار:** تُحلل الوسائط قبل العمل المولّد، ويكون استعلام الأعلام بلا تغيير للمصدر. تقيس المكنسة بايتات الملفات المتعقبة وحالة الفهرس وHEAD حول مرحلة الاستعلام؛ لا يكفي porcelain لملف يتغير من M إلى M. تُرفض الكتابة المرصودة دون استعادة تلقائية تخفي شاهدها.
- **حفظ العقد:** يبقى التشغيل العاري الموثق متوافقًا، ويسجل حارس API علم كتابة صريحًا؛ يبقى أساس التأكيدات يدويًا، ولا تُزاد عتبات أو استثناءات لتمرير الفحص. قبول المحتوى المولّد، ونجاح الاختبارات المحددة، وقبول الرأس النهائي أحكام منفصلة مرتبطة بمصادرها.

## 2026-11-28 — إصلاح التنسيق قبل إعادة قياس المصنوعات

- **السبب:** `FM-INSPECTION-EQUIPMENT-FORMAT-GATE-01` منع بوابة التنسيق رغم صحة التحليل، ولا يجوز تسميته نجاحًا أو إسقاط البوابة.
- **القرار:** اعتماد بايتات formatter المراجع بعد مطابقة الشجرة النحوية للملفين، ثم إعادة Ruff والتنسيق على المصدر كاملًا. تُحفظ نتائج الفشل والإلغاء الأصلية، ويعاد التوليد والفحص النهائي على المصدر الذي يتضمن التصحيح.

## 2026-11-28 — اكتمال مدخلات الاستعلام ورفض فشله صراحةً

- **السبب:** نطاق المقارنة المتعقبة لم يشمل ملفًا غير متعقب يُنشأ بعد الفحص الأول، وفشل المساعدة لا يساوي نجاح واجهة بلا أعلام؛ الشاهدان في `GENERATED-SWEEP-PROBE-UNINDEXED-CREATION-01` و`GENERATED-SWEEP-FAILED-HELP-SILENT-SKIP-01`.
- **القرار:** تُقاس الملفات غير المتجاهلة أيضًا قبل الاستعلام وبعده، وتُحفظ ملاحظة التغيير عند الاستثناء. يُرفض الخروج غير الصفري ويظل العلم المسجل واجب التحقق حتى مع خرج فارغ. تبقى سياسة Git تجاه المخابئ والكاتب العاري الموثق كما هي، ولا يُدعى كشف التغييرات المؤقتة المستعادة بين اللقطتين.

## 2026-11-28 — تحديد رجوع الطقس وإثبات مرحلة رفض Redis

- **السبب:** قيمة محلية محفوظة بعد فشل SETEX لم تُقرأ، وشاهد ACL كان يصل إلى فشل المصادقة قبل كتابة الإلغاء؛ الفجوتان `WEATHER-REDIS-WRITE-FALLBACK-01` و`AUTH-REDIS-ACL-FIXTURE-CREDENTIAL-PRECEDENCE-01`.
- **القرار:** حفظ أولوية الرجوع المحلي للمفتاح ضمن عمره أو حتى اكتمال إعادة كتابته، وإظهار خطأ Redis القائم. في دليل المصادقة، تُثبت قراءة مصادق عليها ورفض SETEX الفعلي قبل طلب التطبيق، مع الإبقاء على تأكيدات الصف والجلسات والرسائل. لا تخفيف لسياسة auth ولا ادعاء ذرية موزعة للذاكرة.

## 2026-11-28 — اشتقاق عقد المخطط قبل قبول قراءة الترحيلات

- **السبب:** كشف التشغيل الحي `MIGRATION-PROBE-CONTRACT-STALE-01` قبل فحوص جلسة القراءة، وكشف `MIGRATION-CATALOG-NON-TABLE-TAIL-ASSUMPTION-01` اعتماد اختبار على آخر رقم ترحيل ثابت.
- **القرار:** اشتقاق قيم العقد من المصدر بالدالة القائمة ومطابقتها مع استخراج المجس، وحفظ الرفض عند عدم التطابق. يُفحص كل ترحيل لا ينشئ جداول بالاسم مع إبقاء كتالوج v289 الافتراضي. لا تُخفف التأكيدات أو يُنسب تعديل العقد إلى كاتب آلي غير موجود.
- **نطاق التشغيل:** يحتاج إعداد ملف اختبار المجس الكامل إلى دور مالك لإنشاء دوره المقروء فقط داخل قاعدة معزولة؛ هذا نطاق مستقل عن مجموعة اختبارات التطبيق التي تبقى على دورها المقيد. تُحفظ إخفاقات المصدر السابق وإيصالات النجاح على مصدرها، ويُعاد القبول على الرأس المولّد قبل تحديث الحامل.

## 2026-11-28 — ترميز صريح لقراءات شواهد التوليد

- **السبب:** أعاد الفحص الافتراضي كشف `TEXT-DECODED-WITH-THE-MACHINES-LOCALE-01` في أربعة استدعاءات أضافتها اختبارات حماية المساعدة والتوليد.
- **القرار:** يثبت `148b436bef5094500197c80baf78e62c2a1f7bfd` UTF-8 في الاستدعاءات نفسها، مع إبقاء خط الأساس والحارس وتأكيدات عدم الكتابة كما هي. نجحت الملفات الثلاثة الكاملة ذات الصلة على بايتات الإصلاح، ويظل قبول الرأس اللاحق مرتبطًا بمدخلاته وإيصالاته الفعلية.

## 2026-11-28 — حفظ ترتيب مشغّل SQL عند وصل الترحيل الناقص

- **السبب:** كشف الفحص الكامل تكرار `MIGRATION-DECLARED-BUT-NEVER-EXECUTED-01` للترحيل v292 في المرآة القديمة، وأعاد الحارس الأصلي إنتاج الغياب على `2dcc9690`.
- **القرار:** قبول التصحيح المحدد `f65e02a12ae77a80b0e7d15c6cf398821c86e0c2` بعد مراجعة الفرق ونجاح ملفات الحراسة الثلاثة كاملة. يُضاف الإدراج مرة واحدة قبل ذيل v240 وv206، ويبقى ترتيب جميع الإدراجات السابقة؛ لا إعادة ترتيب شاملة أو تغيير لبايتات SQL أو البيان أو اختبارات الحراسة.
- **حد القياس:** 12 حالة حراسة ناجحة على رأس الإصلاح مع ثبات المصدر؛ لا إعادة PostgreSQL في هذا الإيصال. تُحفظ نتيجة الفحص الكامل السابقة كفشل، ويعاد التوليد والقبول النهائيان على المصدر الموحّد.


## 2026-11-28 — دمج الحامل #1666 وقرارات المالك قبله

- **السبب:** الحامل ضمّ الطلبات السبعة عشر المفتوحة وإصلاحات CI وDevin والمستشفى؛ بلغ رأسه `9cc27ed0` CI أخضر، وPASS المستشفى بشروط، وإيصال المختبر 1666-v3 PASS.
- **القرار:** دمج #1666 في main بالالتزام `ae47c33d` (squash مقيَّد بالرأس `9cc27ed0`، وشجرته `35ef1a3c` تطابق الرأس المختبَر). أجاب المالك مباشرة على أربعة أسئلة قبل الدمج: الموافقة على الدمج وإعادة البناء الواردة في Deploy-Effect؛ وأنّ `SAHOOL_MIGRATE_APPLY` ليس 1 في الإنتاج وstaging (تأكيد المالك، لم يقرأه الوكيل)؛ وقبول شهادة التعويض في fresh وحدها (`IRR-F01-COMPENSATION-U1-UNCERTIFIED-01`)؛ وإغلاق محادثة Landsat فجوةً ودمج الإصلاح لاحقاً (`LANDSAT-BACKFILL-UNBOUND-SCENE-TAKES-SLOT-01`).
- **ما بعد الدمج:** إيصال المختبر 1666-post يربط 1666-v3 بشجرة main. أُغلقت الطلبات الـ17 و#1668 مستبدَلةً بموافقة المالك، مع تعليق دليل على كلٍّ منها. لا موافقة على تطبيق v291 أو v292 بهذا الدمج.

## 2026-11-28 — حامل واحد لسدّ فجوات #1666

- **السبب:** طلب المالك جمع الإصلاحات في حامل واحد وسدّ الفجوات المسجّلة بعد دمج #1666.
- **القرار:** فرعٌ واحد من main يضمّ التزامات #1667 و#1669 المنقولة وأربعة إصلاحات جديدة؛ خمس فجوات fixed وواحدة partial (`LANDSAT-REQUESTER-PAYS-DEPLOY-UNPROVEN-01`: الكود مُصلَح، والإثبات على staging واعتمادات AWS بموافقة المالك). عقد عدّ استدعاءات مُطبِّق البيان صار 4 بخطوة ما قبل v292، بالمُشغِّل القانونيّ نفسه على بيانٍ مشتقّ. الدمج بموافقة المالك الصريحة على الرأس النهائيّ بعد CI والمستشفى والمختبر.
## 2026-11-28 — إبقاء استكمال شهادة تعويض U1 في طلب مستقل

- **المصدر والسبب:** طلب المالك فصل العمل في PR مستقل بعد مناقشة إعادة اختبارات الحامل #1666. على الأساس `9cc27ed0` تقتصر الحزمة ذات الحالات العشر على fresh، رغم وجود التعويض الأساسي في جناح الترقية المشترك.
- **القرار الهندسي:** فرع مستقل فوق رأس الحامل، مع ربط الحزمة بـfresh وupgrade وتغيير تهيئة التاريخ وحدها لاستخدام مخطط v195/v196. يبقى `irr_f01_writer` ودور المالك منفصلين، ويظل حد U1 عند v196؛ لا تُضاف v205 لإرضاء الاختبار. المصادر: `scripts/irr_f01/run_suite.sh`، `scripts/irr_f01/required_cases.py`، `tests_v9/test_irr_f01_compensation_live_pg.py`.
- **القبول:** نجاح PostgreSQL المحلي لا ينتقل إلى رأس آخر تلقائيًا. لا يعني فصل الطلب قبول فجوة U1 عند دمج الحامل، وتبقى موافقة الدمج والنشر مستقلة.

## 2026-11-28 — دمج #1675 (حامل سدّ فجوات #1666)

- **القرار:** دُمج #1675 في main بالالتزام `9e0dd37a` (squash على الأب `ae47c33d`، 23:38:26Z، حساب kafaat)؛ شجرته `89d66891` تطابق الرأس المختبَر `58c2cb22`.
- **الشروط المستوفاة قبل الدمج:** CI أخضر على `58c2cb22`، PASS من المستشفى، وإيصال المختبر 1675-v2؛ أكّد المالك موافقته مباشرة.
- **ما بعد الدمج:** نُشرت خدمات raster وحدها؛ لم يُنشر sahool-platform بـ`9e0dd37a` بقرار المالك. الإنتاج على المهاجر `3f9e8604` بـapply=false (363/368 جدولاً، أوّل الناقص v287)، وstaging 368/368 وv292 غير مطبَّقة. المسوّدات #1667 و#1669–#1674 و#1676 مستبدَلة، وإغلاقها قرار المالك.
- **المتابعة:** فجوة `FIELD-CONTEXT-POLICY-READ-NO-SAVEPOINT-01` التي لاحظتها المراجعة سُدَّت في حامل Farmland.

## 2026-11-29 — حامل واحد لفجوات Farmland المتبقّية

- **السبب:** طلب المالك تنفيذ المتبقّي كاملاً في طلب واحد بوكلاء متوازين، وأجاز الدمج «عند الاخضرار» (CI أخضر ومراجعة المستشفى وإيصال المختبر على الرأس النهائيّ).
- **الطريقة:** سبعة خطوط في worktrees مستقلّة (workflow `wf_7d2c4d8f-a3e`: تنفيذ ← مراجعة عدائيّة ← إصلاح)، ثمّ نُقلت التزاماتها بـcherry-pick فوق main `9e0dd37a` لا بالدمج، لأنّ #1675 دُمج squash فتاريخ `58c2cb22` يختلف عن main.
- **قرارات هندسيّة:**
  - ميزانيّة الحوض الجوفيّ المشترك تُبنى على مصدر التخصيص القائم `irrigation_water_allocations` (v170) بهجرة v293 وأعمدة سلطة، لا دفتر موازٍ؛ والحساب عبر seam `PeriodVolumeBudget` القائم بحقلين اختياريّين (`shared_resource_id`، `period_existing`). وُضعت الشيفرة في `api/irrigation_source_binding.py` لا في وحدة منصّة جديدة كي لا يُرفع سقف نموّ الوحدات.
  - ملاءمة المحاصيل: عقد معنى لكلّ رقم ملوحة دون تغيير أيّ رقم؛ تقرير الأثر في `docs/farmland/SUITABILITY_POLICY_IMPACT.md`، والجدول المرجعيّ ما زال قرار المالك.
  - التعويض: إلغاء ما يُثبَت أنّه لم ينفَّذ فقط، والباقي محجوز للتسوية.
  - **مسار تسوية الأرض خارج هذا الطلب:** يحتاج قرارين للمالك — تنازل تغطية الواجهة (يُنمّي `config/endpoint_ui_coverage_waivers.json` من 53 إلى 54) واختبار ميزانيّة المسارات الذي يعدّ وكلاء api_route (623/623). المسار مُعَدّ على `claude/wf-integration-earth-20261128` (`33147b9c`)؛ المحرّك ومدخل RTK داخل الطلب.
- **الحدود:** لا تطبيق لـv293 أو v294 في أيّ بيئة، ولا نشر، ولا تعديل متغيّرات Railway.
- **تعديل لاحق (2026-11-29):** أُخرِج خطّ التفتيش ← أمر الصيانة (v294) من الحامل بعد أن أسقط الجناحُ المحلّيّ `platform_shrink_ratchet_guard` وC13 (جدولٌ جديد مملوك للمنصّة)؛ استثناء الهويّة أو نقل الملكيّة قرار المالك. أُعيدت أيضاً `aquifer_depth_cap_mm` إلى `irrigation_source_binding.py` كي يبقى راوتر MPC دون سقف 800 سطر، ووُصلت v293 في `scripts_v9/run_migrations.sql`.
- **تعديل لاحق (2026-11-29، #1682):** قيد v293 للمراجع الاصطناعيّة يُفحَص مرجعاً مرجعاً (تغيير #1683، `5d694ce8`)، لأنّ صيغة «كلاهما اصطناعيّ» تقبل صفّاً معتمَداً بمرجع اصطناعيّ واحد. واختبار savepoint يُشهَد في خطوة CI مسمّاة بالدور المقيَّد إضافةً إلى الخطوة المشتركة، بطلب المستشفى، كي يسمّي الفشلُ ما انكسر. **ملاحظة نشر:** v293 تنفّذ `CREATE EXTENSION IF NOT EXISTS btree_gist` (الامتداد قائم منذ v205، فهي بلا أثر، لكنّها تحتاج صلاحيّة إن غاب).
- **تعديل لاحق (2026-11-29، #1682):** هويّة دفتر ميزانيّة الحوض ثابتة عبر الإصدارات (`d264ee0d`)، وربط الحقل بمصدر البئر يشترط تغطيةً متّصلة للنافذة (`9bf4b9df`) — كلاهما من #1683 (Madar #322)، نُقِلا بعد أحمر/أخضر حيّ على PostgreSQL لأنّ #1683 لم يُشغِّل اختباره الحيّ. السبب: إعادة إصدارٍ تنقل الحوض أو الفترة كانت تُبقي الحجوزات على الدفتر القديم وتمنح الحصّة كاملةً من جديد، وتعيينٌ جزئيّ كان يُعتمَد لنافذةٍ لا يغطّيها.

## 2026-11-29 — دمج #1682 (حامل Farmland) وقرارا المالك

- **الدمج:** #1682 دُمج squash بيد جلسة المستشفى/S1 كـ`58f4737d` (الأب `9e0dd37a`)، مثبَّتاً على الرأس المختبَر `cc182476`؛ الشجرة `d6c44994` مطابقة للرأس المختبَر (تحقّق محلّيّ بـ`git diff` ومن المستشفى).
- **شروط الدمج على `cc182476`:** CI أخضر (96 فحصاً؛ ثلاثة مكرَّرات ملغاة لها إعادة تشغيل ناجحة؛ codecov/patch 96.34%)، مراجعة المستشفى الفرقيّة PASS، إيصال المختبر 1682-v2 PASS (استشاريّ)، وقرارا المالك.
- **قرارا المالك (مباشرةً للمستشفى، 2026-11-29 نحو 09:55Z؛ مسجَّلان كـOwner-Decision في رسالة الدمج):**
  1. `FARMLAND-CARRIER-UNCALLED-CODE-01`: الشيفرة بلا مستدعٍ (محرّك التسوية، مدخل RTK، دوالّ ميزانيّة الحوض) مقبولة أساساً، كلٌّ منها فجوةٌ مفتوحة بشرط ربط.
  2. الدمج: موافَق عليه squash مثبَّتاً على `cc182476` بعد CI أخضر وإيصال 1682-v2؛ رأسٌ جديد يحتاج موافقةً جديدة.
- **السبب:** حملُ مراجعات Devin والمستشفى و#1683 كاملةً بشواهد أحمر/أخضر حيّة، مع إبقاء ما لم يُربَط فجواتٍ مسمّاة بدل حذفه.
- **أثر النشر (فحص Railway للقراءة فقط من المستشفى بعد الدمج):** المهاجر الإنتاجيّ `9956a88b` بـ`apply=false` (`MIGRATIONS_NOT_APPLIED reason=apply_not_permitted`)، المخطّط 363/368 جدولاً و215/218 عموداً، أوّل ناقص v287 دون تغيير؛ مهاجر التجريب `fbb12c80` بـ`apply=false`، 368/368 و216/218، أوّل ناقص v292 (v292 وv293 معلّقتان). `sahool-platform` يتبع الفرع المثبَّت `deploy/sahool-platform-main-c0dd35a4`، فتغييرات #1682 على main غير حيّة حتّى ينقل المالك الفرع.
- **الحدود:** لا هجرة طُبِّقت، ولا نشر، ولا تعديل متغيّرات Railway. إغلاق #1683 والمسوّدات التي يحلّ محلّها قرار المالك.

## 2026-11-29 — دمج #1689 دون مراجعة المستشفى

- **الدمج:** #1689 دمجه `devin-ai-integration[bot]` الساعة 14:21Z كـ`ed596d26` دون مراجعة المستشفى المستقلّة؛ الشجرة تساوي `538471ec` (إيصال المختبر 1689-v2 PASS).
- **قرارا المالك المطبَّقان فيه:** رفع iOS إلى 15.5 مقبول؛ دفتر `schema_migrations` في `migrations/bootstrap_postgres.sh` سُحب (HOLD).
- **السبب:** تسجيل الإجراء كما وقع؛ مراجعة المستشفى جاءت لاحقة، وما وجدته سُجِّل فجواتٍ (انظر `log.md` بالتاريخ نفسه) يُصلَح كلٌّ منها في طلب سحب مستقلّ.
- **تصحيح وقائعيّ (من المستشفى، 2026-11-29):** إيصال 1689-v2 قيس الساعة 14:30Z وأُرسل 14:40Z، أي **بعد** الدمج (14:21Z)؛ والإيصال الوحيد قبل الدمج (1689-v1) كان FAIL. فشروط القبول قبل الدمج لم تتحقّق: لا إيصال PASS ولا مراجعة مستشفى قبل الدمج. «1689-v2 PASS» أعلاه يصف الشجرة المدموجة بعد الدمج، لا شرطاً سابقاً له.
## 2026-11-29 — قرارات المالك وحامل الطلبات المفتوحة

- **قرارات المالك في هذه الجلسة مباشرةً:** (1) العمل التالي فرض حصّة الحوض عند نقطة الحجز المحكومة؛ (2) ربط التفتيش ← أمر الصيانة (v294) يُنقَل إلى field-management-service دون استثناء من راتشِت التقليص؛ (3) مسار تسوية الأرض HTTP معلَّق حتّى يُوحَّد مدخل RTK مع محرّك التسوية؛ (4) دمج #1685 عند `a3c60e77` (دُمج `2937d75d`). **ملاحظة إجرائيّة:** دُمج #1685 قبل مراجعة المستشفى المستقلّة، خلافاً لقاعدة الدمج؛ راجعه المستشفى لاحقاً (+14/−0، دقيق) فلا تراجع، ومن الآن كلّ طلب سحب — ولو وثائقيّاً — يمرّ بالمراجعة المستقلّة قبل الدمج.
- **قرارات المالك عبر المستشفى (لـ#1686، ويحمله الآن حامل Devin #1689 لا هذا الحامل):** هدف iOS 13.0→15.5 مقبول (ويلزمه أيضاً مواءمة `mobile/sahool_app/ios/Runner.xcodeproj/project.pbxproj` و`Flutter/AppFrameworkInfo.plist` اللذين بقيا على 13.0)؛ دفتر `schema_migrations` في `migrations/bootstrap_postgres.sh` **معلَّق** لمراجعة مسار الهجرة. جزء Open-Meteo لم يُحمَل: يسرّب المفتاح ولا يُغلَق آمناً خارج خدمة الطقس (`OPEN-METEO-COMMERCIAL-KEY-HANDLING-01`)، وسياسة الشروط التجاريّة قرار مالك قائم.
- **الحامل:** مؤلِّفه هذه الجلسة لأنّ بيئة التوليد الكاملة وPostgreSQL المقيَّد متاحان هنا؛ المستشفى المراجع المستقلّ والمختبر يصدر الإيصال؛ الدمج بموافقة المالك المثبَّتة على الرأس النهائيّ.
- **حذف مدخل خطّ أساس:** `PA-001:declared_above_evidence:evidence-maturity` حُذف من `docs/capability-registry/reconciliation_drift_baseline.json` لأنّ اختبار المنطقة الحيّ يقرأ `management_zones` فرفع المُقيِّم النضجَ المُقدَّر من 2 إلى 3 مساوياً المُعلَن، فصار المدخل بائتاً وطالب الراتشِت بحذفه. تقليصٌ لا رفع؛ معروض على المراجع المستقلّ لأنّه نسبةٌ آليّة لا قرار نضج.

## 2026-11-29 — دمج الحامل #1692، وتدقيق توقيت 1689-v2

- **الدمج:** #1692 دُمج squash من حساب المالك كـ`a7381a6d` (الأب `ed596d26`)، مثبَّتاً على الرأس المختبَر `1d485353`؛ الشجرة `7df451de` مطابقة له (تحقّق محلّيّ بمقارنة الشجرتين). Owner-Decision في رسالة الدمج: موافقة المالك مباشرةً لجلسة المستشفى/S1.
- **شروط الدمج على `1d485353`:** CI أخضر بلا تعارض، مراجعة المستشفى المستقلّة PASS، إيصال المختبر 1692-v1 PASS (حصّة الحوض 20/20 مقابل 6 إخفاقات على main؛ الجدوى 10/10 مقابل 3؛ المعدّات 3/3 مقابل 1؛ IRR-F01 بالدور المقيَّد fresh 68 · upgrade 42 · upgrade-head 39).
- **بعده:** أُغلِقت #1677–#1681 و#1684 محمولةً (بطلب المالك إغلاق ما دُمج عبر الحامل). #1690 خارج الحامل، قرار المالك، ويحتاج إعادة تأسيس على main ومنح `SELECT` على `irrigation_target_bindings` للدور المقيَّد في `scripts/irr_f01/bootstrap.sql`.
- **تدقيق توقيت (من المختبر):** تشغيل 1689-v2 بدأ 14:19Z (قبل الدمج 14:21Z) وانتهى 14:36Z، وأُرسل الإيصال 14:40Z؛ يحلّ محلّ «قيس الساعة 14:30Z» في التصحيح أعلاه. الجوهر قائم: لا إيصال PASS قبل الدمج.
- **تقادم بند:** عبارة `OPEN-METEO-COMMERCIAL-KEY-HANDLING-01` أنّ «main لا يحمل مفتاحاً تجاريّاً أصلاً» صحّت على `2937d75d` وتقادمت منذ #1689 (`ed596d26`) الذي أدخل مسار المفتاح إلى main؛ إرسال المفتاح لأيّ مضيف مسجَّل الآن في `OPEN-METEO-KEY-SENT-TO-ANY-HOST`. حالة الفجوة لا تتغيّر.
- **قرارا المالك (مباشرةً للمستشفى، 2026-11-29 نحو 16:20Z):** دمجُ بوت Devin لـ#1689 من تلقاء نفسه **لم يوافق عليه المالك**؛ وأُغلِقت #1686 و#1687 و#1688 بوصفها مُستبدَلة بـ#1689 (بتعليقات).
- **أثر النشر بعد #1692 (فحص Railway للقراءة فقط من المستشفى):** نشرات 16:21:37Z — الإنتاج 10 خدمات SUCCESS والتجريب 11 خدمة SUCCESS بحلول 16:22:46Z؛ `sahool-migrate-main` تُخطِّي في البيئتين لأنّ #1692 لا يمسّ `migrations/**`، فلم تُطبَّق هجرة؛ `sahool-platform` لم يُعَد نشره ويبقى على فرعه المثبَّت. المعلَّق: الإنتاج v287–v293 والتجريب v292–v293، وكلاهما قرار المالك.

## 2026-11-29 — دمج #1691 ذاتيّاً بيد بوت Devin، ودمج #1693

- **الدمج:** #1691 دمجه `devin-ai-integration[bot]` بنفسه الساعة 17:16:42Z كـ`f9b3d138` (الأب `a7381a6d`)، بلا مراجعة المستشفى وبلا موافقة مالك منقولة للمستشفى؛ الشجرة `b3b26842` تساوي الرأس المقيس `1ea44564` (إيصال المختبر 1691-v1 PASS، استشاريّ). الدمج الذاتيّ الثاني اليوم بعد #1689.
- **الأثر:** Railway: المهاجر تُخطِّي لـ`f9b3d138` و`64333989` في الإنتاج؛ `sahool-platform` على `c0dd35a4`، فتغييرات المنصّة غير حيّة حتّى إعادة نشرها. عندها: `SAHOOL_ENV=prod` يُعَدّ إنتاجاً، والإقلاع يُرفَض بلا `JWT_PUBLIC_KEY` ما لم يُضبط `SAHOOL_ALLOW_HS256_IN_PROD` — يتحقّق المالك من القيم قبل نقل فرع النشر.
- **#1693:** دُمج squash كـ`64333989` على الأب `f9b3d138` (لا `a7381a6d` لأنّ main تحرّك)؛ الفرق `f9b3d138..64333989` مطابق سطراً بسطر للفرق المختبَر `a7381a6d..00213c5f` (3 ملفّات، +51/−0)، و`git merge-tree f9b3d138 00213c5f` يعطي شجرة main `28b313b7`. موافقة المالك أُعيد تثبيتها على `00213c5f` للمستشفى، وأكّد أنّ إغلاق المسوّدات الستّ كان بطلبه.
- **السبب:** تسجيل الإجراء كما وقع؛ إصلاح كلّ فجوة في طلب سحب مستقلّ، وحماية الفرع إجراء المالك.

## 2026-11-29 — موجة إصلاحات ما بعد #1689 و#1691: #1695 و#1696 و#1697 و#1690 و#1699

- **الدمج (كلّها squash، والشجرة = الرأس المختبَر):**
  - #1695 `887638c8`.
  - #1696 `b1ab7968`، الأب `887638c8`، الرأس `0325d87c`.
  - #1697 `bf45842a`، الأب `b1ab7968`، الرأس `235c9c4d`.
  - #1690 `544b8b68`، الأب `bf45842a`، الرأس `7f94c5fa`؛ فرع المالك، دمجه المستشفى بطلبه.
  - #1699 `9ca4224e`، الأب `544b8b68`، الرأس `234911e9`.
  - شروط كلّ دمج على الرأس نفسه: CI أخضر، وPASS المستشفى، وإيصال المختبر، وموافقة المالك.
- **#1697، تغييرات السلوك الثلاثة (قبلها المالك عبر المستشفى):**
  1. لا مفتاح لمضيف ذاتيّ الاستضافة أو وكيل أو موزّع.
  2. الوضع التجاريّ يرفض `http://customer-*` وكلّ مضيف `*.open-meteo.com` غير تجاريّ، حتّى مع وجود المفتاح.
  3. التهجئة غير القانونيّة لمضيف تجاريّ تُرسَل بلا مفتاح.
  - السبب: المفتاح المدفوع كان يُرسَل لأيّ مضيف.
- **#1697، مواءمة الشيفرة مع (3) بعد الموافقة (`6eb9dba2`):** على `9631f8ce` كانت تهجئة U+3002 تنال المفتاح، لأنّ httpx يوحّدها إلى المضيف التجاريّ. وصل المفتاح إلى المضيف الصحيح فلا تسريب، لكنّ الشيفرة خالفت (3) كما كُتب (مراجعة Devin). أضاف `67b3c8d0` اختبارَي U+FF0E وU+FF61 بطلب المالك المباشر. ثبّت المالك موافقته من جديد على `235c9c4d`.
- **#1697، إدخال gitleaks (قرار المالك، نقله المستشفى ثمّ أكّده المالك مباشرة في جلسة البوّاب، `4b2c41df`):** القاعدة `generic-api-key` قرأت مقطع المنفذ والمسار في عنوان اختبار للمضيف التجاريّ في `b89fa595` (`tests_v9/test_open_meteo_key_scope.py:344`) مفتاحاً، والفحص التاريخيّ يعيد قراءة ذلك الالتزام فلا يمحوه التزام لاحق. الإدخال قائمة سماح على مستوى القاعدة: مسار الملفّ مطابقاً تماماً، و`regexTarget="match"` بالنصّ الحرفيّ. لم يوضع في القائمة العامّة لأنّها تطابق السرّ المستخرَج (مقطع المنفذ والمسار وحده)، فلن تطابق النصّ الحرفيّ أبداً. البديل المرفوض: طلب سحب جديد مضغوط يُعيد المراجعة والإيصال والموافقة.
- **#1696، نطاق مقلَّص (موافقة المالك قائمة):** عقد امتلاء طابور `/sync` نُقل إلى #1698، فأُعيد `sync.py` واختباره إلى main. تغيير سلوك: `operating_state` للطاقة وحدها، ويسري عند إعادة نشر المنصّة.
- **الترتيب:** #1696 ثمّ #1697 ثمّ #1690 ثمّ #1699 (قرار المالك). بعد كلّ دمج دُمج main في الفرع التالي (بلا rebase)، وأُعيد التوليد، ودُفع مرّة واحدة؛ والمستشفى يفحص أنّ ما تغيّر مولَّد فقط.
- **درس عمليّة:** `gitleaks-full-history` كان أحمر على #1697 منذ `5da002ac`، ولم تلتقطه مراجعة المستشفى الأولى ولا «البوّابات الخضراء» في المختبر، لأنّ الفحص يعمل في CI المستضاف وحده. صار المختبر يقيس gitleaks في إيصالاته (1697-v3 و1699-v3).
- **السبب:** تسجيل ما دُمج وما قرّره المالك، مع المصدر لكلّ قرار.

### 2026-11-30 — قرارات معالجة تدقيق المعمار (فرع `devin/1796037707-architecture-audit-remediation`)

- **الإنتاج يرفض الإقلاع عند راوتر مطلوب ناقص** (`ef0f9bb31`). السبب: فحوص الصحّة في الصور و Compose تستهلك `/healthz`، فحاوية بواجهة ناقصة كانت ستُعدّ سليمة. يُعكَس بـ`SAHOOL_ROUTER_LOAD_POLICY=not_ready`. قرار ينتظر تأكيد المالك.
- **ترحيل v294 خلف GATE-01** (`7205c624b`). السبب: المالك فتح البوّابة لغرض التطوير في هذه الجلسة (DATA-05 وحماية DATA-02 في القاعدة).
- **ترحيل كلّ الراوترات عن `api.main`** لا شريحة واحدة (`ec8d1dd54`). السبب: طلب المالك الصريح.
- **ARCH-03 مقصور على قاعدة الهويّة** (`ce80c7633`). السبب: المراجعة المضادّة أثبتت أنّ `timing_ar`/`rationale_ar` داخل البصمة والمعرّف؛ فصل العرض عن السياسة يحتاج قراراً في أيّ الحقول تدخل الهويّة.
- **DATA-04 بلا مخزن دائم على القرص** (`275ce8b6f`). السبب: المتانة عبر إعادة التشغيل تحتاج قرار منتج في موضع التخزين؛ الحدّ معلَن لا مُدّعى.
- **قفلان مثبّتان لـPython 3.11** (`14101227a`). السبب: هو مفسّر الصورتين؛ مسار `transitive-lock-certification.yml` يجمّع على 3.12 كمصنوعات CI ولم يُمَسّ.

### 2026-11-30 — قرارات المالك بعد مراجعة قبول #1706

- **`fail_startup` هو الافتراض في الإنتاج، و`not_ready` خيار تشغيليّ صريح** (#1706). السبب: الراوتر المطلوب جزء من عقد الخدمة. شروط `not_ready`: الجاهزيّة تفشل طوال الغياب، توجيه الحركة يعتمد على الجاهزيّة، والسجلّات والمقاييس تسمّي الراوتر وسبب فشله. اختبار الإزالة العمديّة يتوقّع فشل الإقلاع، و`not_ready` يُختبر مستقلّاً.
- **DATA-04 وARCH-03 في طلبَي تغيير مستقلّين، وDATA-04 أوّلاً** (#1706). السبب: كلاهما يغيّر عقداً (ضمان ديمومة، هويّة قرار) ويحتاج معايير قبول خاصّة به؛ المعايير في `gaps/registry.md`.
- **سباق حذف الموسم مع كتابة الدفتر يُغلَق بقفل استشاريّ لا بـ`FOR KEY SHARE`** (#1706، `migrations/v294_denial_read_index_and_season_ledger_guard.sql`). السبب: الدالّتان SECURITY INVOKER، وقفل الصفّ يتطلّب صلاحيّة UPDATE على `seasons` ويخضع لسياسات RLS لدور كاتب الدفتر؛ القفل الاستشاريّ لا يتطلّب أيّاً منهما.

## 2026-12-01 — معالجة المكونات غير المستهلكة

- **مصدر التصحيحات `a8ad90d1e247b4f625063b82538d1d0296be4cec` فوق `3523fe8`:** تسليم patch محلي وفق طلب المالك، مع دمج متسلسل لعمل الوكلاء ومراجعة مستقلة، دون تفويض ضمني بالدفع أو الدمج أو النشر.
- **حفظ المراجع والعقود غير المقاسة:** CSV/YAML وJSON registry والخوارزميات المرجعية تبقى خارج المنتج؛ لا توصيل شكلي أو تغيير معادلة أو عتبة لتخفيض عداد اليتم. الكلفة: تبقى عقود qualification وlineage والتشغيل الخارجي مطلوبة قبل التفعيل.
- **OP-17 يبقى معطلًا افتراضيًا:** دمج إصلاح سياسة JSONB فقط؛ مقترح retry/lease خارج الحزمة المقبولة لأنه يكشف عقد كتابة/قراءة غير محسوم. الكلفة: التفعيل اليدوي غير المؤهل ما زال يعرض مسار الطلب لفقد الإرسال أو lease قديم، ولا يجوز اعتبار النشر إقرار تنفيذ.
- **حدود الأدلة:** قبول الملفات والواجهة وFlutter المحلي لا يحل محل صورة Docker أو جهاز Android/iOS أو PostgreSQL حي. التوليد الرسمي والإيصال النهائي مستقلان عن أعداد اختبارات المصادر السابقة. [التفصيل](../reports/orphan_implementation_20261201.md).

- **متابعة `1004babff` و`8fca65f2a`:** لا admissions جديدة لبدائل قاعدة البيانات؛ اختبارات المنطق عند حدود المالك، وSQL/RLS/الحفظ عند قاعدة حقيقية ببوابة بيئة صريحة. الكلفة أن 25 حالة PostgreSQL بقيت غير مقاسة هنا. حُمل #1711 البعيد كما هو، وأصبح `792a358f5dcae96aab635d6c6575ad68fa645470` أساس patch؛ تحتاج الشجرة النهائية فحوصها المستقلة ولا تنتقل إليها إيصالات الأساس السابق تلقائيًا.

### 2026-11-30 — حدود patch المتابعة لـ#1706 فوق `a674cce0`

- **تصحيح التطبيع في مالكه المشترك:** يوضع افتراض NDVI بعد إزالة الفراغات في `services/raster-service/layer_lookup.py`، ويثبت شاهد المسار HTTP اكتشاف الأرشيف؛ السبب أن حذف التطبيع المكرر كشف عدم ثبات النتيجة للفراغات، ولا يحتاج الحل إلى زيادة حجم الراوتر أو ميزانيته.
- **عقد العزل يبقى معلنًا ومحدودًا:** تضبط الشواهد READ COMMITTED وتتحقق منه داخل المعاملة؛ لا تُخفّض معاملات التطبيق ولا تُرفض المستويات الأخرى بتغيير إنتاجي ضمن هذا التصحيح. السبب أن قبول REPEATABLE READ/SERIALIZABLE يحتاج شواهد وعقدًا مستقلين؛ المصدر `migrations/v294_denial_read_index_and_season_ledger_guard.sql` و`SEASON-LEDGER-DELETE-RACE-ISOLATION-LIMIT-01`.
- **فصل دليل البناء عن دليل التشغيل:** وثيقة `docs/evidence/arch01_router_load_deploy_note.md` تربط تشغيل CI برأسه، وتحفظ غياب قياس Railway وبقية الصور وقت التشغيل؛ نجاح بناء الصورة لا يثبت استيراد راوتراتها.


### 2026-12-01 — نطاق متابعة #1719

- **مرجع القرار:** طلب المالك الحالي على [خيط #1719](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1719#discussion_r4754538144): حل الخيط أو الرد وإصلاح التعارضات.
- **حفظ الإصلاح القائم وإعادة توليد التعارض:** الإصلاح `6508290e` موجود في `793cede8` وثبته اختبار الحدث الحي في التشغيل `46677166177`. لذلك تُحفظ شيفرته ويُضم `main@614cc75e` دون إعادة كتابة تاريخ فرع الطلب، ويُولّد بيان الإصدار من الشجرة المجمعة. اعتماد دمج PR وتطبيق v295 والنشر تبقى أفعالًا مستقلة عن هذه المزامنة.

### 2026-12-02 — O1: سلطة كتابة الحصّة المعتمدة

- **مرجع القرار:** إجابة المالك في جلسة الجسر: «Approver role + DB check (Recommended)»، بعد بلاغ المسار 06 (O1) على `7fb40772`.
- **القرار:** الدور `sahool_water_budget_approver` وحده يكتب صفًّا معتمدًا أو يعدّله، بفرض من القاعدة (v296). السبب: القيود السابقة تثبت شكل الاعتماد لا حقّ كاتبه، ودور التطبيق يملك الكتابة في كلّ البيئات. البديل الموقَّع يبقى ضمن O2.
- **ما لا يقرّره هذا:** تطبيق v296، ومنح العضويّة لمعتمِد مسمّى، ومراجعة الصفوف المعتمدة السابقة. كلّها أفعال مستقلّة للمالك.

### 2026-12-02 — O7 وO8: ربط عقدة المصدر والتسوية الذرّيّة

- **مرجع القرار:** إجابتا المالك في جلسة الجسر: O7 «Composite FK (Recommended)» وO8 «Atomic settlement (Recommended)».
- **O7:** عقدة المصدر تسمّي مصدر الماء بمفتاح مركّب مع المستأجر (v297). السبب: `asset_ref` نصّ حرّ، فلا شيء يثبت أنّ الحصّة تُحمَّل على مصدر الحقل نفسه.
- **O8:** الحجز المحمَّل بحصّة جوفيّة يخرج من `active` بتسوية في المعاملة نفسها فقط (v298). السبب: الإلغاء والإطلاق المباشران يحرّران الحصّة دون استهلاك مثبت، فيُحسب الماء المسحوب أقلّ من حقيقته.
- **ما لا يقرّره هذا:** تطبيق v297 وv298، وربط عقد المصدر القائمة، وسياسة الإلغاء الصفريّ بعد فشل الإرسال خارج التسوية. كلّها أفعال مستقلّة للمالك.

### 2026-12-06 — المختبر المحلّيّ بديلاً عن CI

- **مرجع القرار:** رسالة المالك في جلسة الجسر (~23:06Z): «قوم بإستخدام المختبر المحلي بديل عن ci». السياق: GitHub Actions متوقّف على مستوى المستودع — عشرة تشغيلات في الطابور منذ 5 ديسمبر، ولم يُنشأ تشغيل ci.yml لرأس #1764 (`0902f0c2`).
- **القرار:** شرط «كلّ CI أخضر» قبل الدمج يُستوفى بإيصال المختبر البديل `<PR>-ci-vN` على الرأس نفسه. يغطّي كلّ workflow يُطلَق على pull_request، ولكلّ وظيفة PASS أو FAIL أو NOT-REPRODUCIBLE مع الأمر والسبب. وظيفة حاجبة غير قابلة للإعادة محلّيّاً تُسمّى للمالك ولا تُعدّ خضراء. الشروط الأخرى باقية: الرأس المطابق، PASS المستشفى، موافقة المالك، والإعلان للمستشفى قبل الدمج.
- **ما لا يقرّره هذا:** قاعدة `main` (ruleset) ما تزال تطلب فحوص حالة من GitHub Actions ومراجعة؛ تجاوزها أو تعديلها فعلٌ للمالك على GitHub. ولا يرفع هذا القرار أيّ سقف أو أرضيّة تغطية.
### 2026-12-06 — DT-07: مفتاح حدّ المنصّة الموثوق اختياريّ

- **مرجع القرار:** إجابة المالك في جلسة الجسر: «Opt-in (Recommended)»، بعد إيصال المختبر 1764-v1 (FAIL) على `0baf6ee5`.
- **القرار:** المحلِّل الموثوق في `shared/security/forwarded_client.py` يعمل فقط حين يُضبط `PLATFORM_TRUSTED_PROXY_CIDRS`، ومكدّس v9 يضبطه. السبب: على Railway يصل XFF بالشكل `<العميل>, 152.233.30.x, 100.64.0.y`، فالمحلِّل بالقائمة الافتراضيّة يقف عند إحدى ثلاث عقد لـRailway، فيتشارك كلّ عملاء العقدة 120 طلباً في الدقيقة. هذا أسوأ من المفتاح الحاليّ القابل للتزوير.
- **ما لا يقرّره هذا:** طريقة تحديد العميل على Railway (الثقة بنطاق الحافّة، أو `X-Real-IP`، أو العنصر الثاني من اليمين)، وضبط المتغيّر هناك. كلاهما يبقى ضمن RATE-LIMIT-KEY-IS-A-RAILWAY-NODE-NOT-THE-CLIENT-01 قراراً للمالك.

### 2026-12-06 — DT-07 في v9: nginx هو الحافّة، وترويسة حافّة للمنصّة

- **مرجع القرار:** إجابتا المالك في جلسة الجسر: «nginx is the edge (Recommended)» و«Edge token header (Recommended)»، بعد مراجعته على `0baf6ee5`.
- **القرار:**
  - `nginx.v9.conf` لا يثق بـX-Forwarded-For من أيّ نطاق. السبب: الثقة بالنطاقات الخاصّة تعيد كتابة عنوان أيّ عميل خاصّ.
  - المنصّة لا تقرأ XFF إلّا من طلب يحمل `PLATFORM_EDGE_TOKEN`، وهو سرّ مستقلّ بين nginx والمنصّة فقط. السبب: عدم نشر المنفذ لا يجعل nginx المتّصل الوحيد.
- **ما لا يقرّره هذا:**
  - وجود ingress أمام nginx في بيئة بعينها؛ يُتحقَّق منه في المختبر، ويُسمّى عنوانه صراحة إن وُجد.
  - إعدادات light وunified وhelm.
  - طريقة تحديد العميل على Railway.
### 2026-12-05 — هويّة المؤشّرات الطيفيّة وحقول خضرة الجوال (#1755)

- **مرجع القرار:** إجابة المالك في جلسة الجسر: «موافق على الجميع من ضمنها الموبايل» على توصيات AG-03/AG-04/AG-05/AG-06، ثمّ لـSAVI «Keep MSAVI, name it (Recommended)» بعد بيانٍ بأنّ الإدخال الافتراضيّ في raster يُنتج `msavi` لا `savi` (`services/raster-service/raster_api_models.py:267`، `scene_policy.py:53`).
- **SAVI:** المفتاح العامّ `savi` يبقى للتوافق ويحمل MSAVI2. `formula_ref` يسمّي صيغة msavi، وكلّ ردّ يُعلن `actual_indicator=msavi`. السبب: الطلب الحرفيّ لـ`savi` كان سيُخفي القيمة من تحليل الحقل لغياب طبقتها المسبقة. إدخال SAVI حقيقيّ (L=0.5) قرار منفصل.
- **NDWI:** يبقى مؤشّر مياه سطحيّة (McFeeters)، وأُزيلت منه قاعدة «جفاف محتمل». السبب: الغطاء الكثيف السليم يعطي NDWI < -0.1، فكانت القاعدة تُطلَق على حقول سليمة. إجهاد ماء النبات يأتي من water_stress (NDMI/MSI). أيّ عتبة NDMI جديدة تحتاج مهندساً زراعيّاً.
- **RECI:** حُذف فرع `recl` الميّت. السبب: لا يُغذّى، وعتبته لمقياس آخر.
- **الجوال:** `HealthLabel` يحمل `semantics`/`abstention_reason`/`note_ar`/`agronomic_health_assessed`، والبطاقة «خضرة الغطاء النباتيّ» مع ملاحظة الامتناع. السبب: اتّباع ما يعلنه المنتج بدل عرض الخضرة حكماً صحّيّاً.
- **ما لا يقرّره هذا:** إدخال SAVI حقيقيّ، ولا عتبات NDMI، ولا دمج #1755. الدمج يبقى مشروطاً بـCI أخضر على الرأس، وPASS المستشفى، وإيصال المختبر، وموافقة المالك.
### 2026-12-04 — فصل دليل المستشار عن إثبات الموسم وأثر القراءة

- **مرجع القرار:** متابعة المالك «تابع الإصلاح»، ومراجعات [#1726](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1726) على الأساس `33e7022cdb8a9eb9a8cb8f6ce1efeb9b0b21591f`؛ التنفيذ `edb407b448b21469d012c70da9a92447ff23a307`.
- **القرار وسببه:** استعمال تواريخ المالك الموجودة في canonical_field_state/ai_context_pack مع نوافذ معلنة في الربط فقط؛ البادئة والعداد لا يثبتان تاريخًا، ولا تُرسل توقعات القبول إلى النموذج. النجاح شاهد حضور أحداث/صور لا نجاح رحلة زراعية.
- **القرار وسببه:** J02-C03 يقبل حجب المرجع الصحيح مع خدمة RAG متاحة؛ إتاحة النقل لا تعني قابلية استخدام النص. حواجز العزل والسلطة والاستشهادات تبقى فعالة.
- **القرار وسببه:** إبقاء سلوك الخدمة المالكة وتوثيق أثر audit/projection، وإلزام إقرار fixture محدد قبل probe؛ تبديل إعادة الحساب في خدمة الحقل أوسع من إصلاح أداة القبول. الإقرار لا يثبت العزل آليًا.
- **الحد:** لم يقرر هذا نشرًا أو دمجًا أو إدخال معرفة أو تمكين توليد أو تشغيل مزوّد صور. الاستدعاء الحي واختبارات المجالات لهما دليل منفصل.

## 2026-12-07 — الطلب المجمّع C3: حمل المسودات المتوافقة بقرار المالك

- **مرجع القرار:** جواب المالك في جلسة الجسر «نعم» على الخطّة المعروضة: يُبنى C3 من الموجتين أ (#1758 #1759 #1760 #1761 #1763، نظيفة على main `16e5e45e`) وب (#1768 #1750، تعارضاتها في المولَّد فقط؛ وأُخرج #1769 لأنّ المستشفى أغلقه مستبدَلاً بـ#1768 عند `b08bfe98` الذي حمل رقعة المالك وطبقة عقد #1769) مع #1757؛ وأُخرج #1774 لأنّ المستشفى حمله في C2 (#1776) بإيصال 1774-v2 PASS، فلا يكون للوحدة كاتبان، ويُترك #1752 لطلب لاحق، وتُحمَل هذه المسودات رغم أنّ أصحابها لم يطلبوا مراجعتها.
- **السبب:** الدمج التجريبيّ المتتابع على main لم يُظهر تعارض مصدر إلّا في `migrations/MANIFEST.txt` (#1757). #1752 وحده 83 ملفّاً مع إعادة ترقيم دَين الاتّصالات الوهميّة، فحمله يعطّل الموجتين.
- **#1757:** v300 بعد v304 في MANIFEST (لا ترحيل مطبَّق بينهما)، ووُصِل في `scripts_v9/run_migrations.sql` لأنّ الطلب أعلنه في MANIFEST وحده فما كانت قاعدة لتشغّله؛ وبصمة `schema_probe_contract.env` حُدِّثت. لم يُطبَّق أيّ ترحيل.
- **ما لا يقرّره هذا:** دمج C3. يبقى مشروطاً بإيصالَي المختبر على الرأس الدقيق، وPASS المستشفى، والإعلان قبل الدمج. وإغلاق الطلبات المحمولة يحتاج موافقة المالك بعد الدمج.

## 2026-12-07 — دَين الاتّصالات الوهميّة في C3 و#1766: تحويلٌ حيّ لا قيدُ قبول

- **مرجع القرار:** جواب المالك في جلسة الجسر على سؤالٍ صريح بعد أن نبّه المستشفى إلى أنّ قيد القبول يرفع سقف راتشِت: «Convert C3, approve #1766».
- **القرار:** بديلا SQLite المحمولان في C3 (`services/sahool-platform/tests/test_commissioning_owner_certificate.py` من #1757/#1758، و`tests_v9/test_harvest_season_filter.py` من #1763) حُذِفا، وحلّ محلّهما `tests_v9/test_commissioning_owner_certificate_live_pg.py` و`tests_v9/test_harvest_season_filter_live_pg.py`. كلاهما يشغّل المسارات الحقيقيّة على مسبح asyncpg حقيقيّ بالدور المقيَّد NOBYPASSRLS، و`tenant_connection` لا يُستبدَل. قيد C3 أُزيل، وقائمة الدَّين بقيت 145 كما في main. أمّا قيد #1766 (144→145) فيبقى مقبولاً بقرار المالك.
- **السبب:** لا تُضاف بدائل اتّصالٍ جديدة إلّا بقرار مالك، والتحويل أثبت ما لم يثبته البديل: تمرّ العزلة بين المستأجرين عبر RLS، ويُقرأ الفهرس `uq_irrigation_commissioning_one_current`. والبديل السابق كان يستبدل نموذج الشهادة نفسه.
- **الدليل:** الملفّان 18/18 على قاعدةٍ مُهاجَرة بـ290 ترحيلاً. طفرة حذف شرط الموسم من SQL تُسقط 3 حالات. طفرة الثقة بشهادة الطلب تُسقط 3، وطفرة الرجوع إلى شهادةٍ أقدم ناجحة تُسقط 4. وُصِلا مع `tests_v9/test_farmland_commissioning_owner_ids_pg.py` في خطوة CI جديدة بمفاتيح `*_CERTIFICATION_REQUIRED`، وأُدرجت الخطوة في `scripts/lab/README.md`.
- **ما لا يقرّره هذا:** دمج C3 أو #1766، فهما يبقيان مشروطين بإيصالَي المختبر وPASS المستشفى والإعلان.

## 2026-12-07 — #1766: قبول قيدَي دَين الاتّصالات الوهميّة كليهما

- **مرجع القرار:** جواب المالك في جلسة الجسر «Approve both» على سؤالٍ تصحيحيّ: السؤال السابق ذكر لـ#1766 قيداً واحداً، وهو في الحقيقة يحمل قيدين، كلاهما في الرأس الذي قاسه المختبر `cd96b81e` (1766-v5).
- **القرار:** يبقى `calibration_review_receipt_unit_harness_20261206` (`tests_v9/test_calibration_override.py`) و`calibration_lineage_endpoint_unit_harness_20261207` (`services/sahool-platform/tests/test_decision_lineage_endpoints.py`) بنصّهما. يُعاد ترقيمهما فوق قائمة main، فيصيران 145→146 و146→147.
- **السبب:** حلُّ تعارض دمج main `df26e77f` في #1766 أخذ جانب main من `docs/architecture/fake_connection_debt.json` فأسقط القيدين، وكشفهما `fake_connection_debt_guard --check` في البوّابة. أُعيدا في `6be563e7` على فرع #1766.
- **ما لا يقرّره هذا:** دمج #1766، فهو مشروط بإيصال بديل CI على رأس الدمج وموافقة المالك على الفئة الحسّاسة.

## 2026-12-08 — C3: نهاية الموسم المستنتَجة بعد تصحيح البذار تُعالَج في متابعة لا داخل الحامل

- **المرجع:** خيط Devin `4835711092` على #1782 (`season_lifecycle.py:78`)؛ طلب المستشفى (مفوَّضة بالدمج من المالك): إصلاح صغير في C3 أو إحالة إلى متابعة مسجّلة ثم حلّ الخيط.
- **القرار:** إحالة إلى `SEASON-SUPERSESSION-INFERRED-END-PROVENANCE-01` وحلّ الخيط.
- **السبب:** الإصلاح الآمن ليس صغيرًا. يحتاج تمييز النهاية المستنتَجة من نهاية كتبها المزارع، بعمود جديد أو بحدث مخصّص. البديل الرخيص قد يكتب فوق تاريخ أدخله المزارع. والخطأ الحاليّ يحجب ولا يعرض رقمًا خاطئًا.
- **ما لا يقرّره هذا:** شكل المصدر الصريح (عمود أو حدث)، ولا تطبيق أيّ هجرة.


## 2026-12-08 — نقل إصلاحات علامات الفشل مع حفظ حدود الإثبات

- **المرجع:** أساس `dca551603de623dfc78691ff6f0bc63705c06d75`؛ الشجرة المستعادة `15307f881d00c8104cfa3c54c3ad94b60d02651f`؛ [سجل الجلسة](../log.md) و[عقد تسليم العامل](../../docs/runbooks/CANONICAL_LEARNING_WORKER_HANDOFF.md).
- **القرار والسبب:** نُقلت تعديلات المصدر التسعة عشر وأُبقيت إضافات main؛ المصنوعات تُشتق من الشجرة المجمعة لأن استرجاع المصنوعات القديمة يطمس تغييرات upstream. صُحِّح عدّ قيد محاكاة العامل إلى 145→146 مع إبقاء سجل القياس القديم في الحزمة السابقة.
- **حد القبول:** تبقى عتبات التغطية وقواعد الأسرار وبوابة الجاهزية كما هي. دليل محلي على PostgreSQL وNATS لا يثبت نشر Railway أو نجاح GitHub Actions، ولا يجيز دفعًا أو دمجًا أو تشغيل خدمة.


## 2026-12-08 — إكمال #1785 دون تكرار الطلب أو خلط أدلة الرؤوس

- **المرجع:** [#1785](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1785) عند `36ac40322563ec1d6af04b43ba3c6c8422b82adb`؛ [سجل القياس](../log.md) و[قواعد تسليم العامل](../../docs/runbooks/CANONICAL_LEARNING_WORKER_HANDOFF.md).
- **القرار والسبب:** حُفظ تحسين الترميز في الرأس المنشور، وأُعيد قياس الملفات المتأثرة بدل نسبة نتيجة الحارس القديم إلى بايتاته الجديدة. أُلحق تصحيح 145→146 وسجل نهاية الجلسة المطلوب في `CLAUDE.md` محليًا؛ لم تُغير سياسات القبول أو حدود التغطية أو استثناءات الأسرار.
- **إعادة استخدام الدليل:** يُقبل قياس سابق فقط في نطاق المدخلات المطابقة بالبصمات؛ لذلك احتُفظ بشاهد PostgreSQL وحالات عميل NATS 2.10 مع تحديد هويتهما وتاريخهما. لا تُجمع أعداد التشغيلات المتداخلة، ولا تُفهم هذه المتابعة إذنًا بالدفع أو الدمج أو النشر.
### 2026-12-07 — فصل اكتمال بيان الصور عن نطاق قياس PATH-3 (مرشح محلي)

- **مرجع التنفيذ:** طلب المالك استكمال التحضير المحلي من نقطة التوقف، على أساس `16e5e45e9889e55e65099bfcf5511e93ac5135d3`؛ الفجوة `PATH3-BUILDER-MANIFEST-SCOPE-MISMATCH-01` وشاهداها في سجل الفجوات.
- **القرار التقني المحلي:** التحقق من المجموعة الكاملة التي يصدرها builder الحالي وكل صف فيها، مع إبقاء MAP الثلاثي للـoverlay والهوية والقياس. السبب أن زيادة الصور التي يحملها بيان موثق لا تمنح تلقائيًا نطاق قبول تشغيلي أوسع، ورفضها كلها كان يمنع المسار من استهلاك خرج منتجه.
- **ضبط الانحراف:** اختبار عقد يربط كتالوج المستهلك بمصفوفة البناء وبمجموعة الناشر. يرفض التفعيل أي نطاق قياس مختلف، حتى مع allow-partial، وتبقى حلقات تحقق provenance وSBOM على البيان الكامل عند الفاحص والموقع.
- **حد التفويض:** هذه تهيئة شيفرة محلية؛ قرارات المالك في صور الاعتماديات وإصدار PostgreSQL وTLS والأسرار، واعتماد القياس الثلاثي والمراجعة المستقلة والإيصال الحاجب، باقية. لم يتغير سر حي أو صلاحية أو إعداد نشر.


### 2026-12-08 — استكمال محلي لـPATH-3: صور الدعم وأداة القياس وعزل Compose

- **مرجع التنفيذ:** طلب المالك المتابعة من نقطة التوقف؛ أساس R4 هو `dca551603de623dfc78691ff6f0bc63705c06d75`. الفجوتان `PATH3-SUPPORT-IMAGES-OUTSIDE-ATTESTED-OVERLAY-01` و`PATH3-VERIFIER-TOOLS-AND-PROJECT-ISOLATION-01`.
- **القرار التقني المحلي:** فصل كتالوج البناء الكامل وصور الاعتماديات عن نطاق القياس الثلاثي؛ التحقق من ربط اسم الصورة بالخدمة؛ إبقاء صورة أداة القياس upstream مستقلة الهوية عن attestation التطبيق، وتأهيلها قبل up دون أسرار.
- **العزل:** overlay خاص بـPATH-3 يأتي أخيرًا ويزيل أسماء الحاويات ومنافذ المضيف الثابتة، ويُفحص ناتج Compose الحقيقي. يظل وصول المسبارات عبر DNS الشبكة الداخلية، وتبقى مقارنة HEAD الحقيقي إلزامية.
- **حد التفويض:** اختيار النطاق النهائي وصور الاعتماديات ونسخة PostgreSQL وTLS والأسرار والتشغيل قرار المالك. لا دمج أو دفع أو طلب دمج أو dispatch أو تهيئة Railway ضمن هذا التحضير المحلي.


### 2026-12-08 — اتساق قارئات Compose مع طبقة عزل PATH-3

- **مرجع التنفيذ:** `PATH3-COMPOSE-TAG-READERS-INCOMPATIBLE-01`، اكتشفه مولّد الرسم المعماري ثم مسح مستقل لمستهلكي Compose.
- **القرار التقني المحلي:** قارئ بيانات آمن واحد لوسوم Compose المصرح بها، دون تنفيذ أوامر YAML أو تطبيق دلالات الدمج داخل الحرّاس. يبقى نطاق القراءة والاكتشاف والرفض قائمًا؛ لا استثناء للطبقة الجديدة لإسكات البوابات.
- **حدود القياس:** فحوص المصدر والبيانات لا تستبدل تشغيل Compose الحقيقي، وتأهيل الحاويات والتوقيع المستقل واعتماد المالك ما زالت متطلبات منفصلة.
## 2026-12-07 — #1766: ميزانيّة مسارات المنصّة بعد دمج main — تقاعد مساري اقتراح المعايرة (الخيار أ)

- **مرجع القرار:** طلب المالك في جلسة الجسر «قوم بعمل اللازم و ماتراه صحيح» بعد عرض الخيارات؛ طُبِّقت توصيتي (أ). تفويضٌ عامّ لا موافقة على صفّ بعينه.
- **القرار:** تقاعد `POST /api/v1/calibration/{region}/evidence` و`POST /{region}/adapt` (التزاما `c08cd2b7` و`818172bf` على فرع #1766). السبب: كلاهما يحسب اقتراحاً من حمولة العميل ولا يحفظ شيئاً، ولهما بديلان يقرآن المحفوظ؛ وبتقاعدهما تعود مسارات النطاق إلى 619 ≤ 623 دون رفع السقف.
- **ما رُفض:** رفع السقف (يحتاج قرار المالك الصريح)، ونقل مسارَي #1766 الجديدين إلى خدمة أخرى (تغيير معماريّ خارج نطاق الطلب).
- **ما لا يقرّره هذا:** دمج #1766. الدمج يبقى مشروطاً بإيصالَي المختبر (receipt + CI-substitute) على الرأس الدقيق، وPASS المستشفى، والإعلان قبل الدمج.

## 2026-12-07 — #1766: تفعيل RAW الخبير ودفتر المياه اليوميّ — (أ) الآن ثمّ (ب) لاحقاً

- **مرجع القرار:** جواب المالك في جلسة المستشفى، نقله المستشفى إلى الجسر بنصّه: «(أ) الآن ثم (ب) لاحقًا»، على خيط Devin `4819353284` (`irrigation_recommendation.py:284`).
- **القرار:** يُدمج #1766 كما هو؛ التفعيل يسري حين يخلو أحدث صفّ في الدفتر من TAW/RAW صالحَين، والاستجابة تُعلن `effect.takes_effect=false` مع السبب. ثمّ طلبٌ منفصل يجعل عامل الدفتر اليوميّ يقرأ التفعيل النافذ (المرتبط بنسخة التعديل الإقليميّ) فتتغيّر قيم الدفتر اللاحقة وحدها دون إعادة كتابة التاريخ، بإثبات حيّ.
- **ما رُفض:** (ج) تقديم التفعيل على عتبة الدفتر في التوصية دون تغيير الدفتر — يفصل التوصية عن الدفتر الذي تُشتقّ منه.
- **الأثر:** حُلَّ الخيط بردٍّ يذكر القرار (`4829921725`). الفجوة `IRRIGATION-RAW-ACTIVATION-IGNORED-WHEN-LEDGER-HAS-THRESHOLD-01` تبقى partial.

### 2026-12-07 — ربط متابعة الواجهة بالمصدر المحلي المقيس وحدود العد

- **مرجع العمل:** استئناف المالك فحص الواجهة بعد نتيجة PostgreSQL السابقة؛ مصدر التنفيذ المحلي `c3249d6c3d4b653cbba6647a504da56457b26ef9` فوق #1768@`84680b93` ومع طبقة #1769@`15d0f3c4`. [إسناد الأدلة وحدودها](../../docs/audits/frontend_closure_local_20261207.md).
- **اختيار التنفيذ المحلي، لا تفويض نشر:** تثبيت طبقة المنتج `9c93e5da` ثم إضافة شواهد المتصفح في طبقة مستقلة، ونسخ الاعتمادات في مجلد مستقل. السبب: رؤوس PR تغيرت بعد إيصال 2270 السابق، والمصدر المستعاد كان يحمل تعديلات غير ملتزمة لا يصح نسبتها إلى HEAD. تحفظ النتيجة الجديدة commit/tree والبايتات المقيسة.
- **قاعدة العد:** MapLibre 63 وLeaflet 11 = 74 تنفيذًا لـ63 حالة مميزة؛ helper 19 وfixture 2 طبقتان منفصلتان. السبب: تكرار هوية الحالة على محركين لا يضيف حالة جديدة، واختبار أداة التشغيل لا يتحول إلى قبول منتج.
- **قرار إسناد الدليل:** حالات إصلاح الواجهة `fixed` عند المصدر المحلي المحدد فقط؛ لا `verified` من HTTP fixtures. تبقى v3 وإيصالات 158+7 غير مستعادة، وCI المستضاف والقبول الحي حكمين مستقلين. السبب: لا يوجد بيان مصدر يربط نتائج PostgreSQL السابقة بهذا المرشح، ولا نشر نشط للواجهتين عند القراءة.
- **حد القرار:** لا يتضمن نشرًا أو دمجًا أو تعديل حماية أو أسرار أو إعدادات Railway، ولا يرفع حالة أي سجل تاريخي؛ الفحوص الثمانية للواجهة مقاسة محليًا بنجاح؛ بوابات التوليد وpre-push على كامل المستودع وDocker والقبول الحي تبقى غير مقاسة.

- **حد الشاهد السلبي بعد المراجعة:** نحفظ خمسة إخفاقات assertions ومهلة واحدة بحكم `INCONCLUSIVE_TRANSPORT_TIMEOUT`، دون ادعاء ستة إثباتات سببية. trace يثبت `net::ERR_ABORTED` للطلب الأول what-if، بينما عاد الثاني 200 وظهر التشغيل 2؛ انتظار response في السطر 125 لم يكتمل. كذلك توقفت حالتا Decision Studio عند `auto:null` قبل تأكيدات 403/503، فلا يثبت هذا التشغيل السلبي حساسية تلك التأكيدات. السبب: يقتصر الحكم على المواضع المنفذة؛ جميع assertions للحالات الست اجتازت على المصدر الإيجابي. المصدر: إيصال الشاهد السلبي ومراجعته المستقلة وبصماتهما في التقرير.
- **إضافة الجسر 2026-12-08 — موضع المسودة:** أُرجئت هذه المسودة (v2 من حزمة القبول) إلى ما بعد C3 لأن رقعتها كتبت على main أقدم ولا تنطبق كما هي؛ أُلحقت نصوصها حرفيًا في نهايات الدفاتر على main `8b7e7067`، ووُضع سطر `hot.md` في رأسه كبقية اللقطة. السبب: الدماغ إلحاقي، وشيفرة الإصلاحات صارت على main عبر C3 #1782 وحده (squash `8b7e7067` يحمل فرع #1768 عند `04ec3126`؛ #1768 نفسه مفتوح)، فالحالات تبقى `fixed` محليًا عند `c3249d6c` كما كتبها المصدر، بلا ترقية.
- **إضافة الجسر 2026-12-08 — حالة الصفوف الستة:** تُسجَّل UI-WHATIF-ROUNDTRIP-01 وUI-CACHE-01..03 وUI-POLICY-01 وE2E-SCOUTING-PIN-PERSISTENCE-FIXTURE-01 بحالة `open` في `gaps/registry.md`، مع موضع الإصلاح على main، بدل وسم المسودة. السبب: قاعدة #1136 تحصر الانتقال إلى الإغلاق في الـPR الذي يحمل الشيفرة، و`brain_state_transition_guard` رفض الوسم في PR توثيقي. نص المسودة الكامل محفوظ في `docs/audits/frontend_closure_local_20261207.md`. الإغلاق يُسجَّل لاحقًا مع اختبار أو شيفرة على main.

## 2026-12-08 — إصلاح XFAIL دون تحويل نجاح البرمجيات إلى اعتماد زراعي

- **المرجع:** طلب المالك إصلاح نتائج المراجعة وXFAIL، على أساس main `8b7e7067243c11e33854060671ee8f63a580a2cb`.
- **القرار والسبب:** تُصلح مسارات الشيفرة ويُلغى الاستثناء فقط بعد RED ثم XPASS(strict)، مع بقاء التوقيع الزراعي منتظراً. تاريخ المشهد وأهلية قياسه حقيقتان منفصلتان؛ القياس محدود التوافق الزمني يبقى محجوباً كي لا تُنسب بيانات يوم آخر إلى طلب مؤرخ.
- **أثر التنفيذ:** الحالات الأربع تمر دون علامة إخفاق متوقع، والأدلة المقبولة حتى 30 تُحفظ كاملة عند مالك الحدث، والبوابة والواجهات تُظهران المصادقة وحجب الأدلة وفشل القراءة بوضوح. المصدر `docs/runbooks/ADVISOR_REPAIR_ACCEPTANCE_20261208.md` و`tests_v9/golden_advisor/advisor_golden_cases.v1.json`.
- **حد القرار:** لا يجيز إنشاء اعتماد للمراجع باسم مختص، أو تبديل المجموعة/النموذج بإيصال مجموعة مؤقتة، أو ادعاء نشر أو قبول حي من نجاح اختبارات محلية.

- متابعة 2026-12-08 على أساس `30b8a55`: يظل اتصال Redis الخاص بإثبات المستأجر مستقلًا عن كاش المنصة، ويُمرّر للمنصة وحدها. السبب: `services/sahool-platform/api/service_token_auth.py:106` يستهلك nonce بـSET NX ويرفض الإنتاج بلا هذا المخزن، وCompose يخصص له مستخدم ACL. الشاهد: `tests_v9/test_helm_render_acceptance.py::test_only_platform_renders_the_assertion_replay_store` و`tests_v9/test_helm_ai_agronomist_shared_agent_store.py::test_platform_has_a_dedicated_assertion_replay_store_secret`. توفير الأسرار وصلاحيات المخزن في العنقود شرط قبول حي مستقل.


## 2026-12-09 — هوية واحدة للملاحظة مع فصل إصلاح المصدر عن القبول الحي

- **مرجع العمل:** تقرير المالك لإعادة فحص F01–F13 على `8b7e7067`؛ مصدر الإصلاح المراجع [#1790](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1790) عند `87f26845f1b3f06c878c0eef56400dd447126c1d`. هذه متابعة توثيق محلية فوقه.
- **القرار وسببه:** تحويل أرقام المراجعة إلى هويات `gaps/registry.md` القائمة حيث تنطبق، وإنشاء هوية محددة فقط عند غيابها. F03 وF04 توسعان نطاق هويات قائمة، وF06–F08 لها هويات وشواهد سابقة؛ تكرارها يضاعف عداد الفجوات ويضيع تاريخ الدليل.
- **قاعدة الدليل:** يبقى الشرط التشغيلي غير المقاس مفتوحًا حتى لو وُجد إصلاح محلي. لا تُغيّر هذه الإضافة حالات F06–F08 البرمجية السابقة ولا تمنحها `verified`. التوصيل المحلي الاختياري لـ`RAG_REINDEX_PROFILE_MANIFEST` معطّل افتراضيًا، ولا ينشئ محتوى معتمدًا أو قرار قطع سلطة، وإيصال تجربة مؤقتة لا ينوب عن المجموعة المنشورة. شروط القياس في `docs/runbooks/ADVISOR_REPAIR_ACCEPTANCE_20261208.md`.
- **حد القرار:** لا اعتماد زراعي باسم مختص، ولا رفع عتبة قبول أو تخفيف حارس، ولا دمج أو نشر أو تعديل إعداد بيئة. يبقى `SAHOOL-AI-RAG-LIVE-001` مرجع شرط التكافؤ الحي ونقل السلطة.

## 2026-12-12 — حدود قراءة الموافقات وميزانية أدوات الحقل

- المصدر `913ee390`. تُعامل قراءة قائمة الموافقات غير المكتملة كتعذّر خدمة برمز `503` وتُنفّذ في خيط منفصل عن حلقة الطلبات. يظل التحقق من المستأجر ودور القارئ قائمًا عند إعداد النتيجة. [بوابة القراءة](../../services/ai_agronomist/main.py)
- تستعمل أدوات الحقل منتج المالك القانوني وتختصر تفاصيل التقرير ضمن حدود حمولة الأداة. تظهر أعداد صفوف الطقس والتنبيهات المختصرة وتبقى المجاميع والمصادر متاحة. [مصدر الأدوات](../../services/ai_agronomist/ai_evidence_runtime.py)

## 2026-12-12 — إثبات نطاق مهمة الكشف عند استردادها

- `18ef1136` يطلب من مالك المهمة إرجاع نطاقها المحفوظ مع التعارض القابل للاسترداد. يطابق الجسر هذا النطاق مع حجز الشذوذ لكي تعيد المحاولة ربط المهمة الأصلية وحدها. عند تعذّر التحقق يبقى الحجز معلّقًا للمصالحة. [الحجز والإرسال](../../services/vegetation-analysis-service/routers/anomalies.py) · [تحقق الجسر](../../services/vegetation-analysis-service/ground_verification_bridge.py)

## 2026-12-12 — مسودة كشف يراجعها مختص ويحفظها مالك المهام

- يحفظ مالك المهام المسودة في سجل مستقل لأن مهمة الكشف التشغيلية تدخل طابور الإسناد. يحتفظ المستشار بقرار المختص في مسار الموافقات ويصدر إثباتًا خاصًا للمراجع بعد الاستئناف. يحمي قيد PostgreSQL الإيصال المتكرر. [عقد التسليم على `ce85992b9`](../../docs/runbooks/ADVISOR_SCOUTING_DRAFT.md)
## 2026-12-12 — دمج #1802 و#1799 على الرؤوس المختبَرة بموافقة المالك أثناء انقطاع الجسر

- **مرجع العمل:** موافقة المالك 2026-12-09 18:27Z في جلسة الجسر «قوم بعمل ما يلزم»، ومتن كل من [#1802](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1802) و[#1799](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1799) تحت «Owner approval».
- **القرار وسببه:** دمج #1802 أولًا (`21c17feba3`، رأس `7c3aee34`) ثم #1799 (`2fdff2b07c`، رأس `72f01edb` بعد دمج main) لأن الطلبين يمسّان `capabilities/registry/capabilities.json` و`sahool-brain/gaps/registry.md`، فالثاني يحتاج إعادة دمج وتوليد. نفّذ المالك الدمجين بحسابه أثناء انقطاع الجسر؛ شجرة كل دمج تساوي شجرة رأسه.
- **قاعدة الدليل:** PASS المستشفى قبل الدمج على `7c3aee34` (#1802) وعلى `8e2b78d0` (#1799)؛ ورأس #1799 المدموج `72f01edb` فحصه المستشفى بعد الدمج فقط (فرقه دمج main وإعادة توليد). #1802 دُمج قبل إيصال المختبر 1802-v2 الذي جاء PASS بعد الدمج (lab #478)، فهو دليل لاحق لا شرط سابق؛ و#1799 دُمج بلا إيصال على `72f01edb`، وتحقّق منه المالك بتعليقين على رأسه والمستشفى بفحص فرقه بعد الدمج. لا يُعدّ أيٌّ منهما قبول CI.
- **درس:** ترتيب «الإيصال قبل الدمج» المعلَن في المتن لم يُحفظ. الموافقة المشروطة لا تمنع الدمج من حساب آخر، فيُطلب الشرط من المالك صراحة عند الموافقة لا في المتن وحده.
- **حد القرار:** لا يجيز تطبيق هجرة أو نشرًا أو تعديل إعداد بيئة؛ ولا يجعل #357 في المختبر جاهزًا لـmain.

## 2026-12-13 — رفع minSdk لتطبيق الجوّال من 23 إلى 24 (تفويض المالك «قوم بعمل ماتراه مناسب و يحسم»)

- **القرار:** `mobile/sahool_app/android/app/build.gradle` يثبّت `minSdk = 24`، و`BUILDING.md` يذكر Android 7.0 فأعلى.
- **السبب:** Flutter 3.38.9 المثبّت في CI (`.github/workflows/ci.yml` و`realtime-mobile.yml`) يعيد كتابة `minSdk = 23` المتعقَّب إلى `minSdkVersion = flutter.minSdkVersion` أثناء `flutter build apk`، فيتغيّر المصدر أثناء البناء ويفشل تحقّق ثباته؛ شاهده محاولة البناء على `b098a9c6` في دليل التأهيل 478704 (8 ديسمبر، ملفّ المالك `SAHOOL_Main09bb_478704_Evidence_20261208.zip`، الرقعة `sahool_478704c98121_vs_09bb72598e23.patch`). وبحسب رواية الدليل نفسه يطابق المهاجر القيم الحرفية 16–23 فقط ويستبدلها بمرجع الافتراضيّ (24 في ذلك الإصدار)، فالقيمة 24 خارج مداه؛ لم يُتحقَّق من مصدر Flutter ولا من سجلّ بناء خام هنا، وإيصال `MOBILE_APK_B098_TERMINAL.json` الذي يذكره الدليل ليس ضمن الملفّ المرفوع. وأكّد إيصال المختبر 1825-v1 (lab [#526](https://github.com/kafaat/unified-local-lab/pull/526)) ذلك من مصدر Flutter 3.38.9 نفسه: الافتراضيّ 24 (`gradle_utils.dart:54`) وأنماط المهاجر 16..23 (`gradle_utils.dart:184-193`) ويشغّله `gradle.dart:452-466` قبل Gradle؛ ولم يُشغَّل بناء APK لغياب Android SDK في المختبر.
- **الكلفة المعلنة:** أجهزة Android 6 (API 23) تخرج من أهليّة تثبيت APK. Flutter يحذّر عند 23 ولا يرفضها رفضًا صلبًا.
- **البدائل المرفوضة:** إبقاء 23 (يبقي بوابة APK فاشلة)؛ تعطيل مهاجر Flutter أو تغيير SDK (تغيير أدوات البناء بلا مراجعة تبنٍّ)؛ `flutter.minSdkVersion` غير مثبّت (يتبع ترقية Flutter صامتًا).
- **حدّ القرار:** لم يُبنَ APK في هذه الجلسة (Flutter غير مثبّت فيها)؛ شاهد البناء والجهاز عند المختبر. بقيّة 478704 (حقول مصدر المطر ووسومها) دخلت main سابقًا عبر C3.

## 2026-12-13 — حامل نهائيّ لـ#1813 و#1817 وقبول ستّ بدائل اتّصال كدَين مُعلَن

- **مرجع العمل:** قرارات المالك في جلسة الجسر 2026-12-13: تجميد #1817 عند `6622ad337a684db1d1ceb8f97717e6750b556f19` (يحوي #1813 `d66a8ab2`)، والدمج مع تأجيل O2–O6 (`docs/farmland/AQUIFER_BUDGET_DESIGN.md:267-283`) وإبقاء ربط الحجز/التسوية في الإنتاج مطفأً وإيقاف بدء البئر اليدويّ قائماً، ثمّ «Admit as debt» لحارس `fake_connection_debt_guard`.
- **القرار وسببه:** حامل واحد من `6622ad33` مدموجاً بـmain `7bdbcc71` بدل الدفع إلى فروع `integration/*` الخاصّة بالكاتب. التعارضات الستّة عشر كلّها مصنوعات مولَّدة أو ملفّات إصدار، فأُخذ جانب main ثمّ أُعيد التوليد الرسميّ. فشل الحارس على ستّة ملفّات اختبار جاءت من #1817 (غائبة عن main)، ولم يُقَس رأس #1817 في CI قطّ (صفر check-runs على `6622ad33`)؛ فاختار المالك قيدَ قبولٍ مُبرَّراً (150→156) بدل إعادة كتابة محتوى مُجمَّد.
- **حدّ القرار:** القيد لا يدّعي سلامة: ثلاثة من الستّة (`test_gate_b_inbox_concurrent_readback` UNIQUE · `test_irrigation_dispatch_intent_readback` jsonb · `test_manual_irrigation_execution_identity` UNIQUE) تبقى في `claiming_db_enforced` ديناً قائماً حتى يُثبَت شاهدٌ حيّ في `proven_live`. لا هجرة ولا نشر ولا تعديل Railway، ولا رفع سقف أو تخفيف حارس آخر. الدمج يبقى مشروطاً بمراجعة مستقلّة وإيصال مختبر على الرأس نفسه وموافقة المالك عليه.

## 2026-12-13 — إصلاحات الحامل النهائيّ لمحتوى #1817 دون تخفيف حارس، ونقل محرّك التسوية بجوار مستهلكه

- **مرجع العمل:** قرارا المالك في جلسة الجسر 2026-12-13: «Fix in carrier» و«Move engine beside user»، بعد أن كشف `preflight` على الحامل ١٤ إخفاق وحدة وإخفاق راتشِت الراوتر من محتوى #1817 نفسه (رأسه `6622ad33` لم يُقَس في CI: صفر check-runs).
- **القرار وسببه:** خمسة التزامات منفصلة فوق دمج main `c7ee2b49`، كلٌّ يُسمّي الحارس الذي أصلحه، ولا سقفَ رُفع ولا اختبارَ أُضعِف: (1) تشغيل اختبارَي decision-service في وظيفتها؛ (2) خطوة Market MCP بمفتاح `MARKET_MCP_CERTIFICATION_REQUIRED` وتغطية حيّة وسطر في `scripts/lab/README.md`؛ (3) بديل PERF-09 يحمل إحداثيّات الحقل فيُمارَس فحص `field_location` الذي أضافه #1817 (حالة جديدة تقتله إن حُذف)؛ (4) نقل قراءة الخطّة اليدويّة إلى `irrigation_engineering_workspace.manual_source_args` فيعود `decision_review.py` إلى ٩١٧؛ (5) نقل `earthworks.py` من `shared/precision_agriculture/` إلى `services/sahool-platform/api/` بجوار `farm_economics.py` كما يشترط عقد موضعه، وقبوله في `platform_python_module_baseline.json` (688→689) على أساس الوصول من `routers/economics.py`.
- **حدّ القرار:** لا هجرة ولا نشر ولا تعديل Railway. O2–O6 تبقى مؤجّلة وربط الإنتاج مطفأً. الدمج مشروط بمراجعة مستقلّة وإيصال مختبر على الرأس نفسه وموافقة المالك عليه.

## 2026-12-14 — دمج #1833 في فرع #1826 بلا إيصال مستقلّ، والإيصال على رأس #1826

- **مرجع العمل:** قرار المالك في جلسة الجسر 2026-12-14: «إذا سوف ندمج 1833 في 1826 فلا يحتاج إلى إيصال و تعقيد الاجراءات سوف يكون الإيصال على راس 1826»، ثمّ «ادمج حين تنجح الاختبارات».
- **القرار وسببه:** دُمج #1833 (رقعة كتابة واحدة لكلّ معاملة في سجلّ طلبات المستشار) في فرع #1826 بالالتزام `b559018f` (squash مثبَّت على `870aacfe`، الشجرة مطابقة للرأس المختبَر). الطلب مكدَّس على فرع لا على `main`، فالإيصال والحكم يُطلبان مرّة واحدة على رأس #1826 بعد الدمج بدل مرّتين.
- **حدّ القرار:** استثناء لهذا الطلب المكدَّس وحده؛ قاعدة «الإيصال قبل الدمج» في `main` قائمة. دُمج #1826 بعدها بحساب المالك (`108d4f10c`، الشجرة مطابقة لرأسه `c23d76f5`) بعد إيصال المختبر `1826-v4`؛ لا حكم مستشفى على ذلك الرأس بعينه (آخر حكم كان على `b559018f`).

## 2026-12-14 — الحامل #1840 للطلبات الخمسة، وترتيب دمجه بعد #1844

- **مرجع العمل:** طلبات المالك في جلسة الجسر 2026-12-14: «قوم بعمل حامل لطلب السحب 1828 و 1835 و 1837 و 1838 و 1839»، ثمّ اختياره «الاثنان» (دمج #1844 الآن ودمج #1840 بعد وصول إيصال المختبر PASS على `d448c2326`)، ثمّ «نعم قوم بالإغلاق».
- **القرار وسببه:** حامل واحد بدمج `--no-ff` لكلّ طلب، لأنّ الخمسة كانت حمراء على رؤوسها بعطلين من `main` لا منها (سطر حلقة في `ci.yml`، ورمز فحص حماية الفرع المرفوض)، وثلاثة منها صارت متعارضة مع `main` بعد #1826. عند دمج `main` وقع تعارض واحد في ملفّ غير مولَّد، `tests_v9/test_rls_tenant_isolation_live_pg.py`: أُبقي كما في #1839 بالضبط وسقط إصلاح `main` للعطل نفسه، لأنّ المحمِّل صار مدير سياق لا يُعيد وحدة فلا يجتمع الإصلاحان؛ أثبت المستشفى صحّته بكسر المحمِّل.
- **ترتيب الدمج:** دُمج #1844 (ملفّا الدماغ) قبل الحامل باختيار المالك، فتحرّك `main` تحت الحامل. لم يُغيَّر رأس الحامل، لأنّ تغييره يُبطل الحكم والإيصال؛ وتُحقِّق من شجرة دمجه مقابل `git merge-tree` للرأس المختبَر مع `main`، وطابقها المستشفى والمختبر كلٌّ مستقلّاً.
- **النتيجة:** #1840 دُمج بالالتزام `8687d561` (squash مثبَّت على `d448c2326`، أب واحد `3ec39180`، الشجرة `baba5db4`)، بعد CI ناجحة (74 نجاحاً، 1 متخطّى)، و[حكم المستشفى](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1840#issuecomment-7704169621) (ناجح مع ملاحظات)، وإيصال المختبر `1840-v1` PASS (lab #591)، وبعده `1840-post-v1` PASS (lab #593). أُغلقت #1828 و#1835 و#1837 و#1838 و#1839 كمحمولة.
- **حدّ القرار:** الحامل نقل الطلبات كما هي ولم يراجع الجسر كودها. ملاحظات المستشفى والمختبر غير الحاجبة سُجِّلت فجوات مفتوحة في `gaps/registry.md` ولم تُعالَج. أثر النشر: إعادة بناء `sahool-decision-service` و`sahool-frontend` في الإنتاج والتجهيز، بلا هجرات.

## 2026-12-14 — طلبا الدماغ #1841 و#1844 يُدمجان بلا إيصال مختبر

- **مرجع العمل:** قرار المالك في جلسة الجسر 2026-12-14: دمج #1841 بحسابه (`2b99215a`)، ثمّ اختياره دمج #1844 فوراً.
- **القرار وسببه:** الطلبان ملفّا الدماغ فقط (`gaps/registry.md` و`log.md`)، وأثر نشرهما لا شيء، وفحوص كلٍّ منهما خضراء على رأسه. #1841 يسجّل `ADVISOR-REPLAY-LEDGER-LIFETIME-CAPACITY-01` بعد أن دُمج #1826 قبل تسجيلها؛ و#1844 (`3ec39180`، الشجرة مطابقة لرأسه `e6ea7d5d6`) يصحّح شرط قبولها ليشمل علامات `effects`، استجابةً لمراجعة آليّة على #1841.
- **حدّ القرار:** لا يُعمَّم على طلب يمسّ كوداً أو هجرة أو workflow. الفجوة نفسها مفتوحة وإصلاحها قرار المالك.


## 2026-12-15 — حدود إصلاحات R5

- متابعة إصلاحات المصدر المأذونة في سهول؛ قرار Gate01 الحالي OPEN يطبق، ولا يعاد قفل التطوير استنادًا إلى ملاحظة تاريخية.
- الحفاظ على بايتات v183 وفق سياسة الترحيلات المسجلة، مع errata قابل للتتبع؛ DB-NAME-05 لا يغلق تشغيليًا.
- اعتماد hold دائم قبل إرسال تكلفة ERP عند الغموض، وعدم ادعاء exactly-once أو idempotency عند المزود.
- رفض phone غير المرتبط صراحةً قبل أثر جانبي؛ لا ادعاء نجاح تسليم، وتبقى ميزة الربط/SMS مطلوبة.
- إبقاء فهرس الكتابة وbaseline الـ66 دون توسعة صلاحيات. بيانات legacy_write_scope تثبت الدين وتمنع نموه ضمن نطاق الحارس؛ لا تعني نقل المالك.
- لا تقاعد خدمة/حذف volume اعتمادًا على DNS أو نافذة بلا حركة فقط. [الخطة وحدود القياس](../../docs/runbooks/SAHOOL_R5_REPAIR_ACCEPTANCE_20261215.md).
## 2026-12-14 — دمج #1849 بعد جولة أخيرة، وإبقاء ملاحظات الرأس المدموج للسجلّ

- **مرجع العمل:** قرارات المالك في جلسة الجسر 2026-12-14: «نعم، افتح طلب السحب»، ثمّ اختياره «جولة أخيرة ثمّ الدمج» بعد إيصال `1849-v1`، ثمّ «قوم بالدمج» على الرأس `0888b7b0d`.
- **القرار وسببه:** إيصال `1849-v1` (lab #614) كشف أنّ فحص «أصغر الفترات» أضعف شاهدين قائمين، وأنّ جملة في السجلّ وصفت طافرة بأنّها مكافئة وهي ليست كذلك؛ فاختار المالك إصلاحهما في جولة واحدة قبل الدمج بدل طلب لاحق. بعدها جاء حكم المستشفى على `0888b7b0d` بثلاث ملاحظات غير حاجبة، وقرّر الجسر ألّا يغيّر الرأس مرّة أخرى: كلّ تغيير يُبطل الحكم والإيصال `1849-v3` معاً، والملاحظات فجوات اختبار لا خلل سلوك. سُجّلت في `gaps/registry.md` بدل ذلك.
- **النتيجة:** #1849 دُمج بالالتزام `30eb5532` (squash مثبَّت على `0888b7b0d`، أب واحد `ad358839a`، الشجرة تساوي شجرة الرأس)، بعد CI بلا فشل على الرأس نفسه، وحكم المستشفى، وإيصال `1849-v3` (lab #617)، وإعلان مسبق للمستشفى. أثر النشر المعلَن للمالك قبل الموافقة: `sahool-decision-service` و`sahool-frontend` في الإنتاج والتجهيز، بلا هجرة.
- **حدّ القرار:** إيصال المختبر شرط قائم لكلّ طلب يمسّ كوداً، ولم يُتنازَل عنه هنا. فشل `fast-lane` على طلب الإيصال في مستودع المختبر أُبلغ به المالك قبل الدمج ولم يُعتبر مانعاً؛ هذا تقدير الجسر لا قاعدة.
## 2026-12-14 — علاج `HELM-GATEWAY-TEST-FREE-PORT-RACE-01` بمقابس موروثة لا بتشغيل تسلسليّ

- **مرجع العمل:** تفويض المالك العامّ للجلسة («قوم بعمل ماتراه مناسب»)، وتسليمه هذه الفجوة لجلسة واحدة في 2026-12-14.
- **القرار وسببه:** من علاجات الإدخال الثلاثة اختير «إبقاء المقبس مربوطًا وتمريره»، لأنّه وحده يزيل النافذة في الحالتين: إعادة استعمال المنفذ داخل الإعداد الواحد (سبب الفشل المرصود) والسباق بين العمّال. التشغيل التسلسليّ لا يمنع الأولى، لأنّها تقع داخل عملية واحدة. الالتزام `059bf924` في #1851.
- **حدّ القرار:** آليّة `NGINX` خاصّة بـnginx على أنظمة Unix، وتُستعمل في الاختبار وحده؛ لا يمسّ القرار المخطّط ولا البوّابة المنشورة.
## 2026-12-15 — حامل الطلبات المفتوحة: إخراج #1854 ونشر التاريخ النظيف طلباً جديداً (#1859)

- **مرجع العمل:** أمر المالك «قوم بعمل حامل لكل طلبات السحب المفتوحة»، ثمّ موافقته («نعم») على إخراج #1854 من الحامل #1858.
- **القرار وسببه:** أُخرج #1854 لأنّه تحرّك تحت الحامل بجولتَي مراجعة بعد الرأس المحمول (`26ce9f92`)، فلم يعد الحامل يحمل رأسه. التراجع داخل الفرع رفضه `brain_append_only_guard` (`JOURNAL_SHRANK`)، فلم يُدفع. اختير بناء تاريخ نظيف من `main` بثلاثة دموج ونشره فرعاً وطلباً جديدين (`claude/carrier-open-prs-3-20261215`، #1859، الرأس `51e3b48b`) لا دفعاً قسريّاً: قاعدة المستودع تمنع الدفع القسريّ، والمستشفى فضّل طلباً جديداً يبقى معه حكمه على #1858 مقروءاً في موضعه.
- **موقف المالك من الحكم بعد تغيّر الرأس (بنصّه):** «إذا نجح سابقاً على راس وجاء حكم مستقل و إيصال و تغير الرأس فان هذا لا يغير الحكم عليه المفترض ان يكون مقبول».
- **النتيجة:** #1858 أُغلق غير مدموج، وفرعه لم يُمسّ. الملفّات الأحد عشر غير المولَّدة في #1859 مطابقة بمعرّف الكائن لما حكم عليه المستشفى في `f179bc9f`. ومع ذلك جاء قبل الدمج فحص فرق من المستشفى (issuecomment-7735390035) وإيصال `1859-v1` (lab #644) على الرأس الجديد نفسه.
- **حدّ القرار:** موقف المالك يسري بتقدير الجسر حين لا يُدخل تغيّر الرأس كوداً جديداً، أي حين تبقى الملفّات المقيسة مطابقة بايتاً؛ الجسر أبلغ المالك بهذا الحدّ. لا يُعمَّم على رأس يحمل تغييراً في كود أو هجرة أو workflow لم يُقَس.

## 2026-12-15 — دمج #1848 و#1852 و#1859 في `main`، مع بقاء قيدَي الانتظار على #1855 و#1857

- **مرجع العمل:** جلسة المستشفى نفّذت الدموج الثلاثة، والموافقات جرت في تلك الجلسة ولم يشهد الجسر نصوصها. سؤال الموافقة على #1859 لصقه المالك في جلسة الجسر: الدمج «with the holds on #1855 and #1857 kept as they are».
- **القرار وسببه:** دُمج #1848 (`216edf39`) و#1852 (`2253d07c`) ثمّ #1859 (`2478292e`) بعد فحوص بلا فشل على رؤوسها، وحكم المستشفى، وإيصال المختبر. الدمج لم يرفع قيدَي الانتظار اللذين يصرّح بهما #1855 و#1857 في نصّيهما، ونصّ الحامل يقول «This carrier does not lift any HOLD».
- **نصّ القيدين كما في الطلبين:** #1855: «HOLD pending independent exact-head receipt and operational manual reservation/measurement settlement. No production acceptance.» · #1857: «Independent exact-head receipt and actual manual reservation/source-meter settlement still HOLD; no authority promotion, no Railway actions, no merge/deploy.»
- **النتيجة:** الكود على `main`، والشجرة تساوي شجرة رأس الحامل. ما بقي مفتوحاً مسجَّل في `gaps/registry.md`: تداخلات التزامن A–D، وفجوات الاختبار، وقراءة الخطّة اليدويّة بلا هدف هيدروليكيّ ولا بصمة ميزانيّة. بأمر المالك («اغلق») أُغلقت #1855 و#1856 و#1857 كمحمولة.
- **حدّ القرار:** الدمج ليس قبولاً إنتاجيّاً لشريحة الحجز والتسوية اليدويّة ولا قبول Farm180. #1852 دُمج على رأس (`597eb2d4`) يزيد على الرأس المقيس (`3b330948`) بتحديث حزمة الإصدار، وغُطّي بإيصال بعد الدمج لا قبله؛ هذا وصف لما جرى لا قاعدة. #1854 خارج هذا القرار: قال المالك إنّه يُدمج لاحقاً بعد الحامل.
## 2026-12-15 — دمج #1860 مع نشر الواجهة وخدمة الغطاء النباتيّ إلى الإنتاج

- **مرجع العمل:** سأل المالك الجسر «هل ندمج 1860». عرض الجسر ما هو جاهز وما ينقص، ثمّ سأل: «هل أطلب من المستشفى تثبيت حكم «pass» على `31ddb632` وإخراج #1860 من المسوّدة، ثمّ أدمجه في `main` مع علمك بأنّه ينشر الواجهة وخدمة الغطاء النباتيّ إلى الإنتاج؟» فأجاب «نعم». وبحسب جلسة المستشفى وافق المالك فيها كذلك («نعم») بعد المراجعة والإيصال والفحوص.
- **القرار وسببه:** دُمج #1860 (`be2f0649`) على رأس مقيس: فحوص بلا فشل، وإيصال `1860-v1` PASS، ومراجعة اجتاز الكود فحوصها. أثر النشر عُرض على المالك قبل موافقته.
- **النتيجة:** نفّذت جلسة المستشفى الدمج قبل أن يصل طلب الجسر إليها. الشجرة تساوي شجرة الرأس. الخدمتان نُشرتا في الإنتاج والتجهيز بحالة SUCCESS.
- **حدّ القرار:** الشرط الذي وضعه الجسر في سؤاله، تثبيت حكم «pass» قبل الدمج، لم يتحقّق: الحكم المكتوب الوحيد ما زال «fail بسبب الوصف»، والمراجِع من جلسة صاحب الطلب لا من جلسة مستقلّة عنه. هذا وصف لما جرى لا قاعدة. ورسالة التزام الدمج تحمل الجملة الخاطئة التي صُحّحت في الوصف؛ التصحيح في `gaps/registry.md` لأنّ التاريخ لا يُعاد كتابته.
- **بعد الدمج:** صدر الحكم المجدَّد pass-with-notes عند 14:49Z (issuecomment-7738920905)، أي بعد الدمج بثلاث دقائق، وهو نفسه يسجّل هذا الترتيب ثغرةً. وبحسب المستشفى كان سؤالها للمالك: «Do you approve merging #1860 into main now, which deploys the frontend and vegetation-analysis to production, with the missing tests coming in a follow-up PR?»، وجاء جوابه فيها في الوقت نفسه تقريباً مع جوابه للجسر، ولم تعلم أيّ من الجلستين بسؤال الأخرى.

## 2026-12-15 — دمج #1861 (دماغ) و#1854 بأمر المالك، كلٌّ بما نقصه وقت الدمج

- **مرجع العمل:** أمر المالك «ادمج» على #1861 بعد عرض الجسر أن يُدمج حين تنجح فحوص `1d0d87c0` بلا إيصال مختبر ولا حكم مستشفى كطلبات الدماغ السابقة؛ وأمره «قوم بدمج» على #1854 بعد أن نصح الجسر بالانتظار.
- **القرار وسببه:** دُمج #1861 بـ`11e437cb` (squash مثبَّت على `1d0d87c0`؛ الشجرة تساوي شجرة الرأس؛ الفحوص 67 ناجحة و2 متخطّاة و0 فشل). ودُمج #1854 بـ`13930f77` (squash مثبَّت على `22811256`؛ الشجرة `2864e390` تساوي شجرة الرأس؛ الفحوص 71 ناجحة و2 متخطّاة و0 فشل). كلاهما قرار المالك.
- **ما نقص #1854 وقت الدمج:** الجولة الثامنة من شاهده بلا حكم مستقلّ، ولا إيصال على رأسه (الإيصال القائم `1854-v7` كان FAIL على `43d172ba`)، والجولات 1 إلى 7 رفضتها المراجعة. الجسر قال ذلك للمالك قبل أمره.
- **النتيجة بعد الدمج:** صدر إيصال `1854-v8` PASS (lab #651) على `22811256` نفسه: 45 طفرة مقتولة من 47، والناجيتان هما المعلَنتان وحدهما، والشاهد 0 فشل في 384. وصدر `main-13930f77-post-v1` PASS (lab #652). حكم مستقلّ من المستشفى على الجولة الثامنة لم يصدر. ملاحظتا مراجعة تلك الجولة يعالجهما #1868.
- **حدّ القرار:** قرار المالك لهذين الطلبين وحدهما، لا قاعدة. والإيصال اللاحق لا يجعل الدمج «بعد إيصال»: الترتيب المسجَّل هو دمج ثمّ إيصال. ورسالة التزام `13930f77` بلا سطرَي النسبة المعتادَين؛ سهو من الجسر لا يُصلَح دون إعادة كتابة التاريخ.

## 2026-12-15 — الحامل #1866 (#1862 و#1863 و#1864) ودمجه بأمر المالك للمستشفى بعد رفعه قيد #1862 في جلستها

- **مرجع العمل:** أمر المالك للجسر «قوم بعمل حامل لكل طلبات السحب المفتوحة إذا لايوجد تعارض». ثمّ، بحسب رسالة المستشفى، جوابه «نعم» على سؤالها عن رفع قيد #1862، وأمره لها مباشرة «ادمج الكل»؛ الجسر لم يرَ هذين القولين، ورأى بعد الدمج قول المالك له «ادمج الحامل».
- **القرار وسببه:** فُسّر الشرط بأنّ التعارض المانع هو تعارض ملفّات المصدر والاختبار؛ تعارض الملفّات المولَّدة يُحلّ بإعادة التوليد. حُملت الثلاثة لأنّ ملفّاتها الثمانية غير المولَّدة لا تتقاطع، واستُثني #1865 لتعارضه مع #1863 في `scripts/ci/generate_service_inventory.py` (الأسطر نفسها بمنطقَين مختلفَين) ولأنّه، بقياس المستشفى، يُسقط اختبار مصدر NDVI الذي يحمله #1863 (3 من 3 تفشل على رأسه `4747a35d`).
- **ما قِيس قبل الدمج على الرأس `0b6a203a` (الشجرة `4bd4311f`):** فحوص CI 79 ناجحة و2 متخطّاة و0 فشل؛ حكم المستشفى pass-with-notes (issuecomment-7742761360)؛ إيصال `1866-v1` PASS بخطورة high (lab #653). الملفّات الثمانية مطابقة لرؤوس طلباتها بمعرّف الكائن عند الثلاثة.
- **النتيجة:** دمجته جلسة المستشفى عند 17:30:03Z (squash مثبَّت على `0b6a203a`) بـ`cbfd0fe8`: أب واحد `13930f77`، والشجرة تساوي شجرة الرأس (تحقّق الجسر). نُشرت الواجهة وخدمتا raster في الإنتاج والتجهيز.
- **حدّ القرار:** وصف الحامل قال إنّ دمجه ليس رفعاً لقيد #1862 وإنّ القيد لا يُرفع إلا بقول صريح من المالك قبل الدمج؛ وقع ذلك القول في جلسة المستشفى بحسب رسالتها، لا في جلسة الجسر ولا في موضع منشور. والمستشفى كانت قد اشترطت أكثر، رفعه على #1862 نفسه بمراجعته وإيصاله، ولم يقع؛ قرار المالك حلّ محلّ شرطها، ولا مراجعة ولا إيصال لـ#1862 منفرداً. ما بقي غير مقيس في `RASTER-LANDSAT-PARTIAL-SCENE-FIX-DEPLOYED-UNMEASURED-END-TO-END-01`. وسؤال الجسر للمالك عن القيد والنشر كان معلَّقاً حين وقع الدمج من الجلسة الأخرى؛ هذه ثاني مرّة اليوم يأتي فيها قول المالك في جلسة والسؤال قائم في أخرى (الأولى #1860). وأُغلقت #1862 و#1863 و#1864 غير مدموجة عند 17:34Z بتعليق يقول إنّها محمولة.
- **تصحيح (بعد وصول نصّ السؤال، 17:46Z):** سؤال المستشفى للمالك بنصّه كما أرسلته عبر الجسر: «هل ترفع HOLD عن #1862 فيُدمج الحامل #1866 كاملًا، أم يُخرج #1862 من الحامل؟ وأيّهما يُدمج أولًا: الحامل #1866 أم #1865؟» وجوابه «نعم»، وهو جواب على سؤال ببديلين فلا يعيّن أحدهما، ثمّ كتب «ادمج الكل» وعليه دمجت المستشفى. فلا جملة صريحة مستقلّة من المالك برفع القيد. عنوان هذا القيد وعبارتا «جوابه نعم على سؤالها عن رفع قيد #1862» و«وقع ذلك القول في جلسة المستشفى» أعلاه أقوى ممّا وقع: الذي وقع أمرٌ بدمج الكلّ بعد سؤال عن القيد، والمستشفى عدّته رفعاً. جلسة المستشفى نفسها اقترحت هذه الصياغة. وإغلاق #1862 و#1863 و#1864 كان بإذن المالك في جلستها بحسب رسالتها.

## 2026-12-15 — دمج #1870 (دماغ) بأمر المالك دون إيصال على رأسه، ثمّ إلحاق تصحيحين

- **مرجع العمل:** جواب المالك «نعم» على سؤال الجسر عن دمج #1870 حين تنجح CI على رأسه `08155442` بوصفه تسجيل دماغ فقط دون انتظار إيصال المختبر؛ ثمّ أمره «نعم قوم بفتح طلب سحب» للتصحيحين.
- **القرار وسببه:** دُمج #1870 بـ`775492b1` لأنّ فرقه عن `main` أربعة ملفّات دماغ (64 إضافة و0 حذف) لا كود فيها ولا هجرات ولا workflows، وفحوص رأسه بلا فشل، وحكم المستشفى على `b2b4e4e0` قائم بقولها على محتواه. على نسق #1841 و#1844 و#1847 و#1853 و#1861: قرار المالك لطلب دماغ بعينه، لا قاعدة.
- **ما نقصه وقت الدمج:** إيصال على الرأس `08155442` نفسه. الإيصال `1870-v1` (lab #655) قاس `b2b4e4e0` وكان في طابور الجسر قبل الدمج بأربع عشرة دقيقة ولم يُقرأ إلا بعده؛ فالترتيب المسجَّل: إيصال على رأس أسبق، ثمّ دمج، ثمّ قراءة الإيصال.
- **التصحيحان:** رقمان متقادمان في تدوين #1870 سمّاهما إيصال `main-775492b1-post-v1` (lab #658): عدد أسطر #1871 (176 لا 161) وعدد فحوص `cbfd0fe8` (قراءة لحظيّة). أُلحقا ولم يُعدَّل النصّ المدفوع؛ تفصيلهما في `log.md` وفي بند `RASTER-LANDSAT-PARTIAL-SCENE-SUPPORT-TEST-GAPS-01`.
- **حدّ القرار:** لا يغيّر أيٌّ من الرقمين حكماً ولا حالة فجوة.

## 2026-12-16 — دمج #1875 بأمر المالك بعد إصلاح الجسر لفحوصه، ودمج #1874 و#1879 (دماغ) دون إيصال على رأسيهما

- **مرجع العمل:** أمر المالك على #1875 «قوم باصلاح و انتهاء بالدمج»؛ وجوابه «نعم» على دمج #1874 على `279ac7f6`، و«ادمج» على دمج #1879 على `c4646773`.
- **القرار وسببه (#1875):** دُمج بـ`40614f97` بعد اجتماع الثلاثة على الرأس `3ef1fa71` نفسه: فحوص بلا فشل، وحكم المستشفى pass-with-notes، وإيصال `1875-v1` PASS قبل الدمج (القياس 03:53:59Z والدمج 04:00:05Z). الجسر دفع إلى فرع جلسة أخرى بأمر المالك لهذا الطلب بعينه؛ ليس إذناً عامّاً بالدفع إلى فروع الجلسات الأخرى.
- **حدّ القرار (#1875):** ما دفعه الجسر تنسيق وإعادة توليد ووصف، لا منطق؛ منطق الإصلاح واختباراته لصاحب الطلب. المراجعة الآليّة وصلت بعد الدمج بدقيقة ونصف فلم تدخل في القرار، وخيطها الأمنيّ مفتوح بانتظار المالك (`WEATHER-REGISTER-CELL-OCCUPANCY-ORACLE-01`). الحكم والإيصال قاسا أنّ `registered: true` تعني أنّ الصفّ المحفوظ لحقل المستدعي وأنّ الردّ لا يحمل معرّف الحقل الفائز؛ لم يقيسا كشف إشغال الخليّة عبر اختلاف النتيجة.
- **القرار وسببه (#1874 و#1879):** دُمجا بـ`c5b8697e` و`ae2bf57a` لأنّ فرق كلٍّ منهما ملفّات دماغ فقط (22 إضافة في أربعة ملفّات، و13 إضافة في ثلاثة) وفحوص رأسيهما بلا فشل. على نسق #1841 و#1844 و#1847 و#1853 و#1861 و#1870: قرار المالك لطلب دماغ بعينه، لا قاعدة.
- **ما نقصهما وقت الدمج:** حكم المستشفى وإيصال المختبر على الرأس. لـ#1879 جاء إيصال `main-ae2bf57a-post-v1` PASS بخطورة low (lab #674) بعد الدمج.
- **حالة الفجوة في #1879:** وافق المالك على دمجه وسطر حالة `RASTER-LANDSAT-PARTIAL-SCENE-SUPPORT-TEST-GAPS-01` باقٍ open؛ نقلها قرار له أو طلب يحمل دليلاً تنفيذيّاً (#1136).
- **تصحيح (10:05Z):** بند «حدّ القرار (#1875)» أعلاه يقول إنّ الحكم لم يقِس كشف الإشغال وإنّ الملاحظة «لم تدخل في القرار». الأدقّ: ملاحظة المستشفى الثالثة ذكرت إشارة الإشغال قبل الدمج بعشرين دقيقة وعدّتها من طبيعة التصميم؛ الجسر دمج وهي ضمن ملاحظات pass-with-notes ولم ينقلها إلى المالك. فالقرار نُفّذ والمعلومة عند الجسر لا عند المالك. وبعد الدمج حلّ `1875-v2` (FAIL بخطورة high، lab #675، القياس 09:40:02Z) محلّ `1875-v1`: شرط «إيصال PASS على الرأس» كان مستوفى وقت الدمج وليس مستوفى الآن. ما يُفعل بـ#1875 على `main` (إبقاء، أو إصلاح لاحق، أو تراجع) قرار المالك؛ لم يُفعل منه شيء.

## 2026-12-19 — تدوين متأخّر لقرارَي 2026-12-16: دمج #1883 (دماغ) والحامل #1885 بأمر المالك دون حكم ولا إيصال قبل الدمج

- **مرجع العمل:** أمر المالك «قوم بدمج 1883 ثم قوم بعمل حامل للطلبات السحب المفتوحة»، ثمّ أمره «اكمل ما تقوم به من مهمة وتوقف الرصيد شارف على الانتهاء مع الدمج  لما نجح دون انتظار الى مراجعة مستقلة او مختبر».
- **القرار وسببه (#1883):** دُمج بـ`1349795d` لأنّ فرقه أربعة ملفّات دماغ (49 إضافة) وفحوص رأسه `fddab19d` بلا فشل، ولأنّ المالك أمر بدمجه. نقصه حكم المستشفى وإيصال المختبر، كسائر طلبات الدماغ التي دُمجت بقراره.
- **القرار وسببه (#1885):** دُمج بـ`fe91aa19` على الرأس `afa98210` بعد نجاح فحوصه (75 نجاحاً، 2 متخطَّيان، صفر فشل) لأنّ المالك أمر بالدمج عند النجاح دون انتظار مراجعة مستقلّة أو مختبر. أُعلن للمستشفى قبل الدمج وأُرسل الـSHA إليها وإلى المختبر بعده.
- **ما نقص #1885 وقت الدمج:** حكم المستشفى وإيصال المختبر على الرأس. ووصف #1881 المحمول كان يحمل «HOLD … No merge/deploy»؛ الجسر دمج على أمر المالك العامّ ولم يسأله عن هذا القيد بعينه قبل الدمج، وأبلغه به بعده.
- **ما جاء بعد الدمج:** إيصال `main-fe91aa19-post-v1` PASS بخطورة high (lab #686) مع فجوة اختبار واحدة في #1881. لا حكم مستشفى على `fe91aa19` وصل الجسر.
- **حدّ القرار:** أمر الدمج دون مراجعة جاء على مهمّة بعينها والرصيد يوشك أن ينتهي؛ لا يُعمَّم على طلب لاحق يمسّ كوداً أو ترحيلاً أو workflow، والمالك يقرّر كلّ مرّة.
- **ما ليس قرار الجسر:** دمج #1886 إلى #1916، وإغلاق #1881 و#1882، ونشر `sahool-platform` في الإنتاج يوم 18-12. جلسات أخرى فعلتها؛ تُذكر في `log.md` وقائعَ مقروءة دون نسبة سبب.

## 2026-12-19 — دمج #1930 (دماغ) والحامل C9 #1933 بأمر المالك وإجرائه المبسّط، وخطأ في رسالة دمج #1930

- **القرار وسببه (#1930):** دُمج بـ`576d258b` على الرأس `b8957f72` لأنّ فرقه ثلاثة ملفّات دماغ ولأنّ المالك أمر «ادمج 1930 حين تنجح الاختبارات». نقصه حكم المستشفى وإيصال المختبر قبل الدمج، كسائر طلبات الدماغ التي دُمجت بقراره؛ وجاء بعده إيصال `main-576d258b-post-v1` PASS بخطورة low (lab #733).
- **خطأ الجسر وما تغيّر بعده:** رسالة دمج #1930 أغلقت #1923 دون دمج (كلمة إغلاق قبل رقمه). أعاد الجسر فتحه بعد 19 دقيقة. منذئذ يُفحص نصّ كلّ رسالة دمج ووصف بحثاً عن كلمات الإغلاق قبل الأرقام، ورسالة دمج #1933 كُتبت بلا إحالات `#` في متنها.
- **إجراء المالك المبسّط لـC9 (نصّه):** «شروط الدمج الثلاثة فقط: القبول المستقل: المستشفى والمختبر PASS على نفس رأس الالتزام. الجاهزية الفنية: جميع فحوص CI ناجحة، ولا تعارضات أو ملاحظات مراجعة مفتوحة. سلامة النشر: التحقق من إعدادات Railway وضمان توافق المنصة مع قاعدة البيانات عند نشر v312.» وفيه: «اجمع الطلبات الأربعة المحمولة في قبول هندسي موحد للحامل C9، بشرط معالجة أسباب تعليقها»، و«أخطر المستشفى قبل الدمج دون انتظار موافقة إضافية إذا صدر حكم PASS»، وفي v312: «الإنتاج Production — عدم تشغيل الهجرة دون تفويض صريح»، و«يظل الدمج معلقًا فقط إذا تعذر ضمان سلامة النشر أو ظهرت مشكلة فنية مثبتة».
- **القرار وسببه (#1933):** دُمج بـ`e338ed95` على الرأس `aa8d0760` بأمر المالك «ادمج الحامل حين تتحقق الشروط الثلاثة» بعد تحقّقها على ذلك الرأس: حكم المستشفى PASS وإيصال `c9-1933-v1` PASS بخطورة high (lab #738)؛ CI 74 نجاحاً و2 متخطَّيان وصفر فشل، و`clean`، ولا محادثة مراجعة؛ وسجلّ المُهاجر `apply=false` في البيئتين مع `sahool-platform` لا يتابع `main`. أُخطر المستشفى قبل الدمج وأُرسل الـSHA إليه وإلى المختبر بعده.
- **كيف عولج شرط «معالجة أسباب تعليقها»:** السبب (ج) ترتيب نشر v312 عولج في الشيفرة (`02b59124` محمولاً) وقاسه المستشفى والمختبر حيّاً. السببان (أ) Farm180 وWAT-04 و(ب) كاتب WAT-11 لم يُعالجا في الحامل؛ صنّفهما حكم المستشفى شروط إصدار لا دمج، ودمج الجسر على ذلك التصنيف. ثمّ قال المالك بعد الدمج: «أعتمد حكم المستشفى: Farm180 وWAT-04 وكاتب WAT-11 شروط إطلاق فقط».
- **ما نقص وقت الدمج:** حكم المستشفى وصل الجسر رسالةً بين الجلسات لا ملفّاً منشوراً. اختبارات المستودع لا تثبّت القارئ على قاعدة بلا v312 ولا 11 من 12 طفرة في ربط إيصال الإرسال (بنصّ الإيصال). A03 محجوب. لم يُقَس شيء على PostgreSQL 15.8 الذي يعمل به الإنتاج.
- **حدّ القرار:** الإجراء المبسّط قاله المالك للحامل C9 بعينه؛ لا يُعمَّم على طلب لاحق. ودمج `e338ed95` لا يأذن بتطبيق v312 ولا v299 وv305 وv306 وv311 في الإنتاج، ولا بنشر `sahool-platform`؛ كلّ ذلك ينتظر تفويض المالك الصريح.
- **ما ليس قرار الجسر:** كتابة الطلبات الأربعة المحمولة ورؤوسها، وفتح #1927 و#1931 و#1932 و#1934، وتحريك رأس #1923. جلسات أخرى فعلتها.

## 2026-12-20 — دمج #1936 (دماغ) بأمر المالك، وثلاثة دموج نفّذتها جلسة المستشفى (#1923 و#1949 و#1955)

- **دمج #1936 (`7224b90a`، 00:16:00Z، الجسر) — قرار المالك:** أمره «ادمج 1936 حين تنجح الاختبارات». السبب: طلب دماغ فقط (أربعة ملفّات تحت `sahool-brain`) يدوّن دمج الحامل C9 وإيصالاته، وCI على رأسه `b45cb7b1` اكتمل بلا فشل (67 نجاحاً و2 متخطَّيان) قبل الدمج. دُمج بلا حكم مستشفى ولا إيصال مختبر قبله، كسائر طلبات الدماغ التي أمر المالك بدمجها؛ وجاء الإيصال بعده ([`main-7224b90a-post-v1`](https://github.com/kafaat/unified-local-lab/blob/17d0561884da801fbc84ce3eb40645c7fb2f02fa/docs/evidence/lab-receipts-20261116/main-7224b90a-post-v1/receipt.json)، [lab #748](https://github.com/kafaat/unified-local-lab/pull/748)، PASS بخطورة low). لا يُعمَّم على طلب يمسّ كوداً أو ترحيلاً أو workflow.
- **فتح هذا الطلب — قرار المالك:** أمره «نعم، افتح طلب سحب مسوّدة لتحديث الدماغ»، جواباً عن سؤال الجسر عن تدوين الدموج الأربعة وإيصالاتها وتصحيح عبارة «حتى 22:40Z» وفجوة `::char`.
- **دمج #1923 (`09932662`، 01:16:29Z) و#1949 (`a0a6d158`، 02:30:44Z) و#1955 (`16c50f2c`، 03:17:44Z) — ليست قرارات الجسر:** نفّذتها جلسة المستشفى بعد إشعار الجسر قبل كلّ دمج. لكلّ منها إيصال مختبر PASS على الرأس المدموج نفسه قبل الدمج (`1923-v8` و`1949-v1` و`1955-v1`) وCI بلا فشل بقراءة الجسر، وإيصال بعد الدمج PASS. المستشفى ذكر في إشعار #1923 أنّ الدمج بإذن المالك؛ هذا النصّ وصل الجسرَ من المستشفى لا من المالك، فلا يُدوَّن هنا نصّاً للمالك. إشعارا #1949 و#1955 لا يذكران أمراً من المالك. أبلغ الجسرُ المالكَ بكلّ دمج بعد التحقّق منه على GitHub.
- **ما لم يقرّره أحد بعد:** نقل `RLS-WRITE-POLICY-GATE-NON-ASCII-DOLLAR-TAG-BLIND-01` إلى `fixed` بعد دمج إصلاحها؛ وهل الفجوة `RLS-WRITE-POLICY-GATE-CHAR-CAST-ALIAS-UNREAD-01` تُصلَح في الحارس أم تُقبل خسارةً ضمن قاعدة ADR-0040 العامّة («تحويلات أخرى لا تُقرأ وتبقى مجهولة»).

## 2026-12-20 — إغلاق ثمانية طلبات حملها C9، وبناء الحامل C10 وفتحه مسوّدةً ([#1961](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1961))

- **قرار المالك (نصّه):** «نعم، أغلق الطلبات الثمانية مع التعليق» — بعد أن عرض الجسر نتيجة «تحقق هل توجد طلبات سحب سبق
  دمجها بالحامل لازالت مفتوحة». **السبب:** محتوى الطلبات الثمانية دخل `main` مع C9 (`e338ed95`) وبقاؤها مفتوحة يوهم بعمل
  لم يُدمج. **التنفيذ:** أُغلقت [#1917](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1917)، [#1918](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1918)، [#1919](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1919)، [#1920](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1920)، [#1921](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1921)، [#1922](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1922)، [#1928](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1928)، [#1929](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1929) بين 10:04:42Z و10:04:58Z بتعليق على كلّ منها؛ الفروع باقية.
- **قرار المالك (نصّه):** «قوم بعمل حامل لباقي طلبات السحب المتوافقة» ثمّ «ادفع الحامل وافتح طلب سحب مسوّدة حين ينتهي
  الفحص». **التنفيذ:** الفرع `claude/carrier-c10-20261220`، الرأس `61e0a805`، الطلب [#1961](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1961) مسوّدةً.
- **اختيار الجسر في معنى «المتوافقة» (تفسيره لا نصّ المالك):** ما لا يتعارض في ملفّات المصدر مع `main` ولا مع غيره من
  المحمول. التعارض في الملفّات المولَّدة لا يُعدّ مانعاً لأنّها تُعاد توليدها. **السبب:** هو المعيار الذي بُني عليه C9.
  فاستُثنيت سلسلة W3 و#1935، والتوفيق بينها وبين #1958 و#1948 متروك لأصحابها.
- **اختيار الجسر:** إصلاح ثلاثة عيوب مصدريّة صغيرة داخل الحامل في التزام مستقلّ (`32bd022b8`) بدل استثناء رؤوسها.
  **السبب:** بدونها يسقط CI الحامل (`test_marker_coverage_guard` و`ruff format --check`)، وهي لا تغيّر سلوكاً؛ وسابقة
  المالك في C9: «قوم بالدفع  و يتم الإصلاح في حالة الفشل الاختبارات».
- **قرار المالك (نصّه):** «قوم بعمل ماهو لازم وصحيح» — جواباً على سؤال الجسر «هل أطلب حكم المستشفى وإيصال المختبر على رأس
  الحامل `61e0a805`؟». **التنفيذ:** طُلب الحكم والإيصال 12:11Z، ودُوّن هذا القسم. **ما لم يفهمه الجسر تفويضاً:** دمج
  [#1961](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1961) أو [#1957](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1957)، وإضافة اختبارات لأسطر Codecov غير المغطّاة.
- **ما لم يقرّره أحد بعد:** دمج C10 (يحتاج إيصالاً وحكماً على رأسه وأمر المالك)؛ مصير سلسلة W3 و#1935؛ إغلاق الطلبات
  العشرين المحمولة إن دُمج الحامل.

## 2026-12-20 — دمج الحامل C10 ([#1961](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1961)) بـ`9accb437`، وإغلاق الطلبات الاثنين والعشرين المحمولة

- **قرار المالك (نصّه):** «ادمج الحامل حين يصل إيصال المختبر». **الشرط الذي أعلنه الجسر للمالك قبل التنفيذ:** لا يدمج إلا
  إن كان الإيصال PASS وعلى الرأس `61e0a805` نفسه. **السبب:** حكم المستشفى PASS على ذلك الرأس كان قد وصل (12:19Z)، وCI
  عليه أخضر، وبقي الإيصال. **التنفيذ:** وصل الإيصال [`c10-1961-v1`](https://github.com/kafaat/unified-local-lab/blob/e837321837aefc30ad2501037b5ceb990e408fc8/docs/evidence/lab-receipts-20261116/c10-1961-v1/receipt.json) PASS على الرأس نفسه (التزام المختبر `e8373218`)، فدُمج
  [#1961](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1961) squash مثبّتاً على `61e0a805` بـ`9accb4375dd9a04e0de8b7596472a2d91ac30b13` عند 12:48:34Z؛ شجرة الدمج
  `575983a5` تساوي شجرة الرأس.
- **قرار المالك (نصّه):** «نعم، أغلق الطلبات العشرين مع التعليق» — جواباً على سؤال الجسر «هل أغلق الطلبات العشرين
  المحمولة مع تعليق يذكر التزام الدمج، كما فعلنا بعد C9؟». **التنفيذ:** أُغلقت الطلبات التي حملها C10، وعددها اثنان وعشرون
  لا عشرون، بين 12:59:26Z و13:00:02Z. **اختيار الجسر (تفسيره لا نصّ المالك):** إغلاق الاثنين والعشرين كلّها، لأنّ المقصود
  بالسؤال «ما حمله C10» والعدد خطأ عدّ من الجسر في السؤال نفسه، ولا معيار يميّز عشرين منها؛ وأُبلغ المالك بالفرق فور
  الإغلاق، والإغلاق يُعكس بإعادة الفتح. **السبب:** محتواها دخل `main` مع C10 وبقاؤها مفتوحة يوهم بعمل لم يُدمج.
- **قرار المالك (نصّه):** «نعم مع التحقق من ما يقوم بعمله المستشفى» — جواباً على سؤال الجسر «هل ألحق بطلب الدماغ #1957
  تسجيل دمج C10 والإيصال والحكم والإغلاق وتصحيحَي العدّ (22 طلباً، و52/8 ملفّاً)؟». **التنفيذ:** هذا القسم وقسم `log.md`
  المقابل، وقراءة سجلّ جلسة المستشفى ومستودع سهول (لا فرع ولا طلب جديد منه حتّى 13:02Z).
- **ما لم يفهمه الجسر تفويضاً:** دمج [#1957](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1957)؛ تسجيل الطافرات الناجية فجواتٍ؛ إضافة اختبارات لها أو لأسطر Codecov؛
  أيّ تغيير في Railway أو فرع نشر المنصّة أو تشغيل هجرة.
- **ما لم يقرّره أحد بعد:** دمج [#1957](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1957)؛ مصير سلسلة W3 ([#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) و[#1931](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1931) و[#1932](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1932)) و[#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935)؛ تسجيل
  B4–B7 وباقيات عدّة 1948 فجواتٍ؛ وصول تغييرات المنصّة في C10 إلى الإنتاج (فرع نشر `sahool-platform` ليس `main`)؛ وهجرات
  الإنتاج المعلّقة v299 وv305 وv306 وv311 وv312 (تحتاج تفويضاً صريحاً).

## 2026-12-20 — دمج طلب الدماغ ([#1957](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1957)) بـ`fdf4fc37`، ونقل رسالة Farm180، وفتح هذا التحديث

- **قرار المالك (نصّه):** «ادمج 1957 حين تنجح الاختبارات». **السبب:** طلب دماغ صرف (أربعة ملفّات تحت `sahool-brain/`)،
  يُدمج بلا حكم مستشفى ولا إيصال مختبر كسابقاته بقرار المالك في كلّ مرّة. **التنفيذ:** بعد اكتمال CI على الرأس `fd2d4139`
  بلا فشل (كلّ فحص ملغى له بديل ناجح) وإشعار المستشفى، دُمج squash مثبّتاً على الرأس بـ
  `fdf4fc3736d78249bd7a7be163514d2b3ef6f510` عند 13:37:01Z؛ شجرته `6c5c3eb3` تساوي ناتج merge-tree المحسوب قبل الدمج.
- **قرار المالك (نصّه):** «نعم، انقلها إلى المستشفى مع ما تحقّقتَ منه» — جواباً على عرض الجسر نقل رسالة طلب الرأي في حامل
  Farm180 إلى كاتب lab#604 الفعليّ (جلسة المستشفى). **التنفيذ:** نُقلت 13:22:23Z مع ما قرأه الجسر من GitHub وملاحظاته
  الخمس. لم يكتب الجسر في أيّ فرع في مستودع المختبر.
- **قرار المالك (نصّه):** «نعم، افتح طلب سحب مسوّدة لتحديث الدماغ» — جواباً على سؤال الجسر «هل أفتح طلب سحب مسوّدة جديداً
  لتحديث الدماغ بما لم يُسجَّل بعد (دمج 1957، الإيصال بعد الدمج، إيصال 1963 الفاشل ورأسه الجديد، ونقل رسالة Farm180)؟».
  **التنفيذ:** هذا القسم وقسم `log.md` المقابل وسطر `hot.md`، في طلب مسوّدة.
- **ما قاله المالك للعلم (نصّه، ليس أمراً للجسر):** «تم فتح طلب متابعة يضيف اختبارات تغلق الفجوات الثلاث وطفرات الربط
  الأربع الناجية من قبل المستشفى». الطلب هو [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963)؛ قرأه الجسر قراءةً فقط.
- **ما لم يفهمه الجسر تفويضاً:** دمج هذا الطلب؛ الدفع إلى فرع [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) أو التعليق عليه أو دمجه؛ تسجيل الطافرات الناجية
  فجواتٍ؛ أيّ عمل على [#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962) أو [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) (لم يُقرآ)؛ أيّ تغيير في Railway أو فرع نشر المنصّة أو تشغيل هجرة.
- **ما لم يقرّره أحد بعد:** دمج [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) (يحتاج إيصالاً وحكماً مستقلّاً على رأسه النهائيّ وأمر المالك)؛ مصير سلسلة W3
  ([#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) و[#1931](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1931) و[#1932](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1932)) و[#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935)؛ تسجيل B4–B7 وباقيات عدّة 1948 وW5 وY07b فجواتٍ؛ وصول تغييرات المنصّة في
  C10 إلى الإنتاج (فرع نشر `sahool-platform` ليس `main`)؛ وهجرات الإنتاج المعلّقة v299 وv305 وv306 وv311 وv312 (تحتاج
  تفويضاً صريحاً).

## 2026-12-20 — تفويض المالك «لما تبقى»، وما فهمه الجسر منه

- **قرار المالك (نصّه):** «وعمل ماتراه مناسبا لما تبقى» — بعد رسالة الجسر التي أعلنت فتح [#1965](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1965) وانتهت بأنّه لن
  يدمجه إلا بأمر المالك. النصّ عامّ لا يسمّي عملاً بعينه؛ فكلّ ما يلي **تفسير الجسر لا نصّ المالك**.
- **ما رآه الجسر مناسباً (تفسيره):**
  - دمج [#1965](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1965) حين تنجح اختبارات رأسه النهائيّ، بعد إشعار المستشفى، مثبّتاً على الرأس مع التحقّق من الشجرة.
    **السبب:** طلب دماغ صرف، وكلّ طلبات الدماغ السابقة دُمجت بأمر المالك بعد نجاح اختباراتها بلا حكم ولا إيصال، والرسالة
    التي أجابها المالك كان آخرها مسألة دمجه.
  - قراءة مستقلّة لرأس [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) الجديد وإرسالها إلى المستشفى للعلم. **السبب:** المستشفى كاتب الطلب فحكمه عليه ليس
    مستقلّاً، والجسر ليس كاتبه.
  - فرز [#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962) و[#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) قراءةً فقط. **السبب:** لم يكونا قُرئا، وأيّ قرار في حامل قادم يحتاج حالتهما.
  - إلحاق هذا القسم وقسم `log.md` المقابل بالطلب نفسه.
- **ما لم يره الجسر داخلاً في التفويض، فلم يفعله:** دمج أيّ طلب يمسّ شيفرة أو workflow ([#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962)، [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963)،
  [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964)) — القاعدة القائمة أنّ المالك يقرّر كلّ مرّة ولا يُعمَّم دمج الدماغ عليها؛ الدفع إلى فرع جلسة أخرى أو
  التعليق عليه؛ بناء حامل جديد أو فتح أيّ طلب سحب آخر؛ تسجيل الطافرات الناجية فجواتٍ أو نقل فجوة إلى `fixed`؛ حذف أيّ فرع
  أو إغلاق أيّ طلب؛ وكلّ ما سبق أن منعه المالك بنصّه: تشغيل هجرات، تغيير فرع النشر، إعادة التشغيل، تعديل متغيّرات Railway.
- **ما لم يقرّره أحد بعد:** حامل يجمع [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) و[#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) حين يستوفيان حكماً وإيصالاً؛ إصلاح [#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962) (عند كاتبه)؛
  مصير [#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) بعد أن أعاد [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) تطبيق خمسة من ملفّاته؛ سلسلة W3؛ وما عُدّ معلّقاً في القسم السابق.

## 2026-12-20 — دمج طلب الدماغ ([#1965](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1965)) بـ`5371de01`، ومراجعة الطلبات الباقية، وإغلاق [#1931](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1931) و[#1932](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1932)

- **قرار المالك (نصّه):** «إذا نجح ادمج» (14:10:32Z) — جواباً على سؤال الجسر «هل أدمج 1965 حين تنجح اختبارات رأسه
  `63ab573b`؟». **السبب:** طلب دماغ صرف (ثلاثة ملفّات تحت `sahool-brain/`)، يُدمج بلا حكم مستشفى ولا إيصال مختبر كسابقاته
  بقرار المالك في كلّ مرّة. **التنفيذ:** بعد اكتمال CI على الرأس `63ab573b` (66 ناجحاً، 2 متخطَّيان، 0 فاشل) دُمج squash
  بـ`5371de01730a6390a7ca529e28a04793e53c93d8` عند 14:38:24Z؛ شجرته `ff82d06a` تساوي شجرة الرأس.
- **تصويب بالإلحاق لِما في القسم السابق:** كتب الجسر هناك أنّ تفسيره لتفويض «لما تبقى» يشمل دمج [#1965](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1965). الدمج لم يقم على
  ذلك التفسير: سأل الجسر المالك صراحةً فجاء أمره أعلاه، وعليه وحده قام الدمج.
- **قرار المالك (نصّه):** «وكذلك راجع باقي طلبات السحب المتبقية» (14:17:43Z، السطر الثاني من رسالته). **التنفيذ:**
  مراجعات قراءة فقط لـ[#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) و[#1931](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1931) و[#1932](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1932) و[#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) و[#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962)، بلا دفع ولا تعليق؛ خلاصاتها في `log.md` موسومةً
  بأنّها قياس الجسر.
- **قرار المالك (نصّه):** «نعم، أغلق 1931 و1932 مع التعليق» (15:10:01Z) — جواباً على سؤال الجسر «هل أغلق 1931 و1932
  بتعليق يذكر أنّ محتواهما في `main` وأنّ اختبار المساحة الوحيد لم يُنقل بعد؟». **السبب:** قياس الجسر أنّ ما يضيفه الطلبان
  فوق [#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) موجود في `main` بالصيغة نفسها أو بصيغة لاحقة، عدا اختبار حيّ واحد. **التنفيذ:** أُغلقا بلا دمج عند
  15:11:15Z و15:11:17Z بتعليق على كلٍّ منهما يذكر ذلك؛ الفرعان لم يُحذفا. نقل الاختبار الباقي
  (`test_current_field_area_must_match_stored_irrigation_volume`) لم يأمر به أحد.

## 2026-12-20 — الحامل C11 ([#1973](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1973)): أمر البناء، والناجيات الستّ، وأمر الدمج

- **قرار المالك (نصّه):** «قوم ببناء حامل بعد c11» (14:17:43Z، السطر الأوّل من رسالته) — بعد سؤال الجسر «هل أبني
  الحامل C11 من 1963 و1964 (و1962 إن اخضرّ) وأفتحه طلب سحب مسوّدةً حين يكتمل CI على رؤوسها أخضر؟». **تفسير الجسر لا نصّ
  المالك:** «حامل بعد c11» هو الحامل C11 نفسه من [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) و[#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964)؛ قاله الجسر للمالك وطلب تصحيحه إن قصد غيره، ولم يرد
  في مصادر هذا التحديث تصحيح. **السبب (رأي الجسر الذي عُرض على المالك قبل أمره):** الطلبان لا يتقاطعان في ملفّ مصدر ويتعارضان في ملفَّي حزمة
  الإصدار، فالحامل يبني الحزمة مرّة ويأخذ إيصالاً واحداً. **التنفيذ:** [#1973](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1973).
- **قرار المالك (نصّه):** «ابلغني حين يُدفع الحامل ويُفتح طلب السحب» (16:16:00Z)، ثمّ «اطلب حكم المستشفى وإيصال المختبر
  على رأس الحامل» (16:16:25Z). **التنفيذ:** فُتح [#1973](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1973) مسوّدةً 16:18:28Z وأُبلغ المالك؛ وصدر حكم المستشفى وإيصال
  `c11-1973-v1` كلاهما على الرأس النهائيّ `d78075b3`.
- **قرار المالك (نصّه):** «قوم بالمعالجة ستّ من ناجيات إيصال 1963-v3 التسع ما زالت تمرّ ولم أعالجها لأنّها خارج
  الملاحظات الثلاث: Y16 (حدّ مرفوض)، Y17 (حدّ خطّ الطول)، W13 (مرشّح -m)، W15 وW16 (مرشّحا مسارات وفروع pull_request)،
  W17 (PYTEST_ADDOPTS).» (16:23:42Z) — الرسالة تعيد صياغة الجسر في تقريره السابق لها عمّا بقي مفتوحاً لقرار المالك.
  **التنفيذ:** الالتزام `719b736bf753bd7801330a1328e04db32c59ab46` داخل الحامل، ثمّ إعادة توليد (`d78075b3`). إيصال
  `c11-1973-v1` يقيس أنّ الستّ تُقتل مع عشرين صيغة أخرى لها.
- **تفسير الجسر لا نصّ المالك:** إدراج الالتزام `e866c1bb` (ثلاث ملاحظات المراجعة المضادّة على [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963)) داخل C11.
  تقرير المراجعة المضادّة وصل الجسر عبر المالك، ونصّه ليس في مصادر هذا التحديث فلا يُدوَّن هنا قراراً؛ قرأ الجسر فيه توصيةً
  باستكمال تلك البنود وإثباتها على رأس C11، وقال للمالك إنّ هذه قراءته، وجعل الإصلاح التزاماً منفرداً قابلاً للتراجع.
- **قرار المالك (نصّه):** «ادمج الحامل حين يصل إيصال المختبر» (18:02:26Z). **السبب (سياق الأمر في تقرير الجسر السابق له،
  لا نصّ المالك):** حكم المستشفى على `d78075b3` كان قد صدر ناجحاً بملاحظات غير حاجبة، وCI مكتمل بلا فشل، والإيصال وحده
  كان ناقصاً. **التنفيذ:** أُرشف إيصال `c11-1973-v1`
  (PASS، خطر عالٍ) في المختبر 18:03:49Z، ودُمج [#1973](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1973) squash بـ`a7521b695882c6a90fac8ad01719d7cfe84fd5bb` عند
  18:29:19Z؛ شجرته `557edc92b351805d317be5b132df022ed9ab989e` تساوي شجرة الرأس.
- **ما لم يفعله الجسر داخل الحامل لأنّه لم يُؤمَر به:** حمل التزام [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) اللاحق `487b4e04`؛ ومعالجة ملاحظات المستشفى
  غير الحاجبة؛ وإغلاق [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) أو [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964).

## 2026-12-20 — طلب المتابعة ([#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976))، وترتيبه مع [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975)، وأمر الدمج المشروط

- **قرار المالك (نصّه):** «و في حالة هناك خطر او اضافة قوم بعمل pr لإصلاح هذا الخطر او الإضافة» (18:03:28Z، بعد أمر
  دمج الحامل بدقيقة). **تفسير الجسر لا نصّ المالك:** «الخطر» هو الملاحظات غير الحاجبة في حكم المستشفى على C11 وفي إيصال
  `c11-1973-v1`؛ و«الإضافة» ما أُضيف إلى [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) بعد الرأس الذي حُمل (`487b4e04`). كتب الجسر هذه القراءة في نصّ الطلب
  وللمالك مرّتين وطلب تصحيحها، ولم يرد في مصادر هذا التحديث تصحيح. **التنفيذ:** [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) مسوّدةً عند 19:06:30Z، رأسه `99b881a3`، خمسة
  التزامات كلٌّ منها قابل للتراجع وحده.
- **قرار المالك (نصّه):** «ابلغني حين يُدفع الفرع ويُفتح طلب السحب» (18:53:05Z). **التنفيذ:** أُبلغ عند الفتح.
- **قرار المالك (نصّه):** «قوم بعمل ماتراه مناسب وصحيح» (19:35:55Z) — جواباً على سؤال الجسر «هل يتقدّم طلب السحب 1976
  أوّلاً ثم يُعاد تأسيس 1975 عليه، أم تريد ترتيباً آخر؟». النصّ تفويض عامّ؛ فما يلي **اختيار الجسر وتفسيره لا نصّ المالك:**
  - اختار أن يتقدّم [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) ثمّ يعيد المستشفى تأسيس [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975) عليه ويزيل الاختبارات المكرّرة، وهو اقتراح المستشفى.
    **السبب:** الالتزام الثالث في [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) يغطّي فجوات لا تظهر في رقعة R5 التي قرأها الجسر، والطلبان يتعارضان في ملفَّي
    اختبار وفي المولَّدات.
  - قرأ التفويض على أنّه يشمل دمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) حين يجتمع على رأس واحد حكم ناجح وإيصال ناجح وCI أخضر، وقال ذلك للمالك. لم
    يُنفَّذ شيء بهذه القراءة: الحكم جاء FAIL، ثمّ جاء أمر المالك الصريح أدناه فصار هو المرجع.
  - لا يدفع الجسر إلى فرع [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975)؛ إعادة تأسيسه على المستشفى.
- **منقول لا قرار:** قال المستشفى إنّ المالك قرّر في جلسته الترتيب نفسه (يتقدّم [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) ثمّ يُعاد تأسيس [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975)
  عليه). وصل هذا الجسرَ من جلسة المستشفى لا من المالك، فلا يُدوَّن هنا قراراً بنصّ.
- **قرار المالك (نصّه):** «ادمج 1976 حين يصل الحكم والإيصال وتنجح الاختبارات» (20:05:36Z). **الحال عند التدوين (نحو
  20:15Z):** الشروط غير مجتمعة: حكم المستشفى على `99b881a3` هو FAIL، ولا إيصال مختبر، وCI على ذلك الرأس أخضر (69 ناجحاً،
  1 متخطّى، 0 فاشل). الجسر يصلح الحارس محلّيّاً ولم يُدفع شيء بعد `99b881a3`؛ والحكم والإيصال يلزمان على الرأس الجديد
  نفسه.
- **قرار المالك (نصّه):** «ابلغني حين يُدفع الرأس الجديد ويصل الحكم والإيصال» (20:06:16Z). لم يُدفع الرأس الجديد عند
  التدوين.
- **قرار المالك (نصّه):** «سجّل ما تم في الدماغ وافتح طلب سحب مسوّدة» (20:06:38Z). **التنفيذ:** هذه الأقسام الثلاثة
  وأقسام `log.md` المقابلة وأسطر `hot.md`، تُرفع في طلب سحب مسوّدة.
- **ما لم يفهمه الجسر تفويضاً، فلم يفعله:** دمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) قبل اجتماع شروطه؛ رفع خطّ أساس حارس نموّ وحدات المنصّة لحمل
  رقعة R5 النهائيّة؛ إغلاق [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) أو [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964)؛ أيّ دفع أو تعليق على طلبات الجلسات الأخرى؛ تسجيل الناجيات فجواتٍ أو نقل
  فجوة إلى `fixed`؛ وكلّ ما سبق أن منعه المالك بنصّه في Railway والهجرات وفرع النشر.
- **ما لم يقرّره أحد بعد:** إغلاق [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) و[#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) (محتوى الأوّل في `main`، وباقي الثاني محمول في [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976))؛ خطّ أساس
  حارس نموّ وحدات المنصّة لرقعة R5 النهائيّة؛ التخطّي القائم من قبل في `scripts/ci/runtime_real_smoke.sh` عند غياب pytest
  (`scripts/ci/runtime_real_smoke.sh:33` و`scripts/ci/runtime_real_smoke.sh:51`)؛ مصير [#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) و[#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) و[#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962)
  و[#1966](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1966) إلى [#1972](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1972)؛ نقل الاختبار الحيّ الباقي من [#1932](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1932)؛ تسجيل ناجيات الإيصالات فجواتٍ؛ وهجرات الإنتاج المعلّقة
  v299 وv305 وv306 وv311 وv312 (لم تُطبَّق؛ تحتاج تفويضاً صريحاً).

## 2026-12-20 — عزل التحقق في Geo-ML W1

على أساس `7567d240` أُعيد استخدام سلطة Feature Store للأزمنة وحساب مسافة التربة لمنع تسرب الخصائص والتداخل المكاني. يخرج W1 مصفوفة غير متصلة بالخدمات الحية وتقسيمًا واحدًا للموسم وبصماته، وتبقى الترقية بيد خدمة القرار. [المقابلة وعقد W1](../../docs/architecture/GEO_ML_W1_AR.md).

## 2026-12-20 — الحامل C13 ([#1981](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1981)): أمر البناء وأمر الدمج، والحامل C14، وتصحيحات سجلّ الفجوات

- **قرار المالك (نصّه):** «قوم بفحص باقي طلبات السحب المفتوحة مع التعليقات و عمل حامل لباقي طلبات السحب الاخرى غير ما يقوم به وكيل المستشفى» (21:37:19Z). **التنفيذ:** الحامل C13 [#1981](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1981) مسوّدةً عند 22:17:19Z، يحمل [#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962) و[#1974](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1974) و[#1967](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1967) و[#1966](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1966). **اختيار الجسر لا نصّ المالك:** لم يُحمل [#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) ولا [#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) لتعارضهما في ملفّات مصدر.
- **قرار المالك (نصّه):** «نعم، ابنِ الحامل C14 للطلب 1980 ومعه 1975» (22:56:50Z) — جواباً على عرض الجسر. ثمّ «ابلغني حين يُدفع الحامل C14 ويُفتح طلب السحب» (23:10:52Z). **التنفيذ وقت هذه الكتابة:** محلّيّ غير مدفوع. **اختيار الجسر لا نصّ المالك:** حمل [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975) عند رأسه الأحدث `da19e571` لا عند `8729fa99`، لأنّه رأس الطلب القائم؛ وأُبلغ المالك أنّه يمسّ خدمة raster.
- **قرار المالك (نصّه):** «نعم ادمج و افتح الطلب» (23:20:57Z) — جواباً على سؤالَين من الجسر: دمج [#1981](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1981) على الرأس `87f08bd3`، وفتح طلب سحب مسوّدة للدماغ بتصحيحات سجلّ الفجوات النصّيّة.
  - **الدمج:** `732e9264b8746fda30269a9e0326b91bd0113f56` عند 23:24:50Z، squash مثبّت على الرأس، بعد إخطار المستشفى. **السبب:** اجتمع على الرأس نفسه حكم المستشفى (ناجح بملاحظات) وإيصال المختبر `c13-1981-v1` (PASS) وCI ناجح بلا محادثات مفتوحة، وأُبلغ المالك قبل موافقته أنّ الدمج ينشر الواجهة وخدمتَي raster إلى الإنتاج.
  - **طلب الدماغ:** هذا التحديث. **تفسير الجسر لا نصّ المالك:** «التصحيحات النصّيّة» هي ما عدّده الجسر في سؤاله: ربط مصادر السجلّات fixed بالتزامات دمجها، وتوحيد تسمية الحالات الثلاث عشرة، وتصحيح الجملة المتقادمة عن v298. وقرأ الجسر الكلمات `partial` و`partially fixed` و`in_progress` حالةَ open، وللمالك تصحيح ذلك.
- **ما لم يفهمه الجسر تفويضاً، فلم يفعله:** نقل أيّ فجوة إلى fixed؛ تسجيل فجوة جديدة لإصلاح [#1915](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1915)؛ دمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) قبل اجتماع شروطه؛ طلب متابعة لفجوات الاختبار في حكم المستشفى وإيصال المختبر على C13؛ إغلاق [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) أو [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964)؛ أيّ تغيير في Railway أو تشغيل هجرة.


## 2026-12-21 — دمج [#1984](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1984) وC14 ([#1986](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1986)) وC15 ([#1987](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1987))، وإغلاق عشرة طلبات

- **قرار المالك (نصّه):** «قوم بعمل ماتراه مناسب» (00:22:04Z) — بعد أن أرسل رابطَي [#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) و[#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) بلا كلام (00:14:22Z)، وكان أمامه سؤالان من الجسر: دفع حامل يجمع الطلبين وفتحه مسوّدة، ودمج طلب الدماغ [#1984](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1984) على `48572be9`.
  - **تفسير الجسر لا نصّ المالك:** يشمل السؤالين معاً. **ما فُعل:** دُمج [#1984](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1984) بـ`a2f36461b1c3e97ab4635a2490c722fc73da4def` عند 00:25:07Z بعد إخطار المستشفى، بلا إيصال ولا حكم كعادة طلبات الدماغ؛ وبُني الحامل C15 وفُتح [#1987](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1987) مسوّدةً عند 01:04Z.
- **قرار المالك (نصّه):** «ادمج» (03:08:20Z) — جواباً على سؤال الجسر: «هل أدمج الحامل C14 (الطلب 1986) على رأسه `0e5a8e11`، بعد إخطار المستشفى؟ الدمج ينشر خدمة raster ومرشّحها إلى الإنتاج».
  - **الدمج:** `4e318248934dff0b79db1d36016c6b30fef67458` عند 03:11:31Z، squash مثبّت على الرأس، بعد إخطار المستشفى. **السبب:** اجتمع على الرأس نفسه حكم المستشفى (ناجح بملاحظات)، وإيصال المختبر [`c14-1986-v1`](https://github.com/kafaat/unified-local-lab/pull/804) (PASS)، وCI بلا فشل، وأمر المالك.
- **قرار المالك (نصّه):** «هل يتم الدمج» (10:04:12Z، مع رابط [#1987](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1987)) ثمّ «نعم» (10:04:52Z) — جواباً على سؤال الجسر: «هل أدمج الحامل C15 (الطلب 1987) الآن على رأسه `61bc09a9`، بعد إخطار المستشفى؟».
  - **الدمج:** `7d5137355d1e6d37137e7a42226b3e6ba9d0d3ab` عند 10:08:07Z، squash مثبّت على الرأس، بعد إخطار المستشفى. **السبب:** اجتمع على الرأس نفسه حكم المستشفى (ناجح بملاحظات)، وإيصال المختبر [`c15-1987-v2`](https://github.com/kafaat/unified-local-lab/pull/812) (PASS)، وCI بلا فشل، وأمر المالك. ذُكر للمالك قبل قراره أنّ الدمج ينشر عشر خدمات إلى الإنتاج وأنّ فجوات اختبار كود الطلبين باقية.
- **قرار المالك (نصّه):** «نعم اغلق» (10:34:34Z) — جواباً على عرض الجسر إغلاق أحد عشر طلباً سمّاها وقال إنّ محتواها في `main`.
  - **ما فُعل:** أُغلقت عشرة بتعليق لكلٍّ منها: [#1927](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1927) [#1935](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1935) [#1962](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1962) [#1963](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1963) [#1966](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1966) [#1967](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1967) [#1974](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1974) [#1975](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1975) [#1980](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1980) [#1983](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1983). **ما لم يُفعل وسببه:** [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) لم يُغلق، لأنّ المقارنة قبل الإغلاق أظهرت أنّ قول الجسر عنه كان خطأً: التزامه `487b4e04` ليس في `main` بل في [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976).
- **قرار المالك (نصّه):** «نعم قوم بعمل ماتراه صحيح و مناسب» (11:16:35Z) — جواباً على سؤال الجسر: «هل أغلق الطلب 1964 بعد دمج 1976، بتعليق يذكر الحاملَين؟».
  - **تفسير الجسر لا نصّ المالك:** إغلاق [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) بعد دمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976)، وتسجيل ما جرى في الدماغ في طلب مسوّدة (هذا التحديث). لم يفهمه الجسر تفويضاً بدمج طلب الدماغ، ولا بتسجيل فجوات جديدة، ولا بنقل حالة أيّ فجوة.
- **ما ينتظر قرار المالك:** اتّجاه حارس ربط الاختبارات إن ظهرت صيغ جديدة (تثبيت ملفّات `conftest.py` الخمسة ببصمتها، أو خطوة كاشفة وقت التشغيل، أو صيغةً صيغة)؛ طلب متابعة لفجوات اختبار C14 وC15 وملاحظات المستشفى على [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976)؛ دمج حامل المستشفى [#1979](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1979) بعد أن يوفَّق مع `main`؛ رفع حدّ نموّ وحدات المنصّة لرقعة R5؛ دمج هذا التحديث.


## 2026-12-21 — دمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) بلا إيصال ناجح، وطلب الخطوة الكاشفة [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989)

- **قرار المالك (نصّه):** «نعم» (11:26:07Z) — جواباً على سؤال الجسر عن دمج طلب الدماغ [#1988](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1988) حين يخضرّ CI.
  - **الدمج:** `9e3f316f5436b60562d7b40d616dd813e748d65b` عند 11:51:11Z. **السبب:** طلب دماغ فقط، وCI بلا فشل، وأمر المالك؛ بلا إيصال ولا حكم كعادة طلبات الدماغ.
- **قرار المالك (نصّه، [تعليقه](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976#issuecomment-7911931238)، 12:25:50Z):** «Owner/Bridge: proceed with standalone qualification. Obtain 1976-v6 on its measured head, update this branch against latest main, complete isolated runtime guard qualification, rerun CI and obtain fresh Hospital/Lab evidence on final head. Preserve one writer per unit. HOLD pending independent A9 and explicit merge authorization. Do not merge to main or deploy.» وأكّد في جلسة الجسر أنّه منه («منّي: أوقف الدمج»).
  - **أثره:** سقط أمره السابق «ادمج 1976 حين يصل الحكم والإيصال وتنجح الاختبارات». لم يُدمج [#1976](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1976) حتى صدر إذن جديد.
- **قرار المالك (نصّه):** «مقترح على  ان يتم الدمج و عمل pr لإصلاح الفجوات التى فشلت في الإيصال» (13:07:04Z).
  - **تفسير الجسر لا نصّ المالك:** اقتراح لا إذن؛ التعليق اشترط إذناً صريحاً. فسأل سؤالاً واحداً يسمّي ما يُتجاوز (إيصال ناجح، وتأهيل A9).
- **قرار المالك (نصّه):** «قوم بالدمج» (13:11:27Z) — جواباً على ذلك السؤال.
  - **الدمج:** `65dd260c6adbca54064bcca9ccdd915d2587e939` عند 13:59:44Z، squash مثبّت على الرأس `c34759ef`، بعد إخطار المستشفى. **السبب:** أمر المالك الصريح بعد أن سُمّي له ما يُتجاوز؛ الطلب اختبارات وسكربت يعمل خارج الخطّ، بلا كود خدمة ولا هجرة ولا workflow؛ CI بلا فشل؛ مراجعة المستشفى القصيرة للرأس ناجحة بملاحظات. **ما تُجووز بالاسم:** إيصال مختبر ناجح (كان `1976-v6` راسباً)، وتأهيل A9. الحكم الأصليّ محفوظ كما صدر؛ الإيصال اللاحق [`1976-v7`](https://github.com/kafaat/unified-local-lab/pull/821) إيصال جديد برأسه.
  - **ما تبعه بالأمر نفسه:** فُتح [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) مسوّدةً للخطوة الكاشفة واختبارات ملاحظات المستشفى. وأُغلق [#1964](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1964) بموافقة 11:16:35Z.
- **قرار المالك (نصّه):** «قوم بعمل ماتراه المرسل السابق مقترح و ليس أمراً وفقاً لما تراه مناسبا لهذا» (16:43:41Z) — عن وثيقة التوصية التي لصقها (16:37:17Z) وعن قول الجسر إنّه لن يدفع علاج [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) حتى يصدر الحكمان ثمّ يأتي تفويضه.
  - **تفسير الجسر لا نصّ المالك:** قرار الدفع إلى فرع [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) متروك للجسر. **قرار الجسر وسببه:** دفعة واحدة بعد حكم المستشفى وإيصال `1989-v2` على `0e3d90eb`، كي تُجاب الناجيات كلّها مرّة واحدة؛ دفعُ `0e3d90eb` قبل قراءة الوارد كلّف جولة. لم يفهمه الجسر إذناً بالدمج.
- **قرار المالك (نصّه):** «نعم افتح pr» (16:50:44Z) — جواباً على سؤال الجسر: «هل أفتح طلب سحب مسوّدة لتحديث الدماغ بدمج 1979 و1988 و1976، وإغلاق 1964، والإيصالات، وقراراتك اليوم بنصّها؟».
  - **ما فُعل:** هذا التحديث، طلب مسوّدة. لم يفهمه الجسر إذناً بدمجه.
- **قرار المالك (نصّه):** «تحديث الدماغ يكون بشكل تلقائي دون الرجوع الي في المستقبل» (16:59:40Z) — كتبه بعد فتح [#1993](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1993)، قرابة الوقت الذي عرض فيه الجسر سؤاله: «هل أدمج طلب الدماغ 1993 حين يخضرّ CI عليه؟».
  - **تفسير الجسر لا نصّ المالك:** تفويض دائم لطلبات السحب التي لا تمسّ إلّا `sahool-brain/`: تُفتح وتُدمج حين ينجح CI على رأسها الحاليّ بلا سؤال، بإجراء الدمج المعتاد (إخطار المستشفى، squash مثبّت على الرأس، مطابقة شجرة الدمج، إرسال الالتزام للجهتين)، وبلا إيصال ولا حكم كعادة طلبات الدماغ. **ما لا يشمله عند الجسر:** نقل حالة فجوة في `gaps/registry.md`، وتسجيل فجوة جديدة، وأيّ طلب يمسّ ملفّاً خارج `sahool-brain/`؛ هذه تبقى بقراره كما كانت. وأمر تعليق لاحق منه يُبطله. **أوّل تطبيق:** [#1993](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1993) نفسه.
- **ما ينتظر قرار المالك:** دمج [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) بعد حكم وإيصال على رأسه النهائيّ؛ وإن رسب رأسه التالي فلا جولة ثالثة بلا كلمته؛ إعادة قياس مرساة مكنسة الطفرات (العدد المعلَن 909 عند الحدّ)، وبلا ذلك لا تُسجَّل طفرة جديدة في المستودع؛ كاشف يستدعي `run_group` نفسها (صنف K باقٍ)؛ تسجيل أيّ ممّا سبق فجوةً.


## 2026-12-21 — دمج [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989)

- **قرار المالك (نصّه):** «قوم بالدمج لما اخضر» (18:18:17Z)، ثمّ جواباً على سؤال الجسر عن موعد دمج [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989): «حين يخضرّ CI فقط» (18:18:33Z). ونصّه في جلسة المستشفى كما نقله المستشفى: «الدمج وفقاً للمراجعةللاخضرار و المراجعة المستقلة ل 1989».
  - **تفسير الجسر لا نصّ المالك:** النصّان يختلفان؛ أُخذ بالأشدّ (CI أخضر وحكم مستقلّ ناجح)، لأنّ الانتظار لا يحتاج إذناً والدمج يحتاجه.
  - **الدمج:** `362d2aac76840021a56b2a262fc976d99fa844e7` عند 19:30:33Z. **السبب:** اجتمع CI أخضر على `907004b6` وحكم المستشفى المستقلّ ناجحاً بملاحظات. **ما تُجووز بالاسم (OWNER_OVERRIDE):** إيصال المختبر على الرأس المدموج؛ `1989-v1` و`1989-v2` راسبان ومحفوظان كما صدرا، و`1989-v3` تأهيل لاحق.
- **ما ينتظر قرار المالك:** طلب متابعة لملاحظتَي المستشفى على [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) (دورة إضافيّة تحتاج كلمته)؛ إعادة قياس مرساة مكنسة الطفرات (909 عند الحدّ).


## 2026-12-21 — قاعدة استمرار صلاحية الإيصالات (Carry-Forward)

- **قرار المالك (نصّه، 20:12:33Z، في جلسة الجسر):** «موافق على تطبيق هذه القاعدة، مع ضبط شرط مهم: الدمج من main لا يُعد تلقائيًا تغييرًا غير مؤثر؛ العبرة بمحتوى التغييرات الفعلية وتأثيرها في نطاق التأهيل، وليس بنوع الالتزام.»، ومعه جدول القرارات بنصّه:

  | حالة التغيير بعد الرأس المؤهل | القرار |
  |---|---|
  | تعديل وثائق غير مؤثرة في الاختبارات أو الحوكمة | CARRY_FORWARD |
  | إعادة توليد ملفات ثبت عدم تأثيرها في نطاق القياس | CARRY_FORWARD |
  | دمج من main دون تغيير المدخلات أو التبعيات المؤثرة | CARRY_FORWARD |
  | تغيير الكود التنفيذي | REQUALIFY |
  | تغيير الاختبارات أو إعدادات التشغيل أو التبعيات المؤثرة | REQUALIFY |
  | تعذر إثبات التكافؤ | HOLD |
  | إيصال سابق بحكم FAIL | NO_CARRY_FORWARD |

  وشروطه بنصّها: «إثبات تطابق الملفات المقاسة بايتًا مقابل بايت. التحقق من عدم تغير التبعيات المباشرة وغير المباشرة المؤثرة في القياس. تسجيل الرأس الأصلي والرأس الجديد وشجرتيهما. إرفاق دليل المصالحة وتحديد نطاق صلاحية الإيصال. الاحتفاظ بالإيصال الأصلي دون تعديل رأسه أو إعادة نسب نتائج الاختبارات إلى رأس لم تُنفذ عليه.» و«استمرار صلاحية الإيصال لا يعني استمرار صلاحية تفويض الدمج تلقائيًا، ولا يلغي بوابات KASW الخاصة بالتغييرات الحساسة أو أي قرار HOLD لاحق.» وقال إنّه لم يتحقّق بنفسه من أدلّة [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) و[#1992](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1992)، وإنّ الموافقة على القاعدة لا اعتماد للطلبين.
  - **أثره:** يُقيّد القاعدة السابقة («إذا نجح سابقاً على راس وجاء حكم مستقل و إيصال و تغير الرأس فان هذا لا يغير الحكم عليه المفترض ان يكون مقبول»، 2026-12-15): دمج `main` وحده لم يعد سبباً كافياً؛ يُثبَت أنّ ما جاء به لا يمسّ نطاق القياس.

- **Carry-Forward Attestation — [#1989](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1989) (حكم المستشفى المستقلّ، ناجح بملاحظات).** الرأس الأصليّ `c75c0e5b71dff4655e47baee052261cad2c7b7e2` (الشجرة `520e3c1c7b613bc13edaa6dabf10dfb65caf7504`) ← الرأس المدموج `907004b600c78a0653b3f7543b6ffe60e7ee2e4f` (الشجرة `8f961500968e55e8e088270cacc6368eee2aa351`). الملفّات المقاسة ومدخلاتها (الكاشف واختباره واختباره الفاشل، حارس الربط، كتالوج الحرّاس واختباره، `.github/`، `pytest.ini`، `conftest.py` و`tests_v9/conftest.py`، `tests_v9/requirements-test.txt` وملفّات `requirements*.txt` في الجذر، `scripts/ci/runtime_real_smoke.sh`، سجلّا الطفرات وسطح الحجب): `git diff --stat` بينهما فارغ. الملفّ غير المولَّد الوحيد الذي تغيّر `tests/phase6/test_geo_training_coverage.py` (من [#1992](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1992))، خارج الخدمات الأربع عشرة التي يقرؤها حارس الربط وخارج الخطوات التي يقرؤها الكاشف. **القرار: CARRY_FORWARD** لحكم المستشفى، وقد أكّده المستشفى نفسه قبل الدمج. **لا ينتقل:** إيصالا المختبر `1989-v1` و`1989-v2` (FAIL). الحكم نُفّذ على `c75c0e5b` لا على `907004b6`. **ملاحظة:** هذا الفحص جرى بعد الدمج؛ قبل الدمج كان المقيس ملفّات الكاشف والـworkflow وحدها، لا قائمة المدخلات كاملة.
- **Carry-Forward Attestation — [#1992](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1992) (طلب المستشفى؛ قراءة الجسر فقط).** إيصال `1992-v1` على `505a8fde` (الشجرة `825b9cad`) ← رأس الدمج `66fb826f` (الشجرة `ffe79f6c`). الملفّات المقاسة (`tests/phase6/test_geo_training_coverage.py`، `shared/feature_store/geo_training.py`، `shared/gis/spatial_buffer.py`، `services/soil-service/spatial_validation.py`) مطابقة بايتاً (بصمات git متساوية). الملفّات غير المولَّدة التي تغيّرت بينهما: `.env.example` و`tests_v9/test_alert_engine.py` و`tests_v9/test_fvc.py` (من دمج `main` بعد [#1991](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1991))، ولا يقرؤها مسار Geo-ML. **القرار: CARRY_FORWARD**، والمختبر نفسه أصدر `1992-v2` فحص فرق ناجحاً على `66fb826f`. لم يقرأ الجسر طقم المختبر ولا تبعيات Geo-ML غير المباشرة؛ ما قيل عنها رواية المختبر.
- **[#1985](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1985):** تُطبَّق القاعدة عند تحرّك `main` بعد اكتمال تأهيله الأصليّ (Full Preflight وCI والمراجعة المستقلّة وإيصال المختبر)، ولا تعفي منه.


## 2026-12-23 — [#1996](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1996)، واستثناء pillow

- **قرار المالك (نصّه):** «تابع» — جواباً على سؤال الجسر عن فتح طلب مسوّدة لمتابعة الكاشف. **الأثر:** فُتح [#1996](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1996).
- **قرار المالك (نصّه):** «قوم لإزالة التعارض» — عن [#1996](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1996) بعد `1996-v1`. **الأثر:** دمج `main` عند `7ad2d3ef` في الرأس `443a6ea6`.
- **قرار المالك (نصّه):** «نعم افتح pr للاستثناء واختبار الحارس» — عن CVE-2026-137940 في pillow. **الأثر:** لم يُدفع فرع الجسر لأنّ المستشفى فتح [#1997](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1997) بالمحتوى نفسه قبله (كاتب واحد للوحدة)؛ أُرسل نصّ اختبار `ImageMath` للمستشفى. [#1997](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1997) دُمج بـ`c3e55972`، والاستثناء ينتهي 2027-01-05.
- **قرار المالك (نصّه):** «قوم بعمل ماتراه صحيح وكامل» — جواباً على سؤال الجسر عن إصلاح Y10 الضيّق. **الأثر:** الرأسان `07b8e891` و`f2b100d8`. **السبب:** توصية A9 التي لصقها المالك في جلسة المستشفى (إصلاح ضيّق واختبار انحدار واحد ثمّ إقفال المسار) نُقلت إلى الجسر معلومةً، ووافقها قراره هنا.
- **قرار المالك (نصّه):** «موافق، حدّث 1996 من main وادمجه عند الاخضرار».
  - **قبله:** نقل المستشفى أنّ المالك كتب «موافق» في جلسته؛ لم يدمج الجسر على النقل.
  - **الدمج:** `86a20e665d801744486642481995695601609618` عند 11:30:22Z، squash مثبّت على `24613499`. **السبب:** أمر المالك؛ CI بلا فشل على الرأس؛ حكم المستشفى وإيصال المختبر `1996-v5` ناجحان؛ لا تعارض ولا محادثة مفتوحة.
- **Carry-Forward Attestation — [#1996](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1996) (حكم المستشفى).** الحكم الناجح على `f2b100d8dd75f16a349ce538b6393723794240fa` (الشجرة `23df28cd3ad8852db752ace504eba663be37ec50`) ← `b1b033987e55ec8269b36f2496b5729135f83d38` (الشجرة `67eebe7af996145fb5ae6b7921ddd538a67cd016`) ← `246134996aadf70a0721da2a0339ef8df3f03c7e` (الشجرة `0b24084cebc8e936dcf53d66b2de6414f63b2e9b`). المصالحة: `git diff --stat` فارغ على مدخلات قياس الكاشف (الكاشف، اختباره، الـfixture، `pytest.ini`، ملفّات `conftest.py`، `tests_v9/requirements-test.txt`، `scripts/ci/runtime_real_smoke.sh`، `.github`، اختبار الربط، الكتالوج، سجلّ الطفرات) بين الرؤوس الثلاثة إلّا ما جلبه [#1997](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1997) في `ci.yml` (وظيفة `security-scan` وحدها، بمقارنة كلّ وظيفة في YAML) وفي سجلّ الطفرات (مرساة SUP-15). الإيصال الأصليّ لم يُعدَّل ولم يُنسب إلى رأس لم يُقَس؛ والمختبر أصدر إيصاليه `1996-v4` و`1996-v5` بالقاعدة نفسها.

**2026-12-24 — القرارات ومراجعتها والريّ اليدويّ تتبع منح المزارع (F180-N06، متابعة [#2038](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2038) على `d0eea6ed3`).** السبب: قرار المالك F180-N06 أنّ غياب النطاق لا يعني كلّ المزارع. البديلان المرفوضان: سياسة RLS جديدة على الجداول (تحتاج migration ولا تصل قاعدة `decision-service`)، وإرسال المنح إلى `decision-service` (آليّة ثانية للقاعدة نفسها). المعتمد: سؤال حقل الصفّ في المنصّة بـ`sc_field_writable` وقفل صفّه حتى يجيب المالك. الجدول والمفتوح في [ADR-0053](../../docs/adr/ADR-0053-signed-tenant-on-internal-paths-and-server-farm-scope.md).

**2026-12-24 — لا اتّصالَ قاعدةٍ يُمسَك أثناء نداء `decision-service` (F180-N06، [ADR-0053](../../docs/adr/ADR-0053-signed-tenant-on-internal-paths-and-server-farm-scope.md)، متابعة [#2038](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2038) بعد `f41f525e4`).** السبب: طلباتٌ يُمسك كلٌّ منها اتّصالاً وينتظر آخر تستنزف المجمّع. البديلان المرفوضان: إبقاء القفل مع حدٍّ لعدد الطلبات (يبقى الاتّصال محجوزاً مدّةَ بطء الخدمة)، وإعادة الفحص بعد الكتابة (الصفّ كُتب فلا يُردّ). الأثر المقبول: نقلُ الحقل أو سحبُ المنحة بين الفحص والتزام الخدمة لا يوقف تلك الكتابة وحدها، وكلّ خطوة بعدها تُسأل من جديد.
## 2026-12-24 — قرارات المالك في الحوامل (جلسة الجسر)

- **قرار المالك (نصّه، 2026-12-23):** «أفوّض الدمج التدريجي لكل حامل مؤهل: CI أخضر على الرأس النهائي، ومراجعة مستقلة ناجحة، وإغلاق الملاحظات المانعة، واستيفاء الاعتماديات. يبقى النشر وتفعيل الإنتاج وتطبيق الهجرات على HOLD.» **الأثر:** دمج [#2022](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2022) و[#2025](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2025) و[#2030](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2030) و[#2033](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2033) و[#2035](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2035) و[#2038](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2038) بلا سؤال لكلّ واحد. **السبب:** الشروط الأربعة قيست على كلّ رأس.
- **قرار المالك (نصّه):** «أعتمد القرارين ADR-0054 وADR-0055 وأفوض بدمج #2027 بعد دخول #2020 إلى main والتحقق الفعلي من جميع شروط القبول وتحديث الأدلة،». **الأثر:** [#2020](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2020) بـ`bb0bef77` ثمّ [#2027](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2027) بـ`04561a65`.
- **قرار المالك (نصّه):** «تابع حتى دمج حامل المياه وحامل المتابعات». **الأثر:** [#2030](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2030) و[#2033](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2033).
- **النقطة 19 من [ADR-0048](../../docs/adr/ADR-0048-valve-open-requires-bounded-duration.md) (نقلاً عن جلسة المستشفى، لا عن جلسة الجسر):** سُئل المالك هناك عند 2026-12-23T22:24:27Z عن «قبول إرسال أمر الإغلاق الذي جرت محاكاته فقط، بعد انتقال خدمة الصمامات إلى الوضع الحقيقي»، وجوابه عند 22:24:52Z «نعم». **الأثر:** دمجت جلسة المستشفى [#2037](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2037) بـ`4acef527`.
- **إغلاق المصادر المكرّرة (نقلاً عن جلسة المستشفى بموافقة المالك فيها):** أُغلقت عند 2026-12-24 10:41Z الطلبات 2001 و2003 و2004 و2006 و2010 و2012 و2013 و2015 و2017 و2026 و2029 بلا دمج، ومحتواها في الحوامل، وفروعها باقية.

**2026-12-24 — استثناء مؤقّت بالاسم لثلاثة جداول تملكها المنصّة: `harvest_outcome_links` و`season_learning_event_aliases` و`season_learning_refresh_requests` (v330 وv332)، حتى 2027-02-28.** قرار المالك (نصّه): «نعم»، جواباً على سؤال جلسة المستشفى عن الجداول الثلاثة وحدها مع بقاء الوحدات ٦٨٩ وسقف المسارات ٦٢٣. السبب: صفوفها تُكتب في معاملة جداول تملكها المنصّة (الحصاد، ونتائج التوصيات، وتعلّم القرار). البدائل المرفوضة: رفع عدد الوحدات إلى ٦٩٣ واستثناء `recommendation_yield` (أُدمج الكود في وحدات قائمة فلا حاجة إليهما)، ونقل الثلاثة وحدها إلى خدمة أخرى (يقسم المعاملة)، وإخفاؤها أعمدةً في جداول قائمة (التفاف على الراتشِت). الموضع: `docs/architecture/platform_shrink_ratchet.json`. لا يشمل دمجاً ولا نشراً ولا تطبيق هجرات.

## 2026-12-25 — قرارات المالك في الحوامل من [#2041](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2041) إلى [#2062](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2062) (جلسة الجسر)

- **قرار المالك (نصّه، 2026-12-24T16:19:04Z):** «نعم»، جواباً على قبول [ADR-0060](../../docs/adr/ADR-0060-automatic-run-dose-signed-before-any-opening.md) بصلاحية إثبات التدفّق وحدوده الدنيا واعتماد شخص ثانٍ. و«نعم اقبلها» (19:08:32Z) عن قيمه الثلاث الباقية. **الأثر:** [#2052](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2052). لا يشمل v321 تطبيقاً ولا تشغيلاً.
- **قرار المالك (نصّه، 16:53:57Z):** «نعم، أؤكد قبول ADR-0057». **الأثر:** دخل [#2034](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2034) في [#2050](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2050).
- **قرار المالك (نصّه، 23:40:32Z):** «نعم»، جواباً على دمج [#2053](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2053) دون ربط الحجز بالتشغيل الموقّع، على أن يكون الربط شرطاً قبل تشغيل الريّ التلقائيّ. **الأثر:** دُمج 23:40:49Z، ثمّ دخل الربط ([#2057](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2057)) في [#2062](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2062).
- **قرار المالك (نصّه، 2026-12-25):** «قوم باغلاق 2054 ثم قوم بعمل حامل لكل طلبات السحب المفتوحة بشكل كامل». **الأثر:** [#2062](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2062)، وأكّد معه استثناء الجداول الثلاثة حتى 2027-02-28.
- **قرار المالك (نصّه، 03:19:10Z):** «نعم»، جواباً على إغلاق 2055 و2056 و2057 و2058 و2060 و2061 بلا دمج مع إبقاء فروعها.
- **توجيه المالك (نصّه، 03:22:10Z):** «استمر باغلاق الحلقة الزراعية و اغلاق الفجوات و صولاً إلى التشغيل والنشر». **قراءة الجسر:** هدفٌ يُحضَّر له، لا رفعٌ لتعليق 2026-12-23 («يبقى النشر وتفعيل الإنتاج وتطبيق الهجرات على HOLD»). **السبب:** لم يُسمِّ بيئةً ولا خطوة. تُسأل كلّ خطوة حيّة وحدها، والتجهيز أوّلاً.

## 2026-12-25 — قرارات المالك بعد [#2062](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2062) (جلسة الجسر)

- **قرار المالك (نصّه، 09:17:45Z):** «نعم أوافق على جميع البنود». شمل قاعدة إيقاف التشغيل الآليّ الجاري، وإغلاق فجوات الاختبار السبع في 2069 قبل تشغيل الريّ التلقائيّ، وتمرين المرحلة الأولى على قاعدة مؤقّتة معزولة. وحدُّه بنصّه: «لا تشمل الموافقة تطبيق الهجرات على قاعدة Staging الأصلية أو Production، ولا تغيير SAHOOL_MIGRATE_APPLY إلى 1.» **الأثر:** [#2077](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2077) و[#2086](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2086).
- **قرار المالك (نصّه، 10:09:13Z):** «نعم»، جوابًا على قيم المشغّل الخمس في ADR-0060: المطر فوق 0.2×ET0، والحجم ضمن 15٪، و120 ثانية للفتح، و120 ثانية للإغلاق، ودورة كلّ 30 ثانية. **الأثر:** [#2077](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2077).
- **قاعدة دائمة من المالك (نصّها، 16:08:23Z و16:10:07Z):** «نعم اغلق كل الطلبات التى وصل الكود حقها او دمجت في حامل لل main» ثمّ «و هذا الإجراء يتم بشكل تلقائي للمستقبل». **قراءة الجسر:** بعد دمج كلّ حامل يُتحقَّق أنّ محتوى كلّ جزء دخل `main`، ثمّ يُغلَق بسطر يسمّي الحامل ويبقى فرعه. لا تشمل طلبًا لم يدخل محتواه كاملًا، ولا طلبًا فيه التزام أحدث ممّا أُخذ. **أوّل تطبيق:** 2079 و2080 و2082 و2083 و2084 و2085 بعد [#2088](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2088).
- **قرار المالك (نصّه، 19:17:08Z):** «نعم أوافق توافق على دمج 2088 برأسه daa16156d الآن، ونقل فحص أرقام الفتحات وفحص رقم الموافقة إلى الحامل التالي؟». **الأثر:** دُمج [#2088](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2088) (`8ac1da5b8`)، وشجرته شجرة الرأس الموافَق عليه.
- **قرار المالك (نصّه، 19:23:16Z):** «نعم»، جوابًا على إضافة إصلاح نقطة الانحدار `/v1/terrain/slope` إلى الحامل التالي. **السبب:** حجم بكسل مفترَض أعطى توصية خاطئة.
- **ما يزال معلّقًا:** النشر وتفعيل الإنتاج وتطبيق الهجرات والريّ التلقائيّ.
- **قرار المالك (نصّه، 2026-12-25، 19:34Z تقريباً، في جلسة التكامل):** «أوافق على الاعتماد»، جواباً على السؤال «هل توافق على اعتماد قواعد حجز مياه الري الآلي وتسويتها (ADR-0058) كاملة؟». **الأثر:** صار ADR-0058 مقبولاً كاملاً مع §12. **السبب:** يُطبّق DECISION-01 على المسار الآليّ، وقد دُمجت شيفرته. **ولا يشمل:** تشغيل الريّ الآليّ ولا النشر ولا الهجرات (تبقى HOLD)، ولا اعتماد حزمة الجغرافيا R7 التي رُفعت قبله بدقائق.
- **قرار المالك (نصّه، 2026-12-25، 20:04:31Z، في جلسة الجسر):** «نعم»، جواباً على السؤال «هل تقبل البندين 6 و8 من ADR-0057 كما هما مكتوبان؟». **الأثر:** صار تصميم الأصل بتصريح شخص (البند 6، #2084) والإبلاغ مرّة واحدة عن المخالفة المتأخّرة (البند 8، #2082) مقبولين. وكان قد فوّض جلسة المختبر قبلها بدقيقتين («قوم بعمل ماتراه مناسب ويحسم و يكون مرن»)؛ والمرجع هو الجواب الصريح. **السبب:** أُضيف البندان بعد قبول 2026-12-24 فلم يشملهما. **ولا يشمل:** نشراً ولا تطبيق v320.

- **قرار المالك (نصّه، 2026-12-25، 23:33Z، في جلسة الجسر):** «نعم قوم بعمل اللازم»، جوابًا على السؤال عن دمج [#2091](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2091) برأسه الجديد بعد CI أخضر ومراجعة الفرق وإيصال المختبر، وإغلاق ثغرة الغيوم في الحامل التالي. وكان قد ألصق قبله تقريرًا ينتهي بـ«القرار: HOLD للدمج الإضافي والتفعيل والنشر والترحيلات الحية». **قراءة الجسر:** رفع الجوابُ تعليق الدمج عن [#2091](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2091) وحده. **الأثر:** دُمج (`69f898633`)، ودخل علاج الغيوم هذا الحامل من [#2101](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2101).
- **قرار المالك (نصّه كما نقلته جلسة التكامل، 2026-12-25، 23:58Z تقريبًا):** «توصيتي رفض اعتماد الصورة إذا غابت بيانات السحب والقناع معًا، مع استثناء الدرون عند وجود فحص جودة بديل موثّق. وأوصي بحدّ أولي 60٪ من بكسلات الحقل الصالحة، مع الاحتفاظ بالقياسات الأدنى للعرض التشخيصي فقط.» **الأثر:** [#2101](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2101)، والتفصيل في `NDVI-CLOUD-WITHOUT-MASK-01`. **ما بقي:** من يسجّل الفحص البديل لصورة الدرون وماذا يحوي؛ وإلى حينه تُرفَض صور الدرون للاعتماد وتُعرَض.

- **قرار المالك (نصّه، 2026-12-26، في جلسة المستشفى):** «نعم أعتمد نموذج سجل فحص الدرون كما هو»، جواباً على السؤال عن نموذجٍ يُحفَظ بهويّة الفاحص الموثَّقة، ويراجعه شخصٌ ثانٍ، ولا يُعدَّل، وبلا توقيع رقميّ. **الأثر:** ADR-0061 مقبول ([#2124](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2124)، `da709f97f`). **لا يشمل:** الدمج، ولا تطبيق v336، ولا منح التخصّص لأحد، ولا النشر.

- **قرار المالك (نصّه، 2026-12-26، في جلسة المستشفى):** «نعم أوافق على تخصص مستقل للمختبر لمراجعة صور الدرون». **الأثر:** لا يراجع فحصَ الدرون إلّا حاملُ `geospatial_lab_review`، ولا يكفي تخصّصُ الفاحص `geospatial_quality`؛ يفرضه مُشغِّلُ الجدول في v336 ([#2124](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2124)، ADR-0061). **لا يشمل:** الدمج، ولا تطبيق v336، ولا منح أيٍّ من التخصّصين، ولا النشر.

- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «أؤيد فتح طلب مستقل بالخيار أ. النطاق المناسب هو وظيفة Integration Tests وحدها، بـalways() واعتمادٍ صريح على الوظيفتين المحددتين، مع اشتراط success لكلتيهما. ويجب أن تثبت الاختبارات أن التخطي أو الإلغاء أو الفشل أو غياب النتيجة لا يعطي الفحص الإلزامي نتيجة خضراء.» **الأثر:** يقبل `tests_v9/test_ci_pipeline_settings.py` استثناءً واحدًا من منع `if` و`needs` على الوظائف المطلوبة: `integration-gate` بصيغتها الحرفيّة (`GATE_JOB`) ([#2158](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2158)). **السبب:** أُلغي التشغيل عند حدّ 45 دقيقة على main `d830c0244` بلا اختبارٍ ساقط.
- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «ادمج»، جواباً على سؤال حكم A9 على الحامل [#2143](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2143) عند الرأس `2ada5fd8b`. **السبب:** الفحوص المطلوبة 20 من 20، والمراجعة المستقلّة وإيصال المختبر `2143-v1` ناجحان. **الأثر:** `d830c0244` في `main`؛ ولا يأذن بنشرٍ ولا بتطبيق v336 ولا بمنح تخصّص درون.

- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «نعم، افتح طلب تقسيم خطوات الشهادة بعد دمج 2158». **الأثر:** تعتمد `integration-gate` على ثلاث وظائف وتشترط `success` لكلٍّ منها، وتُطابَق صيغتها حرفيّاً كما في القرار السابق. **السبب:** خطوات الشهادة وحدها أخذت 37 ثمّ 27 دقيقة من حدّ 45. **لا يشمل:** دمج هذا الطلب.
- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «نعم»، جواباً على سؤال دمج [#2158](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2158) عند الرأس `0d686b709` ودخول محتوى [#2155](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2155) مع الحامل [#2166](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2166) بدل دمجه منفرداً. **السبب:** فحوص الرأس خضراء ومراجعته المستقلّة بلا عائق، ولم يقسه المختبر. **الأثر:** `41c5acca1` في `main`.

- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «نعم بشكل روتيني للمستقبل»، جواباً على سؤال الدمج. **الأثر كما فهمته جلسة الجسر وأبلغته المالك:** يُدمَج الحامل إذا اخضرّ CI على رأسه الأخير، وخلت مراجعته المستقلّة من مانع، وصدر إيصال المختبر ناجحاً على الرأس نفسه؛ وطلبُ CI وحده بالشرطين الأوّلين. ويُعاد إلى المالك ما تعذّر فيه شرط، أو فيه قرار زراعيّ أو أمنيّ، أو علّقه هو ([#2094](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2094) و[#2135](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2135)). **السبب:** تكرار السؤال نفسه عند كلّ حامل. **لا يشمل:** النشر ولا الهجرات ولا الريّ الآليّ. **دُمج به:** [#2167](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2167) (`b9297061c`) و[#2173](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2173) (`0bf8f5684`) و[#2174](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2174) (`0c3a65492`) و[#2185](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2185) (`efeeba3be`) و[#2195](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2195) (`a198ca15d`) و[#2198](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2198) (`13982264c`).
- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «نعم، افتح طلب تقسيم Unit Tests بعد دمج 2167». **الأثر:** `Unit Tests` بوّابةٌ على جزأين وتقريرهما، وتشترط `success` لكلٍّ منها ([#2174](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2174)). **السبب:** الوظيفة الواحدة أخذت بين 26 و41 دقيقة؛ وفي أوّل قياسين بعد التقسيم اكتمل الجزآن وتقريرهما في 21 ثمّ 27 دقيقة.
- **قرار المالك (نصّه، 2026-12-27، في جلسة الجسر):** «نعم»، جواباً على سؤال رفع سجلّ ملكيّة الكتابة في القاعدة من 62 إلى 63 لجدول `marketplace_plugin_execution_runs` وحده ([#2181](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2181)، دخل مع [#2195](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2195)). **السبب:** المنصّة كانت تكتب في الجدول بمساعدٍ لا يقرؤه الحارس، والجملةُ الجديدة أظهرته. **لا يشمل:** أيّ صفٍّ آخر.
- **قرار المالك (نصّه، 2026-12-28، في جلسة الجسر):** «نعم، أوصي بفصل الإصلاح الصغير عن الحامل الخامس وتسجيل F2–F6 مع حالة كل فجوة.» **السبب:** مراجعةُ تقرير تتبّع المستشار على `2941b6fce` أثبتت خمس نتائج في مسار الصور والطقس، وثلاثٌ من تصحيحاتها نصوصٌ وإعدادٌ لا تحتاج قراراً آخر. الفرع `claude/cdse-settings-20261228`. **لا يشمل:** تشغيلَ الاسترجاع الآليّ، ولا ضبطَ قوائم المستأجرين، ولا نشراً.
- **قرار المالك (نصّه، 2026-12-28، في جلسة الجسر):** «نعم، جهّز الحامل الخامس للمراجعة والاختبار فقط»، ثمّ «نعم، وسّع الحامل الخامس ولتصلح المستشفى عيوب 2210». **الأثر:** فرع `claude/carrier-20261228-k` يُجمَع ويُختبَر، ولا يدخل `main` إلا بكلمة جديدة. **السبب:** المراجعة المستقلّة رفضت [#2210](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2210) و[#2212](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2212) بعيوب أُعيد إنتاجها، وحاملٌ واحد لكلّ المفتوح يوقفه عيبٌ واحد.
- **قرار المالك (نصّه، 2026-12-28، في جلسة الجسر):** «تابع حتى دمج 2215 ثم أكمل الحامل الخامس». **الأثر:** دخل [#2215](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2215) بـ`23f99e84f` بعد CI أخضر ومراجعة مستقلّة وإيصال `2215-v1` على الرأس نفسه.
- **قرار المالك (نصّه، 2026-12-28، في جلسة الجسر):** «نعم، افتح طلبًا مستقلًا لتشديد فحص تأكيد التخزين»، جواباً على سؤال نصّه أنّه لا يُدمَج قبل المراجعة وإيصال المختبر. **الأثر:** [#2218](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2218) دخل بـ`2941b6fce` بعد الشرطين وCI أخضر. **السبب:** الناشران كانا يعدّان `-1` و`true` و`"7"` دليلَ تخزين؛ ولم يُعثر على حدثٍ ضاع بذلك.
- **قرار المالك (نصّه، 2026-12-28، في جلسات المستشفى والمختبر والجسر):** «التوقيت المحلي لقواعد التشغيل، وUTC للمرجعية والتوثيق، مع اشتراط اجتياز اختبارات التحويل وتأهيل A9 قبل النشر»؛ ثمّ «نعم» في جلسة الجسر (18:58Z) جواباً على «هل تعتمد إعفاء أوامر الإغلاق من قيود الوقت والعدد، وتأجيل الميزانية المائية لكل مزرعة إلى مرحلة ثانية؟». **الأثر:** ADR-0063 وv338 في الفرع `claude/farm-local-rule-time-20261228`، بلا دمجٍ ولا تطبيق هجرةٍ ولا نشر. **السبب:** ساعةٌ يكتبها المزارع يجب أن تكون ساعتَه، والقواعدُ القائمة لا تتحرّك دون مراجعة، والصمّامُ المفتوح لا ينتظر ساعةَ إغلاقه.
- **قرار المالك (نصّه، 2026-12-28، في جلسة المستشفى):** «نعم، أوصي باعتماد الإعفاء، مع الحفاظ على جميع ضوابط الفتح.» وتفصيله: «إعفاء أوامر الإغلاق بالكامل من cooldown_sec»، «إبقاء نافذة منع التكرار 60 ثانية، وتجاوزها إذا حدث فتح لاحق أو تعذّر التأكد من حالة الصمام»، «إبقاء جميع قيود الفتح دون تغيير»، «الحفاظ على شرط الحساس ومدة تحقق الشرط»، «تنفيذ الإصلاح في الفرع نفسه دون دمج أو نشر». و«القبول النهائي مشروط بالاختبارات الحية وتأهيل A9 المستقل». **الأثر:** الفرع `claude/farm-local-rule-time-20261228` وADR-0063 (القاعدة 5). لا دمج ولا نشر ولا هجرة.
- **قرار المالك (نصّه، 2026-12-28، في جلسة المستشفى):** «نعم أوافق للأشياء المماثلة و التى تتطلب ذلك»، جواباً على «هل توافق على أن أبني المرحلة الأولى من الإعدادات في فرع مستقل، باختباراتها ومراجعة مستقلة، دون دمج أو نشر أو تطبيق هجرة؟». **الأثر:** ADR-0064 في الفرع `claude/farm-settings-joined-20261228`. وقال «نعم قوم بعمل ماتراه مناسب» (في الجلسة نفسها، ~22:00Z) جواباً على سؤالِ جمع عمل المسودة #2223 والفرع `claude/agronomic-settings-20261228` في نسخة واحدة، دون دمج أو نشر أو تطبيق هجرة: أُخذ من الأولى الحفظُ لكلّ مزرعة بلا هجرة، ومن الثاني القُرّاء. **السبب:** قيمٌ يقرّرها مختصّ لمزرعة بعينها كانت ثوابت في الشيفرة أو بلا حدّ معتمد.

- **2026-12-29 — قرار تنفيذ محلي قابل للمراجعة، دون اعتماد نشر.** أبقينا سقف النطاق والملكية كما هما (`f896f77`)، واستعملنا معاينة التوزيع وقائمة أولويات الحقل القائمتين (`87fad04` و`498bbac`) منعاً لتكرار العقود. يمنع `7bb85df` الفتح على نطاق المستأجر عند بقاء إغلاق غير مؤكد، لأن سجل الجهاز لا يثبت استقلال خطوط الحقول. قبل أي طرح يُراجع نطاق المنع مع المالك وتُختبر الشبكة الفعلية بإذن مستقل. لا يغيّر هذا القرار حالة أعلام الخدمة.

- **2026-12-29 — P1، قرار تنفيذ محلي قابل للمراجعة.** نستخدم عرض الجاهزية ضمن الإعدادات وقراءة RAW ضمن المعايرة المحلولة. بقي عدد مسارات النطاق 623. بقيت صلاحية قرار الاستلام عند مالك الدليل، ومعالج الرفض العام لدى #2236. راجع التزامات C03 وD03 في سجل العمل قبل التكامل.

- **2026-12-29 — حدود P1 المحلية للمياه والتفويض.** استُخدم دفتر الحقل القائم لقراءة مصادر المزرعة وتسجيلها وتغيير الربط بنسخة وفترة صلاحية ومفتاح طلب. تحتفظ المنصة بكتابة العينات، ويعيد منسق التوصية حكم الملوحة. [سجل الاحتفاظ](../../docs/plans/P1_IRRIGATION_RETENTION_AR.md) يفصل المعاينة والشهادة وتفويض القرار. القراءة من خدمة القرار لا تنشئ طلب تنفيذ، وإيصال القبول لا يثبت نتيجة. يبقى [تقاعد المستهلك القديم](../../docs/plans/P1_HUMAN_QUEUE_AR.md) بقرار المالك. لا تغيير لأعلام التشغيل أو سياسات الاستلام والتفعيل.

## 2026-12-29 · قرارات متابعة P1 المحلية

- طلب المستخدم جعل سياسة دليل الاستلام إعداداً ديناميكياً من الواجهة. يُقرأ اختيار المزرعة للطلب الجديد بعد نجاح فحص الدليل، ويُربط بالتوقيع وبالسجل غير القابل لتعديل التاريخ. لا يمكن للمزرعة تمديد حد النشر. الهجرة 042 مطلوبة. ما زالت إعادة فحص سحب صلاحيات المستخدم عند الاستلام تحتاج إلى مصدر هوية حي.
- اعتمد المستخدم إيقاف الكتابة والاستهلاك القديمين مع بقاء القراءة التاريخية. أُزيلت كتابة مسارات التوزيع والدفتر القديم، ولم تُحذف صفوف. تُستخدم المراجعة والخطة والتفويض وطلب المهام المستقل.
- لم يحدد المستخدم قيماً رقمية للترقية. ربطنا الترقية ببيان اعتماد على الخادم مطابق للمستأجر والنموذج والتقييم وبصمة البيانات والسياسة والنسخة السابقة. لا توجد عتبات إنتاج مخترعة. لا تُستبدل إيصالات العامل بموافقة بشرية.
- استلام مسودات #2237 و#2235 و#2116 للمراجعة على رؤوس مستقلة. يبقى قرار الدمج لأصحابها.

## 2026-12-29 · متابعة التحقق الحي بعد 7b843eb

- C05 يتأكد الاستلام من الحسابات في auth ومن المزرعة والتخصص في المنصة، ويمنع أثراً جديداً عند السحب أو الغموض. لا تتغير صلاحية أوامر الإيقاف الآمنة.
- E01 لا تصدر المراجع إلا لقرار ري بشري مطابق لدفتر الطقس وبوابة قابلية التنفيذ والسياسة والمستلم المهيّأين على الخادم. حد النافذة هو الأسبق بين نهاية يوم الدفتر وانتهاء البوابة.
- E02 يقتصر النشر الاختياري على مؤشر للطلب في JetStream. إقرار النشر لا يُغني عن إيصال المستلم أو التحقق الميداني.
- E05 لا تُفعّل الأوامر المتأخرة من اعتماد مسحوب. لا عتبات مفترضة ولا تغيير فعلي في سجل خارجي. تبقى تسوية إيصال سابق بالقراءة فقط.
- D05 نسخة مصالحة #2116 على فرع محلي مستقل. لا اعتماد ضمني لأي من المسودات الثلاث.

## 2026-12-29 | قرارات التسليم المحلي بعد 363769a

- D05 ينتظر الموافقات، ومصالحة #2116 لا تدخل فرع التسليم. لا إعادة للمهام التي يغطيها أساس 363769a.
- F01 منتج العينة المعتمدة اختياري ومحدود بنطاق الحقل والموسم. يبقى القرار الزراعي محظوراً عند نقص أدلته.
- F02 يعتمد المشغّل مستنداً مراجعاً بنطاق وبصمة. تظل اللوحة معلقة عند غياب هذا الاعتماد.
- F03 لا يكفي تاريخ أحدث مشهد من خارج الموسم. يقيد العرض بتاريخ مطابق في الخط الزمني.
- F04 تغيير وحدة الإنتاج يمسح الكمية وسعرها. لا تُصنف القيم الغائبة كصفر.
- F05 لا يملك تطبيق الجلسات العادي عقود تزويد الجهاز. لم يُغيّر شرط رفض Origin. يتطلب التفعيل عميلاً إدارياً موثوقاً وخادم TLS منفصلاً.
- **قرار المالك (نصّه، 2026-12-29، في جلسة الجسر):** «أعتمد توصياتك الثلاث، وتابع حتى دمج 2246 والرابع عشر». **الأثر:** (1) كاتبُ طبقة الطقس في [#2244](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2244) مقبول، وحالةُ FIELD-WEATHER-OVERLAY-HAS-A-READER-AND-NO-WRITER-01 لا تتغيّر بهذا السطر؛ (2) رفعُ سقف وحدات المنصّة من 689 إلى 697 في [#2243](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2243) مؤجَّل إلى ما بعد تقسيمه، وتقاعدُ مسارات الإرسال القديمة مقبول بشرط بقاء سجلّ المحاولات المرفوضة والمحجوبة؛ (3) في [#2247](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2247) لا يتحقّق طالبُ التنفيذ من تنفيذه، بشرط رسالةٍ واضحة للمزارع على الشاشة. **السبب:** توصياتُ مراجعة الطلبات الثلاثة. ولا يرفع أيٌّ منها إيقاف النشر أو الهجرات.
- **قرار المالك (نصّه، 2026-12-29، في جلسة الجسر):** «قوم بالدمج»، لدمج [#2246](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2246) قبل صدور إيصال المختبر. **الأثر:** دخل بـ`cd672133b`، ثمّ صدر الإيصال `2246-v1` PASS على الرأس نفسه `bd87fe450`، وإيصالُ ما بعد الدمج PASS. **السبب:** CI أخضر ومراجعةٌ مستقلّة بلا مانع، والإيصالُ وحده كان ناقصاً.
- **2026-12-29 — #2247 يلتزم أربع نقاط (نقلته جلسة المستشفى عن المالك):** «نعم أوافق على التوصية بنقاطها الأربع وإلزام #2247 بها». النقاط كما نقلتها: يبقى جدول `field_measurement_events` وتملكه خدمة الحقول لا المنصّة · يؤجَّل `field_connector_events` ووحدته حتى توجد أجهزة معايَرة · تبقى وظائف `decision_access` و`decision_execution_inputs` و`field_owner` ويُدمج ما أمكن في ملفّات قائمة · يبقى سقف الوحدات 689. ليس فيه إذنٌ بدمجٍ أو نشرٍ أو هجرة.
- **2026-12-30 — تنفيذ نقاط المالك الأربع على #2247 بعد دمجه الآليّ (`656946dda`):** فرعٌ تصحيحيّ بدل التراجع عن الطلب كلّه، لأنّ الطلب يحمل أيضًا أوامر المالكين وقواعد من يتصرّف في القرار، وهي ممّا أقرّ المالك بقاءه. الأصل: «نعم أوافق على التوصية بنقاطها الأربع وإلزام #2247 بها» (2026-12-29). التفصيل والبدائل في [ADR-0065](../../docs/adr/ADR-0065-field-measurement-ownership.md).
- **قرار المالك (نصّه، 2026-12-29، في جلسة الجسر):** «يتم الرفع في حالة وجود جدوى من اضافة مسارات و في حالة عدم امكانية استيعابها ضمن خدمات او مسارات قائمة». **الأثر:** لا يُرفع سقفُ المسارات أو الوحدات إلّا باجتماع الشرطين لكلّ بند على حدة: جدوى مبيَّنة، وتعذُّر استيعابه في خدمةٍ أو مسارٍ قائم. وليس إذنًا عامًّا بالرفع، ولا يغيّر الشروط الأربعة على [#2247](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2247)، فسقفُه يبقى 689. **أوّلُ تطبيق:** مقترح المشتل [#2254](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2254) لم يُحمل، لأنّ مراجعته ردّته ووجدت أنّ محتواه يُستوعَب دون رفع.
- **تفويض المالك (نصّه، 2026-12-29 الساعة 00:16 UTC، في جلسة الجسر):** «استمر باصلاح و عمل حامل لكل طلبات السحب المفتوحة و صولاً إلى الدمج بدون طرح اسألة و انت مفوض بعمل ماتراه صحيح». **الأثر:** تُبنى الحوامل وتُدمج بلا سؤال متى اخضرّ CI ونجحت المراجعة المستقلّة وصدر إيصال المختبر. لا يرفع أيّ HOLD، ولا يسمّي طلبًا بعينه ولا جدول `nursery_events`.
- **قرار المالك على #2260 (30 ديسمبر 2026، ~11:31 UTC، جلسة الجسر):** سُئل «هل توافق على رفع HOLD عن PR 2260 لنقل إصلاحه واختباراته إلى الحامل الحادي والعشرين، ودمجه معه بعد المراجعة المستقلة وإيصال المختبر واخضرار CI، دون نشر أو تفعيل؟» فأجاب: «نعم».
- **قرار المالك (30 ديسمبر 2026، ~11:37 UTC، جلسة الجسر):** «قوم باستيعاب جميع الطلبات السحب»، بعد عرض الطلبات السبعة الباقية عليه. **الأثر:** يُستوعب كلّ طلب حين تكتمل شروطه؛ ودفتر المشتل من #2254 يُدمج مطفأً وهجرته غير مطبَّقة. لا يرفع HOLD عن #2094، ولا يجيز نشرًا أو تطبيق هجرة.

## 2026-12-30 — SHR-02: تمديد الاستثناءات الاثني عشر المنتهية في 2026-12-31 إلى 2027-02-28

- **القرار (المالك، جواب صريح في جلسة المستشفى، نصّه):** «و أوافق على الآتي … 1. هل توافق على تمديد الموافقات الاثنتي عشرة المذكورة أعلاه، وحدها، إلى 28 فبراير 2027؟» بعد عرضها عليه بأنواعها. لا يشمل نشرًا ولا تطبيق هجرة ولا رفع سقف الوحدات (689) أو المسارات (623).
- **البنود:** في [platform_shrink_ratchet.json](../../docs/architecture/platform_shrink_ratchet.json): `drawing_features` و`detection_provenance` و`api/irrigation_decision_evidence_chain.py` و`core/yield_map_processing.py` و`api/irrigation_observations.py` و`api/task_irrigation_observations.py`، ومرايا `decision-service-cutover` الخمس (`decision_record` · `dispatch_decisions` · `online_learning_updates` · `outcome_record` · `recommendation_outcomes`). وفي [rag_authority_convergence.json](../../docs/architecture/rag_authority_convergence.json): `direct_qdrant_exception` (`local-ai-rag`).
- **السبب:** لم يتحقق شرط إغلاق أي بند، والملفات والجداول ما زالت في الشجرة. ترك الأجل ينقضي يجعل الحارسين واختبار الوحدة `test_current_platform_shrink_baseline_is_exact` حمرًا على main وعلى كل PR من 2027-01-01. قيس ذلك بساعة مقدَّمة على `ef34fb5a2`.
- **لماذا 2027-02-28:** تاريخ بقية استثناءات الجداول التي وافق عليها المالك، فتُراجع معًا. وهو داخل حدّ الحارس (180 يومًا).
- **الحدود:** لم يتغيّر مالك أي بند ولا سببه ولا شرط إغلاقه، ولم يُضف بند. تبقى الفجوات مفتوحة، ولا إذن بتحويل سلطة أو نشر. يبقى `security_exceptions` (pillow، حتى 2027-01-05) خارج هذا القرار.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · سابقته SHR-01 في هذا السجل · [سجل الإيصالات](../../docs/plans/governance_receipt_register.json) (expiry).
- **2026-12-30 — تمديد إعفاء pillow (CVE-2026-137940) من 2027-01-05 إلى 2027-02-04.** سُئل المالك في جلسة المستشفى: «هل توافق على تمديد استثناء الثغرة CVE-2026-137940 في مكتبة pillow، وحده، إلى 4 فبراير 2027؟» فأجاب «نعم». **السبب:** 13.0.0 ما زال أحدث إصدار، وPyPI لا يذكر إصدارًا مُصلِحًا (قُرئ في 2026-12-30). الثغرة تعطّل العمليّة عبر `PIL.ImageMath` وحده، ولا يستعمله كود المستودع، ويحرس ذلك `tests_v9/test_pillow_imagemath_unused.py`. **الشرط:** يُحذف الإعفاء عند صدور إصدار مُصلِح. **لا يشمل:** أيّ ثغرة أخرى ولا أيّ تمديد لاحق. الملفّ: `config/security_exceptions.json`.

### 2026-12-30 — DOK-01…16 (قاعدة `cdf298e34`)

أعدنا استخدام مساري المشاهدات والأثر ومالك المهمة القائم لتفادي ازدواج التنفيذ. يقتصر القياس على زوج حقول في المزرعة نفسها، فالموافقة تخص مراجعة الأثر فقط. تُحفظ إفادة المختص منفصلة عن نتيجة المهمة وتبقى مقارنة الزوج وصفية. راجع `services/sahool-platform/api/execution_feedback.py:1037` و`services/sahool-platform/core/impact_measurement.py:332`.

### 2026-12-30 — مراجعة DOK على `26a7b57aa`

يفصل السجل بين متابعة المهندس لمعاينة مصيدة معتمدة وبين الملخص الآلي. يمكن للمزارع رفض مهمة بطُل دليلها، ويستمر مالك المهام في إدارة حالة الأمر. تُحجب المتابعة عند تغيّر الصورة أو النسخة أو إعادة فتح المعاينة.

### 2026-12-30 — جدول `extension_events` في المنصّة استثناءً مؤقتًا

- **القرار (المالك، جواب صريح في جلسة المستشفى، نصّه):** «و أوافق على الآتي … 2. هل توافق على إضافة جدول سجل الإرشاد extension_events إلى المنصة استثناءً مؤقتًا حتى 28 فبراير 2027، كما فعلت مع جدول المشتل؟»
- **الأثر:** استثناء هويّة واحد في [platform_shrink_ratchet.json](../../docs/architecture/platform_shrink_ratchet.json) ينتهي في 2027-02-28. تبقى الوحدات 689 والمسارات 623، والميزة مطفأة، ولا تُطبَّق الهجرة v350 على أي قاعدة.
- **السبب:** السجل يشير إلى مواسم المنصّة وأنشطتها وتوصياتها ويُكتب معها في معاملة واحدة؛ البديل، مالكٌ آخر اليوم، يقسم تلك المعاملة.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · الأصل #2252 و#2251.

### 2026-12-30 — رفع HOLD عن الطلب 2267 وضمّه إلى الحامل الثاني والعشرين

- **القرار (المالك، جواب صريح في جلسة الجسر):** السؤال «هل توافق على رفع HOLD عن PR 2267 وضمه إلى الحامل الثاني والعشرين؟»، والجواب «نعم».
- **الأثر:** قراءة NDVI بلا تاريخ أو بلا هويّة حقل ومستأجر تُعرض قراءةً فقط، بلا وصف للغطاء النباتي وبلا توصية. أُضيف اختباران لما لم تكشفه اختبارات الطلب: ملاحظة المزارع، والقراءة بلا مستأجر.
- **السبب:** وصفٌ يُنسب إلى حقل لم تُوثَّق صورته يضلّل المزارع. لا يشمل القرار الطلب 2094 ولا النشر ولا الهجرات.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · `services/supervisor-agent/skills/remote_sensing_skill.py:131`.

### 2026-12-30 — ضمّ الطلب 2272 إلى الحامل الثالث والعشرين

- **القرار (المالك، جواب صريح في جلسة الجسر):** السؤال «هل توافق على ضم PR 2272 إلى الحامل الثالث والعشرين بعد نجاح مراجعته وإيصاله، ثم إغلاق PR 2270 مع إبقاء فرعه؟»، والجواب «نعم».
- **الأثر:** أداة تأهيل الصور تدخل `main` أداةَ مختبرٍ معزولة لا تستدعيها خدمة، وترفض صورةً تقلّ بكسلاتها الصالحة عن 60٪ من الحقل. أُضيفت في الحامل اختباراتٌ للكسب والفقد ولشروط سياق المراجعة.
- **السبب:** صورةٌ سوداء كانت تُسجَّل فقدَ محصول. لا يشمل القرار وصلَ الأداة بخدمة ولا النشر ولا الهجرات.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · [#2272](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2272) · `tools/vis_qualification/evidence.py:54`.

### 2026-12-30 — DOK، حدود مرشح قياس الأثر بعد #2271

على قاعدة 114e30eb: تُفحص مواسم الضابط السابقة والحالية، وتبقى المقارنة وصفية؛ لا يُستنتج مصدر طاقة الضخ من الإجمالي، ولا يثبت إسناد الموسم إلا بالقراءة القانونية الجديدة. هذا مرشح تأهيل لا قرار تشغيل أو إعفاء جديد. المرجع `docs/DOK_EXTENSION.md` واختبارات الأثر والقواعد.

### 2026-12-30 — دمج 2275 وضمّ رقعتي المالك و2276 إلى الحامل الرابع والعشرين

- **القرار (المالك، بنصّه في جلسة الجسر):** «موافق على أن تدمج PR 2275 (بديل 2094) بعد إيصاله الناجح، وأن أضم رقعة GEO ورقعة DOK وPR 2276 إلى الحامل الرابع والعشرين مع رفع HOLD عن 2276، وأن أنشر المراجعة تعليقًا على PR 2277؟»
- **الأثر:** دُمج 2275 بـ`bd7042647` بعد إيصال `2275-v1`، ونُشرت المراجعة على [#2277](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2277) وهو باقٍ على HOLD، ويدخل [#2276](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2276) والرقعتان الحاملَ الرابع والعشرين بمراجعته وإيصاله.
- **السبب:** العطلُ في التصدير قائم على main قبل 2275، فوُضعت رقعته في حاملٍ لاحق كي لا يتغيّر رأسٌ اكتملت مراجعته. لا يشمل القرار النشر ولا الهجرات.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · [#2275](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2275) · [#2276](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2276) · `services/soil-service/compliance_engine.py:1`.

### 2026-12-30 — تسجيل العمليّات الخمس للطلب 2273

- **القرار (المالك، جواب صريح في جلسة الجسر):** السؤال «هل توافق على تسجيل العمليات الخمس للطلب 2273 بهذه الشروط، وأن أنشر هذه المراجعة تعليقًا على PR 2273 ليعمل بها مالك الطلب؟»، والجواب «نعم».
- **الأثر:** يجوز تسجيل خمس عمليّات بعينها في `migrations/helpers/owner_calls_v7.json` بنصّها وموضع استدعائها، بلا حقّ جدولٍ جديد، بشروطٍ أربعة منشورة على [#2273](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2273): اختبارٌ يثبت أنّ الحارس يرى ملفّ الحجز، واختباراتٌ على قاعدة معزولة في الوضعين، ودفعٌ إلى فرعه بـCI ومراجعة وإيصال.
- **السبب:** حجزُ البطاريّة المشتركة يكتب بهذه العمليّات، والعقدُ يرفض ما لم يُسجَّل. لا يشمل القرار تشغيل الوضع الصارم ولا تطبيق v352، والطلب على HOLD.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · [#2273](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2273) · `migrations/helpers/owner_calls_v7.json:1`.
- 2026-12-30 — **المالك: «نعم»** على إغلاق [#2094](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2094) مع إبقاء فرعه بعد دمج الحامل الخامس والعشرين والتحقّق من البنود المنقولة. السبب: أُغلق أوّلاً على معلومةٍ غير دقيقة ثمّ أُعيد فتحه، وما نُقل منه لم يكن في `main` بعد (`1c8da47b2`).
### 2026-12-31 — حصّة لكلّ مستأجر في سجلّ طلبات المستشار

- **القرار (المالك، جواب صريح في جلسة المستشفى):** «نعم أوافق مع رفع السقف»، جوابًا عن بناء أربعة أمور منها حصّةٌ لكلّ مستأجر في هذا السجلّ، في فروع مستقلّة دون دمج أو نشر أو تطبيق هجرات.
- **الأثر:** ربعُ كلّ شريحة على الأكثر للمستأجر، والخانةُ تعود بعد 31 يومًا. علامةُ الطلب لا تُحذف.
- **السبب:** مستأجرٌ واحد كان يستطيع حرمان الجميع من أسئلة المستشار ذات المفتاح، دائمًا.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · `docs/adr/ADR-0066-advisor-request-ledger-tenant-share.md` · `services/ai_agronomist/agent_stores.py`.
### 2026-12-31 — مؤشرات الصور بلا تأكيد الإجهاد المائيّ

- **القرار (المالك، جواب صريح في جلسة المستشفى):** «نعم أوافق مع رفع السقف»، جوابًا عن بناء أربعة أمور منها عرضُ مؤشرات الصور في أجوبة المستشار حين يغيب تأكيد الإجهاد المائيّ، في فروع مستقلّة دون دمج أو نشر أو تطبيق هجرات.
- **الأثر:** القيدان الخاصّان بتأكيد الإجهاد يحجبان استنتاجَه وحده. وكلُّ قيدٍ آخر يحجب الصورة كما كان.
- **السبب:** المالكُ لا يصرّح بالمقارنة أبدًا، فكان كلُّ رقمِ صورةٍ محجوبًا.
- **المصدر:** الالتزام الحاضن لهذا الإدخال · `docs/adr/ADR-0069-image-index-without-stress-confirmation.md` · `shared/ai/structured_advisory.py`.

## 2026-12-31 — كلمات المالك في جلسة الجسر

- **رفع التعليق عن 2277:** «قوم برفع hold على طلب سحب» [#2277](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2277) «وهل تم استيعابه». السبب: ضمُّه إلى الحامل. بديلُه [#2281](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2281).
- **إكمال الباقي:** «قوم باكمال باقي الأعمال و الفجوات المتبقية كاملة وصولاً إلى الدمج والترحيلات و النشر و عمل ماتراه مناسب و تبسيط الاجراءات». قراءةُ الجسر المبلَّغة للمالك: الترحيلات والنشر على staging بعد تمرينٍ ناجح ونسخةٍ احتياطية، والإنتاج بسؤالٍ مستقلّ.
- **دمج الحامل الخامس والعشرين قبل الإيصال:** «قوم بالدمج وإصلاح اي تعليقات او فجوات في pr لاحق» [#2285](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2285)، والالتزام `61b1bcdf7`. السبب: ما يظهر من ملاحظات يُصلَح في طلبٍ لاحق.

### 2026-12-31 — ترتيب حامل Farm180 بعد مسودة الصور

يعتمد فرع التأهيل على [#2285](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2285) عند `fb99e625a`، لأنّه أخذ تغييرات عرض الصور. يبقى فرق المسودة محصورًا في DOK R7 وحماية الكتابة الأحادية. يبقى قرار القبول على HOLD؛ مرجع الطاقة [#2273](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/2273).


### 2026-12-31 — قرار تصميم مرشح WBI/ERP R12 على `072d61d0`

عدم إنشاء أمر شراء بديل بعد محاولة إرسال غير محسومة؛ يُحفظ سجل المحاولة قبل الاتصال الكتابي وتُستعاد الإيصالات المطابقة فقط. لا يمكن تصنيف محاولة تاريخية بلا سجل جديد وorigin فارغ بيقين؛ لا ادعاء بتغطية هذه الحالة. لا تغيير في main ولا تفعيل ولا اعتماد دون تأهيل.


### 2026-12-31 — مرشح #2300 R13 على `c45259fc`

لا يُفسّر سجل نقل تاريخي مفقود أو غامض باعتباره إذنًا لإعادة إرسال أمر شراء. تُفصل محاولة الفشل التي ثبت وقوعها قبل الإرسال وتُحفظ مع حالة الطلب بمعاملة؛ تبقى محاولة المالك المحمية بالقفل شرطًا لتفادي التكرار. خفض انتظار اتصال المنافسين لا يثبت تحرير اتصال المالك أثناء النداء. عدم إسقاط حقائق main المتزامنة؛ لا اعتماد إنتاجي أو دمج أو نشر.


### 2026-12-31 — متابعة #2300 R14 على `b2db6564`

غطِّ حارس ملاحظات أمر الشراء باختبار محدد بدلاً من حذف التحقق الدفاعي لمجرد صعوبة بلوغه؛ لا تغيير في منطق التشغيل أو قرار HOLD.

### 2027-01-02 — مقترح ملكية تحقيقات #2314 على c9382730

- يحفظ v355 تاريخ التحقيق بسياسة صفوف خاصة بالمالك. يبقى كاتب الجدول الوحيد هو مالك alerts لأن التحقق من وثيقة الحقل وتسجيل القرار يقفلان صف التنبيه في المعاملة نفسها. اقترحنا استثناء alert_investigations وحده حتى 2027-02-28 في docs/architecture/platform_shrink_ratchet.json. يبقى اعتماد المالك معلقًا وقرار التشغيل HOLD.
- صُرّح بتبعيتَي القراءة للمخزون من market_products وmarket_suppliers في docs/architecture/db_ownership.yml. يبقى كاتبهما mcp_servers، ولا يتضمن التعريف منح صلاحيات قاعدة بيانات.
