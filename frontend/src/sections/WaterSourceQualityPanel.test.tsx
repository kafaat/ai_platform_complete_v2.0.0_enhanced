import { it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import type { FieldSources } from '../services/api/waterSources';
import WaterSourceQualityPanel from './WaterSourceQualityPanel';

const post = vi.hoisted(() => vi.fn());
vi.mock('../services/api/client', () => ({ kongApi: { post } }));
vi.mock('../lib/authStorage', () => ({ getAuthScope: () => 'scope' }));
const view: FieldSources = {
  field_id: 'field', farm_id: 'farm', revision: 'stamp', can_manage: true, can_sample: true, can_approve: true,
  scheduled_change: false, salinity_blocker: 'water_salinity_gate_blocked',
  sources: [{ name: 'بئر', selectable: true, source_id: 's', source_type: 'well', maximum_allowed_ec_ds_m: 3, lifecycle_state: 'draft' }],
  assignments: [{ source_id: 's', valid_from: '2026-01-01', valid_to: null, priority: 1, mixing_ratio: 1 }],
  verdicts: [{ water_source_id: 's', water_quality_sample_id: null, status: 'blocked', sampled_at: null,
    water_ec_ds_m: null, maximum_allowed_ec_ds_m: 3, blocking_reasons: ['WATER_SALINITY_LIMIT_EXCEEDED'] }],
  pending: [{ source_id: 's', sample_id: 'p', independent: false, sampled_at: '2026-01-01', quality: 'certified',
    observed: { ec_ds_m: 4 }, risks: ['result_outside_approved_limits'], laboratory: 'lab', report_ref: 'ref' }],
};
const refresh = vi.fn().mockResolvedValue(undefined);
const props = { scope: 'scope', setBusy: vi.fn(), busy: false, refresh };
beforeEach(() => { post.mockReset(); refresh.mockClear(); });
it('D02 starts empty, submits only an explicit source sample and reads the result back', async () => {
  render(<WaterSourceQualityPanel {...props} view={view} />);
  expect((screen.getByLabelText('مصدر العينة') as HTMLSelectElement).value).toBe('');
  expect(post).not.toHaveBeenCalled();
  for (const [label, value] of [['مصدر العينة','s'], ['وقت العينة المحلي','2026-01-01T01:01'], ['EC (dS/m)','0']]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  post.mockResolvedValue({ data: { water_source_id: 's', sample_id: 'm', decision_grade: false, pending_second_approval: false } });
  fireEvent.click(screen.getByText('حفظ عينة المصدر'));
  await waitFor(() => expect(refresh).toHaveBeenCalledWith(expect.stringContaining('غير معتمد')));
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/irrigation/water-sources/s/quality-samples',
    { quality: 'measured', ec_ds_m: '0', sampled_at: expect.any(String) }, {
      params: { field_id: 'field', assignment_revision: 'stamp' }, expectedAuthScope: 'scope',
      headers: { 'Idempotency-Key': expect.stringMatching(/^[a-f0-9-]{36}$/) },
    });
});
it('D02 sends only the independent approval reference and retains server blockers', async () => {
  const { rerender } = render(<WaterSourceQualityPanel {...props} view={view} />);
  expect(screen.queryByText(/اعتماد ثانٍ/)).toBeNull();
  rerender(<WaterSourceQualityPanel {...props} view={{ ...view, pending: [{ ...view.pending[0], independent: true }] }} />);
  post.mockResolvedValue({ data: { water_source_id: 's', sample_id: 'a', approves_sample_id: 'p',
    decision_grade: true, pending_second_approval: false } });
  fireEvent.click(screen.getByText(/اعتماد ثانٍ/));
  await waitFor(() => expect(refresh).toHaveBeenCalledWith(expect.stringContaining('عينة معتمدة')));
  expect(post.mock.calls[0][1]).toEqual({ approves_sample_id: 'p' });
  expect(screen.getByText(/تجاوزت الملوحة/)).toBeTruthy();
});

it.each([
  ['water_quality_sar_contradicts_ions', 'تتعارض'],
  ['water_quality_sampled_in_future', 'المستقبل'],
  ['water_quality_decision_grade_needs_laboratory_report', 'مرجع التقرير'],
])('D02 shows the source refusal without issuing a receipt for %s', async (code, reason) => {
  post.mockRejectedValueOnce({ response: { data: { detail: { error: code } } } });
  render(<WaterSourceQualityPanel {...props} view={view} />);
  for (const [label, value] of [['مصدر العينة','s'], ['وقت العينة المحلي','2026-01-01T01:01'], ['EC (dS/m)','2']]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByText('حفظ عينة المصدر'));
  const refusal = await screen.findByRole('alert');
  expect(refusal.textContent).toContain(reason);
  expect(refusal.textContent).toContain(code);
  expect(refresh).not.toHaveBeenCalled();
});
