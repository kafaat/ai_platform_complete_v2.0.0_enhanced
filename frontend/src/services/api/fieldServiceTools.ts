import { kongApi } from './client';
import type { FieldDetail } from './fieldDetail';
import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';
import { canManage, canMutate, normalizeRole } from '../../lib/permissions';
import { boundaryBounds, fieldBoundary } from '../../lib/fieldBoundary';

type Request = { login: InspectionScope; fieldId: string; signal: AbortSignal };
type Position = { lat: number; lon: number };
type Bounds = [number, number, number, number];
type Day = { et0_mm: number; kc: number; rain_mm: number; runoff_mm: number };
export type Scenario = {
  season_id: string;
  crop: string;
  growth_stage: string;
  taw_mm: number;
  raw_fraction: number;
  initial_depletion_mm?: number;
  forecast: Day[];
};
export type Camera = {
  camera_id: string;
  name_ar: string;
  camera_type: 'fixed' | 'mobile' | 'timelapse';
  capture_interval_min?: number;
};
export type CropDay = Day & {
  t_min_c: number;
  t_max_c: number;
  irrigation_mm: number;
};
export class ToolProblem extends Error {}

export function toolAccess(login: InspectionScope) {
  const role = normalizeRole(login.session[2]);
  return {
    read: true,
    register: canMutate(role),
    camera: canManage(role),
    irrigation: canManage(role) || role === 'agronomist',
  };
}

function requireProof(ok: unknown): asserts ok {
  if (!ok)
    throw new ToolProblem('لم يثبت رد الخدمة النتيجة المطلوبة لهذا الحقل. راجع السجل قبل تكرار الطلب.');
}
const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const nonempty = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;
type Options = { signal: AbortSignal; expectedAuthScope: string };
async function request<T>(
  r: Request,
  permission: keyof ReturnType<typeof toolAccess>,
  send: (config: Options) => Promise<{ data: T }>,
) {
  function check() {
    assertInspectionSession(r.login);
    if (r.signal.aborted || !r.fieldId.trim() || !toolAccess(r.login)[permission]) {
      throw new ToolProblem('تحقق من الحقل والصلاحيات وأعد فتح الأدوات.');
    }
  }
  check();
  const { data } = await send({
    signal: r.signal,
    expectedAuthScope: r.login.authScope,
  });
  check();
  requireProof(data && typeof data === 'object');
  return data;
}

/** Only the signed-in field record supplies the coordinates we can register. */
export async function toolField(r: Request) {
  const field = await request(r, 'read', (config) =>
    kongApi.get<FieldDetail>(`/api/v1/fields/${encodeURIComponent(r.fieldId)}`, config),
  );
  requireProof(field.field_id === r.fieldId && nonempty(field.name_ar));
  const { lat, lon } = field;
  const bounds = boundaryBounds(fieldBoundary(field.geometry));
  return {
    name: field.name_ar,
    point: finite(lat) && finite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon } : null,
    bounds: bounds && bounds[0] < bounds[2] && bounds[1] < bounds[3] ? bounds : null,
  };
}

export async function weatherStatus(r: Request) {
  type Status = { scope: string; ttl_seconds: number };
  const data = await request(r, 'read', (config) =>
    kongApi.get<Status>('/api/v1/automation/weather/status', config),
  );
  requireProof(
    ['tenant', 'platform'].includes(data.scope) && finite(data.ttl_seconds) && data.ttl_seconds > 0,
  );
  return `صلاحية بيانات الطقس المخزّنة في الخدمة ${data.ttl_seconds} ثانية. راجع القراءة للتأكد من توفرها للحقل.`;
}

export async function registerWeather(r: Request, point: Position) {
  type Registration = Position & { registered: boolean; field_id: string };
  const data = await request(r, 'register', (config) =>
    kongApi.post<Registration>('/api/v1/automation/weather/register', null, {
      ...config,
      params: { ...point, field_id: r.fieldId },
    }),
  );
  requireProof(
    data.registered === true &&
      data.field_id === r.fieldId &&
      data.lat === point.lat &&
      data.lon === point.lon,
  );
  return 'تأكد تسجيل موقع الحقل. قد تتأخر القراءة حتى دورة الطقس التالية.';
}

