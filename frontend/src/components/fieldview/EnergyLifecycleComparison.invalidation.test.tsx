import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import EnergyLifecycleComparison from './EnergyLifecycleComparison';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(() => 'tenant-a:user-a'), tenant: vi.fn(() => 'tenant-a') }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: mocks.tenant }));
function fixture() {
  const options = ['grid', 'diesel', 'solar'].map(source => ({
    source, source_ref: 'quote-' + source, annual_delivered_m3: 50000, annual_energy_kwh: 10000,
    derived_from: null as object | null, annual_maintenance: 20, energy_price_per_kwh: 0.1,
    boq: [{ item: 'pump', unit: 'each', quantity: 1, unit_price: 100, service_life_years: 10 }],
  }));
  const input = { currency: 'YER', horizon_years: 10, discount_rate: 0.05, baseline: 'grid', options };
  const quantity = (value: number) => ({ basis: 'manual', value, derivation_digest: '', limitations: [] as string[] });
  const data = { area_ha: 50, lifecycle_scenario: { ...input, shared_boq_lines: [], options: options.map(o => ({
    source: o.source, assumptions: structuredClone(o),
    boq_lines: [{ basis: 'quoted', ...o.boq[0], amount: 100 }],
    quantity_provenance: { annual_delivered_m3: quantity(50000), annual_energy_kwh: quantity(10000) },
    traceability_digest: 'a'.repeat(64), comparable_water_service: true,
    capex: 100, annual_opex: 20, discounted_cost: 300, incremental_roi_pct: null as number | null,
  })) } };
  return { input, data };
}

const props = {authScope:'tenant-a:user-a',areaHa:50,fieldId:'pivot-a',activeSeasonId:'summer'};
const digest = 'c'.repeat(64);

function setup() {
  const view = render(<EnergyLifecycleComparison {...props}/>);
  const {input, data} = fixture();
  const response = {data:{...data,lifecycle_scenario:{...data.lifecycle_scenario,evaluation_digest:digest}}};
  fireEvent.change(screen.getByRole('textbox'),{target:{value:JSON.stringify(input)}});
  return {view,response};
}

async function displayed() {
  const {view,response}=setup();
  mocks.post.mockResolvedValueOnce(response);
  await act(async()=>{fireEvent.click(screen.getByText('قارن تكاليف الطاقة'));});
  expect(screen.getByText(digest)).toBeTruthy();
  return {view,response};
}

