import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import IrrigationManualOperationsPanel from './IrrigationManualOperationsPanel';
import { kongApi } from '../services/api/client';

vi.mock('../services/api/client', () => ({ kongApi: { get: vi.fn(), post: vi.fn() } }));
vi.mock('./IrrigationScenarioComparisonPanel', () => ({ default: () => null }));
vi.mock('./IrrigationManualCreationPanel', () => ({ default: () => null }));

const run = (state: string, id = 'exec-1') => ({
  execution_id: id, system_id: `system-${id}`, state, execution_mode: 'manual_measured',
  target_depth_mm: 10, target_volume_m3: 100, ledger_eligible: false,
});
const answer = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });
const reads = () => vi.mocked(kongApi.get).mock.calls.length;

function mount(...rows: ReturnType<typeof run>[]) {
  vi.mocked(kongApi.get).mockResolvedValue({ data: rows });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(<QueryClientProvider client={client}><IrrigationManualOperationsPanel fieldId="field-a" seasonId="season-a" /></QueryClientProvider>);
}

describe('a step of a manual irrigation that was not recorded', () => {
  beforeEach(() => { vi.mocked(kongApi.post).mockReset(); vi.mocked(kongApi.get).mockReset(); });

  it.each([
    ['approved', 'بدء الري', answer(409, { reason: 'advice_field_changed', message_ar: 'تغيّرت بيانات الحقل بعد النصيحة.' }), 'تغيّرت بيانات الحقل بعد النصيحة.'],
    ['approved', 'بدء الري', answer(409, 'EXECUTION_WINDOW_EXPIRED'), 'انتهت فترة التشغيل المعتمدة'],
    ['recommended', 'اعتماد', answer(409, 'A_REASON_WITHOUT_WORDS'), 'السبب: A_REASON_WITHOUT_WORDS'],
    ['recommended', 'إلغاء', answer(403, 'permission_denied'), 'دورك لا يسمح بهذا الإجراء'],
    ['verified', 'ترحيل للدفتر', answer(409, { code: 'VERIFIED_WATER_NOT_BOOKED' }), 'لم يُسجَّل الماء في الدفتر'],
  ])('says why beside the run: %s %s', async (state, button, error, words) => {
    vi.mocked(kongApi.post).mockRejectedValue(error);
    mount(run(state), run('stopped', 'exec-2'));
    fireEvent.click(await screen.findByRole('button', { name: button }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(words);
    expect(alert.closest('article')).toHaveTextContent('system-exec-1');
  });

  it.each([['the network', new Error('Network Error')], ['a 503', answer(503, 'db_unavailable')]])(
    'does not say that a stop was or was not stored after %s, and keeps the list and the alert', async (_name, error) => {
      vi.mocked(kongApi.post).mockRejectedValue(error);
      mount(run('started'));
      const stop = await screen.findByRole('button', { name: 'إيقاف الري' });
      const before = reads();
      vi.mocked(kongApi.get).mockRejectedValue(error);
      fireEvent.click(stop);
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('تأكد من الصمام في الحقل');
      expect(alert).toHaveTextContent('راجع حالة العملية قبل المحاولة مجددًا');
      await waitFor(() => expect(reads()).toBeGreaterThan(before));
      await screen.findByText(/تعذّر تحديث القائمة/);
      expect(screen.getByRole('alert')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'إيقاف الري' })).toBeEnabled();
    });

  it.each([
    ['stopped', 'تأكيد التنفيذ', answer(422, 'DEVIATION_REASON_REQUIRED:+20.0% exceeds ±15%'), 'اكتب سبب الانحراف'],
    ['stopped', 'تأكيد التنفيذ', answer(409, 'EXECUTION_MUST_BE_STOPPED_BEFORE_CONFIRMATION'), 'راجع حالة العملية في القائمة'],
    ['confirmed', 'تحقق مستقل', answer(409, { code: 'MANUAL_AS_APPLIED_VERIFICATION_FAILED', blocking_reasons: ['NO_VOLUME_EVIDENCE'] }), 'لا يكفي دليل القياس للتحقق. السبب: NO_VOLUME_EVIDENCE'],
  ])('keeps the open form and says what the service refused in it: %s %s', async (state, button, error, words) => {
    vi.mocked(kongApi.post).mockRejectedValue(error);
    mount(run(state));
    fireEvent.click(await screen.findByRole('button', { name: button }));
    fireEvent.click(screen.getByRole('button', { name: 'حفظ' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(words);
    expect(screen.getByRole('button', { name: 'حفظ' })).toBeInTheDocument();
  });

  it('drops the alert once the step is recorded', async () => {
    vi.mocked(kongApi.post).mockRejectedValueOnce(new Error('Network Error')).mockResolvedValue({ data: {} });
    mount(run('started'));
    fireEvent.click(await screen.findByRole('button', { name: 'إيقاف الري' }));
    await screen.findByRole('alert');
    vi.mocked(kongApi.get).mockResolvedValue({ data: [run('stopped')] });
    fireEvent.click(screen.getByRole('button', { name: 'إيقاف الري' }));
    await screen.findByText('متوقف');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
