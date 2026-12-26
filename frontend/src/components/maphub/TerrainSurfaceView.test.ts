import { describe, expect, it } from 'vitest';
import { terrainTriangles } from './TerrainSurfaceView';

const grid = (rows_m: (number | null)[][], dx_m = 10, dy_m = 10) => ({ rows_m, dx_m, dy_m });
const corners = (v: Float32Array) =>
  Array.from({ length: v.length / 4 }, (_, i) => Array.from(v.slice(4 * i, 4 * i + 4)));

describe('terrainTriangles', () => {
  it('puts the first row north, the first column west and uses one scale for all three axes', () => {
    const { vertices, lo, hi } = terrainTriangles(grid([[0, 0], [0, 30]], 40, 30))!;
    expect([lo, hi]).toEqual([0, 30]);
    const all = corners(vertices);
    expect(all).toHaveLength(6);
    const [northWest] = all, southEast = all[5];
    expect(northWest[0]).toBeLessThan(0);
    expect(northWest[1]).toBeGreaterThan(0);
    expect(southEast[2]).toBeGreaterThan(northWest[2]);
    const width = southEast[0] - northWest[0], depth = northWest[1] - southEast[1];
    const rise = southEast[2] - northWest[2];
    expect(width / depth).toBeCloseTo(40 / 30, 4);
    expect(rise / depth).toBeCloseTo(30 / 30, 4);
    expect([northWest[3], southEast[3]]).toEqual([0, 1]);
  });

  it('leaves out every square that touches a gap', () => {
    const rows = [[1, 1, 1, 1], [1, null, 1, 1], [1, 1, 1, 1]];
    expect(terrainTriangles(grid(rows))!.vertices.length / 4).toBe(2 * 6);
  });

  it('draws flat ground, at zero and below the sea', () => {
    expect(terrainTriangles(grid([[0, 0], [0, 0]]))).toMatchObject({ lo: 0, hi: 0 });
    expect(terrainTriangles(grid([[-5, -5], [-5, -4]]))).toMatchObject({ lo: -5, hi: -4 });
  });

  it.each([
    ['one row', grid([[1, 2]])],
    ['one column', grid([[1], [2]])],
    ['uneven rows', grid([[1, 2], [3]])],
    ['only gaps', grid([[null, null], [null, null]])],
    ['no full square', grid([[1, null], [1, 1]])],
    ['not a number', grid([[1, NaN], [1, 1]])],
    ['no step', grid([[1, 2], [3, 4]], 0)],
    ['too many rows', grid(Array.from({ length: 49 }, () => [1, 2]))],
  ])('refuses %s', (_name, surface) => {
    expect(terrainTriangles(surface)).toBeNull();
  });
});
