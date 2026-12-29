import { useEffect, useRef, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { T } from '../components/ds';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { useSelectedField } from '../hooks/useSelectedField';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';
import { inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { western } from '../lib/sessionRequests';
import { lonLatToTile } from '../lib/districtsWeather';
import type { FieldOption } from '../lib/fields';
import {
  stacStandards,
  stacFilters,
  indexCollection,
  ogcLanding,
  ogcField,
  rankedScenes,
  processingPlan,
  fieldMosaic,
  tileInfo,
  tileImage,
  exportGeometry,
  registerImage,
  lockField,
  releaseField,
  saveDraft,
  editHistory,
  boundaryPlan,
  boundaryPreview,
  summarizeZones,
  prescription,
  yieldStability,
  profitability,
  twinPreview,
  type Draft,
  type GisRequest,
  type Scene,
} from '../services/api/gisWorkspace';

type Scope = { login: InspectionScope; field: FieldOption; farm: string };
const input = 'block w-full min-w-0 rounded-lg border bg-transparent px-3 py-2 mt-1';
const row = 'flex flex-wrap items-end gap-2';
const grid = 'grid gap-3 sm:grid-cols-2 lg:grid-cols-3';
class InputProblem extends Error {}

function decimal(raw: string, min = 0, max = Number.MAX_SAFE_INTEGER) {
  const value = western(raw);
  const number = Number(value);
  if (!/^-?(?:\d+\.?\d*|\.\d+)$/.test(value) || !Number.isFinite(number) || number < min || number > max)
    throw new InputProblem('راجع القيم العددية والوحدات. لا تترك قيمة مطلوبة فارغة.');
  return number;
}
function series(raw: string, minimum = 1, signed = false) {
  const values = raw.split(/[,،]/).map((s) => decimal(s, signed ? -Number.MAX_SAFE_INTEGER : 0));
  if (values.length < minimum || values.length > 1000)
    throw new InputProblem('تحقق من عدد القراءات وأدخل قيمة لكل منطقة.');
  return values;
}
function Button({
  children,
  onClick,
  disabled = false,
}: {
  children: ReactNode;
  onClick: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      className="rounded-lg border px-3 py-2 font-semibold hover:underline disabled:opacity-50"
      style={{ background: T.greenSoft, color: T.greenDark, borderColor: T.line }}
      onClick={onClick}
    >
      {children}
    </button>
  );
}
function Entry({
  label,
  value,
  set,
  type = 'text',
  placeholder,
}: {
  label: string;
  value: string;
  set: (v: string) => void;
  type?: string;
  placeholder?: string;
}) {
  return (
    <label className="min-w-0">
      {label}
      <input
        className={input}
        type={type}
        value={value}
        maxLength={500}
        placeholder={placeholder}
        onChange={(e) => set(e.target.value)}
      />
    </label>
  );
}
function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <details className="min-w-0 rounded-xl border p-3" style={{ background: T.card, borderColor: T.line }}>
      <summary className="cursor-pointer font-bold">{title}</summary>
      <div className="mt-3 grid gap-3">{children}</div>
    </details>
  );
}

