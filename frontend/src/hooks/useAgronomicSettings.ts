// الإعدادات الزراعيّة لمزرعة (ADR-0064) — GET/PUT /api/v1/settings. الخادم يملك القائمة والحدود والسجلّ؛
// الواجهة لا تقترح قيمة ولا تفترضها.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { getAuthScope } from '../lib/authStorage';
import { apiErrorMessage, asApiError, kongApi } from '../services/api';

export interface AgronomicSetting {
  key: string;
  label_ar: string;
  unit_ar: string;
  minimum: number;
  maximum: number;
  used_by_ar: string;
  /** null: لم يحدّدها أحد، أو قيمة مخزّنة غير صالحة (انظر problem). */
  value: number | null;
  problem: string | null;
  decided_by: string | null;
  /** عدد تغييراتها؛ يُرسَل مع الحفظ فلا يكتب أحد فوق تغييرٍ لم يره. */
  version: number;
}

export interface SettingChange {
  key: string;
  changed_by: string | null;
  changed_at: string;
  previous: { value?: number; decided_by?: string; problem?: string };
  new: { value?: number; decided_by?: string; problem?: string };
}

export interface AgronomicSettings {
  farm_id: string;
  can_manage: boolean;
  settings: AgronomicSetting[];
  history: SettingChange[];
}

export interface SettingToSave {
  key: string;
  expected_version: number;
  /** {} يعيده «غير محدد». */
  value: { value: number; decided_by: string } | Record<string, never>;
}

/** رُفض الوصول: يحلّ محلّ القيم في الذاكرة، فلا يعيدها إلّا جوابٌ مخوَّل جديد، لا انقطاعٌ بعد الرفض. */
interface AccessRefused { refused: string }

const key = (farmId: string, scope: string | null) => ['agronomic-settings', farmId, scope];

function refusal(error: unknown): AccessRefused | null {
  if (![401, 403, 404].includes(asApiError(error).response?.status ?? 0)) return null;
  // لا نضع طلب الحفظ أو ترويساته مع رسالة الرفض في ذاكرة القراءة.
  const reason = apiErrorMessage(error, '');
  return { refused: typeof reason === 'string' && reason.trim() ? reason : 'رُفض الوصول إلى القيم الزراعيّة' };
}

/** null: خادم أقدم لا يعرف هذه القائمة (يتجاهل المعامل ويعيد القائمة العامّة). */
export function useAgronomicSettings(farmId: string, closeDraft?: () => void) {
  const scope = getAuthScope();
  return useQuery<AgronomicSettings | AccessRefused | null>({
    queryKey: key(farmId, scope),
    queryFn: async ({ signal }) => {
      try {
        if (scope !== getAuthScope()) {
          closeDraft?.();
          throw new Error('تغيّرت جلسة الحساب');
        }
        const { data } = await kongApi.get<AgronomicSettings | null>('/api/v1/settings', {
          params: { farm_id: farmId },
          ...(scope ? { expectedAuthScope: scope, signal } : {}),
        });
        if (scope !== getAuthScope()) throw new Error('تغيّرت جلسة الحساب');
        if (!data || !Array.isArray(data.settings)) {
          closeDraft?.();
          return null;
        }
        if (data.farm_id !== farmId) throw new Error('تعذّر التحقّق من مزرعة القيم الزراعيّة');
        if (data.can_manage !== true) closeDraft?.();
        return data;
      } catch (error) {
        const refused = refusal(error);
        if (!refused) throw error;
        // قد تتبع الرفض قراءة مخوّلة قبل رسمه على الشاشة.
        closeDraft?.();
        return refused;
      }
    },
    staleTime: (query) => (query.state.data && 'refused' in query.state.data ? 0 : 60_000),
    retry: false,
  });
}

export function useSaveAgronomicSetting(farmId: string, onRefused?: (reason: string) => void) {
  const client = useQueryClient();
  const scope = getAuthScope();
  return useMutation<unknown, unknown, SettingToSave>({
    mutationFn: async (body) => {
      if (scope !== getAuthScope()) throw new Error('تغيّرت جلسة الحساب');
      const payload = { scope: 'farm', farm_id: farmId, ...body };
      const result = scope
        ? await kongApi.put('/api/v1/settings', payload, { expectedAuthScope: scope })
        : await kongApi.put('/api/v1/settings', payload);
      return result.data;
    },
    onError: async (error) => {
      const refused = refusal(error);
      if (!refused) return;
      // قد يصل الردّ المسموح قبل أن ترسم React الرفض، فأغلق المسوّدة فورًا.
      onRefused?.(refused.refused);
      // قد يكتمل طلب قراءة قديم بعد إغلاق التبويب، فلا يكفي تحديث الاستعلامات النشطة.
      await client.cancelQueries({ queryKey: key(farmId, scope), exact: true });
      client.setQueryData(key(farmId, scope), refused);
    },
    // بعد الرفض أيضًا: قد يكون غيره قد غيّرها.
    onSettled: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: key(farmId, scope) }),
        client.invalidateQueries({ queryKey: ['field-integrations'] }),
      ]);
    },
  });
}
