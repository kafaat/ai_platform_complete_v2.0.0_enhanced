import { allLots, validAdoption } from '../services/api/harvest';
import type { Custody, HarvestReview, Lot, Reconciliation, Sale, TypedIncome } from '../services/api/harvest';

export type Action =
  | { kind: 'new' }
  | { kind: 'weigh' | 'sale'; lot: Lot }
  | { kind: 'seal' }
  | { kind: 'post' | 'reverse'; sale: Sale }
  | { kind: 'declare'; income: TypedIncome };

export const labels = {
  new: 'دفعة حصاد جديدة', weigh: 'استكمال الوزن', sale: 'تسجيل بيع',
  seal: 'تثبيت الحصاد', post: 'إضافة إيصال', reverse: 'عكس الإيراد', declare: 'هذا بيع مستقل',
};

export type Command =
  | { kind: 'custody'; lotId?: string; harvestDate: string; event: Custody; createKey: string; eventKey: string }
  | { kind: 'reconcile'; body: Reconciliation };

export function remainingKg(s: HarvestReview, lot: Lot) {
  // A financial reversal never replenishes stock. Active listings are checked under lock by the server.
  const sold = s.sales.filter(e => e.harvest_lot_id === lot.harvest_lot_id)
    .reduce((n, e) => n + Math.round(e.quantity_kg * 100), 0);
  return (Math.round(lot.quantity_kg * 100) - sold) / 100;
}

/** Today in the person's own calendar, for a date input. */
export const today = () => {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
};
const inSeason = (s: HarvestReview, date: string) => !!s.sowing_date && date >= s.sowing_date &&
  date <= today() && (!s.season_end || date <= s.season_end);

export function readyToSeal(s: HarvestReview) {
  // A sealed season was checked when it was sealed. Lots found later are not part of it.
  if (s.sealed) return s.lots.length > 0;
  if (!validAdoption(s) || s.lots.some(l => l.crop !== s.crops[0])) return false;
  const lots = allLots(s);
  return lots.length > 0 && lots.every(l => l.weighed && inSeason(s, l.harvest_date) && remainingKg(s, l) >= 0);
}

function decimal(value: string, kg = false) {
  const number = value.replace(/[٠-٩]/g, c => String(c.charCodeAt(0) - 1632)).replace('٫', '.');
  const pattern = kg ? /^\d{1,10}(?:\.\d{1,2})?$/ : /^\d{1,8}(?:\.\d{1,6})?$/;
  if (!pattern.test(number) || Number(number) <= 0) {
    throw new Error(kg ? 'أدخل وزناً موجباً بمنزلتين عشريتين كحد أقصى.' :
      'أدخل قيمة موجبة من ثماني خانات صحيحة وست منازل عشرية كحد أقصى.');
  }
  return number;
}

