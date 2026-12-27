// ═══════════════════════════════════════════════════════════════
// SAHOOL — صحّة الحقل (Field Health) · شريط زمنيّ لتمرير تواريخ الصور
// ───────────────────────────────────────────────────────────────
// شريط/منزلق زمنيّ (date scrubber) بنمط FieldView لتصفّح تواريخ اكتساب
// الصور (Sentinel-2 COG) الحقيقيّة. التواريخ تأتي حصراً من
// raster-service (useFieldTimeseries.points[].datetime) — لا تواريخ
// مُختلَقة. عند غياب التواريخ نعرض حالة فارغة صريحة (لا منزلق وهميّ).
//
// كلّ نقطة تحمل (date · value · cloud؟). نسبة الغيوم (cloudy_pct) متاحة
// من raster فقط؛ في مصدر vegetation البديل تكون null فلا نُلوّن الغيوم.
// التمرير يبثّ التاريخ المختار للأعلى (onSelect) فيقود طبقة الخريطة.
// RTL · framer-motion لانتقال السهم.
// ═══════════════════════════════════════════════════════════════
import { useEffect, useMemo, useState } from 'react';
import { motion } from 'framer-motion';
import { Calendar, CloudSun } from 'lucide-react';
import { T, RADIUS } from '../ds';
import { DIAGNOSTIC_ONLY_AR, DRONE_IMAGE_AR } from '../../lib/imageApproval';
import { captureTime } from '../maphub/captureTime';
import { thumbProductLabel } from '../maphub/ImageryTimelineThumb';

export interface ScrubberPoint {
  date: string;
  value?: number | null;
  cloud: number | null;
  // رابط مُصغَّرة صورة الحقل لهذا التاريخ (cdse-thumbnail) — اختياريّ (غيابه/فشله حالة صريحة).
  thumbUrl?: string | null;
  // المنتَج المعروض في المصغّرة (truecolor أو اسم المؤشّر) — يُوسَم عليها (T7).
  thumbProduct?: string | null;
  // وقت الالتقاط الحقيقيّ من STAC/CDSE إن توفر. لا نستخدم وقت تنفيذ التحليل.
  acquisitionDatetime?: string | null;
  // فرق المؤشّر عن التاريخ الأسبق (لشارة التغيّر) — اختياريّ.
  delta?: number | null;
  // صورة لم تعتمدها raster-service: تُعرَض قيمتها ولا يُحسَب منها تغيّر.
  diagnosticOnly?: boolean;
  // صورة درون معتمَدة: قياسُ يومها، ولا يُحسَب تغيّرٌ بينها وبين صور القمر.
  drone?: boolean;
}

// تنسيق التاريخ بالعربيّة: "2026-02-23" → "23 فبراير". منتصف اليوم لتفادي إزاحة TZ.
function formatArabicDate(iso: string): string {
  try {
    const d = new Date(`${iso.slice(0, 10)}T12:00:00`);
    if (Number.isNaN(d.getTime())) return iso.slice(5);
    return d.toLocaleDateString('ar', { day: 'numeric', month: 'long' });
  } catch {
    return iso.slice(5);
  }
}

// T5: سياسة MapHub نفسها (captureTime) — ساعة `HH:MM UTC` لطابع UTC صريح فقط. كان
// `new Date(iso)` يفسّر طابعاً بلا منطقة بتوقيت المتصفّح ثمّ يُعرَض موسوماً «UTC»، فتُقدَّم
// ساعة مفترضة كأنّها مقيسة (10:37 بلا منطقة في الرياض ⇒ «07:37 UTC»).
function formatAcquisitionTime(iso: string | null | undefined): string | null {
  return captureTime(iso).label;
}

