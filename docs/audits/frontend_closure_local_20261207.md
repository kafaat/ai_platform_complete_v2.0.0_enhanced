# متابعة قبول الواجهة المحلي على المصدر الحالي — 7 ديسمبر 2026

هذه مسودة توثيق مستقلة عن المصدر المقيس. لم تطبق على شجرة العمل، ولا تمنح قبول دمج أو نشر. مصدر الأعداد إيصالات الجولة المرافقة وبصماتها أدناه؛ نجاح المتصفح هنا مقيد بواجهة مبنية وبـHTTP fixtures محلية، دون backend حي أو PostgreSQL أو دخول فعلي أو إثبات عزل المستأجرين.

## هوية المصدر

- الأساس: [#1768](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1768) عند `84680b938a7e732a7697305f0ebd36c2d93f0aa7`.
- طبقة العقد: [#1769](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1769) عند `15d0f3c4702b6a48ac248e2d23ea51ea51945d7a`، مع شاهد `tests_v9/test_ui_contract_p1_server_fixtures.py`.
- المرشح المحلي المقيس: commit `c3249d6c3d4b653cbba6647a504da56457b26ef9`، tree `c82ff6d0f7711996990617692c6e3cbd88eb05a0`. طبقة المنتج قبل شواهد المتصفح هي `9c93e5dac789dffe1b27388c6eabfd1cfa7205aa`؛ ليست حزمة v3 الأصلية.
- `github_evidence/current_frontend_materialization_receipt.json` يثبت الاستعادة المستقلة ونسخ الاعتمادات؛ جرد `current_frontend_path_hashes.json` يثبت 9020 مسارًا متعقبًا. تؤكد إيصالات المتصفح ثبات المصدر ونظافة حالة Git بعد التنفيذ.

## النتائج التي دخلت هذه المسودة

| الفحص | النتيجة | النطاق |
|---|---|---|
| Chromium / MapLibre | 63/63 | كل الحالات المجمعة في هذه التهيئة؛ صفر فشل أو تخطٍ أو إعادة محاولة |
| Chromium / Leaflet | 11/11 | تكرار الحالات المنطبقة على محرك الخرائط البديل |
| مجموع تشغيلات المتصفح | 74 تنفيذًا، 63 حالة مميزة | الـ11 جزء من هوية الـ63؛ لا تُعد حالات جديدة |
| مساعد تشغيل الفحوص الخارجي | 19/19 | شواهد سلوك المشغل فقط؛ لا تدخل في عدد اختبارات المنتج |
| شاهد عقد fixture والخادم | 2/2 | بناة Python ومفاتيح الاستجابة فقط؛ لا قاعدة بيانات أو HTTP حي |
| Vitest الكامل | 2284/2284 في 326 ملفًا | صفر فشل أو تخطٍ أو TODO؛ JSON وJUnit للجولة الحالية |
| الفحوص الستة للواجهة | جميع رموز الخروج 0 | typecheck، lint، Vitest، build، no-demo، bundle-budget |
| عقد مساحة الحقل | exit 0 | `typecheck:field-workspace-contract`، 1.431 ثانية |
| حارس دين lint | exit 0 | `frontend_lint_debt_guard.py`، 12.15 ثانية، التحذيران ضمن خط الأساس |

الاختبارات الستة في `frontend/e2e/frontend-closure-regressions.spec.ts` جزء من الـ63. تقيس إبطال محاكاة WOFOST بعد الرجوع بين الحقول/السيناريوهات، الرد المتأخر، بيانات الجاهزية والقرار بعد 403، ووسم القديم بعد 503 وحالة السياسة المجهولة. ويثبت `frontend/e2e/maphub-webgl.spec.ts` عقد fixture الحفظ وإعادة القراءة ورفض `persisted:false`؛ هذا ليس إثبات حفظ في قاعدة حية.

## حالة الفجوات وحدود القبول

الحالات `UI-WHATIF-ROUNDTRIP-01` و`UI-CACHE-01` و`UI-CACHE-02` و`UI-CACHE-03` و`UI-POLICY-01` و`E2E-SCOUTING-PIN-PERSISTENCE-FIXTURE-01` موثقة `fixed` على `c3249d6c3d4b653cbba6647a504da56457b26ef9` محليًا، لا `verified` تشغيليًا ولا حكمًا على main. التفاصيل والشواهد في [سجل الفجوات](../../sahool-brain/gaps/registry.md).

حزمة `closure_repairs_v3` الأصلية وإيصالات PostgreSQL المرتبطة بنتيجتي 158 حالة بعد 293 ترحيلًا و7 حالات بعد 39 ترحيلًا بقيت `NOT_RECOVERED`. الأرقام إبلاغ سابق من المستخدم، ولم تُربط بهذه الشجرة. المصدر: بيان الحزمة المستعادة `patch_context.json` وإيصال هوية المرشح الحالي؛ لا يثبت نجاح اختبار ملف مراجعة المشغل هذه النتائج.

القراءة الحية بتاريخ 2026-12-07T16:31:51Z أعادت 404 للجذر و`/healthz` في [staging](https://sahool-frontend-staging.up.railway.app) و[integration](https://sahool-frontend-integration.up.railway.app)، وأظهر Railway كل واجهة `offline` دون نشر نشط. لا يُستنتج منها خطأ في اختبارات الواجهة المحلية، ولا توجد هوية نشر نشط تربط بها. المصدر: `LIVE_FRONTEND_READONLY_2026-12-07.json` أدناه.

لم يقس هذا التشغيل CI المستضاف. النتائج السابقة والأحكام على رؤوس أخرى تبقى بهوياتها. اكتملت الفحوص الثمانية المذكورة على المصدر نفسه، وبقي اتساق المولدات وpre-push على كامل المستودع وبوابات Docker والقبول الحي أعمالًا مستقلة. Docker غير متاح في بيئة هذه الجولة؛ لم تُشغّل اختبارات nginx وv9 المعتمدة عليه. لم تُجرَ كتابة خارجية أو push أو merge أو deploy في هذه المتابعة.

## إسناد الأدلة

الأسماء التالية مسارات داخل حزمة الأدلة المرافقة لهذه المسودة، وليست ملفات نتائج مضافة إلى المصدر المقيس. تحفظ الحزمة JSON وJUnit والسجلات الخام؛ البصمات التالية تربط النص بتلك الملفات ولا تستبدل التنفيذ.

| ملف الدليل | SHA-256 |
|---|---|
| `browser_verification/current_full_maplibre/receipt.json` | `51bafa4e0be32fce415d6d103159995aeb8d9e39d8fff9ac50ad0502239e7605` |
| `browser_verification/current_full_leaflet/receipt.json` | `3fb71bafc98235255cf1515dcdda6ca3abb03ab3192df84bdf02761ef5bd8b3d` |
| `backend_contract_final/receipt.json` | `373ab24e07e4dcb09b49766fa3a269c1cd1a22b99863d8b54d94cab853001654` |
| `runner_repair/unittest.log` | `bc079eda5728192384c0a9458f628b52833d397e290e09b3d13ef4f117a4a229` |
| `github_evidence/current_frontend_materialization_receipt.json` | `2946a2de076c017db187483662e2d1a32a8e34bca3c16d7dc31038a147efd900` |
| `github_evidence/current_frontend_path_hashes.json` | `af5a61d427aa98a7605d54584d10c220fd2c7872f025d4195faea56ace902c21` |
| `live_frontend_evidence/LIVE_FRONTEND_READONLY_2026-12-07.json` | `19f18725d2b62a01f831d1e4668934249404d0c45b446f3d88ce0feb8c447524` |

هذه نسخة v2 تحفظ v1 السابقة كما هي وتضيف النتائج النهائية المقروءة من إيصالات المصدر نفسه. لا تطبق رقعة التوثيق منفردة لتغيير حالة fixed على مصدر لا يحمل إصلاحات المنتج وشواهدها. يبقى التوليد وpre-push الكامل والقبول الحي خارج حكم هذه الوثيقة.

## الإيصالات المضافة إلى v2

| ملف الدليل | SHA-256 |
|---|---|
| `frontend_native_final/run_receipt.json` | `229e4424e3359bc05b13c4bf42bcb7a7951df87d3fa59e479326b16e3beb0cce` |
| `frontend_native_final/vitest_full.json` | `92ca229df050dd704761be19050fd4ad0b611f7c422e2a6fe0d8447ef0f6b092` |
| `additional_frontend_gates/receipt.json` | `6de5b36befd14243b4e560c28d88583e615ecf5744b48db48dd9e53dfe33334b` |
| `browser_verification/negative_six_closure_cases/receipt.json` | `0c12358fc18d96eae1a7d2882716f63a93be67ef4379897cba499ca217972156` |
| `frontend_evidence_review/NEGATIVE_CONTROL_AUDIT.json` | `822cfd77c5cd85291950941af3a6e362c3eca295bfba88a7290719fbb7f009a6` |
| `frontend_evidence_review/NEGATIVE_CONTROL_REVIEW_AR.md` | `4f1d1c2d208432b18f5015e58f48229c5c0fa4cd407cc41133c2af66f2b1ca41` |
| `documentation_draft/final_ref_readback.json` | `0400894ecd066d33b9981476f4d159bb1e538c4bf5fc5392cd6ce99c8225df2e` |

## الشاهد السلبي وحد تفسيره

النسخة السلبية `cbc8e3cd3ffb2bf8fd1f30b193c3808beeda5c40`، tree `0b1408732c727b3811bc92ab93b377d00ef0e3f5`، تختلف في أربعة ملفات منتج فقط عن المرشح الناجح، مع حفظ جميع الاختبارات والـfixtures. أرجع تشغيل الحالات الست نفسها exit 1 و6 `unexpected` في JSON: خمس حالات `failed` عند assertions وحالة `timedOut`؛ يسجل JUnit خمس عقد `failure` وعقدة `error` واحدة للمهلة. المراجعة المستقلة اكتملت بحكم `PARTIAL_NEGATIVE_CONTROL_VALIDATION`، ولا يُحسب هذا التشغيل ضمن اختبارات النجاح الـ74.

- حالة الرد المتأخر تحمل حكم `INCONCLUSIVE_TRANSPORT_TIMEOUT`: trace للطلب الأول what-if يثبت `net::ERR_ABORTED`، والطلب الثاني عاد 200 وظهر التشغيل 2. لم يستلم انتظار السطر 125 response للطلب الأول، ولذلك لا تثبت المهلة العرض الدلالي المستهدف كاملًا.
- حالتا Decision Studio توقفتا عند assertion معنى `auto:null` قبل الوصول إلى تأكيدات 403/503؛ لا يثبت هذا التشغيل السلبي حساسية هذين المسارين اللاحقين. تتكرر دلالة السياسة المجهولة في حالتين، لذلك تمثل إخفاقات assertions الخمسة أربعة أنماط أعراض مباشرة فقط.
- الإيجابية على `c3249d6c` اجتازت الحالات الست كاملة. يظل عد السلبي خمس حالات إخفاق assertion ومهلة نقل واحدة، دون تحويله إلى ستة إثباتات سببية مستقلة.

## قراءة الرؤوس النهائية

القراءة الواحدة في `2026-12-07T17:03:46.618Z` أعادت main `7033d4fc9b658caa75326a4963c1cae2d12f4e16`، و#1768 عند `84680b938a7e732a7697305f0ebd36c2d93f0aa7`، و#1769 عند `15d0f3c4702b6a48ac248e2d23ea51ea51945d7a`؛ تطابق إسناد المرشح المحلي. الطلبان مفتوحان ومسودتان، والمراجعات الرسمية فارغة، وcheck-runs صفر للرؤوس الثلاثة. الحالة المجمعة للطلبين pending مع صفر commit statuses. هذا جرد بيانات GitHub بالقراءة فقط، وليس تشغيل CI أو موافقة مراجعة أو إثبات نشر.

## ثبات المصدر في الفحوص المكتملة

يحفظ `run_receipt.json` قبل الفحوص وبعدها HEAD `c3249d6c3d4b653cbba6647a504da56457b26ef9` والشجرة `c82ff6d0f7711996990617692c6e3cbd88eb05a0` و9020 ملفًا متعقبًا، وبصمة البيان `0b4f60128627ed981b0adfd4c11de876d8abaee82ffdaf2f602d4d0eab140d00` دون اختلاف أو ملف مصدر غير متعقب. أكد إيصال الفحصين الإضافيين الهوية والنظافة نفسيهما. لا تُجمع نتيجة 2270 التاريخية مع 2284؛ الأخيرة تخص المصدر الحالي وتحل محلها في حكم هذا المرشح فقط.
