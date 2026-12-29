import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { UnifiedRecommendations } from './RecommendationPage';

const state = vi.hoisted(() => ({ data: {} as Record<string, unknown> }));
vi.mock('../hooks/useApi', () => ({
  useSeasons: () => ({ data: [] }),
  useFieldRecommendations: () => state,
}));
afterEach(cleanup);

it('keeps independent cards and distinguishes missing inputs from failed engines', () => {
  const list = {
    field_id: 'A', weather_available: false, requires_review: true,
    recommendations: [{category: 'yield', priority: 'high', title_ar: 'نافذة الحصاد', detail_ar: 'راجع الحقل', source: 'farm'}],
  };
  state.data = { ...list, completeness: 'partial', engine_results: [
    { id: 'yield', status: 'ready', missing: [] },
    { id: 'irrigation', status: 'missing_data', missing: ['forecast_rain_mm'] },
    { id: 'disease', status: 'failed', missing: [] },
  ] };
  const view = render(<UnifiedRecommendations fieldId="A" />);
  expect(screen.getByText('نافذة الحصاد')).toBeVisible();
  expect(screen.getByText('يحتاج مراجعة بشريّة')).toBeVisible();
  expect(screen.getByText(/المطر المتوقع/)).toBeVisible();
  expect(screen.getByText(/تعذّر الحساب/)).toBeVisible();
  state.data = { ...list, weather_available: true, completeness: 'complete',
    engine_results: [{id: 'irrigation', status: 'ready', missing: []}] };
  view.rerender(<UnifiedRecommendations fieldId="A" />);
  expect(screen.queryByText(/المطر المتوقع/)).toBeNull();
  expect(screen.getByText('نافذة الحصاد')).toBeVisible();
  // A cached payload for a different selection must never be shown.
  view.rerender(<UnifiedRecommendations fieldId="B" />);
  expect(screen.queryByText('نافذة الحصاد')).toBeNull();
});

it('retains legacy payloads and avoids claims about unavailable engines', () => {
  state.data = { field_id: 'A', weather_available: false, recommendations: [
    {category: 'fertilizer', priority: 'low', title_ar: 'تسميد', detail_ar: 'راجع الحقل', source: 'field'},
  ] };
  render(<UnifiedRecommendations fieldId="A" />);
  expect(screen.getByText('تسميد')).toBeVisible();
  expect(screen.getByText(/بعض بيانات الطقس/)).toBeVisible();
});
