import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render as mount, screen } from '@testing-library/react';
import type { ReactElement } from 'react';
import { expect, it, vi } from 'vitest';
import IrrigationDecisionCard from './IrrigationDecisionCard';

const answer = vi.hoisted(() => ({ failed: false }));
const inside = (card: ReactElement) => <QueryClientProvider client={new QueryClient()}>{card}</QueryClientProvider>;
const render = (card: ReactElement) => mount(inside(card));

vi.mock('../../hooks/useFieldIrrigationRecommendation', async importOriginal => ({
  ...await importOriginal<typeof import('../../hooks/useFieldIrrigationRecommendation')>(),
  useFieldIrrigationRecommendation: () => (answer.failed ? {error: new Error('down')} : {data: {
    status: 'dependency_unavailable', recommendation: null, limitations: ['applied_water_hold — رصيدُ الماء موقوف لهذا الحقل', 'ceiling'],
    inputs: {taw_source: 'modelled_from_lab_texture', taw_mm: 83, stage: 'mid',
      applied_water_hold: {field_id: 'pivot', field_name: null, message_ar: 'رصيدُ الماء موقوف لهذا الحقل', reasons: []}},
    evidence_ids: ['soil-lab-texture:soil_lab_results:test-reference'],
  }}),
}));

it('shows automatic-weather diagnostics and identifies the supplied laboratory reference', () => {
  render(<IrrigationDecisionCard fieldId="pivot" />);
  expect(screen.getByText('تعذّر الحصول على بيانات خدمة لازمة للتوصية')).toBeTruthy();
  expect(screen.getByText('تقدير من قوام عينة المختبر')).toBeTruthy();
  expect(screen.getByText('soil-lab-texture:soil_lab_results:test-reference')).toBeTruthy();
  expect(screen.queryByText(/Dr>TAW/)).toBeNull();
});

it('shows why the balance is held even when there is no recommendation', async () => {
  render(<IrrigationDecisionCard fieldId="pivot" />);
  expect((await screen.findByRole('alert')).textContent).toContain('رصيدُ الماء موقوف لهذا الحقل');
  expect(screen.getAllByText(/رصيدُ الماء موقوف/)).toHaveLength(1);
  expect(screen.getByText('ceiling')).toBeTruthy();
});

it('keeps the balance form when the recommendation fails', async () => {
  answer.failed = true;
  render(<IrrigationDecisionCard fieldId="pivot" />);
  expect(await screen.findByLabelText('الاستنزاف (مم)')).toBeTruthy();
  answer.failed = false;
});

it('warns against the capacity the server declared for the field', async () => {
  render(<IrrigationDecisionCard fieldId="pivot" />);
  fireEvent.change(await screen.findByLabelText('الاستنزاف (مم)'), { target: { value: '84' } });
  expect(screen.getByText(/أكبر من سعة ماء تربة الحقل المعلَنة \(83 مم\)/)).toBeTruthy();
});

it('does not carry a figure typed for one field to another', async () => {
  const { rerender } = render(<IrrigationDecisionCard fieldId="pivot" />);
  fireEvent.change(await screen.findByLabelText('الاستنزاف (مم)'), { target: { value: '12' } });
  rerender(inside(<IrrigationDecisionCard fieldId="north" />));
  expect((await screen.findByLabelText('الاستنزاف (مم)') as HTMLInputElement).value).toBe('');
});
