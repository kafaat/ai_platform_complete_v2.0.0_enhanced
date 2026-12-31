import { useEffect, useMemo } from 'react';
import { skipToken, useInfiniteQuery, useQueryClient } from '@tanstack/react-query';
import { getFieldPriorityQueue } from '../services/api/fieldOperating';
import { getAuthScope } from '../lib/authStorage';
import { useAuthSessionQueryIdentity } from './useAuth';

type Page = { offset: number; snapshot?: string };
class PrioritiesChanged extends Error {}

/** The server orders alerts and tasks for a field, independently of visible map layers. */
export function useFieldPriorityQueue(fieldId: string) {
  const identity = useAuthSessionQueryIdentity();
  const scope = identity && JSON.stringify([identity[0], String(identity[1])]);
  const enabled = Boolean(fieldId && scope && scope === getAuthScope());
  const client = useQueryClient();
  const queryKey = useMemo(() => ['field-workspace', fieldId, 'priority-queue', identity], [fieldId, identity]);
  const query = useInfiniteQuery({
    queryKey,
    initialPageParam: { offset: 0 } as Page,
    queryFn: enabled && scope ? async ({ signal, pageParam }) => {
      const { offset, snapshot } = pageParam;
      const data = offset
        ? await getFieldPriorityQueue(fieldId, { signal, expectedAuthScope: scope, params: { offset } })
        : await getFieldPriorityQueue(fieldId, { signal, expectedAuthScope: scope });
      if (signal.aborted || scope !== getAuthScope() || data.scope !== 'field' || data.field_id !== fieldId
        || !Array.isArray(data.items) || data.items.some(item => item.field_id != null && item.field_id !== fieldId)
        || (data.next_offset != null && (!data.snapshot || !data.items.length || data.next_offset !== offset + data.items.length))) {
        throw new Error('Priority response does not match the selected field or page');
      }
      if (offset && data.snapshot !== snapshot) throw new PrioritiesChanged();
      return data;
    } : skipToken,
    getNextPageParam: (last): Page | undefined => last.next_offset == null
      ? undefined
      : { offset: last.next_offset, snapshot: last.snapshot },
    select: ({ pages }) => ({ ...pages[0], items: pages.flatMap(page => page.items) }),
    placeholderData: undefined,
    retry: false,
    staleTime: 60_000,
  });

  // A reprioritization can move an item across page boundaries. Never append
  // that page or retry its old offset. Only the first observing panel resets it.
  useEffect(() => {
    if (enabled && query.error instanceof PrioritiesChanged && client.getQueryState(queryKey)?.error === query.error) {
      void client.resetQueries({ queryKey, exact: true });
    }
  }, [client, enabled, query.error, queryKey]);
  return { query, enabled };
}
