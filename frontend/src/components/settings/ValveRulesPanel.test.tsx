import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ValveRulesPanel from './ValveRulesPanel';
import { kongApi } from '../../services/api';
import type { RuleHours, ValveRule, ValveRules } from '../../services/api/valveRules';
import { inUtc, offsetMinutes, timezoneNames } from '../../lib/farmTimezones';

vi.mock('../../hooks/useApi', () => ({
  useFarms: () => ({ isError: false, data: [{ farm_id: 'north', name: 'الشمال' }] }),
}));

const get = vi.spyOn(kongApi, 'get');
const put = vi.spyOn(kongApi, 'put');
const patch = vi.spyOn(kongApi, 'patch');

const at = (start: string | null, end: string | null, days: number[] | null = null): RuleHours => ({ start, end, days });
const rule = (over: Partial<ValveRule> = {}): ValveRule => ({
  rule_id: 'r1', name: 'ريّ الصباح', enabled: true, closes: false, field_name: 'الحقل الغربيّ', device: 'valve-1',
  sensor: 'soil_moisture', operator: '<', threshold: 30, time_basis: 'farm_local',
  schedule: { farm: at('06:00:00', '08:00:00', [0, 5]), utc: at('03:00:00', '05:00:00', [0, 5]) },
  max_daily_runs: 2, cooldown_sec: 3600, version: 'v1', notes: [], conversions: null, ...over,
});
const old = (over: Partial<ValveRule> = {}) => rule({
  time_basis: 'utc',
  schedule: { utc: at('22:00:00', '23:30:00', [0]), farm: at('01:00:00', '02:30:00', [1]) },
  conversions: {
    same_time: { utc: at('22:00:00', '23:30:00', [0]), farm: at('01:00:00', '02:30:00', [1]) },
    same_hours: { utc: at('19:00:00', '20:30:00', [0]), farm: at('22:00:00', '23:30:00', [0]) },
  },
  ...over,
});
const answer = (over: Partial<ValveRules> = {}) => get.mockResolvedValue({ data: {
  farm_id: 'north', can_manage: true, timezone: 'Asia/Aden', timezone_valid: true, utc_offset_minutes: 180,
  clocks_move: false, rules: [rule()], rules_version: 'all1', rules_without_farm: null, history: [], ...over,
} });
const show = (client = new QueryClient()) => {
  render(<QueryClientProvider client={client}><ValveRulesPanel /></QueryClientProvider>);
  return client;
};
const card = async (name = 'ريّ الصباح') => within(await screen.findByRole('group', { name }));
const refuse = (status: number, message_ar: string) => ({ response: { status, data: { detail: { code: 'x', message_ar } } } });
const PATH = '/api/v1/farms/north/valve-rules/r1';

