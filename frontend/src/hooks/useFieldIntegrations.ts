import { useQuery } from '@tanstack/react-query';
import { getFieldIntegrations } from '../services/api/fieldOperating';
import { getAuthScope } from '../lib/authStorage';
import { useAuthSessionQueryIdentity } from './useAuth';

export function useFieldIntegrations(field?: string | null, season?: string | null, device?: string | null) {
  const id = useAuthSessionQueryIdentity();
  const scope = id && JSON.stringify([id[0], String(id[1])]);
  const enabled = Boolean(field && id && scope === getAuthScope());
  const query = useQuery({
    queryKey: ['field-integrations', id, field, season, device],
    enabled, retry: false, staleTime: 0, gcTime: 0, refetchOnWindowFocus: true,
    refetchInterval: 60000,
    queryFn: async ({ signal }) => {
      if (!field || !id?.[0] || !scope || getAuthScope() !== scope) throw new Error('session changed');
      const data = await getFieldIntegrations(field, season, device, {
        signal, expectedAuthScope: scope, tenant: id[0],
      });
      if (getAuthScope() !== scope) throw new Error('session changed');
      return data;
    },
  });
  return { ...query, data: enabled && !query.isError && !query.isPlaceholderData && !query.isPaused ? query.data : undefined };
}
