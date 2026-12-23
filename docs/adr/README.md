# سجلّات قرارات المعماريّة (ADR)

استجابةً لتوصية المراجعة (#1): توثيق القرارات المعماريّة المهمّة.
كلّ ADR يوثّق: السياق، القرار، العواقب.

- ADR-0001: تجريد مزوّد ERP
- ADR-0036: قاطع دائرة MCP
- ADR-0037: سلسلة تفسير القرار (explainability)
- ADR-0032: متحكّم الريّ التنبّؤيّ الهرميّ المعجميّ (Lexicographic MPC) — سلّم أولويّات غير قابل للمقايضة الماليّة (حماية المحصول≻ماء/طاقة≻حدّ إنتاج≻هامش)، توصية-فقط، الطاقة `not_modelled` حتى المرحلة 2.
- ADR-0038: الرسم المعرفيّ مخزنٌ مرجعيّ عامّ فقط (#1472) — حارس كتابة يرفض أيّ عقدة أو علاقة تحمل مُعرّف مستأجر أو مزرعة أو حقل أو مستخدم أو تُعلَّم خاصّة؛ القراءة عامّة لكلّ المستأجرين و`X-Tenant-Id` للمصادقة فقط. البديل المرفوض: تقسيم المخزن بالمستأجر.
- ADR-0035: معايرة المحرّك الفيزيائيّ بالذكاء الاصطناعيّ (PHYSICS-AI-CALIBRATION-01) — قرار مرجعيّ معتمد؛ **البناء محجوب** حتى تحقّق `build_unlock` حرفيًّا (دفتر المياه + SIM-GOLDEN + أهليّة المواسم + البرهان السلبيّ).
- ADR-0039: الحدّ الأدنى لنشر تطبيق iOS هو 15.5 (قرار المالك 2026-11-29، جاء مع #1686 عبر #1689) — Podfile وRunner.xcodeproj و`AppFrameworkInfo.plist` على القيمة نفسها؛ يُسقط الأجهزة التي تبقى دون iOS 15.5.
- ADR-0040: سياسات UPDATE الخمس لأدوار مالكي الإيجار في R27 مستثناة من حارس `WITH CHECK (true)` (قرار المالك 2026-12-16، #1880) — الاستثناء للنصوص الخمسة حرفيّاً وفي v307 وحده، ويفشل الحارس إن غاب أحدها أو ظهر في ملفّ آخر. تعديل 2026-12-16: تصحيح أعمدة منح UPDATE (تشمل في `iot_command_dispatch` أعمدة النتيجة) وتشديد الحارس على `USING` غير المشروط بلا `WITH CHECK` وعلى صيغ الصدق التافهة.
- ADR-0041: v310 تُدخل تغييرات staging اليدويّة في R33–R45 إلى البيان، وتحقّق v307 يقبل بنود R45 الخمسة على أدوار R27 غائبةً أو بنصّها الحرفيّ فقط (مقترح؛ يغيّر v307 المدموج فيحتاج قبول المالك) — العمّال الثلاثة NOLOGIN بلا كلمة مرور.
- ADR-0043: الجداول ذات الكاتبين صار لكلّ منها كاتب واحد: المنصّة لـ`notification_delivery` و`market_sales_listings`، وauth يكتب في `auth_audit_log` (v313، v314؛ `audit_log_all` يقرأ السجلّين) (DW-01–DW-03، #1999).
- ADR-0044: أحداث مهامّ الحقل تمرّ بصندوق صادر المالك (DATA-01، قرار المالك 2026-12-22 «Owner outbox») — `field-management-service` يكتب المهمّة وصفّ `field_task_event_outbox` (v315) في معاملة واحدة، ومُرحِّل المنصّة ينقلها إلى `events` بلا تكرار.
- ADR-0052: الأدوار باقية والاختصاص سمة منفصلة يقرؤها الخادم من `user_specialty_events` (v317، إلحاقيّ، يمنحه المالك لغيره)، مع فصل المعتمِد عن المُعِدّ (F180-N04، قرار المالك 2026-12-23، الخيار 1).
- ADR-0053: المسارات الداخليّة تُثبت مستأجرها بتأكيد W0-05 الموقَّع (المستشار، الرسم المعرفيّ، rag-retrieval؛ مفتاح لكلّ قفزة، ومستخدمو البوّابة بتوكنهم)، ونطاق المزرعة من الخادم لا من غيابه (F180-N06، قرار المالك 2026-12-23، الخيار 1).
- ADR-0054: سجلّ تدقيق وكيل المستشار قائمة Redis لكلّ مستأجر (`sahool:agent:audit:<tenant>`، EVD-03؛ مقترح، Advisor Hardening 2026-12-23) — حدّ لكلّ مستأجر (1,000) داخل حدّ كلّيّ 16 MiB لا يعتمد على عدد المستأجرين، وانتهاء بعد 90 يوماً بلا كتابة، وعدّاد لكلّ سجلّ مفقود، وقرارات الموافقة في قائمة مستقلّة لا تقصّها تدقيقات الأدوات. ACL يكسب `~sahool:agent:audit:*` و`(+expire ~sahool:agent:audit:*)` ويُنشر قبل المستشار. البديل المرفوض: رفع ذاكرة Redis أو تغيير الإخلاء.

(تُضاف ADRs للقرارات المستقبليّة: schema registry، K8s migration، Vault، إلخ)


## Identifier reconciliation — 2026-09-13

| Historical filename | Canonical identifier and file | Reason |
|---|---|---|
| `0002-circuit-breaker-mcp.md` | [ADR-0036](ADR-0036-circuit-breaker-mcp.md) | ADR-0002 already identifies the farm operations ledger |
| `0003-explainability-lineage.md` | [ADR-0037](ADR-0037-explainability-lineage.md) | ADR-0003 already identifies ledger budget/cost intelligence |

Historical brain entries retain their original references; this table resolves
them without rewriting decision history. ADR-0033 now records the existing
signed-assertion and production Redis nonce implementation.
