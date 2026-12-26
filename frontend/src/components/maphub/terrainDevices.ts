type Installation = { lat: number; lon: number; height_m: number };

type DeviceRow = {
  device_id: string;
  field_id: string | null;
  name: string;
  type: string;
  online: boolean;
  last_seen_at: string | null;
  installation?: Installation | null;
};

/** Only consume the server's scoped installation projection. Never substitute a field centroid. */
export function validatedInstallation(value: unknown): Installation | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const { lat, lon, height_m } = value as Partial<Installation>;
  if (typeof lat !== 'number' || !Number.isFinite(lat) || Math.abs(lat) > 90 ||
      typeof lon !== 'number' || !Number.isFinite(lon) || Math.abs(lon) > 180 ||
      typeof height_m !== 'number' || !Number.isFinite(height_m) || height_m <= 0) return null;
  return { lat, lon, height_m };
}

/** Input must come from the current authenticated session's successful device query. */
export function resolveTerrainDevices(
  devices: readonly DeviceRow[] | undefined,
  fieldId: string | undefined | null,
) {
  if (!Array.isArray(devices) || !fieldId?.trim()) return [];
  const counts = new Map<string, number>();
  for (const row of devices) {
    if (typeof row?.device_id === 'string') {
      counts.set(row.device_id, (counts.get(row.device_id) ?? 0) + 1);
    }
  }
  return (devices as readonly DeviceRow[])
    .filter(row => row?.field_id === fieldId &&
      typeof row.device_id === 'string' && row.device_id.trim() !== '' &&
      counts.get(row.device_id) === 1 && typeof row.name === 'string' &&
      typeof row.type === 'string' && typeof row.online === 'boolean' &&
      (row.last_seen_at === null || typeof row.last_seen_at === 'string'))
    .map(({ device_id, name, type, online, last_seen_at, installation }) => ({
      device_id, name, type, online, last_seen_at,
      installation: validatedInstallation(installation),
    }));
}