export async function weatherReading(r: Request, point: Position) {
  type Cached = Position & {
    found: boolean;
    is_stale: boolean;
    observed_at?: string;
    data?: { temperature_c?: number; humidity_pct?: number };
  };
  const data = await request(r, 'read', (config) =>
    kongApi.get<Cached>('/api/v1/automation/weather/cached', {
      ...config,
      params: point,
    }),
  );
  // The cache identifies cells rounded to three decimal places, not individual farms.
  requireProof(
    data.found === true &&
      finite(data.lat) &&
      finite(data.lon) &&
      typeof data.is_stale === 'boolean' &&
      Math.abs(data.lat - point.lat) <= 0.000500001 &&
      Math.abs(data.lon - point.lon) <= 0.000500001,
  );
  const temp = data.data?.temperature_c,
    humidity = data.data?.humidity_pct;
  return [
    data.is_stale ? 'قراءة قديمة' : 'قراءة مخزّنة',
    nonempty(data.observed_at) ? data.observed_at : 'وقت الرصد غير متاح',
    finite(temp) ? `الحرارة ${temp} °م` : 'الحرارة غير متاحة',
    finite(humidity) ? `الرطوبة ${humidity}%` : 'الرطوبة غير متاحة',
  ].join(' · ');
}

export async function registerImagery(r: Request, bbox: Bounds) {
  type Registration = { registered: boolean; field_id: string; bbox: number[] };
  const data = await request(r, 'register', (config) =>
    kongApi.post<Registration>(
      '/api/v1/automation/imagery/register-field',
      { field_id: r.fieldId, bbox },
      config,
    ),
  );
  requireProof(
    data.registered === true &&
      data.field_id === r.fieldId &&
      Array.isArray(data.bbox) &&
      data.bbox.length === 4 &&
      bbox.every((x, i) => data.bbox[i] === x),
  );
  return 'أكد الخادم حفظ حدود الحقل لمتابعة الصور. ظهور مشهد جديد يتوقف على دورة الفحص.';
}

export async function imageryStatus(r: Request) {
  type Row = {
    field_id: string;
    last_image_date?: string;
    last_checked_at?: string;
    check_errors: number;
  };
  type Status = { scope: string; fields: Row[] };
  const data = await request(r, 'read', (config) =>
    kongApi.get<Status>('/api/v1/automation/imagery/status', config),
  );
  requireProof(['tenant', 'platform'].includes(data.scope) && Array.isArray(data.fields));
  const rows = data.fields.filter((row) => row?.field_id === r.fieldId);
  if (!rows.length) return 'لم يظهر الحقل في متابعات الصور الحالية.';
  const row = rows[0];
  requireProof(rows.length === 1 && Number.isSafeInteger(row.check_errors) && row.check_errors >= 0);
  return [
    nonempty(row.last_checked_at) ? `آخر فحص ${row.last_checked_at}` : 'لا يوجد فحص مسجّل',
    nonempty(row.last_image_date) ? `آخر صورة ${row.last_image_date}` : 'لا توجد صورة مؤرخة',
    `أخطاء الفحص ${row.check_errors}`,
  ].join(' · ');
}