type Job = (r: GisRequest) => Promise<ReactNode>;
function useAction({ login, field }: Scope) {
  const inFlight = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<ReactNode>();
  const [error, setError] = useState('');
  useEffect(
    () => () => {
      inFlight.current?.abort();
    },
    [],
  );
  async function run(job: Job) {
    if (inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    setBusy(true);
    setMessage(null);
    setError('');
    try {
      const result = await job({ login, field: field.id, signal: controller.signal });
      if (!controller.signal.aborted) setMessage(result);
    } catch (e) {
      const status = (e as { response?: { status: number } })?.response?.status;
      const body = (e as { response?: { data?: { detail?: string | { detail?: string } } } })?.response?.data;
      const detail = typeof body?.detail === 'string' ? body.detail : body?.detail?.detail;
      if (!controller.signal.aborted)
        setError(
          e instanceof InputProblem
            ? e.message
            : status === 409
              ? detail === 'cog_registration_conflict'
                ? 'الصورة مسجّلة ببيانات مختلفة. حُفظ السجل السابق دون تعديل.'
                : 'القفل غير متاح أو انتهى. أعد الحجز قبل التحرير.'
              : status === 403 || status === 404
                ? 'تحقق من صلاحية الحقل وإعدادات المزرعة وتوفر المورد.'
                : status === 422
                  ? 'تحقق من المدخلات ومن سماح الخادم بمصدر الصورة.'
                  : 'تعذر تأكيد النتيجة. تحقق من الاتصال وحالة العملية قبل تكرارها.',
        );
    } finally {
      if (inFlight.current === controller) {
        inFlight.current = null;
        if (!controller.signal.aborted) setBusy(false);
      }
    }
  }
  const result = error ? (
    <p role="alert" style={{ color: T.danger }}>
      {error}
    </p>
  ) : (
    <div role="status" className="break-words" style={{ color: T.muted }}>
      {busy ? 'جارٍ تنفيذ الطلب…' : message}
    </div>
  );
  return {
    busy,
    result,
    run,
    clear: () => {
      setMessage(null);
      setError('');
    },
  };
}

export function GisWorkspace() {
  const login = inspectionScope(
    useAuthSessionQueryIdentity(),
    useAuthStore((s) => s.token),
  );
  return login ? <FieldTools login={login} /> : null;
}

function FieldTools({ login }: { login: InspectionScope }) {
  const { options, field, setFieldId, isLoading } = useSelectedField();
  const integrations = useFieldIntegrations(field?.id);
  const data = integrations.data;
  const links = data?.links;
  const active =
    links &&
    [links.gis_catalog, links.gis_edit, links.gis_cog, links.gis_analysis, links.gis_export].includes(true);
  return (
    <section
      dir="rtl"
      aria-label="مساحة الحقل"
      className="rounded-xl border p-4 grid gap-3 text-sm"
      style={{ background: T.cream, color: T.ink, borderColor: T.line }}
    >
      <div className="flex flex-wrap justify-between gap-2 items-center">
        <div>
          <h2 className="font-bold text-base">مساحة الحقل</h2>
          <p style={{ color: T.muted }}>تُدار الأدوات من إعدادات المزرعة ضمن «ربط خدمات المزرعة».</p>
        </div>
        <label>
          الحقل النشط
          <select className={input} value={field?.id ?? ''} onChange={(e) => setFieldId(e.target.value)}>
            {options.map((o) => (
              <option key={o.id} value={o.id}>
                {o.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      {!field ? (
        isLoading ? (
          'جارٍ قراءة الحقول…'
        ) : (
          'لا يوجد حقل متاح.'
        )
      ) : !data || data.field_id !== field.id || data.tenant_id !== login.scope ? (
        integrations.isLoading ? (
          'جارٍ قراءة الإعدادات…'
        ) : (
          <Button onClick={() => void integrations.refetch()}>إعادة قراءة إعدادات الحقل</Button>
        )
      ) : !active ? (
        <p>لا توجد أدوات مكانية مفعّلة لهذا الحقل ضمن صلاحياتك.</p>
      ) : (
        <div key={JSON.stringify([login.session, data.farm_id, field.id, links])} className="grid gap-3">
          {links.gis_catalog === true && <Catalog login={login} farm={data.farm_id} field={field} />}
          {links.gis_analysis === true && <Analysis login={login} farm={data.farm_id} field={field} />}
          {links.gis_edit === true && <Editor login={login} farm={data.farm_id} field={field} />}
          {links.gis_cog === true && <Registration login={login} farm={data.farm_id} field={field} />}
          {links.gis_export === true && <Download login={login} farm={data.farm_id} field={field} />}
        </div>
      )}
    </section>
  );
}

function Catalog(scope: Scope) {
  const [index, setIndex] = useState('ndvi');
  const { run, busy, result, clear } = useAction(scope);
  const [indices, setIndices] = useState(['ndvi', 'ndmi', 'ndre', 'savi', 'truecolor', 'evi']);
  function selection() {
    if (!/^[a-zA-Z0-9_-]{1,48}$/.test(index)) throw new InputProblem('أدخل رمز مؤشر صالحًا.');
    return index;
  }
  const [scenes, setScenes] = useState<Scene[]>([]);
  const [raster, setRaster] = useState('');
  const [zoom, setZoom] = useState('14');
  const [tile, setTile] = useState('');
  useEffect(
    () => () => {
      if (tile) URL.revokeObjectURL(tile);
    },
    [tile],
  );
  function clearScenes() {
    setScenes([]);
    setRaster('');
    setTile('');
  }
  async function preview(r: GisRequest) {
    setTile('');
    const info = await tileInfo(r, raster);
    const z = decimal(zoom, info.minzoom, info.maxzoom);
    if (!Number.isInteger(z)) throw new InputProblem('أدخل مستوى تقريب صحيحًا.');
    const box = info.bounds;
    const lon = box?.length === 4 ? (box[0] + box[2]) / 2 : scope.field.lon;
    const lat = box?.length === 4 ? (box[1] + box[3]) / 2 : scope.field.lat;
    if (
      lon == null ||
      lat == null ||
      !Number.isFinite(Number(lon)) ||
      !Number.isFinite(Number(lat)) ||
      Math.abs(lon) > 180 ||
      Math.abs(lat) > 85.0511
    )
      throw new InputProblem('لا تتوفر إحداثيات صالحة لمركز الصورة أو الحقل.');
    const { x, y } = lonLatToTile(Number(lon), Number(lat), z);
    const png = await tileImage(r, raster, z, x, y);
    setTile(URL.createObjectURL(png));
    return 'بلاطة المركز · ' + [z, x, y].join('/');
  }
  return (
    <Panel title="مشاهد الحقل والكتالوج">
      <fieldset className="grid gap-3" disabled={busy}>
        <div className={row}>
          <Button
            onClick={() =>
              run(async (r) => {
                const [standards, filters, ogc] = await Promise.all([
                  stacStandards(r),
                  stacFilters(r),
                  ogcLanding(r),
                ]);
                const advertised = (filters.properties.index_type as { enum?: unknown })?.enum;
                if (Array.isArray(advertised)) {
                  const choices = advertised.filter(
                    (i): i is string => typeof i === 'string' && i !== 'all' && /^[a-zA-Z0-9_-]{1,48}$/.test(i),
                  );
                  if (choices.length) setIndices([...new Set(choices)]);
                }
                return (
                  <>
                    <p>
                      {ogc.title} · {ogc.links.map((l) => l.rel).join('، ')}
                    </p>
                    <p>مرشحات البحث · {Object.keys(filters.properties).join('، ')}</p>
                    <ul dir="ltr" className="break-all">
                      {standards.conformsTo.map((c) => (
                        <li key={c}>{c}</li>
                      ))}
                    </ul>
                  </>
                );
              })
            }
          >
            معايير STAC وخدمات OGC
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const { properties: p, geometry } = await ogcField(r);
                return [
                  p.name,
                  p.crop || '—',
                  (p.area_ha ?? '—') + ' هكتار',
                  geometry?.type ?? 'بلا هندسة',
                ].join(' · ');
              })
            }
          >
            معالم الحقل
          </Button>
        </div>
        <div className={row}>
          <label>
            المؤشر
            <input
              list="gis-catalog-indices"
              className={input}
              value={index}
              dir="ltr"
              maxLength={48}
              onChange={(e) => {
                setIndex(e.target.value);
                clearScenes();
                clear();
              }}
            />
            <datalist id="gis-catalog-indices">
              {indices.map((i) => (
                <option key={i} value={i} />
              ))}
            </datalist>
          </label>
          <Button
            onClick={() =>
              run(async (r) => {
                const c = await indexCollection(r, selection());
                const dates = c.extent.temporal.interval[0];
                return c.title + ' · ' + (dates[0] ? dates.join(' — ') : 'لا توجد مشاهد');
              })
            }
          >
            مجموعة المؤشر
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                clearScenes();
                const list = await rankedScenes(r, selection());
                setScenes(list);
                setRaster(list[0]?.record.id ?? '');
                return list.length ? 'عدد المشاهد المرتبة · ' + list.length : 'لا توجد مشاهد لهذا المؤشر';
              })
            }
          >
            ترتيب المشاهد
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const plan = await processingPlan(r, selection());
                return plan.selected_scene_ids.length ? (
                  <>
                    <p>اختيار الخطة · {plan.selected_scene_ids.join('، ')}</p>
                    <p dir="ltr">{plan.pipeline.join(' → ')}</p>
                  </>
                ) : (
                  'لا توجد مشاهد للمعالجة'
                );
              })
            }
          >
            خطة المعالجة
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const m = await fieldMosaic(r, selection());
                return (
                  'مصادر الفسيفساء · ' +
                  Object.keys(m.tiles).length +
                  ' · مستويات التقريب ' +
                  m.minzoom +
                  '–' +
                  m.maxzoom
                );
              })
            }
          >
            ملخص الفسيفساء
          </Button>
        </div>
        {scenes.length > 0 && (
          <div className={row}>
            <label className="min-w-0">
              المشهد حسب الدرجة
              <select
                className={input}
                value={raster}
                onChange={(e) => {
                  setRaster(e.target.value);
                  setTile('');
                }}
              >
                {scenes.map(({ record, scene_id, score, accepted }) => (
                  <option key={record.id} value={record.id}>
                    {record.product_date} · {scene_id} · {score}/100 · {accepted ? 'مقبول' : 'غير مقبول'}
                  </option>
                ))}
              </select>
            </label>
            <Entry
              label="تقريب البلاطة (8–18)"
              value={zoom}
              set={(v) => {
                setZoom(v);
                setTile('');
              }}
            />
            <Button onClick={() => run(preview)}>معاينة البلاطة</Button>
          </div>
        )}
      </fieldset>
      {result}
      {tile && (
        <img width={256} height={256} className="rounded-lg" src={tile} alt="بلاطة مركز المشهد المحدد" />
      )}
    </Panel>
  );
}

