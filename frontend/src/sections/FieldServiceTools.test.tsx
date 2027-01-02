import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, expect, it, vi } from 'vitest';
import FieldServiceTools from './FieldServiceTools';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const session = vi.hoisted(() => ({
  isAuthenticated: true,
  isDemoMode: false,
  tenantId: 'tenant',
  token: 'live',
  user: { role: 'manager', id: 'actor' },
}));
const seasons = vi.hoisted(() => vi.fn());
vi.mock('../services/api/client', () => ({ kongApi: api }));
vi.mock('../services/api', () => ({ kongApi: api }));
vi.mock('../hooks/useApi', () => ({
  useSeasons: seasons,
  QK: { devices: (tenant: string) => ['devices', tenant], alerts: (tenant: string) => ['alerts', tenant] },
}));
vi.mock('../hooks/useAuth', () => ({
  useAuthSessionQueryIdentity: () =>
    session.isAuthenticated && !session.isDemoMode
      ? [session.tenantId, session.user.id, session.user.role, 1]
      : null,
  useAuthStore: Object.assign((select: (state: typeof session) => unknown) => select(session), {
    getState: () => session,
  }),
}));
vi.mock('../lib/authStorage', () => ({
  getAuthScope: () => JSON.stringify([session.tenantId, session.user.id]),
}));

const point = { lat: 15.25, lon: 44.75 };
const detail = {
  field_id: 'f',
  name_ar: 'الحقل الغربي',
  ...point,
  geometry: {
    type: 'Polygon',
    coordinates: [
      [
        [44, 15],
        [45, 15],
        [45, 16],
        [44, 16],
        [44, 15],
      ],
    ],
  },
};
const config = expect.objectContaining({
  expectedAuthScope: '["tenant","actor"]',
  signal: expect.any(AbortSignal),
});
const read = (path: string) => {
  if (path === '/api/v1/fields/f') return { data: detail };
  if (path === '/api/v1/fields/g') return { data: { field_id: 'g', name_ar: 'الحقل الشرقي' } };
  throw Error(path);
};
beforeEach(() => {
  session.user.role = 'manager';
  session.isDemoMode = false;
  api.get.mockReset().mockImplementation(read);
  api.post.mockReset().mockRejectedValue(Error('unexpected post'));
  seasons.mockReset().mockReturnValue({
    data: [
      { field_id: 'f', season_id: 's', crops: ['wheat'], status: 'active' },
      { field_id: 'elsewhere', season_id: 'private', crops: ['other'], status: 'active' },
      { field_id: 'f', season_id: 'closed', crops: ['archived'], status: 'closed' },
    ],
  });
});

function mount(id = 'f') {
  const client = new QueryClient();
  const app = (fieldId: string) => (
    <QueryClientProvider client={client}>
      <FieldServiceTools fieldId={fieldId} />
    </QueryClientProvider>
  );
  const view = render(app(id));
  return (fieldId: string) => view.rerender(app(fieldId));
}
async function open() {
  const change = mount();
  await screen.findByText(/الحقل الغربي/);
  return change;
}
const click = (text: string) => fireEvent.click(screen.getByText(text));
const fill = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

it('does not call any service before an actual login and a selected field', () => {
  const change = mount('');
  expect(screen.getByText(/اختر حقلًا/)).toBeVisible();
  session.isDemoMode = true;
  change('f');
  expect(screen.getByText(/تسجيل الدخول/)).toBeVisible();
  expect(api.get).not.toHaveBeenCalled();
  expect(api.post).not.toHaveBeenCalled();
});

it('refuses a field response that belongs to another context', async () => {
  api.get.mockResolvedValueOnce({ data: { ...detail, field_id: 'other' } });
  mount();
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر التحقق');
  expect(screen.queryByText(/تسجيل موقع/)).toBeNull();
});

