type RecordValue = Record<string, unknown>;
const record = (value: unknown): RecordValue =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as RecordValue : {};

// Display the owner's recorded criterion, never infer a threshold or re-evaluate a measurement.
export function referenceClauseLimit(value: unknown): string | null {
  const limit = record(value);
  const finite = (n: unknown): n is number => typeof n === 'number' && Number.isFinite(n);
  if (typeof limit.unit !== 'string' || !limit.unit.trim()) return null;
  const unit = limit.unit;
  if (limit.limit_kind === 'min' && finite(limit.lower)) return `≥ ${limit.lower} ${unit}`;
  if (limit.limit_kind === 'max' && finite(limit.upper) && typeof limit.upper_inclusive === 'boolean') {
    return `${limit.upper_inclusive ? '≤' : '<'} ${limit.upper} ${unit}`;
  }
  if (limit.limit_kind === 'range' && finite(limit.lower) && finite(limit.upper) &&
      limit.lower <= limit.upper && typeof limit.upper_inclusive === 'boolean') {
    return `${limit.lower} ≤ x ${limit.upper_inclusive ? '≤' : '<'} ${limit.upper} ${unit}`;
  }
  if (limit.limit_kind !== 'bands' || !Array.isArray(limit.bands) || !limit.bands.length ||
      !Array.isArray(limit.bands_upper_inclusive) || !Array.isArray(limit.pass_labels)) return null;
  const labels = new Set<string>();
  const inclusive = new Set(limit.bands_upper_inclusive);
  const entries: string[] = [];
  let previousUpper: number | null | undefined;
  let previousInclusive = false;
  for (const row of limit.bands) {
    if (!Array.isArray(row) || row.length !== 3) return null;
    const [label, lower, upper] = row;
    if (typeof label !== 'string' || !label.trim() || labels.has(label) || !finite(lower) ||
        !(upper === null || (finite(upper) && upper > lower)) || previousUpper === null ||
        (previousUpper !== undefined && lower < previousUpper) ||
        (upper === null && inclusive.has(label))) return null;
    labels.add(label);
    const lowerOp = lower === previousUpper && previousInclusive ? '<' : '≤';
    const upperOp = inclusive.has(label) ? '≤' : '<';
    entries.push(`${label}: ${lower} ${lowerOp} x${upper === null ? '' : ` ${upperOp} ${upper}`} ${unit}`);
    previousUpper = upper;
    previousInclusive = inclusive.has(label);
  }
  if ([...inclusive, ...limit.pass_labels].some(label => typeof label !== 'string' || !labels.has(label))) return null;
  return `${entries.join(' · ')} | الشرائح المطابقة مرجعيًا: ${limit.pass_labels.join('، ') || 'لا توجد'}`;
}
