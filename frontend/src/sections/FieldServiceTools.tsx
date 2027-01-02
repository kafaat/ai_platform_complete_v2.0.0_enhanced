import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { QK, useSeasons } from '../hooks/useApi';
import { OpenMeteoAttribution } from '../components/OpenMeteoAttribution';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { requiredNumber } from '../lib/typedNumber';
import {
  ToolProblem,
  createWeatherAlerts,
  previewWeatherAlerts,
  type WeatherReview,
  cameraDescription,
  type Camera,
  imageryStatus,
  previewCrop,
  reconcileRun,
  registerImagery,
  registerWeather,
  simulateWater,
  toolAccess,
  toolField,
  weatherReading,
  weatherStatus,
} from '../services/api/fieldServiceTools';

type Context = { fieldId: string; login: InspectionScope };
const button =
  'rounded-lg border border-sahool-border px-3 py-2 text-sm font-medium disabled:opacity-50 hover:underline';
const input = 'mt-1 block w-full rounded-lg border border-sahool-border bg-sahool-surface px-3 py-2';
const grid = 'grid gap-3 sm:grid-cols-2';
const card = 'min-w-0 rounded-xl border border-sahool-border p-4';
const heading = 'cursor-pointer font-semibold';

function failure(error: unknown) {
  if (error instanceof ToolProblem) return error.message;
  const response = (error as { response?: { status?: number; data?: { found?: boolean } } })?.response;
  switch (response?.status) {
    case 401:
    case 403:
      return 'تحقق من صلاحية الحساب وإعدادات الخدمة.';
    case 404:
      return response.data?.found === false
        ? 'لا توجد قراءة مخزّنة لهذا الموقع بعد.'
        : 'لم يُعثر على المورد في نطاق هذا الحساب.';
    case 409:
      return 'تعارضت البيانات مع سجل قائم. راجع السجل قبل المحاولة مجددًا.';
    case 400:
    case 422:
      return 'راجع القيم المدخلة واكتمال أدلة الحقل والموسم.';
    default:
      return 'تعذّر التأكد من النتيجة. راجع السجل قبل إعادة أي عملية حفظ.';
  }
}

function Action({
  ctx,
  title,
  children,
  run,
  disabled = false,
}: {
  ctx: Context;
  title: string;
  children?: ReactNode;
  disabled?: boolean;
  run: (request: Context & { signal: AbortSignal }, data: FormData) => Promise<string>;
}) {
  const pending = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState<{ text: string; error: boolean }>();
  useEffect(() => () => pending.current?.abort(), []);
  async function submit(form: HTMLFormElement) {
    if (pending.current || disabled) return;
    const data = new FormData(form);
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setAnswer(undefined);
    try {
      const text = await run({ ...ctx, signal: controller.signal }, data);
      if (!controller.signal.aborted && inspectionSessionMatches(ctx.login))
        setAnswer({ text, error: false });
    } catch (error) {
      if (!controller.signal.aborted && inspectionSessionMatches(ctx.login))
        setAnswer({ text: failure(error), error: true });
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        if (!controller.signal.aborted) setBusy(false);
      }
    }
  }
  return (
    <form
      className="mt-3 min-w-0"
      aria-label={title}
      onChange={() => setAnswer(undefined)}
      onSubmit={(e) => {
        e.preventDefault();
        void submit(e.currentTarget);
      }}
    >
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        {children}
        <button type="submit" className={button} disabled={disabled}>
          {busy ? 'جارٍ التحقق…' : title}
        </button>
      </fieldset>
      {answer && (
        <p role={answer.error ? 'alert' : 'status'} className="mt-2 break-words">
          {answer.text}
        </p>
      )}
    </form>
  );
}

