import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { bindImageryScene, dateHasPersistedCog, dayServesLayer } from './persistedCog';

// P2-FE-1 — مصدر البلاطات (COG المحفوظ /tiles مقابل CDSE الحيّ /cdse-tiles) يجب أن يُشتقّ
// بنفس القاعدة لكلّ لوحة تعرض (مؤشّر، تاريخ): العرض المفرد ولوحتا المقارنة. كانت
// CompareMap لا تستقبل preferPersistedCog فتسقط دائماً إلى /cdse-tiles حتّى لتاريخ له COG.
const DATES = [
  { date: '2026-05-22', has_cog: true, indices: ['NDVI', 'NDMI', 'NDSI'] },
  { date: '2026-05-07', has_cog: true, indices: ['NDVI'] },
  { date: '2026-04-20', has_cog: false, indices: [] },
];

describe('dateHasPersistedCog — one rule for single and compare views', () => {
  it('true only when the date has a COG that explicitly lists the indicator', () => {
    expect(dateHasPersistedCog('ndvi', '2026-05-07', DATES)).toBe(true);
    expect(dateHasPersistedCog('ndmi', '2026-05-07', DATES)).toBe(false);
    expect(dateHasPersistedCog('ndvi', '2026-04-20', DATES)).toBe(false);
    expect(dateHasPersistedCog('ndvi', '2026-01-01', DATES)).toBe(false);
  });

  it('salinity is persisted under the NDSI name', () => {
    expect(dateHasPersistedCog('salinity', '2026-05-22', DATES)).toBe(true);
    expect(dateHasPersistedCog('salinity', '2026-05-07', DATES)).toBe(false);
  });

  it("'latest' / null means any persisted date for the indicator", () => {
    expect(dateHasPersistedCog('ndmi', 'latest', DATES)).toBe(true);
    expect(dateHasPersistedCog('ndmi', null, DATES)).toBe(true);
    expect(dateHasPersistedCog('ndre', 'latest', DATES)).toBe(false);
  });

  it('no indicator / empty indices never switches to /tiles', () => {
    expect(dateHasPersistedCog(null, '2026-05-22', DATES)).toBe(false);
    expect(dateHasPersistedCog('ndvi', '2026-05-22', [{ date: '2026-05-22', has_cog: true }])).toBe(false);
  });
});

describe('MapHub compare panes carry the persisted-COG source decision', () => {
  const mapHub = readFileSync(join(process.cwd(), 'src/sections/MapHub.tsx'), 'utf8');
  const compareFn = mapHub.slice(mapHub.indexOf('function CompareMap('));

  it('CompareMap accepts preferPersistedCog and forwards it to HubMap', () => {
    const sig = compareFn.slice(0, compareFn.indexOf('{\n  const legend'));
    expect(sig).toContain('preferPersistedCog');
    expect(compareFn).toContain('preferPersistedCog={preferPersistedCog');
  });

  it('every <CompareMap> passes a per-pane preferPersistedCog', () => {
    const uses = mapHub.match(/<CompareMap [^>]*\/>/g) ?? [];
    expect(uses.length).toBe(4);
    for (const u of uses) expect(u).toContain('preferPersistedCog={');
  });

  it('the temporal (dates) right pane derives its source from compareRightDate', () => {
    expect(mapHub).toContain('dateHasPersistedCog(leftLayer, compareRightDate, storedImageryDates)');
  });
});

it('comparison tiles require the requested product to be ready on mixed days', () => {
  const days = [{ date: '2026-05-22', has_cog: true, indices: ['ndvi', 'truecolor'], ready_indices: ['ndvi'] }];
  expect(dateHasPersistedCog('truecolor', 'latest', days)).toBe(false);
  expect(dateHasPersistedCog('ndvi', '2026-05-22', days)).toBe(true);
  expect(dateHasPersistedCog('ndvi', 'latest', [{ ...days[0], ready_indices: [] }])).toBe(false);
});

it.each([
  [null, { has_cog: true, ready_indices: [] }, true], // no layer chosen: nothing to be ready for
  ['ndvi', { ready_indices: ['ndvi'] }, true],
  ['ndvi', { indices: ['ndvi'], ready_indices: [] }, false],
  ['salinity', { ready_indices: ['ndsi'] }, true],
  // An older raster-service names no ready product.
  ['ndvi', {}, true],
  ['ndvi', { indices: ['ndvi', 'ndmi'] }, true],
  ['ndvi', { indices: ['ndmi'] }, false],
  ['truecolor', { indices: ['truecolor'] }, true],
  ['truecolor', { indices: ['ndvi', 'truecolor'] }, false],
  ['truecolor', {}, false],
])('a day is counted for %s by what it says is ready: %o', (layer, day, counted) => {
  expect(dayServesLayer(layer, { date: '2026-05-22', ...day })).toBe(counted);
});