function Download(scope: Scope) {
  const { busy, run, result } = useAction(scope);
  return (
    <div className={row}>
      <Button
        disabled={busy}
        onClick={() =>
          run(async (r) => {
            const { file, extension } = await exportGeometry(r);
            const link = document.createElement('a');
            link.href = URL.createObjectURL(file);
            link.download = 'field-' + r.field + '.' + extension;
            try {
              link.click();
            } finally {
              setTimeout(() => URL.revokeObjectURL(link.href), 1000);
            }
            return extension === 'jsonl'
              ? 'تم تجهيز JSONL لعدم توفر GeoParquet.'
              : 'تم تجهيز GeoParquet للتنزيل.';
          })
        }
      >
        تنزيل هندسة الحقل
      </Button>
      {result}
    </div>
  );
}

function Editor(scope: Scope) {
  const { busy, run, result } = useAction(scope);
  const [minutes, setMinutes] = useState('15');
  const [until, setUntil] = useState('');
  const [layer, setLayer] = useState('ndvi');
  const [zoom, setZoom] = useState('14');
  const [note, setNote] = useState('');
  const [draft, setDraft] = useState<Draft>();
  useEffect(() => {
    if (!until) return;
    const timer = setTimeout(() => setUntil(''), Math.max(0, Date.parse(until) - Date.now()));
    return () => clearTimeout(timer);
  }, [until]);
  function update(value: Draft) {
    if (
      value.field_id !== scope.field.id ||
      !Array.isArray(value.undo_stack) ||
      !Array.isArray(value.redo_stack)
    )
      throw new Error('Wrong draft');
    setDraft(value);
  }
  function history(action: 'push' | 'undo' | 'redo') {
    void run(async (r) => {
      if (action === 'push' && !note.trim()) throw new InputProblem('اكتب ملاحظة للمسودة.');
      update(await editHistory(r, action, note.trim()));
      if (action === 'push') setNote('');
      return 'تم تحديث سجل الملاحظات.';
    });
  }
  return (
    <Panel title="جلسة تحرير الخريطة">
      <p>
        احجز الحقل لحفظ طبقات المسودة وملاحظاتها. لا يغيّر الحفظ حدود الحقل. حرّر الحجز قبل المغادرة أو انتظر
        انتهاءه.
      </p>
      <fieldset disabled={busy} className="grid gap-3">
        <div className={row}>
          <Entry label="دقائق الحجز (1–120)" value={minutes} set={setMinutes} />
          <Button
            onClick={() =>
              run(async (r) => {
                const ttl = decimal(minutes, 1, 120);
                if (!Number.isInteger(ttl)) throw new InputProblem('أدخل دقائق كاملة.');
                setUntil(await lockField(r, ttl));
                return null;
              })
            }
          >
            {until ? 'تجديد الحجز' : 'حجز التحرير'}
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const ack = await releaseField(r);
                setUntil('');
                setDraft(undefined);
                return ack.released ? 'تم تحرير الحجز.' : 'لا يوجد حجز باسمك.';
              })
            }
          >
            تحرير حجزي
          </Button>
        </div>
        {until && (
          <>
            <p>محجوز حتى {new Date(until).toLocaleTimeString('ar')}</p>
            <div className={row}>
              <label>
                الطبقة
                <select className={input} value={layer} onChange={(e) => setLayer(e.target.value)}>
                  <option value="ndvi">NDVI</option>
                  <option value="boundaries">الحدود</option>
                  <option value="zones">المناطق</option>
                </select>
              </label>
              <Entry label="تقريب الخريطة (0–22)" value={zoom} set={setZoom} />
              <Button
                onClick={() =>
                  run(async (r) => {
                    update(await saveDraft(r, layer, decimal(zoom, 0, 22)));
                    return 'حُفظت الجلسة واستُعيد سجلها.';
                  })
                }
              >
                حفظ الجلسة
              </Button>
            </div>
            <div className={row}>
              <Entry label="ملاحظة على الخريطة" value={note} set={setNote} />
              <Button onClick={() => history('push')}>حفظ الملاحظة</Button>
              <Button disabled={!draft?.undo_stack.length} onClick={() => history('undo')}>
                تراجع
              </Button>
              <Button disabled={!draft?.redo_stack.length} onClick={() => history('redo')}>
                إعادة
              </Button>
            </div>
            {draft && (
              <ol className="list-decimal ps-5 break-words">
                {draft.undo_stack.map((e, i) => (
                  <li key={i}>{typeof e.note === 'string' ? e.note : 'تعديل محفوظ'}</li>
                ))}
              </ol>
            )}
          </>
        )}
      </fieldset>
      {result}
    </Panel>
  );
}