function Tracking({ ctx, field }: { ctx: Context; field: Awaited<ReturnType<typeof toolField>> }) {
  const { point, bounds } = field;
  const { register } = toolAccess(ctx.login);
  return (
    <div className={grid}>
      <section className={card}>
        <h4 className="font-semibold">متابعة الطقس</h4>
        <Action ctx={ctx} title="عرض سياسة تخزين الطقس" run={weatherStatus} />
        {point ? (
          <>
            <p className="mt-3">
              موقع الحقل{' '}
              <bdi>
                {point.lat}, {point.lon}
              </bdi>
            </p>
            <Action ctx={ctx} title="قراءة الطقس المخزّن" run={(r) => weatherReading(r, point)} />
            {register && <WeatherNotifications ctx={ctx} point={point} />}
            <OpenMeteoAttribution className="mt-2 block text-xs" />
            {register && (
              <Action ctx={ctx} title="تسجيل موقع الحقل للمتابعة" run={(r) => registerWeather(r, point)} />
            )}
          </>
        ) : (
          <p className="mt-2">أكمل إحداثيات الحقل لربط الطقس.</p>
        )}
      </section>
      <section className={card}>
        <h4 className="font-semibold">متابعة صور الأقمار</h4>
        <Action ctx={ctx} title="حالة صور الحقل" run={imageryStatus} />
        {bounds ? (
          <>
            <p className="mt-3">
              غرب وجنوب وشرق وشمال الحقل <bdi>{bounds.join(', ')}</bdi>
            </p>
            {register && (
              <Action ctx={ctx} title="تسجيل حدود الحقل للمتابعة" run={(r) => registerImagery(r, bounds)} />
            )}
          </>
        ) : (
          <p className="mt-2">احفظ حدود الحقل على الخريطة لتسجيل المتابعة.</p>
        )}
      </section>
    </div>
  );
}

const value = (data: FormData, name: string) => String(data.get(name) ?? '').trim();
function number(data: FormData, name: string, label: string, min = 0, max = Number.MAX_SAFE_INTEGER) {
  let result: number;
  try {
    result = requiredNumber(label, value(data, name));
  } catch {
    throw new ToolProblem(`أدخل قيمة عددية في خانة ${label}.`);
  }
  if (result < min || result > max) throw new ToolProblem(`راجع نطاق ${label}.`);
  return result;
}
function Numeric({ name, label }: { name: string; label: string }) {
  return (
    <label>
      {label}
      <input className={input} required name={name} inputMode="decimal" dir="ltr" maxLength={30} />
    </label>
  );
}

