// الإعدادات الزراعيّة لمزرعة (ADR-0064) — GET/PUT /api/v1/settings. الخادم يملك القائمة والحدود والسجلّ؛
// الواجهة لا تقترح قيمة ولا تفترضها.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { asApiError, kongApi } from '../services/api';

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
export interface AccessRefused { refused: unknown }

const key = (farmId: string) => ['agronomic-settings', farmId];

const refusal = (error: unknown): AccessRefused | null =>
  ([401, 403, 404].includes(asApiError(error).response?.status ?? 0) ? { refused: error } : null);

/** null: خادم أقدم لا يعرف هذه القائمة (يتجاهل المعامل ويعيد القائمة العامّة). */
export function useAgronomicSettings(farmId: string) {
  return useQuery<AgronomicSettings | AccessRefused | null>({
    queryKey: key(farmId),
    queryFn: () => kongApi
      .get('/api/v1/settings', { params: { farm_id: farmId } })
      .then(
        (r) => (Array.isArray((r.data as AgronomicSettings | null)?.settings) ? (r.data as AgronomicSettings) : null),
        (error) => { const refused = refusal(error); if (refused) return refused; throw error; },
      ),
    staleTime: (query) => (query.state.data && 'refused' in query.state.data ? 0 : 60_000),
    retry: false,
  });
}

/** onRefused: السبب يبقى عند من يستدعي، فالنموذج يُغلَق مع الرفض. */
export function useSaveAgronomicSetting(farmId: string, onRefused: (error: unknown) => void) {
  const client = useQueryClient();
  return useMutation<unknown, unknown, SettingToSave>({
    mutationFn: (body) => kongApi.put('/api/v1/settings', { scope: 'farm', farm_id: farmId, ...body }).then((r) => r.data),
    onError: (error) => {
      const refused = refusal(error);
      if (!refused) return;
      onRefused(error);
      client.setQueryData(key(farmId), refused);
    },
    // بعد الرفض أيضًا: قد يكون غيره قد غيّرها.
    onSettled: () => client.invalidateQueries({ queryKey: key(farmId) }),
  });
}