describe('the tab of irrigation and valves (ADR-0068)', () => {
  beforeEach(() => {
    get.mockReset();
    put.mockReset().mockResolvedValue({ data: {} });
    patch.mockReset().mockResolvedValue({ data: {} });
  });

  it('shows the hours of a rule on the farm clock and on UTC', async () => {
    answer();
    show();
    const one = await card();
    expect(one.getByText('بتوقيت المزرعة: من 06:00 إلى 08:00، السبت، الإثنين')).toBeInTheDocument();
    expect(one.getByText('يقابله بتوقيت UTC: من 03:00 إلى 05:00، السبت، الإثنين')).toBeInTheDocument();
    expect(one.getByText(/الحدّ اليوميّ: 2\. المهلة بين فتحتين: 60 دقيقة/)).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith('/api/v1/farms/north/valve-rules');
    expect((await card('توقيت المزرعة')).getByText('Asia/Aden (UTC+03:00)')).toBeInTheDocument();
  });

  it('says that a clock is not known instead of guessing one', async () => {
    answer({ timezone: null, timezone_valid: false, utc_offset_minutes: null, clocks_move: null,
      rules: [rule({ schedule: { farm: at('06:00:00', '08:00:00'), utc: null } })] });
    show();
    const one = await card();
    expect(one.getByText('يقابله بتوقيت UTC: غير معروف')).toBeInTheDocument();
    expect((await card('توقيت المزرعة')).getByText('غير محدد')).toBeInTheDocument();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    expect(one.getAllByText('بتوقيت UTC: غير معروف')).toHaveLength(2);
  });

  it('warns what moves with the zone, then sends the zone that was seen', async () => {
    answer({ rules: [rule(), rule({ rule_id: 'r2', name: 'إغلاق', closes: true }), old({ rule_id: 'r3', name: 'قديمة' })] });
    show();
    const zone = await card('توقيت المزرعة');
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    expect(zone.queryByRole('alert')).toBeNull();
    const save = zone.getByRole('button', { name: 'حفظ التوقيت' });
    expect(save).toBeDisabled();
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Dubai' } });
    const warning = zone.getByRole('alert');
    expect(warning).toHaveTextContent('تفتح أبكر من موعدها الحاليّ بمقدار 1 ساعة: ريّ الصباح.');
    expect(warning).not.toHaveTextContent('قديمة');
    fireEvent.click(save);
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/v1/farms/north/timezone', {
      timezone: 'Asia/Dubai', expected_timezone: 'Asia/Aden', expected_rules: 'all1',
    }));
    await waitFor(() => expect(zone.queryByRole('button', { name: 'حفظ التوقيت' })).toBeNull());
    expect(get).toHaveBeenCalledTimes(2);
  });

  it('sends only what was changed, with the version that was seen', async () => {
    answer();
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    const save = one.getByRole('button', { name: 'حفظ' });
    expect(save).toBeDisabled();
    fireEvent.change(one.getByLabelText(/^بداية الساعات/), { target: { value: '01:30' } });
    expect(one.getByText('بتوقيت UTC: 22:30 من اليوم السابق')).toBeInTheDocument();
    fireEvent.change(one.getByLabelText(/^المهلة/), { target: { value: '1.5' } });
    fireEvent.click(save);
    await waitFor(() => expect(patch).toHaveBeenCalledWith(PATH, {
      expected_version: 'v1', time_window_start: '01:30', time_window_end: '08:00', cooldown_sec: 90,
    }));
    await waitFor(() => expect(one.queryByRole('button', { name: 'حفظ' })).toBeNull());
  });

  it('can open the whole day, choose days and lift the daily limit', async () => {
    answer();
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    fireEvent.click(one.getByLabelText(/اليوم كلّه/));
    fireEvent.click(one.getByLabelText('السبت'));
    fireEvent.click(one.getByLabelText('الأحد'));
    fireEvent.click(one.getByLabelText(/^بلا حدّ/));
    expect(one.queryByLabelText(/^أقصى عدد/)).toBeNull();
    fireEvent.click(one.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(patch).toHaveBeenCalledWith(PATH, {
      expected_version: 'v1', time_window_start: null, time_window_end: null, days_of_week: [0, 6], max_daily_runs: 999,
    }));
  });

  it('does not save without a day, and says why the server refused', async () => {
    answer();
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    for (const day of ['السبت', 'الإثنين']) fireEvent.click(one.getByLabelText(day));
    expect(one.getByRole('button', { name: 'حفظ' })).toBeDisabled();
    fireEvent.click(one.getByLabelText('الجمعة'));
    patch.mockRejectedValueOnce(refuse(422, 'سبب الرفض'));
    fireEvent.click(one.getByRole('button', { name: 'حفظ' }));
    expect(await one.findByText('سبب الرفض')).toBeInTheDocument();
    expect(one.getByLabelText('الجمعة')).toBeChecked();
  });

  it('offers nothing to change on a closing rule', async () => {
    answer({ rules: [rule({ closes: true, notes: [{ code: 'close_carries_limits', message_ar: 'لا يُعمل بها' }] })] });
    show();
    const one = await card();
    expect(one.getByText(/تُغلق في أيّ وقت/)).toBeInTheDocument();
    expect(one.queryByText(/بتوقيت المزرعة:/)).toBeNull();
    expect(one.queryByRole('button')).toBeNull();
    expect(within(one.getByRole('list')).getByText('لا يُعمل بها')).toBeInTheDocument();
  });

  it('converts one old rule after its schedule was shown before and after, and confirmed', async () => {
    answer({ rules: [old(), old({ rule_id: 'r2', name: 'أخرى' })] });
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تحويل/ }));
    expect(within(one.getByRole('group', { name: 'قبل التحويل' })).getByText('بتوقيت المزرعة: من 01:00 إلى 02:30، الثلاثاء')).toBeInTheDocument();
    const moved = within(one.getByRole('group', { name: /تبقى الأرقام/ }));
    expect(moved.getByText('بتوقيت المزرعة: من 22:00 إلى 23:30، الإثنين')).toBeInTheDocument();
    expect(moved.getByText('يقابله بتوقيت UTC: من 19:00 إلى 20:30، الإثنين')).toBeInTheDocument();
    const confirm = one.getByRole('button', { name: 'تأكيد التحويل' });
    const reviewed = one.getByLabelText(/راجعت الجدول/);
    expect(confirm).toBeDisabled();
    expect(reviewed).toBeDisabled();
    fireEvent.click(one.getByRole('radio', { name: /تبقى تفتح/ }));
    expect(confirm).toBeDisabled();
    fireEvent.click(reviewed);
    expect(confirm).toBeEnabled();
    fireEvent.click(one.getByRole('radio', { name: /تبقى الأرقام/ })); // another choice is reviewed again
    expect(confirm).toBeDisabled();
    fireEvent.click(reviewed);
    fireEvent.click(confirm);
    await waitFor(() => expect(patch).toHaveBeenCalledWith(PATH, { expected_version: 'v1', convert: 'same_hours' }));
    expect(patch).toHaveBeenCalledTimes(1);
  });

  it('leaves the hours of an old rule to its conversion', async () => {
    answer({ rules: [old()] });
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    expect(one.queryByLabelText(/^بداية الساعات/)).toBeNull();
    fireEvent.change(one.getByLabelText(/^أقصى عدد/), { target: { value: '1' } });
    fireEvent.click(one.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(patch).toHaveBeenCalledWith(PATH, { expected_version: 'v1', max_daily_runs: 1 }));
  });

  it.each(['edit', 'convert'])('does not save an open form (%s) over a change that came after it', async (form) => {
    answer({ rules: [old()] });
    const client = show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: form === 'edit' ? /^تعديل/ : /^تحويل/ }));
    if (form === 'edit') fireEvent.change(one.getByLabelText(/^أقصى عدد/), { target: { value: '1' } });
    else {
      fireEvent.click(one.getByRole('radio', { name: /تبقى تفتح/ }));
      fireEvent.click(one.getByLabelText(/راجعت الجدول/));
    }
    const save = one.getByRole('button', { name: form === 'edit' ? 'حفظ' : 'تأكيد التحويل' });
    expect(save).toBeEnabled();
    answer({ rules: [old({ version: 'v2' })] });
    await client.invalidateQueries();
    expect(await one.findByRole('alert')).toHaveTextContent('بعد أن فتحت النموذج');
    expect(save).toBeDisabled();
  });

  it.each([
    ['another zone', { timezone: 'Asia/Amman' }],
    ['a rule that was converted meanwhile', { rules_version: 'all2' }],
  ])('does not save a zone over %s', async (_what, over) => {
    answer();
    const client = show();
    const zone = await card('توقيت المزرعة');
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Dubai' } });
    answer(over);
    await client.invalidateQueries();
    expect(await zone.findByText(/تغيّر توقيت المزرعة أو قاعدة تتحرّك معه بعد/)).toBeInTheDocument();
    expect(zone.getByRole('button', { name: 'حفظ التوقيت' })).toBeDisabled();
  });

  it('reloads and says so when the server refuses a zone for a rule that was not seen', async () => {
    answer();
    show();
    const zone = await card('توقيت المزرعة');
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Dubai' } });
    put.mockRejectedValueOnce(refuse(409, 'تغيّرت قواعد'));
    answer({ rules: [rule(), rule({ rule_id: 'r2', name: 'حُوّلت الآن' })], rules_version: 'all2' });
    fireEvent.click(zone.getByRole('button', { name: 'حفظ التوقيت' }));
    expect(await zone.findByText(/تغيّر توقيت المزرعة أو قاعدة تتحرّك معه بعد/)).toBeInTheDocument();
    expect(await card('حُوّلت الآن')).toBeTruthy();
    expect(zone.getByRole('button', { name: 'حفظ التوقيت' })).toBeDisabled();
  });

  it('says why the zone was not saved, and keeps the form', async () => {
    answer();
    show();
    const zone = await card('توقيت المزرعة');
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Dubai' } });
    put.mockRejectedValueOnce(refuse(503, 'طلب آخر يكتب'));
    fireEvent.click(zone.getByRole('button', { name: 'حفظ التوقيت' }));
    expect(await zone.findByText('طلب آخر يكتب')).toBeInTheDocument();
    expect(zone.getByLabelText('المنطقة الزمنيّة')).toHaveValue('Asia/Dubai');
  });

  it('says that hours come later on a clock to the west', async () => {
    answer({ timezone: 'Asia/Dubai', utc_offset_minutes: 240 });
    show();
    const zone = await card('توقيت المزرعة');
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Aden' } });
    expect(zone.getByRole('alert')).toHaveTextContent('تفتح أبعد من موعدها الحاليّ بمقدار 1 ساعة: ريّ الصباح.');
    expect(zone.queryByText(/قد تبدأ الفتح/)).toBeNull();
  });

  it('names the rules that a first zone lets open', async () => {
    answer({ timezone: null, timezone_valid: false, utc_offset_minutes: null, clocks_move: null, rules: [
      rule(), rule({ rule_id: 'r2', name: 'موقوفة', enabled: false }), rule({ rule_id: 'r3', name: 'تغلق', closes: true }), old({ rule_id: 'r4', name: 'قديمة' }),
    ] });
    show();
    const zone = await card('توقيت المزرعة');
    expect(zone.getByText(/لا تفتح قاعدةٌ على توقيت المزرعة صمّامًا قبل تحديده/)).toBeInTheDocument();
    fireEvent.click(zone.getByRole('button', { name: 'تعديل توقيت المزرعة' }));
    fireEvent.change(zone.getByLabelText('المنطقة الزمنيّة'), { target: { value: 'Asia/Aden' } });
    expect(zone.getByText('كانت هذه القواعد لا تفتح لغياب التوقيت، وقد تبدأ الفتح بعد حفظه: ريّ الصباح.')).toBeInTheDocument();
  });

  it('marks a stopped rule, and only that one', async () => {
    answer({ rules: [rule(), rule({ rule_id: 'r2', name: 'موقوفة', enabled: false })] });
    show();
    expect((await card('موقوفة')).getByText('متوقفة')).toBeInTheDocument();
    expect((await card()).queryByText('متوقفة')).toBeNull();
  });

  it('says where clocks move that the equivalent is of today, and that a conversion holds until then', async () => {
    answer({ clocks_move: true, rules: [old()] });
    const client = show();
    expect((await card('توقيت المزرعة')).getByText(/ساعات هذه المنطقة تتغيّر خلال السنة/)).toBeInTheDocument();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تحويل/ }));
    expect(one.getByText(/يبقى الوقت الفعليّ كما كان حتى تتغيّر/)).toBeInTheDocument();
    answer({ rules: [old()] });
    await client.invalidateQueries();
    await waitFor(() => expect(screen.queryByText(/تتغيّر خلال السنة/)).toBeNull());
  });

  it('says of hours past midnight which day they belong to, as they are typed', async () => {
    answer({ rules: [rule({ schedule: { farm: at('22:00:00', '02:00:00'), utc: at('19:00:00', '23:00:00') } })] });
    show();
    const one = await card();
    expect(one.getByText(/من 22:00 إلى 02:00 من اليوم التالي/)).toBeInTheDocument();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    expect(one.getByText(/تعبر منتصف الليل/)).toBeInTheDocument();
    fireEvent.change(one.getByLabelText(/^نهاية الساعات/), { target: { value: '23:00' } });
    expect(one.queryByText(/تعبر منتصف الليل/)).toBeNull();
  });

  it.each(['', ' ', '-', '2e', '1.5', '0', '999', 'x'])('does not take «%s» for no limit', async (typed) => {
    answer();
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    expect(one.queryByRole('status')).toBeNull();
    fireEvent.change(one.getByLabelText(/^أقصى عدد/), { target: { value: typed } });
    expect(one.getByRole('status')).toHaveTextContent('من 1 إلى 998، أو اختر «بلا حدّ»');
    expect(one.getByRole('button', { name: 'حفظ' })).toBeDisabled();
  });

  it('reads the digits of an Arabic keyboard, and says why a cooldown is not one', async () => {
    answer();
    show();
    const one = await card();
    fireEvent.click(one.getByRole('button', { name: /^تعديل/ }));
    fireEvent.change(one.getByLabelText(/^المهلة/), { target: { value: '-' } });
    expect(one.getByRole('status')).toHaveTextContent('اكتب المهلة بالدقائق رقمًا');
    fireEvent.change(one.getByLabelText(/^المهلة/), { target: { value: '٩٠٫٥' } });
    fireEvent.change(one.getByLabelText(/^أقصى عدد/), { target: { value: '۱۲' } });
    fireEvent.click(one.getByRole('button', { name: 'حفظ' }));
    await waitFor(() => expect(patch).toHaveBeenCalledWith(PATH, { expected_version: 'v1', max_daily_runs: 12, cooldown_sec: 5430 }));
  });

  it('shows and offers no change to who may only see', async () => {
    answer({ can_manage: false, rules: [rule(), old({ rule_id: 'r2', name: 'قديمة' })] });
    show();
    await card();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('shows the notes to review, the rules on no farm, and who changed what', async () => {
    answer({
      rules: [rule({ notes: [{ code: 'no_band', message_ar: 'لا مجال بين الحدّين' }] })], rules_without_farm: 2,
      history: [
        { rule_id: 'r1', previous: { cooldown_sec: 0, days_of_week: null }, new: { cooldown_sec: 600, days_of_week: [4] }, changed_by: '7', changed_at: '2026-12-31T08:00:00Z' },
        { rule_id: null, previous: { timezone: null }, new: { timezone: 'Asia/Aden' }, changed_by: '8', changed_at: '2026-12-30T08:00:00Z' },
      ],
    });
    show();
    const one = await card();
    expect(one.getByText('لا مجال بين الحدّين')).toBeInTheDocument();
    expect(one.getByRole('button', { name: /^تعديل/ })).toBeEnabled(); // it warns and stops nothing
    expect(screen.getByText(/قواعد لا تقع على أيّ مزرعة: 2/)).toBeInTheDocument();
    const [first, second] = within(screen.getByRole('list', { name: 'آخر التغييرات' })).getAllByRole('listitem');
    expect(first).toHaveTextContent('ريّ الصباح: الأيّام: من كلّ الأيّام إلى الجمعة؛ المهلة: من 0 دقيقة إلى 10 دقيقة');
    expect(first).toHaveTextContent('الحساب 7');
    expect(second).toHaveTextContent('توقيت المزرعة: من غير محدد إلى Asia/Aden');
  });

  it('hides what it had once access is refused, and not when only the network fails', async () => {
    answer();
    const client = show();
    await card();
    get.mockRejectedValue(new Error('offline'));
    await client.invalidateQueries();
    expect(await screen.findByText(/آخر ما قُرئ/)).toBeInTheDocument();
    await card();
    get.mockRejectedValue(refuse(404, 'لا توجد مزرعة'));
    await client.invalidateQueries();
    expect(await screen.findByText('لا توجد مزرعة')).toBeInTheDocument();
    expect(screen.queryByRole('group', { name: 'ريّ الصباح' })).toBeNull();
  });
});

describe('the clock of a farm in the browser', () => {
  it('knows the offset of a place and the day an hour falls on in UTC', () => {
    expect(offsetMinutes('Asia/Aden')).toBe(180);
    expect(offsetMinutes('Asia/Kathmandu')).toBe(345);
    expect(offsetMinutes('America/New_York', new Date('2026-12-31T04:00:30Z'))).toBe(-300);
    expect(offsetMinutes('Asia/Nowhere')).toBeNull();
    expect(inUtc('02:15', 180)).toEqual({ time: '23:15', day: -1 });
    expect(inUtc('03:00', 180)).toEqual({ time: '00:00', day: 0 });
    expect(inUtc('20:00', -300)).toEqual({ time: '01:00', day: 1 });
  });

  it('lists places only, the near ones first', () => {
    const names = timezoneNames();
    expect(names[0]).toBe('Asia/Aden');
    expect(names.length).toBeGreaterThan(100);
    expect(new Set(names).size).toBe(names.length);
    expect(names.filter((name) => !name.includes('/') || name.startsWith('Etc/'))).toEqual([]);
  });
});