// T6: مصغّرة البطاقة بحالة مرئيّة. كان `onError` يُخفي الصورة ويترك تدرّجاً بلون القيمة
// قد يُقرأ صورة حقيقيّة؛ الآن الفشل «تعذّر العرض» والغياب «لا صورة» على خلفيّة محايدة،
// ولون القيمة يبقى على الإطار فقط. T7: المنتَج المعروض موسوم على الصورة.
function ScrubberThumb({ src, product, borderColor, cloudy }: {
  src?: string | null;
  product?: string | null;
  borderColor: string;
  cloudy: boolean;
}) {
  const [failed, setFailed] = useState(false);
  useEffect(() => { setFailed(false); }, [src]);
  const showImg = !!src && !failed;
  const productLabel = showImg ? thumbProductLabel(product) : null;
  return (
    <div
      data-testid="scrubber-thumb"
      style={{
        height: 56,
        borderRadius: RADIUS.sm,
        marginBottom: 6,
        border: `1px solid ${borderColor}`,
        background: '#020617',
        position: 'relative',
        overflow: 'hidden',
      }}
    >
      {showImg ? (
        <img
          src={src as string}
          alt=""
          loading="lazy"
          data-testid="scrubber-thumb-img"
          onError={() => setFailed(true)}
          style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block' }}
        />
      ) : (
        <div
          className="flex items-center justify-center"
          style={{ height: '100%', fontSize: 10, color: failed ? '#fca5a5' : '#94a3b8' }}
        >
          {failed ? 'تعذّر العرض' : 'لا صورة'}
        </div>
      )}
      {productLabel && (
        <span
          data-testid="scrubber-thumb-product"
          style={{
            position: 'absolute', bottom: 2, insetInlineEnd: 2, fontSize: 9, lineHeight: 1.2,
            padding: '0 3px', borderRadius: 3, background: 'rgba(0,0,0,.6)', color: '#f1f5f9',
          }}
        >
          {productLabel}
        </span>
      )}
      {cloudy && (
        <CloudSun
          style={{ position: 'absolute', top: 3, insetInlineStart: 3, width: 12, height: 12, color: '#fde68a' }}
        />
      )}
    </div>
  );
}

export interface DateScrubberProps {
  points: ScrubberPoint[];
  selected: string;
  onSelect: (date: string) => void;
  // نسبة الغيوم التي يُعتبر اليوم عندها «غائماً» (عرض فقط — لا تصفية هنا).
  cloudThreshold?: number;
  // وسم اختياريّ بجانب العنوان (مثل مصدر البيانات).
  badge?: React.ReactNode;
}

// لون القيمة (نمط NDVI صحّيّ) — أخضر مرتفع، أحمر منخفض.
function valueColor(v: number | null | undefined): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '#64748b';
  if (v > 0.7) return '#16a34a';
  if (v > 0.5) return '#65a30d';
  if (v > 0.3) return '#ca8a04';
  if (v > 0.1) return '#f97316';
  return '#dc2626';
}

/**
 * يجمّع نقاطاً يوميّة إلى ممثّل واحد لكلّ شهر (الأقلّ غيوماً = أوضح صورة، والمعتمَدة قبل
 * التي للعرض فقط)، مفروزة
 * تصاعديّاً. دالّة نقيّة (قابلة للاختبار بلا DOM). تُستخدم للسلاسل الطويلة (سنة+)
 * حتّى لا يصبح الشريط ~14000px بـ146 طلب صورة. cloud=null يُعامَل كأسوأ.
 */
export function groupPointsByMonth(points: ScrubberPoint[]): ScrubberPoint[] {
  const byMonth = new Map<string, ScrubberPoint[]>();
  for (const p of points) {
    const key = (p.date ?? '').slice(0, 7); // YYYY-MM
    if (!key) continue;
    const arr = byMonth.get(key) ?? [];
    arr.push(p);
    byMonth.set(key, arr);
  }
  const reps: ScrubberPoint[] = [];
  for (const [, days] of [...byMonth.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1))) {
    const rank = (d: ScrubberPoint) => (d.diagnosticOnly ? 1000 : 0) + (d.cloud ?? 101);
    const rep = days.reduce((best, d) => (rank(d) < rank(best) ? d : best));
    reps.push(rep);
  }
  return reps;
}

