import { useCallback, useEffect, useRef, useState } from 'react';
import { clearOfflineQuoteDraft, readOfflineQuote, rememberOfflineQuote } from '../../lib/offlineQuoteDraft';
import { kongApi } from '../../services/api/client';
import { getAuthScope, getTenantId } from '../../lib/authStorage';
import { readAquiferPlanEvidence, type AquiferPlanEvidence } from '../../lib/aquiferPlanEvidence';
import { attachStoredMpc, attachNetworkPlan, matchesAttachedNetworkPlan, bindLifecycleField, canAttachStoredMpc, readStoredMpcStatus, readLifecycleEvidence, type Comparison } from '../../lib/energyLifecycleEvidence';

const labels = {grid:'الشبكة', diesel:'الديزل', solar:'الشمس'};
const scopeLabels = {
  same_declared_scope: 'نطاق مصرح به متجانس',
  different_or_mixed_scope: 'نطاق مختلف أو مختلط — العائد محجوب',
  manual_scope_unverified: 'نطاق يدوي غير متحقق — العائد تقديري',
  not_reported: 'النطاق غير مبلغ عنه — العائد محجوب',
} as const;
const template = {
  currency: 'YER', horizon_years: 10, discount_rate: 0.05, baseline: 'grid',
  options: Object.keys(labels).map(source=>({
    source, source_ref:'', annual_delivered_m3:null,annual_energy_kwh:null,
    energy_price_per_kwh:null,annual_maintenance:null,
    boq:[{item:'',unit:'',quantity:null,unit_price:null,service_life_years:null}],
  })),
};

function CapitalLines({lines}: {lines: Comparison['sharedCapital']}) {
  if (!lines.length) return null;
  return <ul className="space-y-2 text-xs">
    {lines.map((line,i)=><li key={i} className="border-t border-slate-700 pt-1">
      <p>{line.item}: {line.quantity.toLocaleString('ar')} {line.unit} × {line.unitPrice.toLocaleString('ar')} — {line.amount.toLocaleString('ar')}</p>
      <p>العمر التشغيلي (سنة): {line.serviceLifeYears}</p>
      {line.quantitySourceRef && <p>مرجع الكمية: {line.quantitySourceRef}</p>}
      {line.quantitySourceDigest && <p>بصمة مصدر الكمية: <code className="break-all">{line.quantitySourceDigest}</code></p>}
      {line.rateSourceRef && <p>مرجع سعر الوحدة: {line.rateSourceRef}</p>}
    </li>)}
  </ul>;
}

type ComparisonProps = {authScope:string;areaHa:number;fieldId?:string;activeSeasonId?:string|null;networkPlan?:unknown};

export default function EnergyLifecycleComparison(props: ComparisonProps) {
  // A new owner/context must never inherit either a quote or an in-flight reply.
  const key = JSON.stringify([props.authScope, getAuthScope(), getTenantId(), props.fieldId,
    props.activeSeasonId, props.areaHa, props.networkPlan !== undefined, props.networkPlan]);
  return <ScopedComparison key={key} {...props}/>;
}

