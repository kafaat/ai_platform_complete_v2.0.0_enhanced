// Follow-up to #1860 (its review found that the card could drop the NDVI provenance line
// and every test still passed). Since #1865 the card renders provenance from the
// ndviObservation block (NdviEvidence), so these cases pin that block: the greenness tile
// shows where its NDVI came from, says "not reported" instead of inventing a value, and
// invents no source or date when there is no observation.
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import FarmerMetricsCard from './FarmerMetricsCard';
import type { CurrentNdviSignal } from '../../lib/fieldSignals';

function observation(overrides: Partial<CurrentNdviSignal> = {}): CurrentNdviSignal {
  return {
    value: null,
    available: null,
    source: null,
    realData: null,
    acquisitionDate: null,
    dataAvailableAt: null,
    sceneId: null,
    qualityScore: null,
    validPixelPct: null,
    algorithmVersion: null,
    qaMaskVersion: null,
    unavailableReason: null,
    warningAr: null,
    classification: null,
    ...overrides,
  };
}

describe('farmer metrics card NDVI provenance', () => {
  it('shows the source, date, quality and valid pixels under the NDVI value', () => {
    render(
      <FarmerMetricsCard
        ndviObservation={observation({
          value: 0.71,
          available: true,
          source: 'sentinel-2',
          acquisitionDate: '2026-12-10',
          qualityScore: 0.9,
          validPixelPct: 92,
        })}
      />,
    );
    const tile = screen.getByTestId('farmer-metric-health');
    expect(tile.textContent).toContain('NDVI 0.71');
    expect(tile.textContent).toContain('المصدر: sentinel-2');
    expect(tile.textContent).toContain('تاريخ الرصد: 2026-12-10');
    expect(tile.textContent).toContain('جودة البيانات: 90%');
    expect(tile.textContent).toContain('البكسلات الصالحة: 92%');
  });

  it('says the provenance is not reported rather than inventing it', () => {
    render(<FarmerMetricsCard ndviObservation={observation({ value: 0.5, available: true })} />);
    const tile = screen.getByTestId('farmer-metric-health');
    expect(tile.textContent).toContain('NDVI 0.50');
    expect(tile.textContent).toContain('المصدر: غير مُبلّغ');
    expect(tile.textContent).toContain('تاريخ الرصد: غير مُبلّغ');
    expect(tile.textContent).toContain('جودة البيانات: غير مُبلّغة');
    expect(tile.textContent).toContain('البكسلات الصالحة: غير مُبلّغة');
  });

  it('invents no source or date when there is no NDVI observation', () => {
    render(<FarmerMetricsCard ndvi={null} />);
    const tile = screen.getByTestId('farmer-metric-health');
    expect(tile.textContent).not.toContain('NDVI 0');
    expect(tile.textContent).toContain('المصدر: غير مُبلّغ');
    expect(tile.textContent).toContain('تاريخ الرصد: غير مُبلّغ');
    expect(tile.textContent).not.toMatch(/sentinel|landsat|\d{4}-\d{2}-\d{2}/i);
  });
});
