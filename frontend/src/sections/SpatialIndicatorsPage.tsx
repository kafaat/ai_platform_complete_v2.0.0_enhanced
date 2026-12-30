import IndicatorObservations from "./IndicatorObservations";
import { useState, useMemo, useEffect } from "react";
import {
  useIndicatorGrid, useFieldPrescription, useIndicatorsCatalog,
  type GridIndex, type IndicatorGridResponse, type CatalogIndicator,
} from "../hooks/useApi";
import { fetchFieldImageryAvailableDates, type FieldImageryDateOption } from '../services/api';
import FieldIndicatorMap from "../components/FieldIndicatorMap";
import { GradientScale, SegmentedScale, type ScaleBand } from "../components/insights/ScaleLegend";
import FieldSelector from "../components/FieldSelector";
import { DIAGNOSTIC_ONLY_AR, OLDER_VERSION_AR, isApproved } from "../lib/imageApproval";
import { zoneSamplePoint } from "../lib/indicatorGridGeo";
import { useSelectedField } from "../hooks/useSelectedField";

// ════════════════════════════════════════════════════════════
// SAHOOL — صفحة المؤشرات المكانية (Spatial Indicators View)
// تعرض شبكة المؤشر لكل بكسل فوق الحقل من raster-service (Sentinel-2 / Element84):
//   • شبكة NDVI/NDMI/الملوحة فوق الحقل (بلاطات ملوّنة لكل بكسل)
//   • مناطق الاهتمام (zones) القادمة من الـ backend
//   • إحصاء الحقل (stats) القادم من الـ backend
//   • سقوط آمن (fallback) إلى محاكاة توضيحيّة عند فشل الجلب أو غياب البيانات الحقيقية
// ════════════════════════════════════════════════════════════

const FIELD_BBOX = { minLon: 45.300, minLat: 16.150, maxLon: 45.307, maxLat: 16.157 };
const GRID = 24; // أبعاد شبكة المحاكاة الاحتياطيّة (الشبكة الحقيقيّة تأتي بأبعادها من الـ backend)

// ── بيانات وصف المؤشّر المحلّيّة (عرض + عتبات المحاكاة) ───────────────────────
// خريطة بيانات وصفيّة محلّيّة: الاسم/التسمية للعرض، و(lowIsProblem/healthy) عتباتٌ
// تحتاجها المحاكاة الاحتياطيّة (genGrid/detectZones/pixelColor). لا نختلق عتبات
// لمؤشّر لا نملك له بيانات هنا — الكتالوج يقرّر التوفّر، وهذه الخريطة تقرّر العرض.
const IND_META = {
  ndvi: { name: "NDVI", label: "صحة الغطاء النباتي", lowIsProblem: true, healthy: 0.7 },
  ndmi: { name: "NDMI", label: "رطوبة المحتوى", lowIsProblem: true, healthy: 0.5 },
  salinity: { name: "SI", label: "مؤشر الملوحة", lowIsProblem: false, healthy: 0.2 },
  // Sprint 5b — مؤشّرات موسّعة (band-math + بلاطات في raster-service)
  ndre: { name: "NDRE", label: "النيتروجين (red-edge)", lowIsProblem: true, healthy: 0.4 },
  msavi: { name: "MSAVI", label: "تصحيح تربة ذاتي", lowIsProblem: true, healthy: 0.6 },
  moisture: { name: "الرطوبة", label: "محتوى الرطوبة (NDMI)", lowIsProblem: true, healthy: 0.5 },
} as const;

type IndexKey = keyof typeof IND_META;

// قائمة احتياطيّة للمؤشّرات القابلة للعرض إن تعذّر الكتالوج — كي لا تنكسر الصفحة.
// تقتصر على ما نملك له بيانات وصفيّة محلّيّة (عتبات المحاكاة).
const FALLBACK_RENDERABLE: IndexKey[] = ["ndvi", "ndmi", "salinity", "ndre", "msavi"];

type Cell = number | null;
type Grid = Cell[][];
type Zone = {
  id: string;
  lon: string; lat: string; pixels: number; meanVal: string;
  fieldMean: string; severity: keyof typeof SEV_AR; comp: number[][];
  approx?: boolean; // الإحداثيّة من استيفاء bbox (لا تحويل شبكة) ⇒ تُوسَم «≈»
};

