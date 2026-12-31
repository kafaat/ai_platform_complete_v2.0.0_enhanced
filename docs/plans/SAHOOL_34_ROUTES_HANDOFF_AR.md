# تسليم مسارات سهول من نقطة المراجعة `5db28dc0`

شملت قائمة المراجعة 34 مسارًا. يتصل 15 مسارًا بالويب و19 بأدوات مشغّل مخوّل. كل سطر يحدد العميل وطريقة الطلب وحدود الإجراء. يصف الجدول الربط في الشيفرة. يرد نطاق الإثبات في آخر الملف.

## الوصول والتشغيل

- من الإعدادات الزراعية اختر «ربط خدمات المزرعة» وفعّل «أدوات تشغيل الحقل» للمزرعة المقصودة. يظل المفتاح مغلقًا افتراضيًا. افتح الحقل ثم «العمليات» ثم «فتح أدوات تشغيل الحقل». تحدد صلاحية الجلسة ما يظهر. تغيير المفتاح يضبط العرض فقط، وتبقى صلاحيات الخادم مستقلة.
- من الإعدادات اختر «الأمان» ثم «التحقق من الجلسة وقناة الإشعارات». تظهر نتيجة الفحص وقت إجرائه. لا يثبت الرد وصول إشعار خارجي. عند فشل الخروج الأساسي تحاول الواجهة سحب الرمز السابق، وقد يلزم إنهاء جلسة التحديث عبر خدمة الهوية.
- تتطلب أدوات المشغّل وجهة موثوقة عبر HTTPS وحسابًا مخوّلًا للمستأجر المقصود. راجع توثيق كل ملف قبل تشغيله. تُحقن الأسرار من بيئة التشغيل ولا توضع في الأوامر أو السجل. تظل وظائف الإدارة والتفعيل وإثبات التسليم بعيدة عن واجهة المزارع.

## دليل الربط

| رقم | الطلب | العميل | ما يفعله |
|---|---|---|---|
| 1 | `POST /api/v1/admin/break-glass` | [الإدارة](../../scripts/ops/admin_recovery.py) | منح طارئ مؤقت بعد السبب والتحقق الإضافي |
| 2 | `DELETE /api/v1/admin/break-glass/{grant_id}` | [الإدارة](../../scripts/ops/admin_recovery.py) | إلغاء التفويض تلقائيًا بعد القراءة أو يدويًا عند تعذّر التأكيد |
| 3 | `GET /api/v1/admin/break-glass/{token}/fields` | [الإدارة](../../scripts/ops/admin_recovery.py) | استعراض الحقول المسموح بها أثناء المنحة |
| 4 | `POST /api/v1/admin/events/dead-letter/requeue-all` | [الإدارة](../../scripts/ops/admin_recovery.py) | مراجعة فشل الأحداث ثم إعادة الصفوف الموافق عليها فقط |
| 5 | `POST /api/v1/admin/outbox/dead-letter/requeue` | [الإدارة](../../scripts/ops/admin_recovery.py) | معاينة رسالة فاشلة ثم إعادتها بمعرّفها |
| 6 | `POST /api/v1/auth/logout` | [الخروج](../../frontend/src/services/api/auth.ts) | محاولة سحب الرمز الملتقط عند فشل تسجيل الخروج الأساسي |
| 7 | `GET /api/v1/auth/me` | [الأمان](../../frontend/src/sections/SessionHealth.tsx) | مقارنة الحساب والمستأجر والدور مع خدمة الهوية |
| 8 | `POST /api/v1/automation/imagery/register-field` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | تسجيل حدود الحقل لمتابعة الصور |
| 9 | `GET /api/v1/automation/imagery/status` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | قراءة حالة تتبع الصور |
| 10 | `GET /api/v1/automation/weather/cached` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | عرض آخر طقس مخزن للموقع |
| 11 | `POST /api/v1/automation/weather/register` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | تسجيل إحداثيات الحقل لمتابعة الطقس |
| 12 | `GET /api/v1/automation/weather/status` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | عرض سياسة تخزين الطقس |
| 13 | `POST /api/v1/cameras/register` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | معاينة وصف الكاميرا ثم حفظ سجل الجهاز بإقرار منفصل |
| 14 | `POST /api/v1/crop-twin/decision-candidate` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | معاينة مرشّح الموسم دون تقديم أو اعتماد |
| 15 | `POST /api/v1/irrigation/executions/reconcile` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | مطابقة القياسات بمعرّف التنفيذ والحقل والصلاحية الحية |
| 16 | `POST /api/v1/irrigation/mpc/plan` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | خطة ري من سجل الحقل دون تشغيل |
| 17 | `POST /api/v1/irrigation/mpc/simulate` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | محاكاة ري من مدخلات المستخدم دون تشغيل |
| 18 | `POST /api/v1/learning/activation-commands/{activation_command_id}/claim` | [النماذج](../../scripts/ops/registry_activation.py) | حجز أمر التفعيل للمحوّل المعيّن |
| 19 | `POST /api/v1/learning/activation-commands/{activation_command_id}/receipt` | [النماذج](../../scripts/ops/registry_activation.py) | إيصال النتيجة التي لاحظها المحوّل في سجل النماذج |
| 20 | `POST /api/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command` | [النماذج](../../scripts/ops/registry_activation.py) | طلب تراجع معلّل دون تعديل السجل مباشرة |
| 21 | `POST /api/v1/notifications/delivery` | [إيصال الموفّر](../../scripts/ops/notification_delivery.py) | تسجيل إيصال موفّر موقّع بعد التحقق منه |
| 22 | `WEBSOCKET /api/v1/notifications/ws` | [الأمان](../../frontend/src/sections/SessionHealth.tsx) | إقرار المصادقة واشتراك المستأجر والنبضة ثم إغلاق القناة |
| 23 | `POST /api/v1/weather/alerts/notify` | [عمليات الحقل](../../frontend/src/services/api/fieldServiceTools.ts) | معاينة ثم تأكيد إنشاء التنبيهات المطابقة للبصمة |
| 24 | `GET /api/v1/weather/env-doctor` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | فحص إعدادات بيئة الطقس |
| 25 | `GET /api/v1/weather/observability` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | قراءة مؤشرات التشغيل |
| 26 | `GET /api/v1/weather/rate-limit/backend` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | فحص مخزن محدد المعدل باختيار صريح |
| 27 | `GET /api/v1/weather/runtime-contract` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | قراءة عقد التشغيل |
| 28 | `GET /api/v1/weather/runtime-smoke-plan` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | قراءة خطة فحص التشغيل |
| 29 | `GET /api/v1/weather/self-test` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | اختبار سلامة داخلي |
| 30 | `GET /api/v1/weather/tile-cache/backend` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | فحص مخزن البلاطات باختيار صريح |
| 31 | `POST /api/v1/weather/tile-cache/prune` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | حذف البلاطات المحلية المنتهية فقط باختيار صريح |
| 32 | `GET /api/v1/weather/tile-cache/stats` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | عرض إحصاءات التخزين المؤقت |
| 33 | `GET /api/v1/weather/wind-source-selftest` | [فحص الطقس](../../scripts/weather_runtime_smoke.py) | اختبار مصدر الرياح الخارجي باختيار صريح |
| 34 | `GET /v1/auth/me` | [الأمان](../../frontend/src/sections/SessionHealth.tsx) | قراءة الهوية عبر مسار البوابة /auth/me |

