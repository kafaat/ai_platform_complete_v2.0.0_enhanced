// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import SoilP3Evidence from './SoilP3Evidence';

const fixture = vi.hoisted(() => ({
  reclamation: null as unknown,
  auth: { tenantId: 'tenant-a', user: { id: 'principal-a' }, isAuthenticated: true, isDemoMode: false, token: 'synthetic-a' },
  revision: 1,
  storageToken: 'synthetic-a',
}));
vi.mock('../../hooks/useAuth', () => ({
  useAuthStore: Object.assign((select: (state: typeof fixture.auth) => unknown) => select(fixture.auth), { getState: () => fixture.auth }),
  useAuthSessionQueryIdentity: () => fixture.auth.isAuthenticated
    ? [fixture.auth.tenantId, fixture.auth.user.id, null, fixture.revision] : null,
}));
vi.mock('../../lib/authStorage', () => ({
  getAuthScope: () => JSON.stringify(['tenant-a', 'principal-a']),
  getAccessToken: () => fixture.storageToken,
}));
vi.mock('../../services/api/client', () => ({ soilApi: { get: vi.fn() } }));
vi.mock('@tanstack/react-query', () => ({
  useQuery: ({queryKey}: {queryKey: unknown[]}) => ({
    data: queryKey[0] === 'soil-p3-reclamation' ? fixture.reclamation : undefined,
    isError: false, isFetching: false,
  }),
}));

function assessment(withTrace: boolean, calibration: unknown = false, method = 'saturated_paste') {
  const ref = 'SYNTHETIC-STANDARD@2020';
  return {
    tenant_id: 'tenant-a', field_id: 'field-a', product_id: 'synthetic-180ha',
    provenance: { standards_profile: {
      local_compliance_evaluated: false, execution_authorized: false,
      input_quality: 'caller_supplied_unverified',
      report: {
        profile_id: 'YE-default', engine_version: 'compliance-engine.v1',
        legally_binding: false, verdict: 'incomplete',
        ...(withTrace ? { evaluated_on: '2026-11-30' } : {}),
        standards: { [ref]: {
          adoption: 'reference_only',
          ...(withTrace ? { validity: 'superseded', effective_from: '2020-01-01',
            effective_to: '2025-01-01', in_force_on_evaluation_date: false } : {}),
        } },
        results: [{ standard: ref, clause: 'synthetic.ECe', status: 'not_evaluated',
          reason: 'standard_not_in_force:superseded',
          evidence: { limit: withTrace ? {
            source: 'synthetic-source/chapter-2', required_method: method,
            calibrated_for_region: calibration,
            limit_kind: 'max', unit: 'dS/m', upper: 4, upper_inclusive: false,
          } : {} },
        }],
      },
    } },
  };
}

afterEach(() => { cleanup(); fixture.reclamation = null; });

describe('stored P3 reference trace in the field card', () => {
  it('shows the producer evaluation date, issuer validity window and clause source without implying local adoption', () => {
    fixture.reclamation = assessment(true);
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByText('تاريخ التقييم المرجعي: 2026-11-30')).toBeTruthy();
    expect(screen.getByText(/غير سارٍ في تاريخ التقييم/)).toBeTruthy();
    expect(screen.getByText(/2020-01-01.*2025-01-01/)).toBeTruthy();
    expect(screen.getByText(/synthetic-source\/chapter-2/)).toBeTruthy();
    expect(screen.getByText(/saturated_paste/)).toBeTruthy();
    expect(screen.getByText('الحد المرجعي المحفوظ: < 4 dS/m')).toBeTruthy();
    expect(screen.getByText('المعايرة الإقليمية: غير معاير للمنطقة')).toBeTruthy();
    expect(screen.getByText('الاعتماد المحلي: مرجعي فقط — لا اعتماد محلي')).toBeTruthy();
  });

  it('renders true calibration and an explicitly empty machine-required method', () => {
    fixture.reclamation = assessment(true, true, '');
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByText('المعايرة الإقليمية: معاير للمنطقة')).toBeTruthy();
    expect(screen.getByText('طريقة القياس المطلوبة: لا توجد طريقة إلزامية مسجلة')).toBeTruthy();
  });

  it('does not interpret a malformed string as regional calibration', () => {
    fixture.reclamation = assessment(true, 'false');
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByText('المعايرة الإقليمية: غير متاح')).toBeTruthy();
  });

  it('does not infer issuer validity or a clause source when stored trace metadata is missing', () => {
    fixture.reclamation = assessment(false);
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByText('تاريخ التقييم المرجعي: غير متاح')).toBeTruthy();
    expect(screen.getByText(/السريان في تاريخ التقييم غير متاح/)).toBeTruthy();
    expect(screen.getByText('مصدر البند: غير متاح')).toBeTruthy();
    expect(screen.getByText('الحد المرجعي المحفوظ: غير متاح')).toBeTruthy();
    expect(screen.getByText('المعايرة الإقليمية: غير متاح')).toBeTruthy();
    expect(screen.getByText('الاعتماد المحلي: مرجعي فقط — لا اعتماد محلي')).toBeTruthy();
  });
});
