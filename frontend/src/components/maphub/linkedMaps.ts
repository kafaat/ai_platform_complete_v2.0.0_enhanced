import { createContext } from 'react';
import type { Map as LeafletMap, LeafletMouseEvent } from 'leaflet';

// A separate group for each rendered comparison. No global last position and no
// layer/date propagation. Leaflet emits moveend synchronously for non-animated setView.
export function createMapGroup() {
  const members = new Set<LeafletMap>();
  const pointers = new Map<LeafletMap, HTMLElement>();
  function clearPointers() {
    pointers.forEach(node => node.remove());
    pointers.clear();
  }
  let syncing = false;
  function follow(source: LeafletMap, peer: LeafletMap) {
    const center = source.getCenter();
    const zoom = source.getZoom();
    if (peer.getZoom() !== zoom || !peer.getCenter().equals(center)) {
      peer.setView(center, zoom, { animate: false });
    }
  }
  return (map: LeafletMap) => {
    const first = members.values().next().value;
    if (first) follow(first, map);
    members.add(map);
    const sync = () => {
      if (syncing) return;
      syncing = true;
      try {
        for (const peer of members) if (peer !== map) follow(map, peer);
      } finally {
        syncing = false;
      }
    };
    const point = ({ latlng }: LeafletMouseEvent) => {
      for (const peer of members) {
        const { x, y } = peer.latLngToContainerPoint(latlng);
        const size = peer.getSize();
        if (peer === map || x < 0 || y < 0 || x >= size.x || y >= size.y) {
          pointers.get(peer)?.remove();
          pointers.delete(peer);
          continue;
        }
        let node = pointers.get(peer);
        if (!node) {
          node = document.createElement('span');
          node.dataset.linkedCursor = '';
          node.setAttribute('aria-hidden', 'true');
          Object.assign(node.style, {
            position: 'absolute', pointerEvents: 'none', zIndex: '650',
            width: '12px', height: '12px', borderRadius: '50%',
            border: '2px solid white', boxShadow: '0 0 0 2px #172f32',
            transform: 'translate(-50%, -50%)',
          });
          peer.getContainer().appendChild(node);
          pointers.set(peer, node);
        }
        node.style.left = x + 'px';
        node.style.top = y + 'px';
      }
    };
    map.on('mousemove', point);
    map.on('mouseout movestart resize', clearPointers);
    map.on('moveend', sync);
    return () => {
      if (!members.delete(map)) return;
      clearPointers();
      map.off('mousemove', point);
      map.off('mouseout movestart resize', clearPointers);
      map.off('moveend', sync);
    };
  };
}

export const LinkedMaps = createContext<ReturnType<typeof createMapGroup> | null>(null);
