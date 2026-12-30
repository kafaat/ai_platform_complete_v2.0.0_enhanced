# نشر أوامر تسجيل الطقس وحفظ القراءات

## ترتيب النشر

1. تأكّد من وجود فهرس v309 للموقع والحقل، ومن فرض عزل الصفوف على الحقول وسجلات الطقس. احفظ تعريفات الأدوار والصلاحيات الحالية للمراجعة عند التراجع. يغيّر v343 طريقة الكتابة، لذا نسّق إيقاف التسجيل والتحديث الدوري مؤقتًا أثناء تبديل النسخة.
2. طبّق `migrations/v343_weather_owner_commands.sql` بدور الترحيل ثم أعد تشغيل `migrations/helpers/provision_platform_roles.psql` وفق إعدادات البيئة. لا يحتاج مالكا الأمرين إلى تسجيل دخول أو تجاوز عزل الصفوف. يتطلب الترحيل صلاحية إنشاء دورين داخليين محدودين وتغيير مالك الدوال وصلاحيات الجداول.
3. شغّل المنصة ببيانات اتصال `sahool_platform` للطلبات وباتصال `sahool_platform_jobs` للمجدول ومهمة تحديث خلية المستشار. لا تمنح حساب التطبيق المشترك أو العامل المشترك صلاحيات نشر الطقس. لا تنسخ أسرار الاتصال إلى أوامر التحقق.
4. انشر نسخة المنصة والمهمة `scripts/advisor_weather_cell.py` المتوافقة مع v343 ثم استأنف التسجيل والسحب. يتطلب نشر القراءة ساعة مضبوطة على العامل وقاعدة البيانات لأن وقت الجلب المستقبلي مرفوض.

## التحقق

يعرض الاستعلام التالي الحقوق الفعلية للأدوار الأربعة القياسية. يجب أن تكون قيمتا الكتابة المباشرة خاطئتين في جميع الصفوف. يُقبل التسجيل من `sahool_platform` وحده والنشر من `sahool_platform_jobs` وحده.

```sql
SELECT rolname,
  has_function_privilege(rolname, 'public.weather_register_cell(text,float8,float8,text)', 'EXECUTE') AS register_cell,
  has_function_privilege(rolname, 'public.weather_publish_cell(text,jsonb,timestamptz)', 'EXECUTE') AS publish_cell,
  has_table_privilege(rolname, 'public.weather_automation_locations', 'INSERT,UPDATE,DELETE,TRUNCATE')
    OR has_any_column_privilege(rolname, 'public.weather_automation_locations', 'INSERT,UPDATE') AS direct_locations,
  has_table_privilege(rolname, 'public.weather_automation_cache', 'INSERT,UPDATE,DELETE,TRUNCATE')
    OR has_any_column_privilege(rolname, 'public.weather_automation_cache', 'INSERT,UPDATE') AS direct_cache
FROM pg_roles
WHERE rolname IN ('sahool_app','sahool_jobs','sahool_platform','sahool_platform_jobs');
```

اختبر حقلًا تجريبيًا من خلال `POST /api/v1/automation/weather/register`. تستعمل عملية إنشاء الحقل أمر التسجيل نفسه داخل معاملة الحقل. لا تؤدي الإعادة في الخلية المقرّبة نفسها إلى تغيير النقطة الأولى. لا يستطيع مساعد المجدول `register_location_persistent` إنشاء سجل حقل جديد عبر اتصال المهام. يستعيد من قاعدة البيانات خلية سبق تسجيلها والتزام معاملتها.

يسجّل المجدول نتيجة السحب في الذاكرة عند توفرها. قد يتعذر الحفظ الدائم مستقلاً، لذلك تحقّق من سجل التحذيرات وقراءة الخلية من قاعدة البيانات. يرفض أمر النشر هوية الحقل أو المستأجر في الحمولة، ويتجاهل إعادة القراءة نفسها أو قراءة أقدم. لا يسمح باستخدام وقت الجلب نفسه مع قيم مختلفة. يتحقق مسار استعادة المستشار من القراءة المحفوظة وتوقيت الجلب قبل إعلان نجاح التحديث.

يختبر `tests_v9/test_weather_owner_commands_live_pg.py` الصلاحيات واسترداد قراءة المستشار والتراجع عن تسجيل غير ملتزم. استخدم قاعدة اختبار مرحّلة مع `TEST_DATABASE_ADMIN_URL` لإنشاء أدوار اختبار مؤقتة تختفي عند التراجع. اختبارات الطلبات الأخرى تحتاج اتصال تطبيق تجريبيًا مقيّدًا لديه صلاحية تنفيذ التسجيل.

## التراجع

أوقف الطلبات التي تكتب الطقس ومهام السحب، ثم طبّق `migrations/v343_weather_owner_commands.down.sql`. يحتفظ التراجع بسجلات الطقس وبيانات الحقول، ويعيد سياسات v309 ويزيل الأمرين. تبقى صلاحيات الكتابة المباشرة محجوبة. لاستعادة الإصدار السابق، راجع نسخة الصلاحيات المحفوظة وأعد فقط المنح التي تتطلبها تلك النسخة للحسابات المخصصة قبل إعادة تشغيلها. لا تمنح دورًا عامًا صلاحيات وصول للجدولين.
