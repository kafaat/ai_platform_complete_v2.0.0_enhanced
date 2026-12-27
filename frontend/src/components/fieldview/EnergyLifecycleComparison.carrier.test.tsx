// Carrier #1788 (lab receipt 1788-v2, T11): without a known active season the card offers no
// stored-recommendation link and sends nothing; a blank season is not a known season.
import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import EnergyLifecycleComparison from './EnergyLifecycleComparison';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(() => 'tenant-a:user-a'), tenant: vi.fn(() => 'tenant-a') }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: mocks.tenant }));

const link = 'احفظ توصية الحقل واربطها بالبدائل';
const needSeason = 'يلزم موسم نشط معروف لربط توصية الري المحفوظة.';

describe('energy lifecycle stored-recommendation link', () => {
  beforeEach(() => mocks.post.mockReset());
  it('offers the link for a known season', () => {
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
    expect(screen.getByRole('button', { name: link })).toBeTruthy();
    expect(screen.queryByText(needSeason)).toBeNull();
  });
  it.each([null, undefined, '', ' ', '\t  '])('withholds the link and sends nothing for season %j', season => {
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId={season}/>);
    expect(screen.getByText(needSeason)).toBeTruthy();
    expect(screen.queryByRole('button', { name: link })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
    expect(screen.getAllByRole('button').map(button => button.textContent)).toEqual(['تحميل قالب إدخال الأسعار', 'قارن تكاليف الطاقة']);
    expect(mocks.post).not.toHaveBeenCalled();
  });
});

describe('energy lifecycle declared booster field', () => {
  beforeEach(() => mocks.post.mockReset());
  it.each(['pivot-b', null])('does not send a plan for %s from pivot-a', declaredField => {
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" />);
    const scenario = { options: [{ derived_from: { periods: [{
      source_kind: 'reservoir_booster_hourly_plan',
      result: { selected_machines: declaredField ? [{ field_id: declaredField }] : [] },
    }] } }] };
    fireEvent.change(screen.getByLabelText('بنود الكميات والأسعار والافتراضات (JSON)'), {
      target: { value: JSON.stringify(scenario) },
    });
    fireEvent.click(screen.getByRole('button', { name: 'قارن تكاليف الطاقة' }));
    expect(screen.getByRole('alert')).toBeTruthy();
    expect(mocks.post).not.toHaveBeenCalled();
  });
});