function CameraForm({ ctx }: { ctx: Context }) {
  const [type, setType] = useState('fixed');
  const [review, setReview] = useState<{ camera: Camera; ctx: Context }>();
  const [approved, approve] = useState(false);
  const [saved, setSaved] = useState(false);
  const cache = useQueryClient();
  function reset() {
    setReview(undefined);
    approve(false);
    setSaved(false);
  }
  return (
    <details className={card}>
      <summary className={heading}>تعريف كاميرا للحقل</summary>
      <p className="mt-2">
        يتحقق الخادم من بيانات الكاميرا ويعيد وصفها. لا يبدأ بثًا أو التقاطًا أو تشخيصًا آليًا.
      </p>
      <Action
        ctx={ctx}
        title={review ? 'حفظ الكاميرا في سجل الأجهزة' : 'التحقق من بيانات الكاميرا'}
        disabled={saved || Boolean(review && !approved)}
        run={async (r, data) => {
          const camera_id = value(data, 'camera'),
            name_ar = value(data, 'name');
          if (!camera_id || !name_ar || !(type === 'fixed' || type === 'timelapse' || type === 'mobile'))
            throw new ToolProblem('أكمل معرّف الكاميرا واسمها ونوعها.');
          const interval = type === 'timelapse' ? number(data, 'interval', 'الفاصل بالدقائق', 1) : undefined;
          if (interval !== undefined && !Number.isSafeInteger(interval))
            throw new ToolProblem('اكتب عددًا صحيحًا من الدقائق.');
          const camera: Camera = {
            camera_id,
            name_ar,
            camera_type: type,
            ...(interval ? { capture_interval_min: interval } : {}),
          };
          if (!review) {
            const description = await cameraDescription(r, camera);
            if (!r.signal.aborted) setReview({ camera, ctx });
            return description;
          }
          if (
            !approved ||
            review.ctx.fieldId !== ctx.fieldId ||
            !inspectionSessionMatches(review.ctx.login) ||
            JSON.stringify(review.camera) !== JSON.stringify(camera)
          ) {
            reset();
            throw new ToolProblem('تغيّرت بيانات التسجيل. تحقّق من وصف الكاميرا مجددًا.');
          }
          reset();
          const receipt = await cameraDescription(r, camera, true);
          if (!r.signal.aborted) {
            setSaved(true);
            void cache.invalidateQueries({ queryKey: QK.devices(ctx.login.scope) });
          }
          return receipt;
        }}
      >
        <div className={grid} onChange={reset}>
          <label>
            معرّف الكاميرا
            <input className={input} required maxLength={64} name="camera" dir="ltr" />
          </label>
          <label>
            اسم الكاميرا
            <input className={input} required maxLength={120} name="name" />
          </label>
          <label>
            نوع الكاميرا
            <select className={input} value={type} onChange={(e) => setType(e.target.value)}>
              <option value="fixed">ثابتة</option>
              <option value="mobile">محمولة</option>
              <option value="timelapse">لقطات دورية</option>
            </select>
          </label>
          {type === 'timelapse' && <Numeric name="interval" label="الفاصل بالدقائق" />}
        </div>
        {review && (
          <label className="flex items-start gap-2">
            <input type="checkbox" checked={approved} onChange={(e) => approve(e.target.checked)} />
            أوافق على حفظ الكاميرا {review.camera.camera_id} في سجل أجهزة الحقل {ctx.fieldId}.
          </label>
        )}
      </Action>
    </details>
  );
}