// ── محاكاة احتياطيّة (تُستخدم فقط عند تعذّر البيانات الحقيقيّة) ─────────────
function genGrid(indexKey: IndexKey, seed: number): number[][] {
  const idx = IND_META[indexKey];
  const base = idx.healthy;
  const g: number[][] = [];
  let s = seed;
  const rand = () => { s = (s * 9301 + 49297) % 233280; return s / 233280; };
  for (let r = 0; r < GRID; r++) {
    const row: number[] = [];
    for (let c = 0; c < GRID; c++) {
      let v: number;
      const inPatch = r >= 2 && r <= 7 && c >= 2 && c <= 8;
      if (idx.lowIsProblem) {
        v = inPatch ? 0.30 + rand() * 0.06 : base + (rand() - 0.5) * 0.10;
      } else {
        v = inPatch ? 0.55 + rand() * 0.08 : base + (rand() - 0.5) * 0.08;
      }
      row.push(Math.max(0, Math.min(1, v)));
    }
    g.push(row);
  }
  return g;
}

// إحصاء الحقل (يتجاهل الخلايا الفارغة null)
function computeStats(grid: Grid) {
  const flat = grid.flat().filter((v): v is number => v != null);
  if (flat.length === 0) return { mean: 0, sd: 0 };
  const mean = flat.reduce((a, b) => a + b, 0) / flat.length;
  const sd = Math.sqrt(flat.reduce((a, b) => a + (b - mean) ** 2, 0) / flat.length);
  return { mean, sd };
}

// كشف مناطق الاهتمام محليّاً (يُستخدم فقط في وضع المحاكاة الاحتياطي)
function detectZones(grid: Grid, indexKey: IndexKey, rows: number, cols: number, thresholdStd = 1.0, minCluster = 3): Zone[] {
  const idx = IND_META[indexKey];
  const { mean, sd } = computeStats(grid);
  if (sd === 0) return [];
  const mask = grid.map(row => row.map(v =>
    v == null ? false : (idx.lowIsProblem ? v < mean - thresholdStd * sd : v > mean + thresholdStd * sd)
  ));
  const seen = new Set<string>();
  const clusters: number[][][] = [];
  for (let r = 0; r < rows; r++) for (let c = 0; c < cols; c++) {
    if (mask[r][c] && !seen.has(`${r},${c}`)) {
      const stack: number[][] = [[r, c]], comp: number[][] = [];
      while (stack.length) {
        const popped = stack.pop();
        if (!popped) break;
        const [cr, cc] = popped;
        const k = `${cr},${cc}`;
        if (seen.has(k) || cr < 0 || cr >= rows || cc < 0 || cc >= cols || !mask[cr][cc]) continue;
        seen.add(k); comp.push([cr, cc]);
        stack.push([cr + 1, cc], [cr - 1, cc], [cr, cc + 1], [cr, cc - 1]);
      }
      if (comp.length >= minCluster) clusters.push(comp);
    }
  }
  return clusters.map((comp, ci) => {
    const rs = comp.map(p => p[0]), cs = comp.map(p => p[1]);
    const cr = rs.reduce((a, b) => a + b, 0) / rs.length;
    const cc = cs.reduce((a, b) => a + b, 0) / cs.length;
    const lon = FIELD_BBOX.minLon + (cc + 0.5) / cols * (FIELD_BBOX.maxLon - FIELD_BBOX.minLon);
    const lat = FIELD_BBOX.maxLat - (cr + 0.5) / rows * (FIELD_BBOX.maxLat - FIELD_BBOX.minLat);
    const vals = comp.map(([r, c]) => grid[r][c]).filter((v): v is number => v != null);
    const mv = vals.reduce((a, b) => a + b, 0) / vals.length;
    const dev = Math.abs(mv - mean) / sd;
    const sev: Zone["severity"] = dev >= 2 ? "high" : dev >= 1.5 ? "medium" : "low";
    return {
      id: `local-${ci}`,
      lon: lon.toFixed(5), lat: lat.toFixed(5),
      pixels: comp.length, meanVal: mv.toFixed(3), fieldMean: mean.toFixed(3),
      severity: sev, comp,
    };
  }).sort((a, b) => b.pixels - a.pixels);
}

// تحويل zones القادمة من الـ backend إلى الشكل المعروض.
// نقطة العيّنة (📍) = مركز خليّة **صالحة** من خلايا المنطقة نفسها (الأقرب لمتوسّط مواضعها)،
// محسوبة بتحويل الشبكة grid_identity لا باستيفاء bbox — متوسّط خلايا متفرّقة قد يقع في
// خليّة بلا بيانات، وbbox غلاف مُحوَّل لا يعكس شبكة مُدارة/مُسقَطة. بلا هويّة ⇒ تقريبيّ (≈).
function mapApiZones(resp: IndicatorGridResponse): Zone[] {
  const fieldMean = resp.stats.mean;
  return resp.zones.map((z, zi) => {
    const pt = zoneSamplePoint(resp, z.cells);
    return {
      id: z.id || `api-${zi}`,
      lon: pt ? pt.lon.toFixed(5) : "—", lat: pt ? pt.lat.toFixed(5) : "—",
      approx: !pt || pt.method !== "affine",
      pixels: z.cells.length, meanVal: z.mean.toFixed(3), fieldMean: fieldMean.toFixed(3),
      severity: z.severity, comp: z.cells.map(([r, c]) => [r, c]),
    };
  }).sort((a, b) => b.pixels - a.pixels);
}

