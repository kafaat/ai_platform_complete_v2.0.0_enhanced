// FieldView Traceability — مستوحى من Farmonaut (traceability من المزرعة إلى السوق):
// يجمع سجلّ الحقل/الموسم في تقرير قابل للمشاركة/التصدير — الهويّة + الموسم + العمليّات
// المنفَّذة + الماء المُطبَّق + الوصفات. صدق: يُبنى من بيانات حقيقيّة فقط (حقل · موسم ·
// مهامّ مكتملة · دفتر مياه · وصفات)؛ لا يُدرَج حقل لا قيمة له، ولا أرقام مُختلَقة.
import type { WaterLedgerPeriod } from './seasonWaterEvidence';

export interface TraceabilityOperation {
  label: string;
  date: string; // ISO أو '—'
}

export interface TraceabilitySeasonLite {
  crops?: string[];
  cultivar?: string | null;
  sowing_date?: string | null;
  plowing_date?: string | null;
  land_leveling_date?: string | null;
  irrigation_type?: string | null;
  status?: string | null;
  season_end?: string | null;
}

export interface TraceabilityInput {
  fieldName?: string | null;
  crop?: string | null;
  areaHa?: number | null;
  season?: TraceabilitySeasonLite | null;
  completedOps?: TraceabilityOperation[];
  /** إجماليّ الريّ المُطبَّق (mm) من الدفتر. */
  irrigationMm?: number | null;
  irrigationPeriod?: WaterLedgerPeriod | null;
  prescriptionCount?: number | null;
}

export interface TraceabilityFact {
  label: string;
  value: string;
}

export interface TraceabilityReport {
  title: string;
  facts: TraceabilityFact[];
  operations: TraceabilityOperation[];
  hasData: boolean;
}

function fdate(s: string | null | undefined): string {
  const d = String(s ?? '').slice(0, 10);
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? d : '—';
}

export function buildTraceabilityReport(input: TraceabilityInput): TraceabilityReport {
  const fieldName = input.fieldName || 'الحقل';
  const facts: TraceabilityFact[] = [];
  const push = (label: string, value: string | null | undefined) => {
    if (value != null && value !== '' && value !== '—') facts.push({ label, value });
  };

  // A field's current crop is not evidence about a selected historical/planned season.
  // Preserve the owner's crop list and withhold the fact if that season has no crop.
  const seasonCrops = Array.isArray(input.season?.crops)
    ? input.season.crops.filter((crop) => typeof crop === 'string' && crop.trim()).map((crop) => crop.trim())
    : [];
  push('المحصول', input.season != null ? seasonCrops.join('، ') : input.crop);
  push('المساحة', input.areaHa != null && input.areaHa > 0 ? `${input.areaHa.toFixed(1)} هـ` : null);
  push('الصنف', input.season?.cultivar ?? null);
  push('نوع الريّ', input.season?.irrigation_type ?? null);
  push('حالة الموسم', input.season?.status ?? null);
  if (input.season?.land_leveling_date) push('تسوية الأرض', fdate(input.season.land_leveling_date));
  if (input.season?.plowing_date) push('الحراثة', fdate(input.season.plowing_date));
  if (input.season?.sowing_date) push('البذار', fdate(input.season.sowing_date));
  if (input.season?.season_end) push('نهاية الموسم', fdate(input.season.season_end));
  if (typeof input.irrigationMm === 'number' && Number.isFinite(input.irrigationMm) &&
      (input.irrigationMm > 0 || (input.irrigationMm === 0 && input.irrigationPeriod != null))) {
    push('الماء المُطبَّق', `${Math.round(input.irrigationMm)} مم`);
    if (input.irrigationPeriod) push('فترة دفتر المياه', `${input.irrigationPeriod.from} — ${input.irrigationPeriod.to}`);
  }
  if (typeof input.prescriptionCount === 'number' && input.prescriptionCount > 0) {
    push('وصفات التطبيق المتغيّر', String(input.prescriptionCount));
  }

  const operations = (input.completedOps ?? []).map((o) => ({ label: o.label, date: fdate(o.date) }));
  const hasData = facts.length > 0 || operations.length > 0;

  return { title: `سجلّ ${fieldName}`, facts, operations, hasData };
}

/** يُصدِّر التقرير كـMarkdown قابل للمشاركة (نصّ حقيقيّ من بيانات الحقل). */
export function traceabilityToMarkdown(r: TraceabilityReport): string {
  const lines: string[] = [`# ${r.title}`, ''];
  if (r.facts.length) {
    lines.push('## المعطيات');
    for (const f of r.facts) lines.push(`- **${f.label}:** ${f.value}`);
    lines.push('');
  }
  if (r.operations.length) {
    lines.push('## العمليّات المنفَّذة');
    for (const o of r.operations) lines.push(`- ${o.date} — ${o.label}`);
    lines.push('');
  }
  if (!r.hasData) lines.push('_لا سجلّ كافٍ بعد لهذا الحقل._');
  return lines.join('\n');
}

// Read-only projection of the prescription owner's persisted season binding.
// A field total, a legacy unresolved row, or a stale/foreign response is not season evidence.
interface PrescriptionEvidence {
  field_id: string;
  total: number;
  note_ar?: string;
  prescriptions: readonly {
    prescription_id: string;
    field_id: string;
    season_id?: string | null;
    season_resolution_status?: string | null;
  }[];
}

export function seasonPrescriptionCount(
  fieldId: string | null | undefined,
  season: { field_id: string; season_id: string } | null,
  response: PrescriptionEvidence | null | undefined,
): number | null {
  if (!fieldId || !season || season.field_id !== fieldId || !season.season_id ||
      !response || response.field_id !== fieldId || response.note_ar ||
      !Array.isArray(response.prescriptions) || response.total !== response.prescriptions.length) return null;
  const ids = new Set();
  let count = 0;
  for (const row of response.prescriptions) {
    if (!row || row.field_id !== fieldId || typeof row.prescription_id !== 'string' ||
        !row.prescription_id || ids.has(row.prescription_id)) return null;
    ids.add(row.prescription_id);
    if (row.season_id === season.season_id && row.season_resolution_status === 'resolved') count++;
  }
  return count;
}


// A recommendation/task is not evidence that an agricultural activity was performed.
// Use only the activity owner's explicit season binding and recorded performance date.
// The owner endpoint returns a bounded recent list; this is evidence, not a full-season count.
interface ActivityEvidence {
  activity_id: string;
  field_id: string;
  season_id: string | null;
  activity_type: string;
  status: string;
  performed_on: string | null;
}

export function seasonCompletedOperations(
  fieldId: string | null | undefined,
  season: { field_id: string; season_id: string } | null,
  rows: readonly ActivityEvidence[] | null | undefined,
  today: string,
): TraceabilityOperation[] {
  if (!fieldId || !season || season.field_id !== fieldId || !season.season_id ||
      !Array.isArray(rows)) return [];
  const ids = new Set();
  const operations: TraceabilityOperation[] = [];
  for (const row of rows) {
    if (!row || row.field_id !== fieldId || typeof row.activity_id !== 'string' ||
        !row.activity_id || ids.has(row.activity_id)) return [];
    ids.add(row.activity_id);
    if (row.season_id !== season.season_id || row.status !== 'done') continue;
    const date = row.performed_on;
    if (typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(date)) continue;
    const parsed = new Date(`${date}T00:00:00Z`);
    if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== date || date > today) continue;
    if (typeof row.activity_type !== 'string' || !row.activity_type.trim()) continue;
    operations.push({ label: row.activity_type, date });
  }
  return operations;
}