function ScopedComparison({authScope,areaHa,fieldId,activeSeasonId,networkPlan}: ComparisonProps) {
  const tenant = getTenantId();
  const draftKey=fieldId && tenant && authScope && authScope===getAuthScope() && networkPlan===undefined
    ? JSON.stringify([authScope,tenant,fieldId,activeSeasonId,areaHa]) : '';
  const [input,setInput]=useState(()=>readOfflineQuote(draftKey));
  const [comparison,setComparison]=useState<Comparison|null>(null);
  const [aquiferRecord,setAquiferRecord]=useState<{
    evidence: AquiferPlanEvidence; status: 'verified' | 'degraded' | 'blocked';
    authScope: string; tenantId: string; fieldId: string; seasonId: string;
  }|null>(null);
  const aquiferEvidence = aquiferRecord && aquiferRecord.authScope===authScope &&
    aquiferRecord.authScope===getAuthScope() && aquiferRecord.tenantId===getTenantId() &&
    aquiferRecord.fieldId===fieldId && aquiferRecord.seasonId===activeSeasonId && networkPlan===undefined
    ? aquiferRecord.evidence : null;
  const blockedAquifer = aquiferEvidence!==null && aquiferRecord?.status==='blocked';
  const [error,setError]=useState('');
  const revision=useRef(0);
  const [loadingSchedule,setLoadingSchedule]=useState(false);
  const schedulePending=useRef(false);
  // The re-entry guard is released outside loadStoredSchedule: its finally runs after an await,
  // and require-atomic-updates rejects writing a ref there that the same call read before it.
  function releaseSchedule(){
    schedulePending.current=false;setLoadingSchedule(false);
  }
  async function loadStoredSchedule(){
    if(schedulePending.current || !fieldId || !activeSeasonId?.trim() || getAuthScope()!==authScope) return;
    const request=++revision.current;
    setError('');setComparison(null);setAquiferRecord(null);
    try {
      const submitted=JSON.parse(input);
      if(!canAttachStoredMpc(submitted,fieldId)) throw new Error('manual scenario required');
      const tenantId=getTenantId();
      schedulePending.current=true;setLoadingSchedule(true);
      const {data}=await kongApi.post(`/api/v1/fields/${encodeURIComponent(fieldId)}/irrigation/mpc/hourly-recommendation`,
        {horizon_hours:24,persist:true,expected_season_id:activeSeasonId},{expectedAuthScope:authScope});
      if(request!==revision.current || getAuthScope()!==authScope || getTenantId()!==tenantId) return;
      const status=readStoredMpcStatus(data,fieldId,tenantId,activeSeasonId);
      if(!status) throw new Error('missing persisted owner schedule');
      const budget=readAquiferPlanEvidence(data,fieldId);
      if(budget.kind==='invalid') throw new Error('invalid aquifer evidence');
      if(status==='blocked'){
        setAquiferRecord({evidence:budget,status,authScope,tenantId,fieldId,seasonId:activeSeasonId});
        return;
      }
      const scenario=attachStoredMpc(submitted,data,fieldId,tenantId,activeSeasonId);
      if(!scenario) throw new Error('missing persisted owner schedule');
      setInput(JSON.stringify(scenario,null,2));
      setAquiferRecord({evidence:budget,status,authScope,tenantId,fieldId,seasonId:activeSeasonId});
    } catch {
      if(request===revision.current && getAuthScope()===authScope) setError('تعذر ربط توصية الري المحفوظة. تحقق من بيانات الحقل والموسم ومن أن البدائل الثلاثة تستخدم كميات يدوية. لم تُستبدل المدخلات.');
    } finally {
      releaseSchedule();
    }
  }
  const compare = useCallback(async (expectedDigest?: string)=>{
    if(schedulePending.current || getAuthScope()!==authScope) return;
    const request=++revision.current;
    setError('');setComparison(null);
    try {
      const tenantId=getTenantId();
      const scenario=bindLifecycleField(JSON.parse(input),fieldId);
      if(networkPlan !== undefined && !matchesAttachedNetworkPlan(scenario,networkPlan,fieldId)) throw new Error('changed common duty');
      if(!scenario) throw new Error('invalid field-bound lifecycle scenario');
      const {data}=await kongApi.post('/api/v1/economics/feasibility',{
        area_ha:areaHa, yield_t_per_ha:0, price_per_t:0, lifecycle_scenario:scenario,
        ...(expectedDigest && { expected_lifecycle_digest: expectedDigest }),
      },{expectedAuthScope:authScope});
      if(request!==revision.current || getAuthScope()!==authScope || getTenantId()!==tenantId) return;
      const result=readLifecycleEvidence(data,areaHa,scenario,tenantId,fieldId);
      if(!result || (expectedDigest && result.evaluationDigest !== expectedDigest))
        throw new Error('incomplete or mismatched evidence');
      setComparison(result);
    } catch (reason) {
      if(expectedDigest && request===revision.current && getAuthScope()===authScope &&
         (reason as {response?: {status?: number}} | null)?.response?.status === 409) {
        setError('تغيّر التقييم. أعد المقارنة لمراجعة النتائج الحالية.');
        return;
      }
      if(request===revision.current && getAuthScope()===authScope) setError('تعذرت المقارنة. تحقق من الحقل المحدد وملف عروض الأسعار والعملة ومصدر كل بديل.');
    }
  },[authScope,fieldId,areaHa,input,networkPlan]);

  useEffect(()=>{
    // Reconnection can remount the field card during data refresh.
    const save=()=>{
      if(draftKey && !aquiferRecord && authScope===getAuthScope() && tenant===getTenantId()){
        rememberOfflineQuote(draftKey,input);
      }else clearOfflineQuoteDraft();
    };
    if(readOfflineQuote(draftKey)!==input || !input || aquiferRecord) clearOfflineQuoteDraft();
    if(!navigator.onLine) save();
    window.addEventListener('offline',save);
    return ()=>window.removeEventListener('offline',save);
  },[draftKey,input,authScope,tenant,aquiferRecord]);

  useEffect(()=>{
    // Revalidate quotes only, never replay the schedule writer.
    let pending = false;
    const contextChanged = () => {
      if(getAuthScope()===authScope && getTenantId()===tenant) return false;
      revision.current++;
      clearOfflineQuoteDraft();setComparison(null);setInput('');setError('');setAquiferRecord(null);
      return true;
    };
    const invalidate = () => {
      revision.current++;
      setComparison(null);
      if(comparison) setError('تعذر تأكيد صلاحية التقييم. أعد المقارنة بعد الاتصال.');
    };
    const refresh = () => {
      if(contextChanged() || !comparison || pending || document.visibilityState==='hidden') return;
      if(!comparison.evaluationDigest || !navigator.onLine){invalidate();return;}
      pending=true;
      void compare(comparison.evaluationDigest);
    };
    // Unpinned quotes expire at the deadline even in a background tab.
    // Pinned quotes only revalidate when visible; never send a background request.
    const deadline = comparison ? window.setTimeout(()=>{
      if(!comparison.evaluationDigest){
        if(!contextChanged()) invalidate();
      }else refresh();
    }, 300_000) : undefined;
    window.addEventListener('focus',refresh);
    window.addEventListener('storage',contextChanged);
    window.addEventListener('offline',invalidate);
    document.addEventListener('visibilitychange',refresh);
    return ()=>{
      if (deadline !== undefined) window.clearTimeout(deadline);
      window.removeEventListener('focus',refresh);
      window.removeEventListener('storage',contextChanged);
      window.removeEventListener('offline',invalidate);
      document.removeEventListener('visibilitychange',refresh);
    };
  },[authScope,tenant,comparison,compare]);

  return <details className="mt-4 border-t border-slate-700 pt-3"><summary>مقارنة دورة حياة الشبكة والديزل والطاقة الشمسية</summary>
    <p>أدخل عروض الأسعار بعملة واحدة. تشمل تكلفة الطاقة لكل kWh كلفة الوقود المحوّل إلى كهرباء للديزل. يتطلب العائد المقارن حجم مياه سنويًا متكافئًا ونطاق طاقة متجانسًا؛ العائد اليدوي تقديري ونطاقه غير متحقق.</p>
    {networkPlan !== undefined && <p>مقارنة أسعار لنفس خدمة البوستر المحاكاة فقط، وليست محاكاة مستقلة للشبكة أو الديزل. المساحة تصميمية مدخلة، والفترة غير معمّمة على السنة؛ الساعات الأخرى مفترضة بلا ري. لا تشمل طاقة الآبار أو إثبات ملكية أو أمر تشغيل.</p>}
    <button type="button" onClick={()=>{
      revision.current++;setComparison(null);setError('');setAquiferRecord(null);
      const draft=networkPlan === undefined ? template : attachNetworkPlan(template,networkPlan,fieldId);
      if(!draft){setInput('');setError('لا توجد محاكاة ساعية صالحة لهذا الحقل.');return;}
      setInput(JSON.stringify(draft,null,2));
    }}>{networkPlan === undefined ? 'تحميل قالب إدخال الأسعار' : 'تحميل قالب الأسعار وربط المحاكاة الحالية'}</button>
    <label className="block">بنود الكميات والأسعار والافتراضات (JSON)
      <textarea dir="ltr" className="block w-full bg-slate-900" rows={8} value={input} onChange={e=>{revision.current++;setInput(e.target.value);setComparison(null);setError('');setAquiferRecord(current=>current?.status==='blocked' ? current : null);}}/></label>
    {networkPlan === undefined && fieldId && !activeSeasonId?.trim() && <p className="text-xs">يلزم موسم نشط معروف لربط توصية الري المحفوظة.</p>}
    {networkPlan === undefined && fieldId && activeSeasonId?.trim() && <><p className="text-xs">يمكنك حفظ توصية ري للحقل والموسم النشط لمدة 24 ساعة وربط بصمتها بالبدائل الثلاثة بدل كميات الماء والطاقة اليدوية. لا يُرسل أمر تشغيل، ولا يُعمَّم اليوم على السنة؛ الساعات الأخرى غير ممثلة.</p>
      <button type="button" disabled={loadingSchedule || !input.trim()} onClick={loadStoredSchedule}>{loadingSchedule ? 'جارٍ حفظ التوصية' : 'احفظ توصية الحقل واربطها بالبدائل'}</button></>}
    {aquiferEvidence?.kind==='not_reported' && <p role="status">لم يُبلّغ مصدر التوصية عن حصة جوفية؛ لا يثبت ذلك عدم وجود بئر أو حق سحب.</p>}
    {aquiferEvidence?.kind==='available' && <details className="mt-2 border-t border-slate-700 pt-2" data-testid="aquifer-plan-evidence">
      <summary>أدلة الحصة الجوفية التي قيّدت توصية الري</summary>
      <p>المتبقي وقت إعداد التوصية (م³): <bdi>{aquiferEvidence.remaining}</bdi> — أصغر متبقٍ بين الفترات، وليس كمية محجوزة أو قياسًا ميدانيًا.</p>
      <p>نافذة الخطة: <bdi>{aquiferEvidence.start}</bdi> — <bdi>{aquiferEvidence.end}</bdi></p>
      <p>بصمة الخطة: <code className="break-all">{aquiferEvidence.digest}</code></p>
      <ul>{aquiferEvidence.periods.map(p=><li key={p.budgetId + ':' + p.start} className="border-t border-slate-700 py-1">
        <p>مرجع الحصة: <bdi>{p.budgetId}</bdi> — الإصدار: <bdi>{p.version}</bdi></p>
        <p>مرجع جهة الاعتماد: <bdi>{p.authorityRef}</bdi> — المورد المشترك: <bdi>{p.sharedResource}</bdi></p>
        <p>الفترة: <bdi>{p.start}</bdi> — <bdi>{p.end}</bdi>؛ المتبقي (م³): <bdi>{p.remaining}</bdi></p>
        <p>بصمة الحصة: <code className="break-all">{p.budgetDigest}</code></p>
      </li>)}</ul>
      <p>الدليل تاريخي مرتبط بالتوصية المحفوظة فقط. يتطلب السحب حجزًا ذريًا وإعادة تحقق لدى مالك المورد؛ هذه المقارنة لا تمنح إذن تشغيل.</p>
    </details>}
    <button type="button" disabled={loadingSchedule || !input.trim()} onClick={()=>void compare()}>قارن تكاليف الطاقة</button>
    {blockedAquifer && <p role="alert">توصية الري محجوبة لدى المحرك المالك. هذا دليل تاريخي مستقل؛ لم تُربط بالبدائل ولم تُستبدل المدخلات اليدوية.</p>}
    {error && <p role="alert">{error}</p>}
    {comparison && <><p className="text-xs">هذه تقديرات من عروض الأسعار أو المحاكاة وليست قياسات أو تكاليف مسجلة.</p><table><caption>تقديرات بالعملة {comparison.currency}</caption><thead><tr>{['المصدر','تكلفة التأسيس','التشغيل السنوي','التكلفة المخصومة','العائد الإضافي %','مقارنة نطاق الطاقة'].map(x=><th key={x}>{x}</th>)}</tr></thead>
      <tbody>{comparison.options.map(r=><tr key={r.source}><th>{labels[r.source]}</th>{[r.capex,r.annual_opex,r.discounted_cost,r.incremental_roi_pct].map((n,i)=><td key={i}>{n==null?'—':n.toLocaleString('ar')}</td>)}<td>{scopeLabels[r.energyScopeComparison]}</td></tr>)}</tbody></table>
      {!comparison.evaluationDigest && <p role="status">نتيجة غير مثبتة ببصمة تقييم. أعد المقارنة قبل الاعتماد عليها.</p>}
      {comparison.evaluationDigest && <section>
        <p>بصمة تقييم دورة الحياة <code dir="ltr" className="break-all">{comparison.evaluationDigest}</code></p>
        <button type="button" onClick={()=>void compare(comparison.evaluationDigest)}>تحقق من ثبات التقييم</button>
        {comparison.options.some(r=>r.finance) && <>
          <p>تمثل المؤشرات وفورات التكلفة قياسًا بالبديل المرجعي، دون إيرادات المشروع. المدخلات اليدوية تقديرية.</p>
          <table><caption>وفورات البدائل بالعملة {comparison.currency}</caption>
            <thead><tr><th>المصدر</th><th>صافي القيمة الحالية</th><th>العائد الداخلي</th><th>سنة الاسترداد المستدام</th></tr></thead>
            <tbody>{comparison.options.map(r=>r.finance && <tr key={r.source}>
              <th>{labels[r.source]}</th>
              <td>{r.finance.npv.toLocaleString('ar')}</td>
              <td>{r.finance.irrFraction?.toLocaleString('ar',{style:'percent',maximumFractionDigits:2}) ?? '—'}</td>
              <td>{r.finance.paybackYear?.toLocaleString('ar') ?? '—'}</td>
            </tr>)}</tbody>
          </table>
        </>}
      </section>}
      {comparison.sharedCapital.length > 0 && <details className="mt-2 border-t border-slate-700 pt-2"><summary>بنود التأسيس المشتركة بين البدائل</summary><p className="text-xs">مدرجة بالفعل في تكلفة كل بديل؛ لا تضفها مرة أخرى.</p><CapitalLines lines={comparison.sharedCapital}/></details>}
      {comparison.options.map(r=><details key={r.source} className="mt-2 border-t border-slate-700 pt-2"><summary>أدلة تقدير {labels[r.source]}</summary>
        <p>مرجع العرض: {r.sourceRef}</p>
        <CapitalLines lines={r.capital}/>
        <p>المياه السنوية (م³): {r.water.value.toLocaleString('ar')} — {r.water.basis==='derived'?'مشتقة من المحاكاة':'مدخل يدوي'}</p>
        <p>الطاقة السنوية (kWh): {r.energy.value.toLocaleString('ar')} — {r.energy.basis==='derived'?'مشتقة من المحاكاة':'مدخل يدوي'}</p>
        {r.derivation && <details className="mt-2"><summary>مصادر فترات المحاكاة</summary>
          <p>بصمة اشتقاق الكميات من المحرك: <code className="break-all">{r.derivation.digest}</code></p>
          <ul className="space-y-2 text-xs">{r.derivation.periods.map(p=><li key={p.sourceDigest} className="border-t border-slate-700 pt-1">
            <p>مرجع الفترة: {p.sourceRef} — {p.representedHours.toLocaleString('ar')} ساعة ممثلة سنويًا</p>
            <p>نوع المصدر: <code>{p.sourceKind}</code></p>
            {p.sourceKind==='hourly_energy_aware_mpc'
              ? <><p>الحقل: {p.ownerSubject.fieldId ?? 'غير محدد'} — الموسم: {p.ownerSubject.seasonId ?? 'غير محدد'}</p>
                  <p>إصدار المحرك: <code>{p.ownerSubject.solverVersion ?? 'غير محدد'}</code></p></>
              : <><p>الحقل المعلن: {p.ownerSubject.fieldId ?? 'غير محدد'} — لا يثبت ملكية الحقل أو الموسم.</p><p>مرجع خطة الخزان: {p.ownerSubject.planSourceRef ?? 'غير محدد'}</p></>}
            <p>بداية نافذة المحاكاة: <code>{p.ownerSubject.windowStart ?? 'غير محددة'}</code></p>
            <p>حالة المصدر: <code>{p.ownerSubject.status ?? 'غير محددة'}</code></p>
            <p>نطاق الطاقة: {p.energyScope==='booster_pump_only'?'مضخة التعزيز فقط — لا يشمل ضخ البئر':'الطاقة المحددة بقدرة الري في محرك MPC'}</p>
            <p>حيازة المصدر: {p.custody==='stored_tenant_record'?'سجل المستأجر المخزن':'مقدم من المستخدم'}</p>
            <p>تحقق المحتوى حسب المحرك: {p.contentVerified===true?'مؤكد':p.contentVerified===false?'غير مؤكد':'غير قابل للتحقق'}</p>
            <p>بصمة المصدر: <code className="break-all">{p.sourceDigest}</code></p>
            <p>بصمة المحتوى المستلم: <code className="break-all">{p.receivedContentDigest}</code></p>
          </li>)}</ul>
          <p>هذه سجلات محاكاة؛ لا تثبت قياسًا ميدانيًا أو تحققًا مستقلًا. تطابق حجم المياه لا يثبت تكافؤ نطاق الطاقة بين البدائل.</p>
        </details>}
        {!r.comparableWaterService && <p role="status">خدمة المياه غير مكافئة للبديل المرجعي؛ لا يصح استخدام العائد الإضافي للمقارنة.</p>}
        {[...new Set([...r.water.limitations,...r.energy.limitations])].map(l=><p key={l} className="text-amber-300">قيد الدليل: <code>{l}</code></p>)}
        <p>بصمة التتبع من المحرك: <code className="break-all">{r.traceabilityDigest}</code></p>
      </details>)}
      </>}
  </details>;
}
