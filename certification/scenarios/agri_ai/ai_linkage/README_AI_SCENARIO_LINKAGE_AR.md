# SAHOOL — ربط سيناريوهات الموسم بالذكاء الزراعي والمستشار وقاعدة المعرفة

**تاريخ التصميم:** 2 ديسمبر 2026  
**مستودع الهدف:** `kafaat/ai_platform_complete_v2.0.0_enhanced`  
**مرجع بيانات السيناريوهات:** `435be0f68527b9b9cf49b3b25fcf9dda73b24859` (30 نوفمبر)  
**أحدث رأس اطّلعت عليه أثناء هذه الدورة:** `1c925fdab8d0a495fab969ffbe2c326ff6a41e64` (2 ديسمبر، 14:28 UTC).  
**الحالة:** `CONTRACT_MAPPED_ONLY`، **ليست شهادة قبول تشغيلي**. لم تُشغّل اختبارات المنصة أو Railway في هذه الدورة.

## 1. لماذا هذا الربط؟

أصبحت لدينا 80 بطاقة زراعية عبر 16 رحلة، والهدف توصيل **نقطة فحص الأدلة الاستشارية** لكل بطاقة بالمسار المملوك الموجود، دون تكرار منطق اختيار جرعة أو نشر محرك قرار آخر. كل بطاقة تبقى `NOT_RUN` حتى يثبتها مختبر المجالات/الأجهزة/الدفتر.

توصيلات المستشار الفعلية في المصدر الذي قرأته:

```text
scenarios.json (80 حالة)  ─> ai_scenario_linker.py (صياغة سؤال اختباري دون تسريب نتيجة القبول)
            │
            └──> POST ai_agronomist /v1/query  [فقط عند --execute-sandbox]
                         │
                         ├── GET sahool-platform /internal/fields/{id}/state
                         │      └── canonical_field_state.v1 + ai_context_pack (ذاكرة سنتين)
                         ├── GET knowledge-graph /v1/edges
                         │      └── علاقات تاريخية مرجعية لتوسيع الاسترجاع فقط
                         └── POST rag-retrieval /v1/search
                                └── Qdrant + نموذج التضمين / المحتوى المعتمد للمستأجر
                         ↓
                    مظروف أدلة + مصدر + مدى الصلاحية + حالة RAG
                         ↓
              تحقق بنيوي وعزل المستأجر وسلطة القرار + بصمة الاستجابة
                         ↓
                  ADVISOR_CONTRACT_PASS_ONLY / BLOCKED / FAIL / INCONCLUSIVE
                         ↓
               اختبار المجالات المنفصل: من القرار إلى التنفيذ، النتائج، التكاليف والتعلم
```

**لا يكتب الموصل بيانات زراعية أو يرسل أدوات أو يحجز مياهًا**، ولا يرقّي المراجع العالمية أو المحتوى المحجور. تستدعي التجربة الحية الاختيارية فقط `/v1/query` في Sandbox، لكن المسار الموجود قد يسجل حدث تدقيق `ai-advice`؛ لذلك لا نوصفه بلا أي كتابة مطلقًا.

## 2. ما الذي تم ربطه فعليًا؟

- 80 بطاقة أصلية، تشمل سياق السيناريو ومراجعها السابقة والمعرف الزراعي ومجموعة الخدمات المالكة.
- 37 مكوّنًا مرشحًا من جرد المصدر الأصلي موزعة على الرحلات؛ **الربط مرشح تعاقدي وليس أثر استدعاء فعلي لكل مكوّن**.
- 53 مصدرًا وملاحظة بحث محفوظة بوصفها **مؤشرات مرجعية فقط**؛ لا تعني أنها مفهرسة أو مرخصة للإدخال في RAG.
- 25 حالة ضمن خمسة مجالات شديدة الاعتماد على المعرفة؛ 24 منها تتطلب استرجاعًا مقروءًا، وحالة `J02-C03` سلبية تختبر النقص/الحجر/انتهاء الصلاحية.
- ذاكرة الموسمين مطلوبة صراحة في `J02-C01` و`J14-C01..C04` عبر `field-memory:{field_id}:...`، دون إظهار حقائق S2 لم تكن معروفة في S1 عند إعادة القرار.
- مسار الإرشاد يعتمد مخرج `advisory_only` وسلطة `field_intelligence_coordinator`. لا يسمح بإعادة تسمية مخرج المستشار كأمر ري أو رش أو خصم مخزون.

## 3. تشغيل آمن دون اتصال

بعد فك الحزمة التراكمية بجانب الملفات الموجودة:

```bash
python ai_linkage/ai_scenario_linker.py \
  --scenarios SAHOOL_Scenario_Pack_2026-11-30/scenarios.json \
  --output ai_linkage/ai_bindings_manifest.json
python -m unittest -v ai_linkage/test_ai_scenario_linker.py
```

يولد ملف ارتباط قابل للقراءة آليًا لكل البطاقات ويختمها جميعًا `NOT_RUN`. لا يحتاج للإنترنت أو قاعدة بيانات أو مفاتيح.

## 4. تشغيل Probe في Sandbox فقط

من داخل بيئة التكامل المعزولة وبمستأجر وحقل اصطناعيين **موجودين** فيها، مع token خدمة مصرح به:

```bash
export SAHOOL_AGENT_TOKEN='(set securely, never commit)'
python ai_linkage/ai_scenario_linker.py \
 --scenarios SAHOOL_Scenario_Pack_2026-11-30/scenarios.json \
 --output /tmp/ai_probe_receipt.json \
 --tenant-id tenant-synthetic-acceptance \
 --field-id fld_synthetic_acceptance \
 --case-id J02-C01 --case-id J14-C01 \
 --execute-sandbox --sandbox-url http://sahool-ai-agronomist:8000 --limit 2
```

