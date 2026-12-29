# حدود تبعيات المنصة

تتبع القائمة الأزواج المباشرة في جرد ada7794، بما فيها الاستيرادات المتأخرة. التصنيف يحدد موضع الفصل المقترح. يقتصر إثبات إزالة الدورة في هذه الدفعة على حداثة البيانات. يُحقن قارئ التربة ومؤشرات الصور والتضاريس وحالة المزود عند تجميع طلب الحقل. تحتفظ الاستدعاءات المباشرة السابقة بتحميل متأخر للعملاء عند عدم توفير قارئ. لا يستورد مخزن الحداثة أي موجّه. بقيت الأسماء العامة لنماذج الطقس وسياسة NDVI متاحة.

| الوحدة | الطرف المقابل | المعالجة |
|---|---|---|
| `api/calibration_ingest.py` | `api/water_ledger_inputs.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
| `api/canonical_root_zone_profile.py` | `api/water_ledger_inputs.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
| `api/decision_service_client.py` | `api/routers/internal_service.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/event_bus.py` | `api/main.py` | تحميل متأخر عند تهيئة التطبيق أو بدء المجدول لتجنب طلب المورد قبل الإقلاع |
| `api/farm_scope.py` | `api/learning_feedback.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/farm_scope.py` | `api/routers/decision_dispatch.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/farm_scope.py` | `api/routers/decision_record.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/farm_scope.py` | `api/platform_runtime.py` | تحميل متأخر عند تهيئة التطبيق أو بدء المجدول لتجنب طلب المورد قبل الإقلاع |
| `api/field_aggregate.py` | `api/platform_runtime.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/field_context.py` | `api/platform_runtime.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/freshness_store.py` | `api/onboarding.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
| `api/freshness_store.py` | `api/routers/field_ai_context.py` | يشترك المخزن والموجّه في دالة الحداثة من `core.field_completeness`، ويستورد المخزن وموجّه الطقس عقد الإدخال من `core.operational_truth` |
| `api/harvest_models.py` | `api/routers/farm_operations_ledger.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
| `api/harvest_models.py` | `api/routers/recommendations.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/imagery_automation.py` | `api/onboarding.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/imagery_automation.py` | `api/spatial_sync.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_automatic_reservation.py` | `api/water_decision_bridge.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_automatic_reservation.py` | `api/irrigation_closed_loop_runtime.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_automatic_reservation.py` | `api/irrigation_source_binding.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_closed_loop_runtime.py` | `api/water_ledger_compute.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_closed_loop_runtime.py` | `api/water_ledger_auto.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_closed_loop_runtime.py` | `api/scheduler.py` | تحميل متأخر عند تهيئة التطبيق أو بدء المجدول لتجنب طلب المورد قبل الإقلاع |
| `api/irrigation_commissioning_runtime.py` | `api/irrigation_state_guard.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_runtime_orchestrator.py` | `api/irrigation_state_guard.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/irrigation_state_guard.py` | `api/water_ledger_auto.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/main.py` | `api/scheduler.py` | تحميل متأخر عند تهيئة التطبيق أو بدء المجدول لتجنب طلب المورد قبل الإقلاع |
| `api/onboarding.py` | `api/spatial_sync.py` | محوّل، حقن القارئ أو منفذ الكتابة في طبقة التركيب |
| `api/water_ledger_auto.py` | `api/water_ledger_compute.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
| `api/water_ledger_auto.py` | `api/water_ledger_inputs.py` | منطق مشترك، استخراج الدوال من طرفي القراءة والحساب |
