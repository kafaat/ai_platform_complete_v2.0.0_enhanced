import { act, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import type { FarmChecksSnapshot } from '../lib/farmSettings';
import FarmChecks from './FarmChecks';
import FieldWorkspaceRecommendationsPanel from './FieldWorkspaceRecommendationsPanel';

const fetchRecs = vi.hoisted(() => vi.fn());
vi.mock('../services/api', async original => ({ ...await original<Record<string, unknown>>(), fetchFieldRecommendations: fetchRecs }));

const snapshot: FarmChecksSnapshot = {
  status: 'assessed', field_id: 'f', requires_review: true,
  checks: {
    sensor_difference: { version: 3, status: 'within_limit', value: { soil_moisture: 0 },
      threshold: 0, difference: 0, unit: 'نقطة مئوية' },
    irrigation_min_efficiency_pct: { version: 1, status: 'alert', value: { drip: 86, pivot: 72 },
      selector: 'drip', threshold: 86, measured_pct: 80, unit: '٪' },
    ndvi_change: { version: 9, status: 'alert', value: { absolute: 0.1 },
      threshold: 0.1, delta: -0.15, unit: 'فرق NDVI' },
    advice_max_age_hours: { version: 2, status: 'configured', value: { irrigation: 21 }, unit: 'ساعة' },
  },
};

it('shows actual results in the field workspace and drops them when the account changes', async () => {
  function signIn(id: number) {
    useAuthStore.setState({ tenantId: 'tenant', token: 'test-' + id, isAuthenticated: true, isDemoMode: false,
      user: { id, role: 'owner', email: 'user@example.invalid', tenant_id: 'tenant' } });
  }
  signIn(1);
  const recs = { field_id: 'f', weather_available: true, recommendations: [{ category: 'yield', priority: 'low' }] };
  fetchRecs.mockResolvedValueOnce({ ...recs, farm_checks: snapshot })
    .mockResolvedValueOnce({ ...recs, farm_checks: { status: 'restricted', requires_review: true } });
  render(<QueryClientProvider client={new QueryClient()}><FieldWorkspaceRecommendationsPanel fieldId="f" /></QueryClientProvider>);
  const result = await screen.findByLabelText('فحوص المزرعة');
  expect(result.textContent).toContain('تحتاج إلى مراجعة');
  expect(result.textContent).toContain('ضمن الحد · القياس 0 نقطة مئوية · الحد 0');
  expect(result.textContent).toContain('تنبيه · التنقيط · القياس 80 ٪ · الحد الأدنى 86 ٪');
  expect(result.textContent).not.toContain('72');
  expect(result.textContent).toContain('الإصدار 9');
  expect(result.textContent).toContain('القياس -0.15 فرق NDVI · الحد 0.1');
  expect(result.textContent).toContain('إعداد فقط · الري 21 ساعة. تفعيل فحص العمر مستقل.');
  act(() => signIn(2));
  expect(await screen.findByText('عرض الفحوص مقيّد بالصلاحيات.')).toBeTruthy();
  expect(screen.queryByText(/الإصدار 9/)).toBeNull();
});

it('distinguishes unset values, unavailable measurements and an unconfigured method', () => {
  render(<FarmChecks fieldId="f" snapshot={{ ...snapshot, checks: {
    ndvi_change: { status: 'unset', version: 0, value: {}, unit: 'فرق NDVI' },
    sensor_difference: { status: 'unavailable', version: 2, value: { soil_moisture: 4 }, unit: '<img>' },
    irrigation_min_efficiency_pct: { status: 'not_configured_for_method', selector: 'pivot',
      version: 3, value: { drip: 92 }, unit: '٪' },
  } }} />);
  expect(screen.getByText('غير محدد')).toBeTruthy();
  expect(screen.getByText('الفحص غير متاح')).toBeTruthy();
  expect(screen.getByText('الحد غير محدد لطريقة الري المحوري')).toBeTruthy();
  expect(screen.getByText(/القياس غير متاح.*4 <img>/)).toBeTruthy();
  expect(document.querySelector('img')).toBeNull();
});

it('does not render a different field or invent an assessment for legacy responses', () => {
  const view = render(<FarmChecks fieldId="other" snapshot={snapshot} />);
  expect(screen.getByText('فحوص المزرعة غير متاحة.')).toBeTruthy();
  expect(screen.queryByText(/الإصدار 9/)).toBeNull();
  view.rerender(<FarmChecks fieldId="f" />);
  expect(view.container.textContent).toBe('');
});

it('retains the farm alert when the recommendation engine has no cards to show', async () => {
  useAuthStore.setState({ tenantId: 'tenant', token: 'test-3', isAuthenticated: true, isDemoMode: false,
    user: { id: 3, role: 'owner', email: 'user@example.invalid', tenant_id: 'tenant' } });
  fetchRecs.mockResolvedValueOnce({ field_id: 'f', recommendations: [], farm_checks: snapshot });
  render(<QueryClientProvider client={new QueryClient()}><FieldWorkspaceRecommendationsPanel fieldId="f" /></QueryClientProvider>);
  expect(await screen.findByText('لا توصيات متاحة')).toBeTruthy();
  expect(screen.getByLabelText('فحوص المزرعة').textContent).toContain('القياس -0.15 فرق NDVI');
});
