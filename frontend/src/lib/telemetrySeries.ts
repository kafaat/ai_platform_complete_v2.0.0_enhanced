import type { TelemetryPoint } from '../services/api';

export function telemetrySeriesKey(p: TelemetryPoint): string {
  return JSON.stringify([
    p.device_id, p.sensor_type, p.unit, p.depth_from_cm, p.depth_to_cm,
    p.channel_id, p.calibration_id, p.recorded_at_declared,
    p.measurement_conflict === true, p.measurement_superseded === true,
  ]);
}

export function telemetryLabel(p: TelemetryPoint, name = p.sensor_type): string {
  return [
    name,
    p.depth_from_cm != null && p.depth_to_cm != null ? `${p.depth_from_cm}–${p.depth_to_cm} سم` : '',
    p.channel_id && `قناة ${p.channel_id}`,
    p.calibration_id && `معايرة معلنة ${p.calibration_id}`,
    p.recorded_at_declared === false && 'وقت الوصول فقط',
    p.measurement_conflict === true && 'قيمة ثانية مختلفة للوقت نفسه',
    p.measurement_superseded === true && 'صُحّحت لاحقًا، فلا تُعتمد',
  ].filter(Boolean).join(' · ');
}

/** Group newest first, what was corrected since last. Delayed arrivals never supersede a newer acquisition. */
export function telemetrySeries(points: readonly TelemetryPoint[]): TelemetryPoint[][] {
  const groups = new Map<string, TelemetryPoint[]>();
  const seen = new Set<string>();
  const ordered = [...points].sort((a, b) =>
    Number(a.measurement_superseded === true) - Number(b.measurement_superseded === true)
    || Date.parse(b.recorded_at) - Date.parse(a.recorded_at));
  for (const point of ordered) {
    const key = telemetrySeriesKey(point);
    if (point.measurement_key) {
      const reading = JSON.stringify([key, point.measurement_key]);
      if (seen.has(reading)) continue;
      seen.add(reading);
    }
    const group = groups.get(key);
    if (group) group.push(point);
    else groups.set(key, [point]);
  }
  return [...groups.values()];
}
