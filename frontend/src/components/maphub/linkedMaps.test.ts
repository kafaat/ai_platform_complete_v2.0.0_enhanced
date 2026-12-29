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

it('projects a pointer to the other view and clears it on leave, navigation and detach', () => {
  const group = createMapGroup();
  const maps = [1, 2, 3].map(() => {
    const node = document.createElement('div');
    Object.defineProperties(node, { clientWidth: { value: 320 }, clientHeight: { value: 240 } });
    return L.map(node).setView([15, 44], 12);
  });
  const [a, b, separate] = maps;
  const leave = [group(a), group(b), createMapGroup()(separate)];
  const cursor = (m: L.Map) => m.getContainer().querySelector<HTMLElement>('[data-linked-cursor]');
  const point = { latlng: a.getCenter() };
  try {
    a.fire('mousemove', point);
    expect(cursor(a)).toBeNull();
    expect(cursor(separate)).toBeNull();
    expect(cursor(b)?.style.left).toBe('160px');
    expect(cursor(b)?.style.top).toBe('120px');
    expect(cursor(b)?.style.pointerEvents).toBe('none');
    a.fire('mouseout');
    expect(cursor(b)).toBeNull();
    b.fire('mousemove', point);
    expect(cursor(a)).not.toBeNull();
    b.fire('movestart');
    expect(cursor(a)).toBeNull();
    a.fire('mousemove', point);
    leave[0]();
    expect(cursor(b)).toBeNull();
    a.fire('mousemove', point);
    expect(cursor(b)).toBeNull();
  } finally {
    leave.forEach(stop => stop());
    maps.forEach(map => map.remove());
  }
});
