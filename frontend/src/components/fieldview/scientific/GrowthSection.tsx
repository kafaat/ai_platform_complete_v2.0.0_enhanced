import { useCropCard } from '../../../hooks/useApi';

interface GrowthProps {
  fieldId: string;
  seasonId: string;
  tenantId: string;
  sowingDate: string;
  asOf: string;
  season?: unknown;
  phenology: unknown;
  nitrogen: unknown;
}

const stages = ['initial', 'development', 'mid', 'late'];
const labels = ['التأسيس', 'الإشطاء', 'الاستطالة والإزهار', 'امتلاء الحب والنضج'];
const row = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const numeric = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0;
const day = (s: unknown): s is string => typeof s === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(s)
  && Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0, 10) === s;

function matches(v: Record<string, unknown>, p: GrowthProps) {
  return (v.tenant_id === undefined || v.tenant_id === p.tenantId)
    && (v.field_id === undefined || v.field_id === p.fieldId)
    && (v.season_id === undefined || v.season_id === p.seasonId);
}

// These are teaching glyphs for broad windows, never phenological observations.
function Wheat({ index }: { index: number }) {
  const color = index === 3 ? '#c28e37' : '#41956b';
  return (
    <svg viewBox="0 0 64 92" width="100%" height="74" aria-hidden="true">
      <path d="M4 86H60" stroke="#ae8256" strokeWidth="2" />
      {(index ? [-1, 0, 1] : [0]).map(offset => (
        <g key={offset} transform={`rotate(${offset * (index === 1 ? 25 : 13)} 32 86)`} fill={color}>
          <path d={`M32 86V${[66, 49, 32, 29][index]}`} stroke={color} strokeWidth="2.6" />
          <path d="M32 80Q29 62 12 61Q25 70 32 80M32 73Q37 58 51 60Q40 63 32 73" />
          {index > 0 && <path d="M32 62Q31 41 16 39L32 62M32 56Q38 36 49 37L32 56" />}
          {index > 1 && [0, 1, 2, 3].map(i => (
            <path key={i} transform={`translate(0 ${i * 5})`} d="M32 18Q25 16 26 8Q33 12 32 18Q39 16 38 8Q31 12 32 18" />
          ))}
        </g>
      ))}
    </svg>
  );
}

function demand(rows: Record<string, unknown>[], key: string, index: number) {
  const parts = rows.map(r => row(r.nutrient_demand)[key]);
  if (index < 0 || !parts.every(numeric) || Math.abs(parts.reduce((a, b) => a + b, 0) - 1) > 0.00001) return '—';
  return Math.round(parts[index] * 100) + '٪';
}

