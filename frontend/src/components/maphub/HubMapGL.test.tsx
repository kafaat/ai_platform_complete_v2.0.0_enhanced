// ═══════════════════════════════════════════════════════════════
// SAHOOL — أوّل تغطية آليّة لمحرّك MapLibre GL (HubMapGL).
// ───────────────────────────────────────────────────────────────
// المكوّن يحتاج WebGL (غائب في jsdom)، فكان بلا أيّ اختبار. هنا نُظلّل
// (mock) maplibre-gl و terra-draw + المُكيِّف، فنُثبت أسلاك/منطق المكوّن
// بلا متصفّح حقيقيّ. هذا تغطية منطق/أسلاك عبر التظليل — لا يُغني عن
// بوّابة QA الحيّة بمتصفّح WebGL فعليّ (لا نُصيّر خريطة حقيقيّة هنا).
//
// استراتيجيّة التظليل (محليّة لهذا الملفّ فقط — لا تمسّ بقيّة المجموعة):
//   • Map: ينفّذ ردّ نداء 'load' فوراً كي يجري مسار التحميل (المزامنة/الملاءمة
//     + تسجيل مُعالِجات النقر/المرور)، وبقيّة الدوالّ stubs.
//   • Marker: نعدّ إنشاءاته لِتأكيد عدد علامات التراكب/الدبابيس.
//   • Terra Draw + المُكيِّف: أصناف no-op (تُحمَّل ديناميكيّاً عند drawTools).
// ═══════════════════════════════════════════════════════════════
import { useState } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { FieldOption } from '../../lib/fields';
import type { ScoutPin } from './HubMap';
import type { AlertMarker, DeviceMarker, WeatherMarker } from './OverlayMarkers';

// ── حالة التظليل المرفوعة (vi.hoisted كي تُتاح داخل مصانع vi.mock المرفوعة) ──
// تتضمّن عدّادات الإنشاء وعَلَم دعم WebStdGL القابل للتبديل لكلّ اختبار.
const mockState = vi.hoisted(() => ({
  markerInstances: [] as unknown[],
  mapInstances: [] as unknown[],
  // حين false يُحاكي jsdom (لا سياق webgl) فيسلك المكوّن المسار الاحتياطيّ الأمين.
  webglOk: true,
  // مصادر addSource المسجَّلة (id + spec) — لِتأكيد رابط بلاطات المؤشّر الفعليّ.
  layers: [] as Array<{ id: string; source?: string; paint?: Record<string, unknown> }>,
  sources: [] as Array<{ id: string; spec: { tiles?: string[] } }>,
  drawFeatures: [] as GeoJSON.Feature[],
  drawHandlers: {} as Record<string, () => void>,
}));
const { markerInstances, mapInstances } = mockState;

vi.mock('maplibre-gl/dist/maplibre-gl.css', () => ({}));
vi.mock('maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url', () => ({ default: '/test-maplibre-worker.js' }));

vi.mock('maplibre-gl', () => {
  // الأصناف داخل المصنع (المصنع مرفوع لأعلى الملفّ — لا متغيّرات خارجيّة عدا hoisted).
  class FakeMap {
    container: unknown;
    handlers: Record<string, Array<(...a: unknown[]) => void>> = {};
    constructor(opts: { container?: unknown }) {
      if (!mockState.webglOk) throw new Error('WebGL2 context unavailable');
      this.container = opts?.container;
      mockState.mapInstances.push(this);
    }
    // on(type, cb) أو on(type, layer, cb). ننفّذ 'load' فوراً كي يجري مسار التحميل.
    on(type: string, layerOrCb: unknown, cb?: (...a: unknown[]) => void) {
      const fn = (typeof layerOrCb === 'function' ? layerOrCb : cb) as
        | ((...a: unknown[]) => void)
        | undefined;
      if (!fn) return this;
      (this.handlers[type] ||= []).push(fn);
      if (type === 'load') fn(); // شغّل مسار load تزامنيّاً
      return this;
    }
    addControl() { return this; }
    addSource(id: string, spec: { tiles?: string[] }) {
      mockState.sources.push({ id, spec });
      return this;
    }
    addLayer(layer: typeof mockState.layers[number]) {
      mockState.layers.push(layer);
      return this;
    }
    getSource() { return { setData() {} }; }
    getLayer() { return undefined; }
    getStyle() { return { layers: [] as Array<{ id: string }> }; }
    removeLayer() { return this; }
    removeSource() { return this; }
    setFilter() { return this; }
    moveLayer() { return this; }
    fitBounds() { return this; }
    jumpTo() { return this; }
    getCanvas() { return { style: {} as Record<string, string> }; }
    remove() { return this; }
  }
  class FakeMarker {
    element?: HTMLElement;
    constructor(options?: { element?: HTMLElement }) {
      this.element = options?.element;
      mockState.markerInstances.push(this);
    }
    setLngLat() { return this; }
    setPopup() { return this; }
    addTo() { return this; }
    remove() { return this; }
  }
  class FakePopup {
    setLngLat() { return this; }
    setText() { return this; }
    addTo() { return this; }
    remove() { return this; }
  }
  class FakeNavigationControl {}
  class FakeLngLatBounds {}
  const api = {
    Map: FakeMap,
    Marker: FakeMarker,
    Popup: FakePopup,
    NavigationControl: FakeNavigationControl,
    LngLatBounds: FakeLngLatBounds,
    setWorkerUrl: vi.fn(),
  };
  return { __esModule: true, default: api, ...api };
});

