import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SeedPlacementForm, { type RecordedDepth } from './SeedPlacementForm';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(() => 'owner') }));
vi.mock('../../services/api/client', () => ({ soilApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: () => 'tenant-a' }));

const LOCAL = '2026-12-20T08:30';
const onRecorded = vi.fn();
const open = (recorded: RecordedDepth[] = []) => render(
  <SeedPlacementForm fieldId="field-a" seasonId="season-a" scope="owner" recorded={recorded} onRecorded={onRecorded} />,
);
const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const button = () => screen.getByRole<HTMLButtonElement>('button');
function fill(changes: Record<string, string> = {}) {
  const v = { depth: '32', dug: '80', sample: ' row 4 ', when: LOCAL, ...changes };
  type(/^عمق البذرة/, v.depth); type(/^العمق الذي حُفر/, v.dug); type(/^رقم العينة/, v.sample); type(/^وقت القياس/, v.when);
}

beforeEach(() => { vi.clearAllMocks(); mocks.scope.mockReturnValue('owner'); });

describe('SeedPlacementForm', () => {
  it('sends the measured depth, the layer that was dug and the instant, and names no observer', async () => {
    mocks.post.mockResolvedValue({ data: { status: 'created', observation_id: 'o', operational_eligible: false } });
    open(); fill();
    fireEvent.click(button());
    expect((await screen.findByRole('status')).textContent).toContain('لم يُتحقق منه');
    expect(mocks.post).toHaveBeenCalledExactlyOnceWith('/v1/soil/observations', {
      tenant_id: 'tenant-a', field_id: 'field-a', property: 'sowing_depth', value: 32, unit: 'mm',
      depth_from_cm: 0, depth_to_cm: 8, observed_at: new Date(LOCAL).toISOString(), source_type: 'field', source_id: 'row 4',
      procedure_id: 'manual-seed-placement.v1', idempotency_key: 'seed-placement:season-a:row 4',
      provenance: { season_id: 'season-a', surface_reference: 'finished_mineral_soil_surface' },
    }, { expectedAuthScope: 'owner' });
    expect(onRecorded).toHaveBeenCalledTimes(1);
    expect(button().disabled).toBe(true);
  });

  it.each([
    ['no depth', { depth: '' }], ['a negative depth', { depth: '-1' }], ['no layer', { dug: '' }],
    ['a seed below the layer that was dug', { depth: '81' }], ['too deep a layer', { dug: '301' }],
    ['no sample', { sample: '  ' }], ['no time', { when: '' }], ['a time that has not come', { when: '2999-01-01T08:00' }],
  ])('does not send %s', (_name, changes) => {
    open(); fill(changes);
    fireEvent.click(button());
    expect(button().disabled).toBe(true);
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it.each([
    [{}, /لن يتكرر القياس/],
    [{ response: { status: 403, data: { detail: 'x' } } }, /لا تملك صلاحية/],
    [{ response: { status: 409, data: { detail: 'placement_sample_already_recorded' } } }, /رقم العينة مسجّل/],
    [{ response: { status: 409, data: { detail: 'soil_observation_supersession_target_invalid_or_already_replaced' } } }, /صُحّح هذا القياس من قبل/],
    [{ response: { status: 422, data: { detail: 'placement_time_too_old' } } }, /راجع التاريخ/],
    [{ response: { status: 409, data: { detail: 'placement_sowing_date_required' } } }, /سجّل تاريخ البذر في بيانات الموسم/],
    [{ response: { status: 409, data: { detail: 'placement_time_before_sowing' } } }, /قبل تاريخ بذر هذا الموسم المسجّل.*تاريخ البذر في بيانات الموسم/],
    [{ response: { status: 409, data: { detail: 'الموسم المذكور' } } }, /لم يعد هذا الموسم نشطًا/],
    [{ response: { status: 422, data: { detail: [{ msg: 'x' }] } } }, /لم يُسجَّل القياس/],
  ])('says why it was not recorded and keeps what was typed', async (error, words) => {
    mocks.post.mockRejectedValue(error);
    open(); fill();
    fireEvent.click(button());
    expect((await screen.findByRole('alert')).textContent).toMatch(words);
    expect(screen.getByLabelText<HTMLInputElement>(/^عمق البذرة/).value).toBe('32');
    expect(onRecorded).not.toHaveBeenCalled();
  });

  it.each([
    ['does not name the row', { status: 'created', operational_eligible: false }],
    ['has another status', { status: 'accepted', observation_id: 'o', operational_eligible: false }],
    ['does not say it moves no machine', { status: 'created', observation_id: 'o' }],
    ['says it may move a machine', { status: 'created', observation_id: 'o', operational_eligible: true }],
  ])('takes no success from an answer that %s', async (_, data) => {
    mocks.post.mockResolvedValue({ data });
    open(); fill();
    fireEvent.click(button());
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(onRecorded).not.toHaveBeenCalled();
  });

  it('corrects a recorded depth only with a reason', async () => {
    mocks.post.mockResolvedValue({ data: { status: 'created', observation_id: 'o2', operational_eligible: false } });
    open([{ observation_id: 'o1', value: 44, source_id: 'row 3' }]); fill();
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'o1' } });
    expect(button().disabled).toBe(true);
    type(/^سبب التصحيح/, 'misread');
    fireEvent.click(button());
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).toMatchObject({ supersedes_observation_id: 'o1', supersession_reason: 'misread' });
  });

  it('sends a seed at the bottom of the hole with the band that holds it', async () => {
    mocks.post.mockResolvedValue({ data: { status: 'created', observation_id: 'o', operational_eligible: false } });
    open(); fill({ depth: '5.7', dug: '5.7' });
    fireEvent.click(button());
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).toMatchObject({ value: 5.7, depth_to_cm: 0.57 });
  });

  it('keeps the band to a tenth of a millimetre and offers no text longer than the service keeps', async () => {
    mocks.post.mockResolvedValue({ data: { status: 'created', observation_id: 'o', operational_eligible: false } });
    open([{ observation_id: 'o1', value: 44, source_id: 'row 3' }]); fill({ dug: '80.04' });
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'o1' } });
    expect(screen.getByLabelText<HTMLInputElement>(/^رقم العينة/).maxLength).toBe(160);
    expect(screen.getByLabelText<HTMLInputElement>(/^سبب التصحيح/).maxLength).toBe(160);
    type(/^سبب التصحيح/, 'misread');
    fireEvent.click(button());
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).toMatchObject({ depth_to_cm: 8 });
  });

  it('does not offer to send a seed below the hole as it will be sent', () => {
    open(); fill({ depth: '80.04', dug: '80.04' }); // the hole is sent as 80.0 mm
    expect(button().disabled).toBe(true);
  });

  it('takes a time a little ahead of this clock, as the service does', () => {
    vi.useFakeTimers({ now: new Date('2026-12-20T08:28:30'), toFake: ['Date'] });
    try {
      open(); fill(); // 90 seconds ahead
      expect(button().disabled).toBe(false);
      type(/^وقت القياس/, '2026-12-20T08:31');
      expect(button().disabled).toBe(true);
    } finally { vi.useRealTimers(); }
  });

  it('says that a sample sent twice was recorded before, not anew', async () => {
    mocks.post.mockResolvedValue({ data: { status: 'duplicate', observation_id: 'o', operational_eligible: false } });
    open(); fill();
    fireEvent.click(button());
    expect((await screen.findByRole('status')).textContent).toMatch(/مسجّل من قبل/);
  });

  it('lets nothing be changed or sent again while the answer is awaited, and shows none of it to another session', async () => {
    let answer!: (value: unknown) => void;
    mocks.post.mockReturnValue(new Promise(done => { answer = done; }));
    open(); fill();
    fireEvent.click(button());
    expect(screen.getByRole<HTMLFieldSetElement>('group').disabled).toBe(true);
    fireEvent.click(button());
    expect(mocks.post).toHaveBeenCalledTimes(1);
    mocks.scope.mockReturnValue('someone else');
    await act(async () => { answer({ data: { status: 'created', observation_id: 'o', operational_eligible: false } }); });
    expect(screen.queryByText(/سُجّل القياس/)).toBeNull();
    expect(onRecorded).not.toHaveBeenCalled();
  });

  it('sends nothing under another session', () => {
    open(); fill();
    mocks.scope.mockReturnValue('someone else');
    fireEvent.click(button());
    expect(mocks.post).not.toHaveBeenCalled();
  });
});
