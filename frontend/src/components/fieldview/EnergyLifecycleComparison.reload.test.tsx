// Lab receipts 1796-v1 and the #1796 review: no test called loadStoredSchedule, so an empty finally
// (the re-entry guard never released) survived 129/129. The stored recommendation must load again
// after a first load ends, whether that first load succeeded or failed.
import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import EnergyLifecycleComparison from './EnergyLifecycleComparison';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(() => 'tenant-a:user-a'), tenant: vi.fn(() => 'tenant-a') }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: mocks.tenant }));
vi.mock('../../lib/energyLifecycleEvidence', async importOriginal => ({
  ...(await importOriginal<typeof import('../../lib/energyLifecycleEvidence')>()),
  canAttachStoredMpc: () => true,
  attachStoredMpc: () => ({ attached: true }),
}));

const link = 'احفظ توصية الحقل واربطها بالبدائل';
const busy = 'جارٍ حفظ التوصية';

function deferred() {
  let resolve!: (v: unknown) => void, reject!: (e: unknown) => void;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function renderCard() {
  render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
  fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
}

describe('energy lifecycle stored-schedule reload', () => {
  beforeEach(() => mocks.post.mockReset());

  it.each(['resolves', 'rejects'] as const)('loads again after a first load that %s', async outcome => {
    const first = deferred();
    mocks.post.mockReturnValueOnce(first.promise).mockResolvedValueOnce({ data: {} });
    renderCard();

    fireEvent.click(screen.getByRole('button', { name: link }));
    expect(mocks.post).toHaveBeenCalledTimes(1);
    const pending = screen.getByRole('button', { name: busy }) as HTMLButtonElement;
    expect(pending.disabled).toBe(true);

    await act(async () => {
      if (outcome === 'resolves') first.resolve({ data: {} }); else first.reject(new Error('offline'));
      await first.promise.catch(() => undefined);
    });

    const again = screen.getByRole('button', { name: link }) as HTMLButtonElement;
    expect(again.disabled).toBe(false);
    await act(async () => { fireEvent.click(again); });
    expect(mocks.post).toHaveBeenCalledTimes(2);
  });
});
