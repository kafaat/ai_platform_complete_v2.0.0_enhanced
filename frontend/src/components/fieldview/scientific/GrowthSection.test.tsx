import { render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { GrowthSection } from './GrowthSection';

vi.mock('../../../hooks/useApi', () => ({
  useCropCard: () => ({ data: { card: { crop_id: 'wheat', phenology: {
    stages: ['initial', 'development', 'mid', 'late'].map((stage, i) => ({
      stage, day_start: 10 * i, day_end: 10 * (i + 1),
      nutrient_demand: { n_fraction: [0, 0.3, 0.5, 0.2][i], p_fraction: 0.25, k_fraction: 0.4 },
    })),
  } } } }),
}));

const season = {
  status: 'active', field_id: 'f', season_id: 's', sowing_date: '2026-03-01',
  sim_ran_at: '2026-03-11T00:00:00+00:00', sim_yield_kg_ha: 4000, sim_water_mm: 0,
  actual_yield_kg_ha: 3900, stages: [{ name: 'مبكر', date: '2026-03-05' }, { name: 'لاحق', date: '2026-03-12' }],
};
const props = {
  fieldId: 'f', seasonId: 's', tenantId: 't', asOf: '2026-03-11', sowingDate: season.sowing_date,
  season, nitrogen: { recommended_n_kg_ha: 777 }, phenology: null,
};

describe('GrowthSection', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-03-11T12:00:00Z'));
  });
  afterEach(() => { vi.useRealTimers(); });
  it('uses the exclusive calendar boundary, filters future records and checks each nutrient separately', () => {
    const { container } = render(<GrowthSection {...props} />);
    expect(container.querySelector('[aria-current]')?.textContent).toContain('الإشطاء');
    expect(container.textContent).toContain('مبكر');
    expect(container.textContent).not.toMatch(/لاحق|777/);
    expect(Array.from(container.querySelectorAll('td'), c => c.textContent)).toEqual(['30٪', '25٪', '—']);
    expect(container.textContent).toMatch(/4000.*0 ملم.*3900/);
  });
  it('keeps zero demand and hides a later run when moving back', () => {
    const { container } = render(<GrowthSection {...props} asOf="2026-03-10" />);
    expect(container.querySelector('td')?.textContent).toBe('0٪');
    expect(container.textContent).not.toMatch(/4000|3900/);
  });
  it('rejects a later run on the same UTC day', () => {
    const { container } = render(<GrowthSection {...props} season={{
      ...season, sim_ran_at: '2026-03-11T15:00:01+03:00',
    }} />);
    expect(container.textContent).not.toContain('4000');
    expect(container.textContent).toContain('3900');
  });
  it.each([{ tenant_id: 'x' }, { season_id: 'x' }, { field_id: 'x' }, { status: 'closed' }, { sowing_date: '2025-01-01' }])(
    'hides crossed season data %o', patch => {
      const { container } = render(<GrowthSection {...props} season={{ ...season, ...patch }} />);
      expect(container.textContent).not.toMatch(/مبكر|4000|3900/);
    },
  );
  it('does not infer BBCH from an invalid timeline or an untrusted status', () => {
    const { container } = render(<GrowthSection {...props} phenology={{
      available: true, sowing_date: props.sowingDate, crop_id: 'wheat',
      current_stage: { name_ar: 'BBCH 59' }, timeline: [{ stage: 'mid' }],
    }} />);
    expect(container.querySelector('[aria-current]')?.textContent).toContain('الإشطاء');
    expect(container.textContent).not.toContain('BBCH 59');
  });
});

describe('thermal and observed sources', () => {
  const today = new Date().toISOString().slice(0,10);
  const ph = { tenant_id:'t', field_id:'f', season_id:'s', sowing_date:'2020-03-01', available:true,
    crop_id:'wheat', stage_source:'gdd', current_stage:{stage:'mid'}, as_of:today,
    accumulated_gdd:1200, accumulated_gdd_through:today, bbch_observations:[
      {source:'field_scout',observation_id:'scout-a',stage:'bbch:65',observed_at:'2020-05-01T10:00:00Z',evidence_digest:'a'.repeat(64)},
      {source:'satellite',observation_id:'sat-b',stage:'bbch:69',observed_at:'2020-05-01T11:00:00Z',evidence_digest:'b'.repeat(64)}]};
  function show(change:object, asOf=today) {
    return render(<GrowthSection {...props} season={{...season,sowing_date:ph.sowing_date}} sowingDate={ph.sowing_date}
      asOf={asOf} phenology={{...ph,...change}}/>).container.textContent;
  }
  it('separates the weather estimate and the scout',()=>{
    expect(show({})).toContain('1200 درجة يوم');
    expect(show({})).toContain('scout-a');
    expect(show({})).not.toContain('sat-b');
    expect(show({stage_source:'calendar'})).not.toContain('1200 درجة يوم');
    expect(show({},'2020-04-30')).not.toMatch(/scout-a|1200 درجة يوم/);
  });
  it("shows a record of the farm's own sowing morning, the evening before in UTC",()=>{
    const at=(observed_at:string)=>show({bbch_observations:[{...ph.bbch_observations[0],observed_at}]});
    expect(at('2020-02-29T21:30:00Z')).toContain('scout-a');
    expect(at('2020-02-27T21:30:00Z')).not.toContain('scout-a');
  });
  it.each([{field_id:'b'},{season_id:'b'},{tenant_id:'b'},{as_of:'2020-01-01'},{cultivar:'other'}])('drops foreign evidence %o',change=>{
    expect(show(change)).not.toMatch(/scout-a|1200 درجة يوم/);
  });
});
