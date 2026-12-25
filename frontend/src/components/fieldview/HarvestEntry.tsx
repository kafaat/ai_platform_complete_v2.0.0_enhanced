import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { isAxiosError } from 'axios';
import { LEDGER_QUERY_PREFIXES, useSeasons } from '../../hooks/useApi';
import { useAuthStore } from '../../hooks/useAuth';
import { incomeNotes } from '../../lib/fieldProfitability';
import { getAuthScope } from '../../lib/authStorage';
import { labels, prepare, readyToSeal, remainingKg, type Action, type Command } from '../../lib/harvestEntry';
import {
  allLots, createLot, readHarvest, reconcileHarvest, recordCustody,
  type HarvestReview, type HarvestReceipt,
} from '../../services/api/harvest';

type Props = { fieldId: string; seasonId?: string | null; auth: string };
const button = 'rounded-lg border border-emerald-500/60 px-3 py-2 text-emerald-200 hover:bg-emerald-950 disabled:opacity-50';
const primary = 'rounded-lg bg-emerald-300 px-3 py-2 font-semibold text-slate-950 disabled:opacity-50';
const input = 'mt-1 block w-full min-w-0 rounded-lg border border-slate-600 bg-slate-950 px-2 py-2 text-slate-100';
const row = 'flex flex-wrap items-center justify-between gap-2';
const panel = 'space-y-3 rounded-xl border border-slate-700 bg-slate-900 p-3';

export default function HarvestEntry(props: Props) {
  const [open, setOpen] = useState(false);
  return (
    <div dir="rtl" className="mb-3 text-xs leading-5 text-slate-100">
      {open ? <SeasonPicker {...props} close={() => setOpen(false)} /> :
        <button type="button" className={button} onClick={() => setOpen(true)}>تسجيل الحصاد والبيع</button>}
    </div>
  );
}

// The map defaults to the active season. A late harvest may belong to a closed one.
function SeasonPicker({ fieldId, seasonId, auth, close }: Props & { close: () => void }) {
  const seasons = useSeasons(fieldId);
  const [selected, select] = useState(seasonId ?? '');
  const [locked, lock] = useState(false);
  const [version, refresh] = useState(0);
  const options = !seasons.isPlaceholderData && !seasons.isError && Array.isArray(seasons.data)
    ? seasons.data.filter(s => s.field_id === fieldId && s.season_id && ['closed', 'active'].includes(s.status)) : [];
  const current = options.find(s => s.season_id === selected);
  return (
    <div className={panel}>
      <div className={row}>
        <strong>تسجيل الحصاد والبيع · الحقل <bdi>{fieldId}</bdi></strong>
        <button type="button" className={button} disabled={locked && !!current} onClick={close}>إغلاق</button>
      </div>
      {seasons.isLoading ? <p>جارٍ تحميل المواسم…</p> : !options.length ?
        <p role="alert">تعذّر العثور على موسم نشط أو مغلق لهذا الحقل.</p> :
        <label className="block">موسم التسجيل
          <select className={input} value={current?.season_id ?? ''} disabled={locked && !!current} onChange={e => { lock(false); select(e.target.value); }}>
            <option value="">اختر الموسم</option>
            {options.map(s => <option key={s.season_id} value={s.season_id}>
              {s.season_id} · {s.sowing_date} · {s.status === 'closed' ? 'مغلق' : 'نشط'}
            </option>)}
          </select>
        </label>}
      {current && <Workspace key={JSON.stringify([selected, version])} fieldId={fieldId} seasonId={selected}
        auth={auth} lock={lock} reload={() => { lock(false); refresh(v => v + 1); }} />}
    </div>
  );
}

