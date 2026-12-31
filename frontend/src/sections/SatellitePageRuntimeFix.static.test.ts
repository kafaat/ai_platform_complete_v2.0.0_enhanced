import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// نمط قراءة المصدر المعتمَد في المستودع (resolve(__dirname) بدل new URL(import.meta.url)
// الذي يفشل في vitest بـ«URL must be of scheme file»).
const hooks = readFileSync(resolve(__dirname, '../hooks/useApi.ts'), 'utf8');
const apiClient = readFileSync(resolve(__dirname, '../services/api/client.ts'), 'utf8');
const satellitePage = readFileSync(resolve(__dirname, './SatellitePage.tsx'), 'utf8');

describe('Satellite runtime fixes', () => {
  it('تحليل الآن يستخدم imagery refresh القانوني لا vegetation /v1/analyze بمعرّف fld_*', () => {
    const m = hooks.match(/export function useAnalyzeVegetation\(\)[\s\S]*?\n}\n/);
    expect(m?.[0]).toContain('refreshFieldImagery(fieldId');
    expect(m?.[0]).not.toContain("vegetationApi.get('/v1/analyze'");
  });

  it('401 من خدمة ميزة لا يطرد المستخدم إلى تسجيل الدخول؛ الخروج القسري محصور في auth', () => {
    expect(apiClient).toContain('const isAuthEndpoint');
    expect(apiClient).toContain("url.startsWith('/auth/')");
    expect(apiClient).toContain('if (isAuthEndpoint');
  });

  it('خريطة التغيّر تعرض متى كان حدّها من إعداد المزرعة', () => {
    const page = readFileSync(resolve(__dirname, './SatellitePage.tsx'), 'utf8');
    expect(page).toContain('{changeThresholdNote(change.thresholds)}');
    expect(page).toMatch(/change\?\.available\s+&& changeThresholdNote/);
  });
});

describe('SatellitePage unreadable images', () => {
  it('names farm chart gaps only from successful raster responses', () => {
    const analytics = readFileSync(resolve(__dirname, './AnalyticsPage.tsx'), 'utf8');
    expect(analytics).toContain('isError={tsQ.isError}');
    expect(analytics).toContain('<UnreadableImages dates={tsQ.isError ? undefined : tsQ.data?.unreadable_dates} />');
  });

  it('names gaps from successful queries, including vegetation for NDVI alone, and excludes drawn days', () => {
    expect(satellitePage).toMatch(/isError: vegetationTsError } = useVegetationTimeseries/);
    expect(satellitePage).toContain('const rasterTs = rasterTsError ? undefined : cachedRaster;');
    expect(satellitePage).toContain('const tsData = vegetationTsError ? undefined : cachedVegetation;');
    expect(satellitePage).toMatch(
      /const unreadableDates = \[\s*rasterTs\?\.unreadable_dates,\s*gridIndex === 'ndvi' && tsData\?\.unreadable_dates,/,
    );
    expect(satellitePage).toContain('<UnreadableImages dates={unreadableDates} drawn={approvedPoints} />');
  });
});
