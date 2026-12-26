import TerrainSurfaceView from './TerrainSurfaceView';
import { Mountain, Info } from 'lucide-react';
import { T, RADIUS } from '../ds';
import { useFieldTerrain } from '../../hooks/useApi';

import type { Device } from '../../services/api';

export interface TerrainView3DProps {
  devices?: Device[];
  fieldId?: string;
  fieldName?: string;
  // بيانات التضاريس الوصفيّة المتاحة فعلاً (من workspace) — تُعرَض بصدق إن وُجدت.
  elevationM?: number | null;
  slopePct?: number | null;
  aspect?: string | null;
  height?: number | string;
}

function fmt(v: number | null | undefined, unit: string): string {
  return v == null || !Number.isFinite(v) ? '—' : `${v} ${unit}`;
}

function round1(v: number | null | undefined): number | null {
  return v == null || !Number.isFinite(v) ? null : Math.round(v * 10) / 10;
}

export default function TerrainView3D({
  devices,
  fieldId,
  fieldName,
  elevationM,
  slopePct,
  aspect,
  height = 460,
}: TerrainView3DProps) {
  // إحصاءات محسوبة من DEM حقيقيّ (مقصوص على الحقل) حين تتوفّر؛ وإلّا نُبقي البيانات
  // الوصفيّة من workspace. صدق: لا نعرض رقماً لم يُرجِعه الخادم.
  const terrainQ = useFieldTerrain(fieldId);
  const t = terrainQ.data;
  const computed = !!t?.computed;
  const elevDisplay = computed ? round1(t?.elevation_m?.mean) : (elevationM ?? null);
  const slopeDisplay = computed ? round1(t?.slope_deg?.mean) : (slopePct ?? null);
  const slopeUnit = computed ? '°' : '%';
  const aspectDisplay = computed ? (t?.dominant_aspect ?? null) : (aspect ?? null);
  // مظروف صادق لتعذّر الحساب (لا DEM مُهيّأ / لا bbox) — لا نُخفيه.
  const terrainReason =
    terrainQ.isSuccess && t && !computed && !t.surface
      ? t.source === 'dem-not-configured'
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
        background:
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
      {t?.surface && !terrainQ.isFetching && !terrainQ.isError ? (
        <TerrainSurfaceView key={fieldId} devices={devices} fieldId={fieldId} surface={t.surface} datum={t.terrainSource?.vertical_datum} />
      ) : (
        <>
          <Mountain style={{ width: 44, height: 44, color: '#5cbf6e' }} aria-hidden="true" />
          <strong>ملخّص تضاريس الحقل</strong>
          <p style={{ fontSize: 13, color: '#c4d2c8', margin: 0 }}>
            {terrainQ.isFetching ? 'جارٍ تحميل قياسات الحقل…' : 'لا تتوفر شبكة ارتفاعات قابلة للعرض لهذا الحقل.'}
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

      {computed && !t?.surface && t?.vertical_unit !== "m" && <div>وحدة ارتفاع المصدر غير مؤكدة. القيم المعروضة تقريبية بافتراض المتر.</div>}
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
