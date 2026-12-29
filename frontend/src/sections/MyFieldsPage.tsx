import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router';
import { RefreshCw, Search, Sprout, Layers, ChevronLeft, Plus } from 'lucide-react';
import { useFieldsPaged } from '../hooks/useApi';
import { useFieldContextStore } from '../hooks/useFieldContext';
import { useAuthStore } from '../hooks/useAuth';
import { can } from '../lib/permissions';
import { EmptyState, ErrorState, LoadingState } from '../components/StateViews';
import { toFieldOption } from '../lib/fields';

export function num(v: unknown): number | null {
  // القيم الغائبة (null/undefined) أو السلسلة الفارغة ⇒ null (تُعرَض «—»)، لا صفر.
  // حرج: Number('') يساوي 0 لا NaN، فبدون هذا الحارس يظهر مؤشّر غير متوفّر كـ«0.00»
  // مضلِّلاً (NDVI غير محسوب ≠ NDVI=0). الصفر الحقيقيّ يبقى يُعرَض كما هو.
  if (v == null) return null;
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  const s = String(v).trim();
  if (s === '') return null;
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
}

function formatNdvi(raw: unknown): string {
  const value = typeof raw === 'string' || typeof raw === 'number' ? num(raw) : null;
  return value != null && value >= -1 && value <= 1 ? value.toFixed(2) : '—';
}

function text(v: unknown, fallback = '—') {
  const s = String(v ?? '').trim();
  return s || fallback;
}

