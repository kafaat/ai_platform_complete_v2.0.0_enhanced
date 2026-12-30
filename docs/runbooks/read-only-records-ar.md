# قراءة الوثائق والبيانات المرجعية من الويب والهاتف

يراجع هذا الإجراء صلاحيات `/api/v1/documents` و`/api/v1/master-data` في `services/sahool-platform/core/authorization.py`. يتحقق الخادم من كل طلب ويحدد الوثائق المرئية حسب المستأجر ومنح الحقول. لا يطلب العميل وثائق كل المزارع ثم يرشّحها محليًا.

| الدور | فتح الشاشتين وتصفية السجلات | تسجيل وثيقة وإضافة عنصر |
| --- | --- | --- |
| المالك والمدير والمهندس الزراعي | نعم | نعم |
| العامل والمشاهد | نعم | لا |
| مدير المنصة وحده أو دور غائب أو مجهول | لا | لا |

تظل الأسماء القديمة `admin` و`expert` و`farmer` مرادفات المالك والمهندس والعامل على الترتيب. لا تمنح قراءة سجل الوثيقة صلاحية توقيع رابط تخزين أو رفع ملف. لا يثبت نجاح الانتقال بين الشاشات صلاحيات نظام التخزين الخارجي.

## التحقق الآلي

استخدم بيئة التطوير المعتادة واعتماديات المشروع المقفلة. نفّذ الأوامر بالتتابع من جذر المستودع.

```bash
(
  cd frontend
  ./node_modules/.bin/vitest run src/sections/RecordReadAccess.test.tsx src/lib/permissions.test.ts -t 'record read|الحقول والوثائق|worker لا يصل'
  npm run typecheck
)
(
  cd mobile/sahool_app
  flutter test --no-pub --concurrency=1 --name 'record read|record menu' \
    test/core/app_router_test.dart test/core/field_entry_permissions_test.dart \
    test/core/record_navigation_test.dart \
    test/features/documents/documents_screen_test.dart \
    test/features/master_data/master_data_screen_test.dart
)
```

تستخدم الاختبارات بيانات محلية مصطنعة. يحلّ محوّل HTTP محل الشبكة في اختبار التنقل، ويعمل مخزن الجلسة بمحاكاة التخزين الآمن. يفحص الاختبار إدراج الشاشتين في قائمة «المزيد» ومركز العمليات، وغياب أزرار الكتابة، وطريقة طلب القراءة وترويسة الجلسة. تختبر حالات الويب أيضًا منع استدعاء الكتابة مباشرةً وتبديل حسابين من المستأجر نفسه دون بقاء بيانات الحقول أو مسودات المستخدم الأول. يصف [مختبر الصلاحيات](mobile-role-lab-ar.md) التحقق عبر خدمتي المصادقة والمنصة.

## ترجمة تطبيق Android إلى ARM64 للتحقق

استخدم Flutter 3.38.9 على Linux x64. الأمر التالي يختبر ترجمة التطبيق إلى كود آلة مع أصول Flutter. يستخدم النطاق المحجوز `.test` ولا يرسل طلبات إلى مضيف تشغيل. لا توزّع ناتج هذا الفحص كتطبيق. يمرر Flutter Gradle في هذا الإصدار القيم إلى `assemble` مشفرة بصيغة Base64.

```bash
cd mobile/sahool_app
dest=$(mktemp -d)
defs=$(python3 -c "import base64; print(','.join(base64.b64encode(k.encode()).decode() for k in ['API_URL=https://api.sahool.test','WS_URL=wss://api.sahool.test','SAHOOL_ENV=staging']))")
flutter assemble -dTargetPlatform=android -dBuildMode=release -dTargetFile=lib/main.dart \
  --DartDefines="$defs" --output="$dest" android_aot_bundle_release_android-arm64
elf="$dest/arm64-v8a/app.so"
readelf -h "$elf"
readelf --dyn-syms --wide "$elf" | grep -E 'Snapshot(Data|Instructions)'
strings "$elf" | grep -oE '(https|wss)://api.sahool.test' | sort -u
sha256sum "$elf"
```

يلزم ظهور `ELF64` و`DYN` و`AArch64` ورموز بيانات وتعليمات Dart لكل من الآلة الافتراضية وبيئة التنفيذ المعزولة. تحقق من ظهور عنوانَي HTTPS وWSS المقصودين.

## قبول على هاتف فعلي قبل التوسع

1. اتبع [تعليمات بناء التطبيق](../../mobile/sahool_app/BUILDING.md) بحسابات اختبار مستقلة وعناوين HTTPS وWSS للبيئة المصرح بها. لا تضمّن مفاتيح التوقيع أو بيانات دخول المستخدمين في الأدلة.
2. على Android وiOS، افتح «المزيد» ثم «الوثائق» و«البيانات المرجعية» بحساب عامل ثم مشاهد. راقب وجود عبارة «للقراءة فقط» وغياب إجراءات الإضافة. تحقق من التصفية والتحديث والرجوع بعد فقد الاتصال واستعادته.
3. عيّن حسابين للمستأجر نفسه مع منح مختلفة للحقول. سجّل الخروج من الأول، وافتح الشاشتين من الحساب الثاني. تحقق من عدم ظهور وثائق الحقول غير الممنوحة أو بقايا نموذج الحساب الأول. افحص سجلات الخدمة للتأكد من نطاق نتائج القراءة.
4. تحقّق من إنشاء سجل اختباري باستخدام مهندس زراعي، ثم من رفض الخادم طلب الكتابة نفسه بدور القراءة. افحص تجربة انتهاء الجلسة وتجديدها وإعادة تشغيل التطبيق والتخزين الآمن على الجهاز. دوّن المنصة وإصدار التطبيق وعدد الاختبارات الناجحة والعوائق دون تسجيل أسرار.
