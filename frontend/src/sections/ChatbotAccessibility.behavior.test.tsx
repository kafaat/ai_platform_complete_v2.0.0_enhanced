// ADV-14 (A9-04): accessible names measured in the rendered DOM, not by searching the source.
// Every button the advisor chat renders, before and after an answer, must have an accessible name,
// the conversation must be a polite live log, and the thinking state must be a status.
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(),
}));

vi.mock('../services/api', () => ({ kongApi: api }));
vi.mock('../hooks/useApi', () => ({
  useFields: () => ({ data: [] }),
  useWeatherForecast: () => ({ data: undefined }),
}));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => ({ fieldId: 'field-1' }) }));

import { ChatbotPage } from './ChatbotPage';

function expectEveryButtonNamed() {
  for (const button of screen.getAllByRole('button')) {
    const name = (button.getAttribute('aria-label') ?? button.textContent ?? '').trim();
    expect(name, button.outerHTML.slice(0, 160)).not.toBe('');
  }
}

describe('Advisor chat is usable with assistive technology (ADV-14)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Element.prototype.scrollIntoView = vi.fn();
    api.get.mockResolvedValue({ data: {} });
  });

  it('names every rendered button and the question field', async () => {
    render(<MemoryRouter><ChatbotPage /></MemoryRouter>);
    await act(async () => {});
    expectEveryButtonNamed();
    expect(screen.getByRole('textbox', { name: 'سؤال للمستشار الزراعي' })).toBeInTheDocument();
    expect(screen.getByRole('log', { name: 'محادثة المستشار' })).toHaveAttribute('aria-live', 'polite');
  });

  it('announces the thinking state, and names the buttons of an answer', async () => {
    let answer!: (v: unknown) => void;
    api.post.mockReturnValue(new Promise((r) => { answer = r; }));
    const view = render(<MemoryRouter><ChatbotPage /></MemoryRouter>);
    await act(async () => {});
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'ما حالة الري؟' } });
    fireEvent.submit(view.container.querySelector('form')!);
    expect(await screen.findByRole('status')).toHaveTextContent('يفكّر المستشار');
    // Run the reply's typewriter interval without depending on CI scheduler latency.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      await act(async () => { answer({ data: { answer_ar: 'إجابة للاختبار' } }); });
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(screen.getByText('إجابة للاختبار')).toBeInTheDocument();
      expectEveryButtonNamed();
    } finally {
      vi.useRealTimers();
    }
  });

  it('distinguishes withheld approvals from pending and never retries a settled answer automatically', async () => {
    api.post.mockResolvedValue({ data: {
      answer_ar: 'جواب',
      approvals_withheld: {
        count: 2, reason: 'advice_receipt_unconfirmed',
        retryable: true, retry_with: 'new_idempotency_key',
      },
      harness: { pending_approvals: [] },
    } });
    const view = render(<MemoryRouter><ChatbotPage /></MemoryRouter>);
    await act(async () => {});
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'ما حالة الحقل؟' } });
    fireEvent.submit(view.container.querySelector('form')!);
    const notice = await screen.findByTestId('ai-approvals-withheld');
    expect(notice).toHaveAttribute('role', 'status');
    expect(notice).toHaveTextContent('لم تُتح للموافقة (2)');
    expect(notice).toHaveTextContent('طلب جديد');
    expect(api.post).toHaveBeenCalledTimes(1);
  });

});