it('uses only the selected geometry, rejects conflicting bounds and honors the weather query contract', async () => {
  session.user.role = 'worker';
  await open();
  expect(screen.queryByText(/تعريف كاميرا/)).toBeNull();
  expect(screen.queryByText(/مطابقة تشغيل/)).toBeNull();
  api.post.mockResolvedValueOnce({ data: { registered: true, field_id: 'f', ...point } });
  click('تسجيل موقع الحقل للمتابعة');
  expect(await screen.findByText(/تأكد تسجيل/)).toBeVisible();
  expect(api.post).toHaveBeenCalledWith(
    '/api/v1/automation/weather/register',
    null,
    expect.objectContaining({ params: { field_id: 'f', ...point }, expectedAuthScope: '["tenant","actor"]' }),
  );
  api.post.mockResolvedValueOnce({ data: { registered: true, field_id: 'f', bbox: [45, 15, 46, 16] } });
  click('تسجيل حدود الحقل للمتابعة');
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يثبت');
  expect(api.post).toHaveBeenLastCalledWith(
    '/api/v1/automation/imagery/register-field',
    { field_id: 'f', bbox: [44, 15, 45, 16] },
    config,
  );
  api.post.mockResolvedValueOnce({ data: { registered: true, field_id: 'f', bbox: [44, 15, 45, 16] } });
  click('تسجيل حدود الحقل للمتابعة');
  expect(await screen.findByText(/أكد الخادم حفظ حدود/)).toBeVisible();
});

it('limits viewers to field-specific reads and distinguishes expired readings from missing ones', async () => {
  session.user.role = 'viewer';
  await open();
  expect(screen.queryByText(/تسجيل .*للمتابعة/)).toBeNull();
  api.get.mockResolvedValueOnce({ data: { scope: 'tenant', ttl_seconds: 300 } });
  click('عرض سياسة تخزين الطقس');
  await screen.findByText(/300 ثانية/);
  expect(api.get).toHaveBeenLastCalledWith('/api/v1/automation/weather/status', config);
  api.get.mockResolvedValueOnce({
    data: {
      scope: 'platform',
      fields: [
        { field_id: 'other', last_image_date: 'secret' },
        { field_id: 'f', last_image_date: '2026-09-07', check_errors: 0 },
      ],
    },
  });
  click('حالة صور الحقل');
  await screen.findByText(/2026-09-07/);
  expect(screen.queryByText(/secret/)).toBeNull();
  expect(api.get).toHaveBeenLastCalledWith('/api/v1/automation/imagery/status', config);
  api.get.mockResolvedValueOnce({
    data: { ...point, is_stale: true, found: true, data: { temperature_c: 0 } },
  });
  click('قراءة الطقس المخزّن');
  expect(await screen.findByText(/قراءة قديمة/)).toHaveTextContent('الحرارة 0');
  expect(api.get).toHaveBeenLastCalledWith(
    '/api/v1/automation/weather/cached',
    expect.objectContaining({ params: point }),
  );
  api.get.mockRejectedValueOnce({ response: { status: 404, data: { found: false } } });
  click('قراءة الطقس المخزّن');
  expect(await screen.findByRole('alert')).toHaveTextContent('لا توجد قراءة');
  expect(screen.queryByText(/قراءة قديمة/)).toBeNull();
  expect(api.post).not.toHaveBeenCalled();
});

it('cancels a read on field switch, hides stale receipts, and refuses posts after role revocation', async () => {
  const change = await open();
  let release!: (value: unknown) => void;
  api.get.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  click('قراءة الطقس المخزّن');
  const signal = api.get.mock.lastCall?.[1].signal;
  change('g');
  expect(signal.aborted).toBe(true);
  await screen.findByText(/الحقل الشرقي/);
  await act(async () =>
    release({ data: { ...point, found: true, is_stale: true, data: { temperature_c: 23 } } }),
  );
  expect(screen.queryByText(/قراءة قديمة/)).toBeNull();
  expect(screen.queryByText('تسجيل حدود الحقل للمتابعة')).toBeNull();
  session.user.role = 'viewer';
  click('تعريف كاميرا للحقل');
  fill('معرّف الكاميرا', 'cam');
  fill('اسم الكاميرا', 'المدخل');
  await act(async () => {
    click('التحقق من بيانات الكاميرا');
  });
  expect(api.post).not.toHaveBeenCalled();
});

