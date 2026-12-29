import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { IrrigationCommissioningReview } from './IrrigationCommissioningReview';
import { saveAssetDesign } from '../services/api/irrigationCommissioning';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const context = vi.hoisted(() => ({
  scope: 'tenant', authScope: 'session', token: 'token', session: ['tenant','u','manager',1] as const,
}));
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => context.session, useAuthStore: () => 'token' }));
vi.mock('../lib/inspectionSession', () => ({ inspectionScope: () => context, assertInspectionSession: vi.fn() }));

const cert = {
  system_id: 'sys', field_id: 'f', tenant_id: 'tenant', status: 'pass', warnings: [],
  permitted_execution_modes: ['automated'], certificate_id: 'cert', certificate_digest: 'digest',
  commissioning_version: 2, valid_until: '2099-01-01T00:00:00Z',
};
const positive = {
  result_kind: 'eligibility_preview', persisted: false, dispatch_authorized: false, requested_mode: 'automated',
  execution_allowed: true, blocking_reasons: [], certificate_digest: 'digest',
};
beforeEach(() => {
  api.get.mockReset().mockResolvedValue({ data: cert });
  api.post.mockReset().mockResolvedValue({ data: positive });
});
async function evaluate() {
  render(<IrrigationCommissioningReview field="f" system="sys" />);
  expect(api.get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('قراءة الشهادة الحالية'));
  fireEvent.change(await screen.findByLabelText(/وضع المعاينة/), { target: { value: 'automated' } });
  for (const label of [/موافقة القرار/, /نافذة التشغيل/, /المحوّل يدعم/, /القياسات حديثة/]) {
    fireEvent.click(screen.getByLabelText(label));
  }
  fireEvent.click(screen.getByText('تقييم الأهلية فقط'));
}
it('D04 a positive scenario sends only a preview and becomes stale on input change', async () => {
  await evaluate();
  await screen.findByText(/يلزم تفويض مستقل/);
  expect(api.get.mock.calls[0][0]).toBe('/api/v1/irrigation/engineering/commissioning/systems/sys/current');
  expect(api.post.mock.calls.map(c => c[0])).toEqual(['/api/v1/irrigation/engineering/commissioning/authorize']);
  expect(api.post.mock.calls[0][1]).toEqual({ requested_mode: 'automated', certificate: cert,
    decision_approved: true, execution_window_valid: true, adapter_capable: true, telemetry_fresh: true, blocking_alarm: false });
  fireEvent.click(screen.getByLabelText('يوجد إنذار مانع'));
  expect(screen.queryByText(/يلزم تفويض مستقل/)).toBeNull();
});
it('D04 refuses an outdated assessment and discards the certificate', async () => {
  api.post.mockResolvedValueOnce({ data: { ...positive, certificate_digest: null } });
  await evaluate();
  await screen.findByText(/تعذّر مطابقة التقييم/);
  expect(screen.queryByText('تقييم الأهلية فقط')).toBeNull();
});
it('D04 a mismatched field does not expose a usable certificate', async () => {
  render(<IrrigationCommissioningReview field="elsewhere" system="sys" />);
  fireEvent.click(screen.getByText('قراءة الشهادة الحالية'));
  await screen.findByText(/تعذّر التحقق/);
  expect(api.post).not.toHaveBeenCalled();
});
it('D04 persists asset design explicitly without claiming certificate issuance', async () => {
  api.post.mockResolvedValueOnce({ data: { newer_design_exists: false } });
  const payload = { record: 'asset_design' as const, field_id: 'f', asset_id: 'asset',
    source_reference: 'plan', observed_at: '2026-01-01T00:00:00Z', quantities: { flow_lps: 20 } };
  expect(await saveAssetDesign(context, payload)).toEqual({ newer_design_exists: false });
  await waitFor(() => expect(api.post).toHaveBeenCalledWith(
    '/api/v1/irrigation/engineering/commissioning/certificates', payload, { expectedAuthScope: 'session' },
  ));
  expect(api.get).not.toHaveBeenCalled();
});
