import { describe, expect, it } from 'vitest';
import { buildFarmerMetrics } from './fieldFarmerMetrics';
import { evaluateWaterBrain } from './fieldWaterBrain';
import { farmerWeatherFromDay, forecastRainSum, ndviFromCurrentResponse, ndviProvenanceFromCurrentResponse } from './fieldSignals';

// AG-01 / AG-02 (terminology audit 2026-12-04): MapHub read keys no producer emits, so the
// weather-risk card was always "unknown", forecast rain was fabricated as 0 mm (water brain
// said "irrigate now" before 15 mm of rain), and a live NDVI read as "no NDVI".

describe('farmerWeatherFromDay', () => {
  it('reads the normalized platform day (tmax / rain / wind_max_ms)', () => {
    expect(farmerWeatherFromDay({ tmax: 42, rain: 15, wind_max_ms: 12 })).toEqual({ tempMaxC: 42, windMs: 12, rainMm: 15 });
  });
  it('still reads the legacy raw shape', () => {
    expect(farmerWeatherFromDay({ temp_max_c: 30, rain_mm: 2, wind_speed_m_s: 3 })).toEqual({ tempMaxC: 30, windMs: 3, rainMm: 2 });
    expect(farmerWeatherFromDay({ precipitation_mm: 4 })?.rainMm).toBe(4);
  });
  it('keeps a missing measurement null', () => {
    expect(farmerWeatherFromDay({ tmax: 30, rain: null })).toEqual({ tempMaxC: 30, windMs: null, rainMm: null });
    expect(farmerWeatherFromDay(undefined)).toBeNull();
  });
  it('lets a real forecast raise the weather risk', () => {
    const weather = farmerWeatherFromDay({ tmax: 42, rain: 15, wind_max_ms: 12 });
    expect(buildFarmerMetrics({ weather })[3].status).toBe('risk');
  });
});

describe('forecastRainSum', () => {
  it('sums the first three days', () => {
    expect(forecastRainSum([{ rain: 5 }, { rain: 10 }, { rain: 0 }, { rain: 50 }])).toBe(15);
  });
  it('never turns a missing day into 0', () => {
    expect(forecastRainSum([{ rain: 5 }, { rain: null }, { rain: 1 }])).toBeNull();
    expect(forecastRainSum([])).toBeNull();
    expect(forecastRainSum(undefined)).toBeNull();
  });
  it('requires every requested forecast day instead of reporting a partial sum', () => {
    expect(forecastRainSum([{ rain: 0 }])).toBeNull();
    expect(forecastRainSum([{ rain: 2 }, { rain: 3 }])).toBeNull();
    expect(forecastRainSum([{ rain: 5 }], 1)).toBe(5);
    expect(forecastRainSum([{ rain: 0 }, { rain: 0 }, { rain: 0 }])).toBe(0);
  });
  it('rejects invalid horizons, negative rainfall and an overflowing sum', () => {
    const dry = [{ rain: 0 }, { rain: 0 }, { rain: 0 }];
    expect(forecastRainSum(dry, 1.5)).toBeNull();
    expect(forecastRainSum(dry, -1)).toBeNull();
    expect(forecastRainSum(dry, 0)).toBeNull();
    expect(forecastRainSum([{ rain: 0 }, { rain: -1 }, { rain: 0 }])).toBeNull();
    expect(forecastRainSum([{ rain: Number.MAX_VALUE }, { rain: Number.MAX_VALUE }, { rain: 0 }])).toBeNull();
  });
  it('does not award full forecast confidence to a shortened horizon', () => {
    const input = { soilMoisturePct: 18, tempMaxC: 30 };
    const partial = evaluateWaterBrain({ ...input, forecastRainMm: forecastRainSum([{ rain: 0 }]) });
    const full = evaluateWaterBrain({ ...input, forecastRainMm: forecastRainSum([{ rain: 0 }, { rain: 0 }, { rain: 0 }]) });
    expect(partial.evidence.find((item) => item.label === 'مطر متوقَّع')?.value).toBe('—');
    expect(partial.confidence).toBe(75);
    expect(full.confidence).toBe(90);
  });
  it('defers irrigation before forecast rain (the probe case)', () => {
    const daily = [{ tmax: 42, rain: 15, wind_max_ms: 4 }, { tmax: 40, rain: 0 }, { tmax: 39, rain: 0 }];
    const brain = evaluateWaterBrain({
      soilMoisturePct: 18,
      forecastRainMm: forecastRainSum(daily),
      tempMaxC: farmerWeatherFromDay(daily[0])?.tempMaxC ?? null,
    });
    expect(brain.decision).toBe('defer');
  });
});

describe('ndviFromCurrentResponse', () => {
  it('reads the current nested contract', () => {
    expect(ndviFromCurrentResponse({ ndvi: { current: 0.7 } })).toBe(0.7);
  });
  it('reads legacy numeric shapes', () => {
    expect(ndviFromCurrentResponse({ ndvi: 0.7 })).toBe(0.7);
    expect(ndviFromCurrentResponse({ mean_ndvi: 0.7 })).toBe(0.7);
  });
  it('returns null when the producer has no observation', () => {
    expect(ndviFromCurrentResponse({ ndvi: { current: null }, available: false })).toBeNull();
    expect(ndviFromCurrentResponse({ ndvi: { current: 0.5 }, available: false })).toBeNull();
    expect(ndviFromCurrentResponse(null)).toBeNull();
    expect(ndviFromCurrentResponse({ ndvi: { current: Number.NaN } })).toBeNull();
  });
});

describe('NDVI provenance for FarmerMetricsCard', () => {
  const observation = {
    available: true, ndvi: { current: 0.7 }, data_source: 'raster-service',
    acquisition_date: '2026-12-10', quality_score: 0.82, valid_pixel_pct: 94.5,
  };
  it('carries source, observation date, quality and valid pixels to the metric', () => {
    const ndvi = ndviFromCurrentResponse(observation);
    const ndviProvenance = ndviProvenanceFromCurrentResponse(observation);
    const metric = buildFarmerMetrics({ ndvi, ndviProvenance })[0];
    expect(metric.provenance).toContain('raster-service');
    expect(metric.provenance).toContain('2026-12-10');
    expect(metric.provenance).toContain('0.82');
    expect(metric.provenance).toContain('94.5%');
    expect(metric.reason).toContain('لا يشخّص');
  });
  it('does not present absent observations as measured', () => {
    const unavailable = { ...observation, available: false };
    expect(ndviFromCurrentResponse(unavailable)).toBeNull();
    expect(ndviProvenanceFromCurrentResponse(unavailable)).toBeNull();
    expect(ndviProvenanceFromCurrentResponse({ ndvi: 0 })).toBeNull();
    expect(buildFarmerMetrics({ ndvi: 0 })[0].provenance).toContain('غير متاح');
  });
  it('keeps invalid metadata unknown while preserving valid zero', () => {
    expect(ndviProvenanceFromCurrentResponse({ ...observation, quality_score: 0, valid_pixel_pct: 0 }))
      .toMatchObject({ qualityScore: 0, validPixelPct: 0 });
    expect(ndviProvenanceFromCurrentResponse({ ...observation, quality_score: NaN, valid_pixel_pct: 101 }))
      .toMatchObject({ qualityScore: null, validPixelPct: null });
  });
});