it('validates a field camera and never treats a returned descriptor as a durable registration', async () => {
  await open();
  click('تعريف كاميرا للحقل');
  fill('معرّف الكاميرا', 'cam');
  fill('اسم الكاميرا', 'المدخل');
  fill('نوع الكاميرا', 'timelapse');
  fill('الفاصل بالدقائق', '٠');
  click('التحقق من بيانات الكاميرا');
  await screen.findByText(/راجع نطاق/);
  expect(api.post).not.toHaveBeenCalled();
  fill('الفاصل بالدقائق', '١٥');
  const camera = {
    field_id: 'f',
    camera_id: 'cam',
    name_ar: 'المدخل',
    camera_type: 'timelapse',
    capture_interval_min: 15,
  };
  api.post.mockResolvedValueOnce({ data: { camera, ml_auto_detection: false } });
  click('التحقق من بيانات الكاميرا');
  expect(await screen.findByRole('status')).toHaveTextContent('لا يثبت الرد حفظًا دائمًا');
  expect(api.post).toHaveBeenCalledWith('/api/v1/cameras/register', camera, config);
});

async function scenario() {
  session.user.role = 'agronomist';
  await open();
  expect(screen.queryByText(/تعريف كاميرا/)).toBeNull();
  click('سيناريوهات الري ومرشح المحصول');
  expect(screen.queryByText(/private|archived/)).toBeNull();
  fill('الموسم والمحصول', JSON.stringify(['s', 'wheat']));
  fill('مرحلة النمو', 'mid');
  fill(/الماء الكلي المتاح/, '١٣٠');
  fill(/نسبة الاستنزاف/, '٠٫٤');
  fill(/البخر والنتح/, '٤');
  fill(/معامل المحصول/, '1.1');
  fill('المطر (مم)', '0');
  fill('الجريان السطحي (مم)', '0');
}
const day = { et0_mm: 4, kc: 1.1, rain_mm: 0, runoff_mm: 0 };
const plan = {
  forecast: [day],
  field_id: 'f',
  season_id: 's',
  taw_mm: 130,
  raw_fraction: 0.4,
  growth_stage: 'mid',
  crop: 'wheat',
  submit: false,
};
const decision = {
  field_id: 'f',
  tenant_id: 'tenant',
  season_id: 's',
  decision: 'hold',
  execution_allowed: false,
  first_action_depth_mm: 0,
  horizon_total_irrigation_mm: 0,
};

it('keeps ledger and manual simulations separate and neither can issue a decision', async () => {
  await scenario();
  api.post.mockResolvedValueOnce({ data: { status: 'blocked', reason: 'no_ground_truth_depletion' } });
  click('حساب خطة افتراضية من الدفتر');
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يتوفر استنزاف');
  expect(api.post).toHaveBeenCalledWith('/api/v1/irrigation/mpc/plan', plan, config);
  api.post.mockResolvedValueOnce({
    data: { mode: 'simulation', depletion_source: 'water_ledger', execution_allowed: false, decision },
  });
  click('حساب خطة افتراضية من الدفتر');
  await screen.findByText(/محاكاة باستنزاف الدفتر/);
  fill('نوع الحساب', 'manual');
  fill(/الاستنزاف الابتدائي/, '۲۰');
  api.post.mockResolvedValueOnce({
    data: { mode: 'simulation', emit: { status: 'not_applicable_simulation' }, decision },
  });
  click('محاكاة الري يدويًا');
  expect(await screen.findByRole('status')).toHaveTextContent('محاكاة باستنزاف يدوي');
  expect(api.post).toHaveBeenLastCalledWith(
    '/api/v1/irrigation/mpc/simulate',
    { ...plan, initial_depletion_mm: 20 },
    config,
  );
});