describe('persisted blocked aquifer quota remains visible without attaching quantities', () => {
  const digest = 'a'.repeat(64);
  const start = '2026-12-14T00:00:00Z', end = '2026-12-15T00:00:00Z';
  const blocked = () => ({
    tenant_id: 'tenant-a', field_id: 'pivot-a', season_id: 'wheat',
    facts_source: 'server_owned_canonical_truth', persistence_status: 'persisted',
    recommendation_only: true, execution_allowed: false, status: 'blocked',
    schedule_digest: 'd'.repeat(64), horizon_hours: 24,
    source_digests: { aquifer_allocation_digest: digest },
    aquifer_allocation: {
      schema_version: 'aquifer_plan_budget.v1', field_id: 'pivot-a', binding_rule: 'smallest_period_remaining',
      operational_authority: true, digest, remaining_m3: '0E-6', window_start: start, window_end: end,
      periods: [{ schema_version: 'aquifer_allocation_view.v1', field_id: 'pivot-a',
        budget_kind: 'approved', operational_authority: true, budget_id: 'synthetic-lab-1',
        budget_version: 'v1', authority_ref: 'lab-fixture-only', shared_resource_id: 'aquifer-a',
        budget_digest: 'b'.repeat(64), digest: 'c'.repeat(64),
        remaining_m3: '0E-6', window_start: start, window_end: end }],
    },
  });
  async function load(data: unknown) {
    mocks.post.mockReset().mockResolvedValueOnce({ data });
    const view = render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
    fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
    const input = screen.getByLabelText('بنود الكميات والأسعار والافتراضات (JSON)') as HTMLTextAreaElement;
    const before = input.value;
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: link })); });
    expect(input.value).toBe(before);
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('alert')).toBeTruthy();
    return { input, view };
  }
  it('shows an authenticated zero balance and explicit blocked status without replacing the scenario', async () => {
    await load(blocked());
    expect(screen.getByTestId('aquifer-plan-evidence').textContent).toContain('0E-6');
    expect(screen.getByRole('alert').textContent).toContain('توصية الري محجوبة');
  });
  it('retains the independent historical refusal while editing a manual quote and never attaches it', async () => {
    const { input } = await load(blocked());
    const scenario = JSON.parse(input.value);
    scenario.options[0].energy_price_per_kwh = 123;
    fireEvent.change(input, { target: { value: JSON.stringify(scenario) } });
    expect(screen.getByTestId('aquifer-plan-evidence').textContent).toContain('0E-6');
    expect(screen.getByRole('alert').textContent).toContain('توصية الري محجوبة');
    mocks.post.mockRejectedValueOnce(new Error('offline'));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'قارن تكاليف الطاقة' })); });
    const [url, body] = mocks.post.mock.calls[1];
    expect(url).toBe('/api/v1/economics/feasibility');
    expect(body.lifecycle_scenario).toEqual(scenario);
    expect(screen.getByTestId('aquifer-plan-evidence')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });
  it('never displays historical quota evidence under a different field, season or auth scope', async () => {
    const { view } = await load(blocked());
    view.rerender(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-b" activeSeasonId="wheat"/>);
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    view.rerender(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="next"/>);
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    view.rerender(<EnergyLifecycleComparison authScope="tenant-b:user-b" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });
  it.each([['scope', 'tenant-b:user-b'], ['tenant', 'tenant-b']] as const)(
    'hides the quota when the signed-in %s changes under an open card', async (who, now) => {
      const { input } = await load(blocked());
      try {
        mocks[who].mockReturnValue(now); // no property of the card changes, so it is not built again
        fireEvent.change(input, { target: { value: input.value + ' ' } });
        expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
      } finally {
        mocks[who].mockReturnValue(who === 'scope' ? 'tenant-a:user-a' : 'tenant-a');
      }
    });
  it.each([
    { tenant_id: 'tenant-b' }, { field_id: 'pivot-b' }, { season_id: 'old' },
    { persistence_status: 'not_persisted' }, { execution_allowed: true },
    { source_digests: { aquifer_allocation_digest: 'b'.repeat(64) } },
    { status: 'unknown' }, { schedule_digest: 'short' }, { horizon_hours: 12 },
  ])('does not disclose invalid or foreign blocked evidence: %j', async fault => {
    await load({ ...blocked(), ...fault });
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
    // Refused as a record it cannot trust, never shown as this field's own block.
    expect(screen.getByRole('alert').textContent).toContain('تعذر ربط توصية الري المحفوظة');
    expect(screen.getByRole('alert').textContent).not.toContain('توصية الري محجوبة');
  });
  it('does not show another field\'s block when the reply carries no quota at all', async () => {
    const { aquifer_allocation: _quota, source_digests: _digests, ...bare } = blocked();
    await load({ ...bare, field_id: 'pivot-b' });
    expect(screen.getByRole('alert').textContent).toContain('تعذر ربط توصية الري المحفوظة');
  });
  it.each(['verified', 'degraded'])('drops the quota of an attached %s plan once its scenario is edited', async status => {
    mocks.post.mockReset().mockResolvedValueOnce({ data: { ...blocked(), status } });
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
    fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: link })); });
    const input = screen.getByLabelText('بنود الكميات والأسعار والافتراضات (JSON)') as HTMLTextAreaElement;
    expect(input.value).toContain('d'.repeat(64));
    expect(screen.getByTestId('aquifer-plan-evidence')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.change(input, { target: { value: input.value + ' ' } });
    expect(screen.queryByTestId('aquifer-plan-evidence')).toBeNull();
  });
});