function Registration(scope: Scope) {
  const cache = useQueryClient();
  const { busy, run, result } = useAction(scope);
  const [url, setUrl] = useState(''),
    [scene, setScene] = useState(''),
    [date, setDate] = useState('');
  const [index, setIndex] = useState(''),
    [cloud, setCloud] = useState(''),
    [metres, setMetres] = useState('');
  return (
    <Panel title="تسجيل صورة COG">
      <p>أدخل عنوان HTTPS ثابتًا من مصدر موثوق بلا بيانات دخول أو توقيع. اترك القيم غير المعروفة فارغة.</p>
      <fieldset disabled={busy} className={grid}>
        <Entry label="عنوان الصورة" value={url} set={setUrl} type="url" placeholder="https://…" />
        <Entry label="تاريخ المنتج" value={date} set={setDate} type="date" />
        <Entry label="رمز المؤشر" value={index} set={setIndex} placeholder="ndvi" />
        <Entry label="معرّف المشهد (اختياري)" value={scene} set={setScene} />
        <Entry label="الغيوم ٪ (اختياري)" value={cloud} set={setCloud} />
        <Entry label="الدقة بالمتر (اختياري)" value={metres} set={setMetres} />
        <Button
          onClick={() =>
            run(async (r) => {
              let source: URL;
              try {
                source = new URL(url.trim());
              } catch {
                throw new InputProblem('أدخل عنوان الصورة الكامل.');
              }
              if (
                source.protocol !== 'https:' ||
                source.username ||
                source.password ||
                source.search ||
                source.hash ||
                source.port ||
                !/^[a-zA-Z0-9_-]{1,48}$/.test(index.trim()) ||
                !date
              )
                throw new InputProblem('راجع رابط المصدر وتاريخ المنتج ورمز المؤشر.');
              const ack = await registerImage(r, {
                cog_url: source.href,
                scene_id: scene.trim() || null,
                product_date: date,
                index_type: index.trim().toLowerCase(),
                cloud_pct: cloud.trim() ? decimal(cloud, 0, 100) : null,
                resolution_m: metres.trim() ? decimal(metres, Number.MIN_VALUE) : null,
              });
              setUrl('');
              for (const key of ['gis-stac-items', 'gis-stac-collections', 'gis-tile-cache-plan'])
                void cache.invalidateQueries({ queryKey: [key] });
              return 'سُجّل المشهد ' + ack.scene + ' · الجودة ' + ack.score + '/100';
            })
          }
        >
          تسجيل الصورة للحقل
        </Button>
      </fieldset>
      {result}
    </Panel>
  );
}