function writeError(error: unknown) {
  if (isAxiosError(error)) {
    if (error.response?.data?.detail?.code === 'phi_not_elapsed') return 'لم تنقضِ فترة الأمان بعد الرش. رُفض تسجيل الحصاد.';
    if (error.response?.status === 403 || error.response?.status === 404) {
      return 'لم يعد السجل متاحًا. تحقّق من المزرعة والموسم والصلاحية قبل إعادة المحاولة.';
    }
    const reason = error.response?.data?.detail?.reason;
    if (reason === 'in_progress') return 'العملية قيد المعالجة. أعد المحاولة بعد قليل بنفس البيانات.';
    if (reason === 'retention_expired' || reason === 'payload_mismatch') {
      return 'تعذّر استعادة نتيجة العملية. راجع السجل قبل أي إدخال جديد.';
    }
    if ([409, 422].includes(error.response?.status ?? 0)) {
      return 'رفض الخادم البيانات. حدّث السجل وتحقّق من التواريخ والأوزان والحجوزات ومراجع الإيصالات.';
    }
  }
  return 'لم يصل تأكيد مطابق. قد تكون العملية سُجّلت. أعد المحاولة بنفس البيانات أو راجع السجل قبل أي إدخال جديد.';
}

function describe(r: HarvestReceipt) {
  const e = r.economics;
  const margin = e?.available && e.season_id === r.season_id && e.currency && Number.isFinite(e.gross_margin)
    ? `الهامش المسجّل حتى الآن ${e.gross_margin} ${e.currency}.` : 'الهامش غير متاح.';
  const changes = r.posted_sales.length ? 'تم تسجيل الإيراد.' : r.reversed_sales.length ? 'تم عكس الإيراد.' :
    r.declared_income?.length ? 'تم تسجيل الإيراد اليدوي بيعاً مستقلاً.' : '';
  const conflicts = r.outcomes?.conflict ? ' تعذّرت مطابقة نتائج توصيات سابقة. راجعها منفصلة.' : '';
  return `${r.replayed ? 'سبق تسجيل العملية.' : 'تم تثبيت الحصاد.'} ${changes} الغلّة ${r.actual_yield_t_ha} طن/هكتار. ${margin}${conflicts} ${incomeNotes(e).join(' ')}`.trim();
}

type Scope = Required<Props> & { seasonId: string; lock: (value: boolean) => void; reload: () => void };

