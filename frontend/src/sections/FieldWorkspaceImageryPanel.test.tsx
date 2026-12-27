import { cleanup, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';

const overview = vi.hoisted(() => vi.fn());
vi.mock('../services/api/remoteSensingWorkspace', () => ({
  getRemoteSensingWorkspaceOverview: overview,
}));
vi.mock('../services/api/fieldImagery', async (original) => ({
  ...(await original<typeof import('../services/api/fieldImagery')>()),
  getFieldImageryAvailableDates: async () => [],
  getFieldImageryTimeline: async () => ({ items: [] }),
}));

import FieldWorkspaceImageryPanel from './FieldWorkspaceImageryPanel';

afterEach(cleanup);

describe('TEXT-GUARD: workspace counts', () => {
  it('shows a source that did not answer as unavailable, and a measured zero as zero', async () => {
    overview.mockResolvedValue({
      field_id: 'f1',
      season_id: 's1',
      partial: true,
      errors: { anomalies: 'upstream_503' },
      sections: {
        overview: {
          latest_observation_refs: {},
          observation_count: 0,
          open_anomaly_count: null,
          decision_count: 3,
          verified_outcome_count: null,
        },
      },
    });
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <FieldWorkspaceImageryPanel fieldId="f1" seasonId="s1" />
      </QueryClientProvider>,
    );
    const shown = async (label: string) =>
      (await screen.findByText(label)).nextElementSibling?.textContent;
    expect(await shown('الشذوذ المفتوح')).toBe('غير متاح');
    expect(await shown('الرصدات')).toBe('0');
    expect(await shown('القرارات المرتبطة (كامل الحقل)')).toBe('3');
  });
});
