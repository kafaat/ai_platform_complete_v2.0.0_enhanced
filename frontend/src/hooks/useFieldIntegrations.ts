import { useQuery } from '@tanstack/react-query';
import { kongApi } from '../services/api/client';
import { getAuthScope } from '../lib/authStorage';
import { useAuthSessionQueryIdentity } from './useAuth';

interface FieldIntegrations {
  field_id: string;
  tenant_id: string;
  farm_id: string;
  season_id: string | null;
  device_id: string | null;
  links: Record<'salinity' | 'observations' | 'stress' | 'economics' | 'manual' | 'leases', boolean>;
  memory: { status: string; as_of: string; burden: number | null; observations: number; sources: string[] } | null;
}

export function useFieldIntegrations(field?: string | null, season?: string | null, device?: string | null) {
  const id = useAuthSessionQueryIdentity();
  const scope = id && JSON.stringify([id[0], String(id[1])]);
  const enabled = Boolean(field && id && scope === getAuthScope());
  const query = useQuery({
    queryKey: ['field-integrations', id, field, season, device],
    enabled, retry: false, staleTime: 0, gcTime: 0, refetchOnWindowFocus: true,
    refetchInterval: 60000,
    queryFn: async ({ signal }) => {
      if (!field || !id || getAuthScope() !== scope) throw new Error('session changed');
      const { data } = await kongApi.get<FieldIntegrations>(`/api/v1/fields/${encodeURIComponent(field)}`, {
        params: { view: 'integrations', season_id: season || undefined, device_id: device || undefined },
        signal,
      });
      if (signal.aborted || getAuthScope() !== scope || !data?.farm_id || data.tenant_id !== id[0] ||
          data.field_id !== field || data.season_id !== (season || null) ||
          data.device_id !== (device || null) || !data.links) throw new Error('unexpected integration scope');
      return data;
    },
  });
  return { ...query, data: enabled && !query.isError && !query.isPlaceholderData && !query.isPaused ? query.data : undefined };
}
