import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ndviSignalFromCurrentResponse } from '../../lib/fieldSignals';
import FarmerMetricsCard from './FarmerMetricsCard';

const observed = {
  available: true,
  ndvi: { current: 0.7 },
  data_source: 'raster-service',
  real_data: true,
  quality_score: 0.8,
  valid_pixel_pct: 92,
  acquisition_date: '2026-10-20',
  data_available_at: '2026-10-21T08:00:00Z',
  scene_id: 'S2B_observed_scene',
  algorithm_version: 'ndvi.v3',
  qa_mask_version: 'scl.v2',
  classification: {
    semantics: 'canopy_greenness',
    agronomic_health_assessed: false,
    abstention_reason: 'crop_stage_and_season_context_unavailable',
  },
};

describe('farmer NDVI observation', () => {
  it('carries nested NDVI and its real provenance through the adapter to the rendered card', () => {
    render(<FarmerMetricsCard ndviObservation={ndviSignalFromCurrentResponse(observed)} />);
    const card = within(screen.getByTestId('farmer-metric-health'));
    expect(card.getByText('NDVI 0.70')).toBeInTheDocument();
    expect(card.getByText('raster-service')).toBeInTheDocument();
    expect(card.getByText('80%')).toBeInTheDocument();
    expect(card.getByText('92%')).toBeInTheDocument();
    for (const value of ['2026-10-20', '2026-10-21T08:00:00Z', 'S2B_observed_scene', 'ndvi.v3', 'scl.v2']) {
      expect(card.getByText(value)).toBeInTheDocument();
    }
  });

  it.each([0.1, 0.5, 0.9])('keeps the explicit health abstention visible at NDVI %s without note_ar', (value) => {
    const signal = ndviSignalFromCurrentResponse({ ...observed, ndvi: { current: value } });
    render(<FarmerMetricsCard ndviObservation={signal} />);
    expect(screen.getByTestId('ndvi-abstention')).toHaveTextContent('لم تُقيَّم صحّة المحصول');
    expect(screen.getByTestId('ndvi-abstention')).toHaveTextContent('مرحلة النموّ والموسم');
    expect(screen.queryByText('صحّة النبات')).not.toBeInTheDocument();
  });

  it('does not replace unavailable NDVI or missing quality with a number, including a stale legacy value', () => {
    const signal = ndviSignalFromCurrentResponse({
      ...observed, available: false, ndvi: { current: 0.9 }, quality_score: null,
      valid_pixel_pct: null, reason: 'no_processed_observation', warning_ar: 'لا توجد مشاهدة متاحة',
    });
    render(<FarmerMetricsCard ndvi={0.9} ndviObservation={signal} />);
    const card = within(screen.getByTestId('farmer-metric-health'));
    expect(card.getByText('—')).toBeInTheDocument();
    expect(card.queryByText(/NDVI 0.90/)).not.toBeInTheDocument();
    expect(card.getAllByText('غير مُبلّغة')).toHaveLength(2);
    expect(card.getByText('no_processed_observation')).toBeInTheDocument();
    expect(card.getByText('لا توجد مشاهدة متاحة')).toBeInTheDocument();
  });

  it('keeps measured zero quality distinct from missing quality and does not invent provenance for legacy data', () => {
    const zero = ndviSignalFromCurrentResponse({ ...observed, quality_score: 0, valid_pixel_pct: 0 });
    expect(zero.qualityScore).toBe(0);
    expect(zero.validPixelPct).toBe(0);
    const legacy = ndviSignalFromCurrentResponse({ ndvi: 0.7, quality_score: Number.NaN, valid_pixel_pct: 200 });
    expect(legacy).toMatchObject({ value: 0.7, source: null, qualityScore: null, validPixelPct: null, realData: null });
    render(<FarmerMetricsCard ndviObservation={legacy} />);
    expect(screen.getByTestId('ndvi-abstention')).toHaveTextContent('لا يكفي NDVI وحده');
  });

  it('does not fill an explicit current null with a legacy mean and qualifies a non-observed value', () => {
    expect(ndviSignalFromCurrentResponse({ ndvi: { current: null }, mean_ndvi: 0.8 }).value).toBeNull();
    const signal = ndviSignalFromCurrentResponse({
      ndvi: { current: 0.6 }, real_data: false,
      classification: { semantics: 'canopy_greenness_and_moisture_index', agronomic_health_assessed: false },
    });
    render(<FarmerMetricsCard ndviObservation={signal} />);
    expect(screen.getByText('المصدر لا يصنّف هذه القيمة كرصد مباشر.')).toBeInTheDocument();
    expect(screen.getByTestId('ndvi-abstention')).toHaveTextContent('لم تُقيَّم صحّة المحصول');
  });
});
