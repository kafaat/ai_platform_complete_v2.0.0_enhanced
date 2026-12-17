# استعادة مسار الأدلة للمستشار في v27

ابدأ من جذر نسخة محلية كاملة لمشروع v27 على Windows مع Python 3.11 أو أحدث وDocker Desktop في وضع Linux. لا تستخدم سياق Docker بعيدًا. احفظ تقارير الحقول وملفات الاعتماد والإيصالات خارج Git في مجلد خاص. تبقى النتيجة `HOLD` عند نقص البيانات أو تعذر التحقق منها. لا يشغّل هذا الإجراء صمامات ولا ينشئ موافقة زراعية.

## 1. خط الأساس والخدمات الاختيارية

الأوامر التالية مستقلة. يعرض فحص الإعداد أسماء المتغيرات المفقودة فقط. يعمل جرد قاعدة البيانات ومسبار الجاهزية على الحاويات الحالية دون الحاجة إلى عرض محتوى ملف البيئة. لا تفترض أن غياب جدول أو صلاحية القراءة يعني أن عدده صفر. الأعداد المجمعة تشمل جميع المستأجرين.

```powershell
py -3 scripts/runtime/v27_db_inventory.py
py -3 scripts/runtime/v27_advisor_probe.py
$mode = @('--env-file', '.env', '--gpu')
py -3 scripts/runtime/v27_optional_services.py @mode
```

احذف `--gpu` من المصفوفة في وضع CPU. عند استمرار حلقة Telegram دون رمز أو فشل عامل التعلّم المعطّل يمكن تنفيذ الأمر التالي حتى إن كانت مدخلات Compose ناقصة. يوقف فقط الحاويتين اللتين تطابقان شروط العطل وهوية المشروع ومساره. راجع `stopped` و`blocked` معًا لأن تعذر تصيير Compose قد يبقى بعد الإيقاف. قد يعيد Docker تشغيل حاوية متوقفة عند إعادة تشغيل المحرك.

```powershell
py -3 scripts/runtime/v27_optional_services.py @mode --stop-unconfigured
```

استعد القيم الأصلية للأسرار من مخزن النشر، ومنها إثبات المستأجر ورمز الحافة واتصال Redis. لا تولّد بدائل قد تفصل المنصة عن المستشار. راجع `LOCAL_ENVIRONMENT_RUNBOOK.md`. استخدم ملف التجاوز المحلي مع كل تشغيل لاحق. في وضع CPU احذف سطر إضافة ملف GPU وملفه التعريفي.

```powershell
$dc = @('compose', '-p', 'v27', '--env-file', '.env', '-f', 'docker-compose.v9.yml')
$dc += @('-f', 'docker-compose.v9.gpu.yml', '--profile', 'gpu')
$dc += @('-f', 'docker-compose.v27.local.yml')
docker @dc config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose inputs incomplete' }
py -3 scripts/runtime/v27_optional_services.py @mode --apply
if ($LASTEXITCODE -ne 0) { throw 'Review the optional service report' }
```

يُستبعد العامل وTelegram من التشغيل الاعتيادي بهذا الملف. تجنّب `COMPOSE_PROFILES=*`. لا تُفعّل `v27-telegram` إلا برمز صحيح. لتشغيل العامل عند الحاجة راجع أولًا أثر نشر الأحداث المتراكمة والمستهلكين. يلزم `FEATURE_NATS_PUBLISHERS=true` في المنصة والعامل وإعادة إنشاء الخدمتين بملف `v27-learning`، ثم إثبات نشر حدث تجريبي مأذون واستهلاكه مرة واحدة وجاهزية العامل. لا يكفي اتصال NATS وحده.

## 2. تحديث الخدمات محليًا

راجع هوية الصور القديمة والنسخ الاحتياطية واستعد جميع ملفات التجاوز الخاصة بالنشر قبل إعادة إنشاء أي خدمة. المثال لبيئة محلية ذات مجموعة قابلة للكتابة قبل اعتماد فهرس ثابت. إذا كان فهرس إصدار يعمل فعليًا، احتفظ بملف نشره وتوقف عن استخدام مثال المجموعة القابلة للكتابة. لا تستخدم `down -v`.

```powershell
$svc = @('sahool-platform', 'sahool-raster-service', 'sahool-local-ai-rag', 'sahool-rag-retrieval', 'sahool-ai-agronomist')
docker @dc build @svc
if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
docker @dc up -d --no-deps @svc
if ($LASTEXITCODE -ne 0) { throw 'Startup failed' }
docker @dc ps
```