export default function MyFieldsPage() {
  const [q, setQ] = useState('');
  // The search runs on the server; wait for a pause in typing before asking.
  const [search, setSearch] = useState('');
  useEffect(() => {
    const timer = setTimeout(() => setSearch(q), 300);
    return () => clearTimeout(timer);
  }, [q]);
  const {
    data, isLoading, isError, refetch, isFetching, hasNextPage, fetchNextPage, isFetchingNextPage,
  } = useFieldsPaged(search);
  const navigate = useNavigate();
  const setSelectedField = useFieldContextStore((s) => s.setSelectedField);
  const { user } = useAuthStore();
  const fieldCreateAllowed = can(user?.role, 'create', 'field');
  const pages = data?.pages;
  const fields = useMemo(
    () => (pages ?? []).flatMap((page) => page.fields).map((f) => ({ raw: f, opt: toFieldOption(f as any) })),
    [pages],
  );
  // Whole-tenant totals from the server: a loaded page is never presented as the farm.
  // They do not depend on the search, so the last known ones stay up while a search loads.
  const pageTotals = pages?.[0]?.totals ?? null;
  const [knownTotals, setKnownTotals] = useState(pageTotals);
  if (pageTotals && pageTotals !== knownTotals) setKnownTotals(pageTotals);
  const totals = pageTotals ?? knownTotals;
  const matching = pages?.[0]?.total ?? null;
  const dash = '—';

  // A search is a new query with no cached page. Replacing the whole screen while it loads
  // would unmount the search box under the user's cursor, so only the first, unsearched load
  // takes over the page; a search shows its loading and error in the results area.
  const searching = search.trim() !== '';
  const loadError = <ErrorState title="تعذّر تحميل حقولك" detail="تأكد من الاتصال أو صلاحية الجلسة." onRetry={() => refetch()} />;
  if (isLoading && !searching) return <LoadingState message="جارٍ تحميل حقولك…" />;
  if (isError && !searching) return loadError;

  return (
    <div dir="rtl" className="p-4 md:p-6 space-y-4">
      <div className="rounded-2xl border border-sahool-border bg-sahool-surface/70 p-4 md:p-5">
        <div className="flex flex-col md:flex-row md:items-center gap-3 justify-between">
          <div>
            <div className="flex items-center gap-2">
              <Layers className="w-6 h-6 text-sahool-green-dark" />
              <h1 className="text-xl md:text-2xl font-bold text-sahool-text">حقولي</h1>
            </div>
            <p className="text-sm text-sahool-muted mt-1">كل الحقول الخاصة بالمستخدم في شاشة واحدة من مصدر الحقول المباشر.</p>
          </div>
          <div className="flex items-center gap-2">
            {fieldCreateAllowed && (
              <button
                onClick={() => navigate('/?add=1')}
                className="inline-flex items-center justify-center gap-2 rounded-xl px-3 py-2 text-sm font-semibold text-white hover:brightness-110"
                style={{ background: '#16a34a' }}
              >
                <Plus className="w-4 h-4" />
                حقل جديد
              </button>
            )}
            <button
              onClick={() => refetch()}
              className="inline-flex items-center justify-center gap-2 rounded-xl border border-emerald-900 px-3 py-2 text-sm text-sahool-green-dark hover:bg-emerald-950/40"
            >
              <RefreshCw className={`w-4 h-4 ${isFetching ? 'animate-spin' : ''}`} />
              تحديث
            </button>
          </div>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 mt-4">
          <Kpi label="عدد الحقول" value={totals ? String(totals.field_count) : dash} />
          <Kpi label="إجمالي المساحة" value={totals ? `${totals.area_ha.toFixed(1)} هـ` : dash} />
          <Kpi label="المحاصيل" value={totals ? String(totals.crop_count) : dash} hint={totals ? `جاهز: ${totals.ready_count}` : undefined} />
        </div>
      </div>

      <div className="rounded-2xl border border-sahool-border bg-sahool-surface/70 p-3 flex items-center gap-2">
        <Search className="w-4 h-4 text-sahool-muted" />
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="ابحث باسم الحقل، المحصول، الكود، أو المنطقة…"
          className="w-full bg-transparent outline-hidden text-sahool-text placeholder:text-slate-500 text-sm"
        />
      </div>

      {isLoading ? (
        <LoadingState message="جارٍ البحث…" />
      ) : isError ? (
        loadError
      ) : fields.length === 0 && !searching ? (
        <EmptyState title="لا توجد حقول بعد" hint="أضف الحقول أولاً ليبدأ مسار الموسم والتوصيات." />
      ) : fields.length === 0 ? (
        <EmptyState title="لا توجد نتائج مطابقة" hint="جرّب كلمة بحث أخرى." />
      ) : (
        <FieldsTable
          rows={fields}
          onOpen={(fieldId, fieldName) => {
            // يثبت الحقل النشط في السياق المشترك ثم يفتح النمط الحالي للخريطة/CDSE.
            // MapHub يقرأ selectedFieldId عبر useSelectedField ويعرض بلاطات cdse-tiles
            // ومؤشرات الحقل المختار دون إدخال مسار جديد أو كسر النمط الحالي.
            setSelectedField(fieldId, { source: 'user', name: fieldName });
            // الافتراضيّ المحمي: صورة الحقل الخام TrueColor؛ الطقس والمؤشّرات overlays اختيارية.
            navigate(`/?field_id=${encodeURIComponent(fieldId)}&source=my-fields&indicator=truecolor`, {
              state: { fieldId, openCdse: true, indicator: 'truecolor', showWeather: false, from: 'my-fields' },
            });
          }}
        />
      )}
      {fields.length > 0 && (
        <div className="flex items-center justify-between gap-3 text-sm text-sahool-muted">
          <span data-testid="fields-page-progress">
            {matching != null ? `معروض ${fields.length} من ${matching} حقل` : `معروض ${fields.length} حقل`}
          </span>
          {hasNextPage && (
            <button
              onClick={() => fetchNextPage()}
              disabled={isFetchingNextPage}
              className="rounded-xl border border-emerald-900 px-3 py-2 text-sahool-green-dark hover:bg-emerald-950/40 disabled:opacity-60"
            >
              {isFetchingNextPage ? 'جارٍ التحميل…' : 'تحميل المزيد'}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function Kpi({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-xl border border-sahool-border bg-sahool-surface/60 p-3">
      <div className="text-xs text-sahool-muted">{label}</div>
      <div className="text-lg font-bold text-sahool-text mt-1">{value}</div>
      {hint && <div className="text-xs text-sahool-muted mt-1">{hint}</div>}
    </div>
  );
}

function FieldsTable({
  rows,
  onOpen,
}: {
  rows: Array<{ raw: Record<string, unknown>; opt: { id: string; name: string; crop?: string } }>;
  onOpen: (fieldId: string, fieldName: string) => void;
}) {
  return (
    <div className="overflow-hidden rounded-2xl border border-sahool-border bg-sahool-surface/70">
      <div className="hidden md:block overflow-x-auto">
        <table className="min-w-full text-sm">
          <thead className="bg-sahool-surface/80 text-sahool-muted">
            <tr>
              <Th>الحقل</Th>
              <Th>المحصول</Th>
              <Th>المساحة</Th>
              <Th>NDVI</Th>
              <Th>الموقع</Th>
              <Th>الحالة</Th>
              <Th>فتح</Th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {rows.map(({ raw, opt }) => (
              <FieldRow key={opt.id} raw={raw} opt={opt} onOpen={onOpen} />
            ))}
          </tbody>
        </table>
      </div>

      <div className="md:hidden divide-y divide-slate-800">
        {rows.map(({ raw, opt }) => (
          <FieldMobileRow key={opt.id} raw={raw} opt={opt} onOpen={onOpen} />
        ))}
      </div>
    </div>
  );
}

function Th({ children }: { children: ReactNode }) {
  return <th className="px-4 py-3 text-right font-semibold whitespace-nowrap">{children}</th>;
}

function Td({ children, className = '' }: { children: ReactNode; className?: string }) {
  return <td className={`px-4 py-3 align-middle ${className}`}>{children}</td>;
}

function FieldRow({
  raw,
  opt,
  onOpen,
}: {
  raw: Record<string, unknown>;
  opt: { id: string; name: string; crop?: string };
  onOpen: (fieldId: string, fieldName: string) => void;
}) {
  const area = num(raw.area_ha ?? raw.area);
  const quality = text(raw.quality_grade, 'PENDING');
  const health = text(raw.health_summary_ar, 'لا توجد قراءة حديثة');
  const needs = quality !== 'READY';
  return (
    <tr
      role="button"
      tabIndex={0}
      onClick={() => onOpen(opt.id, opt.name)}
      onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') onOpen(opt.id, opt.name); }}
      className="cursor-pointer bg-sahool-surface/30 hover:bg-emerald-950/20 focus:outline-hidden focus:bg-emerald-950/30"
      title="فتح خريطة الحقل ومؤشرات CDSE وطبقة الطقس/الرياح"
    >
      <Td>
        <div className="font-bold text-sahool-text">{opt.name}</div>
        <div className="text-xs text-sahool-muted mt-1">{text(raw.field_code)}</div>
      </Td>
      <Td>
        <span className="inline-flex items-center gap-2 text-sahool-text">
          <Sprout className="w-4 h-4 text-sahool-green-dark" />
          {text(opt.crop || raw.crop || raw.crop_ar, 'محصول غير محدد')}
        </span>
      </Td>
      <Td className="text-sahool-text font-semibold whitespace-nowrap">{area != null ? `${area.toFixed(1)} هـ` : '—'}</Td>
      <Td className="text-sahool-text font-semibold whitespace-nowrap">{formatNdvi(raw.ndvi)}</Td>
      <Td className="text-sahool-text">{text(raw.region ?? raw.country)}</Td>
      <Td>
        <div className="flex flex-col gap-1">
          <span className={`w-fit text-xs px-2 py-1 rounded-full border ${needs ? 'border-amber-700 text-ops-warning bg-amber-500/10' : 'border-emerald-700 text-sahool-green-dark bg-emerald-500/10'}`}>
            {quality}
          </span>
          <span className="text-xs text-sahool-muted max-w-xs truncate">{health}</span>
        </div>
      </Td>
      <Td>
        <span className="inline-flex items-center gap-1 text-sahool-green-dark text-xs whitespace-nowrap">
          الخريطة وCDSE والطقس/الرياح
          <ChevronLeft className="w-4 h-4" />
        </span>
      </Td>
    </tr>
  );
}

function FieldMobileRow({
  raw,
  opt,
  onOpen,
}: {
  raw: Record<string, unknown>;
  opt: { id: string; name: string; crop?: string };
  onOpen: (fieldId: string, fieldName: string) => void;
}) {
  const area = num(raw.area_ha ?? raw.area);
  const quality = text(raw.quality_grade, 'PENDING');
  const needs = quality !== 'READY';
  return (
    <button
      type="button"
      onClick={() => onOpen(opt.id, opt.name)}
      className="w-full text-right p-4 hover:bg-emerald-950/20 focus:outline-hidden focus:bg-emerald-950/30"
    >
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="font-bold text-sahool-text text-lg">{opt.name}</div>
          <div className="text-sm text-sahool-muted mt-1 flex items-center gap-2">
            <Sprout className="w-4 h-4" />
            {text(opt.crop || raw.crop || raw.crop_ar, 'محصول غير محدد')}
          </div>
        </div>
        <span className={`text-xs px-2 py-1 rounded-full border ${needs ? 'border-amber-700 text-ops-warning bg-amber-500/10' : 'border-emerald-700 text-sahool-green-dark bg-emerald-500/10'}`}>
          {quality}
        </span>
      </div>
      <div className="grid grid-cols-2 gap-2 mt-4 text-sm">
        <Mini label="المساحة" value={area != null ? `${area.toFixed(1)} هـ` : '—'} />
        <Mini label="NDVI" value={formatNdvi(raw.ndvi)} />
        <Mini label="الموقع" value={text(raw.region ?? raw.country)} />
        <Mini label="الكود" value={text(raw.field_code)} />
      </div>
      <div className="mt-3 inline-flex items-center gap-1 text-sahool-green-dark text-xs">
        فتح الخريطة وCDSE والطقس/الرياح
        <ChevronLeft className="w-4 h-4" />
      </div>
    </button>
  );
}

function Mini({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl bg-sahool-surface/70 p-2">
      <div className="text-xs text-sahool-muted">{label}</div>
      <div className="text-sahool-text font-semibold mt-1 truncate">{value}</div>
    </div>
  );
}