export default function DateScrubber({
  points,
  selected,
  onSelect,
  cloudThreshold = 50,
  badge,
}: DateScrubberProps) {
  // مع سلاسل السنتين+ (~146 اكتساباً) يصبح عرض كلّ يوم شريطاً بطول ~14000px و146
  // عنصر DOM مع طلب صورة لكلّ منها — تجربة ثقيلة. الحلّ: تجميع شهريّ تلقائيّ فوق
  // عتبة، مع توسيع الشهر المختار لعرضه يوميّاً. السلاسل القصيرة تبقى يوميّة كما هي.
  // كلّ الـhooks هنا في المكوّن (ترتيب ثابت) — لا دالّة وسيطة تخرق قواعد الـhooks.
  const GROUP_THRESHOLD = 40; // فوقها نجمّع شهريّاً (سنة+ من إعادة زيارة 5 أيّام).
  const shouldGroup = points.length > GROUP_THRESHOLD;
  const [expandedMonth, setExpandedMonth] = useState<string | null>(null);

  // نقطة تمثيليّة لكلّ شهر: أقلّ يوم غيوماً (أوضح صورة). دالّة نقيّة مُشترَكة.
  const monthlyPoints = useMemo<ScrubberPoint[]>(
    () => (shouldGroup ? groupPointsByMonth(points) : points),
    [points, shouldGroup],
  );

  // النقاط المعروضة: يوميّة (سلسلة قصيرة) · ممثّلات شهريّة · يوميّات الشهر المُوسَّع.
  const displayPoints = useMemo<ScrubberPoint[]>(() => {
    if (!shouldGroup) return points;
    if (expandedMonth) {
      return points.filter((p) => (p.date ?? '').slice(0, 7) === expandedMonth);
    }
    return monthlyPoints;
  }, [points, monthlyPoints, shouldGroup, expandedMonth]);

  const scrubberPoints = displayPoints;
  // فهرس التاريخ المختار ضمن النقاط المعروضة (للمنزلق) — -1 إن لم يوجد.
  const selectedIdx = useMemo(
    () => scrubberPoints.findIndex((p) => p.date === selected),
    [scrubberPoints, selected],
  );

  const hasPoints = scrubberPoints.length > 0;
  // المنزلق صالح فقط بنقطتين فأكثر (range بمدى حقيقيّ) — وإلّا نكتفي بالبلاطات.
  const sliderUsable = scrubberPoints.length >= 2;
  // اسم الشهر العربيّ من مفتاح YYYY-MM.
  const monthLabel = (key: string): string => {
    try {
      return new Date(`${key}-15T12:00:00`).toLocaleDateString('ar', {
        month: 'long',
        year: 'numeric',
      });
    } catch {
      return key;
    }
  };

  return (
    <div
      dir="rtl"
      style={{
        background: T.card,
        border: `1px solid ${T.line}`,
        borderRadius: RADIUS.md,
        padding: 12,
      }}
    >
      <div className="flex items-center gap-2" style={{ marginBottom: 10 }}>
        <Calendar style={{ width: 16, height: 16, color: T.green }} />
        <span style={{ fontSize: 12, fontWeight: 700, color: T.ink }}>الشريط الزمنيّ</span>
        {badge}
        <span style={{ marginInlineStart: 'auto', fontSize: 11, color: T.muted }}>
          {hasPoints ? `${scrubberPoints.length} اكتساب` : 'لا تواريخ'}
        </span>
      </div>

      {/* شريط وضع العرض: شهريّ ⇄ يوميّ (يظهر فقط للسلاسل الطويلة) */}
      {shouldGroup && (
        <div className="flex items-center gap-2" style={{ marginBottom: 8, fontSize: 11 }}>
          {expandedMonth ? (
            <button
              onClick={() => setExpandedMonth(null)}
              style={{
                border: `1px solid ${T.line}`,
                borderRadius: RADIUS.sm,
                padding: '2px 8px',
                color: T.green,
                background: 'transparent',
                cursor: 'pointer',
              }}
            >
              ← كلّ الأشهر
            </button>
          ) : (
            <span style={{ color: T.muted }}>
              عرض شهريّ ({monthlyPoints.length} شهراً) — انقر شهراً لعرض أيّامه
            </span>
          )}
          {expandedMonth && (
            <span style={{ color: T.ink, fontWeight: 700 }}>{monthLabel(expandedMonth)}</span>
          )}
        </div>
      )}

      {!hasPoints ? (
        <p style={{ color: T.muted, fontSize: 12, padding: '10px 0', textAlign: 'center', margin: 0 }}>
          لا توجد تواريخ صور مُعالَجة بعد — شغّل «تحليل الآن» لمعالجة مشاهد Sentinel-2.
        </p>
      ) : (
        <>
          {/* منزلق التمرير (range) — يقفز بين التواريخ المعروضة فقط */}
          {sliderUsable && (
            <div style={{ marginBottom: 10 }}>
              <input
                type="range"
                min={0}
                max={scrubberPoints.length - 1}
                step={1}
                value={selectedIdx >= 0 ? selectedIdx : scrubberPoints.length - 1}
                onChange={(e) => {
                  const p = scrubberPoints[parseInt(e.target.value, 10)];
                  if (p?.date) onSelect(p.date);
                }}
                style={{ width: '100%', accentColor: T.green }}
                aria-label="تمرير تاريخ الصورة"
              />
              <div className="flex justify-between" style={{ fontSize: 9, color: T.faint, marginTop: 2 }}>
                <span>{scrubberPoints[scrubberPoints.length - 1]?.date?.slice(5) ?? ''}</span>
                <span>{scrubberPoints[0]?.date?.slice(5) ?? ''}</span>
              </div>
            </div>
          )}

          {/* بطاقات السجلّ الزمنيّ (تمرير أفقيّ): التاريخ أعلى · صورة الحقل · المتوسّط + التغيّر */}
          <div className="flex gap-2.5" style={{ overflowX: 'auto', paddingBottom: 6 }}>
            {scrubberPoints.map((p, i) => {
              const c = valueColor(p.value);
              const hasNumericValue = typeof p.value === 'number' && Number.isFinite(p.value);
              const isSel = !!p.date && p.date === selected;
              const cloudy = typeof p.cloud === 'number' && p.cloud > cloudThreshold;
              const hasDelta = typeof p.delta === 'number' && Number.isFinite(p.delta) && Math.abs(p.delta as number) >= 0.005;
              // في الوضع الشهريّ (غير مُوسَّع)، النقر يُوسّع الشهر بدل اختيار اليوم.
              const monthKey = (p.date ?? '').slice(0, 7);
              const groupedMode = shouldGroup && !expandedMonth;
              const onCardClick = () => {
                if (groupedMode) setExpandedMonth(monthKey);
                else if (p.date) onSelect(p.date);
              };
              const up = (p.delta ?? 0) >= 0;
              const acquisitionTime = formatAcquisitionTime(p.acquisitionDatetime);
              const cardTitle = p.date
                ? [p.date, acquisitionTime ? `التقاط ${acquisitionTime}` : null, cloudy ? `غائم (${p.cloud}%)` : null,
                    p.diagnosticOnly ? DIAGNOSTIC_ONLY_AR : null, p.drone ? DRONE_IMAGE_AR : null]
                    .filter(Boolean)
                    .join(' · ')
                : '';
              return (
                <button
                  key={p.date || i}
                  type="button"
                  onClick={onCardClick}
                  title={cardTitle}
                  style={{
                    flexShrink: 0,
                    width: 96,
                    cursor: 'pointer',
                    textAlign: 'center',
                    borderRadius: RADIUS.md,
                    padding: '8px 6px',
                    background: isSel ? T.card : T.card2,
                    border: `2px solid ${isSel ? T.ink : 'transparent'}`,
                    boxShadow: isSel ? '0 2px 8px rgba(0,0,0,.25)' : 'none',
                    position: 'relative',
                    transition: 'all .2s',
                  }}
                >
                  {/* التاريخ (أعلى البطاقة) */}
                  <div style={{ fontSize: 11, fontWeight: 700, color: isSel ? T.ink : T.muted, marginBottom: acquisitionTime ? 2 : 6 }}>
                    {p.date ? formatArabicDate(p.date) : ''}
                  </div>
                  {acquisitionTime && (
                    <div style={{ fontSize: 9, color: T.faint, marginBottom: 4, lineHeight: 1.1 }}>
                      التقاط {acquisitionTime}
                    </div>
                  )}

                  {/* صورة الحقل لهذا التاريخ (فشلها/غيابها حالة صريحة لا تدرّج لونيّ) */}
                  <ScrubberThumb
                    src={p.thumbUrl}
                    product={p.thumbProduct}
                    borderColor={isSel ? c : T.line}
                    cloudy={cloudy}
                  />

                  {/* المتوسّط + شارة التغيّر */}
                  <div className="flex items-center justify-center gap-1">
                    <span style={{ fontSize: 15, fontWeight: 800, color: c }}>{hasNumericValue ? (p.value as number).toFixed(2) : '—'}</span>
                    {hasDelta && (
                      <span
                        style={{
                          fontSize: 9, fontWeight: 700, padding: '1px 4px', borderRadius: 4,
                          color: up ? '#16a34a' : '#dc2626',
                          background: up ? '#16a34a22' : '#dc262622',
                        }}
                      >
                        {up ? '+' : ''}{(p.delta as number).toFixed(2)}
                      </span>
                    )}
                    {p.diagnosticOnly && (
                      <span style={{ fontSize: 9, fontWeight: 700, color: T.muted }}>للعرض فقط</span>
                    )}
                    {p.drone && (
                      <span style={{ fontSize: 9, fontWeight: 700, color: T.muted }}>درون</span>
                    )}
                  </div>
                  {isSel && (
                    <motion.div
                      layoutId="scrubber-marker"
                      style={{
                        position: 'absolute', insetInlineEnd: 6, top: 6,
                        width: 7, height: 7, borderRadius: '50%', background: c,
                      }}
                    />
                  )}
                </button>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
