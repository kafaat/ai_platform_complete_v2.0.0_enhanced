import type { TerrainSurface } from '../../services/api';

/** Match the exact diagonal and mask used by terrainTriangles. Never extrapolate. */
export function terrainAnchor(surface: TerrainSurface, installation?: {
  lat: number; lon: number; height_m: number;
} | null) {
  const { grid_wgs84: grid, rows_m: rows } = surface;
  if (surface.vertical_unit !== 'm' || !grid || !installation || !Array.isArray(rows) || !Array.isArray(rows[0])) return null;
  const { lon0, lat0, dlon, dlat } = grid;
  const { lat, lon, height_m } = installation;
  const w = rows[0].length, h = rows.length;
  if (![lon0,lat0,dlon,dlat,lat,lon,height_m,surface.dx_m,surface.dy_m].every(Number.isFinite)
      || dlon <= 0 || dlat <= 0 || height_m <= 0 || surface.dx_m <= 0 || surface.dy_m <= 0
      || w < 2 || h < 2 || w > 48 || h > 48 || rows.some(r => !Array.isArray(r) || r.length !== w)
      || lon0 < -180 || lat0 > 90 || lon0 + (w-1)*dlon > 180 || lat0 - (h-1)*dlat < -90
      || lon < lon0 || lat > lat0 || lon > lon0+(w-1)*dlon || lat < lat0-(h-1)*dlat) return null;
  const x = Math.min(w-1,(lon-lon0)/dlon), y = Math.min(h-1,(lat0-lat)/dlat);
  // An edge or vertex may belong to more than one valid quad.
  for (const i of [Math.floor(x),Math.ceil(x)-1]) {
    for (const j of [Math.floor(y),Math.ceil(y)-1]) {
      if (i < 0 || j < 0 || i >= w-1 || j >= h-1) continue;
      const a=rows[j][i], b=rows[j][i+1], c=rows[j+1][i], d=rows[j+1][i+1];
      if (a == null || b == null || c == null || d == null || ![a,b,c,d].every(Number.isFinite)) continue;
      const u=x-i, v=y-j;
      const ground = u+v <= 1 ? a+(b-a)*u+(c-a)*v : d+(c-d)*(1-u)+(b-d)*(1-v);
      const z=ground+height_m;
      return Number.isFinite(z) ? { x,y,z } : null;
    }
  }
  return null;
}