function Workspace({ fieldId, seasonId, auth, lock, reload }: Scope) {
  const client = useQueryClient();
  const [review, setReview] = useState<HarvestReview>();
  const [action, choose] = useState<Action>();
  const [command, stage] = useState<Command>();
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState('');
  const [message, done] = useState('');
  const [warning, warn] = useState('');
  const live = useRef(false);
  const sending = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    live.current = true;
    const unsubscribe = useAuthStore.subscribe((s, old) => {
      if (s.token !== old.token || s.user?.role !== old.user?.role || s.tenantId !== old.tenantId ||
          s.user?.id !== old.user?.id || s.user?.email !== old.user?.email || !s.isAuthenticated || s.isDemoMode) {
        live.current = false;
        controller.abort();
      }
    });
    readHarvest({ field_id: fieldId, season_id: seasonId }, auth, controller.signal).then(data => {
      if (!controller.signal.aborted) setReview(data);
    }).catch(() => {
      if (!controller.signal.aborted) fail('تعذّر التحقق من سجل الموسم. يلزم موسم مؤرّخ بمحصول واحد وصلاحية المزرعة.');
    });
    return () => { live.current = false; controller.abort(); unsubscribe(); };
  }, [fieldId, seasonId, auth]);

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!review || !action || command) return;
    try {
      stage(prepare(review, action, new FormData(e.currentTarget)));
      fail('');
    } catch (err) {
      fail(err instanceof Error ? err.message : 'تحقق من البيانات.');
    }
  }

  function setSending(value: boolean) {
    sending.current = value;
    if (live.current) setBusy(value);
  }

  async function save() {
    const current = () => live.current && auth === getAuthScope();
    if (!review || !command || sending.current) return;
    if (!current()) { fail('تغيّرت الجلسة. حدّث السجل.'); return; }
    setSending(true);
    fail('');
    try {
      let receipt: string;
      if (command.kind === 'reconcile') {
        receipt = describe(await reconcileHarvest(review, command.body, auth));
      } else {
        let lotId = command.lotId;
        if (!lotId) {
          const created = await createLot({ field_id: fieldId, season_id: seasonId, crop: review.crops[0],
            harvest_date: command.harvestDate, quantity_kg: command.event.quantity_kg }, auth, command.createKey);
          if (!current()) return;
          lotId = created.harvest_lot_id;
          // A lost custody reply must only retry the event, never create another lot.
          stage({ ...command, lotId });
          if (created.phi_check?.limitations?.length) warn('فحص فترة الأمان بعد الرش غير مكتمل. راجع سجل الرش.');
        }
        const event = await recordCustody(lotId, command.event, auth, command.eventKey);
        receipt = event.event_type === 'sales'
          ? `تم تسجيل البيع في الحيازة برقم ${event.custody_event_id}. تسجيل الإيراد يتطلب إيصالاً منفصلاً.`
          : `تم تسجيل الوزن للدفعة ${lotId}.`;
      }
      if (!current()) return;
      done(receipt);
      lock(false);
      for (const prefix of ['harvest-lots', 'lot-traceability', 'seasons', ...LEDGER_QUERY_PREFIXES]) {
        void client.invalidateQueries({ queryKey: [prefix] });
      }
    } catch (err) {
      if (!current()) return;
      if (command.kind === 'reconcile' && command.body.adoption_digest &&
          isAxiosError(err) && err.response?.status === 409) {
        lock(false);
        setReview(undefined);
        fail('تعذّر تأكيد الإسناد. حدّث السجل وراجع الدفعات والموسم والمحصول قبل الموافقة من جديد.');
      } else {
        fail(writeError(err));
      }
    } finally {
      setSending(false);
    }
  }

  const reset = <button type="button" className={button} onClick={reload}>تحديث السجل</button>;
  if (!review) return error ? <><p role="alert">{error}</p>{reset}</> : <p>جارٍ التحقق من الدفعات…</p>;
  return (
    <>
      <p>المحصول <bdi>{review.crops[0]}</bdi> · {review.sealed ? 'حصاد مثبّت' : 'قيد التسجيل'}</p>
      {warning && <p className="text-amber-200">{warning}</p>}
      {error && <p role="alert" className="text-amber-200">{error}</p>}
      {message ? <><p role="status" className="text-emerald-200">{message}</p>{reset}</> :
        !action ? <Inventory review={review} pick={a => { choose(a); lock(true); }} /> :
        command ? <>
          <Summary review={review} action={action} command={command} />
          <div className={row}>
            <button type="button" className={primary} disabled={busy} onClick={save}>
              {busy ? 'جارٍ الحفظ…' : error ? 'إعادة المحاولة بنفس البيانات' : 'تأكيد التسجيل'}
            </button>
            {!busy && (error ? reset : <button type="button" className={button} onClick={reload}>إلغاء</button>)}
          </div>
        </> :
        <form className="space-y-3" onSubmit={submit}>
          <Inputs review={review} action={action} />
          <div className={row}>
            <button type="submit" className={primary}>مراجعة العملية</button>
            <button type="button" className={button} onClick={reload}>إلغاء</button>
          </div>
        </form>}
    </>
  );
}

