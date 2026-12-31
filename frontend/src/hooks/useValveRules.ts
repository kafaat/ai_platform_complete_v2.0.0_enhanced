// قواعد صمامات مزرعة وتوقيتها (ADR-0068). بعد كلّ حفظ أو رفض تُقرأ من الخادم من جديد.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiErrorMessage, asApiError } from '../services/api';
import {
  getValveRules, setFarmTimezone, updateValveRule, type RuleEdit, type ValveRules, type ZoneSeen,
} from '../services/api/valveRules';

const key = (farmId: string) => ['valve-rules', farmId];

/** رُفض الوصول: يحلّ محلّ ما جُلب قبله، فلا يعيده انقطاعٌ بعد الرفض. */
export function useValveRules(farmId: string) {
  return useQuery<ValveRules | { refused: string }>({
    queryKey: key(farmId),
    queryFn: async () => {
      try {
        const tab = await getValveRules(farmId);
        if (tab?.farm_id !== farmId || !Array.isArray(tab.rules)) throw new Error('جواب غير مفهوم من الخادم');
        return tab;
      } catch (error) {
        if (![401, 403, 404].includes(asApiError(error).response?.status ?? 0)) throw error;
        return { refused: apiErrorMessage(error, 'رُفض الوصول إلى قواعد هذه المزرعة') };
      }
    },
    retry: false,
  });
}

export function useSaveTimezone(farmId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ timezone, seen }: { timezone: string; seen: ZoneSeen }) => setFarmTimezone(farmId, timezone, seen),
    onSettled: () => Promise.all([
      client.invalidateQueries({ queryKey: key(farmId) }),
      client.invalidateQueries({ queryKey: ['farms'] }),
    ]),
  });
}

export function useSaveValveRule(farmId: string, ruleId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ version, edit }: { version: string; edit: RuleEdit }) => updateValveRule(farmId, ruleId, version, edit),
    onSettled: () => client.invalidateQueries({ queryKey: key(farmId) }),
  });
}