// لون البكسل حسب القيمة والمؤشر
function pixelColor(v: number, indexKey: IndexKey) {
  const idx = IND_META[indexKey];
  let t = idx.lowIsProblem ? v : 1 - v; // t: 1=صحي, 0=مشكلة
  t = Math.max(0, Math.min(1, t));
  if (t > 0.75) return "#1a7a3c";
  if (t > 0.55) return "#5c9a2e";
  if (t > 0.4) return "#b8920f";
  if (t > 0.25) return "#c75416";
  return "#a32014";
}

// ألوان السلّم من مشكلة→صحّيّ (نفس عتبات pixelColor على محور t).
const _RAMP_PROBLEM_TO_HEALTHY = ["#a32014", "#c75416", "#b8920f", "#5c9a2e", "#1a7a3c"];

// يبني سلّم المؤشّر المختار ديناميّاً: تدرّج لوني على محور القيمة + نطاقات بعناوين
// + شرح «كيف نقرأ». يحترم اتّجاه المؤشّر (lowIsProblem) فيقلب الألوان للملوحة.
function buildIndicatorScale(indexKey: IndexKey): {
  gradient: string[];
  bands: ScaleBand[];
  howToRead: string;
} {
  const idx = IND_META[indexKey];
  const cuts = [0.25, 0.4, 0.55, 0.75];
  // ترتيب الألوان على محور القيمة المتصاعد: lowIsProblem ⇒ منخفض=مشكلة (أحمر) فالألوان
  // كما هي؛ غير ذلك (ملوحة) ⇒ منخفض=صحّيّ فنعكس الألوان.
  const colorsAsc = idx.lowIsProblem ? _RAMP_PROBLEM_TO_HEALTHY : [..._RAMP_PROBLEM_TO_HEALTHY].reverse();
  const labelsAsc = idx.lowIsProblem
    ? ["حرج", "ضعيف", "متوسّط", "جيّد", "ممتاز"]
    : ["منخفض", "خفيف", "متوسّط", "مرتفع", "شديد"];
  const edges = [0, ...cuts, 1.01];
  const bands: ScaleBand[] = colorsAsc.map((color, i) => ({
    color,
    label: labelsAsc[i],
    from: edges[i],
    to: edges[i + 1],
  }));
  const howToRead = idx.lowIsProblem
    ? `«${idx.name}» — ${idx.label}. القيم الأعلى أفضل؛ المرجع الصحّيّ ≈ ${idx.healthy.toFixed(2)}. ` +
      `القيم المنخفضة (يسار السلّم) تشير إلى إجهاد محتمل (نقص ريّ/تغذية أو ملوحة أو إصابة) ويُنصح بتحقّق ميدانيّ.`
    : `«${idx.name}» — ${idx.label}. القيم الأقلّ أفضل؛ الحدّ المقبول ≈ ${idx.healthy.toFixed(2)}. ` +
      `القيم المرتفعة (يمين السلّم) تشير إلى ملوحة أعلى محتملة؛ أكّدها بعيّنة تربة، ولا يُبدأ الغسيل قبل التحقّق من الصرف ومنسوب الماء الأرضيّ والصوديوم.`;
  return { gradient: colorsAsc, bands, howToRead };
}

const SEV_AR = { high: "🔴 شديد", medium: "🟡 متوسط", low: "🟢 طفيف" };