export function prepare(s: HarvestReview, action: Action, form: FormData): Command {
  const get = (name: string) => String(form.get(name) ?? '').trim();
  if (action.kind === 'new' || action.kind === 'weigh' || action.kind === 'sale') {
    const lot = action.kind === 'new' ? undefined : action.lot;
    const sale = action.kind === 'sale';
    const weight = action.kind === 'weigh' ? action.lot.quantity_kg : Number(decimal(get('kg'), true));
    const date = lot?.harvest_date ?? get('date');
    const local = get('time');
    const time = new Date(local);
    if (!inSeason(s, date) || !Number.isFinite(time.getTime()) || time.getTime() > Date.now() ||
        local.slice(0, 10) < date) throw new Error('تحقق من تاريخ الحصاد ووقت الحدث المحلي وحدود الموسم.');
    if (sale && lot) {
      if (!lot.weighed || weight > remainingKg(s, lot)) throw new Error('الكمية تتجاوز رصيد الدفعة الموزونة.');
      const sameLot = s.sales.filter(e => e.harvest_lot_id === lot.harvest_lot_id);
      if (sameLot.some(e => Date.parse(e.occurred_at) > time.getTime())) throw new Error('وقت البيع يسبق آخر بيع مسجّل.');
      if (sameLot.some(e => Date.parse(e.occurred_at) === time.getTime() && e.quantity_kg === weight)) {
        throw new Error('هناك بيع بنفس الوقت والوزن. راجع الحدث المسجّل قبل المتابعة.');
      }
    } else if (s.sealed || (lot && lot.harvest_events !== 0)) {
      throw new Error('لا يمكن تغيير الوزن المثبت.');
    }
    if (typeof globalThis.crypto?.randomUUID !== 'function') throw new Error('يلزم اتصال آمن لإنشاء معرّف العملية.');
    return { kind: 'custody', lotId: lot?.harvest_lot_id, harvestDate: date,
      event: { event_type: sale ? 'sales' : 'harvest', quantity_kg: weight, occurred_at: time.toISOString() },
      createKey: crypto.randomUUID(), eventKey: crypto.randomUUID() };
  }

  if (!readyToSeal(s)) throw new Error('تحقق من الدفعات وأوزانها قبل التثبيت.');
  const area = decimal(s.sealed ? String(s.harvested_area_ha) : get('area'));
  if (!s.area_ha || Number(area) > s.area_ha) throw new Error('تحقق من المساحة المحصودة وحدود الحقل.');
  const body: Reconciliation = { harvested_area_ha: area, lot_ids: (s.sealed ? s.lots : allLots(s)).map(l => l.harvest_lot_id) };
  // Only a person can say that a lot recorded without a season belongs to this harvest.
  if (!s.sealed && s.unassigned_lots?.length) {
    if (action.kind !== 'seal' || get('adopt') !== 'on' || !s.adoption_digest) {
      throw new Error('أكّد أن الدفعات المسجّلة بلا موسم من حصاد هذا الموسم.');
    }
    body.adoption_digest = s.adoption_digest;
  }
  if (action.kind === 'post' || action.kind === 'reverse') {
    const { sale } = action;
    const receipt_line = get('ref');
    if (!s.ledger_enabled || (action.kind === 'post' ? sale.status !== 'unpriced' && sale.status !== 'reversed' : sale.status !== 'posted') ||
        !/^\S{1,128}$/.test(receipt_line) || receipt_line === sale.receipt_line) {
      throw new Error('تحقق من حالة البيع وأدخل مرجع سطر جديداً بلا مسافات.');
    }
    const item = { custody_event_id: sale.custody_event_id, receipt_line };
    if (action.kind === 'post') {
      const currency = get('currency').toUpperCase();
      if (!/^[A-Z]{3}$/.test(currency)) throw new Error('أدخل رمز العملة من ثلاثة أحرف إنجليزية.');
      const manual = get('manual');
      if (manual && (sale.status !== 'unpriced' || !/^\S{1,128}$/.test(manual))) {
        throw new Error('تحقق من معرّف الإيراد اليدوي.');
      }
      body.sales = [{ ...item, currency, unit_price: decimal(get('price')),
        ...(manual && { manual_revenue_id: manual }),
        ...(sale.status === 'reversed' && { replaces_receipt_line: sale.receipt_line! }) }];
    } else {
      const reason = get('reason');
      if (!reason || reason.length > 500) throw new Error('أدخل سبب عكس الإيراد.');
      body.reversals = [{ ...item, reason, posted_receipt_line: sale.receipt_line! }];
    }
  }
  if (action.kind === 'declare') {
    const receipt_line = get('ref');
    const { revenue_id, beside_receipt_line } = action.income;
    if (!/^\S{1,128}$/.test(receipt_line) || receipt_line === beside_receipt_line) {
      throw new Error('أدخل مرجع سطر جديداً بلا مسافات من إيصال هذا البيع.');
    }
    body.typed_income = [{ revenue_id, receipt_line, distinct_from_receipt_line: beside_receipt_line }];
  }
  return { kind: 'reconcile', body };
}
