import { skipToken, useQuery } from '@tanstack/react-query';
import { getFieldPriorityQueue } from '../services/api/fieldOperating';
import { getAuthScope } from '../lib/authStorage';
import { useAuthSessionQueryIdentity } from './useAuth';

/** The server orders alerts and tasks for a field, independently of visible map layers. */
export function useFieldPriorityQueue(fieldId: string) {
  const identity = useAuthSessionQueryIdentity();
  const scope = identity && JSON.stringify([identity[0], String(identity[1])]);
  const enabled = Boolean(fieldId && scope && scope === getAuthScope());
  const query = useQuery({
    queryKey: ['field-workspace', fieldId, 'priority-queue', identity],
    queryFn: enabled && scope ? async ({ signal }) => {
      const data = await getFieldPriorityQueue(fieldId, { signal, expectedAuthScope: scope });
      if (data.scope !== 'field' || data.field_id !== fieldId || !Array.isArray(data.items)
        || data.items.some(item => item.field_id != null && item.field_id !== fieldId)) {
        throw new Error('Priority response does not match the selected field');
      }
      return data;
    } : skipToken,
    placeholderData: undefined,
    retry: false,
    staleTime: 60_000,
  });
  return { query, enabled };
}
