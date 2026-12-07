// IrrigationPlanPage contract (UI-04): POST /api/v1/irrigation-plan is a generic calculator.
// It computes from the numbers on the form and does not read the field's weather, soil or crop.
// The page used to say field data "will be injected" into the plan engine while the server
// silently dropped field_id. The page now says it is a generic calculator; the server echoes
// field_id with field_context_applied=false.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({
    fieldId: 'fld_1',
    field: { id: 'fld_1', name: 'North block', crop: 'قمح', area: 2 },
    options: [],
  }),
}));
vi.mock('../components/FieldSelector', () => ({
  default: ({ label }: { label?: string }) => <div>{label}</div>,
}));

const mut = vi.hoisted(() => ({
  mutate: vi.fn(),
  isPending: false,
  isError: false,
  data: undefined as unknown,
}));
vi.mock('../hooks/useApi', () => ({ useComputeIrrigationPlan: () => mut }));
vi.mock('../services/api', () => ({ computeIrrigationPlan: vi.fn() }));

import IrrigationPlanPage from './IrrigationPlanPage';

const renderPage = () => render(<MemoryRouter><IrrigationPlanPage /></MemoryRouter>);

describe('IrrigationPlanPage — generic calculator, no field context (UI-04)', () => {
  beforeEach(() => {
    mut.mutate.mockReset();
    mut.data = undefined;
  });

  it('says the plan is a generic calculator that does not use the field context', () => {
    renderPage();
    expect(screen.getByText(/آلة حاسبة عامّة/)).toBeTruthy();
    expect(screen.getByText(/لا تستعمل بيانات الحقل/)).toBeTruthy();
  });

  it('never claims field data is injected into the plan engine', () => {
    const { container } = renderPage();
    const text = container.textContent ?? '';
    expect(text).not.toContain('ستُحقن');
    expect(text).not.toContain('مصدر السياق');
  });

  it('sends only the form numbers; field_id rides along for the server to echo, not to apply', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: /احسب خطّة الريّ/ }));
    const payload = mut.mutate.mock.calls[0][0] as Record<string, unknown>;
    expect(payload.field_id).toBe('fld_1');
    const forecast = payload.forecast as { et0_mm: number; kc: number; rain_mm: number }[];
    expect(forecast).toHaveLength(7);
    expect(forecast[0]).toEqual({ et0_mm: 6, kc: 1, rain_mm: 0 });
  });
});