it('previews only an active-season crop with complete inputs and matching evidence', async () => {
  await scenario();
  fill('نوع الحساب', 'crop');
  fill(/الاستنزاف الابتدائي/, '20');
  fill(/الحرارة الصغرى/, '23');
  fill(/الحرارة العظمى/, '18');
  fill(/الري في السيناريو/, '0');
  click('معاينة مرشح المحصول');
  expect(await screen.findByRole('alert')).toHaveTextContent('راجع نطاق');
  expect(api.post).not.toHaveBeenCalled();
  fill(/الحرارة العظمى/, '32');
  const candidate = {
    field_id: 'f',
    season_id: 's',
    candidate_lineage_id: 'lineage',
    evidence: { accumulated_gdd: 18 },
  };
  const result = {
    submitted: false,
    persisted: false,
    authoritative: false,
    approval_state: 'preview',
    candidate_lineage_id: 'lineage',
    candidate,
    limitations: ['unverified'],
  };
  api.post
    .mockResolvedValueOnce({ data: { ...result, candidate: { ...candidate, field_id: 'other' } } })
    .mockResolvedValueOnce({ data: result });
  click('معاينة مرشح المحصول');
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يثبت');
  click('معاينة مرشح المحصول');
  expect(await screen.findByRole('status')).toHaveTextContent('lineage');
  expect(api.post).toHaveBeenCalledWith(
    '/api/v1/crop-twin/decision-candidate',
    {
      field_id: 'f',
      season_id: 's',
      crop: 'wheat',
      stage: 'mid',
      forecast: [{ ...day, t_min_c: 23, t_max_c: 32, irrigation_mm: 0 }],
      soil: { taw_mm: 130, raw_fraction: 0.4 },
      management: { initial_depletion_mm: 20, auto_irrigate: false },
      submit: false,
    },
    config,
  );
});

it('binds the confirmed run to its field and distinguishes saved measurements from booked water', async () => {
  await open();
  click('مطابقة تشغيل سابق مع دفتر الماء');
  const run = crypto.randomUUID();
  const action = screen.getByRole('button', { name: 'مطابقة التشغيل وقيد الماء المتحقق' });
  fill('معرّف التشغيل UUID', run);
  expect(action).toBeDisabled();
  const confirm = screen.getByRole('checkbox');
  fireEvent.click(confirm);
  fill('معرّف التشغيل UUID', crypto.randomUUID());
  expect(confirm).not.toBeChecked();
  fill('معرّف التشغيل UUID', run);
  fireEvent.click(confirm);
  const receipt = { field_id: 'f', run_id: run, ledger_date: '2026-06-02', applied_depth_mm: 8 };
  api.post
    .mockResolvedValueOnce({ data: { ...receipt, status: 'persisted', ledger_booked: false } })
    .mockResolvedValueOnce({
      data: {
        ...receipt,
        status: 'reconciled',
        reconciled: true,
        ledger_booked: true,
        idempotent_replay: true,
      },
    });
  fireEvent.click(action);
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يُقيد');
  expect(api.post).toHaveBeenCalledWith(
    '/api/v1/irrigation/executions/reconcile',
    { run_id: run, expected_field_id: 'f' },
    config,
  );
  await waitFor(() => expect(action).toBeEnabled());
  fireEvent.click(action);
  expect(await screen.findByRole('status')).toHaveTextContent('قيد مطابق محفوظ سابقًا');
  expect(api.post).toHaveBeenCalledTimes(2);
});

