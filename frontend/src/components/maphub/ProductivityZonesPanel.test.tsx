import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { ProductivityZonesPanel } from './ProductivityZonesPanel';

describe('ProductivityZonesPanel evidence states', () => {
  it('shows unavailable data without offering approval of invented zones', () => {
    render(<ProductivityZonesPanel zones={[]} status="insufficient_data" />);
    expect(screen.getByTestId('productivity-zones-insufficient')).toBeInTheDocument();
    expect(screen.queryByTestId('productivity-zones-accept')).not.toBeInTheDocument();
  });
  it('keeps measured proposals reviewable and identifies the method', () => {
    const accept = vi.fn();
    const zones = [{ zone_id: 'z1', productivity_class: 'high', confidence: 0.8 }];
    render(<ProductivityZonesPanel zones={zones} method="kmeans" onAccept={accept} />);
    expect(screen.getByText(/kmeans/)).toBeInTheDocument();
    expect(screen.getByText(/درجة دعم استرشادية/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('productivity-zones-accept'));
    expect(accept).toHaveBeenCalledWith(zones);
  });
  it('says how much of the field was classified, why less, and how many zones are not listed', () => {
    const zones = Array.from({ length: 7 }, (_, i) => ({ zone_id: `z${i}`, productivity_class: 'low' }));
    render(<ProductivityZonesPanel zones={zones} classifiedShare={0.629}
      limitations={['part_of_the_field_not_classified', 'smoothing_merged_some_low_cells', 'single_grid_not_multiseason_yield']} />);
    expect(screen.getByTestId('productivity-zones-share')).toHaveTextContent('62٪');
    expect(screen.getByText(/جزء من الحقل لم يُصنَّف/)).toBeInTheDocument();
    expect(screen.getByText(/دمج التنعيم خلايا ضعيفة/)).toBeInTheDocument();
    expect(screen.queryByText(/single_grid/)).not.toBeInTheDocument();
    expect(screen.getAllByTestId('productivity-zone-card')).toHaveLength(5);
    expect(screen.getByText(/ومناطق أخرى غير معروضة هنا: 2/)).toBeInTheDocument();
  });
  it('says nothing about the share when the answer does not state it, and names the refusal', () => {
    const { rerender } = render(<ProductivityZonesPanel zones={[{ zone_id: 'z1' }]} />);
    expect(screen.queryByTestId('productivity-zones-share')).not.toBeInTheDocument();
    rerender(<ProductivityZonesPanel zones={[]} status="insufficient_data" reasonCodes={['too_little_of_the_field_classified']} />);
    expect(screen.getByTestId('productivity-zones-insufficient')).toHaveTextContent('أقل من 60٪');
  });
});