function Analysis(scope: Scope) {
  const { busy, result, run } = useAction(scope);
  const [values, setValues] = useState(''),
    [count, setCount] = useState('3');
  const [crop, setCrop] = useState(
    ['wheat', 'maize', 'potato'].includes(scope.field.crop) ? scope.field.crop : '',
  );
  const [kind, setKind] = useState('nitrogen'),
    [factors, setFactors] = useState('');
  const [history, setHistory] = useState(''),
    [yields, setYields] = useState('');
  const [price, setPrice] = useState(''),
    [cost, setCost] = useState('');
  return (
    <Panel title="الحدود والتحليل الزراعي">
      <p>معاينة للمراجعة البشرية فقط. لا تعتمد الحدود أو تشغّل المعدات. افصل القيم بفاصلة عربية أو إنجليزية.</p>
      <fieldset disabled={busy} className="grid gap-4">
        <div className={row}>
          <Button
            onClick={() =>
              run(async (r) => {
                const plan = await boundaryPlan(r);
                return (
                  <p dir="ltr">
                    {plan.model} · {plan.steps.join(' → ')}
                  </p>
                );
              })
            }
          >
            خطة تحديد الحدود
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const geometry = scope.field.geometry;
                if (
                  !geometry ||
                  typeof geometry !== 'object' ||
                  !('type' in geometry) ||
                  !['Polygon', 'MultiPolygon'].includes(String(geometry.type))
                )
                  throw new InputProblem('يلزم مضلّع مسجّل للحقل لمعاينة الحدود.');
                const p = await boundaryPreview(r, geometry);
                return (
                  'معاينة من الهندسة المسجلة · ' +
                  (p.area_ha ?? '—') +
                  ' هكتار · ' +
                  (p.topology.valid ? 'اجتازت الفحص الهندسي' : 'تحتاج تصحيح الهندسة')
                );
              })
            }
          >
            معاينة حدود الحقل
          </Button>
          <Button
            onClick={() =>
              run(async (r) => {
                const s = await twinPreview(
                  r,
                  scope.farm,
                  scope.field.crop,
                  scope.field.area > 0 ? scope.field.area : null,
                );
                if (!s.preview_only || s.decision_eligible) throw new Error('Expected preview');
                return (
                  'لقطة تقديرية من بيانات الحقل · ' +
                  s.snapshot_id +
                  ' · الحقول ' +
                  s.field_count +
                  ' · غير معتمدة لاتخاذ قرار'
                );
              })
            }
          >
            معاينة التوأم الرقمي
          </Button>
        </div>
        <div className={row}>
          <Entry label="قراءات المؤشر" value={values} set={setValues} placeholder="٠٫١، ٠٫٤، ٠٫٦" />
          <Entry label="عدد المناطق (2–7)" value={count} set={setCount} />
          <Button
            onClick={() =>
              run(async (r) => {
                const n = decimal(count, 2, 7);
                if (!Number.isInteger(n)) throw new InputProblem('عدد المناطق يجب أن يكون صحيحًا.');
                const { zones } = await summarizeZones(r, series(values, n, true), n);
                return zones.map((z) => z.zone + ' · ' + z.count + ' (' + z.pct + '٪)').join('، ');
              })
            }
          >
            تلخيص المناطق
          </Button>
        </div>
        <div className={row}>
          <label>
            محصول الوصفة
            <select className={input} value={crop} onChange={(e) => setCrop(e.target.value)}>
              <option value="">اختر المحصول</option>
              <option value="wheat">قمح</option>
              <option value="maize">ذرة</option>
              <option value="potato">بطاطس</option>
            </select>
          </label>
          <label>
            نوع الوصفة
            <select className={input} value={kind} onChange={(e) => setKind(e.target.value)}>
              <option value="nitrogen">نيتروجين</option>
              <option value="phosphorus">فوسفور</option>
              <option value="potassium">بوتاسيوم</option>
              <option value="irrigation">ري</option>
              <option value="seed">بذور</option>
            </select>
          </label>
          <Entry label="معامل لكل منطقة" value={factors} set={setFactors} placeholder="٠، ١، ١٫٢" />
          <Button
            disabled={!crop}
            onClick={() =>
              run(async (r) => {
                const { features } = await prescription(r, crop, kind, series(factors));
                return features
                  .map(({ properties: p }) => 'منطقة ' + p.zone + ' · ' + p.rate + ' ' + p.unit)
                  .join('، ');
              })
            }
          >
            معاينة الوصفة
          </Button>
        </div>
        <div className={row}>
          <label>
            الإنتاج السنوي بالطن/هكتار، سطر لكل منطقة
            <textarea
              className={input}
              value={history}
              onChange={(e) => setHistory(e.target.value)}
              maxLength={5000}
            />
          </label>
          <Button
            onClick={() =>
              run(async (r) => {
                const rows = history
                  .trim()
                  .split(/\r?\n/)
                  .map((line, i) => [String(i + 1), series(line, 2)]);
                const { classes } = await yieldStability(r, Object.fromEntries(rows));
                return classes
                  .map(
                    (c) =>
                      'منطقة ' +
                      c.zone +
                      ' · ' +
                      c.label +
                      ' · المتوسط ' +
                      c.mean_yield +
                      ' طن/هكتار خلال ' +
                      c.years +
                      ' سنوات',
                  )
                  .join('، ');
              })
            }
          >
            استقرار الإنتاج
          </Button>
        </div>
        <div className={row}>
          <Entry label="إنتاج كل منطقة (طن/هكتار)" value={yields} set={setYields} />
          <Entry label="سعر الطن" value={price} set={setPrice} />
          <Entry label="تكلفة الهكتار بنفس العملة" value={cost} set={setCost} />
          <Button
            onClick={() =>
              run(async (r) => {
                const { features } = await profitability(
                  r,
                  series(yields),
                  decimal(price, Number.MIN_VALUE),
                  decimal(cost),
                );
                return (
                  'صافي الربح للهكتار · ' +
                  features.map((p) => 'منطقة ' + p.zone + ' · ' + (p.profit_per_ha ?? '—')).join('، ')
                );
              })
            }
          >
            حساب الربحية
          </Button>
        </div>
      </fieldset>
      {result}
    </Panel>
  );
}
