// الإعدادات الزراعيّة (ADR-0064) — GET/PUT /api/v1/settings. الخادم يملك القائمة والحدود والسجلّ؛
// الواجهة لا تقترح قيمة ولا تفترضها.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { kongApi } from '../services/api';

export interface AgronomicSetting {
  scope: string;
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
}

export interface SettingChange {
  scope: string;
  key: string;
  changed_by: string | null;
  changed_at: string;
  previous: { value?: number; decided_by?: string } | null;
  new: { value?: number; decided_by?: string } | null;
}

export interface AgronomicSettings {
  settings: AgronomicSetting[];
  history_kept: boolean;
  history: SettingChange[];
}

export interface SettingToSave {
  scope: string;
  key: string;
  /** {} يعيده «غير محدد». */
  value: { value: number; decided_by: string } | Record<string, never>;
}

const KEY = ['agronomic-settings'];

/** null: خادم أقدم لا يعرف هذه القائمة (يتجاهل المعامل ويعيد القائمة العامّة). */
export function useAgronomicSettings() {
  return useQuery<AgronomicSettings | null>({
    queryKey: KEY,
    queryFn: () => kongApi
      .get('/api/v1/settings', { params: { agronomic: true } })
      .then((r) => (Array.isArray((r.data as AgronomicSettings | null)?.settings) ? (r.data as AgronomicSettings) : null)),
    staleTime: 60_000,
    retry: false,
  });
}

export function useSaveAgronomicSetting() {
  const client = useQueryClient();
  return useMutation<unknown, unknown, SettingToSave>({
    mutationFn: (body) => kongApi.put('/api/v1/settings', body).then((r) => r.data),
    onSuccess: () => client.invalidateQueries({ queryKey: KEY }),
  });
}