function Inventory({ review: s, pick }: { review: HarvestReview; pick: (a: Action) => void }) {
  const ready = readyToSeal(s);
  function select(action: Action) {
    return <button type="button" className={button} onClick={() => pick(action)}>{action.kind === 'post' && action.sale.status === 'reversed' ? 'تصحيح الإيصال' : labels[action.kind]}</button>;
  }
  return <>
    <div className={row}>
      {!s.sealed && s.lots.length < 1000 && select({ kind: 'new' })}
      {!s.sealed && ready && select({ kind: 'seal' })}
    </div>
    {!!s.unassigned_lots?.length && <div role="status" className={panel}>
      <p>{s.sealed ? 'دفعات مسجّلة بلا موسم وُجدت بعد تثبيت الحصاد. لا تدخل في الحصاد المثبّت.' :
        'دفعات مسجّلة بلا موسم ضمن فترة هذا الحصاد. تُضم إلى الموسم عند التثبيت بعد تأكيدك.'}</p>
      {s.unassigned_lots.map(lot => <div className={row} key={lot.harvest_lot_id}>
        <span><bdi>{lot.harvest_lot_id}</bdi> · {lot.harvest_date} · {lot.quantity_kg} كغ</span>
        {!s.sealed && !lot.weighed && (lot.harvest_events ? <span className="text-amber-200">تعذّر إثبات الوزن</span> : select({ kind: 'weigh', lot }))}
      </div>)}
    </div>}
    {!s.ledger_enabled && <p>الدفتر المالي معطّل. تُسجّل المبيعات في سلسلة الحيازة فقط.</p>}
    {!!s.typed_income?.length && <div role="status" className={panel}>
      <p>إيراد كُتب يدوياً بجانب مبيعات لها إيصالات. يبقى الهامش محجوباً لأنه قد يكون المبلغ نفسه. إن كان بيعاً آخر فسجّل إيصاله.</p>
      {s.typed_income.map(income => <div className={row} key={income.revenue_id}>
        <span>{income.product_name ?? 'بلا منتج'} · {income.revenue_date} · {income.amount} {income.currency}</span>
        {ready && (s.sealed || !s.unassigned_lots?.length) && select({ kind: 'declare', income })}
      </div>)}
    </div>}
    <div className="max-h-80 space-y-2 overflow-y-auto">
      {s.lots.map(lot => {
        const remaining = remainingKg(s, lot);
        return <div key={lot.harvest_lot_id} className={panel}>
          <div className={row}>
            <strong><bdi>{lot.harvest_lot_id}</bdi> · {lot.harvest_date} · {lot.quantity_kg} كغ</strong>
            {!lot.weighed ? !s.sealed && !lot.harvest_events ? select({ kind: 'weigh', lot }) :
              <span className="text-amber-200">تعذّر إثبات الوزن</span> :
              <span>المتبقي قبل الحجوزات {remaining} كغ</span>}
            {lot.weighed && remaining > 0 && !['rejected', 'sold'].includes(lot.status) && select({ kind: 'sale', lot })}
          </div>
          {s.sales.filter(e => e.harvest_lot_id === lot.harvest_lot_id).map(sale =>
            <div className={row} key={sale.custody_event_id}>
              <span>بيع رقم {sale.custody_event_id} · {sale.quantity_kg} كغ · {new Date(sale.occurred_at).toLocaleString('ar')}</span>
              {s.ledger_enabled && <>
                <span>{sale.status === 'unpriced' ? 'بلا إيصال' : sale.status === 'posted' ? 'مقيّد' : 'معكوس'} <bdi>{sale.receipt_line}</bdi></span>
                {ready && (s.sealed || !s.unassigned_lots?.length) && (sale.status === 'unpriced' || sale.status === 'reversed') && select({ kind: 'post', sale })}
                {ready && (s.sealed || !s.unassigned_lots?.length) && sale.status === 'posted' && select({ kind: 'reverse', sale })}
              </>}
            </div>)}
        </div>;
      })}
    </div>
    {!!s.lots.length && !ready && <p>يلزم التحقق من أوزان كل الدفعات وتواريخها ومحصولها قبل تثبيت الغلّة أو تسجيل الإيراد.</p>}
  </>;
}

type Editing = { review: HarvestReview; action: Action };
function Inputs({ review: s, action: a }: Editing) {
  const physical = a.kind === 'new' || a.kind === 'weigh' || a.kind === 'sale';
  return <>
    <strong>{labels[a.kind]}</strong>
    {'lot' in a && <p>الدفعة <bdi>{a.lot.harvest_lot_id}</bdi> · {a.lot.quantity_kg} كغ</p>}
    {'sale' in a && <p>بيع رقم {a.sale.custody_event_id} · {a.sale.quantity_kg} كغ · <bdi>{a.sale.receipt_line}</bdi></p>}
    {a.kind === 'declare' && <p>إيراد يدوي <bdi>{a.income.revenue_id}</bdi> · {a.income.amount} {a.income.currency}. سيُضاف إلى إيراد المبيعات.</p>}
    <div className="grid gap-3 sm:grid-cols-2">
      {a.kind === 'new' && <label>تاريخ الحصاد<input className={input} name="date" type="date" /></label>}
      {(a.kind === 'new' || a.kind === 'sale') && <label>{a.kind === 'sale' ? 'الوزن المباع' : 'وزن الدفعة'} (كغ)
        <input className={input} name="kg" inputMode="decimal" /></label>}
      {physical && <label>{a.kind === 'sale' ? 'وقت البيع' : 'وقت الوزن'} (محلي)
        <input className={input} name="time" type="datetime-local" /></label>}
      {!physical && !s.sealed && <label>المساحة المحصودة مرة واحدة (هكتار)
        <input className={input} name="area" inputMode="decimal" /></label>}
      {a.kind === 'seal' && !!s.unassigned_lots?.length && <>
        <p>المحصول المقترح للدفعات بلا محصول <bdi>{s.crops[0]}</bdi> · الموسم <bdi>{s.season_id}</bdi></p>
        <label>
          <input name="adopt" type="checkbox" /> أؤكد أن الدفعات المسجّلة بلا موسم تخص هذا الموسم ومحصوله
          (<bdi>{s.unassigned_lots.map(l => l.harvest_lot_id).join('، ')}</bdi>)
        </label>
      </>}
      {('sale' in a || a.kind === 'declare') && <label>مرجع سطر الإيصال الجديد<input className={input} name="ref" maxLength={128} /></label>}
      {a.kind === 'post' && <>
        {a.sale.status === 'unpriced' && <label>معرّف إيراد يدوي مطابق (اختياري)
          <input className={input} name="manual" maxLength={128} /></label>}
        <label>سعر الكيلوغرام<input className={input} name="price" inputMode="decimal" /></label>
        <label>رمز العملة<input className={input} name="currency" maxLength={3} placeholder="YER" /></label>
      </>}
      {a.kind === 'reverse' && <label>سبب العكس<textarea className={input} name="reason" maxLength={500} /></label>}
    </div>
  </>;
}