الاسماء السابقة مثال وليست إثبات وجود مستأجر أو حقل جاهز. يجب التأكد من هوية النشر وعزله قبل التنفيذ. الطلبات المباشرة لهذه الخدمة تستعمل `X-Agent-Token` و`X-Tenant-Id`؛ لا تستخدم token إداري أو تضعه في JSON. يرفض الموصل HTTP عام غير مشفر، والروابط ذات بيانات اعتماد، وإعادة التوجيه التي قد تسرب التوكن، ويحجب أجسام أخطاء الخدمات. لا تُجرى أي مكالمات ما لم يضف المشغل `--execute-sandbox` وcase IDs صريحة.

`/readyz` وشهادة هيئة الفهرس ونسخة التضمين، وصلاحية corpus المرئي للمستأجر، واتصال KG، وجهوزية model/provider، يجب قياسها مستقلًا في Railway. **200 `/healthz` لا يكفي**، و`424 TENANT_CORPUS_EMPTY` نقص معرفة وليس نجاحًا.

## 5. قواعد القبول والحالات الصعبة

| الشرط | قرار الموصل |
|---|---|
| المستأجر أو الحقل في الرد لا يطابق الطلب | `FAIL` |
| استرجاع وثيقة مستأجر آخر أو وثيقة بلا نطاق | `FAIL` |
| مستشار يعلن `go` أو KG/RAG يملك سلطة قرار | `FAIL` |
| ذاكرة الحقل التاريخية غير ظاهرة عند إلزامها | `INCONCLUSIVE` |
| RAG معطل/فارغ لحالة معرفية إيجابية | `BLOCKED` |
| RAG معطل في الحالة السلبية `J02-C03` مع سبب صريح ومراجع فارغة | `ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY` |
| الاستشهاد بلا URI أو Revision أو مرجع عالمي بلا جهة وترخيص | `INCONCLUSIVE` |
| لا إيصال تدقيق مستديم | `INCONCLUSIVE` |
| نجاح جميع فحوص الرد | `ADVISOR_CONTRACT_PASS_ONLY`، **لا نجاح للمهمة الزراعية** |

**تنبيه علمي:** جودة نموذج لغوي أو RAG لا تثبت صحة جرعات أو توصية زراعية؛ المرجع المحلي، المصدر المختبري، والضوابط والاعتماد البشري ما زالوا مطلوبين. لا تدخل نتائج التقييم الصناعي في تدريب إنتاجي أو في Qdrant العام، كي لا تُلوَّث مجموعة الاختبار أو تتسرب توقعات الإجابة.

## 6. ربط المكونات الأخرى

- **soil-service / مؤشرات التربة:** عينة ذات تاريخ/عمق/طريقة ← سياق المستشار ← تحقق 4R في الخدمة المالكة ← تصريح تنفيذ منفصل.
- **weather-service وweather-signal-engine:** المرصود والتوقع بتاريخيهما ← ميزان الماء ← إنذار/خطة، دون تحويل التوقع إلى رصد.
- **raster-service / vegetation-analysis-service / indicators-service:** scene QA، polygon، LST، NDVI/NDMI ← شذوذ مؤسس ← كشف ميداني ← عينة قبل التشخيص النهائي.
- **MCP / supervisor-agent:** سياق مرجعي/مساند لا يتجاوز مالك القرار ولا يرسل أدوات مؤثرة من هذا الموصل.
- **guardrails-engine / decision-service / field_intelligence_coordinator:** فصل الاقتراح عن قرار الاعتماد وعن سلطة التنفيذ؛ ترحيل SoR يتطلب قرارًا منفصلًا.
- **actuator-service / water ledger / maintenance:** أمر معتمد ثم دليل مادي ثم قياس؛ الإقرار الشبكي وحده ليس رية.
- **ERP / inventory / outcome:** عملية فعلية بمعرّف ثابت، تسوية الكمية والتكلفة؛ الربط بالتوصية والقرار عند قياس نتيجة S1 وS2.
- **model-registry-adapter / ai-generation:** إعادة تقييم النموذج على موسم محجوز، عدم تدريب النسخة نفسها على مجموعة تقييمها، ونشر بعد حوكمة.
- **frontend / mobile / notification / TTS:** عرض مصادر الثقة والنقص والفعل المصرح به، وعدم تحويل كلمة «اقتراح» إلى «تم التنفيذ».

هذه وصلات قبول هندسية، ولا تدعي أن كل خدمة منشورة ومفعلة اليوم.

## 7. الشواهد المصدرية المراجعة

- `services/ai_agronomist/main.py` — `AdvisorQuery` و`POST /v1/query`.
- `services/ai_agronomist/ai_evidence_runtime.py` — جلب حالة الحقل، توسعة KG، مسار RAG، ذاكرة سنتين، فصل سلطة القرار، إيصال `ai-advice`.
- `services/rag-retrieval/main.py` — `POST /v1/search`، حراسة المستأجر، `TENANT_CORPUS_EMPTY`، readiness.
- `services/sahool-platform/core/rag/production_qdrant.py` — annotation metadata وsource_uri/source_revision وdecision_authority.
- `docs/architecture/RAG_SERVICE_WIRING_AND_TRUTH_20261114.md` — حدود توصيل واستحقاق السلطة.

**الحد المتبقي:** لم يوجد في هذه الجلسة اتصال Sandbox جاهز وموثَّق بالهوية لإجراء probe؛ لذلك نتائج الربط `CONTRACT_MAPPED_ONLY` ونتائج جميع السيناريوهات `NOT_RUN`. لا ينبغي إطلاق النشر أو أي كتابة إنتاجية لهذا الغرض.
