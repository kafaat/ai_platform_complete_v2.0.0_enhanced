/** من طلب التنفيذ لا يوثّق نتيجته، ومن اعتمد القرار لا يفوّض إرساله: تُقال قبل المحاولة وعند الرفض. */
export const INDEPENDENCE = {
  verify: 'أنت من طلب هذا التنفيذ، ولا يوثّق أحد نتيجة طلبه بنفسه. اطلب من مالك أو مدير آخر في منشأتك أن يتحقّق منها.',
  authorize: 'أنت من اعتمد هذا القرار، ولا يفوّض أحد إرسال ما اعتمده بنفسه. اطلب من مالك أو مدير آخر في منشأتك أن يفوّضه.',
};
const REFUSED = new Map<unknown, string>([
  ['independent_verifier_required', INDEPENDENCE.verify],
  ['separation_of_duties_violation', INDEPENDENCE.authorize],
]);

/** سبب خدمة القرار كما هو: المنصّة تعيد جوابها كاملًا داخل detail. ورفضٌ معروف يعني أنّ شيئًا لم يُحفظ. */
export function refusalOf(error: unknown): string | undefined {
  let detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (detail && typeof detail === 'object') detail = (detail as { detail?: unknown }).detail;
  return REFUSED.get(detail);
}
