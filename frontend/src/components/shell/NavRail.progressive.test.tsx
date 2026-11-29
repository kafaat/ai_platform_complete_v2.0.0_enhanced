import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import NavRail from './NavRail';

vi.mock('../../hooks/useAuth', () => ({
  useAuthStore: () => ({
    user: { id: 'u1', email: 'admin@sahool.ye', full_name: 'مشرف سهول', role: 'admin' },
    logout: vi.fn(),
    isDemoMode: false,
  }),
}));

vi.mock('../../hooks/useFeatureRegistry', () => ({
  useFeatureRegistry: () => ({
    loaded: true,
    loading: false,
    unavailable: false,
    flags: {},
    pages: {},
  }),
  isRuntimePageEnabled: () => true,
}));

vi.mock('../ConnectionStatus', () => ({
  default: () => <div data-testid="connection-status" />,
}));

describe('NavRail — progressive disclosure for alpha/preview screens', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it('hides alpha/preview section by default and reveals it when toggled', () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <NavRail collapsed={false} setCollapsed={vi.fn()} />
      </MemoryRouter>
    );

    expect(screen.queryByText('التطبيق الموحّد (معاينة)')).toBeNull();
    const toggle = screen.getByTestId('nav-toggle-experimental');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('التطبيق الموحّد (معاينة)')).toBeInTheDocument();
    expect(window.localStorage.getItem('sahool.nav.showExperimental')).toBe('1');
  });

  it('keeps an active alpha deep-link visible and highlighted even when experimental mode is off', () => {
    render(
      <MemoryRouter initialEntries={['/preview/unified']}>
        <NavRail collapsed={false} setCollapsed={vi.fn()} />
      </MemoryRouter>
    );

    const activeButtons = screen.getAllByRole('button', { name: /التطبيق الموحّد \(معاينة\)/ });
    const current = activeButtons.find((btn) => btn.getAttribute('aria-current') === 'page');
    expect(current).toBeDefined();
  });

  it('keeps the experimental toggle reachable as an icon-only button when the rail is collapsed', () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <NavRail collapsed setCollapsed={vi.fn()} />
      </MemoryRouter>
    );

    // مطويّ: عناصر التنقّل أيقونات تحمل title؛ عنصر alpha محجوب افتراضيّاً.
    expect(screen.queryByTitle('التطبيق الموحّد (معاينة)')).toBeNull();

    const toggle = screen.getByTestId('nav-toggle-experimental');
    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(toggle).toHaveAttribute('aria-label', 'إظهار المعاينات والميزات المبكّرة');
    expect(toggle).toHaveAttribute('title', 'إظهار المعاينات والميزات المبكّرة');
    // أيقونة فقط — لا نصّ مرئيّ يتجاوز عرض الشريط المطويّ.
    expect(toggle.textContent).toBe('');
    expect(screen.getByRole('button', { name: 'إظهار المعاينات والميزات المبكّرة' })).toBe(toggle);

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(toggle).toHaveAttribute('aria-label', 'إخفاء المعاينات والميزات المبكّرة');
    expect(screen.getByTitle('التطبيق الموحّد (معاينة)')).toBeInTheDocument();
    expect(window.localStorage.getItem('sahool.nav.showExperimental')).toBe('1');
  });

  it('honours a persisted experimental preference when mounted collapsed', () => {
    window.localStorage.setItem('sahool.nav.showExperimental', '1');
    render(
      <MemoryRouter initialEntries={['/']}>
        <NavRail collapsed setCollapsed={vi.fn()} />
      </MemoryRouter>
    );

    const toggle = screen.getByTestId('nav-toggle-experimental');
    expect(toggle).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTitle('التطبيق الموحّد (معاينة)')).toBeInTheDocument();

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-pressed', 'false');
    expect(screen.queryByTitle('التطبيق الموحّد (معاينة)')).toBeNull();
    expect(window.localStorage.getItem('sahool.nav.showExperimental')).toBe('0');
  });
});
