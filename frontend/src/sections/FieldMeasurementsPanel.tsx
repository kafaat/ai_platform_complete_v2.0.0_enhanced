import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router';
import { RefreshCw } from 'lucide-react';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { commandId } from '../lib/commandId';
import { inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import {
  loadMeasurements, submitMeasurement, type Change, type MeasurementCommand, type Measurements, type Outcome,
} from '../services/api/fieldMeasurements';
import { MeasurementDetail } from './MeasurementForms';

type Props = {fieldId: string; seasonId?: string | null};
const button = 'inline-flex items-center gap-2 rounded-lg border border-slate-600 px-3 py-2 hover:border-emerald-400 disabled:opacity-50';
const input = 'min-w-0 w-full rounded-lg border border-slate-600 bg-slate-950 p-2';
const groups: Record<string, string> = {
  climate: 'المناخ', soil: 'التربة', remote: 'الاستشعار عن بعد', plant: 'النبات', irrigation: 'الري',
  operational: 'عمليات الحقل', ground_truth: 'العينات والحصاد', market: 'السوق', solar: 'الطاقة', logistics: 'الموارد والوصول',
};
const failures = {
  invalid: 'رفض الخادم التعديل. تحقّق من وقت القياس والوحدات والمرجع والقيم.',
  changed: 'تغيّر الموسم أو سجل القياس. حدّث البيانات وراجعها قبل المتابعة.',
  denied: 'تعذّر تأكيد صلاحيتك لهذا الإجراء. حدّث البيانات للتحقّق من الحساب والدور.',
  unknown: 'لم نتأكّد من الحفظ. أعد الطلب نفسه أو حدّث البيانات للتحقّق من السجل.',
};
const success = {
  bind: 'حُفظ طلب الربط. يلزم اعتماد المعايرة من مراجع آخر.',
  review_binding: 'سُجّلت مراجعة ربط الجهاز.',
  unbind: 'أُلغي تخصيص الجهاز. راجع طريقة الحصول على القياس.',
  submit: 'سُجّلت القراءة بانتظار مراجعة مستقلة.',
  configure: 'حُفظ إعداد القياس لهذا الموسم.',
  review: 'سُجّل قرار المراجعة.',
};

function Editor({context, data, selected, select, refresh}: {
  context: InspectionScope; data: Measurements; selected: string;
  select: (code: string) => void; refresh: (message?: string) => void;
}) {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState('all');
  const [search, setSearch] = useState('');
  const [outcome, setOutcome] = useState<Exclude<Outcome, 'saved'>>();
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController | null>(null);
  const [retry, setRetry] = useState<MeasurementCommand>();
  useEffect(() => () => request.current?.abort(), []);

  const visible = data.catalog.filter(d => {
    const fact = data.facts[d.code];
    const matches = filter === 'all' || (filter === 'pending' && data.stored[d.code]?.pending) ||
      (filter === 'available' && fact.status === 'available') ||
      (filter === 'missing' && fact.status !== 'available' && fact.status !== 'disabled') ||
      (filter === 'disabled' && fact.status === 'disabled') || d.group === filter;
    return matches && [d.code, d.name_ar, d.source, groups[d.group]].join(' ').toLowerCase().includes(search.trim().toLowerCase());
  });
  const def = visible.find(d => d.code === selected) ?? visible[0];
  const available = data.catalog.filter(d => data.facts[d.code].status === 'available').length;
  const pending = data.catalog.filter(d => data.stored[d.code]?.pending).length;
  const locked = busy || (!!outcome && outcome !== 'invalid');
  function choose(code: string) {
    select(code);
    setOutcome(undefined);
  }

  async function send(command: MeasurementCommand) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setOutcome(undefined);
    const result = await submitMeasurement(context, command, controller.signal);
    if (controller.signal.aborted || request.current !== controller) return;
    request.current = null;
    setBusy(false);
    if (result !== 'saved') {
      setOutcome(result);
      setRetry(result === 'unknown' ? command : undefined);
      return;
    }
    // Refetch server-selected facts; never treat a local edit as an approved observation.
    void queryClient.invalidateQueries({queryKey: ['field-recommendations', data.tenant_id, data.field_id]});
    void queryClient.invalidateQueries({queryKey: ['field-season-state', data.field_id, data.season_id]});
    select(command.code);
    refresh(success[command.action]);
  }
  function save(change: Change) {
    if (!data.season_id || locked || !def) return;
    void send({
      ...change, field_id: data.field_id, season_id: data.season_id, code: def.code,
      request_id: commandId(), scope_digest: data.scope_digest,
    });
  }

  return <>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p>الموسم النشط · <bdi>{data.season_id}</bdi></p>
      <button type="button" disabled={busy} className={button} onClick={() => refresh()}>
        <RefreshCw className="h-4 w-4" aria-hidden="true"/> تحديث القياسات
      </button>
    </div>
    {data.invalidCount > 0 && <p role="alert">تعذّر التحقق من بعض القياسات ({data.invalidCount}). تظهر بقية القياسات المتاحة.</p>}
    {!data.can_submit && !data.can_review && !data.can_configure && <p>صلاحيتك تتيح الاطّلاع فقط.</p>}
    {busy && <p role="status">جارٍ الحفظ…</p>}
    {outcome && <div role="alert" className="rounded-lg bg-amber-950 p-3 text-amber-100">
      {failures[outcome]}{' '}
      {retry && <button type="button" className={button} onClick={() => void send(retry)}>إعادة الطلب نفسه</button>}
    </div>}
    <fieldset disabled={locked} className="grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(16rem,1fr)_2fr]">
      <legend className="sr-only">القياسات وإعداداتها</legend>
      <div className="min-w-0 space-y-3">
        <p>متاح {available} من {data.catalog.length} · بانتظار المراجعة {pending}</p>
        <input className={input} type="search" aria-label="بحث في القياسات" value={search}
          placeholder="اسم القياس أو رمزه أو مصدره" onChange={e => {setSearch(e.target.value); setOutcome(undefined);}}/>
        <select className={input} aria-label="تصفية القياسات" value={filter}
          onChange={e => {setFilter(e.target.value); setOutcome(undefined);}}>
          <option value="all">كل القياسات</option>
          <optgroup label="الحالة">
            <option value="pending">بانتظار المراجعة</option>
            <option value="missing">تحتاج قراءة صالحة</option>
            <option value="available">متاحة</option>
            <option value="disabled">معطّلة</option>
          </optgroup>
          <optgroup label="المجموعة">
            {Object.entries(groups).map(([key, label]) =>
              <option value={key} key={key}>{label}</option>)}
          </optgroup>
        </select>
        <ul aria-label="قائمة القياسات" className="max-h-56 space-y-1 overflow-y-auto lg:max-h-[32rem]">
          {visible.map(d => {
            const fact = data.facts[d.code];
            const active = def?.code === d.code;
            return <li key={d.code}>
              <button type="button" aria-current={active || undefined} onClick={() => choose(d.code)}
                className={`w-full rounded-lg border px-3 py-2 text-start ${active ? 'border-emerald-500 bg-emerald-950' : 'border-slate-800 hover:border-slate-500'}`}>
                <bdi>{d.code}</bdi> · {d.name_ar}
                <span className="block text-xs text-slate-300">
                  {fact.status === 'disabled' ? 'معطّل' : fact.status !== 'available' ? 'لا قراءة سارية' :
                    fact.source === 'auto' ? 'آلي' : fact.source === 'manual' ? 'يدوي معتمد' : 'محسوب'}
                  {data.stored[d.code]?.pending && <span className="text-amber-200"> · بانتظار المراجعة</span>}
                </span>
              </button>
            </li>;
          })}
        </ul>
      </div>
      {def ? <MeasurementDetail key={def.code} def={def} data={data} save={save}
        select={code => {setFilter('all'); setSearch(''); choose(code);}}/> :
        <p role="status">لا توجد قياسات تطابق التصفية.</p>}
    </fieldset>
  </>;
}

