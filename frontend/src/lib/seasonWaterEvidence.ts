// Date-bounded projection of the owning field water ledger; never a season_id attribution.
export interface WaterLedgerPeriod { from: string; to: string }
interface WaterSeason {
  field_id: string;
  season_id: string;
  status: string;
  sowing_date: string | null;
  season_end: string | null;
}
interface WaterEvidence {
  field_id: string;
  period?: { from?: string | null; to?: string | null };
  efficiency?: { irrigation_mm_total?: number | null };
}

function validDay(day: string | null | undefined): day is string {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
  const date = new Date(day + 'T00:00:00Z');
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === day;
}

function measuredWindow(season: WaterSeason, lastCompleteDay: string): WaterLedgerPeriod | null {
  if (!validDay(season.sowing_date)) return null;
  if (season.status !== 'active' && season.status !== 'closed') return null;
  if (season.season_end != null && !validDay(season.season_end)) return null;
  if (season.status === 'closed' && (!season.season_end || season.season_end > lastCompleteDay)) return null;
  const to = season.season_end && season.season_end < lastCompleteDay ? season.season_end : lastCompleteDay;
  return season.sowing_date <= to ? { from: season.sowing_date, to } : null;
}

/** Completed UTC ledger days only; no unbounded fallback, planned season or ambiguous overlap. */
export function seasonWaterPeriod(
  fieldId: string | null | undefined,
  season: WaterSeason | null,
  seasons: readonly WaterSeason[],
  today: string,
): WaterLedgerPeriod | null {
  if (!fieldId || !season || season.field_id !== fieldId || !season.season_id || !validDay(today)) return null;
  if (seasons.filter((s) => s.field_id === fieldId && s.season_id === season.season_id).length !== 1) return null;
  const lastCompleteDay = new Date(Date.parse(today + 'T00:00:00Z') - 86400000).toISOString().slice(0, 10);
  const window = measuredWindow(season, lastCompleteDay);
  if (!window) return null;
  for (const other of seasons) {
    if (other.field_id !== fieldId || other.season_id === season.season_id || other.status === 'planned') continue;
    // A season beginning after the requested window cannot contribute to it.
    if (validDay(other.sowing_date) && other.sowing_date > window.to) continue;
    const candidate = measuredWindow(other, lastCompleteDay);
    if (!candidate || (candidate.from <= window.to && candidate.to >= window.from)) return null;
  }
  return window;
}

/** Require the owner response to echo the exact field and inclusive window; zero is evidence. */
export function seasonIrrigationMm(
  fieldId: string | null | undefined,
  period: WaterLedgerPeriod | null,
  evidence: WaterEvidence | null | undefined,
): number | null {
  if (!fieldId || !period || !evidence || evidence.field_id !== fieldId ||
      evidence.period?.from !== period.from || evidence.period?.to !== period.to) return null;
  const mm = evidence.efficiency?.irrigation_mm_total;
  return typeof mm === 'number' && Number.isFinite(mm) && mm >= 0 ? mm : null;
}
