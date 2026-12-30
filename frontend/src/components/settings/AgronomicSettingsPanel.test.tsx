import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AgronomicSettingsPanel from './AgronomicSettingsPanel';
import { kongApi } from '../../services/api';

const farms = vi.hoisted(() => ({ isError: false, data: undefined as undefined | { farm_id: string; name: string }[] }));
vi.mock('../../hooks/useApi', () => ({ useFarms: () => farms }));

const PROBE = 'الفرق المقبول بين مجسّي رطوبة في عمق واحد';
const AGE = 'أقصى عمر للنصيحة قبل التنفيذ: الريّ';
const setting = (over = {}) => ({
  key: 'soil_moisture_accepted_difference', label_ar: PROBE, unit_ar: 'نقطة مئويّة',
  minimum: 0.1, maximum: 10, used_by_ar: 'لقطة التربة', value: null, problem: null, decided_by: null, version: 0, ...over,
});
const age = (over = {}) => setting({
  key: 'advice_max_age_hours.irrigation', label_ar: AGE, unit_ar: 'ساعة', minimum: 1, maximum: 24, ...over,
});

const get = vi.spyOn(kongApi, 'get');
const put = vi.spyOn(kongApi, 'put');
const answer = (body: unknown) => get.mockResolvedValue({ data: body });
const farm = (settings: unknown[], history: unknown[] = [], over = {}) =>
  answer({ farm_id: 'north', can_manage: true, settings, history, ...over });
const sent = (value: unknown, version = 0) => ({
  scope: 'farm', farm_id: 'north', key: 'soil_moisture_accepted_difference', expected_version: version, value,
});
const show = (client = new QueryClient()) => render(
  <QueryClientProvider client={client}><AgronomicSettingsPanel /></QueryClientProvider>,
);
const group = (name: string) => screen.findByRole('group', { name });

