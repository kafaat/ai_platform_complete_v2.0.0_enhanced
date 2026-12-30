# D04 · حدود الحساب والشهادة وسلطة القرار

هذه خريطة للسلوك المنفذ محلياً. تبقى مدد الحذف وسياسات الاستبقاء خاضعة لمالك البيانات. لا يغيّر هذا العمل الجداول أو مدة صلاحيتها.

| العملية | المالك والمرجع | أثر الطلب ومدة الاحتفاظ |
| --- | --- | --- |
| calculate وinteractive-calculate وnetwork-calculate | حاسبات sahool-platform في irrigation_engineering_workspace | معاينة مدخلات فقط. ترجع design_preview وpersisted=false وdispatch_authorized=false. لا يُكتب سجل في irrigation_engineering_calculations لمجرد الحساب ولا تُصدر شهادة. |
| حفظ مخطط أصل | كاتب المنصة commissioning/certificates عند record=asset_design | يحتفظ بالإصدارات في irrigation_system_specifications من v185. تعرض AssetDesignEntry هذه العملية فقط من فروع الكاتب. لا يحوّل حفظ التصميم إلى اختبار تشغيل. |
| نشر رسم القدرة | مستودع المنصة persisted_canonical_repositories | أمر مستقل يكتب canonical_irrigation_capability_graphs ضمن المستأجر. لم يُربط بزر الحساب. يظل نشر الرسم في الجرد بانتظار مستهلك مخوّل. |
| أدلة التشغيل الأقدم | منسق الري يقرأ irrigation_executability_gates من v177 | تبقى الأدلة والشهادات وجداول البوابة التاريخية مستقلة عن مواصفات v185 وعن شهادات v186. لا يُنسخ حكم بينها أو يُدمج سجلان اعتماداً على تشابه الاسم. |
| إصدار شهادة رقمية | كاتب commissioning/certificates في المنصة بطلب شهادة مع اختبارات ومراجعها | تحفظ v186 الإصدارات في irrigation_commissioning_certificates_v2. سجلات الاختبارات في irrigation_commissioning_tests_v2 مستقلة. يتطلب الإصدار طلباً صريحاً عبر API. |
| قراءة شهادة | GET commissioning/systems/{system_id}/current | يختار المالك أحدث إصدار ثم يتحقق من الحالة والصلاحية والنطاق. لا يعود لإصدار قديم عند انتهاء الأحدث أو سحبه. تقارن الشاشة هوية النظام والحقل والمستأجر وتلغي العرض عند انتهاء المدة أو تغير السياق. |
| أهلية سيناريو | commissioning/authorize في المنصة | تقييم عابر للفرضيات. يتحقق المالك من النسخة السارية للوضعين الآلي والمراقب. القيم execution_allowed وauthorization_digest تصف السيناريو وحده. لا يكتب في irrigation_execution_authorizations_v2 ولا يُنشئ طلباً أو رسالة جهاز. يُرفض الوضع غير المعروف. |
| تفويض الإرسال | decision-service | ترتبط decision_dispatch_authorizations بخطة decision_execution_plans والنسخة والسياسة ومدة الصلاحية. يحتاج إنشاء decision_execution_requests إجراء مستقلاً. تحفظ الخدمة الأصل وتعيد فحص شروطه. |

لا يوجد في هذه الشريحة سبب لإضافة كاتب لجدول التفويض في v186 أو حذف الجدول. عند اشتراط تدقيق دائم يُربط السجل المملوك بخطة القرار ومدة صلاحيتها بعد اعتماد المالك. يبقى عرض الأهلية منفصلاً عن الموافقة والتشغيل.
