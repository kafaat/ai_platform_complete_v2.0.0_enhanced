import { useCallback, useEffect, useRef, useState } from 'react';
import WaterSourceQualityPanel from './WaterSourceQualityPanel';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { useSelectedField } from '../hooks/useSelectedField';
import { getAuthScope } from '../lib/authStorage';
import { WATER_SOURCE_OPTIONS } from '../lib/waterFieldOps';
import {
  readFieldSources, waterAttempt, writeFieldSources, type Attempt, type FieldSources,
} from '../services/api/waterSources';

const group = 'grid gap-3 rounded-lg border p-3 [&_input]:block [&_select]:block [&_input]:p-2 [&_select]:p-2 [&_button]:border [&_button]:rounded [&_button]:p-2 [&_button:disabled]:opacity-50';
type Share = { source_id: string; fraction: string };

export default function WaterSourceSelector() {
  const session = useAuthSessionQueryIdentity();
  const scope = getAuthScope();
  const { options } = useSelectedField({ autoSelect: false });
  const [choice, choose] = useState({ field: '', identity: '' });
  const identity = JSON.stringify(session);
  const field = identity === choice.identity && options.some(f => f.id === choice.field) ? choice.field : '';
  return <section className={group} aria-label="مصادر مياه الحقل">
    <label>حقل الربط
      <select value={field} onChange={e => choose({ field: e.target.value, identity })}>
        <option value="">اختر الحقل</option>
        {options.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
      </select>
    </label>
    {field && scope && session && <SourceEditor key={JSON.stringify([identity, field])} field={field} scope={scope} />}
  </section>;
}

function SourceEditor({ field, scope }: { field: string; scope: string }) {
  const [view, show] = useState<FieldSources>();
  const [busy, setBusy] = useState(false);
  const [message, report] = useState('');
  const [mix, setMix] = useState<Share[]>([]);
  const attempt = useRef<Attempt | null>(null);
  const reading = useRef<AbortController | null>(null);

  const refresh = useCallback(async (success = '') => {
    reading.current?.abort();
    const request = new AbortController();
    reading.current = request;
    const { signal } = request;
    setBusy(true);
    try {
      const next = await readFieldSources(field, scope, signal);
      if (signal.aborted) return;
      show(next);
      setMix(next.assignments.map(a => ({ source_id: a.source_id, fraction: String(a.mixing_ratio ?? '') })));
      report(success);
    } catch {
      if (signal.aborted) return;
      show(undefined);
      report(success + ' تعذّر التحقق من حالة الربط. أعد القراءة.');
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }, [field, scope]);
  useEffect(() => {
    void refresh();
    return () => reading.current?.abort();
  }, [refresh]);

  async function submit(command: Parameters<typeof writeFieldSources>[2], form?: HTMLFormElement) {
    if (busy) return;
    setBusy(true);
    report('');
    try {
      const key = waterAttempt(attempt, command);
      await writeFieldSources(field, scope, command, key);
      if (attempt.current?.key !== key) return;
      attempt.current = null;
      form?.reset();
      await refresh(form ? 'سُجّل المصدر. حدّد حصته للربط.' : 'حُفظ ربط الحقل.');
    } catch {
      report('تعذّر تأكيد الحفظ. راجع البيانات وأعد القراءة عند تعارض النسخة.');
      setBusy(false);
    }
  }

  const total = mix.reduce((sum, m) => sum + Math.round(Number(m.fraction) * 1e6), 0);
  const name = (id: string) => view?.sources.find(s => s.source_id === id)?.name;
  return <>
    <button type="button" disabled={busy} onClick={() => refresh()}>إعادة قراءة المصادر</button>
    {message && <p role="status">{message}</p>}
    {view && <>
      <h3>الربط الساري</h3>
      {!view.assignments.length && <p>لا يوجد مصدر مرتبط حالياً.</p>}
      {view.assignments.map(a => <p key={a.source_id}>
        {name(a.source_id)} · الحصة {a.mixing_ratio ?? 'غير محددة'} · منذ {new Date(a.valid_from).toLocaleString('ar')}
        {a.valid_to && <> حتى {new Date(a.valid_to).toLocaleString('ar')}</>}
      </p>)}
      {!!view.assignments.length && <WaterSourceQualityPanel key={view.revision} view={view} scope={scope}
        busy={busy} setBusy={setBusy} refresh={refresh} />}
      {view.can_manage && <fieldset disabled={busy} className="grid gap-3">
        <details>
          <summary>تسجيل مصدر للمزرعة</summary>
          <form className={group} onSubmit={e => {
            e.preventDefault();
            const data = new FormData(e.currentTarget);
            const value = (key: string) => String(data.get(key) ?? '').trim();
            void submit({ source_action: 'register', name: value('name'), source_type: value('type'),
              maximum_allowed_ec_ds_m: value('limit'), limit_ref: value('reference') }, e.currentTarget);
          }}>
            <p>التسجيل لا يمنح حصة ضخ أو إذن تشغيل. استخدم الحد الموثق للمصدر.</p>
            <label>اسم المصدر<input name="name" required maxLength={120} /></label>
            <label>نوع المصدر<select name="type" required defaultValue="">
              <option value="">اختر النوع</option>
              {WATER_SOURCE_OPTIONS.map(o => <option value={o.key} key={o.key}>{o.label_ar}</option>)}
            </select></label>
            <label>الحد الأعلى للتوصيل EC ‏(dS/m)<input name="limit" required type="number" min="0" step="0.000001" /></label>
            <label>مرجع الحد<input name="reference" required maxLength={200} /></label>
            <button>تسجيل المصدر</button>
          </form>
        </details>
        {view.scheduled_change ? <p>يوجد تغيير مجدول. راجع فترة الربط قبل التعديل.</p> :
          <form className={group} onSubmit={e => {
            e.preventDefault();
            void submit({ source_action: 'replace_mix', expected_revision: view.revision,
              sources: mix.map(m => ({ source_id: m.source_id, mixing_ratio: Number(m.fraction) })) });
          }}>
            <p>اختر المصادر حسب الأولوية. مجموع الحصص يساوي 1. يسري التغيير عند الحفظ.</p>
            {view.sources.map(s => <label className="flex gap-2" key={s.source_id}>
              <input type="checkbox" checked={mix.some(m => m.source_id === s.source_id)}
                disabled={!s.selectable && !mix.some(m => m.source_id === s.source_id)}
                onChange={e => setMix(e.target.checked ? [...mix, { source_id: s.source_id, fraction: '' }]
                  : mix.filter(m => m.source_id !== s.source_id))} />
              {s.name}{!s.selectable && ' (غير متاح)'}
            </label>)}
            {mix.map((m, i) => <label key={m.source_id}>حصة {name(m.source_id)} · الأولوية {i+1}
              <input type="number" step="0.000001" min="0.000001" max="1" required value={m.fraction}
                onChange={e => setMix(mix.map(x => x === m ? { ...m, fraction: e.target.value } : x))} />
            </label>)}
            <button disabled={total !== 1e6 || mix.some(m => !view.sources.find(s => s.source_id === m.source_id)?.selectable)}>
              حفظ الربط
            </button>
          </form>}
      </fieldset>}
    </>}
  </>;
}
