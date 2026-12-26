import { describe, expect, it } from 'vitest';
import { projectDevice, terrainAnchor } from './terrainDevice';
import { terrainTriangles } from './TerrainSurfaceView';

const lonlat = { first: [44, 15], east: [0.001, 0.0001], south: [0.0002, -0.001] } as {
  first: [number, number]; east: [number, number]; south: [number, number] };
const surface = (rows_m: (number | null)[][], over = {}) =>
  ({ rows_m, dx_m: 10, dy_m: 10, vertical_unit: 'm', lonlat, ...over });
// موضعٌ على شبكةٍ مائلة قليلاً، كشبكة نموذجٍ مُسقَط.
const at = (x: number, y: number, height_m = 2) => ({ height_m,
  lon: 44 + x * 0.001 + y * 0.0002, lat: 15 + x * 0.0001 - y * 0.001 });
const near = (a: ReturnType<typeof terrainAnchor>) => a && [a.x, a.y, a.z].map((v) => +v.toFixed(6));

describe('terrainAnchor', () => {
  const rows = [[0, 10, 20], [30, 80, 50], [60, 70, 90]];
  it('stands on the drawn triangle, above the ground by the recorded height', () => {
    expect(near(terrainAnchor(surface(rows), at(0.25, 0.25)))).toEqual([0.25, 0.25, 12]);
    // المثلّث الثاني من المربّع نفسه له مستوى آخر.
    expect(near(terrainAnchor(surface(rows), at(0.75, 0.75)))).toEqual([0.75, 0.75, 52]);
    expect(near(terrainAnchor(surface(rows), at(2, 2)))).toEqual([2, 2, 92]);
    expect(near(terrainAnchor(surface(rows), at(1, 1)))).toEqual([1, 1, 82]);
  });
  it('uses the measured square beside a gap, and never the gap', () => {
    const holed = [[null, 10, 20], [30, 80, 50], [60, 70, 90]];
    expect(terrainAnchor(surface(holed), at(0.5, 0.5))).toBeNull();
    expect(near(terrainAnchor(surface(holed), at(1, 0.5)))).toEqual([1, 0.5, 47]);
    expect(near(terrainAnchor(surface(holed), at(0.5, 1)))).toEqual([0.5, 1, 57]);
    const south = [[0, 10, 20], [30, 80, 50], [null, 70, 90]];
    expect(near(terrainAnchor(surface(south), at(0.5, 1)))).toEqual([0.5, 1, 57]);
  });
  it.each([[-0.01, 1], [2.01, 1], [1, -0.01], [1, 2.01]])('is nowhere outside the points (%s, %s)', (x, y) => {
    expect(terrainAnchor(surface(rows), at(x, y))).toBeNull();
  });
  it('is nowhere without a place, a grid of places or a declared unit of height', () => {
    expect(terrainAnchor(surface(rows), null)).toBeNull();
    expect(terrainAnchor(surface(rows, { lonlat: undefined }), at(1, 1))).toBeNull();
    expect(terrainAnchor(surface(rows, { vertical_unit: null }), at(1, 1))).toBeNull();
  });
});

describe('projectDevice', () => {
  const ridge = surface([0, 0, 40, 0, 0].map((z) => Array(5).fill(z)));
  const drawn = terrainTriangles(ridge, terrainAnchor(ridge, at(2.5, 0.5)))!;
  const view = (yaw: number, pitch: number) => projectDevice(drawn.vertices, drawn.device!, yaw, pitch);
  it('is hidden behind the ridge from the low south only', () => {
    expect(view(0, 10).hidden).toBe(true);
    expect(view(180, 10).hidden).toBe(false);
    expect(view(0, 90).hidden).toBe(false);
  });
  it('stands north of the middle, and turns with the surface', () => {
    const above = view(0, 90);
    expect(above.py).toBeGreaterThan(0);
    expect(view(180, 90).py).toBeCloseTo(-above.py, 6);
    expect(view(90, 90).px).toBeCloseTo(-above.py, 6);
  });
  it('makes room for a device above the highest ground', () => {
    const flat = surface([[0, 0], [0, 0]]);
    const tall = terrainTriangles(flat, terrainAnchor(flat, at(0.5, 0.5, 500)))!;
    expect(Math.max(...tall.device!.map(Math.abs))).toBeLessThanOrEqual(0.5);
  });
});
