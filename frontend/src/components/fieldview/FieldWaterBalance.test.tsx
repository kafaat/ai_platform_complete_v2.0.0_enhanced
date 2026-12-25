import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { fireEvent, render as mount, screen, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import FieldWaterBalance, { ledgerDay } from './FieldWaterBalance';
import { kongApi } from '../../services/api';

vi.mock('../../services/api', () => ({ kongApi: { post: vi.fn() } }));

const HOLD = {
  field_id: 'east/1', field_name: 'الشرقي', message_ar: 'الحقل الشرقي: رصيدُ الماء موقوف',
  reasons: [{ code: 'water_not_in_balance', record: 'plan-7', text_ar: 'ماءٌ مسجَّل لا يثبت أنّه محسوب' }],
};
const post = vi.mocked(kongApi.post);
const asked = vi.fn();
beforeEach(() => { post.mockReset(); asked.mockReset(); });
afterEach(() => { vi.useRealTimers(); });

function render(panel: ReactElement) {
  const client = new QueryClient();
  client.invalidateQueries = asked;
  return mount(<QueryClientProvider client={client}>{panel}</QueryClientProvider>);
}

function fill(depletion: string, ended = true) {
  fireEvent.change(screen.getByLabelText('الاستنزاف (مم)'), { target: { value: depletion } });
  if (ended) fireEvent.click(screen.getByRole('checkbox'));
}
const button = () => screen.getByRole('button') as HTMLButtonElement;

it('says why the field is held, in the words of the server', () => {
  render(<FieldWaterBalance fieldId="east/1" hold={HOLD} />);
  expect(screen.getByRole('alert').textContent).toContain(HOLD.message_ar);
  expect(screen.getByRole('alert').textContent).toContain('ماءٌ مسجَّل لا يثبت أنّه محسوب (plan-7)');
});

it('does not speak of a hold the server did not report', () => {
  render(<FieldWaterBalance fieldId="east/1" hold={null} />);
  expect(screen.queryByRole('alert')).toBeNull();
});

it('writes the day and the depletion only, once, then asks the server again', async () => {
  let answer: (value: unknown) => void = () => {};
  post.mockReturnValue(new Promise((resolve) => { answer = resolve; }) as never);
  render(<FieldWaterBalance fieldId="east/1" hold={HOLD} />);
  fireEvent.change(screen.getByLabelText('اليوم'), { target: { value: '2026-12-25' } });
  fill('0');
  const form = button().closest('form') as HTMLFormElement;
  fireEvent.submit(form);
  fireEvent.submit(form);
  expect(post.mock.calls).toEqual([
    ['/api/v1/fields/east%2F1/water-ledger', { ledger_date: '2026-12-25', depletion_mm: 0 }],
  ]);
  expect(asked).not.toHaveBeenCalled();
  answer({ data: { persisted: true } });
  await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
  expect(asked).toHaveBeenCalledWith({ queryKey: ['field-irrigation-recommendation', 'east/1'] });
  expect(await screen.findByText(/حُفِظ استنزاف يوم 2026-12-25/)).toBeTruthy();
  expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false);
  // Whether the field is free is the server's to say: the hold stays until it answers.
  expect(screen.getByRole('alert')).toBeTruthy();
});

it.each([['', true], ['-1', true], ['12', false]])('sends nothing for %s with irrigation ended = %s', (depletion, ended) => {
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  fill(depletion, ended);
  expect(button().disabled).toBe(true);
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(post).not.toHaveBeenCalled();
});

