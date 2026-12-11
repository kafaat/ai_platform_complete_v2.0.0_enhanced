// @vitest-environment jsdom
// Lab 1795-v1 survivors F04, F07-F10, F13, F14: the stored economics card must reject
// malformed amounts per column and the scenario count, show a calculation source only
// when it disclaims authorization, and never render placeholder (previous-key) data.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import SoilP3Evidence, { scopedReclamationEconomics } from './SoilP3Evidence';

type QueryOptions = {
  queryKey: unknown[]; enabled: boolean;
  queryFn: (context: { signal: AbortSignal }) => Promise<unknown>;
};

const fixture = vi.hoisted(() => ({
  economics: null as unknown,
  placeholder: false,
  queries: [] as QueryOptions[],
  get: vi.fn(),
  auth: { tenantId: 'tenant-a', user: { id: 'principal-a' }, isAuthenticated: true, isDemoMode: false, token: 'synthetic-a' },
  revision: 1,
  storageToken: 'synthetic-a',
  assessments: {} as Record<string, unknown>,
  assessmentPlaceholder: false,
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
vi.mock('../../services/api/client', () => ({ soilApi: { get: fixture.get } }));
vi.mock('@tanstack/react-query', () => ({
  useQuery: (options: QueryOptions) => {
    fixture.queries.push(options);
    const key = String(options.queryKey[0]);
    const isEconomics = key === 'soil-p3-economics';
    return {
      data: isEconomics ? fixture.economics : fixture.assessments[key],
      isError: false, isFetching: false,
      isPlaceholderData: isEconomics ? fixture.placeholder : fixture.assessmentPlaceholder,
    };
  },
}));

const scenario = { capex: 65000, annual_opex: 4000, expected_annual_benefit: 12000,
  npv: -100, risk_adjusted_npv: -88, payback_years: null };
const source = { product_id: 'rap-a', assessment_version: 'reclamation-v1',
  execution_authorized: false, local_compliance_evaluated: false };
function product(provenance: Record<string, unknown> = {}) {
  return { product_id: 'synthetic-economics', tenant_id: 'tenant-a', field_id: 'field-a',
    currency: 'USD', generated_at: '2026-12-01T00:00:00Z', recommended_scenario: null,
    provenance: { not_a_financial_guarantee: true, ...provenance },
    scenarios: ['minimum', 'balanced', 'full'].map(name => ({ ...scenario, name })) };
}
const withFirst = (patch: Record<string, unknown>) => {
  const p = product();
  return { ...p, scenarios: [{ ...p.scenarios[0], ...patch }, ...p.scenarios.slice(1)] };
};

afterEach(() => {
  cleanup(); fixture.economics = null; fixture.placeholder = false;
  fixture.auth.token = 'synthetic-a'; fixture.storageToken = 'synthetic-a'; fixture.revision = 1;
  fixture.queries = []; fixture.get.mockReset();
  fixture.assessments = {}; fixture.assessmentPlaceholder = false;
});

describe('stored economics column guards', () => {
  it('rejects a fourth scenario even when the names still cover the three plans', () => {
    const p = product();
    expect(scopedReclamationEconomics({ ...p, scenarios: [...p.scenarios, p.scenarios[0]] },
      'tenant-a', 'field-a')).toBeNull();
  });
  it.each([
    ['annual_opex', [-1, NaN, '4000']],
    ['expected_annual_benefit', [-1, Infinity, null]],
    ['npv', [NaN, Infinity, '-100']],
    ['risk_adjusted_npv', [NaN, -Infinity, null]],
  ])('rejects a malformed %s', (column, values) => {
    for (const value of values as unknown[]) {
      expect(scopedReclamationEconomics(withFirst({ [column]: value }), 'tenant-a', 'field-a')).toBeNull();
    }
  });
});

describe('stored economics in the field card', () => {
  it('names the calculation source only when it disclaims authorization and compliance', () => {
    fixture.economics = product({ gypsum_quantity_source: source,
      drainage_quantity_source: { ...source, product_id: 'dap-a', execution_authorized: true } });
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByTestId('soil-p3-economics-evidence')).toBeTruthy();
    expect(screen.getByText(/مرجع الجبس عند الحساب: rap-a/)).toBeTruthy();
    expect(screen.queryByText(/مرجع الصرف عند الحساب/)).toBeNull();
  });
  it('hides a source that claims local compliance or has no product id', () => {
    fixture.economics = product({
      gypsum_quantity_source: { ...source, local_compliance_evaluated: true },
      drainage_quantity_source: { ...source, product_id: ' ' } });
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByTestId('soil-p3-economics-evidence')).toBeTruthy();
    expect(screen.queryByText(/عند الحساب:/)).toBeNull();
  });
  it('shows the drainage cost basis line (lab 1795-v3 C11)', () => {
    fixture.economics = product({ drainage_cost_basis: { source: 'caller_asserted',
      input_quality: 'caller_supplied_unverified', execution_authorized: false,
      local_compliance_evaluated: false, drainage_required: false } });
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByTestId('soil-p3-drainage-cost-basis').textContent).toBe(
      'عدم احتساب مخصص الصرف افتراض تخطيطي غير متحقق منه، وليس إثباتًا لعدم الحاجة للصرف');
  });
  it('never renders placeholder data from a previous field or session', () => {
    fixture.economics = product();
    fixture.placeholder = true;
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.queryByTestId('soil-p3-economics-evidence')).toBeNull();
    expect(screen.getByText(/لا جدوى محفوظة متاحة/)).toBeTruthy();
  });
});

