import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import FieldWaterBalance, { ledgerToday } from './FieldWaterBalance';
import { kongApi } from '../../services/api';

vi.mock('../../services/api', () => ({ kongApi: { post: vi.fn() } }));

const HOLD = {
  field_id: 'east/1', field_name: 'الشرقي', message_ar: 'الحقل الشرقي: رصيدُ الماء موقوف',
  reasons: [{ code: 'water_not_in_balance', record: 'plan-7', text_ar: 'ماءٌ مسجَّل لا يثبت أنّه محسوب' }],
};
const post = vi.mocked(kongApi.post);
beforeEach(() => { post.mockReset(); });

function fill(depletion: string, ended = true) {
  fireEvent.change(screen.getByLabelText('الاستنزاف (مم)'), { target: { value: depletion } });
  if (ended) fireEvent.click(screen.getByRole('checkbox'));
}
const button = () => screen.getByRole('button') as HTMLButtonElement;

it('says why the field is held, in the words of the server', () => {
  render(<FieldWaterBalance fieldId="east/1" hold={HOLD} onSaved={vi.fn()} />);
  expect(screen.getByRole('alert').textContent).toContain(HOLD.message_ar);
  expect(screen.getByRole('alert').textContent).toContain('ماءٌ مسجَّل لا يثبت أنّه محسوب (plan-7)');
});

it('does not speak of a hold the server did not report', () => {
  render(<FieldWaterBalance fieldId="east/1" hold={null} onSaved={vi.fn()} />);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('writes the day and the depletion only, once, then asks the server again', async () => {
  const onSaved = vi.fn();
  let answer: (value: unknown) => void = () => {};
  post.mockReturnValue(new Promise((resolve) => { answer = resolve; }) as never);
  render(<FieldWaterBalance fieldId="east/1" hold={HOLD} onSaved={onSaved} />);
  fireEvent.change(screen.getByLabelText('اليوم'), { target: { value: '2026-12-25' } });
  fill('0');
  const form = button().closest('form') as HTMLFormElement;
  fireEvent.submit(form);
  fireEvent.submit(form);
  expect(post.mock.calls).toEqual([
    ['/api/v1/fields/east%2F1/water-ledger', { ledger_date: '2026-12-25', depletion_mm: 0 }],
  ]);
  expect(onSaved).not.toHaveBeenCalled();
  answer({ data: { persisted: true } });
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  // Whether the field is free is the server's to say: the hold stays until it answers.
  expect(screen.getByRole('alert')).toBeTruthy();
});

it.each([['', true], ['-1', true], ['12', false]])('sends nothing for %s with irrigation ended = %s', (depletion, ended) => {
  render(<FieldWaterBalance fieldId="f" hold={HOLD} onSaved={vi.fn()} />);
  fill(depletion, ended);
  expect(button().disabled).toBe(true);
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(post).not.toHaveBeenCalled();
});

it.each([
  [{ response: { status: 403, data: { detail: 'forbidden' } } }, /لا تملك صلاحية/],
  [{ response: { status: 422, data: { detail: 'مدخل دفتر غير صالح' } } }, /لم يُحفَظ الرصيد. مدخل دفتر غير صالح/],
  [new Error('network'), /لا يُعرَف هل حُفِظ/],
])('names a refusal and keeps what was typed', async (error, text) => {
  const onSaved = vi.fn();
  post.mockRejectedValue(error);
  render(<FieldWaterBalance fieldId="f" hold={HOLD} onSaved={onSaved} />);
  fill('12.5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(await screen.findByText(text)).toBeTruthy();
  expect(onSaved).not.toHaveBeenCalled();
  expect((screen.getByLabelText('الاستنزاف (مم)') as HTMLInputElement).value).toBe('12.5');
});

it('offers the ledger day of the farm, not of the browser or of UTC', () => {
  expect(ledgerToday(new Date('2026-12-24T21:30:00Z'))).toBe('2026-12-25');
  expect(ledgerToday(new Date('2026-12-24T20:30:00Z'))).toBe('2026-12-24');
});
