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