describe('owner source readback label', () => {
  // Lab 1795-v2 FS4: each readback status must render its own label text.
  const digest = 'a'.repeat(64);
  it.each([
    ['changed', /تغير المصدر منذ الحساب — يلزم إعادة التقييم/],
    ['matched_at_read', /تطابق المصدر وقت القراءة فقط/],
    ['missing', /المصدر غير موجود عند القراءة/],
    ['bogus', /مطابقة المصدر غير مثبتة/],
  ])('renders the %s status', (status, label) => {
    fixture.economics = product({
      gypsum_quantity_source: { ...source, assessment_content_digest: digest },
      owner_source_readback: { gypsum_quantity_source: status },
    });
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByTestId('soil-p3-readback-gypsum_quantity_source').textContent).toMatch(label);
  });
});

describe('stored P3 evidence session binding', () => {
  it('separates all three owner query keys across successive logins without storing bearer credentials', () => {
    const { rerender } = render(<SoilP3Evidence fieldId="field-a" />);
    const before = fixture.queries.map(q => JSON.stringify(q.queryKey));
    fixture.queries = [];
    fixture.auth.token = fixture.storageToken = 'synthetic-b';
    fixture.revision++;
    rerender(<SoilP3Evidence fieldId="field-a" />);
    expect(fixture.queries).toHaveLength(3);
    fixture.queries.forEach((q, i) => {
      expect(JSON.stringify(q.queryKey)).not.toBe(before[i]);
      expect(JSON.stringify(q.queryKey)).not.toContain('synthetic-');
    });
  });
  it('rejects a stale query callback before sending a request under a new login', async () => {
    render(<SoilP3Evidence fieldId="field-a" />);
    const former = fixture.queries[0];
    fixture.auth.token = fixture.storageToken = 'synthetic-b';
    fixture.revision++;
    await expect(former.queryFn({ signal: new AbortController().signal })).rejects.toThrow('session changed');
    expect(fixture.get).not.toHaveBeenCalled();
  });
  it('rejects a late response from the previous login even for the same field and account', async () => {
    render(<SoilP3Evidence fieldId="field-a" />);
    let finish!: (value: { data: ReturnType<typeof product> }) => void;
    fixture.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const signal = new AbortController().signal;
    const pending = fixture.queries[2].queryFn({ signal });
    expect(fixture.get.mock.calls[0][1].signal).toBe(signal);
    fixture.auth.token = fixture.storageToken = 'synthetic-b';
    fixture.revision++;
    finish({ data: product() });
    await expect(pending).rejects.toThrow('session changed');
  });
  it('rejects an aborted read even when the owner product otherwise matches', async () => {
    render(<SoilP3Evidence fieldId="field-a" />);
    let finish!: (value: { data: ReturnType<typeof product> }) => void;
    fixture.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const controller = new AbortController();
    const pending = fixture.queries[2].queryFn({ signal: controller.signal });
    controller.abort();
    finish({ data: product() });
    await expect(pending).rejects.toThrow('session changed');
  });
  it('withholds cached economics when store and transport credentials disagree', () => {
    fixture.economics = product();
    fixture.storageToken = 'synthetic-b';
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.queryByTestId('soil-p3-economics-evidence')).toBeNull();
    expect(fixture.queries.every(q => !q.enabled)).toBe(true);
  });
});

describe('stored drainage and reclamation assessments in the card', () => {
  // Hospital review of #1795 on 5f9152c1: the card itself must read assessments through
  // currentP3Evidence, so a placeholder or another field's cached product is not shown.
  const drainage = { product_id: 'dap-a', tenant_id: 'tenant-a', field_id: 'field-a',
    drainage_need: 'subsurface', assessment_version: 'drainage-v1', limitations: [] };
  const reclamation = { product_id: 'rap-a', tenant_id: 'tenant-a', field_id: 'field-a',
    reclamation_priority: 'high', assessment_version: 'reclamation-v1', blocked_actions: [] };
  const missing = 'لا تقييم متاح أو تعذرت قراءته';
  it('shows current assessments scoped to the selected tenant and field', () => {
    fixture.assessments = { 'soil-p3-drainage': drainage, 'soil-p3-reclamation': reclamation };
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.getByText(/مرجع المنتج: dap-a/)).toBeTruthy();
    expect(screen.getByText(/مرجع المنتج: rap-a/)).toBeTruthy();
  });
  it('withholds placeholder assessments from a previous key', () => {
    fixture.assessments = { 'soil-p3-drainage': drainage, 'soil-p3-reclamation': reclamation };
    fixture.assessmentPlaceholder = true;
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.queryByText(/مرجع المنتج:/)).toBeNull();
    expect(screen.getAllByText(new RegExp(missing))).toHaveLength(2);
  });
  it('withholds cached assessments that belong to another field or tenant', () => {
    fixture.assessments = { 'soil-p3-drainage': { ...drainage, field_id: 'field-b' },
      'soil-p3-reclamation': { ...reclamation, tenant_id: 'tenant-b' } };
    render(<SoilP3Evidence fieldId="field-a" />);
    expect(screen.queryByText(/مرجع المنتج:/)).toBeNull();
    expect(screen.getAllByText(new RegExp(missing))).toHaveLength(2);
  });
});
