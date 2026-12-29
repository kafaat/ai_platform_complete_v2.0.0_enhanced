import { useMemo, useState } from 'react';

import type { PlantingZone } from '../../lib/cropPropagation';
export type { PlantingZone } from '../../lib/cropPropagation';

export const plantingStatus = {
  UNKNOWN: ['بيانات ناقصة', '#94a3b8'],
  CONFLICT: ['تعارض الأدلة', '#fbbf24'],
  EXCLUDED: ['مستبعد', '#fb7185'],
  CONDITIONAL: ['مشروط', '#67e8f9'],
} as const;

type Point = readonly number[];
type Edge = readonly [Point, Point];
const same = (a: Point, b: Point) => a[0] === b[0] && a[1] === b[1];
const side = (a: Point, b: Point, p: Point) =>
  Math.sign((b[0] - a[0]) * (p[1] - a[1]) - (p[0] - a[0]) * (b[1] - a[1]));

function crosses([a, b]: Edge, [c, d]: Edge, includeTouch: boolean) {
  if ([0, 1].some(k => Math.max(a[k], b[k]) < Math.min(c[k], d[k])
    || Math.max(c[k], d[k]) < Math.min(a[k], b[k]))) return false;
  const ab = side(a, b, c) * side(a, b, d);
  const cd = side(c, d, a) * side(c, d, b);
  return includeTouch ? ab <= 0 && cd <= 0 : ab < 0 && cd < 0;
}

function readRing(zone: PlantingZone) {
  if (!zone || typeof zone.zone_id !== 'string' || !zone.zone_id.trim()
    || typeof zone.reason_ar !== 'string' || typeof zone.status !== 'string'
    || !Object.prototype.hasOwnProperty.call(plantingStatus, zone.status) || !Array.isArray(zone.polygon)
    || zone.polygon.length < 3 || zone.polygon.length > 129
    || zone.polygon.some(p => !Array.isArray(p) || p.length !== 2 || !p.every(Number.isFinite))) return null;
  const points = zone.polygon.slice();
  if (same(points[0], points[points.length - 1])) points.pop();
  if (points.length < 3 || points.length > 128) return null;
  const edges: Edge[] = points.map((a, i) => [a, points[(i + 1) % points.length]]);
  for (const [i, edge] of edges.entries()) {
    const [a, b] = edge;
    if (same(a, b)) return null;
    const c = edges[(i + 1) % edges.length][1];
    if (side(a, b, c) === 0 && (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) < 0) return null;
    for (let j = i + 2; j < edges.length; j++) {
      if (i === 0 && j === edges.length - 1) continue;
      if (crosses(edge, edges[j], true)) return null;
    }
  }
  return { zone, points, edges };
}

type Ring = NonNullable<ReturnType<typeof readRing>>;

// A proper crossing implies overlapping interiors. Otherwise the horizontal
// order of edges is fixed between successive vertex heights. Sampling those
// bands also catches containment and coincident polygons, but permits shared fences.
function overlap(a: Ring, b: Ring) {
  if ([0, 1].some(k => {
    const xs = a.points.map(p => p[k]);
    const ys = b.points.map(p => p[k]);
    return Math.max(...xs) <= Math.min(...ys) || Math.max(...ys) <= Math.min(...xs);
  })) return false;
  if (a.edges.some(e => b.edges.some(f => crosses(e, f, false)))) return true;
  const ys = [...new Set([...a.points, ...b.points].map(p => p[1]))].sort((x, y) => x - y);
  function cuts(ring: Ring, y: number) {
    return ring.edges.filter(([p, q]) => (p[1] < y) !== (q[1] < y))
      .map(([p, q]) => {
        const [lo, hi] = p[1] < q[1] ? [p, q] : [q, p];
        return lo[0] + (hi[0] - lo[0]) * ((y - lo[1]) / (hi[1] - lo[1]));
      }).sort((x, z) => x - z);
  }
  for (let i = 1; i < ys.length; i++) {
    const y = (ys[i - 1] + ys[i]) / 2;
    const left = cuts(a, y);
    const right = cuts(b, y);
    for (let j = 0; j < left.length; j += 2) {
      for (let k = 0; k < right.length; k += 2) {
        if (left[j] < right[k + 1] && right[k] < left[j + 1]) return true;
      }
    }
  }
  return false;
}

function mapGeometry(zones: readonly PlantingZone[]) {
  if (!Array.isArray(zones) || !zones.length || zones.length > 32) return null;
  const rings: Ring[] = [];
  for (const zone of zones) {
    const ring = readRing(zone);
    if (!ring || rings.some(r => r.zone.zone_id === zone.zone_id || overlap(r, ring))) return null;
    rings.push(ring);
  }
  const xs = rings.flatMap(r => r.points.map(p => p[0]));
  const ys = rings.flatMap(r => r.points.map(p => p[1]));
  const x = Math.min(...xs);
  const y = Math.max(...ys);
  const width = Math.max(...xs) - x;
  const height = y - Math.min(...ys);
  if (!Number.isFinite(width * height) || width * height <= 0) return null;
  const pad = Math.max(width, height) * 0.04;
  return { rings, x, y, viewBox: `${-pad} ${-pad} ${width + 2 * pad} ${height + 2 * pad}` };
}

/** Display only. The server supplies statuses and reasons. Nothing is extrapolated to gaps. */
export default function PlantingZoneMap({ zones }: { zones: readonly PlantingZone[] }) {
  const map = useMemo(() => mapGeometry(zones), [zones]);
  const [selectedId, select] = useState<string>();
  if (!map) return <p role="status">تعذّر رسم المناطق. تحقّق من الحدود وعدم تداخلها.</p>;
  const selected = zones.find(z => z.zone_id === selectedId) ?? zones[0];

  return (
    <section dir="rtl" aria-label="ملاءمة المحصول حسب المنطقة" className="rounded-xl bg-slate-950 p-3 text-xs text-slate-100">
      <h4 className="font-bold">مناطق الحقل</h4>
      <p className="text-slate-300">اختر منطقة لعرض سبب التقييم. لا تتوفر نتيجة خارج المناطق المرسومة.</p>
      <svg viewBox={map.viewBox} className="h-52 w-full" aria-hidden="true">
        {map.rings.map(({ zone, points }) => (
          <polygon
            key={zone.zone_id}
            points={points.map(([x, y]) => `${x - map.x},${map.y - y}`).join(' ')}
            fill={plantingStatus[zone.status][1]}
            fillOpacity={zone === selected ? 0.8 : 0.35}
            stroke={zone === selected ? '#fff' : plantingStatus[zone.status][1]}
            vectorEffect="non-scaling-stroke"
            strokeWidth={zone === selected ? 3 : 1}
            onClick={() => select(zone.zone_id)}
            className="cursor-pointer"
          >
            <title>{zone.zone_id} · {plantingStatus[zone.status][0]}</title>
          </polygon>
        ))}
      </svg>
      <div className="flex flex-wrap gap-2">
        {zones.map(zone => (
          <button key={zone.zone_id} type="button" onClick={() => select(zone.zone_id)}
            aria-pressed={zone === selected}
            className="rounded-lg border px-3 py-2 aria-pressed:bg-slate-700 focus-visible:outline"
            style={{ color: plantingStatus[zone.status][1] }}>
            <bdi>{zone.zone_id}</bdi> · {plantingStatus[zone.status][0]}
          </button>
        ))}
      </div>
      <p role="status" className="mt-2">
        <bdi>{selected.zone_id}</bdi> · {plantingStatus[selected.status][0]} — {selected.reason_ar || 'لم يُحدّد السبب.'}
      </p>
    </section>
  );
}
