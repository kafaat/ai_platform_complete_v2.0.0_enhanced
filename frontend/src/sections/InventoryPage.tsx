// ═══════════════════════════════════════════════════════════════
// SAHOOL — InventoryPage (ربط حيّ بـ /api/v1/inventory/*)
// مخزون المدخلات: أصناف (كميّة/وحدة/إعادة طلب) + شارة نقص + الأصناف القاربة
// على الانتهاء. الكتابة (إضافة صنف/دفعة) مُقيَّدة بالدور (canManage). لا أرقام
// مُلفَّقة — عند الخطأ/الفراغ تُعرض حالة صادقة (StateViews). 503 عند تعطيل DB.
// ═══════════════════════════════════════════════════════════════
import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { Boxes, PackagePlus, PlusCircle, AlertTriangle, CalendarClock } from 'lucide-react';
import {
  QK, useInventoryItems, useExpiringBatches,
  useCreateInventoryItem, useAddInventoryBatch,
} from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { commandId } from '../lib/commandId';
import { getAuthScope } from '../lib/authStorage';
import { canManage } from '../lib/permissions';
import type { InventoryComposition, InventoryItem, ExpiringBatch, NewInventoryItem, NewInventoryBatch } from '../services/api';
import { getBatchReview, submitBatchDecision, type BatchDecision, type InventoryBatchReview, type InventoryLabEvidence } from '../services/api/inventoryReview';
import { asApiError, reviewInventorySupplier, type SupplierReview, getInventoryTrace, type InventoryTraceEntry, type InventoryTracePage } from '../services/api';
import { LoadingState, EmptyState, ErrorState } from '../components/StateViews';
import { Card, Button, Pill } from '../components/ds/atoms';
import { Input, Select } from '../components/ds/forms';
import { Modal } from '../components/ds/modal';
import { DataTable, type Column } from '../components/ds/table';
import { T } from '../components/ds/tokens';

// DataTable يتطلّب صفوفاً تطابق Record<string, unknown> (فهرس مفتوح). واجهات
// المخزون مغلقة الحقول، فنوسّعها بفهرس صريح لتوافق القيد دون فقدان حقولها.
type ItemRow = InventoryItem & Record<string, unknown>;
type ExpiringRow = ExpiringBatch & Record<string, unknown>;

// تفسير عربيّ صادق لأخطاء الخادم (يطابق سلوك ReportsPage/CostSummary).
function errDetail(error: unknown, fallback: string): string {
  const status = asApiError(error).response?.status;
  const detail = asApiError(error).response?.data?.detail;
  if (detail === 'inventory_supplier_not_approved') return 'تحقّق من نشاط المورّد وسريان اعتماده يوم الاستلام واليوم.';
  if (detail === 'inventory_supplier_name_mismatch') return 'اسم المورّد لا يطابق السجل. صحّح الاسم أو اتركه فارغًا.';
  if (status === 503) return 'خدمة المخزون غير متاحة حاليّاً (قاعدة البيانات معطّلة).';
  if (status === 403) return 'لا تملك صلاحية عرض المخزون (inventory:view).';
  return fallback;
}

// القيم المرسلة تطابق InventoryItemRequest، والتسميات للعرض بالعربية.
const INVENTORY_CATEGORIES = [
  ['fertilizer', 'أسمدة'],
  ['pesticide', 'مبيدات'],
  ['seed', 'بذور'],
  ['spare_part', 'قطع غيار'],
  ['other', 'أخرى'],
] as const;

// New quantities must fit NUMERIC(14,3). Check the typed precision before
// conversion so a rounded input can never become a different stock movement.
function validStockAmount(raw: string): boolean {
  const [mantissa, exponent = '0'] = raw.toLowerCase().split('e');
  const digits = mantissa.replace('.', '');
  if (/^-?0+$/.test(digits)) return true;
  const trailing = digits.length - digits.replace(/0+$/, '').length;
  const places = (mantissa.split('.')[1]?.length ?? 0) - trailing - Number(exponent);
  const amount = Number(raw);
  return places <= 3 && amount > 0 && amount <= 99999999999.999;
}

const stockError = 'أدخل قيمة من 0 إلى 99999999999.999 بثلاث منازل عشرية كحد أقصى.';
// Keep the precision returned by older servers, even for very small balances.
const stockFormat = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 21 });

// ── نموذج إضافة صنف (داخل Modal) ─────────────────────────────────
type LabelUnit = InventoryComposition['active_ingredients'][number]['unit'];
const labelUnits: LabelUnit[] = ['g/L', 'g/kg', '% w/w', '% w/v', '% v/v'];
type IngredientDraft = { name: string; concentration: string; unit: LabelUnit | '' };
const blankIngredient: IngredientDraft = { name: '', concentration: '', unit: '' };

