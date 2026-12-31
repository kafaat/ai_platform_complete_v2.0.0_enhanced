import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import UnreadableImages from './UnreadableImages';

afterEach(cleanup);
const note = () => screen.queryByTestId('unreadable-images')?.textContent ?? null;

describe('UnreadableImages', () => {
  it('names known missing readings in chronological order and deduplicates them', () => {
    const input = ['2026-10-07', '2026-10-02', '2026-10-07'];
    render(<UnreadableImages dates={input} />);
    expect(note()).toContain('2026-10-02، 2026-10-07');
    expect(note()).toContain('قيمها ليست في السلسلة');
    expect(input).toEqual(['2026-10-07', '2026-10-02', '2026-10-07']);
  });

  it('shows at most five newest named days with a count of earlier gaps', () => {
    const dates = Array.from({ length: 9 }, (_, i) => `2026-10-0${i + 1}`);
    render(<UnreadableImages dates={dates} />);
    expect(note()).toContain('2026-10-09');
    expect(note()).not.toContain('2026-10-01');
    expect(note()).toContain('و4 غيرها');
  });

  it.each([undefined, [], null, 'x', [7, '', 'not-a-date']])('does not invent named gaps (%s)', (dates) => {
    render(<UnreadableImages dates={dates} />);
    expect(note()).toBeNull();
  });
});