// ── تظليل Terra Draw + المُكيِّف (تُحمَّل ديناميكيّاً عند drawTools فقط) ──
vi.mock('terra-draw', () => ({
  TerraDraw: class {
    start() {}
    setMode() {}
    on(event: string, handler: () => void) { mockState.drawHandlers[event] = handler; }
    getSnapshot() { return mockState.drawFeatures; }
    clear() { mockState.drawFeatures = []; }
    stop() {}
  },
  TerraDrawPolygonMode: class {},
  TerraDrawLineStringMode: class {},
  TerraDrawSelectMode: class {},
  TerraDrawCircleMode: class {},
  TerraDrawRectangleMode: class {},
  TerraDrawFreehandMode: class {},
}));
vi.mock('terra-draw-maplibre-gl-adapter', () => ({
  TerraDrawMapLibreGLAdapter: class {},
}));

// المكوّن قيد الاختبار — يُستورَد بعد التظليلات (vi.mock مرفوع لأعلى الملفّ).
import HubMapGL from './HubMapGL';

// ── مساعِدات بناء بيانات صادقة ────────────────────────────────────────
// حقل بمضلّع GeoJSON صالح ([lng, lat]، حلقة ≥3 رؤوس) كي يمرّ geomToPolygon.
function makeField(id: string, name = id): FieldOption {
  return {
    id,
    name,
    lat: 15.0,
    lon: 44.0,
    geometry: {
      type: 'Polygon',
      coordinates: [[[44.0, 15.0], [44.1, 15.0], [44.1, 15.1], [44.0, 15.0]]],
    },
    area: 10,
    crop: 'قمح',
  };
}

const BASE_PROPS = {
  fields: [makeField('f1', 'حقل ١'), makeField('f2', 'حقل ٢')],
  selectedId: 'f1',
  onSelect: () => {},
  basemapId: 'satellite',
  indicatorId: null as string | null,
  indicatorOpacity: 0.7,
};

afterEach(() => { vi.restoreAllMocks(); });

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(
    () => mockState.webglOk ? ({} as WebGLRenderingContext) : null,
  );
  mockState.webglOk = true;
  markerInstances.length = 0;
  mapInstances.length = 0;
  mockState.sources.length = 0;
  mockState.layers.length = 0;
  mockState.drawFeatures = [];
  mockState.drawHandlers = {};
});

