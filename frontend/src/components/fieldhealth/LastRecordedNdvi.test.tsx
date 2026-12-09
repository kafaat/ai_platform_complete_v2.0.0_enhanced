import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import LastRecordedNdvi from './LastRecordedNdvi';

afterEach(cleanup);
const now = Date.parse('2026-12-04T00:30:00Z');
const reading = { field_id: 'a', available: true, real_data: true, ndvi: { current: 0 }, acquisition_date: '2026-12-03T02:00:00+03:00', data_available_at: '2026-12-04T00:15:00Z' };
const renderCard = (data = reading, error?: unknown) =>
  render(<LastRecordedNdvi fieldId="a" reading={data} error={error} now={now}/>);
function absent() { expect(screen.queryByText('NDVI 0.000')).toBeNull(); expect(screen.getByText('لا توجد قراءة NDVI موثّقة للعرض.')).toBeTruthy(); }

describe('field NDVI snapshot', () => {
  it('keeps an observed zero, normalizes an offset to UTC, and dates the capture rather than refresh', () => {
    renderCard();
    expect(screen.getByText('NDVI 0.000')).toBeTruthy();
    expect(screen.getByText('2026-12-02')).toBeTruthy();
    expect(screen.getByText('عمر الرصد بالأيام التقويمية: 2')).toBeTruthy();
  });
  it('shows a cached record as historical on transient refetch failure', () => {
    renderCard(reading, {response:{status:503}});
    expect(screen.getByText('NDVI 0.000')).toBeTruthy();
    expect(screen.getByText(/تعذّر تحديث القراءة/)).toBeTruthy();
  });
  it.each(['', 'latest', '2026-02-31', '2026-12-04T04:30:00+03:00', '2026-12-05'])(
    'does not present an unknown or future capture as current: %s', acquisition_date => {
      renderCard({...reading, acquisition_date}); absent();
    });
  it.each([401,403,404,424])('hides previously cached data on denial or invalidation (%d)', status => {
    renderCard(reading, {response:{status}}); absent();
  });
  it('does not present a different field during selection changes', () => {
    renderCard({...reading, field_id:'b'}); absent();
  });
  it.each([NaN, 1.01, -1.01])('hides an invalid index: %d', value => {
    renderCard({...reading, ndvi: {current:value}}); absent();
  });
  it('preserves date-only precision rather than inventing a capture hour', () => {
    renderCard({...reading, acquisition_date:'2026-12-03'});
    expect(screen.getByText('2026-12-03').getAttribute('datetime')).toBe('2026-12-03');
    expect(screen.getByText('عمر الرصد بالأيام التقويمية: 1')).toBeTruthy();
  });
});
