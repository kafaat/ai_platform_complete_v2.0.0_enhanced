import { createContext } from 'react';
import type { Map as LeafletMap } from 'leaflet';

// A separate group for each rendered comparison. No global last position and no
// layer/date propagation. Leaflet emits moveend synchronously for non-animated setView.
export function createMapGroup() {
  const members = new Set<LeafletMap>();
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
    map.on('moveend', sync);
    return () => {
      map.off('moveend', sync);
      members.delete(map);
    };
  };
}

export const LinkedMaps = createContext<ReturnType<typeof createMapGroup> | null>(null);