export async function cameraDescription(r: Request, camera: Camera, persist = false) {
  type Receipt = {
    camera: Camera & { field_id: string };
    ml_auto_detection: boolean;
    persisted?: boolean;
    tenant_id?: string;
    device_id?: string;
    device_type?: string;
  };
  const data = await request(r, 'camera', (config) =>
    kongApi.post<Receipt>(
      '/api/v1/cameras/register',
      { ...camera, field_id: r.fieldId, ...(persist ? { persist: true } : {}) },
      config,
    ),
  );
  requireProof(
    data.ml_auto_detection === false &&
      data.camera?.field_id === r.fieldId &&
      data.camera.camera_id === camera.camera_id &&
      data.camera.camera_type === camera.camera_type &&
      data.camera.name_ar === camera.name_ar &&
      (data.camera.capture_interval_min ?? undefined) === camera.capture_interval_min,
  );
  if (persist) {
    requireProof(
      data.persisted === true &&
        data.tenant_id === r.login.scope &&
        data.device_type === 'camera' &&
        nonempty(data.device_id) &&
        /^dev_[0-9a-f]{12}$/.test(data.device_id),
    );
    return `تأكد تسجيل الكاميرا ${camera.name_ar} في سجل الأجهزة بالمعرّف ${data.device_id}. لم يُفحص الاتصال بها.`;
  }
  requireProof(data.persisted !== true);
  return `أعاد الخادم وصف ${camera.name_ar} (${camera.camera_id}). لا يثبت الرد حفظًا دائمًا أو اتصالًا بالكاميرا.`;
}

type Candidate = {
  approval_state: string;
  submitted: boolean;
  persisted: boolean;
  authoritative: boolean;
  candidate_lineage_id: string;
  candidate: {
    field_id: string;
    season_id: string;
    candidate_lineage_id: string;
    evidence: { accumulated_gdd: number };
  };
  limitations: string[];
};
export async function previewCrop(r: Request, scenario: Scenario & { forecast: CropDay[] }) {
  const { season_id, crop, growth_stage, forecast, taw_mm, raw_fraction, initial_depletion_mm } = scenario;
  requireProof(finite(initial_depletion_mm));
  const response = await request(r, 'irrigation', (config) =>
    kongApi.post<Candidate>(
      '/api/v1/crop-twin/decision-candidate',
      {
        field_id: r.fieldId,
        season_id,
        crop,
        stage: growth_stage,
        forecast,
        soil: { taw_mm, raw_fraction },
        management: { initial_depletion_mm, auto_irrigate: false },
        submit: false,
      },
      config,
    ),
  );
  const candidate = response.candidate;
  requireProof(
    response.approval_state === 'preview' &&
      response.submitted === false &&
      response.persisted === false &&
      response.authoritative === false &&
      candidate?.field_id === r.fieldId &&
      candidate.season_id === season_id &&
      nonempty(response.candidate_lineage_id) &&
      candidate.candidate_lineage_id === response.candidate_lineage_id &&
      finite(candidate.evidence?.accumulated_gdd) &&
      Array.isArray(response.limitations) &&
      response.limitations.every(nonempty),
  );
  return [
    `معاينة مرشح المحصول دون إرسال أو اعتماد · ${candidate.candidate_lineage_id}`,
    `درجات النمو المتراكمة ${candidate.evidence.accumulated_gdd}`,
    ...response.limitations,
  ].join(' · ');
}

type Simulation = {
  status?: string;
  reason?: string;
  mode: string;
  depletion_source?: string;
  execution_allowed?: boolean;
  applied_water_status?: string;
  emit?: { status: string };
  decision: {
    tenant_id: string;
    field_id: string;
    season_id: string;
    execution_allowed: boolean;
    decision: string;
    first_action_depth_mm: number;
    horizon_total_irrigation_mm: number;
    notes_ar?: string[];
  };
};
export async function simulateWater(r: Request, scenario: Scenario, source: 'ledger' | 'manual') {
  const payload = { ...scenario, field_id: r.fieldId, submit: false };
  if (source === 'manual') requireProof(finite(payload.initial_depletion_mm));
  else delete payload.initial_depletion_mm;
  const result = await request(r, 'irrigation', (config) =>
    source === 'ledger'
      ? kongApi.post<Simulation>('/api/v1/irrigation/mpc/plan', payload, config)
      : kongApi.post<Simulation>('/api/v1/irrigation/mpc/simulate', payload, config),
  );
  if (result.status === 'blocked')
    throw new ToolProblem(
      result.reason === 'no_ground_truth_depletion'
        ? 'لم يتوفر استنزاف مسجل في دفتر الماء. استخدم المحاكاة اليدوية مع قيمة موثقة.'
        : 'حجب الخادم المحاكاة.',
    );
  const d = result.decision;
  requireProof(
    result.mode === 'simulation' &&
      d?.tenant_id === r.login.scope &&
      d.field_id === r.fieldId &&
      d.season_id === scenario.season_id &&
      d.execution_allowed === false &&
      (source === 'ledger'
        ? result.depletion_source === 'water_ledger' && result.execution_allowed === false
        : result.emit?.status === 'not_applicable_simulation') &&
      ['irrigate', 'hold'].includes(d.decision) &&
      finite(d.first_action_depth_mm) &&
      finite(d.horizon_total_irrigation_mm),
  );
  const notes = Array.isArray(d.notes_ar) ? d.notes_ar.filter(nonempty) : [];
  return [
    source === 'ledger' ? 'محاكاة باستنزاف الدفتر' : 'محاكاة باستنزاف يدوي',
    d.decision === 'hold' ? 'تأجيل الري' : 'ري افتراضي',
    `اليوم الأول ${d.first_action_depth_mm} مم`,
    `الإجمالي ${d.horizon_total_irrigation_mm} مم`,
    ...(nonempty(result.applied_water_status) ? [`حالة الماء ${result.applied_water_status}`] : []),
    ...notes,
  ].join(' · ');
}

