// ════════════════════════════════════════════════════════════
// SAHOOL — صفحة التوصية المتكاملة (مربوطة بالمحرّك الحقيقيّ)
// قسمان:
//   ١) عمود التوصيات الموحَّد لكلّ حقل (GET /api/v1/fields/{id}/recommendations):
//      الريّ + التسميد + الأمراض + الحصاد في مكان واحد، مفروز بالأولويّة. تدهور
//      رشيق: عند تعذّر الطقس يُعرض ما لا يحتاجه (تسميد/حصاد) بصدق — لا رقم وهميّ.
//   ٢) التوصية المتكاملة من المحرّك (POST /recommendations/for-field): «شهادة
//      الجودة» تُبنى خادميّاً ثمّ يُشغَّل المحرّك. عند نقص البيانات حالة محجوبة.
// صدق في كلا القسمين: عند الخطأ/نقص البيانات حالة صادقة — لا سيناريو مفبرَك.
// ════════════════════════════════════════════════════════════
import { useRef, useState } from 'react';
import { Link } from 'react-router';
import { getAuthScope } from '../lib/authStorage';
import {
  ClipboardList, Sparkles, ChevronDown, ChevronUp,
  Droplets, FlaskConical, Bug, Wheat, LayoutList,
} from 'lucide-react';
import { useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { ScientificResults } from './ScientificResults';
import { RecommendationCoverage } from './RecommendationCoverage';
import { RecommendationConflict, RecommendationError, RecommendationInputsMissing, scopedFieldFacts } from '../services/api/fieldRecommendation';
import { commandId } from '../lib/commandId';
import { useFieldRecommendation, useFieldRecommendations, useSeasons } from '../hooks/useApi';
import { useSelectedField } from '../hooks/useSelectedField';
import { ErrorState, LoadingState, EmptyState } from '../components/StateViews';
import SpeakButton from '../components/SpeakButton';
import type { FieldRecommendation, FieldRecommendationsResult } from '../services/api';
import { CROP_LABELS, CROP_OPTIONS, UNSPECIFIED_CROP_LABEL } from '../lib/cropOptions';

// مفردات المحاصيل المشتركة (lib/cropOptions): كلّ خيار يُحلّ إلى بطاقة محصول، فلا خيار
// يحجب نصيحة العناصر دائماً بـNUTRIENT_LEDGER_CROP_UNRESOLVED (كان «خضروات»).
const CROPS = CROP_LABELS;

const GRADE_COLOR: Record<string, string> = {
  HIGH: '#16a34a', MEDIUM: '#ca8a04', LOW: '#f97316', BLOCKED: '#dc2626', UNKNOWN: '#6b7280',
};

// لون/تسمية الأولويّة للعمود الموحَّد.
const PRIORITY_META: Record<string, { color: string; label: string; order: number }> = {
  high:   { color: '#dc2626', label: 'عالية',  order: 0 },
  medium: { color: '#ca8a04', label: 'متوسّطة', order: 1 },
  low:    { color: '#16a34a', label: 'منخفضة', order: 2 },
};

// أيقونة + اسم عربيّ لكلّ فئة توصية.
const CATEGORY_META: Record<string, { Icon: typeof Droplets; label: string }> = {
  irrigation: { Icon: Droplets,     label: 'الريّ' },
  fertilizer: { Icon: FlaskConical, label: 'التسميد' },
  disease:    { Icon: Bug,          label: 'الأمراض' },
  yield:      { Icon: Wheat,        label: 'الحصاد' },
};

function asText(v: unknown): string {
  if (v == null) return '';
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}

// ثقة المحرّك الزراعيّ (نصّيّة لا رقميّة — تُورَّث من أدنى سقف مصدر).
const CONF_META: Record<string, { label: string; color: string }> = {
  high:   { label: 'ثقة عالية',       color: '#22c55e' },
  medium: { label: 'ثقة متوسّطة',     color: '#eab308' },
  low:    { label: 'ثقة منخفضة',      color: '#f97316' },
  none:   { label: 'بلا ثقة كافية',   color: '#ef4444' },
};

// شارة الثقة/الجاهزيّة + أسباب الحالة (Provenance UX) — من field_state الذي ترسله
// الخلفيّة أصلاً مع التوصيات. لا تخمين: تظهر فقط حين تتوفّر الحقول.
function FieldStateBanner({ data }: { data: FieldRecommendationsResult }) {
  const fs = data.field_state;
  const review = data.requires_review || data.recommendations?.some(item => item.requires_review === true);
  if (!fs && !review) return null;
  const conf = fs?.confidence_level ? CONF_META[fs.confidence_level] : null;
  const reasons = fs?.reasons_ar ?? [];
  return (
    <div className="rounded-lg border border-slate-700 bg-[#16202e] px-3 py-2 space-y-1">
      <div className="flex items-center gap-2 flex-wrap">
        {conf && (
          <span
            className="text-xs px-2 py-0.5 rounded-full font-semibold"
            style={{ background: `${conf.color}22`, color: conf.color }}
          >
            {conf.label}
          </span>
        )}
        {review && (
          <span className="text-xs px-2 py-0.5 rounded-full font-semibold text-amber-300 bg-amber-500/15">
            يحتاج مراجعة بشريّة
          </span>
        )}
      </div>
      {reasons.length > 0 && (
        <ul className="text-[11px] text-slate-400 list-disc pr-4 space-y-0.5">
          {reasons.slice(0, 3).map((r, i) => (
            <li key={i}>{r}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

const ownerInputs: Record<string, string> = {
  O1: 'صنف المحصول من سجل الموسم', O2: 'تاريخ الزراعة من سجل الموسم', O5: 'مساحة الحقل من بياناته',
  P1: 'مرحلة النمو من رصد المهندس', S3: 'ملوحة التربة من التحليل المعتمد', S4: 'حموضة التربة من التحليل المعتمد',
  S7: 'المادة العضوية من تحليل التربة', S8: 'نسيج التربة من التحليل المعتمد',
  I3: 'ملوحة مياه الري من سجل المصادر', I4: 'حموضة مياه الري من فحص المختبر', L3: 'فترة أمان المبيد من سجل الرش',
};

function FactSummary({data, fieldId, seasonId, serviceError}: {
  data?: FieldRecommendationsResult; fieldId: string; seasonId?: string; serviceError?: boolean;
}) {
  const identity = useAuthSessionQueryIdentity();
  if (!identity || !seasonId || !fieldId || getAuthScope() !== JSON.stringify([identity[0],String(identity[1])])) return null;
  const url = `/fields/${encodeURIComponent(fieldId)}/workspace?tab=measurements&season_id=${encodeURIComponent(seasonId)}`;
  if (serviceError) return <Link to={url} className="text-sm text-sahool-green-dark underline">مراجعة قياسات الموسم النشط</Link>;
  if (!data?.field_facts) return null;
  const facts = scopedFieldFacts(data, fieldId, seasonId);
  if (!facts) return <p role="status">تعذّر التحقّق من ملخص قياسات هذا الحقل والموسم.</p>;
  const totals = {owner: 0, auto: 0, manual: 0, derived: 0};
  for (const [code, reading] of Object.entries(facts.observed)) {
    if (!facts.context_only.includes(code)) totals[reading.source]++;
  }
  const needsHumidity = facts.missing.includes('C2') && data.engine_results?.some(engine =>
    engine.id === 'disease' && Array.isArray(engine.missing) && engine.missing.includes('humidity_pct'));
  const records = facts.missing.filter(code => ownerInputs[code] && !facts.blocking.includes(code));
  const label = (code: string) => `${ownerInputs[code] ?? 'مدخل مطلوب'} (${code})`;
  return (
    <section aria-label="مصادر بيانات التوصية" className="space-y-2 rounded-xl border border-sahool-border bg-sahool-surface p-3 text-sm text-sahool-text">
      <h4 className="font-semibold">مصادر بيانات التوصية</h4>
      <p>سجلات متخصصة {totals.owner} · آلية {totals.auto} · يدوية معتمدة {totals.manual} · محسوبة {totals.derived}</p>
      <p>مدخلات ناقصة {facts.missing.length} · للسياق فقط {facts.context_only.length}</p>
      {facts.blocking.length > 0 && <p className="text-ops-warning">
        متطلبات لم تُستوفَ للقرارات المرتبطة بها · {facts.blocking.map(label).join('، ')}
      </p>}
      {facts.missing.length > 0 && <p>تستمر المحرّكات التي تتوفر مدخلاتها. تُستكمل بيانات الحقل والموسم والفحوص والرش من سجلاتها المتخصصة.</p>}
      {records.length > 0 && <details>
        <summary className="cursor-pointer">بيانات أخرى تحتاج استكمالاً في سجلاتها ({records.length})</summary>
        <p>{records.map(label).join('، ')}</p>
      </details>}
      <ScientificResults assessment={data.scientific_assessment} factsId={facts.facts_id}/>
      <Link to={url + (needsHumidity ? '&measurement=C2' : '')} className="inline-block text-sahool-green-dark underline">
        {needsHumidity ? 'ضبط قياس الرطوبة النسبية (C2) لمحرّك الأمراض' : 'فتح القياسات الزراعية وإعداد مصادرها'}
      </Link>
    </section>
  );
}

// ── القسم ١: عمود التوصيات الموحَّد ───────────────────────────
export function UnifiedRecommendations({ fieldId }: { fieldId: string }) {
  const { season, loading, invalid } = useCurrentSeason(fieldId);
  const q = useFieldRecommendations(loading || invalid || !fieldId ? undefined : fieldId, season?.season_id);

  if (!fieldId) {
    return (
      <EmptyState
        title="اختر حقلاً"
        hint="اختر حقلاً من القائمة أعلاه لعرض توصياته الموحَّدة (الريّ والتسميد والأمراض والحصاد)."
      />
    );
  }
  if (loading || q.isLoading || q.isPlaceholderData) return <LoadingState message="جارٍ جمع توصيات الحقل…" />;
  if (invalid || q.isError) {
    return (
      <>
        <ErrorState
          title="تعذّر جلب توصيات الحقل"
          detail={invalid ? 'تعذّر تحديد الموسم النشط لهذا الحقل.' : q.error instanceof RecommendationError ? q.error.message : 'تحقّق من الاتصال والصلاحيات.'}
          onRetry={() => q.refetch()}
        />
        {!invalid && q.error instanceof RecommendationInputsMissing &&
          <FactSummary fieldId={fieldId} seasonId={season?.season_id} serviceError/>}
      </>
    );
  }

  const data = q.data?.field_id === fieldId ? q.data : undefined;
  const summary = <FactSummary data={data} fieldId={fieldId} seasonId={season?.season_id}/>;
  const recs = data?.recommendations ?? [];
  if (recs.length === 0) {
    return (
      <>
        {summary}
        <EmptyState title="لا توصيات متاحة" hint="راجع بيانات الحقل وموسمه النشط." />
        <RecommendationCoverage results={data?.engine_results} />
      </>
    );
  }

  const sorted = [...recs].sort(
    (a, b) =>
      (PRIORITY_META[a.priority]?.order ?? 9) - (PRIORITY_META[b.priority]?.order ?? 9),
  );

  return (
    <div className="space-y-3">
      {data && <FieldStateBanner data={data} />}
      {summary}
      <RecommendationCoverage results={data?.engine_results} />
      {data && !data.weather_available && !data.engine_results?.length && (
        <p className="text-xs text-amber-300 bg-[#2a2310] rounded-lg px-3 py-2">
          بعض بيانات الطقس غير متاحة. تظهر التوصيات المستندة إلى البيانات المتوفرة.
        </p>
      )}
      {sorted.map((rec, i) => (
        <RecCard key={`${fieldId}-${season?.season_id}-${rec.category}-${i}`} rec={rec} />
      ))}
    </div>
  );
}

function RecCard({ rec }: { rec: FieldRecommendation }) {
  const cat = CATEGORY_META[rec.category] ?? { Icon: LayoutList, label: rec.category };
  const pri = PRIORITY_META[rec.priority] ?? { color: '#6b7280', label: rec.priority, order: 9 };
  const { Icon } = cat;
  return (
    <div
      className="rounded-xl border p-4"
      style={{ background: 'rgb(var(--sahool-surface))', borderColor: `${pri.color}44` }}
    >
      <div className="flex items-center justify-between mb-2 gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Icon className="w-4 h-4 shrink-0" style={{ color: pri.color }} />
          <span className="text-xs text-sahool-muted shrink-0">{cat.label}</span>
          <span className="text-sm font-semibold text-sahool-text truncate">{rec.title_ar}</span>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {rec.safety && (
            <span className="text-xs px-2 py-0.5 rounded-full font-semibold text-red-300 bg-red-500/15">
              سلامة
            </span>
          )}
          <span
            className="text-xs px-2 py-0.5 rounded-full font-semibold"
            style={{ background: `${pri.color}22`, color: pri.color }}
          >
            {pri.label}
          </span>
          <SpeakButton text={[rec.title_ar, rec.detail_ar].filter(Boolean).join('. ')} />
        </div>
      </div>
      <p className="text-sm text-sahool-text leading-relaxed">{rec.detail_ar}</p>
      <p className="text-[11px] text-sahool-muted mt-2">{rec.source}</p>
    </div>
  );
}

export default function RecommendationPage() {
  const identity = useAuthSessionQueryIdentity();
  const selection = useSelectedField();
  const { options: fields, isLoading: fieldsLoading, isError: fieldsError, fieldId, setFieldId } = selection;
  const { season, loading, invalid } = useCurrentSeason(fieldId);
  const crops = season?.crops ?? [];
  const initialCrop = crops.length === 1
    ? CROP_OPTIONS.find(c => c.id === crops[0] || c.label === crops[0])?.label ?? ''
    : '';
  const scope = JSON.stringify([identity, fieldId, selection.selectedAt, season?.season_id, crops, invalid, loading, fieldsError, fieldsLoading]);

  return (
    <div className="space-y-6 max-w-3xl mx-auto" dir="rtl">
      <div className="flex items-center gap-2">
        <ClipboardList className="w-5 h-5 text-sahool-green-dark" />
        <h2 className="text-xl font-bold text-sahool-text">التوصيات المتكاملة</h2>
      </div>

      {/* ── القسم ١: عمود التوصيات الموحَّد لكلّ حقل ── */}
      <section className="space-y-3">
        <div className="flex items-center gap-2">
          <LayoutList className="w-4 h-4 text-sahool-green-dark" />
          <h3 className="text-base font-semibold text-sahool-text">العمود الموحَّد للحقل</h3>
        </div>
        <p className="text-sm text-sahool-muted">
          توصيات الحقل في مكان واحد: الريّ والتسميد والأمراض والحصاد — مفروزة بالأولويّة.
          عند تعذّر الطقس تُعرض التوصيات التي لا تحتاجه بصدق، لا بيانات وهميّة.
        </p>

        {/* اختيار الحقل */}
        <div className="rounded-xl border p-4" style={{ background: 'rgb(var(--sahool-surface))', borderColor: 'rgb(var(--sahool-border))' }}>
          <label className="flex flex-col gap-1">
            <span className="text-xs text-sahool-muted">الحقل</span>
            {fieldsLoading ? (
              <span className="text-sm text-sahool-muted">جارٍ تحميل الحقول…</span>
            ) : fieldsError ? (
              <span className="text-sm text-ops-danger">تعذّر تحميل قائمة الحقول.</span>
            ) : fields.length === 0 ? (
              <span className="text-sm text-sahool-muted">لا حقول متاحة — أنشئ حقلاً أوّلاً.</span>
            ) : (
              <select
                value={fieldId}
                onChange={e => setFieldId(e.target.value)}
                className="px-3 py-2 rounded-lg text-sm"
                style={{ background: 'rgb(var(--sahool-surface-2))', border: '1px solid rgb(var(--sahool-border))', color: 'rgb(var(--sahool-text))' }}
              >
                {fields.map((f) => (
                  <option key={f.id} value={f.id}>
                    {f.name}{f.crop && f.crop !== '—' ? ` — ${f.crop}` : ''}
                  </option>
                ))}
              </select>
            )}
          </label>
        </div>

        <UnifiedRecommendations fieldId={fieldId} />
      </section>

      {/* فاصل */}
      <div className="border-t" style={{ borderColor: 'rgb(var(--sahool-border))' }} />

      {/* Discard the observer and its audio on every scope change, including A → B → A. */}
      <EngineForm key={scope} selection={selection} initialCrop={initialCrop}
        seasonId={season?.season_id} enabled={!!identity && !loading && !invalid} />
    </div>
  );
}

function useCurrentSeason(fieldId: string) {
  const seasons = useSeasons(fieldId || undefined);
  const active = (seasons.data ?? []).filter(s => s.status === 'active' && s.field_id === fieldId);
  const loading = seasons.isLoading || seasons.isPlaceholderData;
  const invalid = active.length > 1 || !!seasons.data?.some(s => s.field_id !== fieldId);
  return { season: !invalid && !loading && !seasons.isError ? active[0] : undefined, loading, invalid };
}

function EngineForm({ selection, initialCrop, seasonId, enabled }: {
  selection: ReturnType<typeof useSelectedField>;
  initialCrop: string;
  seasonId?: string;
  enabled: boolean;
}) {
  const { options: fields, isLoading: fieldsLoading, isError: fieldsError, fieldId, setFieldId } = selection;
  const [crop, setCrop] = useState(initialCrop);
  const [farmId, setFarmId] = useState('');
  const [showBackend, setShowBackend] = useState(false);
  const mut = useFieldRecommendation(seasonId);
  const submitting = useRef(false);
  const ready = enabled && !fieldsLoading && !fieldsError && !!fieldId.trim() && !!crop;
  function edit(setValue: (value: string) => void, value: string) {
    // reset detaches the mutation observer even if the old POST is still running.
    mut.reset();
    submitting.current = false;
    setShowBackend(false);
    setValue(value);
  }

  // The observer already belongs to one session, field, season and unedited input.
  // Its failed variables are the only attempt eligible for a deliberate retry.
  const conflict = mut.error instanceof RecommendationConflict;
  const retry = mut.isError && !conflict ? mut.variables : undefined;
  const submit = () => {
    if (!ready || submitting.current || conflict) return;
    submitting.current = true;
    setShowBackend(false);
    mut.mutate(retry ?? {
      idempotencyKey: commandId(),
      payload: {
        field_id: fieldId.trim(),
        farm_id: farmId.trim() || undefined,
        crop,
      },
    }, { onSettled: () => { submitting.current = false; } });
  };

  const res = ready ? mut.data : undefined;
  const rec = (res?.recommendation ?? {}) as Record<string, unknown>;
  const grade = asText(rec.quality_grade || 'UNKNOWN').toUpperCase();
  const gradeColor = GRADE_COLOR[grade] ?? '#6b7280';
  const predicted = rec.predicted_yield_t_ha;
  const reviewOnly = res?.requires_review === true || rec.requires_review === true;
  const showGuidance = res?.delivered === true && !reviewOnly;
  // A server headline may itself contain an imperative and a dose.
  const headline = showGuidance ? asText(rec.headline)
    : res?.delivered ? 'مسودة بانتظار المراجعة' : 'تعذّر إصدار توصية';

  return (
      <section className="space-y-3">
        <div className="flex items-center gap-2">
          <Sparkles className="w-4 h-4 text-sahool-green-dark" />
          <h3 className="text-base font-semibold text-sahool-text">التوصية المتكاملة (المحرّك)</h3>
        </div>
        <p className="text-sm text-sahool-muted">
          يبني الخادم «شهادة الجودة» من ملاحظات حقلك ثمّ يشغّل محرّك التوصية. عند نقص
          البيانات تظهر حالة محجوبة تُبيّن ما يلزم قياسه — لا رقم وهمي.
          تُؤخذ مرحلة النموّ من سجلات الحقل المؤكّدة للموسم النشط إن توفّرت.
        </p>

        {!enabled && <p role="status" className="text-sm text-amber-300">يتطلب الطلب جلسة نشطة وتأكيد بيانات الموسم.</p>}
        {/* Form */}
        <div className="rounded-xl border p-4 space-y-3" style={{ background: 'rgb(var(--sahool-surface))', borderColor: 'rgb(var(--sahool-border))' }}>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <label className="flex flex-col gap-1">
              <span className="text-xs text-sahool-muted">المحصول</span>
              <select disabled={!enabled} value={crop} onChange={e => edit(setCrop, e.target.value)}
                className="px-3 py-2 rounded-lg text-sm" style={{ background: 'rgb(var(--sahool-surface-2))', border: '1px solid rgb(var(--sahool-border))', color: 'rgb(var(--sahool-text))' }}>
                <option value="">{UNSPECIFIED_CROP_LABEL}</option>
                {CROPS.map(c => <option key={c} value={c}>{c}</option>)}
              </select>
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-xs text-sahool-muted">الحقل</span>
              <select value={fieldId} onChange={e => setFieldId(e.target.value)}
                disabled={fieldsLoading || fieldsError || fields.length === 0}
                className="px-3 py-2 rounded-lg text-sm disabled:opacity-60" style={{ background: 'rgb(var(--sahool-surface-2))', border: '1px solid rgb(var(--sahool-border))', color: 'rgb(var(--sahool-text))' }}>
                <option value="">اختر الحقل</option>
                {fields.map((f) => <option key={f.id} value={f.id}>{f.name}{f.crop && f.crop !== '—' ? ` · ${f.crop}` : ''}</option>)}
              </select>
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-xs text-sahool-muted">معرّف المزرعة (اختياريّ — للصلاحيّة المحدودة)</span>
              <input disabled={!enabled} value={farmId} onChange={e => edit(setFarmId, e.target.value)} placeholder="farm_01"
                className="px-3 py-2 rounded-lg text-sm" style={{ background: 'rgb(var(--sahool-surface-2))', border: '1px solid rgb(var(--sahool-border))', color: 'rgb(var(--sahool-text))' }} />
            </label>
          </div>
          <div className="flex justify-end">
            <button onClick={submit} disabled={mut.isPending || !ready || conflict}
              className="flex items-center gap-2 px-5 py-2 rounded-lg text-sm font-semibold text-white disabled:opacity-60"
              style={{ background: '#16a34a' }}>
              <Sparkles className="w-4 h-4" />
              {mut.isPending ? 'جارٍ التوليد…' : retry ? 'أعد المحاولة بنفس الطلب' : 'اطلب توصية'}
            </button>
          </div>
        </div>

        {ready && mut.isError && <ErrorState title={mut.error instanceof RecommendationError
          ? mut.error.message : 'تعذّر تأكيد نتيجة الطلب. تحقّق من السجل قبل تكراره.'} />}

        {/* Result — FarmerView */}
        {res && (
          <div className="space-y-4">
            <div className="rounded-xl border p-5" style={{ background: '#1a2b21', borderColor: `${gradeColor}44` }}>
              <div className="flex items-center justify-between mb-3">
                <span className="text-xs px-2 py-0.5 rounded-full font-semibold" style={{ background: `${gradeColor}22`, color: gradeColor }}>
                  جودة: {grade}
                </span>
                <div className="flex items-center gap-3">
                  {asText(rec.status) && (
                    <span className="text-xs text-slate-400">الحالة: {asText(rec.status)}</span>
                  )}
                  {showGuidance && headline && <SpeakButton text={[headline, asText(rec.confidence), asText(rec.next_action_ar)].filter(Boolean).join('. ')} />}
                </div>
              </div>
              <div className="text-xl font-bold text-slate-100 mb-2 leading-relaxed">
                {headline || '—'}
              </div>
              {reviewOnly && (
                <p role="status" className="text-sm text-amber-300 mb-2">
                  للمراجعة البشريّة فقط. لا تُعدّ هذه النتيجة إذناً بالتنفيذ.
                </p>
              )}
              {res.delivered && (
                <p role="status" className="text-sm text-amber-200 mb-2">
                  {res.persisted === true && res.rec_id
                    ? 'حُفظت التوصية في السجل.'
                    : res.persisted === false
                      ? 'صدرت التوصية ولم تُحفظ. لا يمكن متابعة تنفيذها.'
                      : 'لم يتأكد حفظ التوصية. تحقّق من السجل قبل المتابعة.'}
                </p>
              )}
              {!res.delivered && res.reason_ar && (
                <p className="text-sm text-amber-300 mb-2">{res.reason_ar}</p>
              )}
              {asText(rec.confidence) && asText(rec.confidence) !== 'blocked' && (
                <div className="text-sm text-slate-300 bg-[#0d1611] rounded-lg px-3 py-2 mb-2">
                  📊 الثقة: {asText(rec.confidence)}
                </div>
              )}
              {/* حقول نصّيّة إرشاديّة إن توفّرت من المحرّك */}
              {showGuidance && ['next_action_ar', 'action_ar', 'recommendation_ar', 'note_ar'].map(k =>
                asText(rec[k]) ? (
                  <p key={k} className="text-sm text-slate-300 mt-1">{asText(rec[k])}</p>
                ) : null
              )}
              <div className="mt-3 pt-3 border-t flex flex-wrap gap-4 text-xs text-slate-400" style={{ borderColor: '#2d4a37' }}>
                <span>الإنتاج المتوقّع: {predicted == null ? 'غير معايَر بعد (لا رقم وهمي)' : `${asText(predicted)} ط/هـ`}</span>
                {showGuidance && res.cross_reference_note_ar && <span>{res.cross_reference_note_ar}</span>}
                {reviewOnly && asText(res.snapshot_id) && <span>مرجع بيانات الحقل · <bdi>{asText(res.snapshot_id)}</bdi></span>}
                {reviewOnly && res.persisted === true && asText(res.rec_id) && <span>مرجع السجل · <bdi>{asText(res.rec_id)}</bdi></span>}
              </div>
            </div>

            {/* BackendDetail toggle */}
            {showGuidance && <button onClick={() => setShowBackend(s => !s)}
              className="flex items-center gap-1.5 text-xs text-sahool-muted hover:text-slate-200">
              {showBackend ? <ChevronUp className="w-4 h-4" /> : <ChevronDown className="w-4 h-4" />}
              {showBackend ? 'إخفاء التفاصيل التقنية' : 'عرض التفاصيل التقنية (للمهندس)'}
            </button>}
            {showGuidance && showBackend && (
              <div className="rounded-xl border p-4 font-mono text-xs" style={{ background: '#0d1611', borderColor: '#334155' }}>
                <div className="text-emerald-400 mb-2">مخرجات المحرّك (rec_id: {res.rec_id ?? '—'})</div>
                {Object.entries(rec).map(([k, v]) => (
                  <div key={k} className="flex justify-between gap-3 py-0.5 border-b last:border-0" style={{ borderColor: '#1e293b' }}>
                    <span className="text-slate-500">{k}</span>
                    <span className="text-slate-300 text-left break-all">{asText(v) || '—'}</span>
                  </div>
                ))}
                <div className="flex justify-between py-0.5 mt-1">
                  <span className="text-slate-500">model_versions</span>
                  <span className="text-slate-300">{res.model_versions_count ?? 0}</span>
                </div>
              </div>
            )}
          </div>
        )}
      </section>
  );
}
