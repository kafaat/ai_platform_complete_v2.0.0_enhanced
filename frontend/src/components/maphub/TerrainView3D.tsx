// وضع «تضاريس الحقل» في مركز الخرائط: سطحُ الارتفاع المقيس داخل حدّ الحقل، وتحته أرقامه.
// السطحُ شبكةٌ من نموذج الارتفاع نفسه (`include_surface`) بمقياسٍ واحد للأفق والرأس. فإن لم
// تتوفّر بقي الملخّص بسببه. لا مبانٍ. والجهاز يُعلَّم حين يكون له موقع تركيب مسجَّل.
import TerrainSurfaceView from './TerrainSurfaceView';
import { Mountain, Info } from 'lucide-react';
import { T, RADIUS } from '../ds';
import { useFieldTerrain } from '../../hooks/useApi';
import type { Device } from '../../services/api';

export interface TerrainView3DProps {
  fieldId?: string;
  fieldName?: string;
  // بيانات التضاريس الوصفيّة المتاحة فعلاً (من workspace) — تُعرَض بصدق إن وُجدت.
  elevationM?: number | null;
  slopePct?: number | null;
  aspect?: string | null;
  height?: number | string;
  devices?: Device[];
}

function fmt(v: number | null | undefined, unit: string): string {
  return v == null || !Number.isFinite(v) ? '—' : `${v} ${unit}`;
}

function round1(v: number | null | undefined): number | null {
  return v == null || !Number.isFinite(v) ? null : Math.round(v * 10) / 10;
}

export default function TerrainView3D({
  fieldId,
  fieldName,
  elevationM,
  slopePct,
  aspect,
  height = 460,
  devices,
}: TerrainView3DProps) {
  // إحصاءات محسوبة من DEM حقيقيّ (مقصوص على الحقل) حين تتوفّر؛ وإلّا نُبقي البيانات
  // الوصفيّة من workspace. صدق: لا نعرض رقماً لم يُرجِعه الخادم.
  const terrainQ = useFieldTerrain(fieldId);
  const t = terrainQ.data;
  const computed = !!t?.computed;
  const surface = terrainQ.isError ? undefined : t?.surface;
  const elevDisplay = computed ? round1(t?.elevation_m?.mean) : (elevationM ?? null);
  const slopeDisplay = computed ? round1(t?.slope_deg?.mean) : (slopePct ?? null);
  const slopeUnit = computed ? '°' : '%';
  const aspectDisplay = computed ? (t?.dominant_aspect ?? null) : (aspect ?? null);
  // مظروف صادق لتعذّر الحساب (لا DEM مُهيّأ / لا bbox) — لا نُخفيه.
  const terrainReason =
    terrainQ.isSuccess && t && !computed
      ? surface ? 'الأرقام أدناه مُدخَلة للحقل، والسطح من نموذج الارتفاع.'
        : t.source === 'dem-not-configured'
        ? 'مصدر نموذج الارتفاع (DEM) غير مُهيّأ بعد على الخادم.'
        : t.source === 'field-bbox-unavailable'
          ? 'حدود الحقل غير متاحة لحساب التضاريس.'
          : (t.user_message ?? t.reason ?? 'تعذّر حساب التضاريس.')
      : null;
  return (
    <div
      dir="rtl"
      style={{
        height,
        overflowY: 'auto',
        borderRadius: RADIUS.md,
        border: `1px solid ${T.line}`,
        backgroundColor: '#1b2a1f',
        backgroundImage:
          'linear-gradient(160deg, #1b2a1f 0%, #14201a 60%, #0f1813 100%)',
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        justifyContent: 'safe center',
        gap: 12,
        padding: 24,
        textAlign: 'center',
        position: 'relative',
        flexShrink: 0,
      }}
    >
      {surface ? (
        <TerrainSurfaceView key={fieldId} surface={surface} datum={t?.terrainSource?.vertical_datum}
          devices={devices?.filter((d) => d.field_id === fieldId)} />
      ) : (
        <>
          <Mountain style={{ width: 44, height: 44, color: '#5cbf6e' }} aria-hidden="true" />
          <div style={{ fontSize: 16, fontWeight: 800, color: '#e2e8f0' }}>ملخّص تضاريس الحقل</div>
          <p style={{ fontSize: 13, color: '#9fb3a6', lineHeight: 1.7, maxWidth: 460, margin: 0 }}>
            {terrainQ.isLoading ? 'جارٍ تحميل قياسات الحقل…'
              : terrainQ.isError ? 'تعذّر السؤال عن تضاريس الحقل الآن، فلا يُعرَف إن كانت لها شبكة ارتفاعات. أعد المحاولة لاحقاً.'
              : 'لا شبكة ارتفاعاتٍ تُعرَض لهذا الحقل. والتظليل والانحدار طبقتان مسطّحتان على الخريطة ثنائيّة الأبعاد.'}
          </p>
        </>
      )}

      {/* بيانات التضاريس الوصفيّة الحقيقيّة (من workspace) — لا تلفيق */}
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(3, minmax(90px, 1fr))',
          gap: 8,
          marginTop: 4,
        }}
      >
        {[
          { label: 'الارتفاع', value: fmt(elevDisplay, 'م') },
          { label: 'الميل', value: fmt(slopeDisplay, slopeUnit) },
          { label: 'الجهة', value: aspectDisplay && aspectDisplay.trim() ? aspectDisplay : '—' },
        ].map((s) => (
          <div
            key={s.label}
            style={{
              background: 'rgba(13,22,17,.6)',
              borderRadius: RADIUS.sm,
              border: '1px solid #2d4a37',
              padding: '10px 8px',
            }}
          >
            <div style={{ fontSize: 18, fontWeight: 800, color: '#cdddd2' }}>{s.value}</div>
            <div style={{ fontSize: 10, color: '#8aa194', marginTop: 2 }}>{s.label}</div>
          </div>
        ))}
      </div>

      {computed && t?.water_harvesting?.recommended_technique ? (
        <div style={{ fontSize: 11, color: '#9fb3a6', maxWidth: 460 }}>
          حصاد المياه المقترح: <b style={{ color: '#cdddd2' }}>{t.water_harvesting.recommended_technique}</b>
          {t.water_harvesting.suitability ? ` — ${t.water_harvesting.suitability}` : ''}
        </div>
      ) : terrainReason ? (
        <div style={{ fontSize: 11, color: '#c9a94a', maxWidth: 460 }}>{terrainReason}</div>
      ) : null}

      <div
        className="flex items-center gap-2"
        style={{
          marginTop: 4,
          fontSize: 11,
          color: '#7c8f82',
          background: 'rgba(0,0,0,.25)',
          borderRadius: RADIUS.pill,
          padding: '5px 12px',
        }}
      >
        <Info style={{ width: 13, height: 13 }} aria-hidden="true" />
        <span>
          {fieldName ? `${fieldName} — ` : ''}
          استخدم وضع 2D للطبقات والمقارنة والرسم والدبابيس.
        </span>
      </div>
    </div>
  );
}
