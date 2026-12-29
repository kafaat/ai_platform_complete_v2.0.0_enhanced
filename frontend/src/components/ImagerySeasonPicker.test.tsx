import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import ImagerySeasonPicker from './ImagerySeasonPicker';

vi.mock('../hooks/useApi', () => ({ useSeasons: () => ({ data: [
  { field_id: 'a', season_id: 'winter', crops: ['قمح'] },
  { field_id: 'b', season_id: 'outside', crops: ['ذرة'] },
] }) }));
afterEach(cleanup);
function Current() { return <output>{useLocation().search}</output>; }
it('keeps the imagery tab and replaces the alias with one field-owned season', () => {
  render(<MemoryRouter initialEntries={['/?tab=imagery&seasonId=old']}>
    <ImagerySeasonPicker fieldId="a" /><Current />
  </MemoryRouter>);
  expect(screen.queryByText(/outside/)).toBeNull();
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'winter' } });
  expect(screen.getByText('?tab=imagery&season_id=winter')).toBeTruthy();
});
