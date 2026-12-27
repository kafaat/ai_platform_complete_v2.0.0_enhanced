/** A west-to-east transect through cell centres, evaluated on the preview only.
 * Each segment is linear, so its minimum clearance is attained at a knot.
 * The optional vertical screen is exactly halfway between the endpoints.
 */
export function terrainSight(
  row: readonly (number | null)[], stepM: number,
  observerM: number, targetM: number, screenM = 0,
) {
  if (!Array.isArray(row) || row.length > 48 ||
      ![stepM, observerM, targetM, screenM].every(Number.isFinite) ||
      stepM <= 0 || observerM <= 0 || targetM <= 0 || screenM < 0) return null;
  const start = row.findIndex(z => z !== null);
  let end = row.length - 1;
  while (end >= 0 && row[end] === null) end--;
  if (start < 0 || end <= start) return null;
  const samples = row.slice(start, end + 1);
  if (!samples.every((z): z is number => typeof z === 'number' && Number.isFinite(z))) return null;
  const n = samples.length - 1;
  const distance = n * stepM;
  const left = samples[0] + observerM, right = samples[n] + targetM;
  const midGround = (samples[Math.floor(n / 2)] + samples[Math.ceil(n / 2)]) / 2;
  const midRay = (left + right) / 2;
  const top = midGround + screenM;
  if (![distance, left, right, midGround, midRay, top].every(Number.isFinite)) return null;
  let gap = midRay - top, at = distance / 2;
  for (let i = 0; i <= n; i++) {
    const clearance = left + (right - left) * (i / n) - samples[i];
    if (!Number.isFinite(clearance)) return null;
    if (clearance < gap) { gap = clearance; at = i * stepM; }
  }
  if (!Number.isFinite(gap)) return null;
  return { samples, distance, left, right, midGround, midRay, top, gap, at,
    state: Math.abs(gap) <= 1e-6 ? 'touch' : gap < 0 ? 'blocked' : 'clear' };
}
