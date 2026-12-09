// Carrier #1788 (lab receipt 1788-v2, T11): without a known active season the card offers no
// stored-recommendation link and sends nothing; a blank season is not a known season.
import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import EnergyLifecycleComparison from './EnergyLifecycleComparison';

const mocks = vi.hoisted(() => ({ post: vi.fn(), scope: vi.fn(() => 'tenant-a:user-a'), tenant: vi.fn(() => 'tenant-a') }));
vi.mock('../../services/api/client', () => ({ kongApi: { post: mocks.post } }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: mocks.scope, getTenantId: mocks.tenant }));

const link = 'احفظ توصية الحقل واربطها بالبدائل';
const needSeason = 'يلزم موسم نشط معروف لربط توصية الري المحفوظة.';

describe('energy lifecycle stored-recommendation link', () => {
  beforeEach(() => mocks.post.mockReset());
  it('offers the link for a known season', () => {
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId="wheat"/>);
    expect(screen.getByRole('button', { name: link })).toBeTruthy();
    expect(screen.queryByText(needSeason)).toBeNull();
  });
  it.each([null, undefined, '', ' ', '\t  '])('withholds the link and sends nothing for season %j', season => {
    render(<EnergyLifecycleComparison authScope="tenant-a:user-a" areaHa={50} fieldId="pivot-a" activeSeasonId={season}/>);
    expect(screen.getByText(needSeason)).toBeTruthy();
    expect(screen.queryByRole('button', { name: link })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'تحميل قالب إدخال الأسعار' }));
    expect(screen.getAllByRole('button').map(button => button.textContent)).toEqual(['تحميل قالب إدخال الأسعار', 'قارن تكاليف الطاقة']);
    expect(mocks.post).not.toHaveBeenCalled();
  });
});
