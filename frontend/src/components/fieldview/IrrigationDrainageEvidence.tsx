import type { IrrigationDrainageEvidence as Evidence } from '../../lib/irrigationDecisionAids';

/** Presentation only: the session-scoped recommendation hook validates the owner reference. */
export default function IrrigationDrainageEvidence({ assessment }: { assessment?: Evidence }) {
  return <section className="text-[11px] border rounded-lg p-2" data-testid="irrigation-drainage-evidence">
    <div className="font-bold">دليل الصرف المستخدم في التوصية — قراءة فقط</div>
    {!assessment ? <p>لا يوجد مرجع صرف متحقق منه ضمن هذه التوصية.</p> : <>
      <div>المرجع: <bdi>{assessment.assessment_id}</bdi> · الإصدار: <bdi>{assessment.assessment_version}</bdi></div>
      <div>تاريخ التقييم: <bdi>{assessment.generated_at}</bdi></div>
      <div>حاجة الصرف: <bdi>{assessment.drainage_need ?? 'غير معروفة'}</bdi> · مؤشر الغدق: {assessment.risk ?? 'غير معروف'}</div>
      {assessment.limitations.length > 0 && <div>قيود التقييم: {assessment.limitations.join('، ')}</div>}
    </>}
    <p>هذا الدليل ليس اعتمادًا محليًا أو إثباتًا لكفاية الصرف أو إذنًا بالتنفيذ.</p>
  </section>;
}