function ScenarioForm({ ctx }: { ctx: Context }) {
  const seasons = useSeasons(ctx.fieldId);
  const [selection, select] = useState('');
  const [mode, setMode] = useState('ledger');
  const [days, setDays] = useState(1);
  const options =
    seasons.isError || seasons.isPlaceholderData || seasons.isPaused
      ? []
      : (seasons.data ?? [])
          .filter(
            (s) =>
              s.field_id === ctx.fieldId &&
              (!s.tenant_id || s.tenant_id === ctx.login.scope) &&
              s.status === 'active' &&
              s.season_id &&
              Array.isArray(s.crops),
          )
          .flatMap((s) =>
            s.crops
              .filter((c) => typeof c === 'string' && c.trim())
              .map((crop) => ({
                id: JSON.stringify([s.season_id, crop]),
                season_id: s.season_id,
                crop,
              })),
          );
  const chosen = options.find((s) => s.id === selection);
  const preview = mode === 'crop';
  const ledger = mode === 'ledger';
  const title = preview
    ? 'معاينة مرشح المحصول'
    : ledger
      ? 'حساب خطة افتراضية من الدفتر'
      : 'محاكاة الري يدويًا';
  return (
    <details className={card}>
      <summary className={heading}>سيناريوهات الري ومرشح المحصول</summary>
      <p className="mt-2">
        النتائج للمعاينة فقط. لا ينشئ الحساب طلب اعتماد أو أمر ري. اكتب التوقعات اليومية بالترتيب من اليوم
        الأول.
      </p>
      {seasons.isLoading ? (
        <p>جارٍ تحميل المواسم…</p>
      ) : seasons.isError ? (
        <button type="button" className={button} onClick={() => void seasons.refetch()}>
          إعادة تحميل المواسم
        </button>
      ) : !options.length ? (
        <p>يلزم موسم نشط بمحصول مسجّل لهذا الحقل.</p>
      ) : (
        <>
          <label className="mt-3 block">
            الموسم والمحصول
            <select className={input} value={chosen?.id ?? ''} onChange={(e) => select(e.target.value)}>
              <option value="">اختر الموسم والمحصول</option>
              {options.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.crop} · {o.season_id}
                </option>
              ))}
            </select>
          </label>
          {chosen && (
            <Action
              key={chosen.id}
              ctx={ctx}
              title={title}
              run={(r, data) => {
                const taw_mm = number(data, 'taw', 'الماء الكلي المتاح', Number.MIN_VALUE);
                const raw_fraction = number(data, 'fraction', 'نسبة الاستنزاف المسموح', Number.MIN_VALUE, 1);
                const growth_stage = value(data, 'stage');
                if (!growth_stage) throw new ToolProblem('اختر مرحلة النمو.');
                const scenario = {
                  season_id: chosen.season_id,
                  crop: chosen.crop,
                  growth_stage,
                  taw_mm,
                  raw_fraction,
                  ...(!ledger
                    ? {
                        initial_depletion_mm: number(data, 'depletion', 'الاستنزاف الابتدائي', 0, taw_mm),
                      }
                    : {}),
                };
                const forecast = Array.from({ length: days }, (_, i) => ({
                  et0_mm: number(data, 'et' + i, 'البخر والنتح المرجعي'),
                  kc: number(data, 'kc' + i, 'معامل المحصول'),
                  rain_mm: number(data, 'rain' + i, 'المطر'),
                  runoff_mm: number(data, 'runoff' + i, 'الجريان السطحي'),
                }));
                if (!preview)
                  return simulateWater(r, { ...scenario, forecast }, ledger ? 'ledger' : 'manual');
                const cropDays = forecast.map((day, i) => {
                  const t_min_c = number(data, 'min' + i, 'الحرارة الصغرى', -Number.MAX_SAFE_INTEGER);
                  const t_max_c = number(data, 'max' + i, 'الحرارة العظمى', t_min_c);
                  return {
                    ...day,
                    t_min_c,
                    t_max_c,
                    irrigation_mm: number(data, 'water' + i, 'الري في السيناريو'),
                  };
                });
                return previewCrop(r, { ...scenario, forecast: cropDays });
              }}
            >
              <div className={grid}>
                <label>
                  نوع الحساب
                  <select className={input} value={mode} onChange={(e) => setMode(e.target.value)}>
                    <option value="ledger">خطة MPC باستنزاف دفتر الماء</option>
                    <option value="manual">محاكاة MPC باستنزاف يدوي</option>
                    <option value="crop">معاينة مرشح توأم المحصول</option>
                  </select>
                </label>
                <label>
                  مرحلة النمو
                  <select name="stage" className={input} defaultValue="" required>
                    <option value="">اختر المرحلة</option>
                    <option value="initial">البداية</option>
                    <option value="development">التطور</option>
                    <option value="mid">منتصف الموسم</option>
                    <option value="late">نهاية الموسم</option>
                  </select>
                </label>
                <Numeric name="taw" label="الماء الكلي المتاح TAW (مم)" />
                <Numeric name="fraction" label="نسبة الاستنزاف المسموح (أكبر من 0 وحتى 1)" />
                {!ledger && <Numeric name="depletion" label="الاستنزاف الابتدائي (مم)" />}
                <label>
                  عدد أيام التوقع
                  <select className={input} value={days} onChange={(e) => setDays(Number(e.target.value))}>
                    {Array.from({ length: 14 }, (_, i) => (
                      <option key={i} value={i + 1}>
                        {i + 1}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {Array.from({ length: days }, (_, i) => (
                <fieldset key={i} className={card}>
                  <legend>اليوم {i + 1}</legend>
                  <div className={grid}>
                    <Numeric name={'et' + i} label="البخر والنتح المرجعي ET₀ (مم)" />
                    <Numeric name={'kc' + i} label="معامل المحصول Kc" />
                    <Numeric name={'rain' + i} label="المطر (مم)" />
                    <Numeric name={'runoff' + i} label="الجريان السطحي (مم)" />
                    {preview && (
                      <>
                        <Numeric name={'min' + i} label="الحرارة الصغرى (°م)" />
                        <Numeric name={'max' + i} label="الحرارة العظمى (°م)" />
                        <Numeric name={'water' + i} label="الري في السيناريو (مم)" />
                      </>
                    )}
                  </div>
                </fieldset>
              ))}
            </Action>
          )}
        </>
      )}
    </details>
  );
}