describe('bindImageryScene — a product shows the scene it comes from', () => {
  const date = '2026-05-22';
  const scene = (scene_id: string | null, hour: string | null, cloud_pct: number | null, more: object = {}) =>
    ({ scene_id, acquisition_datetime: hour && `${date}T${hour}:00Z`, cloud_pct, ...more });
  // The day's representative is the one of NDVI; the raw image comes from another scene.
  const mixed = {
    date, has_cog: true, indices: ['ndvi', 'truecolor'], ready_indices: ['ndvi', 'truecolor'],
    ...scene('A', '11:00', 5),
    scene_by_index: { ndvi: scene('A', '11:00', 5), truecolor: scene('B', '08:00', 15) },
    provider_scene: scene('P', '12:00', 1),
  };
  const shown = (d: ReturnType<typeof bindImageryScene>) => [d.scene_id, d.acquisition_datetime?.slice(11, 16) ?? null, d.cloud_pct];
  const NONE = [null, null, null];

  it.each([
    ['ndvi', {}, ['A', '11:00', 5]],
    ['truecolor', {}, ['B', '08:00', 15]],
    [null, {}, ['A', '11:00', 5]], // no layer: the day as it was told
    // Not prepared yet: its own scene first, then the provider's.
    ['truecolor', { ready_indices: ['ndvi'] }, ['B', '08:00', 15]],
    ['ndmi', {}, ['P', '12:00', 1]],
    ['ndmi', { provider_scene: null }, NONE],
    ['ndmi', { provider_scene: scene('P', null, 1, { acquisition_datetime: '2026-05-21T12:00:00Z' }) }, NONE],
    ['constructor', { provider_scene: null }, NONE],
    // An image already made never takes the provider's scene for its own.
    // Without the name of its scene it still has its own hour and cloud.
    ['truecolor', { scene_by_index: { truecolor: scene(null, '08:00', 15) } }, [null, '08:00', 15]],
    ['truecolor', { scene_by_index: { truecolor: scene(null, null, 15, { acquisition_datetime: '2026-05-21T12:00:00Z' }) } }, NONE],
    ['truecolor', { scene_by_index: {} }, NONE],
    ['truecolor', { ready_indices: [], provider_scene: null, scene_by_index: { truecolor: scene(null, '08:00', 15) } }, NONE],
    ['truecolor', { scene_by_index: { truecolor: scene('  ', '08:00', 15) } }, ['  ', '08:00', 15]],
    ['truecolor', { ready_indices: [], scene_by_index: { truecolor: scene(null, '08:00', 15) } }, ['P', '12:00', 1]],
    ['truecolor', { scene_by_index: { truecolor: scene('B', '08:00', 150) } }, ['B', '08:00', null]],
  ])('%s of %o', (layer, more, expected) => {
    expect(shown(bindImageryScene({ ...mixed, ...more }, undefined, layer))).toEqual(expected);
  });

  it.each([
    ['ndvi', { indices: ['ndvi'] }, 'A'],
    ['ndvi', { indices: ['ndvi', 'ndmi'] }, null],
    ['truecolor', { indices: ['ndvi'] }, null],
    ['ndvi', { indices: [] }, 'A'],
    ['truecolor', { indices: [] }, null],
    ['truecolor', { has_cog: false, indices: [] }, 'A'], // a day of the provider alone
  ])('an older raster-service names one scene for the day: %s of %o', (layer, more, expected) => {
    expect(bindImageryScene({ date, has_cog: true, ...scene('A', '11:00', 5), ...more }, undefined, layer).scene_id).toBe(expected);
  });

  it.each([
    // Of the same scene the older answer adds what the newer one lacks, and nothing else.
    [scene('B', null, null), scene('B', '08:00', 15), ['B', '08:00', 15]],
    [scene('B', '09:00', 20), scene('B', '08:00', 15), ['B', '09:00', 20]],
    [scene('C', null, null), scene('B', '08:00', 15), ['C', null, null]],
    [scene(null, null, 9), scene('B', '08:00', 15), ['B', '08:00', 15]],
  ])('the newer answer speaks: %o after %o', (newer, older, expected) => {
    const told = (truecolor: object) => ({ ...mixed, scene_by_index: { truecolor } });
    expect(shown(bindImageryScene(told(newer), told(older), 'truecolor'))).toEqual(expected);
  });

  it('an older answer that still waited lends no provider scene to an image made since', () => {
    const before = { ...mixed, ready_indices: ['ndvi'], scene_by_index: {} };
    const now = { ...mixed, scene_by_index: { truecolor: scene(null, null, null) } };
    expect(shown(bindImageryScene(now, before, 'truecolor'))).toEqual(NONE);
  });

  it('cloud figures are of one answer, not of two', () => {
    const told = (more: object) => ({ ...mixed, scene_by_index: { truecolor: scene('B', '08:00', null, more) } });
    const day = bindImageryScene(told({ aoi_cloud_pct: 40, clear_pct: 60 }), told({ scene_cloud_pct: 3, quality_label: 'high' }), 'truecolor');
    expect([day.aoi_cloud_pct, day.clear_pct, day.scene_cloud_pct, day.quality_label]).toEqual([40, 60, null, null]);
  });
});
