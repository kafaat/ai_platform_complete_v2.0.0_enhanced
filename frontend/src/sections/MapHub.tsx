// ═══════════════════════════════════════════════════════════════
// SAHOOL — مركز الخرائط الموحّد (Map Hub) · طراز FieldView
// ───────────────────────────────────────────────────────────────
// السطح الموحّد «الحقول والخريطة»: يصهر الأسطح المجزّأة (FarmMapOverview /
// FieldMapCenter / FieldWorkspaceMapCard / SpatialIndicatorsPage / Satellite)
// في كابينة واحدة طراز Climate-FieldView:
//   • لوحة يسرى: قائمة حقول باحثة — اختيار مشترك (useSelectedField).
//   • خريطة Leaflet مركزيّة (HubMap): كلّ الحقول، إبراز المختار، بلاطات مؤشّر.
//   • مُنتقي خريطة الأساس (CARTO/Esri من layerRegistry).
//   • مبدّلات الطبقات (NDVI/NDMI/الملوحة + المرتفعات/التربة كطبقات وصفيّة) عبر
//     LayerSwitcher + ColormapLegend، وشريط شفّافيّة.
//   • مقارنة جنباً لجنب (SideBySide) لطبقتين حقيقيّتين لنفس الحقل.
//   • رسم/قياس (turf) + دبابيس استكشاف دائمة (v94 — تُجلَب/تُحفَظ على الخادم، RLS).
//   • درج تفاصيل الحقل المنزلق (تحرير + ملخّص الموسم) — FieldDetailDrawer.
//   • إنشاء/استيراد حقل داخل المركز (AddFieldWithMap).
//   • مبدّل وضع 2D / تضاريس الحقل (سطحٌ مقيس وأرقامه) — مقسوم بالكود (React.lazy).
//
// القيود: عربيّ-RTL، framer-motion للانتقالات، DS atoms/StateViews/ToastContainer،
// صدق البيانات (لا قيم ملفّقة؛ الغائب «—»). البوّابات (RBAC/العلم) تبقى في App.
// ═══════════════════════════════════════════════════════════════
import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react';
import {
  Layers, MapPin, Columns2, Square, Ruler, Crosshair, Box, Mountain,
  Search as SearchIcon, Trash2, Combine, Download, Upload,
  History, RotateCcw, Target, CircleDot, Pencil,
  Satellite,
} from 'lucide-react';
import { useLocation, useNavigate } from 'react-router';
import { buildOperationsSnapshot } from '../lib/fieldOperations';
import { buildProject, downloadProject, parseProjectFile, type SahoolMapView } from '../lib/projectFile';
import { loadWorkspace, saveWorkspace } from '../lib/workspaceStorage';
import { MAP_ENGINE } from '../lib/featureFlags';
import { useSelectedField } from '../hooks/useSelectedField';
import { useFieldDetail, useAlerts, useDevices, useWeatherForecast, useEquipment, useTasks, useCurrentNDVI, useFieldSoilMoisture, useSoilNRecommendation, useFieldPrescriptions, useFieldPhenology, useFieldStageActions, useFieldWaterEfficiency, useSeasons, useFarmLedgerSummary, useSeasonProfitability, useSeasonVariance, useSeasonEconomicState, useActivities } from '../hooks/useApi';
import { fieldRepresentativePoint, geomToPolygon } from '../lib/geo';
import { accessDenied, kongApi, rasterApi, asApiError, apiErrorMessage, processFieldImageryDate, readFieldImageryAvailableDates, runHistoricalImageryBackfill, fetchHistoricalImageryBackfillStatus, isTerminalBackfillStatus, fieldCdseThumbnailUrl, cdseClipParams, fetchTerrainTileJson, fetchFieldContours, hillshadeTileUrl, slopeTileUrl, fetchSoilTileJson, soilTileUrl, fetchSoilSamplingPlan, type FieldImageryDateOption, type TerrainTileJson, type FieldContours, type SoilProperty, type SoilTileJson } from '../services/api';
import { toastStore } from '../services/websocket';
import { useAuthStore, UNAUTH_TENANT_KEY } from '../hooks/useAuth';
import { getAccessToken, getAuthScope } from '../lib/authStorage';
import { can, canAccess, canMutate } from '../lib/permissions';
import { availableBasemapLayers, layersOfKind } from '../lib/layerRegistry';
import { LoadingState, EmptyState, ErrorState } from '../components/StateViews';
import AddFieldWithMap from '../components/AddFieldWithMap';
import FieldViewInsightStrip from '../components/fieldview/FieldViewInsightStrip';
import FieldHealthReportCard from '../components/fieldview/FieldHealthReportCard';
import ZoneVraEntryCard from '../components/fieldview/ZoneVraEntryCard';
import FieldEconomicsCard from '../components/fieldview/FieldEconomicsCard';
import { seasonWaterPeriod, seasonIrrigationMm } from '../lib/seasonWaterEvidence';
import { seasonPrescriptionCount, seasonCompletedOperations } from '../lib/fieldTraceability';
import PumpingCostScenarioCard from '../components/fieldview/PumpingCostScenarioCard';
import { selectLifecycleMpcSeason } from '../lib/energyLifecycleEvidence';
import OperationsCenterCard from '../components/fieldview/OperationsCenterCard';
import FieldWaterBrainCard from '../components/fieldview/FieldWaterBrainCard';
import FieldScoutingCard from '../components/fieldview/FieldScoutingCard';
import SeasonCommandCard from '../components/fieldview/SeasonCommandCard';
import TraceabilityCard from '../components/fieldview/TraceabilityCard';
import FieldObjectivePanel from '../components/fieldview/FieldObjectivePanel';
import SeasonProfitabilityCard from '../components/fieldview/SeasonProfitabilityCard';
import { financialQueryData } from '../lib/fieldProfitability';
import CropKnowledgeCard from '../components/fieldview/CropKnowledgeCard';
import HarvestTraceabilityCard from '../components/fieldview/HarvestTraceabilityCard';
import BoundaryReviewCard from '../components/fieldview/BoundaryReviewCard';
import FieldIntelligenceCardView from '../components/fieldview/FieldIntelligenceCardView';
import WindbreakCard from '../components/fieldview/WindbreakCard';
import DriftRiskCard from '../components/fieldview/DriftRiskCard';
import EvidenceGraphCard from '../components/fieldview/EvidenceGraphCard';
import EvidenceHistoryCard from '../components/fieldview/EvidenceHistoryCard';
import SeasonEvidenceCard from '../components/fieldview/SeasonEvidenceCard';
import YemeniCalendarCard from '../components/fieldview/YemeniCalendarCard';
import PlantingAdvisorCard from '../components/fieldview/PlantingAdvisorCard';
import LedgerEntryCard from '../components/fieldview/LedgerEntryCard';
import AgroKnowledgeCard from '../components/fieldview/AgroKnowledgeCard';
import AgroCalculatorsCard from '../components/fieldview/AgroCalculatorsCard';
import SowingDepthZonesCard from '../components/fieldview/SowingDepthZonesCard';
import DiagnosticsCard from '../components/fieldview/DiagnosticsCard';
import SoilGovernanceCard from '../components/fieldview/SoilGovernanceCard';
import MpcGovernanceCard from '../components/fieldview/MpcGovernanceCard';
import { useFieldIntegrations } from '../hooks/useFieldIntegrations';
import WhatIfScenariosCard from '../components/fieldview/WhatIfScenariosCard';
import WaterHarvestingCard from '../components/fieldview/WaterHarvestingCard';
import IrrigationDecisionAidsCard from '../components/fieldview/IrrigationDecisionAidsCard';
import IrrigationDecisionCard from '../components/fieldview/IrrigationDecisionCard';
import CropSafetyKnowledgeCard from '../components/fieldview/CropSafetyKnowledgeCard';
import AgroAnalyticsCard from '../components/fieldview/AgroAnalyticsCard';
import WaterFieldOpsCard from '../components/fieldview/WaterFieldOpsCard';
import SpecialtyCropsCard from '../components/fieldview/SpecialtyCropsCard';
import DistrictsWeatherCard from '../components/fieldview/DistrictsWeatherCard';
import AgronomyConsistencyCard from '../components/fieldview/AgronomyConsistencyCard';
import CropPropagationCard from '../components/fieldview/CropPropagationCard';
import LearningEvidenceCard from '../components/fieldview/LearningEvidenceCard';
import ClimateRiskCard from '../components/fieldview/ClimateRiskCard';
import type { EvidenceAvailability } from '../lib/fieldObjectiveEngine';
import { useCropScoutingIssues, useScoutingPins, useCreateScoutingPin } from '../hooks/useScouting';
import { PinInspectionTask } from './PinInspectionTask';
import type { ScoutingPinRecord } from '../hooks/useScouting';
import { buildComparePresets } from '../lib/layerComparePresets';
import { saveFieldMapView, markDefaultViewOnce } from '../lib/fieldMapView';
import { farmerWeatherFromDay, forecastRainSum, ndviSignalFromCurrentResponse, type ForecastDayLike } from '../lib/fieldSignals';
import {
  T, RADIUS, Card, Pill, Badge, SectionLabel,
  LayerSwitcher, ColormapLegend, SideBySide, type CmapId,
} from '../components/ds';
import { MapIndicatorLegend } from '../components/insights/MapIndicatorLegend';
import { MapHubShell } from './maphub/MapHubShell';
import { MapHubToolToggle } from './maphub/MapHubToolToggle';
import { OperationalOverlayControls } from './maphub/OperationalOverlayControls';
import { MapCanvasBoundary } from './maphub/MapCanvasBoundary';
import { FieldContextStrip } from './maphub/FieldContextStrip';
import { PriorityQueuePanel } from './maphub/PriorityQueuePanel';
import { FieldDrawerShell } from './maphub/FieldDrawerShell';
import { FieldTimelineShell } from './maphub/FieldTimelineShell';
import { MapActionPalette } from './maphub/MapActionPalette';
import { RoleAwareMapSurface } from './maphub/RoleAwareMapSurface';
import { pivotSaveFeedback, remainingPivotDrafts, savePivotDraftBatch } from './maphub/pivotDraftSave';
import { askSeasonOfDrawing, someoneElseSignedIn } from './maphub/drawingSeason';
import {
  isOperationalOverlayBlocked,
  mapClutterBlockedTitle,
  type OperationalOverlayId,
  type OperationalOverlayState,
} from './maphub/mapClutterControl';

// نطاقات المؤشّرات (vmin/vmax/invert) — مرآة لـ_INDEX_DOMAIN في raster-service
// (tile_render.py) كي تتطابق أسطورة المقياس مع التصيير الفعليّ. مجهول ⇒ افتراضيّ NDVI.
const INDEX_DOMAIN: Record<string, [number, number, boolean]> = {
  ndvi: [-0.2, 0.9, false], evi: [-0.2, 0.9, false], ndmi: [-0.3, 0.6, false],
  ndwi: [-0.5, 0.5, false], ndsi: [-0.1, 0.6, true], salinity: [-0.1, 0.6, true],
  ndre: [-0.1, 0.6, false], msavi: [-0.2, 0.9, false], moisture: [-0.3, 0.6, false],
  savi: [-0.2, 0.9, false], gndvi: [-0.2, 0.9, false], msi: [0.4, 1.6, true],
};
import HubMap, {
  type ScoutPin, type AlertMarker, type DeviceMarker, type WeatherMarker, type OperationalMarker,
} from '../components/maphub/HubMap';
import FieldDetailDrawer from '../components/maphub/FieldDetailDrawer';
import ImageryTimelineThumb from '../components/maphub/ImageryTimelineThumb';
import { captureLabel, captureTime } from '../components/maphub/captureTime';
import { bindImageryScene, dateHasPersistedCog, dayServesLayer } from '../components/maphub/persistedCog';
import FieldSplitMergeTool from '../components/maphub/FieldSplitMergeTool';
import SceneProvenanceCard from '../components/maphub/SceneProvenanceCard';
import type { DrawFeature } from '../components/maphub/drawing';
import { buildPivotDrawFeature, summarizePivotDesign, createDrawingFeatureOfflineFirst as createDrawingFeature, listDrawingFeaturesWithOfflineQueue as listDrawingFeatures, isDrawingPendingSync, DrawingFeatureReadError, DRAWING_SYNC_CHANGED_EVENT, countLegacyUnscopedDrawingOperations, discardLegacyUnscopedDrawingData, buildAgriculturalZoneFeature, normalizeFieldGeometryForZone, type AgriculturalZoneKind, type PersistedDrawFeature } from '../components/maphub/drawing';

// العرض ثلاثيّ الأبعاد مقسوم بالكود — لا يُحمَّل إلا عند تفعيل وضع التضاريس،
// فلا يُثقِل الحزمة الأساسيّة (يحوي مستقبلاً maplibre-gl الثقيل).
const FarmerMetricsCard = lazy(() => import('../components/fieldview/FarmerMetricsCard'));
const GisTemporalOpsCard = lazy(() => import('../components/fieldview/GisTemporalOpsCard'));
const LevellingDesignCard = lazy(() => import('../components/fieldview/LevellingDesignCard'));
const ScientificPanel = lazy(() => import('../components/fieldview/scientific/ScientificPanel'));
const TerrainView3D = lazy(() => import('../components/maphub/TerrainView3D'));

// محرّك MapLibre GL (WebGL) — إثبات مفهوم المرحلة 2 خلف عَلَم MAP_ENGINE. مقسوم
// بالكود (lazy) فلا يُحمَّل maplibre-gl الثقيل (~250KB) إلا عند تفعيل العَلَم.
const HubMapGL = lazy(() => import('../components/maphub/HubMapGL'));

// هل محرّك MapLibre مُفعَّل؟ (الافتراض leaflet). المرحلة 2ب: الرسم/القياس (Terra
// Draw) والدبابيس والتراكبات متاحة في كِلا المحرّكين (تكافؤ المزايا).

const EMPTY_DRAWINGS: PersistedDrawFeature[] = [];


function idempotencyConfig(source: Record<string, unknown> | null | undefined) {
  const key = source?.idempotency_key;
  return key ? { headers: { 'Idempotency-Key': String(key) } } : undefined;
}

function withoutIdempotency<T extends Record<string, unknown>>(source: T): Omit<T, 'idempotency_key'> {
  const { idempotency_key: _idempotencyKey, ...body } = source;
  return body;
}

// ── الطبقات القابلة للعرض كبلاطات مؤشّر (raster) — من السجلّ ──
// كلّ المؤشّرات التي يحسبها raster-service (CDSE INDEX_EXPR) مع لوحة DS موجودة.
// ('moisture' المكافئ لـNDMI مُستثنى تفادياً للتكرار.)
const RAW_IMAGERY_INDEX_ID = 'truecolor';
// Salinity is processed and stored as NDSI; every other layer under its own name.
const processedIndexOf = (layer: string) => (layer === 'salinity' ? 'ndsi' : layer);
const CORE_TIMELINE_THUMBNAIL_INDEX_IDS = new Set([
  RAW_IMAGERY_INDEX_ID, 'ndvi', 'ndre', 'ndmi', 'msavi', 'ndwi', 'salinity',
]);

const ADVANCED_ANALYSIS_INDEX_IDS = new Set([
  'evi', 'savi', 'gndvi', 'msi', 'reci', 'gci', 'arvi', 'sipi', 'nbr', 'ccci', 'vari', 'gli', 'bsi',
]);

const RASTER_INDEX_IDS = new Set([
  ...CORE_TIMELINE_THUMBNAIL_INDEX_IDS,
  ...ADVANCED_ANALYSIS_INDEX_IDS,
]);
const INDICATOR_LAYERS = layersOfKind('index')
  .filter((l) => RASTER_INDEX_IDS.has(l.id))
  .map((l) => ({ id: l.id, label: l.labelAr, cmap: (l.colormap ?? 'ndvi') as CmapId }));

// خرائط الأساس من السجلّ (kind:'basemap').
const BASEMAPS = availableBasemapLayers(import.meta.env as Record<string, string | undefined>)
  .map((b) => ({ id: b.id, label: b.labelAr }));

// تسمية مختصرة + حدّا المفتاح للطبقة (عرض ColormapLegend).
const LAYER_LEGEND: Record<string, { short: string; low: string; high: string }> = {
  truecolor: { short: 'TrueColor', low: 'صورة خام', high: 'ألوان طبيعية' },
  ndvi: { short: 'NDVI', low: 'إجهاد', high: 'كثيف' },
  ndmi: { short: 'NDMI', low: 'جافّ', high: 'رطب' },
  salinity: { short: 'الملوحة', low: 'منخفضة', high: 'مرتفعة' },
  evi: { short: 'EVI', low: 'إجهاد', high: 'كثيف' },
  savi: { short: 'SAVI', low: 'إجهاد', high: 'كثيف' },
  msavi: { short: 'MSAVI', low: 'إجهاد', high: 'كثيف' },
  ndwi: { short: 'NDWI', low: 'نبات أو يابسة', high: 'مياه' },
  gndvi: { short: 'GNDVI', low: 'منخفض', high: 'مرتفع' },
  ndre: { short: 'NDRE', low: 'منخفض', high: 'مرتفع' },
  reci: { short: 'RECI', low: 'منخفض', high: 'كلوروفيل' },
  gci: { short: 'GCI', low: 'منخفض', high: 'كلوروفيل' },
  arvi: { short: 'ARVI', low: 'إجهاد', high: 'كثيف' },
  sipi: { short: 'SIPI', low: 'منخفض', high: 'صبغات' },
  nbr: { short: 'NBR', low: 'منخفض', high: 'مرتفع' },
  ccci: { short: 'CCCI', low: 'منخفض', high: 'كلوروفيل' },
  vari: { short: 'VARI', low: 'منخفض', high: 'أخضر' },
  gli: { short: 'GLI', low: 'منخفض', high: 'أخضر' },
  bsi: { short: 'BSI', low: 'غطاء', high: 'تربة عارية' },
  msi: { short: 'MSI', low: 'رطب', high: 'إجهاد' },
};


function normalizeDateOnly(value: string | null | undefined): string {
  return String(value ?? '').slice(0, 10);
}

function parseDateMs(value: string | null | undefined): number | null {
  const date = normalizeDateOnly(value);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return null;
  const ms = Date.parse(`${date}T00:00:00Z`);
  return Number.isFinite(ms) ? ms : null;
}

function cloudBandColor(value: number | null | undefined): string {
  if (typeof value !== 'number') return '#64748b';
  if (value <= 10) return '#16a34a';
  if (value <= 25) return '#84cc16';
  if (value <= 45) return '#f59e0b';
  return '#dc2626';
}


type TrueColorRuntimeStatus = {
  state: 'idle' | 'checking' | 'ready' | 'unavailable' | 'error';
  message: string;
  endpoint?: string;
};

const TRUECOLOR_UNAVAILABLE_MESSAGE = 'الصورة الخام غير جاهزة من raster-service — شغّل تجهيز 3/6/12/24 شهر أو تحقّق من إعدادات CDSE.';

function summarizeTwoYearTimeline(dates: FieldImageryDateOption[]): { items: FieldImageryDateOption[]; ready: number; pending: number; avgCloud: number | null } {
  const byDate = new Map<string, FieldImageryDateOption>();
  for (const raw of dates) {
    const date = normalizeDateOnly(raw.date);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) continue;
    const prev = byDate.get(date);
    if (!prev) {
      byDate.set(date, { ...raw, date, indices: raw.indices ? [...new Set(raw.indices)] : undefined });
      continue;
    }
    byDate.set(date, {
      ...prev,
      has_cog: Boolean(prev.has_cog || raw.has_cog),
      cloud_pct: typeof prev.cloud_pct === 'number' ? prev.cloud_pct : raw.cloud_pct,
      cloud_cover: typeof prev.cloud_cover === 'number' ? prev.cloud_cover : raw.cloud_cover,
      scene_id: prev.scene_id ?? raw.scene_id ?? null,
      indices: [...new Set([...(prev.indices ?? []), ...(raw.indices ?? [])])],
    });
  }
  const valid = [...byDate.values()]
    .map((item) => ({ item, ms: parseDateMs(item.date) }))
    .filter((entry): entry is { item: FieldImageryDateOption; ms: number } => entry.ms != null)
    .sort((a, b) => b.ms - a.ms);
  // العرض البصري لا يقتصر على «آخر تاريخ/يوليو»؛ يعرض كل التواريخ الجاهزة التي
  // أرجعها الخادم حتى حدّ السنتين/الـlimit. الخادم يحدّد النطاق الزمني الفعلي.
  const items = valid.map((entry) => entry.item);
  const ready = items.filter((item) => item.has_cog).length;
  const pending = Math.max(0, items.length - ready);
  const cloudValues = items
    .map((item) => typeof item.cloud_pct === 'number' ? item.cloud_pct : (typeof item.cloud_cover === 'number' ? item.cloud_cover : null))
    .filter((value): value is number => value != null);
  const avgCloud = cloudValues.length ? cloudValues.reduce((a, b) => a + b, 0) / cloudValues.length : null;
  return { items, ready, pending, avgCloud };
}

const BACKFILL_MONTH_OPTIONS = [3, 6, 12, 24] as const;

function monthLabel(date: string): string {
  const d = normalizeDateOnly(date);
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? `${d.slice(0, 4)}-${d.slice(5, 7)}` : '—';
}

const PIN_CATEGORY_CODES: Record<string, string> = {
  'آفة': 'pest', 'مرض': 'disease', 'نقص تغذية': 'nutrient',
  'إجهاد مائيّ': 'water_stress', 'عشب ضارّ': 'weed', 'غير حيوي': 'abiotic', 'أخرى': 'other',
};
const PIN_CATEGORIES = Object.keys(PIN_CATEGORY_CODES);
function pinCategoryLabel(value?: string | null): string {
  return PIN_CATEGORIES.find(label => label === value || PIN_CATEGORY_CODES[label] === value) ?? 'آفة';
}

// ── طبقة التربة (SoilGrids) — الخصائص الثمانية المدعومة + أعماقها (عقد raster-service) ──
// التسميات العربيّة للقوائم المنسدلة (name_ar الرسميّ من الخادم يُعرَض للطبقة النشطة عبر
// tilejson.name_ar). الأعماق مطابقة لعقد الخادم؛ الافتراضيّ 0-5cm.
const SOIL_PROPERTIES: { key: SoilProperty; label: string }[] = [
  { key: 'phh2o', label: 'الحموضة (pH)' },
  { key: 'clay', label: 'الطين (Clay)' },
  { key: 'sand', label: 'الرمل (Sand)' },
  { key: 'silt', label: 'الطمي (Silt)' },
  { key: 'soc', label: 'الكربون العضويّ (SOC)' },
  { key: 'cec', label: 'السعة التبادليّة (CEC)' },
  { key: 'nitrogen', label: 'النيتروجين (Nitrogen)' },
  { key: 'bdod', label: 'الكثافة الظاهريّة (BDOD)' },
];
const SOIL_DEPTHS = ['0-5cm', '5-15cm', '15-30cm', '30-60cm', '60-100cm', '100-200cm'];

type MapHubLocationState = {
  fieldId?: string;
  openCdse?: boolean;
  indicator?: string;
  from?: string;
  showWeather?: boolean;
};

function fieldDeleteScope(auth: ReturnType<typeof useAuthStore.getState>) {
  const account = auth.user?.id ?? auth.user?.email;
  if (!auth.isAuthenticated || !auth.token || auth.token !== getAccessToken() || !auth.tenantId || account == null) return null;
  const scope = JSON.stringify([auth.tenantId, String(account)]);
  return getAuthScope() === scope ? scope : null;
}

// The days as each of the two reads last answered, and the order they were asked in. `refused`: the
// last refusal, which no answer asked for before it survives.
interface DaysRead { asked: number; days: FieldImageryDateOption[] }
interface ShownDates { refused: number; read: boolean; prepared: DaysRead; strip: DaysRead }
const NO_DAYS: DaysRead = { asked: 0, days: [] };
const NO_DATES: ShownDates = { refused: 0, read: false, prepared: NO_DAYS, strip: NO_DAYS };

