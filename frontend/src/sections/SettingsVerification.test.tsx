import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SettingsPage from './SettingsPage';

const api = vi.hoisted(() => ({ status: vi.fn(), request: vi.fn(), confirm: vi.fn() }));
vi.mock('../hooks/useAuth', () => ({ useAuthStore: () => ({ user: { id: 1, role: 'owner' } }) }));
vi.mock('../hooks/useConnectionStatus', () => ({ useConnectionStatus: () => false }));
vi.mock('../hooks/useApi', () => ({ useAllServicesHealth: () => ({ data: [], isLoading: false, refetch: vi.fn() }) }));
vi.mock('./NotificationSettingsPage', () => ({ default: () => null }));
vi.mock('../components/sharing/SharingPanel', () => ({ default: () => null }));
vi.mock('../services/api/auth', () => ({ isAssignableRole: () => false }));
vi.mock('../services/api', () => ({
  getVerificationStatus: api.status,
  requestVerification: api.request,
  confirmVerification: api.confirm,
  apiErrorMessage: (_error: unknown, fallback: string) => fallback,
}));

beforeEach(() => {
  vi.clearAllMocks();
  api.status.mockResolvedValue({ verified_email: false, verified_phone: false });
  api.request.mockResolvedValue({ channel: 'email', delivered: true });
  api.confirm.mockResolvedValue({ channel: 'email', verified: true });
});

function openVerification() {
  render(<SettingsPage />);
  fireEvent.click(screen.getByText('الأمان'));
}

describe('verification channel capabilities', () => {
  it.each([
    { server: 'older server', capabilities: {}, message: 'تأكيد الهاتف غير متاح حتى ربط رقم هاتف موثوق بالحساب' },
    {
      server: 'explicitly unsupported server',
      capabilities: {
        supported_channels: ['email'],
        unavailable_channels: { phone: { code: 'phone_verification_unavailable', message: 'الهاتف غير متاح لغياب الرقم الموثوق' } },
      },
      message: 'الهاتف غير متاح لغياب الرقم الموثوق',
    },
  ])('does not present a stale verified_phone flag as trusted on an $server', async ({ capabilities, message }) => {
    api.status.mockResolvedValue({ verified_email: true, verified_phone: true, ...capabilities });
    openVerification();
    // Both flags arrive true; only the available email channel may display its badge.
    await screen.findByText('مُتحقَّق منه');
    expect(screen.getAllByText('مُتحقَّق منه')).toHaveLength(1);
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.getByText('غير متاح')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'تأكيد الهاتف' })).not.toBeInTheDocument();
    expect(api.request).not.toHaveBeenCalled();
  });

  it('keeps phone unavailable on an older server and does not invent a successful email confirmation', async () => {
    api.confirm.mockResolvedValue({ channel: 'email', verified: false, message: 'لم يُؤكَّد الرمز' });
    openVerification();
    const phone = await screen.findByRole('button', { name: 'تأكيد الهاتف' });
    expect(phone).toBeDisabled();
    fireEvent.click(phone);
    expect(api.request).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'تأكيد البريد' }));
    fireEvent.change(await screen.findByPlaceholderText('123456'), { target: { value: '123456' } });
    fireEvent.click(screen.getByRole('button', { name: 'تأكيد', exact: true }));
    expect(await screen.findByText('لم يُؤكَّد الرمز')).toBeInTheDocument();
    expect(screen.queryByText('مُتحقَّق منه')).not.toBeInTheDocument();
    expect(api.request).toHaveBeenCalledExactlyOnceWith('email');
  });

  it('shows the producer explanation and blocks an unsupported phone request', async () => {
    api.status.mockResolvedValue({
      verified_email: false, verified_phone: false, supported_channels: ['email'],
      unavailable_channels: { phone: { code: 'phone_verification_unavailable', message: 'الهاتف غير متاح — رسالة قدرة الخادم' } },
    });
    openVerification();
    expect(await screen.findByText('الهاتف غير متاح — رسالة قدرة الخادم')).toBeInTheDocument();
    const phone = screen.getByRole('button', { name: 'تأكيد الهاتف' });
    expect(phone).toBeDisabled();
    fireEvent.click(phone);
    expect(api.request).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'تأكيد البريد' })).toBeEnabled();
  });

  it('preserves capability metadata after a delivered email code is confirmed', async () => {
    const message = 'تأكيد الهاتف متوقف حتى ربط رقم موثوق';
    api.status.mockResolvedValue({
      verified_email: false, verified_phone: false, supported_channels: ['email'],
      unavailable_channels: { phone: { code: 'phone_verification_unavailable', message } },
    });
    openVerification();
    expect(await screen.findByText(message)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'تأكيد البريد' }));
    fireEvent.change(await screen.findByPlaceholderText('123456'), { target: { value: '123456' } });
    fireEvent.click(screen.getByRole('button', { name: 'تأكيد', exact: true }));
    await waitFor(() => expect(api.confirm).toHaveBeenCalledExactlyOnceWith('email', '123456'));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'تأكيد البريد' })).not.toBeInTheDocument());
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'تأكيد الهاتف' })).toBeDisabled();
    expect(api.request).toHaveBeenCalledExactlyOnceWith('email');
  });
});