const notify = '/api/v1/weather/alerts/notify';
const warning = {
  alert_type: 'heat',
  severity: 'warning',
  title_ar: 'حرارة شديدة',
  message_ar: 'خطر على المحصول',
};
const digest = 'a'.repeat(64);
const preview = {
  created: false,
  dry_run: true,
  preview_digest: digest,
  would_notify: [warning],
  evidence: { model: 'best_match', rules_version: 'weather-alerts.v2', sample_digest: 'b'.repeat(64), is_stale: true },
  freshness: { observation_age_seconds: 7200, fetch_age_seconds: 60 },
};
const alertPayload = {
  field_id: 'f',
  ...point,
  hours: '0,1,3,6,12,24,48',
  model: 'best_match',
  min_severity: 'warning',
};
async function reviewAlerts() {
  api.post.mockResolvedValueOnce({ data: preview });
  click('معاينة تنبيهات الطقس');
  await screen.findByText('خطر على المحصول');
  expect(screen.getByText(/عمر الرصد 120 دقيقة/)).toHaveTextContent('مضى على الجلب 1 دقيقة');
  const save = screen.getByRole('button', { name: 'إنشاء التنبيهات المراجعة' });
  expect(save).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox', { name: /راجعت التنبيهات/ }));
  return save;
}

it('weather alerts require a preview, explicit approval, and an unchanged digest, with no delivery claim', async () => {
  session.user.role = 'worker';
  await open();
  click('تنبيهات طقس الحقل');
  const save = await reviewAlerts();
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post).toHaveBeenCalledWith(notify, { ...alertPayload, dry_run: true }, config);
  api.post.mockResolvedValueOnce({
    data: { created: true, reviewed: true, preview_digest: digest, notified: 1, alerts: [{ ...warning, alert_id: 'record' }] },
  });
  fireEvent.click(save);
  expect(await screen.findByText(/أُنشئ 1 من التنبيهات/)).toHaveTextContent('لا يثبت التسجيل وصول الإشعار');
  expect(api.post).toHaveBeenCalledTimes(2);
  expect(api.post).toHaveBeenLastCalledWith(
    notify,
    { ...alertPayload, dry_run: false, expected_preview_digest: digest },
    config,
  );
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
});

it('weather alerts discard prior approvals on severity, horizon, session and field changes', async () => {
  const change = await open();
  click('تنبيهات طقس الحقل');
  await reviewAlerts();
  fill('الحد الأدنى لشدة التنبيه', 'info');
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  await reviewAlerts();
  fill('أفق متابعة الطقس', '0,1,3,6');
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  const save = await reviewAlerts();
  session.user.role = 'viewer';
  fireEvent.click(save);
  await screen.findByRole('alert');
  change('g');
  await screen.findByText(/الحقل الشرقي/);
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  expect(screen.queryByText('تنبيهات طقس الحقل')).toBeNull();
  expect(api.post.mock.calls.every(([url, payload]) => url === notify && payload.dry_run === true)).toBe(
    true,
  );
});

it('weather alerts reject an unbound preview, empty rows or coordinates moved after review', async () => {
  await open();
  click('تنبيهات طقس الحقل');
  api.post.mockResolvedValueOnce({ data: { ...preview, preview_digest: 'malformed' } });
  click('معاينة تنبيهات الطقس');
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يثبت');
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  api.post.mockResolvedValueOnce({ data: { ...preview, would_notify: [] } });
  click('معاينة تنبيهات الطقس');
  await screen.findByText(/لا توجد تنبيهات تبلغ/);
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  const save = await reviewAlerts();
  api.get.mockResolvedValueOnce({ data: { ...detail, lat: 15.24 } });
  fireEvent.click(save);
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر موقع الحقل');
  expect(api.post.mock.calls.every(([, payload]) => payload.dry_run === true)).toBe(true);
});

it('weather alerts treat a changed preview as a refusal, not a retriable write', async () => {
  await open();
  click('تنبيهات طقس الحقل');
  const save = await reviewAlerts();
  api.post.mockRejectedValueOnce({ response: { status: 409 } });
  fireEvent.click(save);
  expect(await screen.findByRole('alert')).toHaveTextContent('راجع معاينة جديدة');
  expect(screen.queryByText('إنشاء التنبيهات المراجعة')).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(2);
});