export async function reconcileRun(r: Request, runId: string) {
  if (!/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/.test(runId))
    throw new ToolProblem('أدخل معرّف تشغيل صحيحًا بصيغة UUID.');
  type Booking = {
    status: string;
    run_id: string;
    field_id: string;
    ledger_date: string;
    applied_depth_mm: number;
    ledger_booked: boolean;
    reconciled: boolean;
    idempotent_replay?: boolean;
  };
  const data = await request(r, 'irrigation', (config) =>
    kongApi.post<Booking>(
      '/api/v1/irrigation/executions/reconcile',
      { run_id: runId, expected_field_id: r.fieldId },
      config,
    ),
  );
  if (data.status === 'blocked')
    throw new ToolProblem('حُجبت المطابقة. تحقّق من معرّف التشغيل والحقل وتوفر القياسات والإيصالات.');
  requireProof(data.run_id === runId && data.field_id === r.fieldId);
  if (data.status === 'persisted' && data.ledger_booked === false)
    throw new ToolProblem('حُفظ القياس ولم يُقيد في دفتر الماء. راجع كفاءة التطبيق وحالة الدفتر.');
  requireProof(
    data.status === 'reconciled' &&
      data.ledger_booked === true &&
      data.reconciled === true &&
      nonempty(data.ledger_date) &&
      finite(data.applied_depth_mm),
  );
  return [
    data.idempotent_replay ? 'قيد مطابق محفوظ سابقًا' : 'تأكد القيد في دفتر الماء',
    data.ledger_date,
    `الماء المطبق ${data.applied_depth_mm} مم`,
    runId,
  ].join(' · ');
}

type WeatherAlert = {
  alert_type: string;
  severity: keyof typeof alertLevels;
  title_ar: string;
  message_ar: string;
};
type AlertSettings = Position & { min_severity: WeatherAlert['severity']; hours: string };
type AlertParameters = AlertSettings & { field_id: string; model: 'best_match' };
export type WeatherReview = {
  login: InspectionScope;
  parameters: AlertParameters;
  rows: WeatherAlert[];
  digest: string;
  evidence: { model: string; rules_version: string; sample_digest: string; is_stale: boolean };
  freshness: { observation_age_seconds: number | null; fetch_age_seconds: number | null };
};
const isDigest = (text: unknown): text is string => typeof text === 'string' && /^[0-9a-f]{64}$/.test(text);
const alertLevels = { info: 0, watch: 1, warning: 2, critical: 3 };

function validAlert(row: WeatherAlert, settings: AlertSettings) {
  return (
    nonempty(row?.alert_type) &&
    nonempty(row.title_ar) &&
    nonempty(row.message_ar) &&
    Object.prototype.hasOwnProperty.call(alertLevels, row.severity) &&
    alertLevels[row.severity] >= alertLevels[settings.min_severity]
  );
}

