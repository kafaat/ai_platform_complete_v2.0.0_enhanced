// Follow-up to #1860 (its review found that the card could drop the NDVI provenance line
// and every test still passed): the greenness tile shows where its NDVI came from, and
// shows no provenance when there is no NDVI to describe.
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import FarmerMetricsCard from './FarmerMetricsCard';

describe('farmer metrics card NDVI provenance', () => {
  it('shows the source, date, quality and valid pixels under the NDVI value', () => {
    render(
      <FarmerMetricsCard
        ndvi={0.71}
        ndviProvenance={{ source: 'sentinel-2', acquiredAt: '2026-12-10', qualityScore: 0.9, validPixelPct: 92 }}
      />,
    );
    const tile = screen.getByTestId('farmer-metric-health');
    expect(tile.textContent).toContain('NDVI 0.71');
    expect(tile.textContent).toContain('المصدر: sentinel-2');
    expect(tile.textContent).toContain('تاريخ الرصد: 2026-12-10');
    expect(tile.textContent).toContain('البكسلات الصالحة: 92%');
  });

  it('says the provenance is unavailable rather than inventing it', () => {
    render(<FarmerMetricsCard ndvi={0.5} />);
    const tile = screen.getByTestId('farmer-metric-health');
    expect(tile.textContent).toContain('المصدر: غير متاح');
    expect(tile.textContent).toContain('تاريخ الرصد: غير متاح');
  });

  it('shows no provenance line when there is no NDVI', () => {
    render(<FarmerMetricsCard ndvi={null} />);
    expect(screen.getByTestId('farmer-metric-health').textContent).not.toContain('المصدر:');
  });
});
