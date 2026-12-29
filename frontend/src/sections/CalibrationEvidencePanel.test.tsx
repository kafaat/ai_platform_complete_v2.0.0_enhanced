import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api/client';
import CalibrationEvidencePanel from './CalibrationEvidencePanel';

const future = '2099-01-01T12:00';
const id = 'd140f4e2-f176-48e5-96d4-5b68240eac89';
const scope = { field_id: 'f1', season_id: 's1', crop: 'wheat', region: 'ibb', stage: 'mid', cultivar: null };
const inactive = { scope, version: null, effect: { takes_effect: false, reason: 'inactive' } };
const active = { scope, version: 'v1', raw_fraction: 0.45, valid_until: future,
  effect: { takes_effect: true, reason: 'next_ledger_run' } };
const proposal = {
  decision_id: 'adapt-1', status: 'auto_apply_eligible', applied: false,
  review_gate: { reviewed: true, review_id: id, valid_until: future, cohort_digest: 'batch' },
  proposals: [{ parameter: 'raw_fraction', current: 0.5, proposed: 0.45 }],
};
const props = () => ({
  region: 'ibb', source: '', canApply: true, refresh: vi.fn(),
  apply: vi.fn().mockResolvedValue({ ...proposal, applied: true }),
});
const change = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it('D03 links verified outcomes to review and preview before one confirmed apply', async () => {
  const p = props();
  const outcome = {
    outcome_id: 'o1', field_id: 'f1', decision_id: 'd1', planned: { predicted_stress_days: 2 },
    actual: { observed_stress_days: 5 },
    metrics: { outcome_provenance: { planned_sources: { predicted_stress_days: 'decision_record' } } },
  };
  vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {
    decision_id: 'd1', outcomes: [outcome, { ...outcome, outcome_id: 'untrusted', metrics: {} }],
  } });
  const post = vi.spyOn(kongApi, 'post')
    .mockResolvedValueOnce({ data: { review_id: id, cohort_digest: 'batch', mean_stress_delta: 3 } })
    .mockResolvedValueOnce({ data: proposal });
  render(<CalibrationEvidencePanel {...p} />);
  change('معرّف القرار', 'd1');
  fireEvent.click(screen.getByText('جلب نتائج القرار'));
  fireEvent.click(await screen.findByLabelText(/o1 · f1/));
  expect(screen.queryByText(/untrusted/)).toBeNull();
  change('مرجع الملاحظة o1', 'report-1');
  change('انتهاء المراجعة بالتوقيت المحلي', future);
  fireEvent.click(screen.getByLabelText(/أؤكّد استقلال/));
  fireEvent.click(screen.getByText('إصدار المراجعة'));
  await screen.findByDisplayValue(id);
  expect(post).toHaveBeenCalledWith('/api/v1/calibration/ibb/evidence/review', {
    observation_refs: { o1: 'report-1' }, independent_observations_confirmed: true,
    valid_until: new Date(future).toISOString(),
  });
  fireEvent.click(screen.getByText('معاينة التكيّف'));
  const confirm = await screen.findByLabelText(/أؤكّد تطبيق/);
  expect(post).toHaveBeenLastCalledWith('/api/v1/calibration/ibb/adapt-from-evidence', { review_id: id });
  expect((screen.getByText('طبّق التكيّف') as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(confirm);
  fireEvent.click(screen.getByText('طبّق التكيّف'));
  await screen.findByText(/حُفظ التعديل الإقليمي/);
  expect(p.apply).toHaveBeenCalledExactlyOnceWith({ review_id: id, decision_id: 'adapt-1', confirm: true });
  expect(screen.queryByText('طبّق التكيّف')).toBeNull();
});

it.each(['changed', 'review_expired', 'review_consumed'])('D03 drops rejected review %s', async reason => {
  const p = props();
  vi.spyOn(kongApi, 'post').mockRejectedValue({ response: { data: { detail: 'stress_cohort_' + reason } } });
  render(<CalibrationEvidencePanel {...p} />);
  change('معرّف مراجعة الدليل', id);
  fireEvent.click(screen.getByText('معاينة التكيّف'));
  await screen.findByText(/تغيّرت نتائج|انتهت صلاحيّة|استُعملت/);
  expect(screen.queryByText('طبّق التكيّف')).toBeNull();
  expect(p.apply).not.toHaveBeenCalled();
});

it('D03 confirms exact scope, reads back after remount, then revokes the same version', async () => {
  const p = props();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ data: inactive })
    .mockResolvedValueOnce({ data: active }).mockResolvedValueOnce({ data: active })
    .mockResolvedValueOnce({ data: inactive });
  const post = vi.spyOn(kongApi, 'post')
    .mockResolvedValueOnce({ data: { ...scope, action: 'activate', version: 'v1', effect: active.effect } })
    .mockResolvedValueOnce({ data: { ...scope, action: 'revoke', version: 'v2', effect: { takes_effect: false, reason: 'revoked' } } });
  const first = render(<CalibrationEvidencePanel {...p} />);
  change('معرّف الحقل', 'f1');
  fireEvent.click(screen.getByText('قراءة حالة الحقل'));
  await screen.findByText('تفعيل RAW');
  change('مراجعة طُبّقت على المنطقة', id);
  change('انتهاء التفعيل بالتوقيت المحلي', future);
  fireEvent.click(screen.getByText('تفعيل RAW'));
  await screen.findByText('إلغاء تفعيل RAW');
  expect(post).toHaveBeenCalledWith('/api/v1/calibration/fields/f1/irrigation-raw', {
    review_id: id, valid_until: new Date(future).toISOString(), action: 'activate',
    expected_scope: scope, expected_version: null,
  });
  first.unmount();
  render(<CalibrationEvidencePanel {...p} />);
  change('معرّف الحقل', 'f1');
  fireEvent.click(screen.getByText('قراءة حالة الحقل'));
  await screen.findByText(/تسود عتبة الدفتر/);
  change('مرجع مستند الإلغاء', 'withdrawal');
  change('بصمة مستند الإلغاء SHA-256', 'b'.repeat(64));
  fireEvent.click(screen.getByText('إلغاء تفعيل RAW'));
  await screen.findByText(/أُلغي التفعيل/);
  expect(post).toHaveBeenLastCalledWith('/api/v1/calibration/fields/f1/irrigation-raw', {
    action: 'revoke', evidence_ref: 'withdrawal', evidence_sha256: 'b'.repeat(64),
    expected_scope: scope, expected_version: 'v1',
  });
  expect(get).toHaveBeenCalledTimes(4);
  await waitFor(() => expect(screen.getByText('تفعيل RAW')).toBeDefined());
});