function MapHubCore() {
  const [glUnavailable, setGlUnavailable] = useState(false);
  const showGL = MAP_ENGINE === 'maplibre' && !glUnavailable;
  const location = useLocation();
  const navigate = useNavigate();
  const initialSearch = useMemo(() => new URLSearchParams(location.search), [location.search]);
  const routeState = (location.state ?? {}) as MapHubLocationState;
  const routeFieldId = routeState.fieldId ?? initialSearch.get('field_id') ?? initialSearch.get('fieldId') ?? undefined;
  const {
    options: fields,
    isLoading,
    isError,
    refetch,
    fieldId,
    setFieldId,
    routeFieldIsInvalid,
    storedFieldIsInvalid,
    selectionReason,
  } = useSelectedField({ routeFieldId });
  const auth = useAuthStore();
  const { user, tenantId } = auth;
  const deleteScope = fieldDeleteScope(auth);
  const drawingOwnerScope = getAuthScope();
  const mutateAllowed = canMutate(user?.role);
  // كتابات الرسم (Pivot/Zones) تتطلّب FIELD_EDIT في الخلفيّة (owner/manager)؛ الدبابيس
  // يقبلها الخادم من أيّ مستخدم مسجَّل (get_current_user) — فلا تُحجَب عن المُشاهِد.
  const fieldCreateAllowed = can(user?.role, 'create', 'field');
  const fieldEditAllowed = canMutate(user?.role, 'field');
  const fieldDeleteAllowed = deleteScope !== null && can(user?.role, 'delete', 'field');
  const pinAllowed = !!user;

  const detailQ = useFieldDetail(fieldId || undefined);
  const integrationsQ = useFieldIntegrations(fieldId);

  // ── حالة العرض (تُستعاد تلقائيّاً من localStorage — «العودة لنفس البيئة») ──────
  const savedWorkspace = useMemo(() => loadWorkspace(), []);
  const [mode, setMode] = useState<'2d' | '3d'>(savedWorkspace?.mode === '3d' ? '3d' : '2d');
  const [basemapId, setBasemapId] = useState<string>(savedWorkspace?.basemapId ?? (BASEMAPS[0]?.id ?? 'satellite'));
  const routeIndicator = routeState.indicator ?? initialSearch.get('index') ?? initialSearch.get('indicator') ?? undefined;
  const requestedCdseOpen = routeState.openCdse === true || initialSearch.get('source') === 'my-fields' || !!routeIndicator;
  // الطقس لا يُفتَح افتراضيّاً عند فتح حقل من «حقولي» — الافتراضيّ صورة القمر
  // الصناعيّ (CDSE/NDVI) مع أسطورتها. يُفتَح الطقس فقط بطلب صريح (weather=1/state).
  const requestedWeatherOpen = routeState.showWeather === true
    || initialSearch.get('weather') === '1'
    || initialSearch.get('weather') === 'true';
  // فتح «حقل جديد» عبر رابط عميق (من شاشة «حقولي») — زرّ الإنشاء انتقل إلى حقولي.
  const requestedAddOpen = initialSearch.get('add') === '1';
  // الافتراضيّ عند فتح حقل: صورة الحقل الخام TrueColor من raster-service داخل حدود الحقل.
  // المؤشرات NDVI/NDMI… overlays تفسيرية تُختار فوقها، والطقس لا يُفتح إلا صراحةً.
  const [activeIndicator, setActiveIndicator] = useState<string | null>(
    requestedCdseOpen ? (routeIndicator ?? RAW_IMAGERY_INDEX_ID) : (savedWorkspace?.activeIndicator ?? RAW_IMAGERY_INDEX_ID),
  );
  const [imageryTs, setImageryTs] = useState(0); // cache-bust للبلاطات بعد معالجة Sentinel/COG
  const [selectedImageryDate, setSelectedImageryDate] = useState<string>('latest');
  const [processingImages, setProcessingImages] = useState<ReadonlySet<string>>(() => new Set()); // PR2: صور قيد المعالجة الصريحة
  const [datesShown, setDatesShown] = useState(NO_DATES);
  // A partial refresh can leave one list older: of a day both know the newer one speaks, also when
  // it says that nothing is ready; the older one only adds what the newer lacks of the same scene.
  const [storedImageryDates, availableImageryDates, timelineImageryDates] = useMemo(() => {
    const { prepared, strip } = datesShown;
    const [newer, older] = strip.asked > prepared.asked ? [strip, prepared] : [prepared, strip];
    const before = new Map(older.days.map((d) => [d.date, d]));
    const now = new Map([...before, ...newer.days.map((d) => [d.date, d] as const)]);
    const told = ({ date }: FieldImageryDateOption) => bindImageryScene(now.get(date)!, before.get(date), activeIndicator);
    const stored = prepared.days.map(told);
    const ready = stored.filter((d) => dayServesLayer(activeIndicator, d));
    // The strip keeps every day; one prepared for another layer only is not ready for this one.
    const all = strip.days.map(told).map((d) => (dayServesLayer(activeIndicator, d) ? d : { ...d, has_cog: false }));
    return [stored, ready, all.length ? all : ready];
  }, [datesShown, activeIndicator]);
  // نافذة شريط الصور التاريخيّ (بالأشهر). تُقاد بزرّ الفترة المختار (3/6/12/24) — فبدل
  // سحب 24 شهراً دائماً، يعرض الشريط تواريخ المزوّد ضمن الفترة المطلوبة فقط.
  const [timelineMonths, setTimelineMonths] = useState<number>(24);
  const [trueColorRuntime, setTrueColorRuntime] = useState<TrueColorRuntimeStatus>({ state: 'idle', message: 'لم يتم اختيار حقل بعد.' });
  // لكلّ حقل وحساب انشغالُه ورسالته: طلبٌ لحقلٍ سابق لا يمنع الحاليّ ولا يُعلَن باسمه.
  const [backfillBusy, setBackfillBusy] = useState<ReadonlySet<string>>(() => new Set());
  const [backfillStatus, setBackfillStatus] = useState<Readonly<Record<string, string>>>({});
  const fieldViewStatus = routeFieldIsInvalid
    ? 'الرابط يشير إلى حقل غير متاح لهذا المستخدم؛ تم استخدام الحقل النشط المتاح.'
    : storedFieldIsInvalid
      ? 'الحقل المحفوظ لم يعد متاحاً؛ تم اختيار حقل متاح تلقائياً.'
      : selectionReason === 'route'
        ? 'تم فتح الحقل من رابط FieldView مباشر.'
        : null;
  const [showImageryTimeline, setShowImageryTimeline] = useState(false);
  const [opacity, setOpacity] = useState(savedWorkspace?.opacity ?? 0.75);
  const [compare, setCompare] = useState(savedWorkspace?.compare ?? false);
  const [leftLayer, setLeftLayer] = useState<string>(savedWorkspace?.leftLayer ?? (INDICATOR_LAYERS[0]?.id ?? 'ndvi'));
  const [rightLayer, setRightLayer] = useState<string>(savedWorkspace?.rightLayer ?? (INDICATOR_LAYERS[1]?.id ?? 'ndmi'));
  // نمط المقارنة: «مؤشّران» (الافتراض، مؤشّرَان مختلفان في نفس التاريخ) أو «تاريخان»
  // (نفس المؤشّر بين تاريخَين مخزَّنَين — مقارنة زمنيّة حقيقيّة). التاريخ الأيمن للنمط الثاني.
  const [compareMode, setCompareMode] = useState<'indicators' | 'dates'>('indicators');
  const [compareRightDate, setCompareRightDate] = useState<string>('latest');
  const [workspaceOptions, setWorkspaceOptions] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(() => !window.matchMedia?.('(max-width: 767px)').matches);
  const [drawTools, setDrawTools] = useState(savedWorkspace?.drawTools ?? false);
  const [pinMode, setPinMode] = useState(savedWorkspace?.pinMode ?? false);
  // ── طبقات التراكب (مستقلّة؛ تُستعاد من المخزن) ──────────
  const [showWeather, setShowWeather] = useState(requestedWeatherOpen); // لا نستعيد الطقس من workspace كي لا يصبح افتراضياً
  const [showAlerts, setShowAlerts] = useState(savedWorkspace?.showAlerts ?? false);
  const [showDevices, setShowDevices] = useState(savedWorkspace?.showDevices ?? false);
  const [showEquipment, setShowEquipment] = useState(false);
  const [showTasks, setShowTasks] = useState(false);
  // ── طبقات التضاريس (DEM حقيقيّ من raster-service) — ثلاثة مبدّلات مستقلّة ──────
  // صدق صارم: البلاطات/الكنتور تُعرَض فقط حين available/computed؛ وإلّا نُظهر
  // رسالة user_message من الخادم (لا اختراع تضاريس). لا تُستعاد من workspace (افتراضيّ مُطفأ).
  const [showHillshade, setShowHillshade] = useState(false);
  const [showSlope, setShowSlope] = useState(false);
  const [showContours, setShowContours] = useState(false);
  const [hillshadeTj, setHillshadeTj] = useState<TerrainTileJson | null>(null);
  const [slopeTj, setSlopeTj] = useState<TerrainTileJson | null>(null);
  const [contoursData, setContoursData] = useState<FieldContours | null>(null);
  const [contoursNote, setContoursNote] = useState<string | null>(null);
  // ── طبقة التربة (SoilGrids) — تقدير عالميّ (~250م) لإرشاد أخذ العيّنات فقط ──────
  // صدق صارم: البلاطة تُعرَض فقط حين available:true؛ وإلّا نُظهر user_message من الخادم
  // (لا اختراع قيم تربة). الـdisclaimer يُعرَض دوماً حين المبدّل مفعّل. لا تُستعاد من
  // workspace (افتراضيّ مُطفأ). الافتراضيّ عمق 0-5cm وخاصّيّة الحموضة (phh2o).
  const [showSoil, setShowSoil] = useState(false);
  const [soilProperty, setSoilProperty] = useState<SoilProperty>('phh2o');
  const [soilDepth, setSoilDepth] = useState<string>(SOIL_DEPTHS[0]);
  const [soilTj, setSoilTj] = useState<SoilTileJson | null>(null);
  // ── نقاط أخذ العيّنات المقترَحة (🧪) — طبقة مستقلّة عن بلاطة التربة. لا تُستعاد من
  // workspace (افتراضيّ مُطفأ). تُجلَب من fetchSoilSamplingPlan للحقل المختار بـbbox
  // حدوده؛ computed:false/فارغ ⇒ لا نقاط + ملاحظة صادقة (لا اختراع نقاط).
  const [showSoilSamples, setShowSoilSamples] = useState(false);
  const [soilSamplePoints, setSoilSamplePoints] = useState<Array<{ id: string; lat: number; lng: number; label: string; reason?: string }>>([]);
  const [soilSamplesBusy, setSoilSamplesBusy] = useState(false);
  const [soilSamplesNote, setSoilSamplesNote] = useState<string | null>(null);
  // OneSoil-style وضع FieldView: «فلاح» (ملخّص أساسيّ) أو «خبير» (كلّ الأدوات).
  // يُحفَظ محلّيّاً — لا يلمس نوع لقطة مساحة العمل. الافتراضيّ فلاح (بساطة أوّلاً).
  const [fieldMode, setFieldMode] = useState<'farmer' | 'expert'>(() => {
    try { return localStorage.getItem('sahool:fieldview:mode') === 'expert' ? 'expert' : 'farmer'; } catch { return 'farmer'; }
  });
  const setFieldModePersist = useCallback((m: 'farmer' | 'expert') => {
    setFieldMode(m);
    try { localStorage.setItem('sahool:fieldview:mode', m); } catch { /* تجاهُل حظر التخزين */ }
  }, []);
  const [showPivots, setShowPivots] = useState(false);
  const [pivotDesigner, setPivotDesigner] = useState(false);
  const [pivotRadiusM, setPivotRadiusM] = useState(400);
  const [pivotStartAngleDeg, setPivotStartAngleDeg] = useState(0);
  const [pivotEndAngleDeg, setPivotEndAngleDeg] = useState(360);
  const [pivotRingCount, setPivotRingCount] = useState(4);
  const [pivotSpanCount, setPivotSpanCount] = useState(8);
  const [pivotDrafts, setPivotDrafts] = useState<DrawFeature[]>([]);
  const canDesignPivot = fieldEditAllowed && !!drawingOwnerScope;
  const fieldPivotDrafts = useMemo(() => {
    if (!canDesignPivot) return [];
    return pivotDrafts.filter((draft) =>
      draft.properties.fieldId === fieldId && draft.properties.localOwnerScope === drawingOwnerScope);
  }, [canDesignPivot, pivotDrafts, fieldId, drawingOwnerScope]);
  const currentFieldRef = useRef(fieldId);
  currentFieldRef.current = fieldId;
  const currentOwnerRef = useRef(drawingOwnerScope);
  currentOwnerRef.current = drawingOwnerScope;
  useEffect(() => {
    setPivotDesigner(false);
    setPivotDrafts([]);
  }, [drawingOwnerScope, canDesignPivot]);
  const [drawingReadError, setDrawingReadError] = useState<string | null>(null);
  // Drawings queued by an older build under one shared key: never replayed (owner unknown),
  // but shown so they do not disappear silently.
  const [legacyDrawingCount, setLegacyDrawingCount] = useState(() => countLegacyUnscopedDrawingOperations());
  const [drawingRevision, setDrawingRevision] = useState(0);
  useEffect(() => {
    const reload = () => setDrawingRevision((n) => n + 1);
    window.addEventListener(DRAWING_SYNC_CHANGED_EVENT, reload);
    return () => window.removeEventListener(DRAWING_SYNC_CHANGED_EVENT, reload);
  }, []);
  const [storedPivotPersisted, setPivotPersisted] = useState<PersistedDrawFeature[]>([]);
  const [storedZonePersisted, setZonePersisted] = useState<PersistedDrawFeature[]>([]);
  const [loadedDrawings, setLoadedDrawings] = useState<{ owner: string | null; field: string } | null>(null);
  const drawingsInScope = !!drawingOwnerScope && loadedDrawings?.owner === drawingOwnerScope && loadedDrawings.field === fieldId;
  const pivotPersisted = useMemo(() => {
    if (!drawingsInScope) return [];
    return canDesignPivot ? storedPivotPersisted : storedPivotPersisted.filter((f) => !isDrawingPendingSync(f));
  }, [drawingsInScope, canDesignPivot, storedPivotPersisted]);
  const zonePersisted = drawingsInScope ? storedZonePersisted : EMPTY_DRAWINGS;
  const mapDrawings = useMemo(() => showPivots ? [...pivotPersisted, ...zonePersisted, ...fieldPivotDrafts] : [],
    [showPivots, pivotPersisted, zonePersisted, fieldPivotDrafts]);
  const [zoneDesigner, setZoneDesigner] = useState(false);
  const [zoneKind, setZoneKind] = useState<AgriculturalZoneKind>('management-zone');
  const [zoneRate, setZoneRate] = useState(120);
  const [zoneRateUnit, setZoneRateUnit] = useState('kg/ha');
  const [zoneSyncBusy, setZoneSyncBusy] = useState(false);
  const [pivotSyncBusy, setPivotSyncBusy] = useState(false);
  // دبابيس الاستكشاف الدائمة (v94): تُجلَب من الخادم وتُحفَظ (RLS، معزولة بالمستأجِر)
  // فتبقى عبر الجلسات والأجهزة — لا حالة جلسة محلّيّة. نمط SatellitePage: مُخزَّنة من
  // الخادم + تفاؤليّة محلّيّة تُدمَج بلا تكرار حتى تظهر من إعادة الجلب. صدق: القاعدة غير
  // مفعّلة ⇒ pins:[] + note_ar (لا اختراع مشاهدات).
  const scoutingPinsQ = useScoutingPins(fieldId);
  const createScoutPin = useCreateScoutingPin(fieldId);
  const [optimisticPins, setOptimisticPins] = useState<ScoutPin[]>([]);
  useEffect(() => { setOptimisticPins([]); }, [fieldId]);
  const serverPins = useMemo<ScoutPin[]>(
    () => (scoutingPinsQ.data?.pins ?? []).map((r: ScoutingPinRecord) => ({
      id: r.pin_id, lat: r.lat, lng: r.lng, note: r.note_ar ?? '', category: pinCategoryLabel(r.issue_category),
    })),
    [scoutingPinsQ.data],
  );
  const pins = useMemo<ScoutPin[]>(() => {
    const ids = new Set(serverPins.map((p) => p.id));
    return [...serverPins, ...optimisticPins.filter((p) => !ids.has(p.id))];
  }, [serverPins, optimisticPins]);
  const [pinCategory, setPinCategory] = useState(pinCategoryLabel(savedWorkspace?.pinCategory));
  // ── v2: لقطة عرض الخريطة (مركز lat/lng + تكبير) — تُستعاد وتُلتقط من الخريطة ──
  const [mapView, setMapView] = useState<SahoolMapView | null>(savedWorkspace?.mapView ?? null);
  // مفتاح إعادة التركيب — يتغيّر عند استيراد مشروع ذي عرض، فتُعاد الخريطة وتبدأ من
  // العرض الجديد (initialView). أوّل تحميل = 0 (لقطة localStorage تُمرَّر كـinitialView).
  const [restoreKey, setRestoreKey] = useState(0);
  // اللقطة الابتدائيّة للتمرير للخريطة عند (إعادة) التركيب. تُلتقط من الحالة الحاليّة
  // عند تغيّر restoreKey فقط — لا تتغيّر مع التقاط الحركة (mapView state) كي لا تُعاد
  // الخريطة عند كلّ moveend. (mapView يُقرأ عمداً مرّةً عند كلّ remount.)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const initialMapView = useMemo<SahoolMapView | null>(() => mapView, [restoreKey]);
  const [detailOpen, setDetailOpen] = useState(false);
  const [showAddField, setShowAddField] = useState(false);
  // أداة الرسم التي يُفتح بها حوار إضافة الحقل («حقل دائري» يفتحه بالدائرة جاهزة).
  const [addFieldTool, setAddFieldTool] = useState<'circle' | 'freehand' | null>(null);
  const [showSplitMerge, setShowSplitMerge] = useState(false); // أداة الدمج/التقسيم — مغلقة افتراضيّاً
  const [search, setSearch] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<{ fieldId: string; scope: string; session: string } | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [geometryHistory, setGeometryHistory] = useState<Array<{ revision: number; changed_at?: string | null; reason?: string | null; source?: string | null }>>([]);
  const [geometryHistoryBusy, setGeometryHistoryBusy] = useState(false);
  const [geometryReverting, setGeometryReverting] = useState<ReadonlySet<string>>(() => new Set());
  const geometryRevertBusy = geometryReverting.has(JSON.stringify([drawingOwnerScope, fieldId]));

  const deleteTargetCurrent = fieldDeleteAllowed && deleteTarget !== null && deleteTarget.fieldId === fieldId
    && deleteTarget.scope === deleteScope && deleteTarget.session === auth.token;
  useEffect(() => {
    if (deleteTarget && !deleteTargetCurrent) setDeleteTarget(null);
  }, [deleteTarget, deleteTargetCurrent]);

  // ── حفظ/استيراد مساحة العمل (.sahool-project.json) — مستوحى من GeoLibre ──────
  // عميل-فقط: التصدير يقرأ الحالة الحاليّة، والاستيراد يستدعي الـsetters القائمة.
  const projectInputRef = useRef<HTMLInputElement>(null);
  const imageryRefreshKeyRef = useRef<string>('');
  const unpreparedNoticeDueRef = useRef(false);
  // الحقل المعروض الآن (null بعد تفكيك المكوّن): ردٌّ متأخّر لحقلٍ آخر لا يكتب فوق حالته.
  const shownFieldRef = useRef<string | null>(null);
  // Every run followed for one person on this page holds the same token. Leaving the page or the
  // account voids it, and so ends all of them.
  const backfillPollTokenRef = useRef(0);
  useEffect(() => () => { backfillPollTokenRef.current += 1; }, [drawingOwnerScope]);
  const twoYearTimeline = useMemo(() => summarizeTwoYearTimeline(timelineImageryDates), [timelineImageryDates]);
  const imageryTimelineScrollRef = useRef<HTMLDivElement>(null);

  // أزرار تمرير صريحة: شريطٌ أفقيّ بلا مؤشّر بصريّ لا يُكتشَف — يفترض المستخدم أنّ
  // ما يراه هو كلّ المشاهد. الاتّجاه منطقيّ لا فيزيائيّ: «الأحدث» يمشي نحو بداية
  // القائمة (المرتّبة تنازليّاً) أيّاً كان اتّجاه الصفحة، و`scrollBy` نسبيّ فلا
  // يعتمد على اصطلاح أصل `scrollLeft` المختلف بين RTL وLTR.
  const scrollImageryTimeline = useCallback((direction: 'newer' | 'older') => {
    const node = imageryTimelineScrollRef.current;
    if (!node) return;
    const step = Math.max(280, Math.round(node.clientWidth * 0.75));
    const rtl = getComputedStyle(node).direction === 'rtl';
    const toStart = direction === 'newer';
    node.scrollBy({ left: (toStart ? -1 : 1) * (rtl ? -step : step), behavior: 'smooth' });
  }, []);

  // البطاقة المختارة تُجلَب إلى المرأى عند تغيّر الاختيار من **خارج** الشريط: زرّ
  // «الأحدث»، أو منتقي التاريخ، أو استعادة مساحة عمل محفوظة. بدون هذا يبقى التمييز
  // الأخضر على بطاقة خارج الشاشة، فيبدو الشريط وكأنّه لم يستجب. `inline: 'nearest'`
  // لا يُحرّك الشريط إن كانت البطاقة ظاهرة أصلاً — فلا قفزة عند النقر داخل الشريط.
  useEffect(() => {
    const container = imageryTimelineScrollRef.current;
    if (!container || selectedImageryDate === 'latest') return;
    const target = container.querySelector<HTMLElement>(
      `[data-date="${CSS.escape(selectedImageryDate)}"]`,
    );
    // scrollIntoView على العنصر يُمرّر كلّ سلف قابل للتمرير — بما فيه الصفحة. نحصر
    // الأثر في الشريط وحده.
    if (!target) return;
    // الإزاحة تُحسَب من **فرق المستطيلين** لا من offsetLeft، وتُطبَّق بـscrollBy:
    // الواجهة RTL، وفيها أصل التمرير عند اليمين و`scrollLeft` يتراوح من سالب إلى
    // صفر. حسابٌ مطلق مع `Math.max(0, …)` يقصّ كلّ هدف سالب إلى صفر، فلا يصل الشريط
    // إلى تاريخ أقدم إطلاقاً — يعود دائماً إلى الأحدث. الفرق النسبيّ محايد الاتّجاه
    // فيعمل تحت RTL وLTR بلا معرفة اصطلاح الأصل.
    const box = container.getBoundingClientRect();
    const item = target.getBoundingClientRect();
    const delta = item.left + item.width / 2 - (box.left + box.width / 2);
    if (Math.abs(delta) < 1) return; // ظاهرة ومتمركزة أصلاً ⇒ لا حركة
    container.scrollBy({ left: delta, behavior: 'smooth' });
  }, [selectedImageryDate, twoYearTimeline.items]);
  const dateSelectorDates = availableImageryDates.length > 0 ? availableImageryDates : timelineImageryDates;
  // The panes of a comparison show layers of their own, not the active one.
  const compareDates = storedImageryDates.length > 0 ? storedImageryDates : timelineImageryDates;

  useEffect(() => {
    if (!requestedCdseOpen) return;
    const next = routeIndicator || 'ndvi';
    if (INDICATOR_LAYERS.some((l) => l.id === next)) setActiveIndicator(next);
    setCompare(false);
    setMode('2d');
  }, [requestedCdseOpen, routeIndicator]);

  useEffect(() => {
    if (!requestedWeatherOpen) return;
    setShowWeather(true);
  }, [requestedWeatherOpen]);

  // رابط عميق ?add=1 (من «حقولي») يفتح نموذج إنشاء الحقل — مقيَّد بصلاحيّة الإنشاء.
  useEffect(() => {
    if (!fieldCreateAllowed) {
      setShowAddField(false);
      setShowSplitMerge(false);
      setAddFieldTool(null);
    } else if (requestedAddOpen) {
      setAddFieldTool(null);
      setShowAddField(true);
    }
  }, [requestedAddOpen, fieldCreateAllowed]);

  // التقاط عرض الخريطة (moveend من أيّ محرّك) — كتابة مُتسامِحة (idempotent): إن
  // لم يتغيّر المركز/التكبير لا نُحدّث الحالة، فلا حلقة استعادة↔حركة ولا حفظ زائد.
  const handleViewChange = useCallback((center: [number, number], zoom: number) => {
    const next: SahoolMapView = { centerLat: center[0], centerLng: center[1], zoom };
    setMapView((prev) => {
      if (prev
        && prev.centerLat === next.centerLat
        && prev.centerLng === next.centerLng
        && prev.zoom === next.zoom) return prev; // لا تغيير ⇒ لا re-render/حفظ
      return next;
    });
  }, []);

  // تواريخ CDSE المتاحة للحقل. الربط مهم: لا نترك رابط البلاطات يطلب latest
  // عندما يختار المستخدم مشهداً محدداً، حتى لا تختلط طبقات/كاش بتواريخ مختلفة.
  // ما جُلب لحقلٍ أو حسابٍ سابق يُمحى أثناء الرسم نفسه، قبل أن يعمل أثرٌ واحد باسم التالي:
  // لا يُعرَض له ولا يُجهَّز ولا يُسترجَع عليه.
  const shownFor = JSON.stringify([fieldId, tenantId, drawingOwnerScope]);
  const [dataFor, setDataFor] = useState(shownFor);
  // The dates are those of one layer: another layer's are cleared with it, the chosen day is kept.
  // FINDING-006: نمرّر المؤشّر النشط كي يقصر الخادم التواريخ على ما له COG لهذا
  // المؤشّر تحديداً — فلا يُعرَض تاريخ «جاهز» لمؤشّر آخر فتظهر بلاطة شفّافة عند اختياره.
  const datesIndex = activeIndicator && activeIndicator !== RAW_IMAGERY_INDEX_ID ? activeIndicator : undefined;
  // What the dates on screen must answer for: this field, person, layer and window of months.
  const datesWanted = {
    key: JSON.stringify([shownFor, activeIndicator, timelineMonths]), layer: activeIndicator,
    fieldId, idx: datesIndex, months: timelineMonths,
  };
  const datesWantedRef = useRef(datesWanted);
  datesWantedRef.current = datesWanted;
  const [datesOf, setDatesOf] = useState(activeIndicator);
  // An answer asked for earlier never replaces one asked for later. Each list has its own place in
  // that order, as one of the two reads may fail.
  const datesAskedRef = useRef(0);
  const datesShownRef = useRef(NO_DATES);
  const showDates = useCallback((next: ShownDates) => {
    datesShownRef.current = next;
    setDatesShown(next);
  }, []);
  if (dataFor !== shownFor || datesOf !== activeIndicator) {
    setDatesOf(activeIndicator);
    showDates({ ...NO_DATES, refused: datesShownRef.current.refused });
  }
  if (dataFor !== shownFor) {
    setDataFor(shownFor);
    setSelectedImageryDate('latest');
    setCompareRightDate('latest');
    setGeometryHistory([]);
    setContoursData(null);
    setContoursNote(null);
    setSoilSamplePoints([]);
    setSoilSamplesNote(null);
  }
  const readImageryDates = useCallback(async () => {
    const { key, fieldId: field, idx, months } = datesWantedRef.current;
    const { layer } = datesWantedRef.current;
    if (!field) return;
    const asked = ++datesAskedRef.current;
    let denied = false;
    // A failed read says nothing of the dates: what is known stays, and so does the chosen day.
    const failed = (cause: unknown) => { denied ||= accessDenied(cause); return null; };
    const [dates, allDates] = await Promise.all([
      readFieldImageryAvailableDates(field, idx, 240).catch(failed),
      // TIMELINE-PROVIDER-DATES (طلب المستخدم 2026-07-12): شريط الصور التاريخيّ يعرض
      // محور الالتقاط الحقيقيّ كاملاً حسب الطبقة المختارة — الجاهز لهذا المؤشّر يحمل
      // صورته، وتواريخ المزوّد غير المعالَجة تظهر بتاريخها «ينتظر COG» بلا صورة.
      readFieldImageryAvailableDates(field, idx, 240, { includeProvider: true, months }).catch(failed),
    ]);
    if (datesWantedRef.current.key !== key) return;
    const shown = datesShownRef.current;
    if (denied) {
      if (asked > Math.max(shown.prepared.asked, shown.strip.asked)) {
        // The refusal is the newest word on both lists: an answer asked for before it adds nothing.
        showDates({ ...NO_DATES, read: shown.read, refused: Math.max(asked, shown.refused) });
      }
      return;
    }
    const newestFirst = (list: FieldImageryDateOption[]) => [...list].sort((a, b) => b.date.localeCompare(a.date));
    const next = { ...shown };
    if (dates && asked > Math.max(shown.prepared.asked, shown.refused)) {
      next.prepared = { asked, days: newestFirst(dates) };
      next.read = true;
    }
    const timeline = allDates?.length ? allDates : dates?.filter((d) => dayServesLayer(layer, d));
    const stripRead = allDates && timeline && asked > Math.max(shown.strip.asked, shown.refused);
    if (stripRead) next.strip = { asked, days: newestFirst(allDates) };
    showDates(next);
    if (!stripRead) return;
    setSelectedImageryDate((prev) => (
      prev === 'latest' || timeline.some((d) => d.date === prev) ? prev : 'latest'));
  }, [showDates]);
  useEffect(() => {
    // وضع التضاريس بلا صور: يبقى تاريخ المستخدم كما اختاره حتى يعود إلى 2D.
    if (!fieldId || mode !== '2d') return;
    void readImageryDates();
  }, [fieldId, mode, activeIndicator, timelineMonths, tenantId, drawingOwnerScope, readImageryDates]);

  // V8-05 PR2 — الثابت (invariant): اختيار المؤشّر/التاريخ **بلا أثر جانبيّ**. لا معالجة
  // تُطلَق من الاختيار إطلاقاً (لا «latest» ولا تاريخ محدَّد). التصيير يأتي من COG جاهز
  // موجود؛ نكسر كاش البلاطات فقط (setImageryTs) لعرض أحدث طبقة جاهزة. التجهيز صريح دائماً:
  // زرّ «عالِج هذا التاريخ» (process-date) أو أزرار backfill التاريخيّ.
  useEffect(() => {
    if (!fieldId || !activeIndicator || mode !== '2d') return;
    const key = `${tenantId ?? UNAUTH_TENANT_KEY}:${fieldId}:${activeIndicator}:${selectedImageryDate}`;
    if (imageryRefreshKeyRef.current !== key) {
      imageryRefreshKeyRef.current = key;
      unpreparedNoticeDueRef.current = selectedImageryDate !== 'latest';
      setImageryTs(Date.now()); // كسر الكاش/تبديل الطبقة فقط — لا شبكة، لا معالجة.
    }
    // Said once per choice, and by the dates of the layer shown: not before they are read.
    if (unpreparedNoticeDueRef.current && datesShown.read) {
      unpreparedNoticeDueRef.current = false;
      const readyOption = [...availableImageryDates, ...timelineImageryDates].find((d) => d.date === selectedImageryDate);
      if (!readyOption?.has_cog) {
        toastStore.add(
          'info',
          'التاريخ غير مُجهَّز',
          'هذا التاريخ لا يملك صورة جاهزة بعد. اضغط «عالِج هذا التاريخ» لتشغيل معالجة صريحة لهذا المشهد.',
        );
      }
    }
  }, [fieldId, activeIndicator, mode, tenantId, selectedImageryDate, availableImageryDates, timelineImageryDates, datesShown.read]);

  useEffect(() => {
    if (!fieldId) {
      setGeometryHistory([]);
      return;
    }
    let cancelled = false;
    setGeometryHistoryBusy(true);
    kongApi.get(`/api/v1/fields/${fieldId}/geometry/history?limit=8`)
      .then((res) => {
        if (cancelled) return;
        const revisions = Array.isArray(res.data?.revisions) ? res.data.revisions : [];
        setGeometryHistory(revisions.map((r: Record<string, unknown>) => ({
          revision: Number(r.revision),
          changed_at: typeof r.changed_at === 'string' ? r.changed_at : null,
          reason: typeof r.reason === 'string' ? r.reason : null,
          source: typeof r.source === 'string' ? r.source : null,
        })).filter((r: { revision: number }) => Number.isFinite(r.revision)));
      })
      .catch(() => { if (!cancelled) setGeometryHistory([]); })
      .finally(() => { if (!cancelled) setGeometryHistoryBusy(false); });
    return () => { cancelled = true; };
  }, [fieldId, tenantId, drawingOwnerScope]);

  const handleRevertGeometry = useCallback(async (revision: number) => {
    if (!fieldId || geometryRevertBusy) return;
    const ok = window.confirm(`استرجاع حدود الحقل إلى المراجعة #${revision}؟ سيتم إبطال بلاطات المؤشرات القديمة وإعادة المعالجة.`);
    if (!ok) return;
    const owner = getAuthScope();
    const mine = () => getAuthScope() === owner;
    const reverting = JSON.stringify([owner, fieldId]);
    const about = fields.find((f) => f.id === fieldId)?.name ?? fieldId;
    setGeometryReverting((all) => new Set(all).add(reverting));
    try {
      await kongApi.post(`/api/v1/fields/${fieldId}/geometry/revert/${revision}`);
      if (!mine()) return;
      toastStore.add('success', `✅ تم استرجاع الحدود — ${about}`, `المراجعة #${revision}`);
      await refetch();
      if (!mine()) return;
      setImageryTs(Date.now());
      // الحدود استُرجعت: تعذّر قراءة السجلّ بعدها لا يقول إنّ الاسترجاع تعذّر.
      const res = await kongApi.get(`/api/v1/fields/${fieldId}/geometry/history?limit=8`).catch(() => null);
      // سجلّ هذا الحقل لا يُكتَب على حقلٍ انتقل إليه المستخدم: زرّ الاسترجاع يعمل على المعروض.
      if (!res || currentFieldRef.current !== fieldId || !mine()) return;
      setGeometryHistory(Array.isArray(res.data?.revisions) ? res.data.revisions : []);
    } catch (e) {
      if (!mine()) return;
      toastStore.add('error', `تعذّر استرجاع الحدود — ${about}`, asApiError(e).message || 'تحقّق من الصلاحيّة أو سجلّ المراجعات.');
    } finally {
      setGeometryReverting((all) => new Set([...all].filter((other) => other !== reverting)));
    }
  }, [fieldId, fields, geometryRevertBusy, refetch]);


  // الحقل المختار (يُشتقّ من القائمة + الاختيار المشترك) — مُعرَّف قبل المُعالِجات التي
  // تستعمله (تجهيز صور سنتين) لتفادي «used before declaration».
  const selected = fields.find((f) => f.id === fieldId);
  const operationalOverlayState = useMemo<OperationalOverlayState>(() => ({
    weather: showWeather,
    alerts: showAlerts,
    devices: showDevices,
    equipment: showEquipment,
    tasks: showTasks,
  }), [showWeather, showAlerts, showDevices, showEquipment, showTasks]);
  const isOverlayBlocked = useCallback((id: OperationalOverlayId) => isOperationalOverlayBlocked(id, operationalOverlayState), [operationalOverlayState]);
  const overlayBlockedTitle = useCallback((id: OperationalOverlayId) => mapClutterBlockedTitle(isOverlayBlocked(id)), [isOverlayBlocked]);


  useEffect(() => {
    shownFieldRef.current = selected?.id ?? null;
    return () => { shownFieldRef.current = null; };
  }, [selected?.id]);
  const backfillKey = JSON.stringify([drawingOwnerScope, selected?.id]);
  const historicalBackfillBusy = backfillBusy.has(backfillKey);
  const historicalBackfillStatus = backfillStatus[backfillKey] ?? null;

  // ── تضاريس: TileJSON للتظليل/الانحدار (فحص التوفّر + أسطورة الانحدار) ──────────
  // يُطلَب عند التفعيل فقط. available:false ⇒ نخزّن الردّ لعرض user_message الصادق
  // (بلا بلاطة). خطأ الشبكة ⇒ حالة غير متاحة صريحة (لا اختراع تضاريس).
  useEffect(() => {
    if (!showHillshade) return;
    let cancelled = false;
    fetchTerrainTileJson('hillshade', tenantId)
      .then((tj) => { if (!cancelled) setHillshadeTj(tj); })
      .catch(() => { if (!cancelled) setHillshadeTj({ tiles: [], available: false, layer: 'hillshade', user_message: 'تعذّر الوصول إلى خدمة التضاريس (Hillshade).' }); });
    return () => { cancelled = true; };
  }, [showHillshade, tenantId]);

  useEffect(() => {
    if (!showSlope) return;
    let cancelled = false;
    fetchTerrainTileJson('slope', tenantId)
      .then((tj) => { if (!cancelled) setSlopeTj(tj); })
      .catch(() => { if (!cancelled) setSlopeTj({ tiles: [], available: false, layer: 'slope', user_message: 'تعذّر الوصول إلى خدمة التضاريس (Slope).' }); });
    return () => { cancelled = true; };
  }, [showSlope, tenantId]);

  // ── تربة (SoilGrids): TileJSON للخاصّيّة/العمق (فحص التوفّر + أسطورة + إخلاء مسؤوليّة) ──
  // يُطلَب عند التفعيل فقط (وعند تغيّر الخاصّيّة/العمق). available:false ⇒ نخزّن الردّ
  // لعرض user_message الصادق (بلا بلاطة). خطأ الشبكة ⇒ حالة غير متاحة صريحة (لا اختراع تربة).
  useEffect(() => {
    if (!showSoil) return;
    let cancelled = false;
    fetchSoilTileJson(soilProperty, soilDepth, tenantId)
      .then((tj) => { if (!cancelled) setSoilTj(tj); })
      .catch(() => {
        if (!cancelled) setSoilTj({
          available: false,
          property: soilProperty,
          name_ar: SOIL_PROPERTIES.find((p) => p.key === soilProperty)?.label ?? soilProperty,
          unit: '',
          depth: soilDepth,
          legend: [],
          disclaimer: 'بيانات SoilGrids تقديريّة (~250م) للإرشاد بأخذ العيّنات فقط — ليست بديلاً عن تحليل مختبر.',
          user_message: 'تعذّر الوصول إلى خدمة التربة (SoilGrids).',
        });
      });
    return () => { cancelled = true; };
  }, [showSoil, soilProperty, soilDepth, tenantId]);

  // ── كنتور: يُجلب للحقل المختار من bbox حدوده. لا حقل/هندسة ⇒ لا طلب + ملاحظة.
  // computed:false / features:[] ⇒ نعرض user_message الصادق (لا خطوط مخترعة).
  useEffect(() => {
    if (!showContours) { setContoursData(null); setContoursNote(null); return; }
    if (!selected?.id || !selected.geometry) {
      setContoursData(null);
      setContoursNote('اختر حقلاً ذا حدود مرسومة لحساب خطوط الكنتور من نموذج الارتفاع.');
      return;
    }
    const poly = geomToPolygon(selected.geometry); // [lat,lng][]
    if (!poly || poly.length < 3) {
      setContoursData(null);
      setContoursNote('حدود الحقل مطلوبة لحساب خطوط الكنتور — ارسم/استورد الحدود أوّلاً.');
      return;
    }
    let minLat = Infinity, minLon = Infinity, maxLat = -Infinity, maxLon = -Infinity;
    for (const [lat, lng] of poly) {
      if (lat < minLat) minLat = lat; if (lat > maxLat) maxLat = lat;
      if (lng < minLon) minLon = lng; if (lng > maxLon) maxLon = lng;
    }
    const bbox: [number, number, number, number] = [minLon, minLat, maxLon, maxLat];
    let cancelled = false;
    setContoursNote(null);
    fetchFieldContours(selected.id, bbox, 10, selected.geometry)
      .then((fc) => {
        if (cancelled) return;
        setContoursData(fc);
        if (!fc.computed || !Array.isArray(fc.features) || fc.features.length === 0) {
          setContoursNote(fc.user_message || fc.reason || 'لا يوجد نموذج ارتفاع (DEM) لهذا الحقل — لا خطوط كنتور.');
        }
      })
      .catch(() => {
        if (!cancelled) { setContoursData(null); setContoursNote('تعذّر حساب خطوط الكنتور من خدمة التضاريس.'); }
      });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showContours, selected?.id, JSON.stringify(selected?.geometry ?? null), tenantId, drawingOwnerScope]);

  // نقاط أخذ العيّنات المقترَحة (🧪) — تُجلَب فقط حين المبدّل مفعّل + حقل ذو حدود.
  // bbox يُشتقّ من مضلّع الحقل (geomToPolygon)؛ computed:false/فارغ ⇒ لا نقاط + ملاحظة
  // صادقة (لا اختراع نقاط عند غياب مصدر SoilGrids).
  useEffect(() => {
    if (!showSoilSamples) { setSoilSamplePoints([]); setSoilSamplesNote(null); setSoilSamplesBusy(false); return; }
    if (!selected?.id || !selected.geometry) {
      setSoilSamplePoints([]);
      setSoilSamplesNote('اختر حقلاً ذا حدود مرسومة لاقتراح نقاط أخذ العيّنات.');
      return;
    }
    const poly = geomToPolygon(selected.geometry); // [lat,lng][]
    if (!poly || poly.length < 3) {
      setSoilSamplePoints([]);
      setSoilSamplesNote('حدود الحقل مطلوبة لاقتراح نقاط أخذ العيّنات — ارسم/استورد الحدود أوّلاً.');
      return;
    }
    let minLat = Infinity, minLon = Infinity, maxLat = -Infinity, maxLon = -Infinity;
    for (const [lat, lng] of poly) {
      if (lat < minLat) minLat = lat; if (lat > maxLat) maxLat = lat;
      if (lng < minLon) minLon = lng; if (lng > maxLon) maxLon = lng;
    }
    const bbox: [number, number, number, number] = [minLon, minLat, maxLon, maxLat];
    let cancelled = false;
    setSoilSamplesBusy(true);
    setSoilSamplesNote(null);
    fetchSoilSamplingPlan(selected.id, bbox, { depth: soilDepth, samplesPerZone: 2, geometry: selected.geometry })
      .then((plan) => {
        if (cancelled) return;
        const feats = Array.isArray(plan.features) ? plan.features : [];
        if (!plan.computed || feats.length === 0) {
          setSoilSamplePoints([]);
          setSoilSamplesNote(plan.user_message || plan.reason || 'لا مصدر تربة مُهيّأ لهذا الحقل — لا نقاط عيّنات مقترَحة.');
          return;
        }
        const pts = feats
          .filter((f) => f.geometry?.type === 'Point' && Array.isArray(f.geometry.coordinates))
          .map((f) => {
            const [lon, lat] = f.geometry.coordinates as [number, number];
            const props = f.properties || ({} as typeof f.properties);
            return {
              id: props?.point_id || `${lon},${lat}`,
              lat,
              lng: lon,
              label: props?.point_id || 'عيّنة تربة',
              reason: props?.reason_ar,
            };
          });
        setSoilSamplePoints(pts);
        setSoilSamplesNote(pts.length === 0 ? 'لا نقاط عيّنات قابلة للعرض.' : null);
      })
      .catch(() => {
        if (!cancelled) { setSoilSamplePoints([]); setSoilSamplesNote('تعذّر جلب خطّة أخذ العيّنات من خدمة التربة.'); }
      })
      .finally(() => { if (!cancelled) setSoilSamplesBusy(false); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showSoilSamples, selected?.id, soilDepth, JSON.stringify(selected?.geometry ?? null), tenantId, drawingOwnerScope]);

  // روابط قوالب بلاطات التضاريس — تُبنى فقط حين available:true (وإلّا null فتُخفى الطبقة).
  const hillshadeTilesUrl = showHillshade && hillshadeTj?.available ? hillshadeTileUrl(tenantId) : null;
  const slopeTilesUrl = showSlope && slopeTj?.available ? slopeTileUrl(tenantId) : null;
  // رابط قالب بلاطات التربة — يُبنى فقط حين available:true (وإلّا null فتُخفى الطبقة
  // ويُعرَض user_message الصادق). لا اختراع تربة عند غياب المصدر.
  const soilTilesUrl = showSoil && soilTj?.available ? soilTileUrl(soilProperty, soilDepth, tenantId) : null;

  const handleSelectImageryTimelineItem = useCallback((date: string, _item?: FieldImageryDateOption) => {
    const normalized = normalizeDateOnly(date);
    // اختيار thumbnail يبدّل تاريخ المشهد فقط. لا نغيّر المؤشر التحليلي المختار
    // حتى تبقى الخريطة على NDVI/NDMI/... الذي اختاره المستخدم، بينما المصغّرات
    // نفسها تُعرض دائمًا True Color كمعاينة بصرية طبيعية للحقل.
    setSelectedImageryDate(normalized || 'latest');
    setImageryTs(Date.now());
  }, []);

  const handlePrepareTwoYearImagery = useCallback(async (months = 24) => {
    if (!selected?.id) {
      toastStore.add('warning', 'اختر حقلاً أولاً', 'لا يمكن تجهيز الصور التاريخية بدون حقل نشط.');
      return;
    }
    if (!selected.geometry) {
      toastStore.add('warning', 'حدود الحقل مطلوبة', 'الـ backfill يحتاج clip_polygon_geojson مشتقاً من حدود الحقل.');
      return;
    }
    if (historicalBackfillBusy) return;
    const pollFieldId = selected.id;
    const fieldName = selected.name;
    const stillShown = () => shownFieldRef.current === pollFieldId;
    // Another field may be on screen: the run is still followed, quietly, so that coming back finds
    // it as it is. Leaving the page or the account ends it; what is known by then is still told to
    // the person who asked, and to no one else.
    const owner = getAuthScope();
    const mine = () => getAuthScope() === owner;
    const pollToken = backfillPollTokenRef.current;
    const ended = () => backfillPollTokenRef.current !== pollToken || !mine();
    // Kept for its own field and account whatever is on screen: a run that ends meanwhile is not
    // found "running" on return.
    const statusKey = JSON.stringify([owner, pollFieldId]);
    const showStatus = (text: string) => setBackfillStatus((all) => ({ ...all, [statusKey]: text }));
    // اربط نافذة الشريط بالفترة المختارة (3/6/12/24) — لا تُظهِر 24 شهراً دائماً.
    setTimelineMonths(months);
    let finalRefreshImageryTimeline: null | (() => Promise<void>) = null;
    setBackfillBusy((busy) => new Set(busy).add(statusKey));
    showStatus(`جارٍ إنشاء خطة/مهمة backfill لمدة ${months} شهر…`);
    try {
      // الـbackfill يحسب COGs للمؤشّرات + الصورة الخام truecolor (تُحفَظ الآن كـCOG RGBA
      // في raster-service فيقبلها العقد). نُرشِّح للمجموعة المدعومة كي لا يُرجَع 400 لمؤشّر
      // غير مدعوم. NDVI/NDMI يبقيان أساساً مضموناً غير فارغ. تجهيز truecolor يمكّن /tiles
      // المحفوظ للصورة الخام (بدل تصيير CDSE الحيّ لكلّ بلاطة).
      const BACKFILL_SUPPORTED_INDICES = [
        RAW_IMAGERY_INDEX_ID, 'ndvi', 'ndmi', 'savi', 'evi', 'gndvi', 'ndre',
        'reci', 'gci', 'arvi', 'sipi', 'nbr', 'ccci', 'vari', 'gli', 'bsi',
        'msi', 'msavi', 'ndwi', 'salinity',
      ];
      const CORE_BACKFILL_INDICES = [
        RAW_IMAGERY_INDEX_ID, 'ndvi', 'ndre', 'ndmi', 'msavi', 'ndwi', 'salinity',
      ];
      const requestedBackfillIndices = Array.from(
        new Set([
          ...CORE_BACKFILL_INDICES,
          ...(activeIndicator ? [activeIndicator] : []),
        ]),
      );
      const indices = Array.from(
        new Set(
          requestedBackfillIndices
            .filter((i) => BACKFILL_SUPPORTED_INDICES.includes(i))
            .map(processedIndexOf),
        ),
      );
      if (indices.length === 0) indices.push('truecolor', 'ndvi', 'ndre', 'ndmi', 'msavi', 'ndwi', 'ndsi');
      const payload = {
        preset: 'custom' as const,
        months,
        indices,
        // سياسة NDVI الأساسية: اسحب مشاهد Sentinel-2 كل 3-5 أيام عندما تكون
        // نسبة المشهد الصافي >=50% (أي cloud<=50%). العامل ينتقي حتى 8 مشاهد/شهر
        // مع تباعد >=3 أيام قدر الإمكان؛ >=70% صافي تُعد جودة عالية في البيانات.
        max_cloud_pct: 50,
        limit_per_month: 8,
        apply_cloud_mask: true,
        clip_polygon_geojson: selected.geometry,
        dry_run: false,
      };
      const result = await runHistoricalImageryBackfill(pollFieldId, payload);
      if (!mine()) return;
      const scheduled = Number(result?.jobs_scheduled ?? result?.jobs_created ?? result?.selected_scenes ?? 0);
      // v10-F10/v20260706: المسار اللاتزامنيّ يُرجِع run_id. لا نكتفي برسالة "أُدرجت"؛
      // نستطلع حالة التشغيل من بوابة المنصّة ثم نعيد تحميل available-dates/timeline عند
      // اكتمال العامل، حتى يرى المستخدم تواريخ الـbackfill دون refresh يدوي.
      const isAsync = (result as { mode?: string })?.mode === 'async';
      const runId = Number((result as { run_id?: number })?.run_id ?? 0);
      const refreshImageryTimeline = async () => {
        // The layer on screen now, not the one shown when the run was asked for.
        const still = () => !ended() && stillShown();
        if (!still()) return;
        await readImageryDates();
        if (!still()) return;
        setImageryTs(Date.now());
      };
      finalRefreshImageryTimeline = refreshImageryTimeline;
      const status = isAsync
        ? `تمّ إدراج تشغيلة backfill لمدة ${months} شهر في الطابور (run_id=${runId || '?'}); جارٍ متابعة التقدّم حتى تكتمل وتُزامَن التواريخ تلقائياً.`
        : scheduled > 0
          ? `تم تجهيز مهمة ${months} شهر: ${scheduled} عنصر/مشهد مجدول.`
          : `تم إرسال طلب تجهيز ${months} شهر؛ تحقق من حالة raster-service والتواريخ المتاحة بعد المعالجة.`;
      showStatus(status);
      toastStore.add(isAsync ? 'info' : 'success', `${isAsync ? `أُدرِجت تشغيلة ${months} شهر في الطابور` : `بدأ تجهيز ${months} شهر تاريخية`} — ${fieldName}`, status);

      if (isAsync && runId > 0) {
        const sleep = (ms: number) => new Promise(resolve => window.setTimeout(resolve, ms));
        let lastStatus = 'planned';
        let transientErrors = 0;
        let followed = false;
        for (let attempt = 0; attempt < 80; attempt += 1) {
          await sleep(attempt < 6 ? 2500 : 5000);
          if (ended()) return;
          let run;
          try {
            run = await fetchHistoricalImageryBackfillStatus(pollFieldId, runId);
            if (!mine()) return;
            transientErrors = 0;
          } catch (pollError) {
            transientErrors += 1;
            if (transientErrors <= 5) {
              showStatus(`backfill #${runId}: تعذّر استطلاع الحالة مؤقتاً (${transientErrors}/5)؛ سنعيد المحاولة…`);
              continue;
            }
            throw pollError;
          }
          lastStatus = String(run.status || lastStatus);
          const persisted = Number(run.items_persisted ?? 0);
          const failed = Number(run.items_failed ?? 0);
          const skipped = Number(run.items_skipped ?? 0);
          showStatus(`backfill #${runId}: ${lastStatus} — حُفظ ${persisted}، فشل ${failed}، تخطّي ${skipped}`);
          // أعِد تحميل التواريخ تدريجياً أثناء المعالجة أيضاً، لأن بعض العناصر تُحفَظ قبل نهاية التشغيل.
          if (attempt % 2 === 1 || isTerminalBackfillStatus(lastStatus)) {
            await refreshImageryTimeline();
            if (!mine()) return;
          }
          if (isTerminalBackfillStatus(lastStatus)) {
            if (lastStatus === 'failed') {
              const detail = run.error ? ` — ${run.error}` : '';
              toastStore.add('error', `فشل backfill #${runId} — ${fieldName}`, `انتهت التشغيلة بالحالة failed${detail}`);
            } else {
              toastStore.add(lastStatus === 'completed_with_errors' ? 'warning' : 'success', `اكتمل backfill #${runId} — ${fieldName}`, `تمت مزامنة Timeline والبلاطات للحقل.`);
            }
            followed = true;
            break;
          }
        }
        if (!followed) {
          // Its last "running" would otherwise stand as if someone still asked.
          const left = `آخر حالة معروفة: ${lastStatus}. توقّفت المتابعة وقد تكتمل التشغيلة لاحقاً؛ أعد فتح الصفحة لرؤية تواريخها.`;
          showStatus(`backfill #${runId}: ${left}`);
          toastStore.add('info', `توقّفت متابعة backfill #${runId} — ${fieldName}`, left);
        }
      } else {
        // المسار المتزامن/القديم: إعادة تحميل فورية كافية.
        await refreshImageryTimeline();
      }
    } catch (e) {
      if (!mine()) return;
      const detail = asApiError(e).message || 'تعذّر تشغيل backfill التاريخي. تحقق من token raster-service أو حدود الحقل.';
      showStatus(detail);
      toastStore.add('error', `فشل تجهيز ${months} شهر تاريخية — ${fieldName}`, detail);
    } finally {
      if (!ended() && stillShown() && finalRefreshImageryTimeline) {
        try { await finalRefreshImageryTimeline(); } catch { /* best-effort final sync */ }
      }
      // Nobody follows an ended run: its last words would stay "running" for ever.
      if (ended()) setBackfillStatus(({ [statusKey]: _, ...others }) => others);
      setBackfillBusy((busy) => new Set([...busy].filter((other) => other !== statusKey)));
    }
  }, [activeIndicator, historicalBackfillBusy, readImageryDates, selected]);

  const handleExportProject = useCallback(() => {
    const project = buildProject({
      mode, basemapId, activeIndicator, opacity, compare, leftLayer, rightLayer,
      drawTools, pinMode, showWeather, showAlerts, showDevices, pinCategory,
      selectedFieldId: fieldId, mapView,
    });
    downloadProject(project, `sahool-project-${new Date().toISOString().slice(0, 10)}.json`);
    toastStore.add('success', '✅ حُفِظ المشروع', 'نُزِّلت مساحة العمل كملفّ');
  }, [mode, basemapId, activeIndicator, opacity, compare, leftLayer, rightLayer,
      drawTools, pinMode, showWeather, showAlerts, showDevices, pinCategory, fieldId, mapView]);

  const handleImportProject = useCallback(async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.currentTarget.files?.[0];
    e.currentTarget.value = ''; // اسمح بإعادة استيراد نفس الملفّ
    if (!file) return;
    try {
      const w = await parseProjectFile(file);
      setMode(w.mode);
      setBasemapId(w.basemapId);
      setActiveIndicator(w.activeIndicator);
      setOpacity(w.opacity);
      setCompare(w.compare);
      setLeftLayer(w.leftLayer);
      setRightLayer(w.rightLayer);
      setDrawTools(w.drawTools);
      setPinMode(w.pinMode);
      setPivotDesigner(false);
      setZoneDesigner(false);
      setShowWeather(w.showWeather);
      setShowAlerts(w.showAlerts);
      setShowDevices(w.showDevices);
      if (w.pinCategory) setPinCategory(pinCategoryLabel(w.pinCategory));
      if (w.selectedFieldId) setFieldId(w.selectedFieldId);
      // v2: استعادة عرض الخريطة المستورد. تحديث mapView + بصمة الاستعادة يُعيد
      // تركيب الخريطة (مفتاح remount) فتبدأ من العرض الجديد — كأوّل تحميل تماماً.
      setMapView(w.mapView);
      if (w.mapView) setRestoreKey((k) => k + 1);
      toastStore.add('success', '✅ استُورِد المشروع', 'استُعيدت مساحة العمل');
    } catch (err) {
      toastStore.add('error', '⚠️ فشل استيراد المشروع',
        err instanceof Error ? err.message : 'ملفّ غير صالح');
    }
  }, [setFieldId]);

  // حفظ تلقائيّ لإعدادات مساحة العمل عند أيّ تغيير ⇒ تُستعاد عند الفتح التالي (بلا حفظ يدويّ).
  useEffect(() => {
    saveWorkspace({
      mode, basemapId, activeIndicator, opacity, compare, leftLayer, rightLayer,
      drawTools, pinMode, showWeather, showAlerts, showDevices, pinCategory, mapView,
    });
  }, [mode, basemapId, activeIndicator, opacity, compare, leftLayer, rightLayer,
      drawTools, pinMode, showWeather, showAlerts, showDevices, pinCategory, mapView]);

  const indicatorActive = mode === '2d' && !compare ? activeIndicator : null;

  // إصلاح «الطبقة الورديّة»: حين يكون للتاريخ المختار COG محفوظ للمؤشّر النشط نقرأ الطبقة
  // المحفوظة من raster_assets عبر /tiles بدل تصيير CDSE الحيّ /cdse-tiles. القاعدة (إدراج
  // صريح في indices، salinity⇐NDSI، 'latest'⇐أيّ تاريخ محفوظ) في persistedCog.ts — نفس
  // الدالّة تُشتقّ بها لوحتا المقارنة لكلّ (مؤشّر، تاريخ) فلا يتبدّل المصدر بين العرضين.
  const selectedDateHasCog = dateHasPersistedCog(indicatorActive, selectedImageryDate, availableImageryDates);

  // المشهد المختار (لعرض تاريخ الالتقاط الحقيقيّ). عند 'latest' نعرض أحدث مشهد جاهز.
  // A day nobody has processed is only in the strip, with the days of the provider.
  const chosenDay = (d: FieldImageryDateOption) => d.date === selectedImageryDate;
  const selectedScene =
    selectedImageryDate !== 'latest'
      ? availableImageryDates.find(chosenDay) ?? timelineImageryDates.find(chosenDay) ?? null
      : (dateSelectorDates.find((d) => d.has_cog) ?? dateSelectorDates[0] ?? null);
  // تاريخ الالتقاط بصدق: وقت المشهد الحقيقيّ (STAC) إن توفّر، وإلّا التاريخ وحده (بلا
  // اختلاق ساعة). لا يظهر شيء إن لم نعرف مشهداً. T5: سياسة البطاقات نفسها (captureTime) —
  // `HH:MM UTC` موسومة لطابع UTC صريح فقط؛ كان `Intl.DateTimeFormat` بلا `timeZone` يعرضه
  // بتوقيت المتصفّح بلا منطقة ظاهرة فوق بطاقات بـUTC.
  const acquisitionLabel = (() => {
    if (!selectedScene) return null;
    if (selectedScene.acquisition_datetime) {
      return captureLabel(selectedScene.acquisition_datetime, selectedScene.date);
    }
    return selectedScene.date;
  })();

  // قائمة الحقول المُرشَّحة بالبحث (اسم/محصول) — لوحة الحقول الباحثة.
  const visibleFields = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return fields;
    return fields.filter((f) =>
      f.name.toLowerCase().includes(q) || (f.crop ?? '').toLowerCase().includes(q));
  }, [fields, search]);


  // v54: تحقق Runtime من أن العرض الافتراضي TrueColor ليس مجرد حالة UI؛ بل
  // يطلب /tilejson (COG Element84) من raster-service لنفس الحقل/التاريخ/المؤشر. عند عدم
  // الجاهزية نعرض رسالة صادقة بدلاً من ترك خريطة الأساس تبدو كصورة حقل محلّلة.
  useEffect(() => {
    if (!fieldId || indicatorActive !== RAW_IMAGERY_INDEX_ID) {
      setTrueColorRuntime({ state: 'idle', message: 'التحقق خاص بصورة TrueColor الخام عند اختيار حقل.' });
      return;
    }
    let cancelled = false;
    // فحص الجاهزية عبر /tilejson (COG من Element84) — لا CDSE. حقل بلا حدود مرسومة
    // لا يُنتِج COG في backfill ⇒ tilejson سيُعيد available=false تلقائيّاً.
    // نُظهر رسالة مبكّرة واضحة إن كانت الهندسة غائبة بدل انتظار الاستجابة.
    const clipParams = cdseClipParams(selected?.geometry as { type?: string; coordinates?: unknown } | null);
    if (!clipParams.poly) {
      setTrueColorRuntime({
        state: 'unavailable',
        message: 'لا توجد حدود مرسومة لهذا الحقل. المؤشّرات على مستوى البكسل تُقصّ على حدود الحقل — ارسم أو استورد الحدود أوّلاً (إضافة/تعديل الحقل) ثمّ ستظهر الطبقة.',
        endpoint: 'tilejson',
      });
      return;
    }
    setTrueColorRuntime({ state: 'checking', message: 'جارٍ التحقق من جاهزية TrueColor عبر Element84/raster-service…', endpoint: 'tilejson' });
    const params = {
      index: RAW_IMAGERY_INDEX_ID,
      ...(selectedImageryDate && selectedImageryDate !== 'latest' ? { date: selectedImageryDate } : {}),
      ...(tenantId ? { tid: tenantId } : {}),
    };
    rasterApi
      .get(`/v1/fields/${fieldId}/tilejson`, { params })
      .then((r) => {
        if (cancelled) return;
        const data = r.data as { available?: boolean; user_message?: string; note?: string; reason?: string; resolved_date?: string | null };
        if (data?.available === false) {
          setTrueColorRuntime({
            state: 'unavailable',
            message: data.user_message || data.note || data.reason || TRUECOLOR_UNAVAILABLE_MESSAGE,
            endpoint: 'tilejson',
          });
          return;
        }
        const resolved = data?.resolved_date ? ` · التاريخ: ${data.resolved_date}` : '';
        setTrueColorRuntime({ state: 'ready', message: `TrueColor جاهز كصور Sentinel-2 خام من Element84 (COG محلّيّ داخل حدود الحقل)${resolved}.`, endpoint: 'tilejson' });
      })
      .catch(() => {
        if (!cancelled) setTrueColorRuntime({ state: 'error', message: TRUECOLOR_UNAVAILABLE_MESSAGE, endpoint: 'tilejson' });
      });
    return () => { cancelled = true; };
    // أعِد الفحص عند تغيّر هندسة الحقل (بصمة مستقرّة — المرجع كائن غير مستقرّ).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fieldId, indicatorActive, selectedImageryDate, tenantId,
      JSON.stringify(cdseClipParams(selected?.geometry as { type?: string; coordinates?: unknown } | null))]);

  const fieldSummary = useMemo(() => {
    const totalArea = fields.reduce((sum, f) => sum + (Number(f.area) || 0), 0);
    const crops = new Set(fields.map((f) => (f.crop || '').trim()).filter((c) => c && c !== '—'));
    const withGeometry = fields.filter((f) => Boolean(fieldRepresentativePoint(f))).length;
    return { totalArea, cropCount: crops.size, withGeometry };
  }, [fields]);

  const mapDataStatus = useMemo(() => {
    if (!fieldId) return { tone: 'warn' as const, label: 'اختر حقلاً', hint: 'لن تُحمّل المؤشرات قبل تحديد حقل.' };
    if (!indicatorActive) return { tone: 'info' as const, label: 'لا طبقة نشطة', hint: 'افتح صورة الحقل الخام أو اختر مؤشراً تفسيرياً.' };
    if (indicatorActive === RAW_IMAGERY_INDEX_ID) return { tone: trueColorRuntime.state === 'ready' ? 'ok' as const : trueColorRuntime.state === 'checking' ? 'info' as const : 'warn' as const, label: 'صورة الحقل الخام TrueColor', hint: trueColorRuntime.message };
    // المؤشّرات البكسليّة (NDVI…) تُقصّ على حدود الحقل. بلا هندسة مرسومة لا طبقة —
    // نُعلن السبب الصادق بدل الادّعاء أنّها «ستُحمَّل داخل حدود الحقل».
    if (!cdseClipParams(selected?.geometry as { type?: string; coordinates?: unknown } | null).poly) {
      return { tone: 'warn' as const, label: 'حدود الحقل مفقودة', hint: 'لا توجد حدود مرسومة لهذا الحقل — المؤشّرات على مستوى البكسل تُقصّ على الحدود. ارسم أو استورد الحدود أوّلاً.' };
    }
    return { tone: 'ok' as const, label: 'مؤشر نشط', hint: `سيتم تحميل ${LAYER_LEGEND[indicatorActive]?.short ?? indicatorActive} داخل حدود الحقل.` };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fieldId, indicatorActive, trueColorRuntime, JSON.stringify(cdseClipParams(selected?.geometry as { type?: string; coordinates?: unknown } | null))]);

  // ── بيانات طبقات التراكب (حيّة، أمانة صارمة) ──────────────────
  // تنبيهات/أجهزة استعلامات React Query رخيصة مُخزَّنة — نُشغّلها دوماً (لا نُهدر
  // طلبات؛ مفعّل دائماً ويُعاد الاستخدام من الكاش). نُظهرها فقط حين التبديل مفعّل.
  const alertsQ = useAlerts({ status: 'active' });
  const devicesQ = useDevices(true);
  const devices = devicesQ.data;
  const equipmentQ = useEquipment();
  const tasksQ = useTasks();
  const taskRows = tasksQ.isSuccess && !tasksQ.isPlaceholderData ? tasksQ.data?.tasks : undefined;
  const operations = useMemo(() => buildOperationsSnapshot({
    fieldId: selected?.id ?? null,
    tasks: tasksQ.data?.truncated ? undefined : taskRows,
    alerts: alertsQ.isSuccess && !alertsQ.isPlaceholderData ? alertsQ.data : undefined,
    equipment: equipmentQ.isSuccess && !equipmentQ.isPlaceholderData ? equipmentQ.data : undefined,
  }), [selected?.id, taskRows, tasksQ.data?.truncated, alertsQ.isSuccess, alertsQ.isPlaceholderData,
    alertsQ.data, equipmentQ.isSuccess, equipmentQ.isPlaceholderData, equipmentQ.data]);
  const openFieldTasks = selected && canAccess(user?.role, 'field-workspace')
    ? () => navigate('/fields/' + encodeURIComponent(selected.id) + '/workspace?tab=operations')
    : undefined;

  // فهرس النقطة الممثِّلة لكلّ حقل (lat/lng) — حقول بلا هندسة/نقطة غير قابلة للعرض.
  const fieldPointById = useMemo(() => {
    const m = new Map<string, [number, number]>();
    for (const f of fields) {
      const pt = fieldRepresentativePoint(f);
      if (pt) m.set(f.id, pt);
    }
    return m;
  }, [fields]);
  const fieldNameById = useMemo(() => {
    const m = new Map<string, string>();
    for (const f of fields) m.set(f.id, f.name);
    return m;
  }, [fields]);

  // علامات التنبيهات: تُوضَع عند النقطة الممثِّلة لحقل التنبيه فقط. تنبيه بلا
  // field_id أو بحقلٍ بلا هندسة/نقطة = غير قابل للعرض ⇒ يُحتسَب، لا تُختلَق نقطة.
  const { alertMarkers, alertsUnplaceable } = useMemo(() => {
    const list = alertsQ.data ?? [];
    const markers: AlertMarker[] = [];
    let unplaceable = 0;
    for (const a of list) {
      const pt = a.field_id ? fieldPointById.get(a.field_id) : undefined;
      if (!pt) { unplaceable += 1; continue; }
      markers.push({
        id: a.alert_id,
        lat: pt[0], lng: pt[1],
        severity: String(a.severity ?? 'info'),
        title: a.title_ar ?? a.alert_type ?? 'تنبيه',
        fieldName: a.field_id ? (fieldNameById.get(a.field_id) ?? '') : '',
      });
    }
    return { alertMarkers: markers, alertsUnplaceable: unplaceable };
  }, [alertsQ.data, fieldPointById, fieldNameById]);

  // علامات الأجهزة: عند موقع التركيب المسجَّل إن قبله الخادم، وإلّا عند النقطة الممثِّلة
  // لحقل الجهاز. جهاز بلا أيٍّ منهما غير قابل للعرض ⇒ يُحتسَب، لا تُختلَق إحداثيّة.
  const { deviceMarkers, devicesUnplaceable } = useMemo(() => {
    const list = devices ?? [];
    const markers: DeviceMarker[] = [];
    let unplaceable = 0;
    for (const d of list) {
      const at = d.installation;
      const pt = at ? [at.lat, at.lon] : d.field_id ? fieldPointById.get(d.field_id) : undefined;
      if (!pt) { unplaceable += 1; continue; }
      markers.push({
        id: d.device_id,
        installed: !!at,
        refused: !!d.installation_refused,
        lat: pt[0], lng: pt[1],
        name: d.name,
        dtype: d.type,
        online: !!d.online,
      });
    }
    return { deviceMarkers: markers, devicesUnplaceable: unplaceable };
  }, [devices, fieldPointById]);


  // طبقات تشغيلية على نفس الخريطة: المعدّات/المهام/المحوري. لا تُختلق إحداثيات؛
  // العنصر لا يظهر إلا إذا ارتبط بحقل له هندسة/نقطة. هذا يطابق نمط John Deere/FieldView:
  // الخريطة هي مركز التشغيل، لكن السجلات التفصيلية تبقى في اللوحات الجانبية.
  const { equipmentMarkers, equipmentUnplaceable } = useMemo(() => {
    const list = equipmentQ.data ?? [];
    const markers: OperationalMarker[] = [];
    let unplaceable = 0;
    for (const e of list) {
      const row = e as typeof e & { field_id?: string | null; field_name?: string | null };
      const pt = row.field_id ? fieldPointById.get(row.field_id) : undefined;
      if (!pt) { unplaceable += 1; continue; }
      markers.push({
        id: row.equipment_id,
        lat: pt[0], lng: pt[1],
        kind: 'equipment',
        title: row.name,
        subtitle: `${row.type}${row.field_name ? ` · ${row.field_name}` : ''}`,
        status: row.status,
      });
    }
    return { equipmentMarkers: markers, equipmentUnplaceable: unplaceable };
  }, [equipmentQ.data, fieldPointById]);

  const { taskMarkers, tasksUnplaceable } = useMemo(() => {
    const list = taskRows ?? [];
    const markers: OperationalMarker[] = [];
    let unplaceable = 0;
    for (const t of list) {
      const pt = t.field_id ? fieldPointById.get(t.field_id) : undefined;
      if (!pt) { unplaceable += 1; continue; }
      markers.push({
        id: t.task_id,
        lat: pt[0], lng: pt[1],
        kind: 'task',
        title: t.task_type,
        subtitle: `${fieldNameById.get(t.field_id) ?? t.field_name ?? 'حقل'} · ${t.status}`,
        status: t.status,
      });
    }
    return { taskMarkers: markers, tasksUnplaceable: unplaceable };
  }, [taskRows, fieldPointById, fieldNameById]);

  const pivotMarkers = useMemo<OperationalMarker[]>(() => {
    if (!selected || !showPivots) return [];
    const detail = detailQ.data as { irrigation_type?: string | null; pivot?: unknown } | undefined;
    const hasPivot = String(detail?.irrigation_type ?? '').toLowerCase().includes('pivot') || detail?.pivot != null;
    const pt = fieldPointById.get(selected.id);
    if (!hasPivot || !pt) return [];
    return [{
      id: `pivot-${selected.id}`,
      lat: pt[0], lng: pt[1],
      kind: 'pivot',
      title: `محوري ${selected.name}`,
      subtitle: 'طبقة محوري مرتبطة بالحقل المختار',
      status: 'active',
    }];
  }, [selected, showPivots, detailQ.data, fieldPointById]);

  const operationalMarkers = useMemo<OperationalMarker[]>(() => [
    ...(showEquipment ? equipmentMarkers : []),
    ...(showTasks ? taskMarkers : []),
    ...pivotMarkers,
  ], [showEquipment, showTasks, equipmentMarkers, taskMarkers, pivotMarkers]);

  // الطقس: نقطة واحدة فقط للحقل المختار (تجنّب N طلبات لكلّ الحقول). نحسب lat/lon
  // من النقطة الممثِّلة للمختار؛ الافتراضات الآمنة تُمرَّر حين لا حقل/نقطة، لكنّنا
  // لا نَعرض الشارة إلّا حين يوجد حقل مختار له نقطة (selectedPoint).
  const selectedPoint = useMemo<[number, number] | null>(
    () => (selected ? fieldRepresentativePoint(selected) : null),
    [selected],
  );
  const weatherQ = useWeatherForecast(selectedPoint?.[0] ?? 15.05, selectedPoint?.[1] ?? 45.55);

  // ── عرض الفلاح (P1): 4 مؤشّرات من إشارات حيّة حقيقيّة (NDVI · رطوبة تربة · نيتروجين · طقس).
  // استخراج دفاعيّ — عند غياب أيّ إشارة تُمرَّر null فتُعرَض 'غير متاح' بلا اختلاق. ──
  const ndviQ = useCurrentNDVI(fieldId ?? '');
  const soilMoistureQ = useFieldSoilMoisture(fieldId ?? null);
  const nRecQ = useSoilNRecommendation(fieldId ?? '');
  const farmerMetricsInput = useMemo(() => {
    // AG-02: الردّ ndvi:{current}؛ القراءة القديمة (ndvi عدديّ) كانت تُرجع null دائماً.
    const ndviObservation = ndviSignalFromCurrentResponse(ndviQ.data);
    const ndvi = ndviObservation.value;
    const soilMoisturePct = soilMoistureQ.data?.reading?.soil_moisture_pct ?? null;
    const nd2 = nRecQ.data as { status?: string; nitrogen_status?: string; recommended_n_kg_ha?: number } | undefined;
    const nStatusRaw = nd2?.status ?? nd2?.nitrogen_status;
    let nitrogenStatus: 'adequate' | 'deficit' | 'excess' | null = null;
    if (nStatusRaw === 'adequate' || nStatusRaw === 'deficit' || nStatusRaw === 'excess') nitrogenStatus = nStatusRaw;
    else if (typeof nd2?.recommended_n_kg_ha === 'number') nitrogenStatus = nd2.recommended_n_kg_ha > 0 ? 'deficit' : 'adequate';
    // AG-01: اليوم المُطبَّع يحمل tmax/rain/wind_max_ms — لا temp_max_c/rain_mm.
    const wd = weatherQ.data as { daily?: ForecastDayLike[] } | undefined;
    const weather = farmerWeatherFromDay(wd?.daily?.[0]);
    return { ndvi, ndviObservation, soilMoisturePct, nitrogenStatus, weather };
  }, [ndviQ.data, soilMoistureQ.data, nRecQ.data, weatherQ.data]);

  // ── Field Water Brain: قرار ريّ من الرطوبة + مجموع مطر الأيّام القادمة + الحرارة. ──
  const waterBrainInput = useMemo(() => {
    // AG-01: يومٌ بلا قياس مطر ⇒ null لا 0 (الصفر المختلَق كان يُسقط قرار «أجّل»).
    const wd = weatherQ.data as { daily?: ForecastDayLike[] } | undefined;
    const forecastRainMm = forecastRainSum(wd?.daily, 3);
    return {
      soilMoisturePct: farmerMetricsInput.soilMoisturePct,
      forecastRainMm,
      tempMaxC: farmerMetricsInput.weather?.tempMaxC ?? null,
    };
  }, [weatherQ.data, farmerMetricsInput]);

  // ── Zone & VRA readiness (P2): مسار Field → Zone → Action من إشارات حقيقيّة
  // (مشاهد جاهزة للعنقدة + عدد الوصفات المحفوظة). يوجّه لمصمّم المناطق القائم. ──
  // وضع الخبير فقط: لا نجلب بيانات البطاقات المتقدّمة في وضع الفلاح (توفير طلبات).
  const expertMode = fieldMode === 'expert';
  const prescriptionsQ = useFieldPrescriptions(fieldId ?? '', expertMode && !!fieldId);
  const imageryReadyCount = availableImageryDates.filter((d) => d.has_cog).length;
  // استكشاف الحقل: تصنيف المشاكل الشائعة لمحصول الحقل النشط (Taranis).
  const scoutingQ = useCropScoutingIssues(expertMode ? (selected?.crop || undefined) : undefined);
  // مركز الموسم: مراحل نموّ الموسم النشط + إجراء الطور (Cropin) — نقاط منصّة حيّة.
  const phenologyQ = useFieldPhenology(expertMode ? (fieldId ?? null) : null);
  const stageActionsQ = useFieldStageActions(expertMode ? (fieldId ?? null) : null);
  // سجلّ التتبّع: مواسم الحقل + العمليّات المكتملة (Farmonaut) — تقرير قابل للمشاركة.
  // A zone or pivot drawn in either mode is stored under the field's season.
  const seasonsField = expertMode || zoneDesigner || pivotDesigner || fieldPivotDrafts.length > 0 ? (fieldId ?? undefined) : undefined;
  const seasonsQ = useSeasons(seasonsField);
  // A pending save can outlive the designer, its field or the session. Keep the owner's
  // offline draft, but never refetch a disabled query or another field's seasons.
  const seasonsFieldRef = useRef(seasonsField);
  seasonsFieldRef.current = seasonsField;
  // Strictly the active season: the crop twin reads only this, never a planned/closed one.
  const strictlyActiveSeason = useMemo(
    () => (seasonsQ.data ?? []).find((s) => s.status === 'active') ?? null,
    [seasonsQ.data],
  );
  // The farm book, profitability and season cards keep their fallback to the newest season, so a
  // field with only a planned season can still log budget and ledger entries before sowing.
  const activeSeason = useMemo(
    () => strictlyActiveSeason ?? seasonsQ.data?.[0] ?? null,
    [strictlyActiveSeason, seasonsQ.data],
  );
  // ربحيّة الموسم: تعكس التكاليف/الإيرادات الفعليّة المُخزَّنة (farm-ledger v100–v102) في FieldView.
  // مبوَّبة بوضع الخبير + وجود موسم؛ الخطّافات تلتقط 404 (الميزة مُطفأة) كحالة صادقة لا خطأ.
  const activeSeasonId = activeSeason?.season_id ?? null;
  // Use only completed ledger days of the selected season, never the field's lifetime total.
  const waterPeriod = seasonsQ.isError || seasonsQ.isPlaceholderData ? null : seasonWaterPeriod(
    fieldId, activeSeason, seasonsQ.data ?? [], new Date().toISOString().slice(0, 10),
  );
  const waterEfficiencyQ = useFieldWaterEfficiency(expertMode ? (fieldId ?? null) : null, waterPeriod);
  const seasonWaterMm = waterEfficiencyQ.isError || waterEfficiencyQ.isPlaceholderData ? null
    : seasonIrrigationMm(fieldId, waterPeriod, waterEfficiencyQ.data);
  // Persisted MPC recommendations require a confirmed active season, not the farm-book fallback.
  const lifecycleMpcSeasonId = selectLifecycleMpcSeason(fieldId, seasonsQ.data, seasonsQ.isError || seasonsQ.isPlaceholderData);
  // Drawings and the sowing card take the same season: the field's own answer names none.
  const selectedActiveSeasonId = lifecycleMpcSeasonId;
  // Only a hint on the delete button: the server refuses a field with an active season by itself.
  const selectedHasActiveSeason = strictlyActiveSeason?.field_id === fieldId;
  const { refetch: rereadSeasons } = seasonsQ;
  const seasonLink = selectedActiveSeasonId ? 'known' : seasonsQ.isError || strictlyActiveSeason ? 'unsure'
    : seasonsQ.data ? 'none' : 'asking';
  // business-2: موسم بعملتين يُعيد 409 بأسمائهما؛ يختار الخبير عملة العرض (لا جمع عبر العملات).
  const [ledgerCurrency, setLedgerCurrency] = useState<{ season: string | null; currency: string | null; currencies: string[] | null }>({ season: null, currency: null, currencies: null });
  const pickedForSeason = ledgerCurrency.season === activeSeasonId;
  const reportCurrency = pickedForSeason ? ledgerCurrency.currency : null;
  const ledgerSummaryQ = useFarmLedgerSummary(fieldId ?? null, activeSeasonId, expertMode && !!activeSeasonId, reportCurrency);
  const profitabilityQ = useSeasonProfitability(activeSeasonId, expertMode && !!activeSeasonId, reportCurrency);
  const varianceQ = useSeasonVariance(activeSeasonId, expertMode && !!activeSeasonId, reportCurrency);
  const economicStateQ = useSeasonEconomicState(
    activeSeasonId,
    typeof selected?.area === 'number' ? selected.area : null,
    expertMode && !!activeSeasonId,
    reportCurrency,
  );
  // بعد الاختيار لا يعود 409، فتبقى قائمة العملات المحفوظة للتبديل بينها.
  const profitabilityData = financialQueryData(profitabilityQ);
  const ledgerSummaryData = financialQueryData(ledgerSummaryQ);
  const varianceData = financialQueryData(varianceQ);
  const economicStateData = financialQueryData(economicStateQ);
  const financialReadFailed = [profitabilityQ, ledgerSummaryQ, varianceQ, economicStateQ].some(q => q.isError);
  const seasonCurrencies = profitabilityData?.mixed_currency ?? varianceData?.mixed_currency
    ?? economicStateData?.mixed_currency ?? (pickedForSeason ? ledgerCurrency.currencies : null);
  // Activities are owner-recorded evidence; completed tasks may still only have a recommendation date.
  const activitiesQ = useActivities(expertMode ? (fieldId ?? undefined) : undefined);
  const completedOps = seasonCompletedOperations(
    fieldId,
    seasonsQ.isError || seasonsQ.isPlaceholderData ? null : activeSeason,
    activitiesQ.isError || activitiesQ.isPlaceholderData ? null : activitiesQ.data,
    new Date().toISOString().slice(0, 10),
  );
  // توفّر الأدلّة الحقيقيّ لطبقة الأهداف — يُحسَب من الاستعلامات الحيّة فقط (لا افتراض تفاؤليّ):
  // كلّ مصدر = true حين تكون بياناته حاضرة فعلاً، وإلّا يُترَك false فتمنع اللوحةُ الإجراءَ بصدق.
  const objectiveAvailability = useMemo<EvidenceAvailability>(() => ({
    imagery: imageryReadyCount > 0,
    weather: !!weatherQ.data?.current,
    moisture: soilMoistureQ.data?.reading != null,
    alerts: Array.isArray(alertsQ.data),
    tasks: operations.openTasks !== undefined,
    // لا نعتبر crop/area وحدها «سجلّات»؛ الربحيّة تحتاج أثراً تشغيليّاً فعليّاً (عمليّات
    // مسجّلة للموسم أو قياس كفاءة ماء) — يمنع فتح هدف الربحيّة بدليل وهميّ.
    records: completedOps.length > 0 || seasonWaterMm !== null,
    // جاهزيّة مسار المناطق: مناطق محفوظة فعلاً أو صور جاهزة لبناء مناطق جديدة.
    zones: zonePersisted.length > 0 || imageryReadyCount > 0,
    season: !!phenologyQ.data?.available || (seasonsQ.data?.length ?? 0) > 0,
    planning: !!selected?.crop,
    // GDD يحتاج محصولاً + طقساً/موسماً حتّى لا يظهر هدف المرحلة الحراريّة بلا سياق.
    gdd: !!selected?.crop && !!weatherQ.data?.current && (!!phenologyQ.data?.available || (seasonsQ.data?.length ?? 0) > 0),
  }), [imageryReadyCount, weatherQ.data, soilMoistureQ.data, alertsQ.data, operations.openTasks, completedOps.length, seasonWaterMm, zonePersisted.length, phenologyQ.data, seasonsQ.data, selected?.crop]);
  const weatherMarker = useMemo<WeatherMarker | null>(() => {
    if (!selectedPoint) return null;
    const cur = weatherQ.data?.current;
    return {
      fieldId: selected?.id ?? null,
      lat: selectedPoint[0], lng: selectedPoint[1],
      tempC: cur?.tmean ?? null,
      humidityPct: cur?.humidity_pct ?? null,
      conditionAr: cur?.weather_ar ?? null,
      windSpeedKmh: cur?.wind_speed_kmh ?? null,
      windDirectionDeg: cur?.wind_direction_deg ?? null,
    };
  }, [selected, selectedPoint, weatherQ.data]);

  // ── دبابيس الاستكشاف (دائمة، v94 — تُحفَظ على الخادم) ──────────────
  // الإضافة: دبّوس تفاؤليّ محلّيّ فوريّ + POST /api/v1/fields/{id}/pins (idempotent عبر
  // pin_id)؛ نجاح الطلب يُبطِل مخبّأ useScoutingPins ⇒ إعادة جلب فتظهر مُخزَّنة، والفشل
  // ⇒ تراجُع فوريّ عن التفاؤليّ. لا حقل مختار ⇒ عرض تفاؤليّ فقط (لا وجهة حفظ).
  const handleAddPin = useCallback((lat: number, lng: number) => {
    if (!pinAllowed) return;
    if (!fieldId) {
      toastStore.add('info', 'دبوس مؤقت', 'اختر الحقل قبل إضافة دبوس تريد حفظه.');
      return;
    }
    const pinId = `pin_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    setOptimisticPins((prev) => [...prev, { id: pinId, lat, lng, note: '', category: pinCategory }]);
    void createScoutPin.mutateAsync(
      { pin_id: pinId, field_id: fieldId, lat, lng, issue_category: PIN_CATEGORY_CODES[pinCategory], note_ar: null },
    ).catch(() => {
      setOptimisticPins((prev) => prev.filter((p) => p.id !== pinId));
      toastStore.add('error', 'تعذّر حفظ دبوس التفتيش', 'تحقق من الاتصال والصلاحية ثم أعد المحاولة.');
    });
  }, [pinCategory, fieldId, createScoutPin, pinAllowed]);

  // «مسح» يُزيل الدبابيس التفاؤليّة غير المُثبَّتة بعد فقط — المُخزَّنة على الخادم دائمة
  // (لا نقطة حذف جماعيّ). صدق: لا يُدَّعى أنّه يحذف المُخزَّنة.
  const handleClearPins = useCallback(() => setOptimisticPins([]), []);

  // ── v37-v41: تحميل تصاميم Pivot ومناطق الإدارة/الوصفات المحفوظة + الطابور المحلي للحقل المختار ───────
  useEffect(() => {
    let alive = true;
    if (!drawingOwnerScope || !selected?.id) {
      setPivotPersisted([]);
      setZonePersisted([]);
      return () => { alive = false; };
    }
    setDrawingReadError(null);
    setPivotPersisted([]);
    setZonePersisted([]);
    listDrawingFeatures(selected.id)
      .then((features) => {
        if (!alive || currentOwnerRef.current !== drawingOwnerScope) return;
        setLoadedDrawings({ owner: drawingOwnerScope, field: selected.id });
        setPivotPersisted(features.filter((f) => f.kind === 'pivot'));
        setZonePersisted(features.filter((f) => ['management-zone', 'prescription-zone', 'exclusion-zone'].includes(f.kind)));
      })
      .catch((error: unknown) => {
        if (!alive || currentOwnerRef.current !== drawingOwnerScope) return;
        setLoadedDrawings({ owner: drawingOwnerScope, field: selected.id });
        const queued = error instanceof DrawingFeatureReadError ? error.queuedFeatures : [];
        setPivotPersisted(queued.filter((f) => f.kind === 'pivot'));
        setZonePersisted(queued.filter((f) => ['management-zone', 'prescription-zone', 'exclusion-zone'].includes(f.kind)));
        setDrawingReadError('تعذّر التحقق من الرسومات المحفوظة بالخادم. المعروض محليًا لا يمثل قائمة الخادم الكاملة.');
      });
    return () => { alive = false; };
  }, [selected?.id, drawingRevision, drawingOwnerScope]);

  // ── v36: Pivot Designer مرئي داخل MapHub ─────────────────────
  // النقر على الخريطة في وضع التصميم ينشئ قطاع pivot كـ DrawFeature محليّ.
  // تبقى المسودة محلية (draft=true) حتى يختار المستخدم حفظها.
  const warnSeasonless = () => toastStore.add('warning', 'حُفظ الرسم بلا موسم',
    'تعذّر تأكيد موسم نشط واحد لهذا الحقل، فلن يُعدّ الرسم من موسمه حتى يُربط به.');
  const handleAddPivotDraft = useCallback((lat: number, lng: number) => {
    if (!canDesignPivot || drawingOwnerScope !== getAuthScope()) return;
    if (!selected) {
      toastStore.add('warning', 'اختر حقلاً أولاً', 'تصميم المحوري يحتاج حقلاً مختاراً لربط التصميم به.');
      return;
    }
    const feature = buildPivotDrawFeature({
      center: [lng, lat],
      radiusM: pivotRadiusM,
      startAngleDeg: pivotStartAngleDeg,
      endAngleDeg: pivotEndAngleDeg,
      ringCount: pivotRingCount,
      spanCount: pivotSpanCount,
      fieldId: selected.id,
      name: `Pivot ${selected.name}`,
    });
    feature.properties.localOwnerScope = drawingOwnerScope;
    setPivotDrafts((prev) => [...prev, feature]);
    setShowPivots(true);
    toastStore.add('success', 'تم إنشاء تصميم Pivot', `المساحة التقريبية ${(feature.measurements?.areaHa ?? 0).toFixed(2)} هـ`);
  }, [pivotEndAngleDeg, pivotRadiusM, pivotRingCount, pivotSpanCount, pivotStartAngleDeg, selected, canDesignPivot, drawingOwnerScope]);

  const handleClearPivotDrafts = () => {
    if (!canDesignPivot || pivotSyncBusy || drawingOwnerScope !== getAuthScope()) return;
    setPivotDrafts((prev) => prev.filter((draft) =>
      draft.properties.fieldId !== fieldId || draft.properties.localOwnerScope !== drawingOwnerScope));
  };

  const handleSavePivotDrafts = useCallback(async () => {
    if (!fieldEditAllowed || !drawingOwnerScope || currentOwnerRef.current !== drawingOwnerScope || fieldPivotDrafts.length === 0) return;
    if (!selected?.id) {
      toastStore.add('warning', 'اختر حقلاً أولاً', 'لا يمكن حفظ تصميم Pivot بدون حقل مرتبط.');
      return;
    }
    const savingFieldId = selected.id;
    setPivotSyncBusy(true);
    try {
      const season = await askSeasonOfDrawing(savingFieldId, drawingOwnerScope);
      if (someoneElseSignedIn(drawingOwnerScope)) return;
      if ((season.id ?? null) !== selectedActiveSeasonId && seasonsFieldRef.current === savingFieldId
          && getAuthScope() === drawingOwnerScope) void rereadSeasons();
      const outcomes = await savePivotDraftBatch(fieldPivotDrafts.map((draft) => (
        { ...draft, properties: { ...draft.properties, seasonId: season.id } })), drawingOwnerScope);
      if (currentOwnerRef.current !== drawingOwnerScope) return;
      setPivotDrafts((prev) => remainingPivotDrafts(prev, outcomes));
      if (season.unsure && outcomes.some(outcome => outcome.status !== 'rejected')) warnSeasonless();
      if (currentFieldRef.current !== savingFieldId || currentOwnerRef.current !== drawingOwnerScope) return;
      if (outcomes.some(outcome => outcome.status !== 'rejected')) {
        setLoadedDrawings({ owner: drawingOwnerScope, field: selected.id });
        setPivotPersisted((prev) => {
          const byId = new Map(prev.map((f) => [f.id, f]));
          for (const outcome of outcomes) {
            if (outcome.status !== 'rejected') byId.set(outcome.feature.id, outcome.feature);
          }
          return Array.from(byId.values());
        });
        setShowPivots(true);
      }
      const feedback = pivotSaveFeedback(outcomes);
      toastStore.add(feedback.type, feedback.title, feedback.message);
    } catch (e) {
      toastStore.add('error', 'فشل حفظ Pivot', apiErrorMessage(e, 'تعذّر حفظ تصاميم Pivot في الخادم.'));
    } finally {
      setPivotSyncBusy(false);
    }
  }, [fieldPivotDrafts, selected?.id, fieldEditAllowed, drawingOwnerScope, selectedActiveSeasonId, rereadSeasons]);

  const handleCreateZoneFromField = useCallback(async () => {
    if (!fieldEditAllowed) return;
    if (!selected?.id) {
      toastStore.add('warning', 'اختر حقلاً أولاً', 'إنشاء مناطق الإدارة/الوصفات يحتاج حقلاً مختاراً.');
      return;
    }
    const geometry = normalizeFieldGeometryForZone(selected.geometry);
    if (!geometry) {
      toastStore.add('warning', 'لا توجد حدود حقل', 'لا يمكن إنشاء Zone بدون هندسة حقل Polygon/MultiPolygon.');
      return;
    }
    const isPrescription = zoneKind === 'prescription-zone';
    const drawing = {
      kind: zoneKind,
      geometry,
      fieldId: selected.id,
      crop: selected.crop,
      sourceLayer: activeIndicator ?? undefined,
      rate: isPrescription ? zoneRate : undefined,
      rateUnit: isPrescription ? zoneRateUnit : undefined,
      name: isPrescription ? `وصفة ${selected.name}` : zoneKind === 'exclusion-zone' ? `استبعاد ${selected.name}` : `منطقة إدارة ${selected.name}`,
      draft: false,
    };
    if (!drawingOwnerScope) return;
    setZoneSyncBusy(true);
    try {
      const season = await askSeasonOfDrawing(selected.id, drawingOwnerScope);
      if (someoneElseSignedIn(drawingOwnerScope)) return;
      if ((season.id ?? null) !== selectedActiveSeasonId && seasonsFieldRef.current === selected.id
          && getAuthScope() === drawingOwnerScope) void rereadSeasons();
      const feature = buildAgriculturalZoneFeature({ ...drawing, seasonId: season.id });
      const saved = await createDrawingFeature(feature, drawingOwnerScope);
      if (season.unsure && currentOwnerRef.current === drawingOwnerScope) warnSeasonless();
      if (currentFieldRef.current !== selected.id || currentOwnerRef.current !== drawingOwnerScope) return;
      setLoadedDrawings({ owner: drawingOwnerScope, field: selected.id });
      setZonePersisted((prev) => [saved, ...prev.filter((f) => f.id !== saved.id)]);
      setShowPivots(true);
      if (isDrawingPendingSync(saved)) {
        toastStore.add('warning', 'حُفظت Zone محلياً — بانتظار المزامنة', `${feature.properties.name} ستُرفع تلقائياً عند عودة الاتّصال.`);
      } else {
        toastStore.add('success', 'تم حفظ Zone', `${feature.properties.name} · ${(feature.measurements?.areaHa ?? 0).toFixed(2)} هـ`);
      }
    } catch (e) {
      toastStore.add('error', 'فشل حفظ Zone', apiErrorMessage(e, 'تعذّر حفظ منطقة الإدارة/الوصفة في الخادم.'));
    } finally {
      setZoneSyncBusy(false);
    }
  }, [activeIndicator, selected, zoneKind, zoneRate, zoneRateUnit, fieldEditAllowed, drawingOwnerScope, selectedActiveSeasonId, rereadSeasons]);

  const pivotSummary = useMemo(() => summarizePivotDesign({
    center: selectedPoint ? [selectedPoint[1], selectedPoint[0]] : [44, 15],
    radiusM: pivotRadiusM,
    startAngleDeg: pivotStartAngleDeg,
    endAngleDeg: pivotEndAngleDeg,
    ringCount: pivotRingCount,
    spanCount: pivotSpanCount,
  }), [pivotEndAngleDeg, pivotRadiusM, pivotRingCount, pivotSpanCount, pivotStartAngleDeg, selectedPoint]);

  // ── إنشاء/استيراد حقل ──
  const handleSaveField = useCallback(async (data: {
    name: string; manager: string; crop: string; soil_type: string;
    field_code?: string; water_source?: string; irrigation_type?: string; pivot?: unknown; country?: string; region?: string;
    area_ha: number; geometry: { type: string; coordinates: number[][][] };
    map_view?: { zoom: number; lat: number; lng: number };
    boundary_metadata?: Record<string, unknown>;
    idempotency_key?: string;
  }) => {
    try {
      const fieldPayload = {
        name: data.name, crop: data.crop, soil_type: data.soil_type, manager: data.manager,
        field_code: data.field_code ?? null, water_source: data.water_source ?? null,
        irrigation_type: data.irrigation_type ?? null, pivot: data.pivot ?? null,
        country: data.country ?? null, region: data.region ?? null, geometry: data.geometry,
        boundary_metadata: data.boundary_metadata ?? undefined,
        idempotency_key: (data as Record<string, unknown>).idempotency_key,
      };
      const r = await kongApi.post('/api/v1/fields', withoutIdempotency(fieldPayload), idempotencyConfig(fieldPayload));
      const rec = r.data as Record<string, unknown>;
      const newId = String(rec.field_id ?? '');
      // حفظ مشهد الخريطة (zoom + مركز) بمعرّف الحقل المُنشأ — يُطار إليه عند فتحه لاحقاً.
      if (data.map_view) saveFieldMapView(newId, data.map_view);
      setShowAddField(false);
      setAddFieldTool(null);
      toastStore.add('success', '✅ تم إضافة الحقل', data.name);
      await refetch();
      // انتقل إلى الحقل المُنشأ حديثاً واعرضه بالإطار الافتراضيّ (لا حقل سابق).
      if (newId) {
        markDefaultViewOnce(newId);
        setFieldId(newId);
      }
    } catch (e) {
      // استخرج السبب الصادق من الخادم (detail.message_ar) — مثل «يوجد حقل بالاسم
      // نفسه» أو «حدود الحقل تتداخل مع…» (409) — بدل رسالة أكسيوس الخام
      // «Request failed with status code 409» التي لا تُفهِم المستخدِم السبب.
      const msg = apiErrorMessage(e, 'تعذّر حفظ الحقل — تحقّق من القاعدة/الصلاحيّة أو صحّة الحدود.');
      toastStore.add('error', '⚠️ فشل حفظ الحقل', msg);
      throw new Error(msg);
    }
  }, [refetch, setFieldId]);

  const handleImportField = useCallback(async (payload: unknown) => {
    try {
      const r = await kongApi.post('/api/v1/fields/import', withoutIdempotency(payload as Record<string, unknown>), idempotencyConfig(payload as Record<string, unknown>));
      const newId = String((r.data as Record<string, unknown>)?.field_id ?? '');
      setShowAddField(false);
      setAddFieldTool(null);
      toastStore.add('success', '✅ تم استيراد الحقل', '');
      await refetch();
      // انتقل إلى الحقل المستورَد حديثاً واعرضه بالإطار الافتراضيّ.
      if (newId) { markDefaultViewOnce(newId); setFieldId(newId); }
    } catch (e) {
      // السبب الصادق من الخادم (detail.message_ar) بدل رسالة أكسيوس الخام (409/422…).
      const msg = apiErrorMessage(e, 'تعذّر استيراد الحقل — تحقّق من صحّة الملفّ والحدود والصلاحيّة.');
      throw new Error(msg);
    }
  }, [refetch, setFieldId]);


  const handleDeleteSelectedField = useCallback(async () => {
    // A session or role update can arrive before React removes the old button.
    if (!deleteTarget || !selected || deleteTarget.fieldId !== selected.id || deleteBusy) return;
    const authorized = (current: ReturnType<typeof useAuthStore.getState>) =>
      deleteTarget.scope === fieldDeleteScope(current) && deleteTarget.session === current.token
        && can(current.user?.role, 'delete', 'field');
    if (!authorized(useAuthStore.getState())) {
      setDeleteTarget(null);
      return;
    }
    const controller = new AbortController();
    const unsubscribe = useAuthStore.subscribe(current => {
      if (!authorized(current)) controller.abort();
    });
    setDeleteBusy(true);
    try {
      await kongApi.delete(`/api/v1/fields/${deleteTarget.fieldId}`, {
        expectedAuthScope: deleteTarget.scope, signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      toastStore.add('success', '🗑️ تم حذف الحقل', selected.name);
      setDeleteTarget(null);
      setFieldId('');
      await refetch();
    } catch (e) {
      if (controller.signal.aborted) return;
      const error = asApiError(e);
      const detail = error.response?.status === 409 ? error.response.data?.detail : undefined;
      const message = (typeof detail === 'string' && detail) || error.message || 'تحقّق من الصلاحيّة أو وجود موسم نشط.';
      toastStore.add('error', 'تعذّر حذف الحقل', message);
    } finally {
      unsubscribe();
      setDeleteBusy(false);
    }
  }, [deleteBusy, deleteTarget, refetch, selected, setFieldId]);

  function openFieldTool(tool: 'circle' | 'freehand') {
    setAddFieldTool(tool);
    setShowAddField(true);
    setPinMode(false);
    setCompare(false);
    setDrawTools(false);
    setPivotDesigner(false);
    setZoneDesigner(false);
  }

  if (isLoading) return <LoadingState message="جارٍ تحميل مركز الخرائط…" />;
  if (isError) return <ErrorState title="تعذّر تحميل الحقول" onRetry={() => refetch()} />;


  return (
    <div className="map-workspace max-w-7xl mx-auto" dir="rtl">
      {/* ── الترويسة + أدوات الوضع ── */}
      <header className="flex items-center gap-2 mb-3 flex-wrap">
        <label className="map-field-select"><MapPin size={16} />
          <select aria-label="الحقل المعروض" value={fieldId} onChange={e => setFieldId(e.target.value)}>
            {!fieldId && <option value="">اختر الحقل</option>}
            {fields.map(field => <option key={field.id} value={field.id}>{field.name}</option>)}
          </select>
        </label>
        <button type="button" className="map-workspace-options" aria-expanded={workspaceOptions}
          aria-controls="workspace-options" onClick={() => setWorkspaceOptions(open => !open)}>خيارات الخريطة</button>
        <div id="workspace-options" className="map-workspace-actions" data-expanded={workspaceOptions}>
          {/* مبدّل وضع 2D / تضاريس الحقل */}
          <div className="flex rounded-lg overflow-hidden" style={{ border: `1px solid ${T.line}` }}>
            <button
              type="button" onClick={() => setMode('2d')} data-testid="btn-mode-2d"
              className="flex items-center gap-1 px-3 py-1.5 text-xs font-semibold"
              style={{ background: mode === '2d' ? T.green : 'transparent', color: mode === '2d' ? '#fff' : T.muted }}
            >
              <Box className="w-3.5 h-3.5" /> 2D
            </button>
            <button
              type="button" onClick={() => setMode('3d')} data-testid="btn-mode-3d"
              className="flex items-center gap-1 px-3 py-1.5 text-xs font-semibold"
              style={{ background: mode === '3d' ? T.green : 'transparent', color: mode === '3d' ? '#fff' : T.muted }}
            >
              <Mountain className="w-3.5 h-3.5" /> تضاريس الحقل
            </button>
          </div>
          {fieldCreateAllowed && (
            <button
              type="button" onClick={() => setShowSplitMerge(true)}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold"
              style={{ background: T.card2, color: T.ink, border: `1px solid ${T.line}` }}
            >
              <Combine className="w-3.5 h-3.5" /> دمج/تقسيم
            </button>
          )}
          {/* زرّ «حقل جديد» انتقل إلى شاشة «حقولي» (MyFieldsPage)؛ يُفتَح هنا عبر ?add=1.
              نموذج AddFieldWithMap يبقى أدناه (يُفعَّل بالرابط العميق). */}
          {/* حفظ/استيراد مساحة العمل (.sahool-project.json) — عميل-فقط، متاح للجميع */}
          <button
            type="button" onClick={handleExportProject} title="حفظ مساحة العمل كملفّ"
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold"
            style={{ background: T.card2, color: T.ink, border: `1px solid ${T.line}` }}
          >
            <Download className="w-3.5 h-3.5" /> حفظ المشروع
          </button>
          <button
            type="button" onClick={() => projectInputRef.current?.click()} title="استيراد مساحة عمل"
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold"
            style={{ background: T.card2, color: T.ink, border: `1px solid ${T.line}` }}
          >
            <Upload className="w-3.5 h-3.5" /> استيراد
          </button>
          <input
            ref={projectInputRef} type="file" accept=".json,application/json"
            onChange={handleImportProject} style={{ display: 'none' }}
          />
        </div>
      </header>

      {fieldViewStatus && (
        <div
          className="mb-3 rounded-xl px-3 py-2 text-xs"
          data-testid="fieldview-status"
          style={{ background: T.greenSoft, border: `1px solid ${T.line}`, color: T.greenDark }}
        >
          {fieldViewStatus}
        </div>
      )}

      {fields.length === 0 ? (
        <EmptyState
          title="لا حقول مُسجّلة بعد"
          hint={fieldCreateAllowed ? 'أضِف حقلاً (رسم/استيراد) لتبدأ.' : 'لا حقول متاحة لعرضها.'}
        />
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-[280px_minmax(0,1fr)] gap-3">
          {/* ── اللوحة اليسرى: قائمة الحقول الباحثة ── */}
          <aside className="order-2 lg:order-1 min-w-0 space-y-3">
            <Card pad={12}>
              <SectionLabel
                action={<Badge tone="ok">{fields.length}</Badge>}
              >
                <span className="inline-flex items-center gap-1">
                  <SearchIcon style={{ width: 13, height: 13 }} /> الحقول
                </span>
              </SectionLabel>
              {/* مدخل بحث (اسم/محصول) — لوحة الحقول الباحثة طراز FieldView */}
              <div className="flex items-center gap-2 mb-2" style={{ background: T.card, border: `1px solid ${T.line}`, borderRadius: RADIUS.sm, padding: '6px 10px' }}>
                <SearchIcon style={{ width: 14, height: 14, color: T.muted, flexShrink: 0 }} aria-hidden="true" />
                <input
                  type="search"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="ابحث باسم الحقل/المحصول…"
                  aria-label="بحث في الحقول"
                  style={{ flex: 1, border: 'none', outline: 'none', fontSize: 13, color: T.ink, background: 'transparent', fontFamily: 'inherit' }}
                />
              </div>
              <div className="space-y-1 overflow-auto" style={{ maxHeight: '46vh' }}>
                {visibleFields.length === 0 ? (
                  <div className="text-xs text-center py-3" style={{ color: T.faint }}>لا حقول مطابقة للبحث</div>
                ) : visibleFields.map((f) => {
                  const isSel = f.id === fieldId;
                  return (
                    <button
                      key={f.id}
                      data-testid={`field-${f.id}`}
                      onClick={() => setFieldId(f.id)}
                      className="w-full text-right rounded-lg px-3 py-2 border transition-colors"
                      style={{
                        background: isSel ? '#0e7490' : T.card2,
                        borderColor: isSel ? '#22d3ee' : T.line,
                        color: isSel ? '#e0f2fe' : T.ink,
                      }}
                    >
                      <div className="flex items-center gap-2">
                        <MapPin className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
                        <span className="text-sm font-medium truncate">{f.name}</span>
                      </div>
                      <div className="text-[11px] opacity-70 mt-0.5">
                        {f.crop && f.crop !== '—' ? f.crop : 'بلا محصول'}
                        {f.area ? ` · ${f.area} هـ` : ''}
                      </div>
                    </button>
                  );
                })}
              </div>
            </Card>

            {/* بطاقة الحقل المختار + فتح الدرج */}
            {selected && (
              <Card pad={12}>
                <SectionLabel>الحقل المختار</SectionLabel>
                <div data-testid="selected-field-name" className="text-sm font-semibold" style={{ color: T.ink }}>{selected.name}</div>
                <div className="text-xs mt-0.5" style={{ color: T.muted }}>
                  {detailQ.isLoading ? 'جارٍ تحميل التفاصيل…'
                    : detailQ.data ? `${detailQ.data.crop || '—'} · ${detailQ.data.area_ha ?? selected.area} هـ`
                    : `${selected.crop} · ${selected.area} هـ`}
                </div>
                <div className="mt-2 grid grid-cols-[1fr_auto] gap-2">
                  <button
                    type="button" onClick={() => setDetailOpen(true)}
                    className="text-center rounded-lg px-3 py-2 text-xs font-semibold"
                    style={{ background: T.green, color: '#fff' }}
                  >
                    تفاصيل الحقل ومواسمه
                  </button>
                  {fieldDeleteAllowed && (
                    <button
                      type="button"
                      data-testid="delete-selected-field"
                      onClick={() => {
                        if (deleteScope && auth.token) {
                          setDeleteTarget({ fieldId: selected.id, scope: deleteScope, session: auth.token });
                        }
                      }}
                      title={selectedHasActiveSeason ? 'للحقل موسم نشط: يرفض الخادم حذفه حتى يُغلق' : 'حذف الحقل'}
                      className="inline-flex items-center justify-center rounded-lg px-3 py-2 text-xs font-semibold"
                      style={{ background: selectedHasActiveSeason ? '#475569' : '#7f1d1d', color: '#fff', border: `1px solid ${selectedHasActiveSeason ? '#64748b' : '#ef4444'}` }}
                    >
                      <Trash2 className="w-4 h-4" />
                    </button>
                  )}
                </div>
                {selectedHasActiveSeason && (
                  <div className="mt-2 text-[11px]" style={{ color: '#fbbf24' }}>
                    للحقل موسم نشط؛ يرفض الخادم حذفه حتى يُغلق الموسم.
                  </div>
                )}
              </Card>
            )}

            {selected && (
              <Card pad={12}>
                <SectionLabel
                  action={<Badge tone={geometryHistory.length > 1 ? 'ok' : 'neutral'}>{geometryHistory.length}</Badge>}
                >
                  <span className="inline-flex items-center gap-1">
                    <History className="w-3.5 h-3.5" /> سجلّ الحدود
                  </span>
                </SectionLabel>
                {geometryHistoryBusy ? (
                  <div className="text-xs" style={{ color: T.muted }}>جارٍ تحميل إصدارات الحدود…</div>
                ) : geometryHistory.length === 0 ? (
                  <div className="text-xs" style={{ color: T.faint }}>لا يوجد سجلّ حدود متاح بعد.</div>
                ) : (
                  <div className="space-y-1.5" data-testid="geometry-history-panel">
                    {geometryHistory.slice(0, 5).map((r, idx) => (
                      <div key={`${r.revision}-${idx}`} className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5" style={{ background: T.card2, border: `1px solid ${T.line}` }}>
                        <div className="min-w-0">
                          <div className="text-xs font-semibold" style={{ color: T.ink }}>مراجعة #{r.revision}</div>
                          <div className="text-[10px] truncate" style={{ color: T.faint }}>
                            {(r.changed_at ? new Date(r.changed_at).toLocaleString('ar') : '—')} · {r.reason ?? r.source ?? 'تحديث حدود'}
                          </div>
                        </div>
                        {mutateAllowed && idx > 0 && (
                          <button
                            type="button"
                            data-testid={`revert-geometry-${r.revision}`}
                            onClick={() => handleRevertGeometry(r.revision)}
                            disabled={geometryRevertBusy}
                            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-semibold"
                            style={{ background: '#1f2937', color: '#e5e7eb', opacity: geometryRevertBusy ? 0.6 : 1 }}
                          >
                            <RotateCcw className="w-3 h-3" /> استرجاع
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            )}
          </aside>

          {/* ── العمود المركزيّ: أدوات + خريطة ──
              min-w-0: مسار الشبكة 1fr افتراضه min-width:auto، فيُتيح لشريط الصور
              (overflow-x-auto) أن يوسّع المسار بدل التمرير — ما يغيّر عرض الخريطة
              ويكسر تمرير الشريط. min-w-0 يحصر التمرير داخل الشريط ويثبّت عرض الخريطة. */}
          <div className="order-1 lg:order-2 min-w-0 space-y-3">
            {/* شريط الأدوات: الأساس + الطبقات + الشفّافيّة + الرسم/الدبابيس/المقارنة */}
            {mode === '2d' && (
              <Card pad={12}>
                  {/* أزرار الوضع: مقارنة / رسم / دبابيس — متاحة في كِلا المحرّكين
                      (Leaflet · MapLibre GL · المرحلة 2ب). */}
                  <div className="map-tool-row map-actions" data-show-secondary={settingsOpen} role="group" aria-label="أدوات الخريطة">
                    <MapHubToolToggle secondary testid="btn-compare" active={compare} onClick={() => { setCompare((v) => !v); setPinMode(false); setDrawTools(false); setPivotDesigner(false); setZoneDesigner(false); }} icon={compare ? <Columns2 className="w-3.5 h-3.5" /> : <Square className="w-3.5 h-3.5" />} label="مقارنة" />
                    {/* حصر متبادل: الرسم/القياس والدبابيس يستهلكان نقرات الخريطة معاً، فتفعيل
                        أحدهما يُعطّل الآخر (والمقارنة) — وإلّا كلّ نقرة قياس تُسقط دبّوساً بالخطأ. */}
                    <MapHubToolToggle testid="btn-draw" active={drawTools} onClick={() => { setDrawTools((v) => !v); setPinMode(false); setCompare(false); setPivotDesigner(false); setZoneDesigner(false); }} icon={<Ruler className="w-3.5 h-3.5" />} label="رسم/قياس" />
                    {pinAllowed && <MapHubToolToggle secondary testid="btn-pins" active={pinMode} onClick={() => { setPinMode((v) => !v); setCompare(false); setDrawTools(false); setPivotDesigner(false); setZoneDesigner(false); }} icon={<Crosshair className="w-3.5 h-3.5" />} label="دبابيس" />}
                    {/* إنشاء حدود حقل جديد يتطلب FIELD_CREATE وتصميم المحاور والمناطق يتطلب FIELD_EDIT. */}
                    {fieldCreateAllowed && <><MapHubToolToggle testid="btn-circle-field" active={showAddField && addFieldTool === 'circle'} onClick={() => openFieldTool('circle')} icon={<CircleDot className="w-3.5 h-3.5" />} label="حقل دائري" title="أضف حقلاً دائريّاً (ريّ محوريّ): انقر المركز ثمّ حرّك لتحديد نصف القطر" />
                    <MapHubToolToggle testid="btn-freehand-field" active={showAddField && addFieldTool === 'freehand'} onClick={() => openFieldTool('freehand')} icon={<Pencil className="w-3.5 h-3.5" />} label="رسم حدود حر" /></>}
                    {fieldEditAllowed && <><MapHubToolToggle testid="btn-pivot-designer" disabled={!canDesignPivot} active={pivotDesigner} onClick={() => { setPivotDesigner((v) => !v); setPinMode(false); setCompare(false); setDrawTools(false); setShowPivots(true); setZoneDesigner(false); }} icon={<Target className="w-3.5 h-3.5" />} label="تصميم الريّ المحوريّ" />
                    <MapHubToolToggle secondary testid="btn-zone-designer" active={zoneDesigner} onClick={() => { setZoneDesigner((v) => !v); setPivotDesigner(false); setPinMode(false); setCompare(false); setDrawTools(false); setShowPivots(true); }} icon={<Combine className="w-3.5 h-3.5" />} label="مناطق الإدارة" /></>}
                  </div>
                <button type="button" className="map-settings-toggle" aria-expanded={settingsOpen}
                  aria-controls="map-layer-settings" onClick={() => setSettingsOpen(open => !open)}>
                  <Layers size={16} /> المزيد من الأدوات والطبقات
                </button>
                <div id="map-layer-settings" hidden={!settingsOpen}>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
                  {/* خريطة الأساس */}
                  <div className="flex items-center gap-2" data-testid="basemap-switcher">
                    <span className="text-xs font-semibold" style={{ color: T.muted }}>الأساس</span>
                    <LayerSwitcher layers={BASEMAPS} active={basemapId} onChange={setBasemapId} />
                  </div>

                  {/* طبقات المؤشّر (قائمة منسدلة تشمل «بلا» — كلّ مؤشّرات CDSE) */}
                  {!compare && (
                    <div className="flex items-center gap-2" data-testid="indicator-switcher">
                      <span className="text-xs font-semibold" style={{ color: T.muted }}>الطبقة</span>
                      <select
                        value={activeIndicator ?? '__none__'}
                        onChange={(e) => setActiveIndicator(e.target.value === '__none__' ? null : e.target.value)}
                        className="px-2 py-1 rounded-lg text-xs"
                        style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        aria-label="مؤشّر الطبقة (CDSE)"
                      >
                        <option value="__none__">بلا</option>
                        {INDICATOR_LAYERS.map((l) => (
                          <option key={l.id} value={l.id}>{l.label}</option>
                        ))}
                      </select>
                    </div>
                  )}

                  {!compare && activeIndicator && fieldId && (
                    <div className="flex items-center gap-2" data-testid="two-year-imagery-backfill">
                      <button
                        type="button"
                        onClick={() => handlePrepareTwoYearImagery(24)}
                        disabled={historicalBackfillBusy || !selected?.geometry}
                        className="px-2 py-1 rounded-lg text-xs font-semibold disabled:opacity-60 disabled:cursor-not-allowed"
                        style={{ background: historicalBackfillBusy ? '#475569' : '#854d0e', border: '1px solid #f59e0b66', color: '#fff7ed' }}
                        title="يشغّل backfill تاريخي؛ اختر 3 أو 6 أو 12 أو 24 شهر"
                      >
                        {historicalBackfillBusy ? 'جارٍ التجهيز…' : 'تجهيز 24 شهر'}
                      </button>
                      <div className="flex items-center gap-1" data-testid="imagery-backfill-month-options">
                        {BACKFILL_MONTH_OPTIONS.map((months) => (
                          <button
                            key={months}
                            type="button"
                            onClick={() => handlePrepareTwoYearImagery(months)}
                            disabled={historicalBackfillBusy || !selected?.geometry}
                            className="px-2 py-1 rounded-lg text-[11px] font-semibold disabled:opacity-60"
                            style={{ background: T.card, border: `1px solid ${T.line}`, color: T.muted }}
                            title={`تجهيز ${months} شهر من الصور التاريخية`}
                          >
                            {months} شهر
                          </button>
                        ))}
                      </div>
                      {historicalBackfillStatus && (
                        <span className="text-[11px] max-w-[260px] truncate" style={{ color: T.faint }} title={historicalBackfillStatus}>
                          {historicalBackfillStatus}
                        </span>
                      )}
                    </div>
                  )}

                  {!compare && activeIndicator && dateSelectorDates.length > 0 && (
                    <div className="flex items-center gap-2" data-testid="imagery-date-switcher">
                      <span className="text-xs font-semibold" style={{ color: T.muted }}>المشهد</span>
                      <select
                        value={selectedImageryDate}
                        onChange={(e) => handleSelectImageryTimelineItem(e.target.value)}
                        className="px-2 py-1 rounded-lg text-xs"
                        style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        aria-label="تاريخ صورة القمر الصناعي"
                      >
                        <option value="latest">الأحدث</option>
                        {dateSelectorDates.map((d) => (
                          <option key={d.date} value={d.date}>
                            {d.date}{typeof d.cloud_pct === 'number' ? ` · غيوم ${Math.round(d.cloud_pct)}%` : ''}{d.has_cog ? ' · جاهز' : ''}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        onClick={() => setShowImageryTimeline((v) => !v)}
                        className="px-2 py-1 rounded-lg text-xs font-semibold"
                        style={{ background: showImageryTimeline ? '#14532d' : T.card, border: `1px solid ${showImageryTimeline ? '#22c55e66' : T.line}`, color: showImageryTimeline ? '#bbf7d0' : T.ink }}
                        data-testid="two-year-imagery-timeline-toggle"
                        title="يعرض كل المشاهد الجاهزة التي تم سحبها، وليس شهر يوليو فقط"
                      >
                        Timeline الصور
                      </button>
                    </div>
                  )}

                  {!compare && activeIndicator && acquisitionLabel && (
                    <div
                      className="flex items-center gap-1 text-xs"
                      style={{ color: T.muted }}
                      data-testid="imagery-acquisition-date"
                    >
                      <Satellite className="w-3.5 h-3.5" style={{ color: T.green }} />
                      <span>تاريخ الالتقاط: {acquisitionLabel}</span>
                    </div>
                  )}

                  {/* w-full min-w-0: يجبر الـflex item على شغل سطر كامل بعرض البطاقة بالكامل
                      حتى يملك overflow-x-auto حداً أقصى يتمرّر إليه بدل أن يوسّع الصفحة. */}
                  <div className="w-full min-w-0">
                  <FieldTimelineShell
                    fieldId={fieldId}
                    activeSeasonId={activeSeasonId}
                    kind="imagery"
                    visible={!compare && Boolean(activeIndicator) && showImageryTimeline && twoYearTimeline.items.length > 0}
                  >
                    <div
                      className="w-full rounded-xl border p-3"
                      style={{ background: '#0f172acc', borderColor: T.line }}
                      data-testid="two-year-imagery-timeline"
                    >
                      <div className="flex flex-wrap items-center gap-2 justify-between mb-3">
                        <div className="flex items-center gap-2">
                          <History className="w-4 h-4" style={{ color: T.green }} />
                          <div>
                            <div className="text-xs font-bold" style={{ color: T.ink }}>Timeline الصور الجوية · السلسلة التاريخية</div>
                            <div className="text-[11px]" style={{ color: T.faint }}>
                              {twoYearTimeline.items.length} مشهد · جاهز {twoYearTimeline.ready} · قيد التجهيز {twoYearTimeline.pending}
                              {twoYearTimeline.avgCloud != null ? ` · متوسط غيوم ${Math.round(twoYearTimeline.avgCloud)}%` : ''}
                            </div>
                          </div>
                        </div>
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            aria-label="تمرير نحو الصور الأحدث"
                            onClick={() => scrollImageryTimeline('newer')}
                            className="px-2 py-1 rounded-lg text-[11px]"
                            style={{ background: T.card, border: `1px solid ${T.line}`, color: T.muted }}
                          >
                            ‹
                          </button>
                          <button
                            type="button"
                            aria-label="تمرير نحو الصور الأقدم"
                            onClick={() => scrollImageryTimeline('older')}
                            className="px-2 py-1 rounded-lg text-[11px]"
                            style={{ background: T.card, border: `1px solid ${T.line}`, color: T.muted }}
                          >
                            ›
                          </button>
                        <button
                          type="button"
                          onClick={() => setSelectedImageryDate('latest')}
                          className="px-2 py-1 rounded-lg text-[11px]"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.muted }}
                        >
                          الأحدث
                        </button>
                        </div>
                      </div>
                      {/* منطقة تمرير أفقيّة: `tabindex=0` + `role`/`aria-label` كي تُدرَك
                          بلوحة المفاتيح وقارئ الشاشة. المحتوى قابل للتبويب أصلاً (أزرار)،
                          لكنّ المنطقة بلا اسم كانت تُقرأ مجهولة الغرض. `snap-x` يُثبّت
                          البطاقة عند حافّتها بدل توقّف عشوائيّ في منتصفها. */}
                      <div
                        className="flex gap-2 overflow-x-auto pb-3 snap-x snap-mandatory"
                        style={{ scrollbarWidth: 'thin', scrollbarColor: '#475569 #1e293b' }}
                        data-testid="imagery-timeline-items"
                        ref={imageryTimelineScrollRef}
                        tabIndex={0}
                        role="group"
                        aria-label="شريط مشاهد الأقمار التاريخيّة — مرّر أفقيّاً"
                      >
                        {twoYearTimeline.items.map((d) => {
                          // AOI-CLOUD-CONTRACT (#636): سحابة الحقل (AOI) مفضّلة حين تُحسَب،
                          // وإلّا سحابة المشهد. aoi_cloud_pct=null يعني «لم تُحسب» لا 0%.
                          const sceneCloud = typeof d.scene_cloud_pct === 'number' ? d.scene_cloud_pct
                            : (typeof d.cloud_pct === 'number' ? d.cloud_pct : (typeof d.cloud_cover === 'number' ? d.cloud_cover : null));
                          const fieldCloud = typeof d.aoi_cloud_pct === 'number' ? d.aoi_cloud_pct : null;
                          const cloud = fieldCloud != null ? fieldCloud : sceneCloud;
                          const active = selectedImageryDate === d.date;
                          // وقت الالتقاط الحقيقيّ من كتالوج STAC. الخادم يحمله عبر ثلاث
                          // طبقات ولم تكن الواجهة تقرؤه — فكان «تاريخ الصورة» بلا شاهد.
                          const capture = captureTime(d.acquisition_datetime, d.date);
                          return (
                            <button
                              key={`${d.date}-${d.scene_id ?? 'scene'}`}
                              type="button"
                              onClick={() => handleSelectImageryTimelineItem(d.date, d)}
                              className="min-w-[132px] snap-start rounded-xl border px-3 py-2 text-right"
                              style={{ background: active ? '#123524' : '#111827', borderColor: active ? '#22c55e99' : T.line, color: T.ink }}
                              aria-current={active ? 'true' : undefined}
                              data-active={active ? 'true' : undefined}
                              data-date={d.date}
                              title={[
                                `تاريخ الالتقاط ${d.date}`,
                                capture.label ? `وقت الالتقاط ${capture.label}` : null,
                                capture.mismatch ? `تنبيه: طابع المشهد ${capture.isoDate}` : null,
                                d.scene_id ? `المشهد ${d.scene_id}` : null,
                              ].filter(Boolean).join(' · ')}
                            >
                              {/* المؤشّر: truecolor إن كان محفوظاً لهذا التاريخ، وإلّا أوّل
                                  مؤشّر محفوظ — فلا مصغّرة truecolor فارغة لتاريخ له مؤشّر
                                  تحليليّ فقط. تاريخ المزوّد المعلّق (has_cog=false) لم يعد
                                  يختفي: يعرض حالة «قيد المعالجة» بدل مساحة فارغة. */}
                              {selected && (() => {
                                // T7: المنتَج نفسه يبني الرابط ويُوسَم على المصغّرة.
                                const products = d.ready_indices ?? d.indices;
                                const thumbIndex = products?.includes('truecolor') ? 'truecolor' : (products?.[0] ?? activeIndicator ?? 'ndvi');
                                return (
                                <ImageryTimelineThumb
                                  src={
                                    d.has_cog
                                      ? fieldCdseThumbnailUrl(
                                          selected.id,
                                          thumbIndex,
                                          d.date,
                                          tenantId ?? null,
                                          selected.geometry ?? null,
                                          null,
                                          160,
                                        )
                                      : null
                                  }
                                  date={d.date}
                                  borderColor={active ? '#22c55e66' : '#334155'}
                                  processing={historicalBackfillBusy}
                                  product={thumbIndex}
                                />
                                );
                              })()}
                              <div className="flex items-center justify-between gap-2">
                                <span className="text-xs font-bold">{d.date}</span>
                                {/* الساعة موسومة UTC صراحةً: التاريخ أعلاه مشتقّ من الطابع
                                    نفسه بـUTC، فعرضها بتوقيت المتصفّح يضع سطرين متناقضين
                                    على البطاقة الواحدة. غياب الطابع ⇒ الشهر كما كان. */}
                                <span className="text-[10px]" style={{ color: T.faint }} data-testid="imagery-capture-time">
                                  {capture.label ?? monthLabel(d.date)}
                                </span>
                                <span className="h-2.5 w-2.5 rounded-full" style={{ background: cloudBandColor(cloud) }} />
                              </div>
                              {capture.mismatch && (
                                <div
                                  className="mt-1 text-[10px]"
                                  style={{ color: '#fca5a5' }}
                                  data-testid="imagery-capture-mismatch"
                                >
                                  طابع المشهد {capture.isoDate}
                                </div>
                              )}
                              <div className="mt-1 flex items-center justify-between text-[10px]" style={{ color: T.faint }}>
                                <span title={sceneCloud != null ? `سحابة المشهد ${Math.round(sceneCloud)}%` : undefined}>
                                  {cloud != null
                                    ? `${fieldCloud != null ? 'غيوم الحقل' : 'غيوم'} ${Math.round(cloud)}%`
                                    : 'غيوم —'}
                                </span>
                                <span>{d.has_cog ? 'جاهز' : 'ينتظر COG'}</span>
                              </div>
                            </button>
                          );
                        })}
                      </div>
                      {/* V8-05 PR2: زرّ «عالِج هذا التاريخ» الصريح — الفعل الوحيد الذي يُجدوِل
                          معالجة (اختيار التاريخ لا يُجدوِل شيئاً). يظهر لتاريخٍ محدَّد غير جاهز
                          له مُعرّف مشهد. reused_existing_job ⇒ لا معالجة مكرّرة. */}
                      {(() => {
                        if (selectedImageryDate === 'latest' || !selected?.id) return null;
                        const opt = selectedScene;
                        if (!opt || opt.has_cog || !opt.scene_id) return null;
                        const image = JSON.stringify([drawingOwnerScope, selected.id, selectedImageryDate, activeIndicator]);
                        const busy = processingImages.has(image);
                        return (
                          <button
                            type="button"
                            data-testid="btn-process-date"
                            disabled={busy}
                            onClick={async () => {
                              const sceneId = opt.scene_id;
                              if (!selected?.id || !sceneId) return;
                              // A late answer speaks to the person who asked, and names its field.
                              const about = selected.name;
                              const mine = () => getAuthScope() === drawingOwnerScope;
                              setProcessingImages((all) => new Set(all).add(image));
                              try {
                                const res = await processFieldImageryDate(selected.id, {
                                  date: selectedImageryDate,
                                  index: processedIndexOf(activeIndicator ?? 'ndvi'),
                                  scene_id: sceneId,
                                  geometry: selected.geometry ?? undefined,
                                });
                                if (!mine()) return;
                                if (res.reused_existing_job) {
                                  toastStore.add('success', `جاهز — ${about}`,
                                    res.status === 'already_ready'
                                      ? `الصورة جاهزة أصلاً لتاريخ ${selectedImageryDate}.`
                                      : `المعالجة قيد التنفيذ أصلاً لتاريخ ${selectedImageryDate}.`);
                                  setImageryTs(Date.now());
                                } else {
                                  toastStore.add('info', `بدأت المعالجة — ${about}`,
                                    `تُعالَج صورة ${selectedImageryDate} لاتزامنيّاً؛ ستظهر عند الجهوزيّة.`);
                                }
                              } catch (e) {
                                if (mine()) toastStore.add('error', `تعذّرت المعالجة — ${about}`, asApiError(e).message || `تعذّرت جدولة معالجة ${selectedImageryDate}.`);
                              } finally {
                                setProcessingImages((all) => new Set([...all].filter((other) => other !== image)));
                              }
                            }}
                            className="mt-2 w-full rounded-lg px-3 py-2 text-xs font-bold"
                            style={{ background: '#123524', border: '1px solid #22c55e99', color: '#e5e7eb', opacity: busy ? 0.6 : 1 }}
                          >
                            {busy ? 'جارٍ الجدولة…' : `عالِج هذا التاريخ (${selectedImageryDate})`}
                          </button>
                        );
                      })()}
                      {selectedScene && <SceneProvenanceCard scene={selectedScene} />}
                    </div>
                  </FieldTimelineShell>
                  </div>

                  {/* شريط الشفّافيّة — يظهر حين توجد طبقة مؤشّر نشطة */}
                  {!compare && activeIndicator && (
                    <div className="flex items-center gap-2">
                      <span className="text-xs" style={{ color: T.muted, whiteSpace: 'nowrap' }}>الشفافيّة</span>
                      <input
                        type="range" min={0} max={1} step={0.05} value={opacity}
                        onChange={(e) => setOpacity(parseFloat(e.target.value))}
                        style={{ width: 110, accentColor: T.green }}
                        aria-label="شفافية المؤشّر"
                      />
                      <span className="text-xs" style={{ color: T.muted, width: 34 }}>{Math.round(opacity * 100)}%</span>
                    </div>
                  )}


                </div>

                <OperationalOverlayControls
                  isVisible={!compare}
                  showWeather={showWeather}
                  showAlerts={showAlerts}
                  showDevices={showDevices}
                  showEquipment={showEquipment}
                  showTasks={showTasks}
                  showPivots={showPivots}
                  showHillshade={showHillshade}
                  showSlope={showSlope}
                  showContours={showContours}
                  showSoil={showSoil}
                  showSoilSamples={showSoilSamples}
                  soilSamplesBusy={soilSamplesBusy}
                  selectedHasGeometry={!!selected?.geometry}
                  selectedHasPoint={!!selectedPoint}
                  alertsUnplaceable={alertsUnplaceable}
                  devicesUnplaceable={devicesUnplaceable}
                  equipmentUnplaceable={equipmentUnplaceable}
                  tasksUnplaceable={tasksUnplaceable}
                  pivotMarkersCount={pivotMarkers.length}
                  soilSamplesNote={soilSamplesNote}
                  hillshadeUnavailableMessage={showHillshade && hillshadeTj && !hillshadeTj.available ? (hillshadeTj.user_message || 'التضاريس غير مُهيّأة — لا نموذج ارتفاع (DEM).') : null}
                  slopeUnavailableMessage={showSlope && slopeTj && !slopeTj.available ? (slopeTj.user_message || 'طبقة الانحدار غير مُهيّأة — لا نموذج ارتفاع (DEM).') : null}
                  contoursNote={contoursNote}
                  isOverlayBlocked={isOverlayBlocked}
                  overlayBlockedTitle={overlayBlockedTitle}
                  setShowWeather={setShowWeather}
                  setShowAlerts={setShowAlerts}
                  setShowDevices={setShowDevices}
                  setShowEquipment={setShowEquipment}
                  setShowTasks={setShowTasks}
                  setShowPivots={setShowPivots}
                  setShowHillshade={setShowHillshade}
                  setShowSlope={setShowSlope}
                  setShowContours={setShowContours}
                  setShowSoil={setShowSoil}
                  setShowSoilSamples={setShowSoilSamples}
                />
                </div>

                {/* أسطورة الانحدار (Slope) — من tilejson.legend حين الطبقة مُفعَّلة ومتاحة (المهمّة C) */}
                {!compare && showSlope && slopeTj?.available && slopeTj.legend && slopeTj.legend.length > 0 && (
                  <div className="flex flex-wrap items-center gap-3 mt-2" data-testid="slope-legend">
                    <span className="text-xs font-semibold" style={{ color: T.muted }}>مفتاح الانحدار</span>
                    {slopeTj.legend.map((s, i) => (
                      <span key={`slope-legend-${i}`} className="inline-flex items-center gap-1 text-[11px]" style={{ color: T.faint }}>
                        <span style={{ width: 12, height: 12, borderRadius: 3, background: s.color, border: `1px solid ${T.line}`, display: 'inline-block' }} />
                        {s.label}
                      </span>
                    ))}
                  </div>
                )}

                {/* لوحة التربة (SoilGrids) — خاصّيّة + عمق + إخلاء مسؤوليّة إلزاميّ + أسطورة (المهمّة B) */}
                {!compare && showSoil && (
                  <div data-testid="soil-panel" className="mt-3 pt-3 space-y-2" style={{ borderTop: `1px solid ${T.line}` }}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs font-semibold" style={{ color: T.muted }}>طبقة التربة (SoilGrids)</span>
                      <label className="text-[11px] grid gap-1" style={{ color: T.muted }}>
                        الخاصّيّة
                        <select
                          data-testid="soil-property-select"
                          value={soilProperty}
                          onChange={(e) => setSoilProperty(e.target.value as SoilProperty)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        >
                          {SOIL_PROPERTIES.map((p) => <option key={p.key} value={p.key}>{p.label}</option>)}
                        </select>
                      </label>
                      <label className="text-[11px] grid gap-1" style={{ color: T.muted }}>
                        العمق
                        <select
                          data-testid="soil-depth-select"
                          value={soilDepth}
                          onChange={(e) => setSoilDepth(e.target.value)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        >
                          {SOIL_DEPTHS.map((d) => <option key={d} value={d}>{d}</option>)}
                        </select>
                      </label>
                      {soilTj?.available && (
                        <Pill tone="ok">{soilTj.name_ar}{soilTj.unit ? ` · ${soilTj.unit}` : ''}</Pill>
                      )}
                    </div>

                    {/* حالة صادقة: المصدر غير مُهيّأ (available:false) ⇒ رسالة الخادم (لا بلاطة) */}
                    {soilTj && !soilTj.available && (
                      <div className="text-[11px]" data-testid="soil-unavailable" style={{ color: T.faint }}>
                        {soilTj.user_message || 'طبقة التربة غير متاحة — مصدر SoilGrids غير مُهيّأ.'}
                      </div>
                    )}

                    {/* أسطورة التربة (قيمة + لون) — من tilejson.legend حين الطبقة متاحة */}
                    {soilTj?.available && soilTj.legend && soilTj.legend.length > 0 && (
                      <div className="flex flex-wrap items-center gap-3" data-testid="soil-legend">
                        <span className="text-xs font-semibold" style={{ color: T.muted }}>مفتاح التربة</span>
                        {soilTj.legend.map((s, i) => (
                          <span key={`soil-legend-${i}`} className="inline-flex items-center gap-1 text-[11px]" style={{ color: T.faint }}>
                            <span style={{ width: 12, height: 12, borderRadius: 3, background: s.color, border: `1px solid ${T.line}`, display: 'inline-block' }} />
                            {s.value}
                          </span>
                        ))}
                      </div>
                    )}

                    {/* إخلاء المسؤوليّة الإلزاميّ — يُعرَض دوماً حين الطبقة مفعّلة (صدق صارم:
                        SoilGrids تقدير ~250م لإرشاد أخذ العيّنات فقط، لا بديل عن مختبر). */}
                    {soilTj?.disclaimer && (
                      <div
                        data-testid="soil-disclaimer"
                        className="text-[11px] rounded-lg px-2 py-1.5"
                        style={{ color: T.warn, background: 'rgba(234,179,8,.08)', border: `1px solid ${T.line}` }}
                      >
                        ⚠️ {soilTj.disclaimer}
                      </div>
                    )}
                  </div>
                )}

                {/* صفّ الدبابيس: التصنيف + المسح (يظهر في وضع الدبابيس أو حين توجد دبابيس)
                    — متاح في كِلا المحرّكين. */}
                {(pinMode || pins.length > 0) && (
                  <div className="flex flex-wrap items-center gap-2 mt-3 pt-3" style={{ borderTop: `1px solid ${T.line}` }}>
                    <span className="text-xs font-semibold" style={{ color: T.muted }}>تصنيف الدبّوس</span>
                    <select
                      value={pinCategory} onChange={(e) => setPinCategory(e.target.value)}
                      className="px-2 py-1 rounded-lg text-xs"
                      style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                    >
                      {PIN_CATEGORIES.map((c) => <option key={c} value={c}>{c}</option>)}
                    </select>
                    <Pill tone="info">{pins.length} دبّوس</Pill>
                    {pins.length > 0 && (
                      <button
                        type="button" onClick={handleClearPins}
                        className="inline-flex items-center gap-1 text-xs px-2 py-1 rounded-lg"
                        style={{ color: T.danger, border: `1px solid ${T.line}` }}
                      >
                        <Trash2 className="w-3 h-3" /> مسح الدبابيس
                      </button>
                    )}
                    <span className="text-[11px]" style={{ color: T.faint }}>
                      (تُحفَظ على الخادم وتبقى عبر الجلسات؛ «مسح» يزيل غير المحفوظ فقط)
                    </span>
                  </div>
                )}

                {legacyDrawingCount > 0 && <div role="status" className="mt-3 text-sm text-amber-300">
                  توجد {legacyDrawingCount} عملية رسم محفوظة محليًا من نسخة سابقة. لن تُرسَل تلقائيًا لأنّ صاحبها غير معروف؛ أعد رسمها إن كانت لك.
                  <button type="button" className="mr-2 underline" onClick={() => { discardLegacyUnscopedDrawingData(); setLegacyDrawingCount(0); }}>تجاهلها</button>
                </div>}
                {drawingReadError && <div role="alert" className="mt-3 text-sm text-amber-300">{drawingReadError}<button type="button" onClick={() => setDrawingRevision((n) => n + 1)} className="mr-2 underline">إعادة المحاولة</button></div>}
                {fieldId && serverPins.length > 0 && (
                  <PinInspectionTask key={`${tenantId}-${fieldId}`} field={fieldId} pins={serverPins}
                    tenant={tenantId ?? UNAUTH_TENANT_KEY} role={user?.role} />
                )}

                {zoneDesigner && (
                  <div data-testid="zone-designer-panel" className="mt-3 pt-3 space-y-2" style={{ borderTop: `1px solid ${T.line}` }}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs font-semibold" style={{ color: T.muted }}>مناطق الإدارة والوصفات</span>
                      <Pill tone="info">{zonePersisted.filter((f) => !isDrawingPendingSync(f)).length} محفوظة بالخادم</Pill><Pill tone="warn">{zonePersisted.filter(isDrawingPendingSync).length} محلية بانتظار المزامنة</Pill>
                      <Pill tone={activeIndicator ? 'ok' : 'warn'}>{activeIndicator ? `مصدر: ${activeIndicator.toUpperCase()}` : 'بلا طبقة مصدر'}</Pill>
                      <Pill tone={selectedActiveSeasonId ? 'ok' : 'warn'}>{{ asking: 'جارٍ التحقق من الموسم', known: 'مربوطة بالموسم', unsure: 'الموسم غير مؤكَّد', none: 'لا موسم نشط' }[seasonLink]}</Pill>
                      <button
                        type="button" onClick={handleCreateZoneFromField} disabled={!fieldEditAllowed || zoneSyncBusy}
                        data-testid="btn-create-zone-from-field"
                        className="inline-flex items-center gap-1 text-xs px-2 py-1 rounded-lg disabled:opacity-60"
                        style={{ color: T.ok, border: `1px solid ${T.line}` }}
                      >
                        حفظ Zone من حدود الحقل
                      </button>
                    </div>
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                      <label className="text-[11px] grid gap-1" style={{ color: T.muted }}>
                        النوع
                        <select
                          value={zoneKind}
                          onChange={(e) => setZoneKind(e.target.value as AgriculturalZoneKind)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        >
                          <option value="management-zone">منطقة إدارة</option>
                          <option value="prescription-zone">منطقة وصفة</option>
                          <option value="exclusion-zone">منطقة استبعاد</option>
                        </select>
                      </label>
                      <NumberField label="معدل الوصفة" value={zoneRate} min={0} max={5000} step={5} onChange={setZoneRate} />
                      <label className="text-[11px] grid gap-1" style={{ color: T.muted }}>
                        وحدة المعدل
                        <input
                          value={zoneRateUnit}
                          onChange={(e) => setZoneRateUnit(e.target.value)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                        />
                      </label>
                      <div className="text-[11px] flex items-end" style={{ color: T.faint }}>
                        v40 يستخدم حدود الحقل كـ Zone أولية؛ التحرير/التقسيم التفصيلي لاحقاً عبر Geoman.
                      </div>
                    </div>
                  </div>
                )}

                {canDesignPivot && (pivotDesigner || fieldPivotDrafts.length > 0) && (
                  <div data-testid="pivot-designer-panel" className="mt-3 pt-3 space-y-2" style={{ borderTop: `1px solid ${T.line}` }}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-xs font-semibold" style={{ color: T.muted }}>مصمّم الريّ المحوريّ</span>
                      <span role="status"><Pill tone="info">{fieldPivotDrafts.length + pivotPersisted.length} تصميم</Pill></span>
                      {pivotDesigner && <span className="text-[11px]" style={{ color: T.faint }}>انقر على الخريطة لاختيار مركز المحوري</span>}
                      <Pill tone={selectedActiveSeasonId ? 'ok' : 'warn'}>{{ asking: 'جارٍ التحقق من الموسم', known: 'مربوط بالموسم', unsure: 'الموسم غير مؤكَّد', none: 'لا موسم نشط' }[seasonLink]}</Pill>
                      {fieldPivotDrafts.length > 0 && (
                        <>
                          <button
                            type="button" onClick={handleSavePivotDrafts} disabled={!fieldEditAllowed || pivotSyncBusy}
                            data-testid="btn-save-pivot-drafts"
                            className="inline-flex items-center gap-1 text-xs px-2 py-1 rounded-lg disabled:opacity-60"
                            style={{ color: T.ok, border: `1px solid ${T.line}` }}
                          >
                            حفظ Pivot
                          </button>
                          <button
                            type="button" onClick={handleClearPivotDrafts} disabled={pivotSyncBusy}
                            data-testid="btn-clear-pivot-drafts"
                            className="inline-flex items-center gap-1 text-xs px-2 py-1 rounded-lg disabled:opacity-60"
                            style={{ color: T.danger, border: `1px solid ${T.line}` }}
                          >
                            <Trash2 className="w-3 h-3" /> مسح تصاميم Pivot
                          </button>
                        </>
                      )}
                    </div>
                    <div className="grid grid-cols-2 md:grid-cols-5 gap-2">
                      <NumberField label="نصف القطر م" value={pivotRadiusM} min={30} max={2500} step={10} onChange={setPivotRadiusM} />
                      <NumberField label="زاوية البداية" value={pivotStartAngleDeg} min={0} max={359} step={5} onChange={setPivotStartAngleDeg} />
                      <NumberField label="زاوية النهاية" value={pivotEndAngleDeg} min={0} max={360} step={5} onChange={setPivotEndAngleDeg} />
                      <NumberField label="الحلقات" value={pivotRingCount} min={1} max={24} step={1} onChange={setPivotRingCount} />
                      <NumberField label="الأذرع" value={pivotSpanCount} min={1} max={64} step={1} onChange={setPivotSpanCount} />
                    </div>
                    <div className="text-[11px]" style={{ color: pivotSummary.valid ? T.muted : T.danger }}>
                      المساحة التقريبية {pivotSummary.areaHa.toFixed(2)} هـ · القطاع {Math.round(pivotSummary.sweepDeg)}° · المحيط القوسي {Math.round(pivotSummary.circumferenceM)} م
                      {!pivotSummary.valid ? ` · مشاكل: ${pivotSummary.issues.join(', ')}` : ''}
                    </div>
                  </div>
                )}
              </Card>
            )}

            {/* الخريطة */}
            <MapCanvasBoundary
              mode={mode === '3d' ? 'terrain3d' : compare ? 'compare' : showGL ? 'maplibre' : 'leaflet'}
              fieldId={fieldId}
              indicatorId={indicatorActive}
              hasGeometry={Boolean(selected?.geometry)}
            >
            {mode === '3d' ? (
              <Suspense fallback={<LoadingState message="جارٍ تحميل وضع التضاريس…" />}>
                <TerrainView3D
                  fieldId={selected?.id}
                  fieldName={selected?.name}
                  elevationM={detailQ.data?.elevation_m ?? null}
                  slopePct={detailQ.data?.slope_pct ?? null}
                  aspect={detailQ.data?.aspect ?? null}
                  devices={devices}
                />
              </Suspense>
            ) : compare ? (
              <Card pad={12}>
                <SectionLabel>مقارنة الطبقات (جنباً لجنب)</SectionLabel>
                {compareMode === 'dates' ? (
                  <>
                    {/* مقارنة زمنيّة: نفس المؤشّر (leftLayer) بين تاريخَين مخزَّنَين مختلفَين.
                        كلّ لوحة تُمرَّر تاريخها الخاصّ إلى CompareMap (يسار=المختار، يمين=compareRightDate). */}
                    <SideBySide
                      leftLabel={
                        <select
                          value={selectedImageryDate}
                          onChange={(e) => handleSelectImageryTimelineItem(e.target.value)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                          aria-label="تاريخ اللوحة اليسرى"
                          data-testid="compare-left-date"
                        >
                          <option value="latest">الأحدث</option>
                          {compareDates.map((d) => (
                            <option key={d.date} value={d.date}>{d.date}{dateHasPersistedCog(leftLayer, d.date, storedImageryDates) ? ' · جاهز' : ''}</option>
                          ))}
                        </select>
                      }
                      rightLabel={
                        <select
                          value={compareRightDate}
                          onChange={(e) => setCompareRightDate(e.target.value)}
                          className="px-2 py-1 rounded-lg text-xs"
                          style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
                          aria-label="تاريخ اللوحة اليمنى"
                          data-testid="compare-right-date"
                        >
                          <option value="latest">الأحدث</option>
                          {compareDates.map((d) => (
                            <option key={d.date} value={d.date}>{d.date}{dateHasPersistedCog(leftLayer, d.date, storedImageryDates) ? ' · جاهز' : ''}</option>
                          ))}
                        </select>
                      }
                      left={<CompareMap fields={fields} selectedId={fieldId} basemapId={basemapId} indicatorId={leftLayer} opacity={opacity} imageryTs={imageryTs} imageryDate={selectedImageryDate === 'latest' ? null : selectedImageryDate} preferPersistedCog={dateHasPersistedCog(leftLayer, selectedImageryDate, storedImageryDates)} tenantId={tenantId} />}
                      right={<CompareMap fields={fields} selectedId={fieldId} basemapId={basemapId} indicatorId={leftLayer} opacity={opacity} imageryTs={imageryTs} imageryDate={compareRightDate === 'latest' ? null : compareRightDate} preferPersistedCog={dateHasPersistedCog(leftLayer, compareRightDate, storedImageryDates)} tenantId={tenantId} />}
                    />
                    <div className="text-[11px] mt-2" style={{ color: T.muted }}>
                      نفس المؤشّر ({LAYER_LEGEND[leftLayer]?.short ?? leftLayer}) بين تاريخَين مخزَّنَين — مقارنة زمنيّة حقيقيّة (للعرض فقط).
                    </div>
                  </>
                ) : (
                  <>
                    <SideBySide
                      leftLabel={<LayerSwitcher layers={INDICATOR_LAYERS.map((l) => ({ id: l.id, label: LAYER_LEGEND[l.id]?.short ?? l.label }))} active={leftLayer} onChange={setLeftLayer} />}
                      rightLabel={<LayerSwitcher layers={INDICATOR_LAYERS.map((l) => ({ id: l.id, label: LAYER_LEGEND[l.id]?.short ?? l.label }))} active={rightLayer} onChange={setRightLayer} />}
                      left={<CompareMap fields={fields} selectedId={fieldId} basemapId={basemapId} indicatorId={leftLayer} opacity={opacity} imageryTs={imageryTs} imageryDate={selectedImageryDate === 'latest' ? null : selectedImageryDate} preferPersistedCog={dateHasPersistedCog(leftLayer, selectedImageryDate, storedImageryDates)} tenantId={tenantId} />}
                      right={<CompareMap fields={fields} selectedId={fieldId} basemapId={basemapId} indicatorId={rightLayer} opacity={opacity} imageryTs={imageryTs} imageryDate={selectedImageryDate === 'latest' ? null : selectedImageryDate} preferPersistedCog={dateHasPersistedCog(rightLayer, selectedImageryDate, storedImageryDates)} tenantId={tenantId} />}
                    />
                    <div className="text-[11px] mt-2" style={{ color: T.muted }}>
                      طبقتان حقيقيّتان لنفس الحقل والتاريخ المختار — للموازنة البصريّة.
                    </div>
                  </>
                )}
              </Card>
            ) : (
              <div style={{ position: 'relative' }}>
                {showGL ? (
                  // محرّك MapLibre GL (WebGL) — المرحلة 2ب: تكافؤ مزايا Leaflet
                  // (رسم/قياس Terra Draw + دبابيس + تراكبات). مقسوم بالكود (lazy).
                  <Suspense fallback={<LoadingState message="جارٍ تحميل محرّك MapLibre GL…" />}>
                    <HubMapGL
                      onUnavailable={() => setGlUnavailable(true)}
                      key={`gl-${restoreKey}`}
                      fields={fields}
                      selectedId={fieldId}
                      onSelect={setFieldId}
                      basemapId={basemapId}
                      indicatorId={indicatorActive}
                      indicatorOpacity={opacity}
                      drawTools={drawTools}
                      pinMode={pinMode && pinAllowed}
                      pins={pins}
                      onAddPin={handleAddPin}
                      alertMarkers={showAlerts ? alertMarkers : []}
                      deviceMarkers={showDevices ? deviceMarkers : []}
                      weatherMarker={showWeather ? weatherMarker : null}
                      operationalMarkers={operationalMarkers}
                      initialView={initialMapView}
                      onViewChange={handleViewChange}
                      imageryTs={imageryTs}
                      imageryDate={selectedImageryDate === 'latest' ? null : selectedImageryDate}
                      preferPersistedCog={selectedDateHasCog}
                      tenantId={tenantId}
                      pivotDesignerEnabled={pivotDesigner && canDesignPivot}
                      onAddPivotDraft={handleAddPivotDraft}
                      pivotDrafts={mapDrawings}
                      hillshadeTilesUrl={hillshadeTilesUrl}
                      slopeTilesUrl={slopeTilesUrl}
                      soilTilesUrl={soilTilesUrl}
                      soilSamplePoints={showSoilSamples ? soilSamplePoints : []}
                      contours={showContours ? contoursData : null}
                    />
                  </Suspense>
                ) : (
                  <HubMap
                    key={`leaflet-${restoreKey}`}
                    fields={fields}
                    selectedId={fieldId}
                    onSelect={setFieldId}
                    basemapId={basemapId}
                    indicatorId={indicatorActive}
                    indicatorOpacity={opacity}
                    drawTools={drawTools}
                    pinMode={pinMode && pinAllowed}
                    pins={pins}
                    onAddPin={handleAddPin}
                    alertMarkers={showAlerts ? alertMarkers : []}
                    deviceMarkers={showDevices ? deviceMarkers : []}
                    weatherMarker={showWeather ? weatherMarker : null}
                    operationalMarkers={operationalMarkers}
                    initialView={initialMapView}
                    onViewChange={handleViewChange}
                    imageryTs={imageryTs}
                    imageryDate={selectedImageryDate === 'latest' ? null : selectedImageryDate}
                    preferPersistedCog={selectedDateHasCog}
                    tenantId={tenantId}
                    hillshadeTilesUrl={hillshadeTilesUrl}
                    slopeTilesUrl={slopeTilesUrl}
                    terrainOpacity={opacity}
                    soilTilesUrl={soilTilesUrl}
                    soilOpacity={opacity}
                    soilSamplePoints={showSoilSamples ? soilSamplePoints : []}
                    contours={showContours ? contoursData : null}
                    pivotDesignerEnabled={pivotDesigner && canDesignPivot}
                    onAddPivotDraft={handleAddPivotDraft}
                    pivotDrafts={mapDrawings}
                  />
                )}
                {/* أسطورة المقياس العموديّة الموحَّدة (يمين الخريطة) — تظهر فقط عند
                    تفعيل مؤشّر مُلوَّن (لا فوق صورة الحقل المجرّدة). نفس مكوّن ونمط
                    FieldIndicatorMap، بنطاقات مطابقة لتصيير raster. */}
                {indicatorActive && indicatorActive !== RAW_IMAGERY_INDEX_ID && (() => {
                  const [vmin, vmax, invert] = INDEX_DOMAIN[indicatorActive] ?? [-0.2, 0.9, false];
                  return (
                    <div style={{ position: 'absolute', top: '50%', insetInlineEnd: 12, transform: 'translateY(-50%)', zIndex: 600, pointerEvents: 'none' }}>
                      <MapIndicatorLegend index={indicatorActive} vmin={vmin} vmax={vmax} invert={invert} />
                    </div>
                  );
                })()}
              </div>
            )}
            </MapCanvasBoundary>
            <Card pad={12}>
              <div className="flex flex-wrap items-center justify-between gap-2" data-testid="map-data-status">
                <div>
                  <div className="text-xs font-semibold" style={{ color: T.muted }}>حالة بيانات الخريطة</div>
                  <div className="text-sm font-bold" style={{ color: mapDataStatus.tone === 'ok' ? '#34d399' : mapDataStatus.tone === 'warn' ? '#fbbf24' : T.ink }}>{mapDataStatus.label}</div>
                  <div className="text-[11px] mt-0.5" style={{ color: T.faint }}>{mapDataStatus.hint}</div>
                </div>
                <div className="flex items-center gap-2 text-[11px]" style={{ color: T.muted }}>
                  <span>المحرك: {showGL ? 'MapLibre GL' : 'Leaflet'}</span>
                  {selected && <span>· الحقل: {selected.name}</span>}
                  {indicatorActive && <span>· الطبقة: {LAYER_LEGEND[indicatorActive]?.short ?? indicatorActive}</span>}
                </div>
              </div>
            </Card>

            {indicatorActive === RAW_IMAGERY_INDEX_ID && trueColorRuntime.state !== 'ready' && (
              <Card pad={10}>
                <div dir="rtl" data-testid="truecolor-runtime-readiness" className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="text-xs font-bold" style={{ color: trueColorRuntime.state === 'checking' ? '#93c5fd' : '#fbbf24' }}>
                      تحقق صورة الحقل الخام
                    </div>
                    <div className="text-[11px] mt-1" style={{ color: T.faint }}>{trueColorRuntime.message}</div>
                  </div>
                  <button
                    type="button"
                    onClick={() => handlePrepareTwoYearImagery(24)}
                    disabled={historicalBackfillBusy || !selected?.geometry}
                    className="px-2 py-1 rounded-lg text-xs font-semibold disabled:opacity-60 disabled:cursor-not-allowed"
                    style={{ background: historicalBackfillBusy ? '#475569' : '#854d0e', border: '1px solid #f59e0b66', color: '#fff7ed' }}
                    data-testid="truecolor-backfill-cta"
                  >
                    {historicalBackfillBusy ? 'جارٍ التجهيز…' : 'تجهيز صورة TrueColor'}
                  </button>
                </div>
              </Card>
            )}



            <div className="text-[11px]" style={{ color: T.muted }}>
              السطح الموحّد «الحقول والخريطة» — بلاطات <code>/raster</code> الحقيقيّة فوق حدود <code>/fields</code>.
              أدوات القياس من turf، وتُحفظ دبابيس التفتيش على الخادم مربوطةً بالحقل المحدَّد.
            </div>
          </div>
        </div>
      )}

      {/* FieldView Smart Deck — أفضل إجراء تالٍ للحقل النشط (صور/استكشاف/عمليّات/سجلّ/سياق).
          يظهر فقط عند وجود حقل نشط؛ العدّادات غير المتاحة تُترَك undefined فتسقط البطاقة
          إلى اقتراح صادق بدل رقم ملفَّق. الأزرار موصولة بأفعال MapHub الحقيقيّة فقط. */}
      {selected && (
        <div className="mb-3 inline-flex items-center gap-1 rounded-xl p-0.5" style={{ background: T.card, border: `1px solid ${T.line}` }} data-testid="fieldview-mode-toggle">
          {(['farmer', 'expert'] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => setFieldModePersist(m)}
              className="px-3 py-1 rounded-lg text-xs font-bold"
              style={{ background: fieldMode === m ? '#14532d' : 'transparent', color: fieldMode === m ? '#bbf7d0' : T.muted }}
              aria-pressed={fieldMode === m}
            >
              {m === 'farmer' ? 'وضع الفلاح' : 'وضع الخبير'}
            </button>
          ))}
        </div>
      )}

      {selected && (
        <Suspense fallback={<LoadingState message="جارٍ تحميل مؤشرات الحقل…" />}>
          <FarmerMetricsCard {...farmerMetricsInput} />
        </Suspense>
      )}

      {selected && <FieldWaterBrainCard {...waterBrainInput} />}

      {selected && (
        <FieldHealthReportCard
          fieldId={fieldId}
          fieldName={selected.name}
          crop={selected.crop}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          imageryDates={availableImageryDates}
          activeAlertsCount={operations.activeAlerts}
          openTasksCount={operations.openTasks}
          equipmentCount={operations.equipment?.total}
          weatherReady={!!weatherQ.data?.current}
          agentContextReady={!!fieldId}
          routeFieldIsInvalid={routeFieldIsInvalid}
          storedFieldIsInvalid={storedFieldIsInvalid}
          selectionReason={selectionReason}
        />
      )}

      {/* طبقة الأهداف (Field Objective Engine): تحوّل FieldView من «أداة تعرض بيانات» إلى
          «متعاون يحقّق هدفاً» — نيّة ⇒ خطّة (فحص→تفسير→إجراء→مراجعة) مربوطة بأدلّة حقيقيّة،
          تمنع التوصية حتّى اكتمال الدليل، وتحوّلها إلى مهمّة قابلة للمتابعة بدورة حياة صريحة. */}
      {selected && fieldMode === 'expert' && (
        <FieldObjectivePanel
          contextKey={fieldId}
          availability={objectiveAvailability}
          onCreateTask={(objectiveId) => {
            // مسار المهمّة الحيّ الوحيد في MapHub: فتح وضع تثبيت دليل ميدانيّ لكشف الإجهاد.
            // نعيد false لأيّ هدف لا نملك له مسار تنفيذ حيّ هنا حتّى لا تتقدّم دورة الحياة كذباً.
            if (objectiveId === 'diagnose_field_stress') {
              setPinMode(true); setCompare(false); setDrawTools(false); setPivotDesigner(false); setZoneDesigner(false);
              return true;
            }
            return false;
          }}
        />
      )}

      {/* التقويم الزراعيّ اليمنيّ (display_only — سياق تراثيّ لا يدخل القرار): المنزلة
          القمريّة + الشهر الحميريّ + أمثال المنزلة + نافذة زراعة محصول الحقل. كان
          backend كاملاً (calendars/proverbs) بلا أيّ قارئ — التميّز المحلّيّ لساهول. */}
      {selected && <YemeniCalendarCard cropLabel={selected.crop} />}

      {selected && fieldMode === 'expert' && (
        <FieldViewInsightStrip
          fieldId={fieldId}
          fieldName={selected.name}
          crop={selected.crop}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          imageryDates={availableImageryDates}
          activeAlertsCount={operations.activeAlerts}
          openTasksCount={operations.openTasks}
          equipmentCount={operations.equipment?.total}
          weatherReady={!!weatherQ.data?.current}
          agentContextReady={!!fieldId}
          routeFieldIsInvalid={routeFieldIsInvalid}
          storedFieldIsInvalid={storedFieldIsInvalid}
          selectionReason={selectionReason}
          onBackfill={mutateAllowed ? handlePrepareTwoYearImagery : undefined}
          onOpenTimeline={() => { setSettingsOpen(true); setShowImageryTimeline(true); }}
          onShowAlerts={() => setShowAlerts(true)}
          onShowTasks={openFieldTasks}
        />
      )}

      {selected && fieldMode === 'expert' && (
        <ZoneVraEntryCard
          hasField={!!fieldId}
          imageryReadyCount={imageryReadyCount}
          prescriptionCount={prescriptionsQ.data?.total ?? 0}
          onOpenZones={fieldEditAllowed ? () => { setZoneDesigner(true); setShowPivots(true); setPivotDesigner(false); setPinMode(false); setDrawTools(false); setCompare(false); } : undefined}
        />
      )}

      {selected && fieldMode === 'expert' && (
        <OperationsCenterCard
          snapshot={operations}
          tasksLoading={tasksQ.isPending}
          onOpenTasks={openFieldTasks}
          onOpenAlerts={() => setShowAlerts(true)}
        />
      )}

      {selected && fieldMode === 'expert' && drawingOwnerScope && (
        <Suspense fallback={<LoadingState message="جارٍ تحميل تصميم التسوية…" />}>
          <LevellingDesignCard
            key={JSON.stringify([drawingOwnerScope, selected.id, selected.geometry])}
            fieldId={selected.id}
            authScope={drawingOwnerScope}
          />
        </Suspense>
      )}

      {selected && fieldMode === 'expert' && drawingOwnerScope && (
        <FieldEconomicsCard
          key={JSON.stringify(['economics', drawingOwnerScope, selected.id, activeSeasonId, selected.area])}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          irrigationMm={seasonWaterMm}
          irrigationPeriod={waterPeriod}
        />
      )}

      {selected && fieldMode === 'expert' && drawingOwnerScope && (
        <PumpingCostScenarioCard
          key={JSON.stringify(['pumping-cost', drawingOwnerScope, selected.id, lifecycleMpcSeasonId, selected.area])}
          authScope={drawingOwnerScope}
          fieldId={selected.id}
          activeSeasonId={lifecycleMpcSeasonId}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
        />
      )}

      {/* ربحيّة الموسم من السجلّ الفعليّ (farm-ledger) — أرقام مُخزَّنة لا تقدير، بعكس البطاقة أعلاه. */}
      {selected && fieldMode === 'expert' && (
        <SeasonProfitabilityCard
          hasSeason={!!activeSeasonId}
          seasonId={activeSeasonId}
          profitability={profitabilityData}
          summary={ledgerSummaryData}
          variance={varianceData}
          economicState={economicStateData}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          loading={profitabilityQ.isLoading || ledgerSummaryQ.isLoading}
          readFailed={financialReadFailed}
          currencies={seasonCurrencies}
          currency={reportCurrency}
          onCurrencyChange={(c) => setLedgerCurrency({ season: activeSeasonId, currency: c, currencies: seasonCurrencies })}
        />
      )}

      {/* إدخال السجلّ الماليّ (عمليّة/موازنة/إيراد): يكتمل به قوس الربحيّة إدخالاً —
          كانت نقاط POST بلا واجهة (الإدخال API فقط). للخبير المخوَّل بالتعديل فقط. */}
      {selected && fieldMode === 'expert' && mutateAllowed && (
        <LedgerEntryCard
          fieldId={fieldId ?? null}
          seasonId={activeSeasonId}
          todayIso={new Date().toISOString().slice(0, 10)}
          enabled={expertMode}
        />
      )}

      {selected && fieldMode === 'expert' && (
        <FieldScoutingCard
          crop={selected.crop}
          issues={scoutingQ.data?.issues ?? []}
          loading={scoutingQ.isLoading}
          onLogEvidence={() => { setPinMode(true); setCompare(false); setDrawTools(false); setPivotDesigner(false); setZoneDesigner(false); }}
        />
      )}

      {selected && fieldMode === 'expert' && tenantId && deleteScope && !auth.isDemoMode &&
        import.meta.env.VITE_SCI_WHEAT_FIELD_ID === selected.id && !seasonsQ.isError && !seasonsQ.isPlaceholderData && (
        <Suspense fallback={null}>
          <ScientificPanel key={JSON.stringify([deleteScope, selected.id])}
            fieldId={selected.id} tenantId={tenantId} fieldName={selected.name}
            seasons={seasonsQ.data ?? []} devices={devicesQ.isError ? undefined : devices}
            phenology={phenologyQ.isError ? null : phenologyQ.data}
            nitrogen={nRecQ.isError ? null : nRecQ.data} />
        </Suspense>
      )}

      {selected && fieldMode === 'expert' && (
        <SeasonCommandCard
          phenology={phenologyQ.data ?? null}
          stageAction={stageActionsQ.data?.available ? (stageActionsQ.data.suggestions?.[0]?.action_ar ?? null) : null}
          loading={phenologyQ.isLoading}
        />
      )}

      {/* بطاقة المحصول: تعكس المعرفة المرجعيّة المُخزَّنة (crop-cards YAML — Kc/ملوحة/GDD/
          أصناف يمنيّة) على محصول الحقل النشط — كانت قدرة خلفيّة يتيمة عن الواجهة. */}
      {selected && fieldMode === 'expert' && (
        <CropKnowledgeCard
          key={JSON.stringify(['crop-knowledge', drawingOwnerScope, selected.id, selected.crop, selectedActiveSeasonId])}
          cropLabel={selected.crop}
          sowingDate={activeSeason?.sowing_date ?? null}
          enabled={expertMode}
        />
      )}

      {selected && fieldMode === 'expert' && (
        <TraceabilityCard
          fieldName={selected.name}
          crop={selected.crop}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          season={activeSeason}
          completedOps={completedOps}
          irrigationMm={seasonWaterMm}
          irrigationPeriod={waterPeriod}
          prescriptionCount={seasonPrescriptionCount(fieldId,
            seasonsQ.isError || seasonsQ.isPlaceholderData ? null : activeSeason,
            prescriptionsQ.isError || prescriptionsQ.isPlaceholderData ? null : prescriptionsQ.data)}
        />
      )}

      {/* بطاقة المعرفة الزراعيّة: الإكثار المناسب للمحصول + ممارسات ما بعد الحصاد +
          (للبنّ فقط) دليل/أصناف/آفات البنّ اليمنيّ — كانت طبقة خلفيّة يتيمة. */}
      {selected && fieldMode === 'expert' && (
        <AgroKnowledgeCard cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* حاسبات قياس حقليّة (إنبات · تخزين بذور · عمق بذر · رطوبة حبوب · ارتفاع البنّ)
          — من قياسات المستخدم الفعليّة فقط، لا افتراضات. */}
      {selected && fieldMode === 'expert' && (
        <AgroCalculatorsCard key={selected.id} cropLabel={selected.crop} />
      )}
      {selected && fieldMode === 'expert' && drawingOwnerScope && !detailQ.isPlaceholderData && !detailQ.isError && (
        <SowingDepthZonesCard
          key={JSON.stringify([drawingOwnerScope, selected.id, selectedActiveSeasonId, drawingRevision])}
          fieldId={selected.id}
          seasonId={selectedActiveSeasonId}
          scope={drawingOwnerScope}
        />
      )}

      {/* منضدة التشخيص الحقليّ: أعراض ⇒ مرشّحون مرتّبون (تشخيص أوّليّ لا قاطع) +
          خطط IPM المتدرّجة (الكيميائيّ ملاذ أخير) + تقييم ملوحة FAO من قياسات المستخدم. */}
      {selected && fieldMode === 'expert' && (
        <DiagnosticsCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* حوكمة التربة: الحلقة المغلقة الكنسيّة (soil-service P4) — مستوى الأدلّة وبوّابة
          الجودة والاستخدامات المحجوبة وعدّادات التنفيذ/التحقّق/التعلّم. قراءة فقط. */}
      {selected && fieldMode === 'expert' && (
        <SoilGovernanceCard fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* شفافيّة متحكّم الريّ الهرميّ (MPC) — قدرات مُنمذَجة/مُؤجَّلة + توصية-فقط. قراءة فقط. */}
      {selected && fieldMode === 'expert' && (
        <MpcGovernanceCard enabled={expertMode} />
      )}

      {/* سيناريوهات «ماذا لو؟»: حرارة/مطر/تاريخ زراعة/توأم ماء — محاكاة افتراضات
          المستخدم، الخادم يعلن أنّها ليست تنبّؤاً معايَراً والإخلاء يُعرَض بارزاً. */}
      {selected && fieldMode === 'expert' && (
        <WhatIfScenariosCard
          key={JSON.stringify(['what-if', drawingOwnerScope, selected.id, selected.crop, selectedActiveSeasonId])}
          economicsEnabled={integrationsQ.data?.links.economics === true}
          fieldId={fieldId ?? null}
          cropLabel={selected.crop}
          areaHa={typeof selected.area === 'number' ? selected.area : null}
          enabled={expertMode}
        />
      )}

      {/* «ماذا أزرع؟»: اقتراح الدورة الزراعيّة + ملاءمة الشهر — planting/rotation
          كانت بلا مسار عمليّ في الواجهة. أحكام الخادم تُعرَض لا يُعاد الحكم. */}
      {selected && fieldMode === 'expert' && (
        <PlantingAdvisorCard
          key={JSON.stringify(['planting-advisor', drawingOwnerScope, selected.id, selected.crop, selectedActiveSeasonId])}
          fieldId={selected.id}
          farmId={!detailQ.isPlaceholderData && !detailQ.isError && detailQ.data?.field_id === selected.id
            ? detailQ.data.farm_id : null}
          cropLabel={selected.crop}
          enabled={expertMode}
        />
      )}

      {/* مخاطر المناخ والماء: حساسيّة المراحل المائيّة (FAO-56) + نوافذ المخاطر الموسميّة
          وساعات البرودة (إقليم يختاره المستخدم) + المناطق المشابهة — كانت بلا قارئ. */}
      {selected && fieldMode === 'expert' && (
        <ClimateRiskCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* حصاد المياه وطريقة الريّ: إمكانات حصاد المطر (من قياس المستخدم) + الطرق
          التراثيّة اليمنيّة ودليلها + ملامح طرق الريّ FAO — كان backend بلا قارئ. */}
      {selected && fieldMode === 'expert' && (
        <WaterHarvestingCard cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* مساعدات قرار الريّ والعيّنات: ثقة القراءة/التوصية + قرار رطوبة RWC +
          الإجمالي المسحوب + مراجع العيّنة — نقاط P0/P1 كانت بلا قارئ واجهة. */}
      {selected && fieldMode === 'expert' && (
        <IrrigationDecisionAidsCard cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* مرشَّح توصية الريّ الواعي بالاستنزاف (WS-D.2): POST
          /api/v1/fields/{id}/irrigation-recommendation — توصية مرشَّحة لا مُنفَّذة
          (الملكيّة لخدمة القرار)؛ يعالج insufficient_data/inconsistent_state بصدق. */}
      {selected && fieldMode === 'expert' && (
        <IrrigationDecisionCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* سلامة المدخلات ومعرفة المحاصيل: فحص كيميائيّ (حكم الخادم حرفيّاً) + تقويم
          الزراعة + آفات التخزين + عالية القيمة/المتخصّصة ومرشّحو الإدخال — P1 بلا قارئ. */}
      {selected && fieldMode === 'expert' && (
        <CropSafetyKnowledgeCard cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* التحليلات الزراعيّة-البيئيّة: مخاطر/دورة/دليل قرارات + سلسلة Kc (قراءة وحفظاً)
          + تغذية راجعة نبات-تربة + مقارنة مواسم + تصعيد + نسب أصل الحقل. */}
      {selected && fieldMode === 'expert' && (
        <AgroAnalyticsCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* عمليّات الماء والحقل: إجهاد/نصيحة متكاملة + ميزان FAO-56 + سيول واردة +
          تحليل ماء الريّ + تنبيهات/طبقات الطقس + خطّة 4R + إدامة النتيجة + geo-locate. */}
      {selected && fieldMode === 'expert' && (
        <WaterFieldOpsCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* المحاصيل المتخصّصة والتوقيت التراثيّ: عالية القيمة/متخصّصة/عطريّة/أعلاف + بطاقة
          الإدخال وملاءمة الحقل + تخطيط البستان واقتصاده + النجوم/التقويم الثقافيّ/الإقليميّ. */}
      {selected && fieldMode === 'expert' && (
        <SpecialtyCropsCard
          key={JSON.stringify(['specialty-crops', drawingOwnerScope, selected.id, selected.crop, selectedActiveSeasonId])} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* المديريّات والطقس والتهيئة: معرفة إقليميّة (نوافذ الآفات) + توصية موقع +
          ملخّص طقس الحقل وتحليلات السجلّ ودليل الزراعة + استبيان التهيئة. */}
      {selected && fieldMode === 'expert' && (
        <DistrictsWeatherCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* اتّساق البيانات والدورة وWOFOST والعمليّات: فحوص الاتّساق (ريّ + حداثة) +
          تقييم الدورة ومبادئها + إرشاد تكيّف WOFOST + تقرير العمليّات + توصية ريّ +
          الحالة التشغيليّة + تحسين المحفظة + التحقّق من الهندسة. */}
      {selected && fieldMode === 'expert' && (
        <AgronomyConsistencyCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* المعرفة الزراعيّة الاختصاصيّة (P3): ملاءمة المحاصيل + تركيب حالة (dry-run) +
          الإكثار الخضري والأصل + الأساليب + صمود الجفاف + تقييم البذار + العيّنات. */}
      {selected && fieldMode === 'expert' && (
        <CropPropagationCard
          key={JSON.stringify([drawingOwnerScope, user?.role, selected.id, selected.crop, selectedActiveSeasonId])}
          fieldId={fieldId ?? null}
          seasonId={strictlyActiveSeason?.season_id ?? null}
          expectedAuthScope={!auth.isDemoMode && selected.id === fieldId &&
            selectedActiveSeasonId === strictlyActiveSeason?.season_id ? deleteScope : null}
          cropLabel={
            strictlyActiveSeason
              ? (strictlyActiveSeason.crops?.length === 1 ? strictlyActiveSeason.crops[0] : null)
              : selected.crop || null
          }
          enabled={expertMode}
        />
      )}

      {/* عمليّات GIS الهندسيّة + التحكيم الزمني + محاكاة ماذا-لو + مخاطر المرحلة +
          إعادة البناء + رابط النَّسَب + تحليل التجارب (P3، خلف أعلام ميزات). */}
      {selected && fieldMode === 'expert' && (
        <Suspense fallback={<LoadingState message="جارٍ تحميل العمليات المكانية الزمنية…" />}>
          <GisTemporalOpsCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
        </Suspense>
      )}

      {/* التعلُّم والدليل (P3، إرشاديّ صرف): تفعيل التعلُّم · معايرة · مزج سابقة · عتبات ·
          تغذية راجعة · تظافر قرائن · بوّابة ثقة · تسجيل مشاهدة · طبقات · تغطية مؤشّرات. */}
      {selected && fieldMode === 'expert' && (
        <LearningEvidenceCard fieldId={fieldId ?? null} cropLabel={selected.crop} enabled={expertMode} />
      )}

      {/* مراجعة الحدود: تهديف ثقة حتميّ (يُخزَّن) + شبكة جوار — backend حوكمة الحدود
          كان أقوى من الواجهة (score/graph بلا قارئ). */}
      {selected && fieldMode === 'expert' && (
        <BoundaryReviewCard fieldId={fieldId ?? null} enabled={expertMode} mutateAllowed={mutateAllowed} />
      )}

      {/* بطاقة ذكاء الحقل الموحّدة (V65): تجمع أحدث مشهد/حالة المزوّدين/NDVI-تاريخيّ/
          العجز المائيّ/التنبيهات/الثقة في بطاقة واحدة، مع إظهار المفقود صراحةً. */}
      {selected && fieldMode === 'expert' && (
        <FieldIntelligenceCardView fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* بطاقة الرياح السائدة + المصدّات (V73-UI): من أين تأتي الرياح غالباً؟ وكيف أوجّه
          مصدّاً شجريّاً؟ من تاريخ NASA POWER — صدق: المحسوب بقيمته والمتعذّر بسببه. */}
      {selected && fieldMode === 'expert' && (
        <WindbreakCard fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* خطر انجراف الرشّ (V79-UI): الحقول المجاورة كمناطق حسّاسة + هل الرشّ ينجرف نحوها
          downwind من الريح السائدة — «لا ترشّ نحو X الآن». صدق: بلا ريح/جوار يُعلَن. */}
      {selected && fieldMode === 'expert' && (
        <DriftRiskCard fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* رسم أدلّة الحقل (V74-UI): أدلّة حاضرة بمصادرها + فجوات معرفة بأسبابها —
          يفسّر التوصية ويُثبت مصدر كلّ معلومة (يعيد استخدام استعلام analyze). */}
      {selected && fieldMode === 'expert' && (
        <EvidenceGraphCard fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* تاريخ الأدلّة (E1-UI): تطوّر الأدلّة/الفجوات/الثقة عبر اللقطات المحفوظة +
          أكثر الفجوات تكراراً عبر الحقول (تحليلات v149). صدق: بلا لقطات/تحليلات يُعلَن. */}
      {selected && fieldMode === 'expert' && (
        <EvidenceHistoryCard fieldId={fieldId ?? null} enabled={expertMode} />
      )}
      {/* بطاقة أدلّة الموسم (الحقيقة التشغيليّة الموحّدة field_season_state_projection) —
          تُعرَض عند وجود موسم نشط للحقل المحدَّد في وضع الخبير. */}
      {selected && fieldMode === 'expert' && activeSeasonId && (
        <SeasonEvidenceCard
          fieldId={fieldId ?? null}
          seasonId={activeSeasonId}
          enabled={expertMode}
        />
      )}

      {/* تتبّع الحصاد المُخزَّن: دفعات + سلسلة حيازة append-only + دفتر مدخلات —
          كان backend v65 كاملاً (harvest-lots/custody/input-traceability) بلا قارئ واجهة. */}
      {selected && fieldMode === 'expert' && (
        <HarvestTraceabilityCard
          fieldId={fieldId ?? null}
          seasonId={activeSeasonId}
          enabled={expertMode}
        />
      )}

      {/* P3: مقارنات طبقات جاهزة ذات معنى زراعيّ — تظهر في وضع المقارنة وتُوجّه المحرّك القائم. */}
      {compare && (
        <div className="mb-3 flex flex-wrap items-center gap-1.5" data-testid="compare-presets">
          {/* مبدّل نمط المقارنة: مؤشّران في تاريخ واحد ↔ مؤشّر واحد بين تاريخَين (مقارنة زمنيّة). */}
          <div className="flex items-center gap-1" data-testid="compare-mode-toggle">
            {(['indicators', 'dates'] as const).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => setCompareMode(m)}
                className="px-2 py-1 rounded-lg text-[11px] font-semibold border"
                style={{ borderColor: compareMode === m ? '#22c55e88' : T.line, color: T.ink, background: compareMode === m ? '#14532d' : T.card }}
              >
                {m === 'indicators' ? 'مؤشّران' : 'تاريخان'}
              </button>
            ))}
          </div>
          {compareMode === 'indicators' ? (
            <>
              <span className="text-[11px] font-bold" style={{ color: T.muted }}>مقارنات جاهزة:</span>
              {buildComparePresets(INDICATOR_LAYERS.map((l) => l.id)).map((p) => {
                const active = leftLayer === p.left && rightLayer === p.right;
                return (
                  <button
                    key={p.id}
                    type="button"
                    title={p.why}
                    onClick={() => { setLeftLayer(p.left); setRightLayer(p.right); }}
                    className="px-2 py-1 rounded-lg text-[11px] font-semibold border"
                    style={{ borderColor: active ? '#22c55e88' : T.line, color: T.ink, background: active ? '#14532d' : T.card }}
                  >
                    {p.label}
                  </button>
                );
              })}
            </>
          ) : (
            <div className="flex items-center gap-1.5" data-testid="compare-dates-indicator">
              <span className="text-[11px] font-bold" style={{ color: T.muted }}>المؤشّر:</span>
              <LayerSwitcher layers={INDICATOR_LAYERS.map((l) => ({ id: l.id, label: LAYER_LEGEND[l.id]?.short ?? l.label }))} active={leftLayer} onChange={setLeftLayer} />
              <span className="text-[11px]" style={{ color: T.muted }}>— قارِنه بين تاريخَين مخزَّنَين.</span>
            </div>
          )}
        </div>
      )}

      <div className="grid grid-cols-2 md:grid-cols-4 gap-2 mb-3" data-testid="maphub-summary">
        <SummaryStat label="إجمالي الحقول" value={String(fields.length)} />
        <SummaryStat label="المساحة الكلية" value={`${fieldSummary.totalArea.toFixed(1)} هـ`} />
        <SummaryStat label="محاصيل مختلفة" value={String(fieldSummary.cropCount)} />
        <SummaryStat label="حقول بهندسة" value={`${fieldSummary.withGeometry}/${fields.length}`} />
      </div>

      <RoleAwareMapSurface role={user?.role}>
        <FieldContextStrip
          fieldId={fieldId}
          fieldName={selected?.name ?? null}
          cropName={selected?.crop ?? null}
          activeSeasonId={activeSeasonId}
          activeLayerId={indicatorActive}
        />

        <PriorityQueuePanel fieldId={fieldId} />

        <MapActionPalette
          fieldId={fieldId}
          canMutate={mutateAllowed}
          canCreateField={fieldCreateAllowed}
          hasGeometry={Boolean(selected?.geometry)}
          hasActiveSeason={Boolean(strictlyActiveSeason)}
          hasAlerts={alertMarkers.length > 0}
          // UI-G2: CompareMap و3D لا يقبلان الدبابيس؛ الدخول من اللوحة يعود إلى الخريطة
          // التفاعليّة ثنائيّة الأبعاد ويُطفئ الأوضاع المتنافسة — كزرّ «دبابيس» في الشريط.
          onPinScouting={() => { setMode('2d'); setCompare(false); setPinMode(true); setDrawTools(false); setPivotDesigner(false); setZoneDesigner(false); }}
          onOpenTimeline={() => { setSettingsOpen(true); setShowImageryTimeline(true); }}
          onOpenAlerts={() => setShowAlerts(true)}
          onAddField={() => { setAddFieldTool(null); setShowAddField(true); }}
        />
      </RoleAwareMapSurface>

      {/* درج تفاصيل الحقل المنزلق */}
      <FieldDrawerShell fieldId={fieldId} open={detailOpen}>
        <FieldDetailDrawer
          fieldId={detailOpen ? fieldId : null}
          fieldName={selected?.name ?? ''}
          open={detailOpen}
          onClose={() => setDetailOpen(false)}
        />
      </FieldDrawerShell>

      {/* إنشاء/استيراد حقل داخل المركز */}
      {showAddField && fieldCreateAllowed && (
        <AddFieldWithMap
          onSave={handleSaveField}
          onImport={handleImportField}
          initialDrawTool={addFieldTool}
          onCancel={() => { setShowAddField(false); setAddFieldTool(null); }}
        />
      )}

      {/* أداة دمج/تقسيم الحقول (CRUD حقيقيّ مُتلِف — فحص الموسم النشط مسبقاً، أمانة صارمة).
          يستبدل الخادم الحقول ضمن معاملة واحدة بصلاحيّة FIELD_CREATE. */}
      {showSplitMerge && fieldCreateAllowed && (
        <FieldSplitMergeTool
          fields={fields}
          selectedId={fieldId}
          onClose={() => setShowSplitMerge(false)}
          refetch={refetch}
        />
      )}

      {deleteTargetCurrent && selected && (
        <div className="fixed inset-0 z-1200 flex items-center justify-center p-4" style={{ background: 'rgba(2,6,23,0.72)' }} role="dialog" aria-modal="true">
          <div className="w-full max-w-md rounded-2xl border p-4 shadow-2xl" style={{ background: T.card, borderColor: T.line }}>
            <div className="flex items-center gap-2 text-base font-bold" style={{ color: '#fecaca' }}>
              <Trash2 className="w-5 h-5" /> تأكيد حذف الحقل
            </div>
            <p className="mt-3 text-sm leading-6" style={{ color: T.ink }}>
              سيتم حذف الحقل <strong>{selected.name}</strong>. هذا الإجراء لا يمكن التراجع عنه من الواجهة.
            </p>
            <p className="mt-2 text-xs" style={{ color: T.faint }}>
              يرفض الخادم الحذف إذا كان الحقل مرتبطاً بموسم نشط أو لا تملك الصلاحية المناسبة.
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button type="button" onClick={() => setDeleteTarget(null)} className="rounded-lg px-3 py-2 text-xs font-semibold" style={{ background: T.card2, color: T.ink, border: `1px solid ${T.line}` }}>
                إلغاء
              </button>
              <button type="button" data-testid="confirm-delete-field" disabled={deleteBusy} onClick={handleDeleteSelectedField} className="inline-flex items-center gap-1 rounded-lg px-3 py-2 text-xs font-semibold" style={{ background: deleteBusy ? '#475569' : '#dc2626', color: '#fff' }}>
                <Trash2 className="w-3.5 h-3.5" /> {deleteBusy ? 'جارٍ الحذف…' : 'حذف نهائي'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}


export default function MapHub() {
  return (
    <MapHubShell>
      <MapHubCore />
    </MapHubShell>
  );
}


function NumberField({ label, value, min, max, step, onChange }: {
  label: string;
  value: number;
  min: number;
  max: number;
  step: number;
  onChange: (value: number) => void;
}) {
  return (
    <label className="text-[11px] font-semibold" style={{ color: T.muted }}>
      <span className="block mb-1">{label}</span>
      <input
        type="number"
        value={value}
        min={min}
        max={max}
        step={step}
        onChange={(e) => {
          const next = Number(e.target.value);
          if (Number.isFinite(next)) onChange(Math.max(min, Math.min(max, next)));
        }}
        className="w-full rounded-lg px-2 py-1 text-xs"
        style={{ background: T.card, border: `1px solid ${T.line}`, color: T.ink }}
      />
    </label>
  );
}

function SummaryStat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl border px-3 py-2" style={{ background: T.card, borderColor: T.line }}>
      <div className="text-[11px]" style={{ color: T.faint }}>{label}</div>
      <div className="mt-1 text-sm font-bold" style={{ color: T.ink }}>{value}</div>
    </div>
  );
}

// preferPersistedCog: نفس قاعدة العرض المفرد (persistedCog.ts) مُشتقّةً لهذه اللوحة من
// (مؤشّرها، تاريخها) — لوحة تاريخ له COG تقرأ /tiles المحفوظ لا CDSE الحيّ.
function CompareMap({
  fields, selectedId, basemapId, indicatorId, opacity, imageryTs, imageryDate, tenantId, preferPersistedCog,
}: {
  fields: ReturnType<typeof useSelectedField>['options'];
  selectedId: string; basemapId: string; indicatorId: string; opacity: number; imageryTs?: number; imageryDate?: string | null; tenantId?: string | null;
  preferPersistedCog?: boolean;
}) {
  const legend = indicatorId === RAW_IMAGERY_INDEX_ID ? undefined : LAYER_LEGEND[indicatorId];
  const cmap = INDICATOR_LAYERS.find((l) => l.id === indicatorId)?.cmap ?? 'ndvi';
  return (
    <div style={{ position: 'relative' }}>
      <HubMap
        fields={fields}
        selectedId={selectedId}
        onSelect={() => { /* المقارنة للعرض فقط — الاختيار من اللوحة اليسرى */ }}
        basemapId={basemapId}
        indicatorId={indicatorId}
        indicatorOpacity={opacity}
        drawTools={false}
        pinMode={false}
        pins={[]}
        onAddPin={() => { /* لا دبابيس في المقارنة */ }}
        height={260}
        imageryTs={imageryTs ?? 0}
        imageryDate={imageryDate ?? null}
        preferPersistedCog={preferPersistedCog ?? false}
        tenantId={tenantId ?? null}
      />
      {legend && (
        <div style={{ position: 'absolute', insetInlineStart: 8, bottom: 8, zIndex: 600, pointerEvents: 'none' }}>
          <ColormapLegend cmap={cmap} title={legend.short} lowLabel={legend.low} highLabel={legend.high} />
        </div>
      )}
    </div>
  );
}