function Workspace({fieldId, seasonId, context}: Props & {context: InspectionScope}) {
  const [revision, setRevision] = useState(0);
  const [message, setMessage] = useState('');
  const [params] = useSearchParams();
  const [selected, select] = useState(() => params.get('measurement') ?? '');
  const query = useQuery({
    queryKey: ['field-measurements', context.session, fieldId, seasonId, revision],
    queryFn: ({signal}) => loadMeasurements(context, fieldId, signal),
    gcTime: 0, staleTime: 0, retry: false, networkMode: 'always',
    refetchOnWindowFocus: false, refetchOnReconnect: false,
  });
  const refresh = (value = '') => {setMessage(value); setRevision(r => r + 1);};
  const data = query.data;
  return <>
    {message && <p role="status" className="text-emerald-200">{message}</p>}
    {query.isFetching ? <p role="status">جارٍ جلب القياسات وإعداداتها…</p> :
      query.isError || !data ? <>
        <p role="alert">تعذّر التحقق من قياسات الحقل. تحقّق من الاتصال والصلاحيات.</p>
        <button type="button" className={button} onClick={() => refresh()}>إعادة التحميل</button>
      </> :
      !data.season_id ? <p role="status">يلزم موسم نشط لهذا الحقل لعرض القياسات وإعدادها.</p> :
      seasonId && seasonId !== data.season_id ? <>
        <p role="alert">الموسم في الرابط يختلف عن الموسم النشط. لا يمكن تعديل قياسات هذا الموسم.</p>
        <Link className="text-emerald-200 underline"
          to={`/fields/${encodeURIComponent(fieldId)}/workspace?tab=measurements&season_id=${encodeURIComponent(data.season_id)}`}>
          فتح قياسات الموسم النشط
        </Link>
      </> :
      <Editor key={data.scope_digest} context={context} data={data} refresh={refresh} selected={selected} select={select}/>}
  </>;
}

export default function FieldMeasurementsPanel({fieldId, seasonId}: Props) {
  const identity = useAuthSessionQueryIdentity();
  const user = useAuthStore(s => s.user);
  const context = inspectionScope(identity, useAuthStore(s => s.token));
  return <section dir="rtl" aria-label="القياسات الزراعية" className="space-y-4 rounded-2xl border border-slate-800 bg-slate-950 p-4 text-sm text-slate-100">
    <h2 className="text-base font-bold">القياسات الزراعية</h2>
    <p className="text-slate-300">تعكس الحالة أحدث قراءة صالحة متاحة للخدمة. قد تتأخر البيانات عن الجهاز. يستمر كل محرّك تتوفر مدخلاته.</p>
    {context && user?.id != null && user.tenant_id === context.scope && fieldId ?
      <Workspace key={JSON.stringify([identity, fieldId, seasonId])} context={context} fieldId={fieldId} seasonId={seasonId}/> :
      <p role="alert">يلزم حساب موثّق وحقل محدّد لعرض القياسات.</p>}
  </section>;
}