function Summary({ review: s, action, command }: Editing & { command: Command }) {
  return <div className={panel}>
    <strong>{labels[action.kind]} · الموسم <bdi>{s.season_id}</bdi></strong>
    {command.kind === 'custody' ? <>
      <p>الدفعة <bdi>{command.lotId ?? 'جديدة'}</bdi> · حصاد {command.harvestDate}</p>
      <p>{command.event.quantity_kg} كغ · {new Date(command.event.occurred_at).toLocaleString('ar')}</p>
      {action.kind === 'sale' && <p>سيُخصم الوزن من الدفعة. يُسجّل الإيراد بإيصال مستقل.</p>}
    </> : <>
      {!s.sealed && <p className="text-amber-200">سيُثبّت حصاد الموسم بالكامل. يتعذر إضافة دفعات أو تعديل المساحة بعد التأكيد.</p>}
      {command.body.adoption_digest && <p>المحصول المقترح للدفعات بلا محصول <bdi>{s.crops[0]}</bdi></p>}
      <p>{command.body.lot_ids.length} دفعة على {command.body.harvested_area_ha} هكتار</p>
      <ul className="max-h-36 overflow-y-auto">
        {allLots(s).filter(l => command.body.lot_ids.includes(l.harvest_lot_id)).map(l => <li key={l.harvest_lot_id}><bdi>{l.harvest_lot_id}</bdi> · {l.harvest_date} · {l.quantity_kg} كغ</li>)}
      </ul>
      {'sale' in action && <p>بيع رقم {action.sale.custody_event_id} من <bdi>{action.sale.harvest_lot_id}</bdi> · {action.sale.quantity_kg} كغ</p>}
      {command.body.sales?.map(i => <p key={i.receipt_line}>إيصال <bdi>{i.receipt_line}</bdi> · {i.unit_price} {i.currency} لكل كغ
        {i.replaces_receipt_line && <> · تصحيح <bdi>{i.replaces_receipt_line}</bdi></>}
        {i.manual_revenue_id && <> · ربط بالقيد اليدوي <bdi>{i.manual_revenue_id}</bdi> دون إضافة إيراد ثانٍ</>}
      </p>)}
      {command.body.typed_income?.map(i => <p key={i.receipt_line}>إيراد يدوي <bdi>{i.revenue_id}</bdi> بإيصال <bdi>{i.receipt_line}</bdi> · بيع آخر غير <bdi>{i.distinct_from_receipt_line}</bdi>، ويُضاف إلى الإيراد.</p>)}
      {command.body.reversals?.map(i => <p key={i.receipt_line}>عكس بإيصال <bdi>{i.receipt_line}</bdi> · {i.reason}. العكس المالي لا يعيد الكمية إلى المخزون.</p>)}
    </>}
  </div>;
}
