import { afterEach, expect, it, vi } from 'vitest';
import { today } from './harvestEntry';

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it.each([
  [-180, '2026-12-28'], // Sana'a: past midnight there, still the evening before in UTC
  [0, '2026-12-27'],
  [300, '2026-12-27'],
])('today is the day on the person\'s own calendar (offset %i)', (offset, day) => {
  vi.useFakeTimers({ now: new Date('2026-12-27T22:30:00Z') });
  vi.spyOn(Date.prototype, 'getTimezoneOffset').mockReturnValue(offset);
  expect(today()).toBe(day);
});