function alertParameters(r: Request, settings: AlertSettings): AlertParameters {
  const { lat, lon, hours, min_severity } = settings;
  requireProof(
    finite(lat) &&
      finite(lon) &&
      ['0,1,3,6', '0,1,3,6,12,24', '0,1,3,6,12,24,48'].includes(hours) &&
      Object.prototype.hasOwnProperty.call(alertLevels, min_severity),
  );
  return { field_id: r.fieldId, lat, lon, model: 'best_match', hours, min_severity };
}

export async function previewWeatherAlerts(r: Request, settings: AlertSettings): Promise<WeatherReview> {
  const parameters = alertParameters(r, settings);
  type Preview = Pick<WeatherReview, 'evidence' | 'freshness'> & { dry_run: boolean; created: boolean; would_notify: WeatherAlert[]; preview_digest: string };
  const data = await request(r, 'register', (config) =>
    kongApi.post<Preview>('/api/v1/weather/alerts/notify', { ...parameters, dry_run: true }, config),
  );
  requireProof(
    data.dry_run === true &&
      data.created === false &&
      isDigest(data.preview_digest) &&
      isDigest(data.evidence?.sample_digest) &&
      nonempty(data.evidence.rules_version) &&
      nonempty(data.evidence.model) &&
      typeof data.evidence.is_stale === 'boolean' &&
      (data.freshness?.observation_age_seconds === null || finite(data.freshness?.observation_age_seconds)) &&
      (data.freshness?.fetch_age_seconds === null || finite(data.freshness?.fetch_age_seconds)) &&
      Array.isArray(data.would_notify) &&
      data.would_notify.every((row) => validAlert(row, settings)),
  );
  return {
    login: r.login,
    parameters,
    rows: data.would_notify,
    digest: data.preview_digest,
    evidence: data.evidence,
    freshness: data.freshness,
  };
}

export async function createWeatherAlerts(r: Request, settings: AlertSettings, review: WeatherReview) {
  const parameters = alertParameters(r, settings);
  requireProof(
    isDigest(review.digest) &&
      review.rows.length > 0 &&
      JSON.stringify(parameters) === JSON.stringify(review.parameters) &&
      r.login.token === review.login.token &&
      r.login.authScope === review.login.authScope &&
      JSON.stringify(r.login.session) === JSON.stringify(review.login.session),
  );
  // Coordinates can change in another tab after review. The server separately checks the reviewed rows.
  const { point } = await toolField(r);
  if (!point || point.lat !== parameters.lat || point.lon !== parameters.lon) {
    throw new ToolProblem('تغيّر موقع الحقل. أعد فتح الأدوات وعاين التنبيهات من جديد.');
  }
  type Receipt = { created: boolean; reviewed: boolean; preview_digest: string; notified: number; alerts: (WeatherAlert & { alert_id: string })[] };
  const data = await request(r, 'register', (config) =>
    kongApi.post<Receipt>(
      '/api/v1/weather/alerts/notify',
      { ...parameters, dry_run: false, expected_preview_digest: review.digest },
      config,
    ),
  );
  requireProof(
    data.created === true &&
      data.reviewed === true &&
      data.preview_digest === review.digest &&
      Array.isArray(data.alerts) &&
      data.notified === data.alerts.length &&
      data.notified <= review.rows.length &&
      data.alerts.every(
        (item) =>
          nonempty(item?.alert_id) &&
          review.rows.some(
            (row) =>
              row.alert_type === item.alert_type &&
              row.severity === item.severity &&
              row.title_ar === item.title_ar &&
              row.message_ar === item.message_ar,
          ),
      ) &&
      new Set(data.alerts.map((row) => row.alert_id)).size === data.notified,
  );
  return data.notified === 0
    ? 'لم يُنشئ الخادم تنبيهات جديدة. قد توجد تنبيهات نشطة مماثلة.'
    : `أُنشئ ${data.notified} من التنبيهات في سجل الحقل. لا يثبت التسجيل وصول الإشعار للمستلم.`;
}