const fieldCamera = { field_id: 'f', name_ar: 'الباب', camera_id: 'cam', camera_type: 'fixed' };
const descriptor = { camera: { ...fieldCamera, capture_interval_min: null }, ml_auto_detection: false };
const savedCamera = {
  ...descriptor,
  persisted: true,
  tenant_id: 'tenant',
  device_id: 'dev_123456abcdef',
  device_type: 'camera',
};
async function prepareCamera() {
  await open();
  click('تعريف كاميرا للحقل');
  fill('معرّف الكاميرا', 'cam');
  fill('اسم الكاميرا', 'الباب');
  api.post.mockResolvedValueOnce({ data: descriptor });
  click('التحقق من بيانات الكاميرا');
  await screen.findByText(/لا يثبت الرد حفظًا دائمًا/);
  expect(api.post).toHaveBeenCalledWith('/api/v1/cameras/register', fieldCamera, config);
  const save = screen.getByRole('button', { name: 'حفظ الكاميرا في سجل الأجهزة' });
  expect(save).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox', { name: /أوافق على حفظ الكاميرا/ }));
  return save;
}

it('camera persistence requires a separate confirmation and a matched device receipt', async () => {
  const save = await prepareCamera();
  api.post.mockResolvedValueOnce({ data: savedCamera });
  fireEvent.click(save);
  expect(await screen.findByRole('status')).toHaveTextContent('dev_123456abcdef');
  expect(api.post).toHaveBeenLastCalledWith(
    '/api/v1/cameras/register',
    { ...fieldCamera, persist: true },
    config,
  );
  expect(api.post).toHaveBeenCalledTimes(2);
  expect(screen.getByText('التحقق من بيانات الكاميرا')).toBeDisabled();
});

it('camera persistence forgets approval on a descriptor edit', async () => {
  await prepareCamera();
  fill('اسم الكاميرا', 'البوابة');
  expect(screen.queryByText('حفظ الكاميرا في سجل الأجهزة')).toBeNull();
  expect(screen.queryByRole('checkbox', { name: /أوافق على حفظ الكاميرا/ })).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(1);
});

it.each([
  descriptor,
  { ...savedCamera, tenant_id: 'other' },
  { ...savedCamera, device_id: 'unknown' },
  { ...savedCamera, device_type: 'actuator' },
  { ...savedCamera, camera: { ...fieldCamera, field_id: 'other' } },
])('camera persistence refuses unverified receipt %#', async (response) => {
  const save = await prepareCamera();
  api.post.mockResolvedValueOnce({ data: response });
  fireEvent.click(save);
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يثبت');
  expect(screen.queryByText(/تأكد تسجيل الكاميرا/)).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(2);
});

it('a reviewed weather request with no new rows reports deduplication without claiming delivery', async () => {
  await open();
  click('تنبيهات طقس الحقل');
  const save = await reviewAlerts();
  api.post.mockResolvedValueOnce({ data: { created: true, reviewed: true, preview_digest: digest, notified: 0, alerts: [] } });
  fireEvent.click(save);
  expect(await screen.findByText(/لم يُنشئ الخادم تنبيهات جديدة/)).toHaveAttribute('role', 'status');
  expect(api.post).toHaveBeenCalledTimes(2);
});

it('rejects a receipt for a different weather review', async () => {
  await open();
  click('تنبيهات طقس الحقل');
  const save = await reviewAlerts();
  api.post.mockResolvedValueOnce({
    data: { created: true, reviewed: true, preview_digest: 'c'.repeat(64), notified: 0, alerts: [] },
  });
  fireEvent.click(save);
  expect(await screen.findByRole('alert')).toHaveTextContent('لم يثبت');
});
