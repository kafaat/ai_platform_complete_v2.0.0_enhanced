import type { DeviceInstallation, TerrainSurface } from '../../services/api';

/** Column, row and height of a surveyed device on the drawn triangles. Never outside them. */
export function terrainAnchor(
  { rows_m: rows, vertical_unit, lonlat }: TerrainSurface, at?: DeviceInstallation | null,
) {
  if (!at || !lonlat || vertical_unit !== 'm') return null;
  const [a, d] = lonlat.east, [b, e] = lonlat.south;
  const lon = at.lon - lonlat.first[0], lat = at.lat - lonlat.first[1];
  const det = a * e - b * d;
  // Rounding must not push a device on an outer line of points off the surface.
  const [x, y] = [(lon * e - b * lat) / det, (a * lat - lon * d) / det]
    .map((v) => Math.abs(v - Math.round(v)) < 1e-6 ? Math.round(v) : v);
  if (![x, y, at.height_m].every(Number.isFinite)) return null;
  // A point on a shared edge belongs to both squares: one of them may be a gap.
  for (const j of [Math.floor(y), Math.ceil(y) - 1]) {
    for (const i of [Math.floor(x), Math.ceil(x) - 1]) {
      const nw = rows[j]?.[i], ne = rows[j]?.[i + 1], sw = rows[j + 1]?.[i], se = rows[j + 1]?.[i + 1];
      if (nw == null || ne == null || sw == null || se == null) continue;
      const u = x - i, v = y - j;
      const ground = u + v <= 1 ? nw + (ne - nw) * u + (sw - nw) * v
        : se + (sw - se) * (1 - u) + (ne - se) * (1 - v);
      return { x, y, z: ground + at.height_m };
    }
  }
  return null;
}

/** Where the shader puts a point, and whether a triangle of the surface stands before it. */
export function projectDevice(vertices: Float32Array, point: readonly number[], yaw: number, pitch: number) {
  const az = yaw * Math.PI / 180, el = pitch * Math.PI / 180;
  const c = Math.cos(az), s = Math.sin(az), sin = Math.sin(el), cos = Math.cos(el);
  const view = (x: number, y: number, z: number) => {
    const north = s * x + c * y;
    return [c * x - s * y, sin * north + cos * z, cos * north - sin * z];
  };
  const [px, py, depth] = view(point[0], point[1], point[2]);
  let hidden = false;
  for (let i = 0; i + 11 < vertices.length && !hidden; i += 12) {
    const [p, q, r] = [i, i + 4, i + 8].map((k) => view(vertices[k], vertices[k + 1], vertices[k + 2]));
    const side = (m: number[], n: number[]) => (m[0] - px) * (n[1] - py) - (m[1] - py) * (n[0] - px);
    const wp = side(q, r), wq = side(r, p), wr = side(p, q), area = wp + wq + wr;
    if (Math.abs(area) < 1e-12 || Math.min(wp / area, wq / area, wr / area) < -1e-6) continue;
    hidden = (wp * p[2] + wq * q[2] + wr * r[2]) / area < depth - 1e-6;
  }
  return { px, py, hidden };
}
