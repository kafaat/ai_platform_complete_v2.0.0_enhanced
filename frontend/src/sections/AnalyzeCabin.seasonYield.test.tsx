// The yield card speaks of the current season alone: an older season's estimate is never
// shown in place of the one it lacks.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';

const st = vi.hoisted(() => ({ seasons: [] as unknown[] }));
const idle = { data: undefined, isLoading: false, isError: false };
vi.mock('../hooks/useApi', () => ({
  useFieldTimeseries: () => idle,
  useVegetationTimeseries: () => idle,
  useDiseaseRisk: () => idle,
  useSeasons: () => ({ data: st.seasons, isLoading: false, isError: false }),
}));
vi.mock('../hooks/useSelectedField', () => ({
  useSelectedField: () => ({
    options: [{ id: 'f1', name: 'حقل ١' }], fieldId: 'f1', setFieldId: vi.fn(), isLoading: false, isError: false,
  }),
}));

import AnalyzeCabin from './AnalyzeCabin';

const season = (changes: object) => ({
  crops: ['قمح'], status: 'closed', sowing_date: '2025-11-01', sim_yield_kg_ha: 4321,
  sim_biomass_kg_ha: null, sim_water_mm: null, sim_ran_at: '2026-04-01T00:00:00Z', ...changes,
});
const current = season({ crops: ['ذرة'], status: 'active', sowing_date: '2026-11-01', sim_yield_kg_ha: null });

afterEach(cleanup);

describe('AnalyzeCabin estimated yield', () => {
  it.each([[[current, season({})]], [[season({}), current]]])(
    'says the running season has no estimate and hides the older one', (seasons) => {
      st.seasons = seasons;
      const { container } = render(<AnalyzeCabin />);
      const text = container.textContent ?? '';
      expect(text).toContain('ذرة 2026');
      expect(text).toContain('تقدير الإنتاج غير متاح لهذا الموسم');
      expect(text).not.toMatch(/4[,٬]?321|٤[,٬]?٣٢١/);
    });

  it('shows the running season its own estimate', () => {
    st.seasons = [{ ...current, sim_yield_kg_ha: 5678 }, season({})];
    const { container } = render(<AnalyzeCabin />);
    expect(container.textContent).toMatch(/5[,٬]?678|٥[,٬]?٦٧٨/);
    expect(screen.queryByText(/تقدير الإنتاج غير متاح/)).toBeNull();
  });

  it('names the year of a finished season when none is running', () => {
    // A winter crop ends in the next year: the year of sowing names the season.
    st.seasons = [season({ season_end: '2026-05-01' })];
    const { container } = render(<AnalyzeCabin />);
    expect(container.textContent).toContain('قمح 2025');
    expect(container.textContent).toMatch(/4[,٬]?321|٤[,٬]?٣٢١/);
    cleanup();
    st.seasons = [season({ sowing_date: null, season_end: '2024-05-01' })];
    expect(render(<AnalyzeCabin />).container.textContent).toContain('قمح 2024');
  });
});