describe('agronomic settings (ADR-0064)', () => {
  beforeEach(() => {
    farms.isError = false;
    farms.data = [{ farm_id: 'north', name: 'الشمال' }];
    get.mockReset(); put.mockReset().mockResolvedValue({ data: {} });
  });

  it('stores a farm integration toggle with the reviewed version and named decision maker', async () => {
    const key = 'links.stress';
    farm([setting({ key, label_ar: 'عرض الإجهاد', minimum: 0, maximum: 1, version: 2 })]);
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'تعديل عرض الإجهاد' }));
    fireEvent.change(screen.getByLabelText(/حالة الربط/), { target: { value: '1' } });
    fireEvent.change(screen.getByLabelText(/^من قرّرها/), { target: { value: 'مالك المزرعة' } });
    fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', {
      scope: 'farm', farm_id: 'north', expected_version: 2, key, value: { value: 1, decided_by: 'مالك المزرعة' },
    }));
  });

  it.each([1, 0])('C05 saves a named claim policy for this farm and version %s', async choice => {
    const key = 'advice.claim_earliest';
    farm([setting({ key, label_ar: 'صلاحية الاستلام', minimum: 0, maximum: 1, version: 7 })]);
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'تعديل صلاحية الاستلام' }));
    fireEvent.change(screen.getByLabelText(/سياسة الاستلام/), { target: { value: String(choice) } });
    fireEvent.change(screen.getByLabelText(/^من قرّرها/), { target: { value: 'مالك المزرعة' } });
    fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', {
      ...sent({ value: choice, decided_by: 'مالك المزرعة' }, 7), key,
    }));
  });

  it('says unset for what nobody set, and shows who decided the rest', async () => {
    farm([setting(), age({ value: 12, decided_by: 'Dr A.' })]);
    show();
    expect(within(await group(PROBE)).getByText('غير محدد')).toBeInTheDocument();
    const other = within(await group(AGE));
    expect(other.getByText('12 ساعة')).toBeInTheDocument();
    expect(other.getByText('قرّرها: Dr A.')).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/v1/settings', { params: { farm_id: 'north' } });
  });

  it('sends a number in range with who decided it, and nothing else', async () => {
    farm([setting({ version: 4 })]);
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
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', sent({ value: 2.5, decided_by: 'Dr A., report 12' }, 4)));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2)); // read again from the server
    expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
  });

  it('unsets a value, and keeps the form open with the reason when refused', async () => {
    farm([setting({ value: 3, decided_by: 'Dr A.' })]);
    put.mockRejectedValueOnce({ response: { status: 422, data: { detail: { code: 'x', message_ar: 'سبب الرفض' } } } });
    show();
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.click(screen.getByRole('button', { name: /غير محدد/ }));
    expect(await screen.findByText('سبب الرفض')).toBeInTheDocument();
    expect(put).toHaveBeenCalledWith('/api/v1/settings', sent({}));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2)); // somebody else may have changed it
  });

  it('shows a broken stored value as broken, not as unset', async () => {
    farm([setting({ problem: 'setting_stored_value_invalid' })]);
    show();
    const row = within(await group(PROBE));
    expect(row.getByText('قيمة مخزّنة غير صالحة')).toBeInTheDocument();
    expect(row.queryByText('غير محدد')).toBeNull();
    fireEvent.click(row.getByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.click(row.getByRole('button', { name: /غير محدد/ })); // the way out of it
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', sent({})));
  });

  it('does not save over a change that came after the form was opened', async () => {
    farm([setting({ value: 2, version: 1 })]);
    const client = new QueryClient();
    show(client);
    const row = within(await group(PROBE));
    const open = () => fireEvent.click(row.getByRole('button', { name: /تعديل/ }));
    const source = () => fireEvent.change(row.getByLabelText('من قرّرها ومستنده'), { target: { value: 'Dr A.' } });
    open();
    source();
    expect(row.getByRole('button', { name: 'حفظ' })).toBeEnabled();
    farm([setting({ value: 5, version: 2 })]);
    await client.invalidateQueries();
    expect(await row.findByRole('alert')).toHaveTextContent('تغيّرت القيمة بعد أن فتحت النموذج');
    expect(row.getByRole('button', { name: 'حفظ' })).toBeDisabled();
    expect(row.getByRole('button', { name: /إعادته/ })).toBeDisabled();
    fireEvent.click(row.getByRole('button', { name: 'إغلاق' }));
    open();
    expect(row.getByLabelText(/^القيمة/)).toHaveValue(5);
    source();
    fireEvent.click(row.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/settings', sent({ value: 5, decided_by: 'Dr A.' }, 2)));
    expect(put).toHaveBeenCalledTimes(1);
  });

  it('hides what it had once access is refused, and not when only the network fails', async () => {
    farm([setting({ value: 2, version: 1 })]);
    const client = new QueryClient();
    show(client);
    await group(PROBE);
    get.mockRejectedValue({ message: 'network down' });
    await act(async () => {
      await client.invalidateQueries();
      await new Promise((drawn) => { setTimeout(drawn, 20); });
    });
    expect(client.getQueryCache().getAll()[0].state.status).toBe('error');
    expect(screen.getByRole('group', { name: PROBE })).toBeInTheDocument();
    get.mockRejectedValue({ response: { status: 404, data: { detail: 'المزرعة غير موجودة' } } });
    await act(async () => { await client.invalidateQueries(); });
    expect(await screen.findByRole('alert')).toHaveTextContent('المزرعة غير موجودة');
    expect(screen.queryByRole('group', { name: PROBE })).toBeNull();
  });

  const READ = { settings: [setting({ value: 2, version: 1 })], history: [{ key: 'soil_moisture_accepted_difference', changed_by: 'u-secret', changed_at: '2026-12-28T10:00:00Z', previous: {}, new: { value: 2 } }] };
  const refusedWith = (status: number) => ({ response: { status, data: { detail: 'المزرعة غير موجودة' } } });
  const again = (client: QueryClient) => act(async () => {
    await client.invalidateQueries();
    await new Promise((drawn) => { setTimeout(drawn, 20); });
  });
  const nothingShown = () => {
    expect(screen.queryByRole('group', { name: PROBE })).toBeNull();
    expect(screen.queryByText(/u-secret/)).toBeNull();
    expect(screen.queryByRole('button', { name: /تعديل|حفظ/ })).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('المزرعة غير موجودة');
  };

  it.each([401, 403, 404])('keeps a refusal (%i) until an allowed read, whatever fails after it', async (status) => {
    farm(READ.settings, READ.history);
    const client = new QueryClient();
    const tab = show(client);
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    expect(screen.getByText(/u-secret/)).toBeInTheDocument();
    get.mockRejectedValue(refusedWith(status));
    await again(client);
    nothingShown();
    for (const after of [{ response: { status: 503, data: {} } }, { message: 'network down' }]) {
      get.mockRejectedValue(after);
      await again(client);
      nothingShown();
    }
    // The tab is left and opened again on the same farm, and the server still fails.
    tab.unmount();
    show(client);
    await again(client);
    nothingShown();
    // What comes back is what the new answer allows: the new value, to be read only.
    farm([setting({ value: 4, version: 2 })], [], { can_manage: false });
    await again(client);
    const row = within(screen.getByRole('group', { name: PROBE }));
    expect(row.getByText('4 نقطة مئويّة')).toBeInTheDocument();
    expect(screen.queryByText('2 نقطة مئويّة')).toBeNull();
    expect(screen.queryByText(/u-secret/)).toBeNull();
    expect(screen.queryByRole('button', { name: /تعديل|حفظ/ })).toBeNull();
  });

  it('hides all of it when a save is refused and the read after it fails', async () => {
    farm(READ.settings, READ.history);
    show();
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    put.mockRejectedValue(refusedWith(404));
    get.mockRejectedValue({ response: { status: 503, data: {} } });
    fireEvent.click(screen.getByRole('button', { name: /إعادته/ }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    await act(() => new Promise((drawn) => { setTimeout(drawn, 20); }));
    nothingShown();
  });

  it.each([401, 403, 404])('closes the draft even when the next GET restores edit access immediately after %i', async (status) => {
    farm(READ.settings, READ.history);
    const client = new QueryClient();
    show(client);
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.change(screen.getByLabelText(/^من قرّرها/), { target: { value: 'draft' } });
    get.mockRejectedValueOnce(refusedWith(status));
    farm([setting({ value: 6, version: 2 })]);
    await act(async () => {
      await client.invalidateQueries();
      await client.invalidateQueries();
    });
    await screen.findByText('6 نقطة مئويّة');
    expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
    expect(screen.queryAllByRole('alert')).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: `تعديل ${PROBE}` }));
    expect(screen.getByLabelText(/^القيمة/)).toHaveValue(6);
    expect(screen.getByLabelText(/^من قرّرها/)).toHaveValue('');
    expect(put).not.toHaveBeenCalled();
  });

  it.each([401, 403, 404])('closes the draft when a denied save (%i) is followed immediately by edit access', async (status) => {
    farm(READ.settings, READ.history);
    const client = new QueryClient();
    show(client);
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.change(screen.getByLabelText(/^القيمة/), { target: { value: '8' } });
    fireEvent.change(screen.getByLabelText(/^من قرّرها/), { target: { value: 'draft' } });
    put.mockRejectedValueOnce(refusedWith(status));
    // The refetch finishes before React draws the intermediate denial.
    farm([setting({ value: 6, version: 2 })]);
    fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
    await screen.findByText('6 نقطة مئويّة');
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('لم يُحفظ التغيير. المزرعة غير موجودة');
    fireEvent.click(screen.getByRole('button', { name: `تعديل ${PROBE}` }));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByLabelText(/^القيمة/)).toHaveValue(6);
    expect(screen.getByLabelText(/^من قرّرها/)).toHaveValue('');
    expect(put).toHaveBeenCalledTimes(1);
  });

  it.each([401, 403, 404])('discards a late read when a save is denied (%i) after leaving the tab', async (status) => {
    farm(READ.settings, READ.history);
    const client = new QueryClient();
    const first = show(client);
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));

    // Both requests start with a grant. The older GET completes after the denied PUT.
    let finish!: () => void;
    get.mockImplementationOnce(() => new Promise((resolve) => {
      finish = () => resolve({ data: { farm_id: 'north', can_manage: true, ...READ } });
    }));
    const pending = client.invalidateQueries();
    let deny!: () => void;
    put.mockImplementationOnce(() => new Promise((_, reject) => {
      deny = () => reject(refusedWith(status));
    }));
    fireEvent.click(screen.getByRole('button', { name: /إعادته/ }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    first.unmount();
    deny();
    await waitFor(() => expect(client.isMutating()).toBe(0));
    finish();
    await pending;

    get.mockRejectedValue({ response: { status: 503 } });
    show(client);
    expect(screen.queryByText(/u-secret/)).toBeNull();
    await waitFor(() => expect(get).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    nothingShown();
    farm([setting({ value: 6, version: 2 })], [], { can_manage: false });
    await again(client);
    expect(screen.getByText('6 نقطة مئويّة')).toBeInTheDocument();
    expect(screen.queryByText(/u-secret/)).toBeNull();
    expect(screen.queryByRole('button', { name: /تعديل|حفظ/ })).toBeNull();
  });

  it('does not restore access from the response of another farm', async () => {
    const client = new QueryClient();
    get.mockRejectedValue(refusedWith(404));
    show(client);
    await screen.findByRole('alert');
    farm(READ.settings, READ.history, { farm_id: 'south' });
    await again(client);
    nothingShown();
  });

  it('says why a save was refused after the values are read again', async () => {
    farm([setting(), age()]);
    show();
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    fireEvent.change(screen.getByLabelText(/^القيمة/), { target: { value: '3' } });
    fireEvent.change(screen.getByLabelText(/^من قرّرها/), { target: { value: 'Dr A.' } });
    put.mockRejectedValue(refusedWith(403));
    fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => {
      expect(get).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
      expect(screen.getByRole('group', { name: PROBE })).toBeInTheDocument();
    });
    expect(screen.getByRole('alert')).toHaveTextContent('لم يُحفظ التغيير. المزرعة غير موجودة');
    fireEvent.click(screen.getByRole('button', { name: `تعديل ${AGE}` }));
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('asks again at once when a refused farm is opened anew', async () => {
    get.mockRejectedValue(refusedWith(404));
    const client = new QueryClient();
    const first = show(client);
    await screen.findByRole('alert');
    first.unmount();
    farm(READ.settings);
    show(client);
    expect(await group(PROBE)).toBeInTheDocument();
  });

  it('closes an open form when the right to manage is gone', async () => {
    farm([setting({ value: 2, version: 1 })]);
    const client = new QueryClient();
    show(client);
    fireEvent.click(await screen.findByRole('button', { name: `تعديل ${PROBE}` }));
    expect(screen.getByRole('button', { name: 'حفظ' })).toBeInTheDocument();
    farm([setting({ value: 2, version: 1 })], [], { can_manage: false });
    await act(async () => { await client.invalidateQueries(); });
    await waitFor(() => expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull());
    expect(screen.getByRole('group', { name: PROBE })).toBeInTheDocument();
    farm([setting({ value: 3, version: 2 })]);
    await again(client);
    expect(screen.getByRole('button', { name: `تعديل ${PROBE}` })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'حفظ' })).toBeNull();
  });

  it('lists what changed, from what, and by which account', async () => {
    const change = { key: 'soil_moisture_accepted_difference', changed_at: '2026-12-28T10:00:00+00:00' };
    farm([setting({ value: 3 })], [
      { ...change, changed_by: 'u-2', previous: { value: 2 }, new: { value: 3 } },
      { ...change, changed_by: null, previous: {}, new: { value: 2 } },
      { ...change, changed_by: 'u-1', previous: { problem: 'setting_stored_value_invalid' }, new: {} },
    ]);
    show();
    const [last, first, repaired] = within(await screen.findByRole('list', { name: 'آخر التغييرات' })).getAllByRole('listitem');
    expect(last).toHaveTextContent(`${PROBE}: من 2 إلى 3`);
    expect(last).toHaveTextContent('u-2');
    expect(first).toHaveTextContent('من غير محدد إلى 2');
    expect(first).toHaveTextContent('غير مسجّل');
    expect(repaired).toHaveTextContent('من قيمة غير صالحة إلى غير محدد');
  });

  it('offers no edit to who may not manage the settings of this farm', async () => {
    farm([setting()], [], { can_manage: false });
    show();
    await group(PROBE);
    expect(screen.queryByRole('button', { name: /تعديل/ })).toBeNull();
  });

  it('asks for the farm when there are several, and reads that one alone', async () => {
    farms.data = [{ farm_id: 'north', name: 'الشمال' }, { farm_id: 'south', name: 'الجنوب' }];
    farm([setting()], [], { farm_id: 'south' });
    show();
    expect(get).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole('combobox', { name: 'المزرعة' }), { target: { value: 'south' } });
    await group(PROBE);
    expect(get.mock.calls).toEqual([['/api/v1/settings', { params: { farm_id: 'south' } }]]);
  });

  it('says when there is no farm, or the farms could not be read', () => {
    farms.data = [];
    const { unmount } = show();
    expect(screen.getByText('لا مزارع مسجّلة.')).toBeInTheDocument();
    unmount();
    farms.data = undefined;
    farms.isError = true;
    show();
    expect(screen.getByRole('alert')).toHaveTextContent('تعذّر جلب المزارع');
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