describe('lifecycle evaluation invalidation',()=>{
  beforeEach(()=>{
    mocks.post.mockReset(); mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
  });

  it.each([{areaHa:40},{fieldId:'pivot-b'},{activeSeasonId:'winter'},
    {authScope:'tenant-b:user-b'},{networkPlan:{content_digest:'d'.repeat(64)}}])('drops retained results on context change %j',async change=>{
    const {view}=await displayed();
    view.rerender(<EnergyLifecycleComparison {...props} {...change}/>);
    expect(screen.queryByText(digest)).toBeNull();
    view.rerender(<EnergyLifecycleComparison {...props}/>);
    expect(screen.queryByText(digest)).toBeNull();
  });

  it('does not restore a delayed result after a field switch', async()=>{
    const {view,response}=setup();
    let resolve!: (value:unknown)=>void;
    mocks.post.mockReturnValueOnce(new Promise(done=>{resolve=done;}));
    fireEvent.click(screen.getByText('قارن تكاليف الطاقة'));
    view.rerender(<EnergyLifecycleComparison {...props} fieldId="pivot-b"/>);
    await act(async()=>resolve(response));
    expect(screen.queryByText(digest)).toBeNull();
  });

  it('revalidates the exact digest on returning to the quote',async()=>{
    const {response}=await displayed();
    mocks.post.mockResolvedValueOnce(response);
    await act(async()=>{fireEvent(window,new Event('focus'));});
    expect(mocks.post.mock.calls[1][1].expected_lifecycle_digest).toBe(digest);
    expect(screen.getByText(digest)).toBeTruthy();
  });

  it.each([409,503])('withholds the previous quote after failed revalidation %i',async status=>{
    await displayed();
    mocks.post.mockRejectedValueOnce({response:{status}});
    await act(async()=>{fireEvent(window,new Event('focus'));});
    expect(screen.queryByText(digest)).toBeNull();
    expect(screen.getByRole('alert')).toBeTruthy();
  });

  it('drops evidence offline without sending a request',async()=>{
    await displayed();
    fireEvent(window,new Event('offline'));
    expect(screen.queryByText(digest)).toBeNull();
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it('clears drafts and results when session identity changes',async()=>{
    await displayed();
    mocks.scope.mockReturnValue('tenant-b:user-b');
    fireEvent(window,new Event('storage'));
    expect(screen.queryByText(digest)).toBeNull();
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });
  it('rechecks the pinned evaluation only at the foreground deadline and stops after failure',async()=>{
    vi.useFakeTimers();
    try {
      const {response}=await displayed();
      mocks.post.mockResolvedValueOnce(response);
      await act(async()=>{await vi.advanceTimersByTimeAsync(299_999);});
      expect(mocks.post).toHaveBeenCalledTimes(1);
      await act(async()=>{await vi.advanceTimersByTimeAsync(1);});
      expect(mocks.post).toHaveBeenCalledTimes(2);
      expect(mocks.post.mock.calls[1][1].expected_lifecycle_digest).toBe(digest);
      mocks.post.mockRejectedValueOnce({response:{status:409}});
      await act(async()=>{await vi.advanceTimersByTimeAsync(300_000);});
      expect(screen.queryByText(digest)).toBeNull();
      await act(async()=>{await vi.advanceTimersByTimeAsync(300_000);});
      expect(mocks.post).toHaveBeenCalledTimes(3);
    } finally {vi.useRealTimers();}
  });

  it('defers a pinned quote revalidation until the document becomes visible',async()=>{
    vi.useFakeTimers();
    const visibility=vi.spyOn(document,'visibilityState','get').mockReturnValue('visible');
    try {
      const {response}=await displayed();
      visibility.mockReturnValue('hidden');
      fireEvent(document,new Event('visibilitychange'));
      await act(async()=>{await vi.advanceTimersByTimeAsync(300_000);});
      expect(mocks.post).toHaveBeenCalledTimes(1);
      mocks.post.mockResolvedValueOnce(response);
      visibility.mockReturnValue('visible');
      await act(async()=>{fireEvent(document,new Event('visibilitychange'));});
      expect(mocks.post).toHaveBeenCalledTimes(2);
      expect(mocks.post.mock.calls[1][1].expected_lifecycle_digest).toBe(digest);
      expect(screen.getByText(digest)).toBeTruthy();
    } finally { visibility.mockRestore(); vi.useRealTimers(); }
  });

  it('cancels the deadline when the visible quote is unmounted',async()=>{
    vi.useFakeTimers();
    try {
      const {view}=await displayed();
      view.unmount();
      await act(async()=>{await vi.advanceTimersByTimeAsync(300_000);});
      expect(mocks.post).toHaveBeenCalledTimes(1);
    } finally {vi.useRealTimers();}
  });
});

it('labels and expires an unpinned legacy response without replaying it',async()=>{
  mocks.post.mockReset(); mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
  vi.useFakeTimers();
  try {
    setup();
    mocks.post.mockResolvedValueOnce({data:fixture().data});
    await act(async()=>{fireEvent.click(screen.getByText('قارن تكاليف الطاقة'));});
    expect(screen.getByText(/نتيجة غير مثبتة/)).toBeTruthy();
    await act(async()=>{vi.advanceTimersByTime(300000);});
    expect(screen.queryByText(/نتيجة غير مثبتة/)).toBeNull();
    expect(screen.queryAllByRole('table')).toHaveLength(0);
    expect(mocks.post).toHaveBeenCalledTimes(1);
  } finally { vi.useRealTimers(); }
});

it('expires an unpinned quote at its deadline while the document is hidden',async()=>{
  mocks.post.mockReset(); mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
  vi.useFakeTimers();
  const visibility=vi.spyOn(document,'visibilityState','get').mockReturnValue('visible');
  try {
    setup();
    mocks.post.mockResolvedValueOnce({data:fixture().data});
    await act(async()=>{fireEvent.click(screen.getByText('قارن تكاليف الطاقة'));});
    expect(screen.getByText(/نتيجة غير مثبتة/)).toBeTruthy();
    visibility.mockReturnValue('hidden');
    fireEvent(document,new Event('visibilitychange'));
    await act(async()=>{await vi.advanceTimersByTimeAsync(300_000);});
    expect(screen.queryByText(/نتيجة غير مثبتة/)).toBeNull();
    expect(screen.queryAllByRole('table')).toHaveLength(0);
    expect(mocks.post).toHaveBeenCalledTimes(1);
  } finally { visibility.mockRestore(); vi.useRealTimers(); }
});

describe('offline manual draft',()=>{
  beforeEach(()=>{
    mocks.post.mockReset(); mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
  });

  it('restores input without a quote or automatic submission after remount',async()=>{
    const {view}=await displayed();
    const draft=(screen.getByRole('textbox') as HTMLTextAreaElement).value;
    fireEvent(window,new Event('offline'));
    view.unmount();
    fireEvent(window,new Event('online'));
    render(<EnergyLifecycleComparison {...props}/>);
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe(draft);
    expect(screen.queryByText(digest)).toBeNull();
    expect(mocks.post).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByRole('textbox'),{target:{value:''}});
  });

  it.each([{fieldId:'pivot-b'},{activeSeasonId:'winter'},{areaHa:12},{authScope:'other'}])('discards on context change %j',change=>{
    const {view}=setup();
    fireEvent(window,new Event('offline'));
    view.unmount();
    const next=render(<EnergyLifecycleComparison {...props} {...change}/>);
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
    next.rerender(<EnergyLifecycleComparison {...props}/>);
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
  });
});

it('drops offline draft when tenant storage changes independently',()=>{
  mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
  const {view}=setup();
  fireEvent(window,new Event('offline'));
  view.unmount();
  mocks.tenant.mockReturnValue('tenant-b');
  render(<EnergyLifecycleComparison {...props}/>);
  expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
});

it('expires offline draft after two minutes',()=>{
  vi.useFakeTimers();
  try{
    mocks.scope.mockReturnValue(props.authScope); mocks.tenant.mockReturnValue('tenant-a');
    const {view}=setup();
    fireEvent(window,new Event('offline'));
    view.unmount();
    vi.advanceTimersByTime(120_000);
    render(<EnergyLifecycleComparison {...props}/>);
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
  }finally{vi.useRealTimers();}
});

it('clears the old tenant input if storage changes silently before legacy expiry', async () => {
  mocks.post.mockReset();
  mocks.scope.mockReturnValue(props.authScope);
  mocks.tenant.mockReturnValue('tenant-a');
  vi.useFakeTimers();
  try {
    setup();
    mocks.post.mockResolvedValueOnce({ data: fixture().data });
    await act(async () => { fireEvent.click(screen.getByText('قارن تكاليف الطاقة')); });
    expect(screen.getByText(/نتيجة غير مثبتة/)).toBeTruthy();
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).not.toBe('');
    mocks.tenant.mockReturnValue('tenant-b');
    await act(async () => { await vi.advanceTimersByTimeAsync(300_000); });
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
    expect(screen.queryAllByRole('table')).toHaveLength(0);
    expect(screen.queryByText(/تعذر تأكيد صلاحية التقييم/)).toBeNull();
    expect(mocks.post).toHaveBeenCalledTimes(1);
  } finally {
    mocks.tenant.mockReturnValue('tenant-a');
    vi.useRealTimers();
  }
});