function Reconcile({ ctx }: { ctx: Context }) {
  const [id, setId] = useState('');
  const [accepted, accept] = useState(false);
  return (
    <details className={card}>
      <summary className={heading}>مطابقة تشغيل سابق مع دفتر الماء</summary>
      <p className="mt-2">
        تستخدم المطابقة الإيصالات والقياسات المحفوظة وقد تسجّل الماء في الدفتر. لا ترسل أمرًا إلى صمام أو
        مضخة.
      </p>
      <Action
        ctx={ctx}
        title="مطابقة التشغيل وقيد الماء المتحقق"
        disabled={!id.trim() || !accepted || !ctx.fieldId}
        run={(r) => reconcileRun(r, id.trim().toLowerCase())}
      >
        <label className="block">
          معرّف التشغيل UUID
          <input
            dir="ltr"
            required
            maxLength={36}
            className={input}
            value={id}
            onChange={(e) => {
              setId(e.target.value);
              accept(false);
            }}
          />
        </label>
        <label className="flex items-start gap-2">
          <input type="checkbox" required checked={accepted} onChange={(e) => accept(e.target.checked)} />
          تحققت من أن هذا التشغيل يخص الحقل {ctx.fieldId} وأوافق على قيد القياس المتحقق.
        </label>
      </Action>
    </details>
  );
}

function FieldServices({ ctx }: { ctx: Context }) {
  const record = useQuery({
    queryKey: ['field-service-tools', ctx.login.session, ctx.fieldId],
    queryFn: ({ signal }) => toolField({ ...ctx, signal }),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });
  if (record.isLoading) return <p>جارٍ التحقق من بيانات الحقل…</p>;
  if (record.isError || !record.data || record.isPlaceholderData || record.isPaused)
    return (
      <div>
        <p role="alert">تعذّر التحقق من صلاحية الوصول إلى الحقل.</p>
        <button type="button" className={button} onClick={() => void record.refetch()}>
          إعادة التحقق
        </button>
      </div>
    );
  const access = toolAccess(ctx.login);
  return (
    <section className="space-y-3 text-sm text-sahool-text" dir="rtl" aria-label="خدمات الحقل">
      <h3 className="text-base font-bold">
        {record.data.name} · <bdi>{ctx.fieldId}</bdi>
      </h3>
      <Tracking key={JSON.stringify(record.data)} ctx={ctx} field={record.data} />
      {access.camera && <CameraForm ctx={ctx} />}
      {access.irrigation && (
        <>
          <ScenarioForm ctx={ctx} />
          <Reconcile ctx={ctx} />
        </>
      )}
    </section>
  );
}

export default function FieldServiceTools({ fieldId }: { fieldId: string }) {
  const login = inspectionScope(
    useAuthSessionQueryIdentity(),
    useAuthStore((s) => s.token),
  );
  if (!login) return <p>يلزم تسجيل الدخول لعرض خدمات الحقل.</p>;
  if (!fieldId.trim()) return <p>اختر حقلًا لعرض خدماته.</p>;
  return <FieldServices key={JSON.stringify([login.session, fieldId])} ctx={{ login, fieldId }} />;
}