تأكد من استقرار الحاويات لعدة دقائق. أعد فحص الإعداد والجرد. الرجوع عن ملفات الشيفرة وحدها لا يُعيد الصور أو بيانات PostgreSQL أو Qdrant. عند التراجع أعد الصور وإعدادات المستهلك السابقة من النسخة الموثقة.

## 3. حقل واحد ثم باقي الحقول

اختر حقل اختبار يملكه المستأجر. استخدم رمز جلسة مالك الحقل من متغير البيئة الخاص `SAHOOL_ACCESS_TOKEN` وشهادة موثوقة تطابق عنوان البوابة. عيّن `$TenantId` و`$FieldId` و`$CaFile` و`$PlatformContainer` من البيئة الفعلية. احذف `--ca-file` وقيمته إذا كان نظام التشغيل يثق بالشهادة. إذا تعذرت المصادقة أو اختلفت الهوية أو غابت الهندسة أو المزرعة، عالج السبب قبل طلب المزامنة.

```powershell
$fieldArgs = @('--base-url', 'https://localhost', '--ca-file', $CaFile, '--tenant-id', $TenantId, '--field-id', $FieldId)
py -3 scripts/advisor_field_sync.py @fieldArgs
```

قد تُظهر القراءة نواقص يُعالجها التشغيل التالي. لأوّل موسم موثّق فقط، أضف `--season-json $SeasonFile` إلى أمر التطبيق لحقل واحد. الملف كائن JSON خاص بقيم المالك الموثّقة `tenant_id` و`field_id` و`crops` كمصفوفة بمحصول واحد و`cultivar` و`sowing_date` بصيغة YYYY-MM-DD و`irrigation_type`، ويمكن إضافة `season_end`. يُنشأ موسم مخطط ثم يفعّل بتحقق الإصدار. عند تعارض سجل أو بقاء موسم مخطط راجع السجل قبل تكرار الطلب.

```powershell
py -3 scripts/advisor_field_sync.py @fieldArgs --apply --weather-container $PlatformContainer --wait-seconds 180
```

يسجّل التطبيق خلية الطقس ويطلب تحديث CDSE عند الحاجة. قد يستهلك الطلب حصة المزوّد. يشترط مسار الطقس مطابقة القراءة اللاحقة في `weather_automation_cache` للخلية المسجلة. تُفحص تواريخ التوقعات عبر الخدمة. هذا لا يثبت حفظها في `weather_forecasts`. يُفحص الحقل في سياق المستشار وحالة الحقل مع المصدر وتاريخ المشهد والسحب والتغطية. لا تجعل صفوف الجداول القديمة بديلًا عن هذا الفحص ولا تنسخ بيانات الحقل الخاصة إلى فهرس عام.

إذا ظهرت صورة مؤهلة ولم تطابق حالة الحقل، يسمح الخيار التالي بتسجيل متوسط بكسلات المصدر بعد قراءته مجددًا من خدمة الصور والتحقق من النطاق وتاريخ الالتقاط وإصدار الهندسة. لا يقدم المستخدم قيمة NDVI. يرفض المسار القياس القديم أو المتعارض. قد يغيب إذن دالة المالك `v307` عن دور التطبيق الافتراضي. عند `owner_function_or_role_unavailable` راجع هوية التطبيق المخصصة وصلاحيتها مع مالك النشر. لا تمنح دورًا عامًا ولا تتجاوز RLS.

```powershell
py -3 scripts/advisor_field_sync.py @fieldArgs --apply --weather-container $PlatformContainer --project-ndvi --wait-seconds 180
if ($LASTEXITCODE -ne 0) { throw 'Review the per-field missing list' }
```

افحص كل عنصر في `missing`. النتيجة `PASS_SCOPED` تخص الحقل المختار وحده. تكرار `--field-id` متاح للحقول المصرّح بها للمستأجر نفسه دون ملف موسم. لا تخلط بطاقة FAO الحسابية مع اعتماد نص مرجعي.

## 4. المقتطفات والفهرس

اتبع `APPROVED_FIELD_REFERENCES.md` للتحقق من المحصول والمنطقة والدولة والترخيص والإصدار ومطابقة النص لاعتماد ساري. يمر النشر عبر `/v1/ingest`. يوقف سجل الاعتماد الفارغ الإدخال. لا تستخدم مجموعة البذور المحجورة لملء الفراغ. عند تحديث سجل الاعتماد أعد بناء الخدمات المعنية بالنسخة ذاتها قبل النشر. راجع الإيصالات ولا تُعد طلبًا غير مؤكد قبل جرد نتيجته.

