// الإعدادات الزراعيّة لمزرعة (ADR-0064) — GET/PUT /api/v1/settings. الخادم يملك القائمة والحدود والسجلّ؛
// الواجهة لا تقترح قيمة ولا تفترضها.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { kongApi } from '../services/api';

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

const key = (farmId: string) => ['agronomic-settings', farmId];

/** null: خادم أقدم لا يعرف هذه القائمة (يتجاهل المعامل ويعيد القائمة العامّة). */
export function useAgronomicSettings(farmId: string) {
  return useQuery<AgronomicSettings | null>({
    queryKey: key(farmId),
    queryFn: () => kongApi
      .get('/api/v1/settings', { params: { farm_id: farmId } })
      .then((r) => (Array.isArray((r.data as AgronomicSettings | null)?.settings) ? (r.data as AgronomicSettings) : null)),
    staleTime: 60_000,
    retry: false,
  });
}

export function useSaveAgronomicSetting(farmId: string) {
  const client = useQueryClient();
  return useMutation<unknown, unknown, SettingToSave>({
    mutationFn: (body) => kongApi.put('/api/v1/settings', { scope: 'farm', farm_id: farmId, ...body }).then((r) => r.data),
    // بعد الرفض أيضًا: قد يكون غيره قد غيّرها.
    onSettled: () => client.invalidateQueries({ queryKey: key(farmId) }),
  });
}
