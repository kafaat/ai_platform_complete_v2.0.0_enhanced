// @vitest-environment jsdom
import L from 'leaflet';
import { expect, it } from 'vitest';
import { createMapGroup } from './linkedMaps';

it('synchronizes two Leaflet views in both directions and isolates other pairs and unmounted maps', () => {
  const group = createMapGroup();
  const maps = [1, 2, 3].map(n => L.map(document.createElement('div')).setView([n, 44], 10));
  const [one, two, separate] = maps;
  const leave = [group(one), group(two), createMapGroup()(separate)];
  try {
    expect(two.getCenter()).toEqual(one.getCenter());
    one.setView([15, 44], 12, { animate: false });
    expect(two.getCenter()).toEqual(one.getCenter());
    expect(two.getZoom()).toBe(12);
    two.setView([16, 45], 14, { animate: false });
    expect(one.getCenter()).toEqual(two.getCenter());
    expect(one.getZoom()).toBe(14);
    expect(separate.getZoom()).toBe(10);
    leave[0]();
    two.setZoom(16);
    expect(one.getZoom()).toBe(14);
  } finally {
    leave.forEach(stop => stop());
    maps.forEach(map => map.remove());
  }
});