const severities = { info: 'معلوماتي', watch: 'مراقبة', warning: 'تحذير', critical: 'حرج' };
function WeatherNotifications({ ctx, point }: { ctx: Context; point: { lat: number; lon: number } }) {
  const cache = useQueryClient();
  const [severity, setSeverity] = useState<keyof typeof severities>('warning');
  const [hours, setHours] = useState('0,1,3,6,12,24,48');
  const [review, setReview] = useState<WeatherReview>();
  const [accepted, accept] = useState(false);
  const [working, setWorking] = useState(false);
  const [message, report] = useState<{ text: string; error: boolean }>();
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  function reset() {
    setReview(undefined);
    accept(false);
    report(undefined);
  }
  async function run(write: boolean) {
    if (pending.current || (write && (!review?.rows.length || !accepted))) return;
    const controller = new AbortController();
    const request = { ...ctx, signal: controller.signal };
    const settings = { ...point, min_severity: severity, hours };
    pending.current = controller;
    setWorking(true);
    reset();
    try {
      if (write && review) {
        const text = await createWeatherAlerts(request, settings, review);
        if (!controller.signal.aborted) {
          report({ text, error: false });
          void cache.invalidateQueries({ queryKey: QK.alerts(ctx.login.scope) });
        }
      } else {
        const next = await previewWeatherAlerts(request, settings);
        if (!controller.signal.aborted) setReview(next);
      }
    } catch (error) {
      const status = (error as { response?: { status?: number } })?.response?.status;
      if (!controller.signal.aborted)
        report({
          text: status === 409 ? 'تغيّرت تنبيهات الطقس. راجع معاينة جديدة قبل الحفظ.' : failure(error),
          error: true,
        });
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        if (!controller.signal.aborted) setWorking(false);
      }
    }
  }
  return (
    <details className="mt-3">
      <summary className={heading}>تنبيهات طقس الحقل</summary>
      <fieldset className="mt-2 grid gap-3" disabled={working}>
        <p>تستخدم المعاينة نموذج الطقس الأنسب وإحداثيات الحقل المحفوظة. لا تُنشأ التنبيهات قبل الموافقة.</p>
        <label>
          الحد الأدنى لشدة التنبيه
          <select
            className={input}
            value={severity}
            onChange={(e) => {
              reset();
              setSeverity(e.target.value as keyof typeof severities);
            }}
          >
            {Object.entries(severities).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          أفق متابعة الطقس
          <select
            className={input}
            value={hours}
            onChange={(e) => {
              reset();
              setHours(e.target.value);
            }}
          >
            <option value="0,1,3,6">6 ساعات</option>
            <option value="0,1,3,6,12,24">24 ساعة</option>
            <option value="0,1,3,6,12,24,48">48 ساعة</option>
          </select>
        </label>
        <button type="button" className={button} onClick={() => void run(false)}>
          معاينة تنبيهات الطقس
        </button>
        {review && (
          <p>
            النموذج <bdi>{review.evidence.model}</bdi> · إصدار القواعد <bdi>{review.evidence.rules_version}</bdi>
            {review.evidence.is_stale && <strong> · بيانات قديمة أو احتياطية</strong>}
            {review.freshness.observation_age_seconds == null
              ? ' · وقت الرصد غير متاح'
              : ` · عمر الرصد ${Math.round(review.freshness.observation_age_seconds / 60)} دقيقة`}
            {review.freshness.fetch_age_seconds != null &&
              ` · مضى على الجلب ${Math.round(review.freshness.fetch_age_seconds / 60)} دقيقة`}
          </p>
        )}
        {review &&
          (review.rows.length ? (
            <>
              <ul className="grid gap-2">
                {review.rows.map((row, i) => (
                  <li className={card} key={i}>
                    <strong>
                      {severities[row.severity]} · {row.title_ar}
                    </strong>
                    <p>{row.message_ar}</p>
                  </li>
                ))}
              </ul>
              <label className="flex items-start gap-2">
                <input type="checkbox" checked={accepted} onChange={(e) => accept(e.target.checked)} />
                راجعت التنبيهات وأوافق على تسجيلها وإحالتها للإشعارات للحقل {ctx.fieldId}.
              </label>
              <button type="button" className={button} disabled={!accepted} onClick={() => void run(true)}>
                إنشاء التنبيهات المراجعة
              </button>
            </>
          ) : (
            <p role="status">لا توجد تنبيهات تبلغ الشدة المحددة.</p>
          ))}
        {working && <p role="status">جارٍ التحقق…</p>}
        {message && <p role={message.error ? 'alert' : 'status'}>{message.text}</p>}
      </fieldset>
    </details>
  );
}
