import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AgronomicSettingsPanel from './AgronomicSettingsPanel';
import { kongApi } from '../../services/api';

const PROBE = 'الفرق المقبول بين مجسّي رطوبة في عمق واحد';
const AGE = 'أقصى عمر للنصيحة قبل التنفيذ: الريّ';
const setting = (over = {}) => ({
  scope: 'farm', key: 'soil_moisture_accepted_difference', label_ar: PROBE, unit_ar: 'نقطة مئويّة',
  minimum: 0.1, maximum: 10, used_by_ar: 'لقطة التربة', value: null, problem: null, decided_by: null, ...over,
});
const age = (over = {}) => setting({
  scope: 'irrigation', key: 'advice_max_age_hours.irrigation', label_ar: AGE, unit_ar: 'ساعة', minimum: 1, maximum: 24, ...over,
});

const get = vi.spyOn(kongApi, 'get');
const put = vi.spyOn(kongApi, 'put');
const answer = (body: unknown) => get.mockResolvedValue({ data: body });
const show = (canEdit = true) => render(
  <QueryClientProvider client={new QueryClient()}><AgronomicSettingsPanel canEdit={canEdit} /></QueryClientProvider>,
);
const group = (name: string) => screen.findByRole('group', { name });

describe('agronomic settings (ADR-0064)', () => {
  beforeEach(() => { get.mockReset(); put.mockReset().mockResolvedValue({ data: {} }); });

  it('says unset for what nobody set, and shows who decided the rest', async () => {
    answer({ history_kept: true, settings: [setting(), age({ value: 12, decided_by: 'Dr A.' })], history: [] });
    show();
    expect(within(await group(PROBE)).getByText('غير محدد')).toBeInTheDocument();
    const other = within(await group(AGE));
    expect(other.getByText('12 ساعة')).toBeInTheDocument();
    expect(other.getByText('قرّرها: Dr A.')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/v1/settings', { params: { agronomic: true } });
  });

  it('sends a number in range with who decided it, and nothing else', async () => {
    answer({ history_kept: true, settings: [setting()], history: [] });
    show();
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    const save = screen.getByRole('button', { name: 'حفظ' });
    const [number, who] = [screen.getByLabelText(/^القيمة/), screen.getByLabelText(/^من قرّرها/)];
    expect(number).toHaveValue(null); // no suggestion
    fireEvent.change(who, { target: { value: 'Dr A., report 12' } });
    expect(save).toBeDisabled();
    fireEvent.change(number, { target: { value: '11' } });
    expect(save).toBeDisabled();
    expect(screen.getByRole('alert')).toHaveTextContent('خارج الحدود');
    fireEvent.change(number, { target: { value: '0.05' } });
    expect(save).toBeDisabled();
    fireEvent.change(number, { target: { value: '2.5' } });
    fireEvent.change(who, { target: { value: ' ' } });
    expect(save).toBeDisabled();
    fireEvent.change(who, { target: { value: ' Dr A., report 12 ' } });
    fireEvent.click(save);
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', {
      scope: 'farm', key: 'soil_moisture_accepted_difference', value: { value: 2.5, decided_by: 'Dr A., report 12' },
    }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2)); // read again from the server
    expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
  });

  it('unsets a value, and keeps the form open with the reason when refused', async () => {
    answer({ history_kept: true, settings: [setting({ value: 3, decided_by: 'Dr A.' })], history: [] });
    put.mockRejectedValueOnce({ response: { status: 422, data: { detail: { code: 'x', message_ar: 'سبب الرفض' } } } });
    show();
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.click(screen.getByRole('button', { name: /غير محدد/ }));
    expect(await screen.findByText('سبب الرفض')).toBeInTheDocument();
    expect(put).toHaveBeenCalledWith('/api/v1/settings', { scope: 'farm', key: 'soil_moisture_accepted_difference', value: {} });
  });

  it('shows a broken stored value as broken, not as unset', async () => {
    answer({ history_kept: true, settings: [setting({ problem: 'setting_stored_value_invalid' })], history: [] });
    show();
    const row = within(await group(PROBE));
    expect(row.getByText('قيمة مخزّنة غير صالحة')).toBeInTheDocument();
    expect(row.queryByText('غير محدد')).toBeNull();
    fireEvent.click(row.getByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.click(row.getByRole('button', { name: /غير محدد/ })); // the way out of it
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', { scope: 'farm', key: 'soil_moisture_accepted_difference', value: {} }));
  });

  it('lists what changed, from what, and by which account', async () => {
    const change = { scope: 'farm', key: 'soil_moisture_accepted_difference', changed_at: '2026-12-28T10:00:00+00:00' };
    answer({
      history_kept: true, settings: [setting({ value: 3 })],
      history: [
        { ...change, changed_by: 'u-2', previous: { value: 2 }, new: { value: 3 } },
        { ...change, changed_by: null, previous: null, new: { value: 2 } },
      ],
    });
    show();
    const [last, first] = within(await screen.findByRole('list', { name: 'آخر التغييرات' })).getAllByRole('listitem');
    expect(last).toHaveTextContent(`${PROBE}: من 2 إلى 3`);
    expect(last).toHaveTextContent('u-2');
    expect(first).toHaveTextContent('من غير محدد إلى 2');
    expect(first).toHaveTextContent('غير مسجّل');
  });

  it.each([
    ['who may not manage settings', false, true],
    ['a server that keeps no history', true, false],
  ])('offers no edit to %s', async (_who, canEdit, kept) => {
    answer({ history_kept: kept, settings: [setting()], history: [] });
    show(canEdit);
    await group(PROBE);
    expect(screen.queryByRole('button', { name: /تعديل/ })).toBeNull();
    expect(screen.queryAllByRole('alert')).toHaveLength(kept ? 0 : 1);
  });

  it('does not take the list of an older server for settings', async () => {
    answer([{ scope: 'platform', key: 'x', value: {} }]);
    show();
    expect(await screen.findByText(/لا يدعم القيم الزراعيّة/)).toBeInTheDocument();
  });

  it('says when the settings could not be read', async () => {
    get.mockRejectedValue({ message: 'network down' });
    show();
    expect(await screen.findByRole('alert')).toHaveTextContent('network down');
  });
});
