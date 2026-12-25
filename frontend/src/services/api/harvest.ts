import type { IncomeDisclosure } from '../../lib/fieldProfitability';
import { kongApi } from './client';

export type Lot = {
  harvest_lot_id: string;
  crop: string | null;
  harvest_date: string;
  quantity_kg: number;
  status: string;
  weighed: boolean;
  harvest_events: number;
};

export type Sale = {
  harvest_lot_id: string;
  custody_event_id: number;
  quantity_kg: number;
  occurred_at: string;
  status?: 'unpriced' | 'posted' | 'reversed' | null;
  receipt_line?: string | null;
};

/** Income typed by hand beside a sale's receipt: the margin stays hidden until it is declared. */
export type TypedIncome = {
  revenue_id: string;
  revenue_date: string;
  product_name: string | null;
  amount: number;
  currency: string;
  beside_receipt_line: string;
};

type Scope = { field_id: string; season_id: string };
export type HarvestReview = Scope & {
  crops: string[];
  status: string;
  sowing_date: string | null;
  season_end: string | null;
  area_ha: number | null;
  sealed: boolean;
  /** Lots of this harvest window recorded without a season. Naming them in the seal assigns them. */
  unassigned_lots?: Lot[];
  unassigned_lot_ids?: string[];
  adoption_digest?: string | null;
  harvested_area_ha: number | null;
  ledger_enabled: boolean;
  lots: Lot[];
  sales: Sale[];
  typed_income?: TypedIncome[];
};

export type Custody = { event_type: 'harvest' | 'sales'; quantity_kg: number; occurred_at: string };
type Receipt = { custody_event_id: number; receipt_line: string };
export type Reconciliation = {
  harvested_area_ha: string;
  lot_ids: string[];
  adoption_digest?: string;
  sales?: (Receipt & { currency: string; unit_price: string; replaces_receipt_line?: string; manual_revenue_id?: string })[];
  reversals?: (Receipt & { reason: string; posted_receipt_line: string })[];
  typed_income?: { revenue_id: string; receipt_line: string; distinct_from_receipt_line: string }[];
};

export type HarvestReceipt = Scope & {
  crop: string;
  replayed: boolean;
  posted_sales: number[];
  reversed_sales: number[];
  declared_income?: string[];
  harvested_area_ha: number;
  actual_yield_t_ha: number;
  quantity_kg: number;
  harvest_digest: string;
  economics: IncomeDisclosure & { available: boolean; season_id?: string; currency?: string; gross_margin?: number | null };
  outcomes?: { conflict?: number; recorded: number; pending: number; missing_prediction: number };
};

const id = (v: string) => typeof v === 'string' && v.trim() && v !== '.' && v !== '..' && v.length <= 50;
const day = (v: string | null) => typeof v === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(v) &&
  Number.isFinite(Date.parse(v)) && new Date(v).toISOString().slice(0, 10) === v;
const positive = (v: number | null) => v != null && Number.isFinite(v) && v > 0;
const validKg = (n: number) => positive(n) && n <= 9999999999.99 && Number(n.toFixed(2)) === n;
const validDigest = (v: unknown): v is string => typeof v === 'string' && /^[a-f0-9]{64}$/.test(v);
const eventId = (v: number) => Number.isSafeInteger(v) && v > 0;
const path = ({ field_id, season_id }: Scope) =>
  `/api/v1/fields/${encodeURIComponent(field_id)}/seasons/${encodeURIComponent(season_id)}/harvest-reconciliation`;
const reviewPath = ({ field_id, season_id }: Scope) =>
  `/api/v1/harvest-lots?field_id=${encodeURIComponent(field_id)}&season_id=${encodeURIComponent(season_id)}&review=true`;

function assertMatch(ok: unknown): asserts ok {
  if (!ok) throw new Error('harvest_response_mismatch');
}

export const allLots = (s: HarvestReview) => [...s.lots, ...(s.unassigned_lots ?? [])];

// Only a candidate named by the review may inherit the crop. SQL btrim removes ordinary spaces.
export function validAdoption(s: HarvestReview) {
  // A late lot cannot enter a sealed harvest or block its financial operations.
  if (s.sealed) return true;
  const candidates = s.unassigned_lots ?? [];
  if (s.unassigned_lot_ids !== undefined) {
    if (!Array.isArray(s.unassigned_lot_ids) || s.unassigned_lot_ids.length !== candidates.length) return false;
    const ids = new Set(s.unassigned_lot_ids);
    if (ids.size !== candidates.length || !candidates.every(l => ids.has(l.harvest_lot_id))) return false;
  }
  if (!candidates.length) return true;
  return validDigest(s.adoption_digest) && candidates.every(l =>
    l.crop === s.crops[0] || l.crop === null || (typeof l.crop === 'string' && !/[^ ]/.test(l.crop)));
}

