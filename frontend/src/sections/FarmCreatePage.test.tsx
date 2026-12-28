import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mutate = vi.fn();
vi.mock('../hooks/useApi', () => ({
  useCreateFarm: () => ({ mutate, isPending: false, isError: false }),
}));

import FarmCreatePage from './FarmCreatePage';

const create = (country?: string, timezone?: string) => {
  render(<FarmCreatePage />);
  fireEvent.change(screen.getByPlaceholderText('مثال: مزرعة وادي سبأ'), { target: { value: 'م' } });
  if (country) {
    fireEvent.change(screen.getByDisplayValue('اليمن'), { target: { value: country } });
  }
  if (timezone !== undefined) {
    fireEvent.change(screen.getByPlaceholderText('مثال: Asia/Aden'), { target: { value: timezone } });
  }
  fireEvent.click(screen.getByRole('button', { name: /إنشاء المزرعة/ }));
  return mutate.mock.calls[0][0].timezone;
};

// ADR-0063: the clock of the farm is stated for the farm, never taken from the browser's.
describe('FarmCreatePage: the time zone of the farm', () => {
  beforeEach(() => {
    mutate.mockReset();
    vi.stubEnv('TZ', 'America/New_York');
  });
  afterEach(() => vi.unstubAllEnvs());

  it('is that of the country, shown and open to change', () => {
    expect(create()).toBe('Asia/Aden');
  });
  it('follows the country', () => {
    expect(create('مصر')).toBe('Africa/Cairo');
  });
  it('is left out, not guessed, for a country that is not listed', () => {
    expect(create('أخرى')).toBeUndefined();
  });
  it('is what the person writes', () => {
    expect(create('أخرى', ' Africa/Khartoum ')).toBe('Africa/Khartoum');
  });
});