export function GrowthSection(p: GrowthProps) {
  const cardQuery = useCropCard('wheat');
  const card = row(cardQuery.isError ? null : cardQuery.data?.card);
  const reference = row(card.phenology).stages;
  const rows = card.crop_id === 'wheat' && Array.isArray(reference) ? reference.map(row) : [];
  const s = row(p.season);
  const ph = row(p.phenology);
  const n = row(p.nitrogen);
  if (!p.tenantId || !p.fieldId || !p.seasonId || !day(p.asOf) || !day(p.sowingDate)
    || p.asOf < p.sowingDate || !matches(s, p) || s.field_id !== p.fieldId || s.season_id !== p.seasonId
    || s.sowing_date !== p.sowingDate || s.status !== 'active') {
    return <p>تعذّرت مطابقة موسم القمح مع التاريخ والحقل.</p>;
  }
  const now = Date.now();
  const elapsed = (Date.parse(p.asOf) - Date.parse(p.sowingDate)) / 86400000;
  // A historical day uses calendar boundaries, never today's GDD status.
  const scoped = ph.available === true && ph.tenant_id === p.tenantId && ph.field_id === p.fieldId
    && ph.season_id === p.seasonId && ph.sowing_date === p.sowingDate && ph.crop_id === 'wheat'
    && ph.cultivar === s.cultivar && ph.as_of === new Date(now).toISOString().slice(0, 10);
  const through = ph.accumulated_gdd_through;
  const thermalStage = stages.indexOf(String(row(ph.current_stage).stage));
  const thermal = scoped && ph.as_of === p.asOf && ph.stage_source === 'gdd'
    && numeric(ph.accumulated_gdd) && day(through) && through >= p.sowingDate && through <= p.asOf && thermalStage >= 0;
  const observed = scoped && Array.isArray(ph.bbch_observations) ? ph.bbch_observations.map(row).filter(o =>
    matches(o,p) && ['agronomist','field_scout','farmer'].includes(String(o.source))
    && typeof o.stage === 'string' && /^bbch:\d{2}$/.test(o.stage)
    && typeof o.observation_id === 'string' && o.observation_id.trim()
    && typeof o.evidence_digest === 'string' && /^[a-f0-9]{64}$/.test(o.evidence_digest)
    && typeof o.observed_at === 'string' && day(o.observed_at.slice(0,10)) && /T.*(Z|[+-]\d\d:\d\d)$/.test(o.observed_at)
    // The server binds each record to this season from the farm's own sowing morning on. That
    // morning may still be the day before in UTC, so the first day is not judged again here.
    && Date.parse(o.observed_at) >= Date.parse(p.sowingDate) - 86400000 && Date.parse(o.observed_at) <= now
    && Date.parse(o.observed_at) < Date.parse(p.asOf)+86400000) : [];
  const projected = scoped
    && ph.crop_id === 'wheat' && Array.isArray(ph.timeline) ? ph.timeline.map(row) : [];
  // Prefer the canonical wheat card if projection layout or boundaries drift.
  const calendar = rows.length ? rows : projected;
  const valid = calendar.length === stages.length && calendar.every((r, i) =>
    r.stage === stages[i] && r.day_start === (i ? calendar[i - 1].day_end : 0)
    && numeric(r.day_start) && numeric(r.day_end) && Number.isInteger(r.day_end) && r.day_end > r.day_start);
  const active = valid ? calendar.findIndex(r => numeric(r.day_end) && elapsed < r.day_end) : -1;
  const aligned = valid && rows.length === stages.length && rows.every((r, i) =>
    r.stage === stages[i] && r.day_start === calendar[i].day_start && r.day_end === calendar[i].day_end);
  const events = Array.isArray(s.stages) ? s.stages.map(row).filter(r =>
    day(r.date) && r.date >= p.sowingDate && r.date <= p.asOf && typeof r.name === 'string' && r.name.trim())
    .sort((a, b) => String(b.date).localeCompare(String(a.date))) : [];
  const last = events[0];
  const ran = s.sim_ran_at;
  const hasRun = typeof ran === 'string' && day(ran.slice(0, 10)) && /T.*(Z|[+-]\d\d:\d\d)$/.test(ran)
    && Number.isFinite(Date.parse(ran)) && Date.parse(ran) >= Date.parse(p.sowingDate)
    && Date.parse(ran) <= now && Date.parse(ran) < Date.parse(p.asOf) + 86400000;
  const recommendation = matches(n, p) && n.tenant_id === p.tenantId && n.field_id === p.fieldId
    && n.season_id === p.seasonId && n.as_of === p.asOf && numeric(n.recommended_n_kg_ha)
    ? n.recommended_n_kg_ha : null;
  return (
    <section aria-label="نمو القمح وتغذيته" style={{ lineHeight: 1.7 }}>
      <h4>القمح · {elapsed} يومًا بعد البذار</h4>
      <p>{thermal ? `GDD · طقس الموسم حتى ${through} · ${ph.accumulated_gdd} درجة يوم · ${labels[thermalStage]}`
        : 'لا تتوفر مرحلة حرارية مطابقة لهذا اليوم. العرض التقويمي مرجعي فقط.'}</p>
      {observed.length ? observed.map(o => <p key={String(o.observation_id)}>BBCH · {String(o.stage).slice(5)} · {String(o.observed_at)} · {String(o.source)} · {String(o.observation_id)}</p>)
        : <p>لا يوجد رصد BBCH موثّق في البيانات المعروضة.</p>}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4,minmax(0,1fr))', gap: 4, textAlign: 'center' }}>
        {labels.map((label, i) => <div key={label} aria-current={active === i ? 'step' : undefined}
          style={{ borderBottom: active === i ? '3px solid #41956b' : '1px solid #929292', overflowWrap: 'anywhere' }}>
          <Wheat index={i} />{label}
          {valid && <div dir="ltr">{String(calendar[i].day_start)}–{Number(calendar[i].day_end) - 1}</div>}
        </div>)}
      </div>
      <p>التقدير التقويمي · {labels[active] ?? 'خارج النطاق أو لا تتوفر مراحل متسقة'}</p>
      <p>آخر إدخال في سجل الموسم · {last ? `${last.date} · ${last.name}` : 'غير متاح'}</p>
      <small>الرسوم تعليمية. الإدخال اليدوي لا يثبت رصد BBCH.</small>
      <table style={{ width: '100%', textAlign: 'center' }}>
        <caption>حصة المرحلة من الطلب الموسمي التقريبي · بطاقة القمح</caption>
        <thead><tr><th>نيتروجين</th><th>فوسفور</th><th>بوتاسيوم</th></tr></thead>
        <tbody><tr>{['n_fraction', 'p_fraction', 'k_fraction'].map(key =>
          <td key={key}>{aligned ? demand(rows, key, active) : '—'}</td>)}</tr></tbody>
      </table>
      <p>توصية النيتروجين المؤرخة · {recommendation === null ? 'غير متاحة' : `${recommendation} كغ/هكتار`}</p>
      <small>الحصص مرجعية. الإضافة الفعلية والامتصاص يحتاجان إلى أدلة مستقلة.</small>
      <h4>محاكاة الموسم المحفوظة</h4>
      {hasRun ? <>
        <p>وقت التشغيل · <bdi>{ran}</bdi></p>
        <p>الغلة المقدّرة · {numeric(s.sim_yield_kg_ha) ? `${s.sim_yield_kg_ha} كغ/هكتار` : 'غير متاحة'}</p>
        <p>الماء في المحاكاة · {numeric(s.sim_water_mm) ? `${s.sim_water_mm} ملم` : 'غير متاح'}</p>
        <small>ملخص استكشافي دون سلسلة يومية أو بصمة مدخلات. لا يُستخدم لتشغيل الري.</small>
      </> : <p>لا تتوفر محاكاة مؤرخة حتى اليوم المحدد.</p>}
      {p.asOf === new Date(now).toISOString().slice(0, 10) && <p>الغلة المسجّلة للموسم دون تاريخ رصد · {numeric(s.actual_yield_kg_ha)
        ? `${s.actual_yield_kg_ha} كغ/هكتار` : 'غير متاحة'}</p>}
    </section>
  );
}