export default function SpatialView() {
  const [indexKey, setIndexKey] = useState<IndexKey>("ndvi");
  const [tIdx, setTIdx] = useState(0);
  const [selectedZone, setSelectedZone] = useState<Zone | null>(null);
  const [viewMode, setViewMode] = useState<"grid" | "map">("grid");
  const { fieldId, field } = useSelectedField();

  // مبدّل المؤشّر مدفوع بكتالوج المؤشّرات الخلفيّ (renderable=قابل للعرض المكانيّ)
  // مقاطَعاً مع البيانات الوصفيّة المحلّيّة (IND_META) — لا نعرض مؤشّراً لا نملك
  // له عتبات محاكاة محلّيّاً (صدق: لا نختلق عتبات لمؤشّر مجهول). الاسم من
  // IND_META؛ التوفّر من الكتالوج. عند تعذّر الكتالوج نسقط لقائمة احتياطيّة
  // فلا تنكسر الصفحة. النتيجة دائماً ضمن مفاتيح IND_META فتبقى آمنة الأنواع.
  const catalogQ = useIndicatorsCatalog();
  const indices = useMemo<IndexKey[]>(() => {
    const items = Array.isArray(catalogQ.data?.indicators)
      ? catalogQ.data.indicators
      : null;
    const ids: string[] = items
      ? items.filter((i: CatalogIndicator) => i?.renderable).map((i: CatalogIndicator) => String(i.id))
      : FALLBACK_RENDERABLE;
    const keys = ids.filter((id): id is IndexKey => id in IND_META);
    // ضمان وجود عنصر واحد على الأقلّ كي يبقى المبدّل صالحاً ولا يفرغ المختار.
    return keys.length ? keys : FALLBACK_RENDERABLE;
  }, [catalogQ.data]);

  // إن سقط المؤشّر المختار خارج القائمة المتاحة (تغيّر الكتالوج)، نعود لأوّل متاح.
  const activeKey: IndexKey = indices.includes(indexKey) ? indexKey : indices[0];

  const [availableDates, setAvailableDates] = useState<FieldImageryDateOption[]>([]);
  const [datesContext, setDatesContext] = useState('');
  const [datesError, setDatesError] = useState(false);
  useEffect(() => {
    let alive = true;
    setTIdx(0); setAvailableDates([]); setDatesError(false);
    if (fieldId) fetchFieldImageryAvailableDates(fieldId, activeKey).then((dates) => {
      if (alive) { setAvailableDates(dates); setDatesContext(`${fieldId}:${activeKey}`); }
    }).catch(() => { if (alive) setDatesError(true); });
    return () => { alive = false; };
  }, [fieldId, activeKey]);
  const timeline = [{ date: 'latest', cloud_pct: null }, ...(datesContext === `${fieldId}:${activeKey}` ? availableDates : [])];
  const apiDate = timeline[tIdx]?.date ?? 'latest';
  const { data: gridResp, isLoading, isError } = useIndicatorGrid(
    fieldId,
    activeKey as GridIndex,
    apiDate,
  );

  // وصفة مناطق الإدارة (VRT) — تقسيم كوانتايل + معدّل موصى به لكلّ منطقة.
  // base_rate إرشادي (كغ/هـ مثلاً)؛ المعدّل النهائي قرار agronomic يحتاج تحقّقاً.
  const { data: rxResp } = useFieldPrescription(fieldId, activeKey as GridIndex, apiDate, {
    nZones: 3,
    baseRate: 100,
    strategy: "compensate",
  });

  // هل لدينا بيانات حقيقيّة قابلة للعرض؟ (نتحقّق من zones/stats أيضاً لا الـgrid فقط —
  // وإلّا mapApiZones/fieldStats ينهاران على استجابة بشكل ناقص: zones.map / stats.mean)
  const hasReal =
    !!fieldId &&
    !!gridResp &&
    gridResp.real_data &&
    Array.isArray(gridResp.grid) &&
    gridResp.grid.length > 0 &&
    Array.isArray(gridResp.zones) &&
    !!gridResp.stats;

  // الشبكة المعروضة: حقيقيّة إن توفّرت، وإلا محاكاة احتياطيّة
  const { grid, rows, cols } = useMemo<{ grid: Grid; rows: number; cols: number }>(() => {
    if (hasReal && gridResp) {
      return { grid: gridResp.grid, rows: gridResp.rows, cols: gridResp.cols };
    }
    return { grid: genGrid(activeKey, 42 + tIdx * 7), rows: GRID, cols: GRID };
  }, [hasReal, gridResp, activeKey, tIdx]);

  const zones = useMemo<Zone[]>(() => {
    if (hasReal && gridResp) return mapApiZones(gridResp);
    return detectZones(grid, activeKey, rows, cols);
  }, [hasReal, gridResp, grid, activeKey, rows, cols]);

  const fieldStats = useMemo(() => {
    if (hasReal && gridResp) return { mean: gridResp.stats.mean, sd: 0 };
    return computeStats(grid);
  }, [hasReal, gridResp, grid]);

  // A refused image is shown as it came, and says nothing about the field's state.
  const refused = hasReal && !isApproved(gridResp?.indicator_product);

  const idx = IND_META[activeKey];

  const interp = (k: IndexKey) => {
    const m: Partial<Record<IndexKey, string>> = {
      ndvi: "غطاء نباتي ضعيف — فرضيات: ملوحة، نقص ري، نقص تغذية، أو إصابة. يحتاج تحقّقاً ميدانياً.",
      ndmi: "رطوبة منخفضة — منطقة جافة محتملة. راجع توزيع الري.",
      salinity: "مؤشر ملوحة مرتفع — بقعة مالحة محتملة. خذ عينة تربة (S3).",
      ndre: "إشارة نيتروجين منخفضة (red-edge) — قد تحتاج تسميداً موجّهاً. أكّد ميدانياً.",
      msavi: "غطاء نباتي ضعيف (تصحيح تربة) — تربة عارية أو نموّ متأخّر محتمل.",
      moisture: "رطوبة منخفضة — منطقة جافة محتملة. راجع توزيع الري.",
    };
    return m[k] ?? "قراءة شاذّة — تحتاج تحقّقاً ميدانياً.";
  };

  const zoneCells = new Set<string>();
  zones.forEach((z) => z.comp.forEach(([r, c]) => zoneCells.add(`${r},${c}`)));

  // ── إطار الحقل لعرض الخريطة (بلاطات المؤشر) ──
  // نفضّل bbox الحقيقي من الـ backend، وإلا الإطار الثابت للحقل التجريبي.
  const bbox = hasReal && gridResp ? gridResp.bbox : ([
    FIELD_BBOX.minLon, FIELD_BBOX.minLat, FIELD_BBOX.maxLon, FIELD_BBOX.maxLat,
  ] as [number, number, number, number]);
  // مضلع تقريبي من الإطار (يُستخدم لحدّ الحقل والـ fitBounds في عرض الخريطة)
  const fieldPolygon: [number, number][] = [
    [bbox[1], bbox[0]], [bbox[1], bbox[2]], [bbox[3], bbox[2]], [bbox[3], bbox[0]],
  ];

  return (
    <div dir="rtl" style={{
      fontFamily: "'Noto Kufi Arabic', system-ui, sans-serif",
      background: "linear-gradient(160deg, #14201a 0%, #1c2b22 100%)",
      minHeight: "100vh", color: "#e8eee9", padding: "clamp(8px, 2vw, 24px)",
    }}>
      <style>{`@import url('https://fonts.googleapis.com/css2?family=Noto+Kufi+Arabic:wght@400;600;800&display=swap');`}</style>

      {/* العنوان */}
      <div style={{ marginBottom: 20, borderBottom: "2px solid #2d4a37", paddingBottom: 16 }}>
        <div style={{ fontSize: 13, color: "#7fae8c", letterSpacing: 1, fontWeight: 600 }}>
          سهول · المؤشرات المكانية
        </div>
        <h1 style={{ fontSize: 26, fontWeight: 800, margin: "4px 0 0", color: "#fff" }}>
          الحقل المحدّد <span style={{ fontSize: 14, color: "#7fae8c", fontWeight: 400 }}>(المؤشرات المكانية)</span>
        </h1>
      </div>

      <FieldSelector label="الحقل للمؤشرات المكانية" />
      <IndicatorObservations fieldId={fieldId} indicator={activeKey} />
      {field ? <div style={{ marginBottom: 12, color: "#9cb8a3", fontSize: 12 }}>الحقل النشط: <b>{field.name}</b> · {field.crop || "—"}</div> : null}

      {/* شريط مصدر البيانات: حقيقيّة أو محاكاة توضيحيّة (صدق المصدر) */}
      {hasReal ? (
        <div style={{
          marginBottom: 16, padding: "12px 16px", borderRadius: 10,
          ...(gridResp?.successor_unreadable
            ? { background: "#3a2e14", border: "1px solid #7a5a1a", color: "#f0d68a" }
            : { background: "#13301f", border: "1px solid #2d6a3e", color: "#9fe6b4" }),
          fontSize: 13, fontWeight: 600,
        }}>
          {gridResp?.successor_unreadable ? "⚠️" : "✅"} بيانات حقيقية من {gridResp?.grid_identity?.camera === "drone" ? "صورة درون" : "Sentinel-2"}{gridResp ? ` · ${gridResp.date} · ${gridResp.rows}×${gridResp.cols} بكسل` : ""}
        </div>
      ) : (
        <div style={{
          marginBottom: 16, padding: "12px 16px", borderRadius: 10,
          background: "#3a2e14", border: "1px solid #7a5a1a", color: "#f0d68a",
          fontSize: 13, fontWeight: 600,
        }}>
          ⚠️ عرض توضيحي: تعذّر جلب شبكة Sentinel الحقيقيّة{isLoading ? " (جارٍ التحميل…)" : isError ? " (خطأ في الاتصال)" : ""} —
          الشبكة أدناه بيانات محاكاة لتوضيح الواجهة فقط، وليست قراءات فعليّة لحقلك. لا تتّخذ قرارات ريّ أو تسميد بناءً عليها.
        </div>
      )}

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,340px)]">
        {/* العمود الأيمن: الخريطة */}
        <div>
          {/* اختيار المؤشر — مدفوع بالكتالوج (renderable) ∩ البيانات الوصفيّة المحلّيّة */}
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 14 }}>
            {indices.map((k) => {
              const v = IND_META[k];
              return (
                <button key={k} onClick={() => { setIndexKey(k); setSelectedZone(null); }}
                  style={{
                    flex: 1, padding: "10px 8px", borderRadius: 10, cursor: "pointer",
                    border: activeKey === k ? "2px solid #5cbf6e" : "1px solid #2d4a37",
                    background: activeKey === k ? "#1f3a2a" : "transparent",
                    color: activeKey === k ? "#fff" : "#9cb8a3", fontWeight: 600,
                    fontFamily: "inherit", transition: "all .2s",
                  }}>
                  <div style={{ fontSize: 15 }}>{v.name}</div>
                  <div style={{ fontSize: 10, opacity: .7 }}>{v.label}</div>
                </button>
              );
            })}
          </div>

          {/* مبدّل العرض: شبكة البكسل (Grid) ↔ خريطة حقيقية ببلاطات المؤشر (Map) */}
          <div style={{ display: "flex", gap: 6, marginBottom: 12 }}>
            {([
              { k: "grid" as const, label: "🔲 شبكة البكسل" },
              { k: "map" as const, label: "🗺 خريطة (بلاطات)" },
            ]).map(({ k, label }) => (
              <button key={k} onClick={() => setViewMode(k)}
                style={{
                  flex: 1, padding: "8px 10px", borderRadius: 8, cursor: "pointer",
                  border: viewMode === k ? "2px solid #5cbf6e" : "1px solid #2d4a37",
                  background: viewMode === k ? "#1f3a2a" : "transparent",
                  color: viewMode === k ? "#fff" : "#9cb8a3", fontWeight: 600,
                  fontFamily: "inherit", fontSize: 13, transition: "all .2s",
                }}>
                {label}
              </button>
            ))}
          </div>

          {viewMode === "map" ? (
            <>
              {/* خريطة حقيقية ببلاطات المؤشر مقصوصة فوق الحقل */}
              <FieldIndicatorMap
                fieldId={fieldId}
                index={activeKey as GridIndex}
                date={apiDate}
                fieldPolygon={fieldPolygon}
                fallbackBounds={bbox}
                basemap="satellite"
              />
              {!hasReal && (
                <div style={{
                  marginTop: 10, padding: "10px 14px", borderRadius: 10,
                  background: "#3a2e14", border: "1px solid #7a5a1a", color: "#f0d68a",
                  fontSize: 12, fontWeight: 600,
                }}>
                  ⚠️ لا توجد بيانات حقيقية لهذا المؤشر/التاريخ — قد تظهر البلاطات فارغة.
                  العرض أعلاه للتوضيح فقط؛ لا تتّخذ قرارات ميدانية بناءً عليه.
                </div>
              )}
            </>
          ) : (
          /* الشبكة فوق الخريطة */
          <div style={{
            position: "relative", borderRadius: 14, overflow: "hidden",
            border: "1px solid #2d4a37", background: "#0d1611",
            boxShadow: "0 8px 32px rgba(0,0,0,.4)",
          }}>
            <div style={{
              display: "grid", gridTemplateColumns: `repeat(${cols}, 1fr)`,
              gap: 1, padding: 8, aspectRatio: "1",
            }}>
              {grid.map((row, r) => row.map((v, c) => {
                const inZone = zoneCells.has(`${r},${c}`);
                const inSel = selectedZone && selectedZone.comp.some(([zr, zc]) => zr === r && zc === c);
                if (v == null) {
                  // خلية خارج الحقل / لا بيانات → شفّافة
                  return <div key={`${r}-${c}`} title="لا بيانات" style={{ background: "transparent", borderRadius: 2 }} />;
                }
                return (
                  <div key={`${r}-${c}`} title={`${idx.name}=${v.toFixed(2)}`}
                    style={{
                      background: pixelColor(v, activeKey), borderRadius: 2,
                      outline: inSel ? "2px solid #fff" : inZone ? "1px solid rgba(255,255,255,.5)" : "none",
                      outlineOffset: -1, transition: "outline .2s",
                    }} />
                );
              }))}
            </div>
            {/* مؤشر الاتجاه */}
            <div style={{
              position: "absolute", top: 12, right: 12, background: "rgba(13,22,17,.85)",
              borderRadius: 8, padding: "4px 10px", fontSize: 11, color: "#7fae8c",
            }}>ش ↑ · {(hasReal && gridResp ? gridResp.bbox[3] : FIELD_BBOX.maxLat).toFixed(3)}°N</div>
          </div>
          )}

          {/* سلّم المؤشّر الديناميكيّ + كيف نقرأه (يتبع المؤشّر المختار) */}
          {(() => {
            const sc = buildIndicatorScale(activeKey);
            const mean = !refused && Number.isFinite(fieldStats.mean) ? fieldStats.mean : null;
            return (
              <div style={{ marginTop: 14, background: "rgb(var(--sahool-surface))", border: "1px solid rgb(var(--sahool-border))", borderRadius: 12, padding: 14, display: "grid", gap: 12 }}>
                <GradientScale
                  title={`سلّم ${idx.name}`}
                  colors={sc.gradient}
                  min={0}
                  max={1}
                  value={mean}
                  unit=""
                  formatValue={(v) => v.toFixed(2)}
                />
                <SegmentedScale bands={sc.bands} value={mean} title="التصنيف" />
                <div style={{ borderTop: "1px solid #2d4a37", paddingTop: 10 }}>
                  <div style={{ fontSize: 12, fontWeight: 800, color: "rgb(var(--sahool-text))", marginBottom: 4 }}>كيف نقرأ المؤشّر الحاليّ؟</div>
                  <div style={{ fontSize: 11.5, lineHeight: 1.7, color: "rgb(var(--sahool-muted))" }}>{sc.howToRead}</div>
                </div>
              </div>
            );
          })()}

          {/* الشريط الزمني */}
          <div style={{ marginTop: 18 }}>
            <div style={{ fontSize: 12, color: "#7fae8c", marginBottom: 8, fontWeight: 600 }}>الشريط الزمني · مقارنة</div>{datesError && <p role="alert">تعذّر تحميل التواريخ المتاحة. لا تُعرض تواريخ مفترضة.</p>}
            <div style={{ display: "flex", gap: 8 }}>
              {timeline.map((t, i) => (
                <button key={i} onClick={() => { setTIdx(i); setSelectedZone(null); }}
                  style={{
                    flex: 1, padding: "8px 6px", borderRadius: 8, cursor: "pointer",
                    border: tIdx === i ? "2px solid #5cbf6e" : "1px solid #2d4a37",
                    background: tIdx === i ? "#1f3a2a" : "transparent",
                    fontFamily: "inherit",
                  }}>
                  <div style={{ fontSize: 11, color: "#e8eee9", fontWeight: 600 }}>{t.date === 'latest' ? 'أحدث قراءة' : t.date}</div>
                  <div style={{ fontSize: 9, color: (t.cloud_pct ?? 0) > 20 ? "#d4a017" : "#7fae8c", marginTop: 2 }}>
                    {t.cloud_pct == null ? 'السحب: غير متاحة' : `☁ ${t.cloud_pct}%`}
                  </div>
                </button>
              ))}
            </div>
          </div>
        </div>

        {/* العمود الأيسر: مناطق الاهتمام */}
        <div>
          {/* إحصاء الحقل */}
          <div style={{
            background: "#1a2b21", borderRadius: 12, padding: 16, marginBottom: 14,
            border: "1px solid #2d4a37",
          }}>
            <div style={{ fontSize: 12, color: "#7fae8c", fontWeight: 600 }}>متوسط الحقل · {idx.name}</div>
            <div style={{ fontSize: 32, fontWeight: 800, color: "#fff", margin: "4px 0" }}>
              {fieldStats.mean.toFixed(2)}
            </div>
            {refused && (
              <div style={{ fontSize: 11, color: "#d4a017", marginBottom: 4 }}>{gridResp?.successor_unreadable ? OLDER_VERSION_AR : DIAGNOSTIC_ONLY_AR}</div>
            )}
            <div style={{ fontSize: 11, color: "#9cb8a3" }}>
              {hasReal && gridResp
                ? `أدنى ${gridResp.stats.min.toFixed(2)} · أعلى ${gridResp.stats.max.toFixed(2)} · ${rows}×${cols} بكسل`
                : `انحراف معياري ${fieldStats.sd.toFixed(3)} · ${rows}×${cols} بكسل`}
            </div>
          </div>

          {/* وصفة مناطق الإدارة (VRT) — تقسيم كوانتايل + معدّل موصى به */}
          {rxResp && Array.isArray(rxResp.zones) && rxResp.zones.length > 0 && (
            <div style={{
              background: "#1a2b21", borderRadius: 12, padding: 16, marginBottom: 14,
              border: "1px solid #2d4a37",
            }}>
              <div style={{ fontSize: 13, color: "#fff", fontWeight: 700, marginBottom: 4 }}>
                وصفة مناطق الإدارة (VRT)
              </div>
              <div style={{ fontSize: 11, color: "#9cb8a3", marginBottom: 10 }}>
                {rxResp.n_zones} مناطق · {rxResp.total_pixels} بكسل
                {rxResp.real_data ? "" : " · عرض توضيحي (محاكاة)"}
              </div>
              {rxResp.zones.map((z) => (
                <div key={z.zone} style={{
                  display: "flex", justifyContent: "space-between", alignItems: "center",
                  padding: "8px 10px", marginBottom: 6, borderRadius: 8, background: "#0d1611",
                }}>
                  <div>
                    <div style={{ fontSize: 12, color: "#e8eee9", fontWeight: 600 }}>{z.zone}</div>
                    <div style={{ fontSize: 10, color: "#7fae8c" }}>
                      {z.pct}% · [{z.value_range[0].toFixed(2)}–{z.value_range[1].toFixed(2)}]
                    </div>
                  </div>
                  {z.rate != null && (
                    <div style={{ textAlign: "left" }}>
                      <div style={{ fontSize: 15, color: "#5cbf6e", fontWeight: 800 }}>{z.rate}</div>
                      <div style={{ fontSize: 9, color: "#7fae8c" }}>معدّل ×{z.factor}</div>
                    </div>
                  )}
                </div>
              ))}
              <div style={{ fontSize: 10, color: "#7fae8c", marginTop: 6, lineHeight: 1.6 }}>
                المعدّلات إرشاديّة (معدّل أساسي 100) — القرار الزراعي يحتاج تحقّقاً ميدانياً.
              </div>
            </div>
          )}

          {/* مناطق الاهتمام */}
          <div style={{ fontSize: 13, color: "#fff", fontWeight: 700, marginBottom: 10 }}>
            مناطق الاهتمام ({zones.length})
          </div>
          {zones.length === 0 && (
            <div style={{ color: "#7fae8c", fontSize: 13, padding: 16, textAlign: "center" }}>
              {refused ? "لا تُحسَب مناطق من صورةٍ غير معتمَدة" : "✓ لا مناطق شاذّة — الحقل متجانس"}
            </div>
          )}
          {zones.map((z) => (
            <div key={z.id} onClick={() => setSelectedZone(selectedZone?.id === z.id ? null : z)}
              style={{
                background: selectedZone?.id === z.id ? "#243a2c" : "#1a2b21",
                borderRadius: 12, padding: 14, marginBottom: 10, cursor: "pointer",
                border: selectedZone?.id === z.id ? "2px solid #5cbf6e" : "1px solid #2d4a37",
                transition: "all .2s",
              }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <span style={{ fontSize: 14, fontWeight: 700, color: "#fff" }}>{SEV_AR[z.severity]}</span>
                <span style={{ fontSize: 11, color: "#9cb8a3" }}>{z.pixels} بكسل</span>
              </div>
              <div style={{ fontSize: 12, color: "#9cb8a3", margin: "8px 0" }}>
                {idx.name} = <b style={{ color: "#fff" }}>{z.meanVal}</b> · متوسط الحقل {z.fieldMean}
              </div>
              <div style={{
                fontSize: 12, color: "#5cbf6e", fontFamily: "monospace",
                background: "#0d1611", borderRadius: 6, padding: "6px 10px", marginBottom: 8,
              }}>
                📍 {z.approx ? "≈ " : ""}{z.lat}°N, {z.lon}°E
              </div>
              {selectedZone?.id === z.id && (
                <div style={{ fontSize: 12, color: "#cdddd2", lineHeight: 1.7, marginTop: 8 }}>
                  <div style={{ marginBottom: 8 }}>{interp(activeKey)}</div>
                  <div style={{
                    marginTop: 8, background: "#3a2a1a", borderRadius: 8,
                    padding: "8px 12px", borderRight: "3px solid #d4a017", fontSize: 11,
                  }}>
                    🎯 يوجّه أخذ عينة تربة (S3) هنا — يسدّ فجوة البيانات الناقصة
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      </div>

      {/* تذييل: مبدأ الصدق */}
      <div style={{
        marginTop: 20, padding: 14, borderRadius: 10, background: "#0d1611",
        border: "1px dashed #2d4a37", fontSize: 11, color: "#7fae8c", textAlign: "center",
      }}>
        الاستشعار يوجّه · المختبر يحكم — مؤشر القمر استرشادي (±0.05–0.10)، يكشف البقعة المشبوهة،
        والتحليل المخبري (S3) يؤكّد ويقيس. لا توصية بلا بيانات حقيقية.
        {hasReal && gridResp ? ` · المصدر: ${gridResp.source}` : ""}
      </div>
    </div>
  );
}