function readLabel(formulation: string, rows: IngredientDraft[]): InventoryComposition | null {
  const active_ingredients: InventoryComposition['active_ingredients'] = [];
  const names = new Set<string>();
  let mass = 0;
  let volume = 0;
  if (!formulation.trim() || formulation.trim().length > 80) return null;
  for (const row of rows) {
    const name = row.name.trim();
    const key = name.toLowerCase().replace(/\s+/g, ' ');
    const concentration = Number(row.concentration);
    if (!name || name.length > 120 || names.has(key) || !row.unit ||
        !Number.isFinite(concentration) || concentration <= 0) return null;
    names.add(key);
    if (row.unit === 'g/kg') mass += concentration;
    if (row.unit === '% w/w') mass += concentration * 10;
    if (row.unit === '% v/v') volume += concentration;
    active_ingredients.push({ name, concentration, unit: row.unit });
  }
  // Allow for floating-point addition at exactly 100%. The API checks decimals.
  const tolerance = Number.EPSILON * rows.length;
  if (mass > 1000 * (1 + tolerance) || volume > 100 * (1 + tolerance)) return null;
  return { formulation: formulation.trim(), active_ingredients };
}

function AddItemForm({ onClose, existingItems }: { onClose: () => void; existingItems: InventoryItem[] }) {
  const mut = useCreateInventoryItem();
  const [f, setF] = useState<{ category: string; name: string; unit: string; reorder_level: string; notes: string }>({
    category: '', name: '', unit: '', reorder_level: '', notes: '',
  });
  const [formulation, setFormulation] = useState('');
  const [rows, setRows] = useState([blankIngredient]);
  const changeRow = (index: number, changes: Partial<IngredientDraft>) =>
    setRows(prev => prev.map((row, i) => i === index ? { ...row, ...changes } : row));
  const pesticide = f.category === 'pesticide';
  const composition = pesticide ? readLabel(formulation, rows) : null;
  const reorder = f.reorder_level.trim() === '' ? undefined : Number(f.reorder_level);
  const validReorder = reorder === undefined || validStockAmount(f.reorder_level);
  const canSave = !!f.category && !!f.name.trim() && validReorder && (!pesticide || !!composition);
  // اقتراحات الاسم من أصناف الفئة المختارة (datalist: اقتراح لا قيد).
  const nameSuggestions = Array.from(new Set(
    existingItems
      .filter((it) => !f.category || it.category === f.category)
      .map((it) => it.name),
  )).slice(0, 30);

  const onSubmit = () => {
    if (!canSave) return;
    const payload: NewInventoryItem = {
      category: f.category.trim(),
      ...(composition ? { composition } : {}),
      name: f.name.trim(),
      ...(f.unit.trim() ? { unit: f.unit.trim() } : {}),
      ...(reorder !== undefined ? { reorder_level: reorder } : {}),
      ...(f.notes.trim() ? { notes: f.notes.trim() } : {}),
    };
    mut.mutate(payload, { onSuccess: () => onClose() });
  };

  return (
    <Modal
      open
      onClose={onClose}
      title="إضافة صنف جديد"
      footer={
        <>
          <Button tone="gold" full={false} onClick={onClose} style={{ background: 'transparent', color: T.muted, border: `1px solid ${T.line}` }}>
            إلغاء
          </Button>
          <Button full={false} onClick={onSubmit} disabled={mut.isPending || !canSave}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <PlusCircle className="w-4 h-4" />
            {mut.isPending ? 'جارٍ الحفظ…' : 'حفظ الصنف'}
          </Button>
        </>
      }
    >
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <label className="flex flex-col gap-1 text-sm">
          <span style={{ color: T.muted }}>الفئة <span style={{ color: T.warn }}>*</span></span>
          <select
            value={f.category}
            onChange={e => setF(v => ({ ...v, category: e.target.value }))}
            className="px-3 py-2 rounded-lg"
            style={{ background: T.card2, border: `1px solid ${T.line}`, color: T.ink }}
          >
            <option value="">— اختر فئة —</option>
            {INVENTORY_CATEGORIES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <span className="hidden sm:block" />
        <Input label="الاسم" required value={f.name} list="inventory-item-name-suggestions"
          onChange={val => setF(v => ({ ...v, name: val }))} placeholder="مثال: يوريا 46%" />
        <datalist id="inventory-item-name-suggestions">
          {nameSuggestions.map((n) => <option key={n} value={n} />)}
        </datalist>
        <Input label="الوحدة" value={f.unit} onChange={val => setF(v => ({ ...v, unit: val }))} placeholder="مثال: كيس" />
        {pesticide && (
          <fieldset className="sm:col-span-2 space-y-3">
            <legend className="text-sm font-semibold">تركيبة المبيد حسب الملصق</legend>
            <Input label="صيغة المستحضر" required value={formulation} onChange={setFormulation} placeholder="مثال EC" />
            {rows.map((row, i) => (
              <div key={i} className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <Input label={`المادة الفعالة ${i + 1}`} required value={row.name}
                  onChange={name => changeRow(i, { name })} />
                <Input label={`التركيز ${i + 1}`} required type="number" inputMode="decimal" value={row.concentration}
                  onChange={concentration => changeRow(i, { concentration })} />
                <Select<LabelUnit> label={`وحدة التركيز ${i + 1}`} required value={row.unit}
                  options={labelUnits.map(value => ({ value, label: value }))}
                  placeholder="اختر الوحدة" onChange={unit => changeRow(i, { unit })} />
                {rows.length > 1 && (
                  <Button tone="gold" full={false} onClick={() => setRows(prev => prev.filter((_, j) => i !== j))}>
                    حذف المادة {i + 1}
                  </Button>
                )}
              </div>
            ))}
            <Button full={false} disabled={rows.length >= 32} onClick={() => setRows(prev => [...prev, blankIngredient])}>
              إضافة مادة فعالة
            </Button>
            {!composition && <p role="status" className="text-xs">أدخل الصيغة (حتى 80 حرفًا) وأسماء غير مكررة (حتى 120 حرفًا) وتركيزًا موجبًا ووحدته لكل مادة. لا يتجاوز مجموع الكسور الوزنية أو الحجمية 100% لكل منهما.</p>}
          </fieldset>
        )}
        <Input label="حدّ إعادة الطلب" type="number" inputMode="decimal"
          error={validReorder ? undefined : stockError}
          value={f.reorder_level} onChange={val => setF(v => ({ ...v, reorder_level: val }))} />
        <div className="sm:col-span-2">
          <Input label="ملاحظات" value={f.notes} onChange={val => setF(v => ({ ...v, notes: val }))} />
        </div>
      </div>
      {mut.isError && (
        <p className="text-xs mt-3" style={{ color: T.warn }}>{errDetail(mut.error, 'تعذّر إضافة الصنف. حاول مرّة أخرى.')}</p>
      )}
    </Modal>
  );
}

const supplierIdPattern = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;

const decisionLabels = {
  hold: 'تأكيد الحجز', release: 'تأكيد الإفراج', record_lab: 'تسجيل الفحص', recall: 'تأكيد الاستدعاء',
};
const blankReport = {
  sample_id: '', laboratory: '', doc_id: '', version: '', sampled_on: '', reported_on: '',
  result: '' as InventoryLabEvidence['result'] | '',
};

function BatchReviewForm({ scope, tenant }: { scope: string; tenant: string }) {
  const qc = useQueryClient();
  const [id, setId] = useState('');
  const [batch, setBatch] = useState<InventoryBatchReview | null>(null);
  const [action, setAction] = useState<BatchDecision['action'] | ''>('');
  const [lab, setLab] = useState(blankReport);
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState('');
  const retry = useRef<{ body: string; key: string } | null>(null);

  function resetReview() {
    setBatch(null); setAction(''); setReason(''); setLab(blankReport); setConfirmed(false);
    setReceipt(''); setError('');
  }

  async function lookup() {
    if (pending || !id.trim() || id.trim().length > 50 || getAuthScope() !== scope) return;
    resetReview();
    setPending(true);
    try {
      setBatch(await getBatchReview(id.trim(), scope));
    } catch {
      setError('تعذّر التحقق من الدفعة. راجع المعرّف والصلاحيات.');
    } finally {
      setPending(false);
    }
  }

  const validField = (value: string, max: number) => !!value.trim() && value.trim().length <= max;
  const sampleTooEarly = !!lab.sampled_on && !!batch?.production_date && lab.sampled_on < batch.production_date;
  const futureReport = lab.reported_on > new Date().toISOString().slice(0, 10);
  const validReport = !sampleTooEarly && !futureReport && validField(lab.sample_id, 120) && validField(lab.laboratory, 120) && validField(lab.doc_id, 50)
    && /^\d+$/.test(lab.version) && Number(lab.version) > 0 && Number(lab.version) <= 2147483647
    && !!lab.sampled_on && !!lab.reported_on && lab.sampled_on <= lab.reported_on && !!lab.result;
  const valid = !!action && validField(reason, 500) && (action !== 'record_lab' || validReport)
    && (action !== 'recall' || confirmed);

  async function submit() {
    if (!batch || batch.recalled || !valid || pending || !action || getAuthScope() !== scope) return;
    let decision: BatchDecision;
    if (action === 'record_lab') {
      if (!lab.result) return;
      decision = { action, lab_evidence: {
        ...lab, sample_id: lab.sample_id.trim(), laboratory: lab.laboratory.trim(),
        doc_id: lab.doc_id.trim(), version: Number(lab.version), result: lab.result,
      } };
    } else {
      decision = { action };
    }
    setPending(true);
    setError('');
    try {
      const body = JSON.stringify([batch.batch_id, batch.item_id, batch.hold_revision, decision, reason.trim()]);
      if (retry.current?.body !== body) retry.current = { body, key: commandId() };
      const result = await submitBatchDecision(batch, decision, reason.trim(), retry.current.key, scope);
      resetReview();
      const message = action === 'recall' ? `تم استدعاء الدفعة وحفظ التنبيه الداخلي ${result.recall_alert_id}`
        : action === 'record_lab' ? 'سُجّل الفحص وحُجزت الدفعة'
        : action === 'hold' ? 'حُجزت الدفعة' : 'رُفع الحجز عن الدفعة';
      setReceipt(`${message} · ${batch.batch_id} · المراجعة ${result.hold_revision}`);
    } catch (err) {
      const response = asApiError(err).response;
      const status = response?.status;
      if (status === 409 || status === 404 || status === 403) {
        resetReview();
        setError(status === 403 ? 'لا تملك صلاحية تنفيذ الإجراء.'
          : 'تعذّر تنفيذ الإجراء. راجع الفحص وحالة الدفعة ثم اجلبها مجددًا.');
      } else if (action === 'release' && status === 422 && response?.data?.detail === 'inventory_lab_document_unavailable') {
        setError('تعذّر التحقق من وثيقة الفحص. يلزم فحص جديد.');
      } else {
        setError(status === 422 ? 'راجع البيانات وتواريخ الفحص وصلاحية إصدار الوثيقة.'
          : 'لم يتأكد حفظ الإجراء. تحقّق من الدفعة أو أعد المحاولة بنفس البيانات.');
      }
    } finally {
      // A conflict or a lost receipt can also mean that the available stock changed.
      if (getAuthScope() === scope) {
        void qc.invalidateQueries({ queryKey: QK.inventoryItems(tenant) });
        void qc.invalidateQueries({ queryKey: ['inventory', 'expiring', tenant] });
      }
      setPending(false);
    }
  }

  return (
    <Card style={{ background: T.card2 }}>
      <details>
        <summary className="cursor-pointer font-semibold">فحص الدفعة واستدعاؤها</summary>
        <fieldset disabled={pending} className="grid grid-cols-1 sm:grid-cols-2 gap-3 mt-3 items-end">
          <Input label="معرّف الدفعة للمراجعة" required value={id} onChange={value => { resetReview(); setId(value); }}
            error={id.trim().length > 50 ? 'الحد الأقصى 50 حرفًا.' : undefined} />
          <Button disabled={pending || !validField(id, 50)} onClick={lookup}>جلب الدفعة</Button>
          {batch && <p className="sm:col-span-2 break-words text-sm">
            <bdi>{batch.name}</bdi> · <bdi>{batch.batch_id}</bdi> · المراجعة {batch.hold_revision} · عدد الفحوص {batch.lab_report_count} ·{' '}
            {batch.recalled ? 'مستدعاة نهائيًا' : batch.on_hold ? 'محجوزة'
              : batch.lab_release_invalidated ? 'تعذّر التحقق من وثيقة الفحص. يلزم فحص جديد.' : 'غير محجوزة'}
          </p>}
          {batch && !batch.recalled && <>
            <Select<BatchDecision['action']> label="الإجراء" required value={action} placeholder="اختر الإجراء"
              options={[
                { value: 'record_lab', label: 'تسجيل فحص وحجز الدفعة' },
                batch.on_hold ? { value: 'release', label: 'رفع الحجز' } : { value: 'hold', label: 'حجز الدفعة' },
                { value: 'recall', label: 'استدعاء نهائي' },
              ]} onChange={value => {
                setAction(value); setConfirmed(false); setReason(''); setLab(blankReport); setError('');
              }} />
            {action && <Input label="سبب الإجراء" value={reason} onChange={setReason} required
              error={reason.trim().length > 500 ? 'الحد الأقصى 500 حرف.' : undefined} />}
            {action === 'record_lab' && <>
              <p className="sm:col-span-2 text-sm">تُحجز الدفعة حتى مع نجاح الفحص. يتطلب الإفراج مراجعة أحدث تقرير وإجراءً منفصلًا.</p>
              <Input label="معرّف العينة" required value={lab.sample_id} onChange={sample_id => setLab({ ...lab, sample_id })} />
              <Input label="اسم المختبر" required value={lab.laboratory} onChange={laboratory => setLab({ ...lab, laboratory })} />
              <Input label="معرّف وثيقة الفحص" required value={lab.doc_id} onChange={doc_id => setLab({ ...lab, doc_id })}
                hint="وثيقة نتيجة مختبر مسجلة للمنشأة دون ارتباط بحقل." />
              <Input label="إصدار الوثيقة" inputMode="numeric" required value={lab.version} onChange={version => setLab({ ...lab, version })} />
              <Input label="تاريخ العينة" type="date" required value={lab.sampled_on} onChange={sampled_on => setLab({ ...lab, sampled_on })}
                error={sampleTooEarly ? 'تاريخ العينة يسبق إنتاج الدفعة.' : undefined} />
              <Input label="تاريخ التقرير" type="date" required value={lab.reported_on} onChange={reported_on => setLab({ ...lab, reported_on })}
                error={futureReport ? 'تاريخ التقرير في المستقبل.' : lab.reported_on && lab.reported_on < lab.sampled_on ? 'تاريخ التقرير يسبق أخذ العينة.' : undefined} />
              <Select<InventoryLabEvidence['result']> label="نتيجة الفحص" required value={lab.result} placeholder="اختر النتيجة"
                options={[{ value: 'pass', label: 'ناجح' }, { value: 'fail', label: 'راسب' }, { value: 'inconclusive', label: 'غير حاسم' }]}
                onChange={result => setLab({ ...lab, result })} />
            </>}
            {action === 'release' && <p className="sm:col-span-2 text-sm">
              {batch.lab_report_count ? 'تحقّق من نجاح أحدث تقرير وسريان وثيقته قبل الإفراج.' : 'لا يوجد فحص مسجّل لهذه الدفعة.'}
            </p>}
            {action === 'recall' && <label className="sm:col-span-2 text-sm flex items-center gap-2" style={{ color: T.danger }}>
              <input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
              أؤكد الاستدعاء النهائي للدفعة {batch.batch_id} وحفظ تنبيه داخل التطبيق فقط. لا يمكن التراجع عن الاستدعاء.
            </label>}
            {action && <Button disabled={!valid || pending} onClick={submit}>{decisionLabels[action]}</Button>}
          </>}
        </fieldset>
        {error && <p role="alert" className="mt-2 text-sm" style={{ color: T.warn }}>{error}</p>}
        {receipt && <p role="status" className="mt-2 text-sm break-words">{receipt}</p>}
      </details>
    </Card>
  );
}

function SupplierReviewForm({ scope }: { scope: string }) {
  const [id, setId] = useState('');
  const [reference, setReference] = useState('');
  const [revision, setRevision] = useState('');
  const [start, setStart] = useState('');
  const [end, setEnd] = useState('');
  const [revoke, setRevoke] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState('');
  const retry = useRef<{ body: string; key: string } | null>(null);
  const supplier = id.trim().toLowerCase();
  const version = Number(revision);
  const valid = supplierIdPattern.test(supplier) && !!reference.trim() && reference.trim().length <= 120
    && /^\d+$/.test(revision) && Number.isSafeInteger(version + 1)
    && (revoke || (!!start && !!end && start <= end));

  async function submit() {
    if (!valid || pending || getAuthScope() !== scope) return;
    const base = { supplier_id: supplier, approval_ref: reference.trim(), expected_revision: version };
    const payload: SupplierReview = revoke ? { ...base, action: 'revoke_supplier' }
      : { ...base, action: 'approve_supplier', approved_from: start, approved_until: end };
    setPending(true);
    setError('');
    setReceipt('');
    try {
      const body = JSON.stringify(payload);
      if (retry.current?.body !== body) retry.current = { body, key: commandId() };
      const result = await reviewInventorySupplier(payload, retry.current.key, scope);
      setRevision(String(result.revision));
      setReference('');
      setReceipt(`${revoke ? 'أُلغي اعتماد المورّد' : 'سُجّل اعتماد المورّد'} · ${supplier} · المراجعة ${result.revision}`);
    } catch (err) {
      const status = asApiError(err).response?.status;
      setError(status === 409 ? 'تعذّرت المراجعة. تحقّق من رقم المراجعة وحالة المورّد وفترة الاعتماد.'
        : status === 403 ? 'مراجعة الاعتماد متاحة للمالك فقط.'
        : 'لم يتأكد حفظ المراجعة. تحقّق من البيانات وأعد المحاولة.');
    } finally {
      setPending(false);
    }
  }

  return (
    <Card style={{ background: T.card2 }}>
      <details>
        <summary className="cursor-pointer font-semibold">مراجعة اعتماد المورّد</summary>
        <fieldset disabled={pending} className="grid grid-cols-1 sm:grid-cols-2 gap-3 mt-3">
          <Input label="معرّف المورّد (UUID)" value={id} required onChange={value => {
            setId(value); setRevision(''); setReference(''); setStart(''); setEnd(''); setReceipt(''); setError('');
          }} error={id && !supplierIdPattern.test(supplier) ? 'أدخل معرّف UUID صالحًا.' : undefined} />
          <Input label="رقم المراجعة الحالي" value={revision} inputMode="numeric" required
            onChange={setRevision} hint="استخدم صفرًا للمراجعة الأولى فقط." />
          <Input label="مرجع قرار الاعتماد أو الإلغاء" value={reference} required onChange={setReference}
            error={reference.trim().length > 120 ? 'الحد الأقصى 120 حرفًا.' : undefined} />
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={revoke} onChange={e => {
              setRevoke(e.target.checked); setReference(''); setError('');
            }} /> إلغاء الاعتماد الحالي
          </label>
          {!revoke && <>
            <Input label="بداية الاعتماد" required type="date" value={start} onChange={setStart} />
            <Input label="نهاية الاعتماد" required type="date" value={end} onChange={setEnd}
              error={start && end && start > end ? 'يجب ألّا تسبق النهاية تاريخ البداية.' : undefined} />
          </>}
          <Button disabled={!valid || pending} onClick={submit}>
            {pending ? 'جارٍ الحفظ…' : revoke ? 'تأكيد إلغاء الاعتماد' : 'حفظ الاعتماد'}
          </Button>
        </fieldset>
        {error && <p role="alert" className="mt-2 text-sm" style={{ color: T.warn }}>{error}</p>}
        {receipt && <p role="status" className="mt-2 text-sm break-words">{receipt}</p>}
      </details>
    </Card>
  );
}

// ── نموذج إضافة دفعة لصنف ─────────────────────────────────────────
function AddBatchForm({ item, onClose }: { item: InventoryItem; onClose: () => void }) {
  const mut = useAddInventoryBatch();
  const [f, setF] = useState<{ quantity: string; received_at: string; batch_code: string; production_date: string; expiry_date: string; supplier: string; notes: string }>({
    quantity: '', received_at: '', production_date: '', batch_code: '', expiry_date: '', supplier: '', notes: '',
  });

  const [supplierId, setSupplierId] = useState('');
  const supplier = supplierId.trim().toLowerCase();
  const traceRequired = item.category === 'pesticide' && !!item.composition;
  const complete = (!supplier || supplierIdPattern.test(supplier)) &&
    (!traceRequired || !!(f.batch_code.trim() && supplier && f.production_date && f.expiry_date));
  const today = new Date().toISOString().slice(0, 10);
  const futureReceipt = f.received_at > today;
  const dates = [f.production_date, f.received_at || today, f.expiry_date].filter(Boolean);
  const outOfOrder = dates.some((date, i) => i > 0 && date < dates[i - 1]);
  const validQuantity = validStockAmount(f.quantity);
  const canSave = complete && !futureReceipt && !outOfOrder && validQuantity;
  const onSubmit = () => {
    if (!canSave) return;
    const batch: NewInventoryBatch = {
      quantity: Number(f.quantity),
      ...(supplier ? { supplier_id: supplier } : {}),
      ...(f.received_at ? { received_at: f.received_at } : {}),
      ...(item.unit ? { unit: item.unit } : {}),
      ...(f.batch_code.trim() ? { batch_code: f.batch_code.trim() } : {}),
      ...(f.production_date ? { production_date: f.production_date } : {}),
      ...(f.expiry_date ? { expiry_date: f.expiry_date } : {}),
      ...(f.supplier.trim() ? { supplier: f.supplier.trim() } : {}),
      ...(f.notes.trim() ? { notes: f.notes.trim() } : {}),
    };
    mut.mutate({ itemId: item.item_id, batch }, { onSuccess: () => onClose() });
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={`إضافة دفعة إلى: ${item.name}`}
      footer={
        <>
          <Button tone="gold" full={false} onClick={onClose} style={{ background: 'transparent', color: T.muted, border: `1px solid ${T.line}` }}>
            إلغاء
          </Button>
          <Button tone="gold" full={false} onClick={onSubmit} disabled={mut.isPending || !canSave}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <PackagePlus className="w-4 h-4" />
            {mut.isPending ? 'جارٍ الحفظ…' : 'حفظ الدفعة'}
          </Button>
        </>
      }
    >
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        <Input label={`الكميّة${item.unit ? ` (${item.unit})` : ''}`} required type="number" inputMode="decimal"
          error={f.quantity && !validQuantity ? stockError : undefined}
          value={f.quantity} onChange={val => setF(v => ({ ...v, quantity: val }))} />
        <Input label="رمز الدفعة" required={traceRequired} value={f.batch_code} onChange={val => setF(v => ({ ...v, batch_code: val }))} />
        <Input label="تاريخ الإنتاج" required={traceRequired} type="date" value={f.production_date} onChange={val => setF(v => ({ ...v, production_date: val }))} />
        <Input label="تاريخ الاستلام" type="date" hint="اتركه فارغًا لاستلام اليوم." value={f.received_at}
          onChange={val => setF(v => ({ ...v, received_at: val }))} />
        <Input label="تاريخ الانتهاء" required={traceRequired} type="date" value={f.expiry_date} onChange={val => setF(v => ({ ...v, expiry_date: val }))} />
        <Input label="معرّف المورّد (UUID)" required={traceRequired} value={supplierId} onChange={setSupplierId}
          hint="يجب أن يكون الاعتماد ساريًا عند الاستلام واليوم."
          error={supplier && !supplierIdPattern.test(supplier) ? 'أدخل معرّف UUID صالحًا.' : undefined} />
        <Input label="اسم المورّد" hint="عند إدخال المعرّف، اترك الاسم فارغًا أو طابق السجل." value={f.supplier} onChange={val => setF(v => ({ ...v, supplier: val }))} />
        <div className="sm:col-span-2">
          <Input label="ملاحظات" value={f.notes} onChange={val => setF(v => ({ ...v, notes: val }))} />
        </div>
      </div>
      {futureReceipt && <p role="alert" className="text-xs mt-3">لا يمكن تسجيل استلام في المستقبل.</p>}
      {!futureReceipt && outOfOrder && <p role="alert" className="text-xs mt-3">يجب ترتيب التواريخ من الإنتاج إلى الاستلام ثم الانتهاء.</p>}
      {mut.isError && (
        <p role="alert" className="text-xs mt-3" style={{ color: T.warn }}>{errDetail(mut.error, 'تعذّر إضافة الدفعة. تحقّق من البيانات ومن أن تاريخ الاستلام ليس في المستقبل.')}</p>
      )}
    </Modal>
  );
}

// ── الأصناف القاربة على الانتهاء ──────────────────────────────────
function ExpiringSection({ onTrace }: { onTrace?: (id: string) => void }) {
  const { data, isLoading, isError, error, refetch } = useExpiringBatches(30);

  if (isLoading) return <LoadingState message="جارٍ تحميل الأصناف القاربة على الانتهاء…" />;
  if (isError) {
    return <ErrorState title="تعذّر تحميل الأصناف القاربة على الانتهاء"
      detail={errDetail(error, 'تعذّر الاتصال بخدمة المخزون.')} onRetry={() => refetch()} />;
  }
  const batches = data ?? [];
  if (batches.length === 0) {
    return <EmptyState icon={<CalendarClock className="w-8 h-8" />}
      title="لا توجد أصناف قاربة على الانتهاء" hint="خلال الـ30 يوماً القادمة." />;
  }

  const columns: Column<ExpiringRow>[] = [
    { key: 'name', label: 'الصنف' },
    { key: 'quantity', label: 'الكميّة', render: b => stockFormat.format(b.quantity) },
    { key: 'unit', label: 'الوحدة', render: b => b.unit ?? '—' },
    {
      key: 'expiry_date', label: 'تاريخ الانتهاء',
      render: b => <Pill tone="warn" icon={<CalendarClock className="w-3 h-3" />}>{b.expiry_date}</Pill>,
    },
  ];

  if (onTrace) {
    columns.push({
      key: 'batch_id', label: 'معرّف الدفعة',
      render: b => <div className="flex flex-wrap items-center gap-2">
        <bdi>{b.batch_id}</bdi>
        <Button full={false} onClick={() => onTrace(b.batch_id)}>تتبّع الدفعة</Button>
      </div>,
    });
  }

  return <DataTable<ExpiringRow> columns={columns} rows={batches as ExpiringRow[]} rowKey={b => b.batch_id} />;
}

type TraceRow = InventoryTraceEntry & Record<string, unknown>;
const traceColumns: Column<TraceRow>[] = [
  { key: 'operation_date', label: 'تاريخ العملية' },
  { key: 'operation_id', label: 'معرّف العملية' },
  { key: 'farm_id', label: 'المزرعة' },
  { key: 'field_id', label: 'الحقل' },
  { key: 'season_id', label: 'الموسم' },
  { key: 'deducted', label: 'الكمية المصروفة', render: r =>
    r.deducted == null ? '—' : <bdi>{r.deducted} {r.deducted_unit || 'وحدة غير محددة'}</bdi> },
];

type TraceState =
  | { status: 'loading' }
  | { status: 'failed'; message: string }
  | { status: 'ready'; page: InventoryTracePage; number: number };

// The parent remounts this section on account, tenant, role or session change.
// Keep only the current page in memory and discard superseded responses.
function BatchSection({ scope }: { scope: string | null }) {
  const [id, setId] = useState('');
  const [trace, setTrace] = useState<TraceState | null>(null);
  const request = useRef<AbortController | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const visible = !!scope && scope === getAuthScope();
  useEffect(() => () => request.current?.abort(), []);

  function edit(value: string) {
    request.current?.abort();
    setTrace(null);
    setId(value);
  }

  async function search(value: string, cursor?: string, number = 1) {
    const batch = value.trim();
    edit(batch);
    if (!scope || scope !== getAuthScope() || !batch || batch.length > 50) return;
    const controller = new AbortController();
    request.current = controller;
    heading.current?.focus();
    setTrace({ status: 'loading' });
    try {
      const page = await getInventoryTrace(batch, cursor, controller.signal, scope);
      if (!controller.signal.aborted && getAuthScope() === scope) {
        setTrace({ status: 'ready', page, number });
      }
    } catch (err) {
      if (controller.signal.aborted || getAuthScope() !== scope) return;
      const status = asApiError(err).response?.status;
      const message = status === 403 ? 'لا تملك صلاحية تتبّع الدفعات.'
        : status === 404 || status === 503 ? 'خدمة تتبّع الدفعات غير متاحة حاليًا.'
        : 'تعذّر تحميل الإيصالات. تحقّق من المعرّف وأعد البحث من البداية.';
      setTrace({ status: 'failed', message });
    }
  }

  const tooLong = id.trim().length > 50;
  const page = trace?.status === 'ready' ? trace.page : null;
  const first = page?.entries[0];
  return (
    <>
      {/* الأصناف القاربة على الانتهاء */}
      <Card style={{ background: T.card2 }}>
        <div className="flex items-center gap-2 mb-3">
          <CalendarClock className="w-4 h-4" style={{ color: T.warn }} />
          <span className="text-sm font-semibold" style={{ color: T.ink }}>قاربت على الانتهاء (خلال 30 يوماً)</span>
        </div>
        <ExpiringSection onTrace={visible ? batchId => search(batchId) : undefined} />
      </Card>
      {visible && (
        <Card style={{ background: T.card2 }}>
          <div className="space-y-3">
            <h3 ref={heading} tabIndex={-1} className="font-semibold">تتبّع صرف الدفعات</h3>
            <p className="text-sm" style={{ color: T.muted }}>
              يعرض البحث إيصالات الصرف الناجحة المحفوظة ضمن صلاحياتك، حتى 500 إيصال في الصفحة.
              قد تتغيّر النتائج أثناء التصفّح. لا يرسل البحث إشعارات استدعاء.
            </p>
            <div className="flex flex-wrap items-end gap-3">
              <Input label="معرّف الدفعة" required value={id} onChange={edit}
                placeholder="المعرّف الداخلي للدفعة" error={tooLong ? 'الحد الأقصى 50 حرفًا.' : undefined} />
              <Button full={false} disabled={!id.trim() || tooLong || trace?.status === 'loading'}
                onClick={() => search(id)}>عرض الإيصالات</Button>
            </div>
            {trace?.status === 'loading' && <LoadingState message="جارٍ تحميل إيصالات الصرف…" />}
            {trace?.status === 'failed' && <p role="alert" style={{ color: T.warn }}>{trace.message}</p>}
            {page && trace?.status === 'ready' && (
              <>
                <p role="status">الصفحة {trace.number} · عدد الإيصالات في هذه الصفحة {page.total}</p>
                {first && <p className="text-sm">
                  رمز الدفعة <bdi>{first.batch_code || '—'}</bdi> · المورّد <bdi>{first.supplier || '—'}</bdi>
                  {' · '}{first.on_hold ? 'الدفعة محجوزة عند جلب السجل' : 'الدفعة غير محجوزة عند جلب السجل'}
                </p>}
                <DataTable<TraceRow> columns={traceColumns} rows={page.entries as TraceRow[]}
                  rowKey={r => r.operation_id} emptyTitle="لا توجد إيصالات محفوظة لهذه الدفعة ضمن نطاقك." />
                {page.truncated && page.next_inventory_cursor && (
                  <Button full={false} onClick={() => search(id, page.next_inventory_cursor, trace.number + 1)}>
                    الصفحة التالية
                  </Button>
                )}
              </>
            )}
          </div>
        </Card>
      )}
    </>
  );
}

// ── الصفحة ────────────────────────────────────────────────────────
export default function InventoryPage() {
  const role = useAuthStore(s => s.user?.role);
  const mayMutate = canManage(role);
  const identity = useAuthSessionQueryIdentity();
  const scope = identity && mayMutate ? JSON.stringify([identity[0], String(identity[1])]) : null;

  const { data, isLoading, isError, error, refetch } = useInventoryItems();
  const [showAddItem, setShowAddItem] = useState(false);
  const [batchFor, setBatchFor] = useState<string | null>(null);

  const items = data ?? [];
  // الصنف المُختار لإضافة دفعة (يقود فتح المودال).
  const batchItem = batchFor ? items.find(it => it.item_id === batchFor) ?? null : null;

  // أعمدة جدول الأصناف (DataTable). عمود «إجراء» يظهر للمخوّلين فقط.
  const itemColumns: Column<ItemRow>[] = [
    { key: 'category', label: 'الفئة', render: it => <span style={{ color: T.muted }}>{it.category}</span> },
    {
      key: 'name', label: 'الاسم',
      render: it => (
        <span className="inline-flex items-center gap-2 flex-wrap">
          <span style={{ color: T.ink }}>{it.name}</span>
          {it.low_stock === null && <Pill>تعذّر تقييم حدّ الطلب</Pill>}
          {it.low_stock && (
            <Pill tone="danger" icon={<AlertTriangle className="w-2.5 h-2.5" />}>مخزون منخفض</Pill>
          )}
        </span>
      ),
    },
    {
      key: 'total_quantity', label: 'الكميّة',
      render: it => it.total_quantity != null
        ? stockFormat.format(it.total_quantity)
        : it.quantities_by_unit?.map(({ quantity, unit }) => `${quantity} ${unit ?? 'وحدة غير محددة'}`).join(' · ') || '—',
    },
    { key: 'unit', label: 'الوحدة', render: it => it.total_quantity == null && it.quantities_by_unit?.length ? 'حسب الدفعات' : it.unit ?? '—' },
    ...(mayMutate
      ? [{
          key: 'item_id' as const, label: 'إجراء',
          render: (it: ItemRow) => (
            <Button tone="gold" full={false} onClick={() => setBatchFor(it.item_id)}
              style={{ padding: '6px 12px', fontSize: 12, fontWeight: 700, display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <PackagePlus className="w-3.5 h-3.5" /> إضافة دفعة
            </Button>
          ),
        }]
      : []),
  ];

  return (
    <div className="space-y-5 max-w-5xl mx-auto" dir="rtl">
      {/* رأس الصفحة */}
      <div className="flex flex-wrap items-center gap-3 justify-between">
        <div className="flex items-center gap-2">
          <Boxes className="w-5 h-5" style={{ color: T.green }} />
          <div>
            <h2 className="text-xl font-bold" style={{ color: T.ink }}>المخزون</h2>
            <p className="text-sm" style={{ color: T.muted }}>مخزون المدخلات الزراعيّة: الكميّات، حدّ إعادة الطلب، والصلاحيّة.</p>
          </div>
        </div>
        {mayMutate && (
          <Button full={false} onClick={() => setShowAddItem(true)}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
            <PlusCircle className="w-4 h-4" /> إضافة صنف
          </Button>
        )}
      </div>

      {/* نموذج إضافة صنف (للمخوّلين فقط) — داخل Modal */}
      {mayMutate && showAddItem && (
        <AddItemForm onClose={() => setShowAddItem(false)} existingItems={items} />
      )}

      {/* نموذج إضافة دفعة — داخل Modal مدفوع بـbatchFor */}
      {mayMutate && batchItem && (
        <AddBatchForm item={batchItem} onClose={() => setBatchFor(null)} />
      )}

      {role === 'owner' && scope && <SupplierReviewForm key={JSON.stringify(identity)} scope={scope} />}
      {role === 'owner' && scope && identity?.[0] && <BatchReviewForm tenant={identity[0]} key={`batch-${JSON.stringify(identity)}`} scope={scope} />}

      {/* قائمة الأصناف */}
      <Card style={{ background: T.card2 }}>
        <div className="flex items-center gap-2 mb-3">
          <Boxes className="w-4 h-4" style={{ color: T.green }} />
          <span className="text-sm font-semibold" style={{ color: T.ink }}>الأصناف</span>
        </div>

        {isLoading && <LoadingState message="جارٍ تحميل المخزون…" />}

        {isError && (
          <ErrorState title="تعذّر تحميل المخزون"
            detail={errDetail(error, 'تعذّر الاتصال بخدمة المخزون.')} onRetry={() => refetch()} />
        )}

        {!isLoading && !isError && items.length === 0 && (
          <EmptyState icon={<Boxes className="w-8 h-8" />}
            title="لا توجد أصناف في المخزون بعد"
            hint={mayMutate ? 'ابدأ بإضافة صنف جديد.' : 'لم تُسجَّل أي أصناف حتى الآن.'} />
        )}

        {!isLoading && !isError && items.length > 0 && (
          <DataTable<ItemRow> columns={itemColumns} rows={items as ItemRow[]} rowKey={it => it.item_id} />
        )}
      </Card>

      <BatchSection key={`trace-${JSON.stringify(identity)}`} scope={scope} />
    </div>
  );
}