it.each([
  [{ response: { status: 403, data: { detail: 'forbidden' } } }, /لا تملك صلاحية/],
  [{ response: { status: 422, data: { detail: 'مدخل دفتر غير صالح' } } }, /لم يُحفَظ الرصيد. مدخل دفتر غير صالح/],
  [new Error('network'), /لا يُعرَف هل حُفِظ/],
  [{ response: { status: 502, data: '<html>' } }, /لا يُعرَف هل حُفِظ/],
  [{ response: { status: 503, data: { detail: 'تعذّر حفظ قيد الدفتر' } } }, /لم يُحفَظ الرصيد. تعذّر حفظ/],
])('names a refusal and keeps what was typed', async (error, text) => {
  post.mockRejectedValue(error);
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  fill('12.5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(await screen.findByText(text)).toBeTruthy();
  expect(asked).not.toHaveBeenCalled();
  expect((screen.getByLabelText('الاستنزاف (مم)') as HTMLInputElement).value).toBe('12.5');
});

it('can be sent again after a refusal and after a save', async () => {
  post.mockRejectedValueOnce(new Error('network')).mockResolvedValue({ data: {} });
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  fill('12.5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  await screen.findByText(/لا يُعرَف هل حُفِظ/);
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  await screen.findByText(/حُفِظ استنزاف/);
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  await waitFor(() => expect(asked).toHaveBeenCalledTimes(2));
  expect(post).toHaveBeenCalledTimes(3);
  expect(await screen.findByText('احفظ الرصيد')).toBeTruthy();
});

it('repeats what the server says about a figure that does not reach today', async () => {
  post.mockResolvedValue({ data: { note_ar: 'أدخِل استنزاف اليوم' } });
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  fill('12.5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(await screen.findByText(/أدخِل استنزاف اليوم/)).toBeTruthy();
});

it('warns of a figure the soil cannot be short of', () => {
  render(<FieldWaterBalance fieldId="f" hold={HOLD} tawMm={83} />);
  fill('83');
  expect(screen.queryByText(/أكبر من سعة/)).toBeNull();
  fill('900');
  expect(screen.getByText(/أكبر من سعة/)).toBeTruthy();
});

it('takes the day of the farm when it is sent, and no day after tomorrow', async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-12-24T20:30:00Z')); // 23:30 in Aden
  post.mockResolvedValue({ data: {} });
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  const day = screen.getByLabelText('اليوم') as HTMLInputElement;
  expect([day.value, day.max]).toEqual(['2026-12-24', '2026-12-25']);
  vi.setSystemTime(new Date('2026-12-24T21:30:00Z'));
  expect([ledgerDay(), ledgerDay(1)]).toEqual(['2026-12-25', '2026-12-26']);
  fill('5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  expect(post.mock.calls[0]?.[1]).toEqual({ ledger_date: '2026-12-25', depletion_mm: 5 });
  expect(await screen.findByText(/حُفِظ استنزاف يوم 2026-12-25/)).toBeTruthy();
  fill('5');
  expect(button().disabled).toBe(false);
  fireEvent.change(day, { target: { value: '2062-12-25' } });
  expect(button().disabled).toBe(true);
});

it('asks again after a save even while an answer from before it is on its way', async () => {
  post.mockResolvedValue({ data: {} });
  const client = new QueryClient();
  const answers: Array<(held: string) => void> = [];
  const Reader = () => {
    const { data } = useQuery({
      queryKey: ['field-irrigation-recommendation', 'f'],
      queryFn: () => new Promise<string>((resolve) => { answers.push(resolve); }),
    });
    return <output>{data}</output>;
  };
  mount(<QueryClientProvider client={client}><Reader /><FieldWaterBalance fieldId="f" hold={HOLD} /></QueryClientProvider>);
  fill('12.5');
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  await waitFor(() => expect(answers).toHaveLength(2));
  answers[0]?.('held');
  answers[1]?.('free');
  expect(await screen.findByText('free')).toBeTruthy();
});

it('takes tomorrow, as the server asks for after a day it already closed', async () => {
  post.mockResolvedValue({ data: {} });
  render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  fill('5');
  fireEvent.change(screen.getByLabelText('اليوم'), { target: { value: ledgerDay(1) } });
  fireEvent.submit(button().closest('form') as HTMLFormElement);
  await waitFor(() => expect(asked).toHaveBeenCalled());
  expect(post.mock.calls[0]?.[1]).toEqual({ ledger_date: ledgerDay(1), depletion_mm: 5 });
});

it('is open while the field is held and closed otherwise', () => {
  const { container } = render(<FieldWaterBalance fieldId="f" hold={HOLD} />);
  expect(container.querySelector('details')?.open).toBe(true);
  const free = render(<FieldWaterBalance fieldId="f" hold={null} />);
  expect(free.container.querySelector('details')?.open).toBe(false);
});
