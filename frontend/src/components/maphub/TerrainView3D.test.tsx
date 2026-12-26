import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { FieldTerrain, TerrainSurface } from '../../services/api';

const query = vi.hoisted(() => ({ now: {} as Record<string, unknown>, asked: [] as unknown[] }));
vi.mock('../../hooks/useApi', () => ({
  useFieldTerrain: (id?: string) => { query.asked.push(id); return query.now; },
}));
vi.mock('./TerrainSurfaceView', () => ({
  default: ({ surface, datum }: { surface: TerrainSurface; datum?: string }) =>
    <div data-testid="surface">{surface.rows_m.flat().join(' ')} {datum}</div>,
}));

import SightProfile from './SightProfile';
import TerrainView3D from './TerrainView3D';

const SURFACE: TerrainSurface = { rows_m: [[1, 2], [3, 4]], dx_m: 30, dy_m: 30 };
const answer = (data: Partial<FieldTerrain>) =>
  ({ data, isSuccess: true, isError: false, isLoading: false, isFetching: false });

afterEach(() => { cleanup(); query.asked = []; });

describe('TerrainView3D', () => {
  it('shows the measured surface of the asked field with its reference', () => {
    query.now = answer({ computed: true, surface: SURFACE, terrainSource: { vertical_datum: 'EGM2008' } });
    render(<TerrainView3D fieldId="f1" />);
    expect(screen.getByTestId('surface').textContent).toBe('1 2 3 4 EGM2008');
    expect(query.asked).toContain('f1');
    expect(screen.queryByText(/لا شبكة ارتفاعات/)).toBeNull();
  });

  it('keeps the surface while the same field is asked for again', () => {
    query.now = { ...answer({ computed: true, surface: SURFACE }), isFetching: true };
    render(<TerrainView3D fieldId="f1" />);
    expect(screen.getByTestId('surface')).toBeTruthy();
  });

  it('says the numbers were entered when only the surface is the model\'s', () => {
    query.now = answer({ computed: false, surface: SURFACE });
    render(<TerrainView3D fieldId="f1" elevationM={77} />);
    expect(screen.getByText(/الأرقام أدناه مُدخَلة/)).toBeTruthy();
    expect(screen.getByText('77 م')).toBeTruthy();
  });

  it('draws no scene without a surface or after a failure', () => {
    query.now = answer({ computed: true, elevation_m: { min: 1, max: 3, mean: 2 } });
    const { rerender } = render(<TerrainView3D fieldId="f1" />);
    expect(screen.queryByTestId('surface')).toBeNull();
    expect(screen.getByText(/لا شبكة ارتفاعات/)).toBeTruthy();
    expect(screen.getByText('2 م')).toBeTruthy();
    query.now = { ...answer({ surface: SURFACE }), isSuccess: false, isError: true };
    rerender(<TerrainView3D fieldId="f1" />);
    expect(screen.queryByTestId('surface')).toBeNull();
    expect(screen.getByText(/تعذّر السؤال عن تضاريس الحقل/)).toBeTruthy();
    expect(screen.queryByText(/لا شبكة ارتفاعات/)).toBeNull();
  });

  it('shows the water-harvesting advice of a computed answer', () => {
    query.now = answer({ computed: true, water_harvesting: { recommended_technique: 'مدرّجات', suitability: 'عالية' } });
    render(<TerrainView3D fieldId="f1" />);
    expect(screen.getByText('مدرّجات').parentElement?.textContent).toContain('عالية');
  });

  it('gives the reason in words, the code only when there are none', () => {
    query.now = answer({ computed: false, source: 'field-outside-dem', reason: 'code-x', user_message: 'لا يغطّي هذا الحقل' });
    const { rerender } = render(<TerrainView3D fieldId="f1" />);
    expect(screen.getByText('لا يغطّي هذا الحقل')).toBeTruthy();
    expect(screen.queryByText('code-x')).toBeNull();
    query.now = answer({ computed: false, source: 'dem-not-configured' });
    rerender(<TerrainView3D fieldId="f1" />);
    expect(screen.getByText(/غير مُهيّأ بعد على الخادم/)).toBeTruthy();
  });
});

describe('SightProfile', () => {
  const FLAT: TerrainSurface = { rows_m: [[null, null, null], [0, 0, 0], [0, null, 0]], dx_m: 10, dy_m: 10 };
  const verdict = () => screen.getByTestId('terrain-sight').textContent;
  const set = (label: string, value: string) =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } });

  it('opens on a row that can be judged and follows the three heights', () => {
    render(<SightProfile surface={FLAT} />);
    expect(screen.getByLabelText<HTMLInputElement>('الصف من الشمال').value).toBe('2');
    expect(verdict()).toContain('مفتوح');
    set('ارتفاع الحاجز', '8');
    expect(verdict()).toContain('محجوب');
    set('ارتفاع الراصد', '14');
    expect(verdict()).toContain('تماسّ');
    set('ارتفاع الهدف', '3');
    expect(verdict()).toContain('مفتوح');
  });

  it('says that a sample may be an average and that no real building is in the model', () => {
    render(<SightProfile surface={FLAT} />);
    expect(screen.getByText(/قد تكون كلّ عيّنة متوسّط مساحة.*لا يشمل النموذج المباني/)).toBeTruthy();
  });

  it('gives no verdict across a gap', () => {
    render(<SightProfile surface={FLAT} />);
    set('الصف من الشمال', '3');
    expect(verdict()).toContain('غير محسوم');
    expect(screen.queryByRole('img', { name: 'مقطع ارتفاعات الأرض وشعاع الرؤية' })).toBeNull();
  });
});