## ترتيب النشر والتحقق

1. طبّق نسخة الخادم على جميع النسخ قبل إتاحة إعادة الطابور أو حفظ الكاميرا والتنبيهات. لا تستخدم الإعادة الجماعية مع خليط من نسخ المنصة. يلزم دعم معرّفات الصفوف المراجعة ورفض المجموعات المتغيّرة. لا تُعد إرسال أي كتابة غير مؤكدة قبل قراءة النتيجة.
2. تحقّق من Redis المشترك لسحب الجلسات ومن تمرير ترقية WebSocket إلى المنصة. ترسل الواجهة الرمز في إطار المصادقة. في بيئة غير محلية يلزم HTTPS وWSS. تبقى قناة بث الإشعارات المعتادة منفصلة.
3. انشر الواجهة ثم اختبر المفتاح لمزرعة محددة. يتطلب الحفظ حقلًا مربوطًا بمزرعة ومنحة سارية. لا يشغّل تسجيل الجهاز كاميرا، ولا تشغّل المعاينات الري. تُرفض معاينة الطقس المتغيّرة ويلزم تجديدها.
4. اضبط هوية المحوّل ومصدر مفاتيح التحقق وسجلات الاعتماد قبل المهام التشغيلية. أبقِ تفعيل النماذج معطلاً عند غياب الاعتماد. تتطلب قراءة مصدر الرياح الخارجي اختيار `--wind-source`. استخدم `--inspect-backends` للفحص و`--prune-expired` للصيانة المقصودة فقط.
5. شغّل مستلم مهام القرار وفق [دليل تشغيل القرار](P1_LIVE_OPERATIONS_AR.md) بعد التحقق من النطاق والسياسات. يقبل المستلم المهام البشرية فقط. يتطلب الإسناد اختبار صلاحيات حيًا عند الاستلام. لا تتضمن هذه التغييرات تشغيل معدات أو إثبات إرسال خارجي أو نشرًا إنتاجيًا.

## أدلة المراجعة في المستودع

- الواجهة تشمل اختبارات `FieldServiceTools.test.tsx` و`FieldServicesGate.test.tsx` و`SessionHealth.test.tsx` و`logoutFallback.test.ts`. يتتبع `platformConsumers.test.ts` دالة معاينة المحصول إلى شاشتها.
- تغطي اختبارات المنصة `test_weather_alerts_notify.py` و`test_reconciliation_scope_lock.py` و`test_notifications_ws_handshake.py` تغيّر المعاينة والصلاحية وسحب الجلسة. يختبر `tests_v9/test_camera_owner_registration.py` سجل الكاميرا.
- اختبارات المشغّل في `tests_v9` تشمل الإدارة والإعادة عبر PostgreSQL وتفعيل النماذج وإثبات التسليم وفحص الطقس. يتطلب بعضها مخازن معزولة. يغطي `test_wx10_10_dispatch_authorization.py` استلام المهام، وتُشغّل تجربة الاستعادة الاختيارية عبر `scripts/ops/isolated_restore_drill.sh`.
- لا يحل جرد المسارات محل اختبار كل زر ولا يضمن أداء الإنتاج. تبقى مطابقة المعدات ومزوّد الهوية الخارجي واعتماد المالك أمورًا يُتحقق منها في البيئة المخوّلة.