// Never authorize a write from an unscoped, incomplete or ambiguous response.
export async function readHarvest(scope: Scope, expectedAuthScope: string, signal: AbortSignal) {
  assertMatch(id(scope.field_id) && id(scope.season_id));
  const { data: s } = await kongApi.get<HarvestReview>(reviewPath(scope), { expectedAuthScope, signal });
  assertMatch(s?.field_id === scope.field_id && s.season_id === scope.season_id &&
    Array.isArray(s.crops) && s.crops.length === 1 && id(s.crops[0]) &&
    ['active', 'closed'].includes(s.status) && day(s.sowing_date) &&
    (s.season_end === null || (day(s.season_end) && s.sowing_date && s.season_end >= s.sowing_date)) &&
    (s.area_ha === null || positive(s.area_ha)) && typeof s.ledger_enabled === 'boolean' &&
    typeof s.sealed === 'boolean' && (s.sealed ? positive(s.harvested_area_ha) : s.harvested_area_ha === null) &&
    (s.unassigned_lots === undefined || Array.isArray(s.unassigned_lots)) &&
    Array.isArray(s.lots) && Array.isArray(s.sales) && s.lots.length <= 1000);
  assertMatch(validAdoption(s));
  const lotIds = new Set(s.lots.map(l => l.harvest_lot_id));
  const all = allLots(s);
  assertMatch(new Set(all.map(l => l.harvest_lot_id)).size === all.length && all.every(l => id(l.harvest_lot_id) &&
    day(l.harvest_date) && (l.crop === s.crops[0] || !lotIds.has(l.harvest_lot_id)) && typeof l.status === 'string' &&
    validKg(l.quantity_kg) && typeof l.weighed === 'boolean' && Number.isInteger(l.harvest_events) &&
    l.harvest_events >= 0 && (!l.weighed || l.harvest_events === 1)));
  assertMatch(new Set(s.sales.map(e => e.custody_event_id)).size === s.sales.length &&
    s.sales.every(e => lotIds.has(e.harvest_lot_id) && eventId(e.custody_event_id) &&
      validKg(e.quantity_kg) && Number.isFinite(Date.parse(e.occurred_at)) &&
      (!s.ledger_enabled ? e.receipt_line == null && e.status == null :
        e.status === 'unpriced' ? e.receipt_line == null :
          (e.status === 'posted' || e.status === 'reversed') && typeof e.receipt_line === 'string' &&
          /^\S{1,128}$/.test(e.receipt_line))));
  assertMatch(s.typed_income === undefined || (Array.isArray(s.typed_income) && s.typed_income.every(i =>
    typeof i.revenue_id === 'string' && !!i.revenue_id && Number.isFinite(i.amount) && /^\S{1,128}$/.test(i.beside_receipt_line))));
  return s;
}

const keyed = (expectedAuthScope: string, key: string) => ({
  expectedAuthScope, headers: { 'Idempotency-Key': key },
});

export async function createLot(body: Scope & { crop: string; harvest_date: string; quantity_kg: number },
  auth: string, key: string) {
  const { data } = await kongApi.post<typeof body & {
    harvest_lot_id: string; phi_check?: { limitations?: string[] };
  }>('/api/v1/harvest-lots', body, keyed(auth, key));
  assertMatch(id(data?.harvest_lot_id) && data.field_id === body.field_id && data.season_id === body.season_id &&
    data.crop === body.crop && data.harvest_date === body.harvest_date && data.quantity_kg === body.quantity_kg);
  return data;
}

export async function recordCustody(lotId: string, body: Custody, auth: string, key: string) {
  const { data } = await kongApi.post<Custody & { custody_event_id: number; harvest_lot_id: string }>(
    `/api/v1/harvest-lots/${encodeURIComponent(lotId)}/custody-events`, body, keyed(auth, key),
  );
  assertMatch(data?.harvest_lot_id === lotId && eventId(data.custody_event_id) &&
    body.event_type === data.event_type && body.quantity_kg === data.quantity_kg &&
    Date.parse(body.occurred_at) === Date.parse(data.occurred_at));
  return data;
}

export async function reconcileHarvest(s: HarvestReview, body: Reconciliation, expectedAuthScope: string) {
  // Keep the exact reviewed token for retries. A new review requires fresh consent.
  assertMatch(validAdoption(s));
  if (!s.sealed && s.unassigned_lots?.length) {
    assertMatch(!body.sales && !body.reversals && !body.typed_income && body.adoption_digest === s.adoption_digest);
  } else {
    assertMatch(body.adoption_digest === undefined);
  }
  const { data: r } = await kongApi.post<HarvestReceipt>(path(s), body, { expectedAuthScope });
  const expected = body.sales?.[0] ?? body.reversals?.[0];
  const changed = body.reversals ? r?.reversed_sales : r?.posted_sales;
  const unchanged = body.reversals ? r?.posted_sales : r?.reversed_sales;
  assertMatch(r?.field_id === s.field_id && r.season_id === s.season_id && r.crop === s.crops[0] &&
    r.harvested_area_ha === Number(body.harvested_area_ha) && positive(r.actual_yield_t_ha) &&
    Math.round(r.quantity_kg * 100) === allLots(s).filter(l => body.lot_ids.includes(l.harvest_lot_id))
      .reduce((sum, l) => sum + Math.round(l.quantity_kg * 100), 0) &&
    typeof r.replayed === 'boolean' && validDigest(r.harvest_digest) &&
    Array.isArray(unchanged) && unchanged.length === 0 && Array.isArray(changed) &&
    (expected && !r.replayed ? changed.length === 1 && changed[0] === expected.custody_event_id : changed.length === 0) &&
    (!body.typed_income || r.replayed || r.declared_income?.[0] === body.typed_income[0].revenue_id));
  return r;
}
