// raster-service still sends an image it refuses to approve (cloud not accounted for, too few valid
// pixels, a replaced version), for diagnostic display only. Nothing is computed from it here either:
// no change against another date, no latest value, no zones.

type Flagged = { quality_gate_passed?: boolean | null };

export const DIAGNOSTIC_ONLY_AR = 'للعرض التشخيصيّ فقط: جودة الصورة لا تكفي لاعتماد القياس';

/** Only an explicit refusal counts: a source without the flag (vegetation-service) is not refused. */
export function isApproved(image: Flagged | null | undefined): boolean {
  return image?.quality_gate_passed !== false;
}

/** Change of each approved date against the approved date before it. */
export function changesBetweenApproved(
  points: { date: string; value?: number | null; diagnosticOnly?: boolean }[],
): Map<string, number> {
  const changes = new Map<string, number>();
  const approved = points.filter((p) => p.date && !p.diagnosticOnly);
  for (let i = 1; i < approved.length; i++) {
    const { date, value } = approved[i];
    const before = approved[i - 1].value;
    if (typeof value === 'number' && Number.isFinite(value)
      && typeof before === 'number' && Number.isFinite(before)) {
      changes.set(date, value - before);
    }
  }
  return changes;
}

/** The grid as it came, without the zones that were drawn from a refused image. */
export function withoutRefusedZones<
  Z, G extends { zones: Z[]; indicator_product?: Flagged | null },
>(grid: G): G {
  return isApproved(grid.indicator_product) ? grid : { ...grid, zones: [] };
}
