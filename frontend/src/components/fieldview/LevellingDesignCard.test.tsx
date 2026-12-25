import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import LevellingDesignCard from './LevellingDesignCard';

const { post, scope } = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn() }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: scope }));
vi.mock('../../services/api/client', () => ({ kongApi: { post } }));

const output = {
  schema: 'field_levelling.v1', field_id: 'a', geometry_version: 3, input_basis: 'caller_supplied',
  boundary_source: 'fields.geometry', local_compliance_evaluated: false,
  survey_ref: 'a.csv', design_digest: 'c'.repeat(64), review_only: true, execution_authorized: false,
  survey_accuracy_verified: false, status: 'complete',
  design: {
    status: 'complete', cut: { volume_m3: 50 }, fill: { volume_m3: 40 },
    coverage: { measured_area_m2: 100, unmeasured_area_m2: 0 },
    rtk_grid_provenance: { points_used: 3, excluded_outlier_ids: ['p9'], farthest_cell_from_point_m: 922 },
  },
};

function submit() {
  render(<LevellingDesignCard fieldId="a" authScope="tenant:user" />);
  fireEvent.click(screen.getByText('تصميم تسوية الأرض'));
  const file = new File(['survey data'], 'a.csv', { type: 'text/csv' });
  Object.defineProperty(file, 'text', { value: async () => 'survey data' });
  fireEvent.change(screen.getByLabelText(/ملف نقاط المسح/), { target: { files: [file] } });
  fireEvent.change(screen.getByLabelText(/نطاق WGS84/), { target: { value: 'EPSG:32638' } });
  fireEvent.change(screen.getByLabelText('مرجع المناسيب'), { target: { value: 'EGM2008' } });
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'keep' } });
  screen.getAllByRole('spinbutton').forEach(input => fireEvent.change(input, { target: { value: '1' } }));
  fireEvent.click(screen.getByRole('button', { name: 'معاينة الحفر والردم' }));
}

describe('field levelling preview', () => {
  beforeEach(() => {
    post.mockReset();
    scope.mockReturnValue('tenant:user');
  });

  it('submits a scoped field survey with no boundary or budget and invalidates on edit', async () => {
    post.mockResolvedValue({ data: output });
    submit();
    expect(await screen.findByRole('status')).toHaveTextContent('الحفر 50 م³ · الردم 40 م³');
    expect(post).toHaveBeenCalledWith('/api/v1/economics/feasibility', {
      levelling_design: {
        field_id: 'a', input_basis: 'caller_supplied', survey_ref: 'a.csv', survey_csv: 'survey data',
        cell_size_m: 1, search_radius_m: 1, min_points_per_cell: 1, exclude_flagged_outliers: false,
        plane: { crs: 'EPSG:32638', vertical_datum: 'EGM2008', reference_x: 1,
          reference_y: 1, reference_elevation_m: 1, main_axis_azimuth_deg: 1,
          main_slope_pct: 1, cross_slope_pct: 1 },
      },
    }, { expectedAuthScope: 'tenant:user' });
    fireEvent.change(screen.getByLabelText('مرجع المناسيب'), { target: { value: 'different' } });
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('says how much of the surface is an estimate between the marks', async () => {
    post.mockResolvedValue({ data: output });
    submit();
    const status = await screen.findByRole('status');
    expect(status).toHaveTextContent('المناسيب بين النقاط مقدَّرة لا مقيسة. النقاط المستخدمة 3 والمستبعدة 1.');
    expect(status).toHaveTextContent('أبعد خلية عن أقرب نقطة مسح 922 م');
    expect(status).not.toHaveTextContent('المساحة المقيسة');
  });

  it('marks quantities as measured-only for an incomplete grid', async () => {
    post.mockResolvedValue({ data: { ...output, status: 'partial_coverage', design: {
      ...output.design, status: 'partial_coverage',
      coverage: { measured_area_m2: 90, unmeasured_area_m2: 10 },
    } } });
    submit();
    expect(await screen.findByRole('status')).toHaveTextContent('تغطية جزئية');
  });

  it.each([
    { field_id: 'b' }, { execution_authorized: true }, { design: null },
    { design: { ...output.design, rtk_grid_provenance: undefined } },
    { boundary_source: 'manual' }, { local_compliance_evaluated: true },
    { status: 'partial_coverage', design: { ...output.design, status: 'partial_coverage',
      coverage: { measured_area_m2: 0, unmeasured_area_m2: 100 } } },
  ])(
    'rejects a mismatched or invalid response %j', async patch => {
      post.mockResolvedValue({ data: { ...output, ...patch } });
      submit();
      expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر التحقق');
      expect(screen.queryByRole('status')).toBeNull();
    },
  );

  it('ignores a response after an account switch', async () => {
    let finish!: (data: unknown) => void;
    post.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    submit();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    scope.mockReturnValue('other:user');
    await act(async () => finish({ data: output }));
    expect(screen.queryByRole('status')).toBeNull();
  });
});
