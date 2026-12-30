import type { ScientificAssessment } from '../services/api/fieldRecommendation';

const labels: Record<string,string> = {available:'متاح',missing:'مدخلات ناقصة',disabled:'معطّل',invalid:'بيانات غير صالحة',unavailable:'تعذّر الحساب'};
export function ScientificResults({assessment, factsId}:{assessment?:ScientificAssessment; factsId:string}) {
  if(!assessment) return null;
  if(assessment.schema!=='measurement_science.v1' || assessment.facts_id!==factsId ||
    assessment.decision_authority!=='none' || assessment.calibrated!==false || !Array.isArray(assessment.analyses)) {
    return <p>تعذّر مطابقة التحليلات مع هذه القراءات.</p>;
  }
  return <details className="space-y-2">
    <summary className="cursor-pointer font-semibold">الحسابات الزراعية ومدخلاتها</summary>
    <p>تقديرات مرجعية للمراجعة. لا تمنح إذنًا للتشغيل ولا تثبت معايرة النموذج في الحقل.</p>
    {assessment.analyses.map((a,i)=>{
      if(!a || typeof a.label_ar!=='string'|| typeof a.note_ar!=='string' ||
        !Object.hasOwnProperty.call(labels,a.status) || ![a.missing,a.inputs].every(c=>Array.isArray(c)&&c.every(x=>typeof x==='string')) ||
        !Array.isArray(a.outputs)) return null;
      return <section key={i} className="space-y-1 border-t border-slate-600 py-2">
        <h4 className="font-semibold">{a.label_ar} · {labels[a.status]}</h4>
        {a.status==='available' && !a.missing.length && a.outputs.map((o,j)=> o && typeof o.label_ar==='string' &&
          typeof o.unit==='string' && (Number.isFinite(o.value)||typeof o.value==='string') ?
          <p key={j}>{o.label_ar} · <bdi>{o.value} {o.unit}</bdi></p>:null)}
        <p>{a.note_ar}</p>
        {a.inputs.length>0 && <p>المدخلات · {a.inputs.join('، ')}</p>}
        {a.missing.length>0 && <p>المطلوب · {a.missing.join('، ')}</p>}
      </section>;
    })}
  </details>;
}