للجرد عيّن `$PrivateDir` لمسار مطلق موجود خارج المستودع يقبل كتابة الإيصالات. احفظ فيه `source.json` بمحتوى `{"source_collection":"sahool_agri_kb","max_points":10000}` بعد التحقق من اسم المصدر. تُشغل الأداة داخل شبكة الخدمات لتبقى المفاتيح في الحاوية. استخدم اسم إخراج جديدًا لكل محاولة.

```powershell
$job = @('run','--rm','--no-deps','-T','-v',"$PWD/services:/work/services:ro",'-v',"${PrivateDir}:/work/evidence",'--entrypoint','sh','sahool-rag-retrieval','-ec')
$cmd = 'export RAG_REINDEX_QDRANT_URL=$QDRANT_URL RAG_REINDEX_QDRANT_API_KEY=$QDRANT_API_KEY RAG_REINDEX_OLLAMA_URL=$OLLAMA_BASE_URL && exec python /work/services/qdrant-seed/reindex.py '
docker @dc @job ($cmd + '--inspect --spec /work/evidence/source.json --output /work/evidence/inspect.json')
if ($LASTEXITCODE -ne 0) { throw 'Inventory not verified' }
```

قارن `point_count` و`quarantined_point_count` و`readable_point_count` بإيصالات الكتابة وبنطاق المستأجر. عند غياب مادة قابلة للقراءة توقّف هنا. راجع `RAG_VERSIONED_REINDEX.md`. جهّز `reviewed.json` مستقلًا يتضمن `source_collection` و`target_collection` جديدًا يبدأ بـ `sahool_rag_reindex_` و`revision` فريدًا و`expected_source_payload_digest` من `payload_digest` بعد المراجعة. استخدم `model` بقيمة `nomic-embed-text:latest` و`retrieval_profile` بقيمة `nomic-ar-seed-v1` و`document_prefix` بقيمة `"search_document: "` مع المسافة الأخيرة و`model_digest` المطابق لبصمة النموذج الفعلي والعقد المثبت في `retrieval_profile.py`.

```powershell
docker @dc @job ($cmd + '--prepare-shadow --spec /work/evidence/reviewed.json --output /work/evidence/candidate.json')
if ($LASTEXITCODE -ne 0) { throw 'Candidate not confirmed' }
```

هذه مجموعة مرشحة مستقلة. لا تعاود استخدام اسم محاولة جزئية. راجع البصمات والمستندات والمتجهات والعزل وإيصال القبول قبل ربط أي مستهلك. احتفظ بإعدادات التراجع. لا تغيّر اسم المجموعة للجميع. اتبع دليل الفهرس لتفعيل ملف الإصدار المقبول على خدمة الاسترجاع فقط.

## 5. فحص الجاهزية ثم الاسترجاع

```powershell
py -3 scripts/runtime/v27_advisor_probe.py
if ($LASTEXITCODE -ne 0) { throw 'HOLD. Readiness is incomplete' }
py -3 scripts/runtime/v27_advisor_probe.py --verify --tenant-id $TenantId --field-id $FieldId --crop $Crop --query $ArabicQuery --query $EnglishQuery
```

اختر سؤالين من المراجع المقبولة للحقل. يتطلب الفحص HTTP 200 من الخدمتين وتطابق إصدار حديث ومساهمة فعلية من البحث الكثيف وBM25 في نتيجة واحدة ضمن النطاق. راجع `ranking_trace`. يعرض المسار دمج الرتب الموزون والترتيب الحتمي. لا يثبت وجود نموذج ترتيب متعلم. يختبر `PASS_TRANSPORT` مسار الاسترجاع ويُبقي `answers_certified=false`.

يُستكمل القبول وفق `ADVISOR_REPAIR_ACCEPTANCE_20261208.md` عبر البوابة الفعلية مع الهوية والتواريخ والمراجع وسجل التدقيق وحالات رفض الحقل أو المستأجر الخطأ وغياب الأدلة. قد يكتب `--require-generation` في سجل المستشار، لذا يُفصل عن التشخيص. لا تفعّل التوليد أو تنفيذ الري تلقائيًا عند نجاح الفحص.