describe('HubMapGL — تظليل MapLibre GL (تغطية أسلاك/منطق)', () => {
  it.each([true, false])('MapLibre 6 constructor retains selection with WebGL2=%s', (available) => {
    mockState.webglOk = available;
    const select = vi.fn();
    function SelectedMap() {
      const [fallback, setFallback] = useState(false);
      const selectedId = BASE_PROPS.fields[1].id;
      return fallback ? <div>Leaflet {selectedId}</div> :
        <HubMapGL
          {...BASE_PROPS}
          selectedId={selectedId}
          onSelect={select}
          onUnavailable={() => setFallback(true)}
          indicatorId="ndvi"
          imageryDate="2026-05-07"
          preferPersistedCog
        />;
    }
    render(<SelectedMap />);
    // The mock constructor owns availability. Do not allocate a second WebGL context to probe it.
    expect(HTMLCanvasElement.prototype.getContext).not.toHaveBeenCalled();
    const indicator = mockState.sources.find((source) => source.id === 'sahool-indicator');
    expect(indicator?.spec.tiles?.[0]).toEqual(
      available ? expect.stringContaining('/v1/fields/f2/tiles/') : undefined,
    );
    expect(mapInstances).toHaveLength(available ? 1 : 0);
    expect(Boolean(screen.queryByText('Leaflet f2'))).toBe(!available);
    expect(select).not.toHaveBeenCalled();
  });

  // (1) صدق الاحتياطيّ: WebGL غير مدعوم ⇒ ملاحظة عربيّة أمينة، ولا بناء خريطة.
  it('يعرض الاحتياطيّ الأمين بالعربيّة ولا يبني خريطة حين WebGL غير مدعوم', () => {
    mockState.webglOk = false;
    render(<HubMapGL {...BASE_PROPS} />);
    expect(screen.getByText(/محرّك WebGL غير مدعوم/)).toBeInTheDocument();
    expect(mapInstances).toHaveLength(0);
  });

  // (2) المسار الناجح: يُصيَّر بلا تعطّل + شارة الطور حاضرة.
  it('يُصيَّر على مسار النجاح ويُظهر شارة الطور (MapLibre GL · المرحلة 3)', () => {
    render(<HubMapGL {...BASE_PROPS} />);
    expect(mapInstances).toHaveLength(1);
    expect(screen.getByText(/MapLibre GL · المرحلة 3/)).toBeInTheDocument();
  });

  // (3) أسلاك علامات التراكب: تنبيهان + جهاز + طقس ⇒ 4 علامات Marker.
  it('ينشئ علامة Marker لكلّ تنبيه/جهاز/طقس (صدق العدّ)', async () => {
    const alertMarkers: AlertMarker[] = [
      { id: 'a1', lat: 15.0, lng: 44.0, severity: 'critical', title: 'تنبيه ١', fieldName: 'حقل ١' },
      { id: 'a2', lat: 15.1, lng: 44.1, severity: 'warning', title: 'تنبيه ٢', fieldName: 'حقل ٢' },
    ];
    const deviceMarkers: DeviceMarker[] = [
      { id: 'd1', lat: 15.0, lng: 44.05, name: 'مستشعر', dtype: 'soil', online: true },
    ];
    const weatherMarker: WeatherMarker = {
      lat: 15.05, lng: 44.02, tempC: 30, humidityPct: 40, conditionAr: 'صحو',
    };
    render(
      <HubMapGL
        {...BASE_PROPS}
        alertMarkers={alertMarkers}
        deviceMarkers={deviceMarkers}
        weatherMarker={weatherMarker}
      />,
    );
    // 2 تنبيه + 1 جهاز + 1 طقس = 4. (لا دبابيس هنا.)
    await waitFor(() => expect(markerInstances).toHaveLength(4));
  });

  it('علامة واحدة لأجهزة الموضع الواحد: عددُها ظاهر ووسمها يسمّي كلّ جهاز', async () => {
    const at = (id: string, online: boolean): DeviceMarker => (
      { id, lat: 15, lng: 44, name: `جهاز ${id}`, dtype: 'soil', online });
    render(<HubMapGL {...BASE_PROPS} deviceMarkers={[at('1', true), at('2', false)]} />);
    await waitFor(() => expect(markerInstances).toHaveLength(1));
    const { element } = markerInstances[0] as { element: HTMLElement };
    expect(element.textContent).toBe('2');
    expect(element.title).toContain('جهاز 1 · soil · متصل');
    expect(element.title).toContain('جهاز 2 · soil · غير متصل');
  });

  // (3ب) لا تراكبات ⇒ لا علامات Marker إطلاقاً.
  it('لا ينشئ أيّ علامة Marker حين كلّ التراكبات فارغة', () => {
    render(<HubMapGL {...BASE_PROPS} alertMarkers={[]} deviceMarkers={[]} weatherMarker={null} />);
    expect(markerInstances).toHaveLength(0);
  });

  // (4) الدبابيس: دبّوسان ⇒ علامتان (لا تراكبات أخرى).
  it('ينشئ علامة Marker لكلّ دبّوس استكشاف', async () => {
    const pins: ScoutPin[] = [
      { id: 'p1', lat: 15.0, lng: 44.0, note: 'ملاحظة ١', category: 'آفة' },
      { id: 'p2', lat: 15.1, lng: 44.1, note: 'ملاحظة ٢', category: 'ريّ' },
    ];
    render(<HubMapGL {...BASE_PROPS} pins={pins} />);
    await waitFor(() => expect(markerInstances).toHaveLength(2));
  });

  // (5) الرسم + تبديل الالتقاط: drawTools يُظهر لوحة الرسم وزرّ الالتقاط بعد
  //     فضّ الاستيراد الديناميكيّ لـTerra Draw.
  it('يُظهر لوحة الرسم وتبديل «التقاط للحدود» حين drawTools مُفعَّل', async () => {
    render(<HubMapGL {...BASE_PROPS} drawTools />);
    // لوحة الرسم تظهر تزامنيّاً (مشروطة بـdrawTools).
    expect(screen.getByRole('region', { name: 'أدوات القياس' })).toBeInTheDocument();
    // زرّ الالتقاط يظهر في وضعَي الرسم (الافتراض polygon).
    expect(await screen.findByText(/التقاط للحدود/)).toBeInTheDocument();
    // تأكيد أنّ Terra Draw المُظلَّل بُدِئ فعليّاً بعد الاستيراد الديناميكيّ.
    await waitFor(() => {
      expect(screen.getByTestId('draw-panel')).toHaveAttribute('data-draw-ready', 'true');
    });
  });

  it('updates polygon/line counts and totals from the drawing snapshot, then clears both', async () => {
    render(<HubMapGL {...BASE_PROPS} drawTools />);
    await waitFor(() => expect(screen.getByTestId('draw-panel')).toHaveAttribute('data-draw-ready', 'true'));
    const polygon: GeoJSON.Feature = {
      type: 'Feature', properties: {},
      geometry: { type: 'Polygon', coordinates: [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15]]] },
    };
    const line: GeoJSON.Feature = {
      type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: [[44, 15], [44.01, 15]] },
    };
    act(() => {
      mockState.drawFeatures = [polygon, polygon, line];
      mockState.drawHandlers.finish();
    });
    expect(screen.getByTestId('measure-polygons')).toHaveTextContent('المضلّعات: 2');
    expect(screen.getByTestId('measure-lines')).toHaveTextContent('الخطوط: 1');
    const previousArea = screen.getByTestId('measure-area').textContent;
    expect(screen.getByTestId('measure-length').textContent).toBeTruthy();
    act(() => {
      mockState.drawFeatures = [polygon];
      mockState.drawHandlers.change();
    });
    expect(screen.getByTestId('measure-polygons')).toHaveTextContent('المضلّعات: 1');
    expect(screen.getByTestId('measure-area').textContent).not.toBe(previousArea);
    expect(screen.queryByTestId('measure-lines')).not.toBeInTheDocument();
    expect(screen.queryByTestId('measure-length')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('btn-clear-draw'));
    expect(screen.queryByTestId('measure-polygons')).not.toBeInTheDocument();
    expect(screen.queryByTestId('measure-area')).not.toBeInTheDocument();
  });

  // (6) EXTRA-4: تبديل preferPersistedCog وحده (نفس الحقل/المؤشّر/التاريخ) يجب أن يُعيد
  //     بناء مصدر المؤشّر على /tiles. كان التأثير يُغفِل preferPersistedCog من تبعيّاته،
  //     فحين تصل تواريخ has_cog بعد التصيير الأوّل يبقى المصدر عالقاً على /cdse-tiles.
  it('يُعيد بناء مصدر المؤشّر حين يتغيّر preferPersistedCog وحده', () => {
    const indicatorTiles = () =>
      mockState.sources.filter((s) => s.id === 'sahool-indicator').map((s) => s.spec.tiles?.[0] ?? '');
    const lastTile = () => indicatorTiles().slice(-1)[0] ?? '';
    const props = { ...BASE_PROPS, indicatorId: 'ndvi', imageryDate: '2026-05-07' };
    const { rerender } = render(<HubMapGL {...props} preferPersistedCog={false} />);
    expect(lastTile()).toContain('/cdse-tiles/');
    rerender(<HubMapGL {...props} preferPersistedCog />);
    const last = lastTile();
    expect(last).toContain('/v1/fields/f1/tiles/');
    expect(last).not.toContain('cdse-tiles');
    const indicatorLayers = mockState.layers.filter((layer) => layer.source === 'sahool-indicator');
    expect(indicatorLayers.length).toBeGreaterThan(0);
    for (const layer of indicatorLayers) {
      expect(layer.paint).toMatchObject({ 'raster-resampling': 'nearest', 'raster-fade-duration': 0 });
    }
  });
});
