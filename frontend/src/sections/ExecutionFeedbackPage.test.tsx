// اختبارات رصد حلقة التنفيذ — سلوك المكوّن عبر مُسرَحة hook useExecutionFeedback
// (عزل تامّ): (أ) ترويسة التلخيص + نسبة الإغلاق + رقائق by_status؛ (ب) صفوف القرارات
// بشارات حالة الحلقة الملوّنة؛ (ج) execution_unknown يُعرَض رماديّاً بـnote_ar لا
// «نُفِّذ»/أخضر؛ (د) executed_unmeasured كهرمانيّ لا نجاح؛ (هـ) closure_rate:null ⇒
// «غير محسوبة» لا 0%؛ (و) بانر القراءة فقط حاضر؛ (ز) 404 ⇒ «الميزة غير مُفعَّلة»؛
// (ح) 503 ⇒ خطأ صادق. المحاكاة في الاختبار فقط — حتميّة.
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';

// Isolate only the data hook; the real page, state views and DOM remain under test.
vi.mock('../hooks/useApi', () => ({ useExecutionFeedback: vi.fn() }));
import * as useApiModule from '../hooks/useApi';
import type { ExecutionFeedbackResult } from '../services/api';
import ExecutionFeedbackPage from './ExecutionFeedbackPage';

// نتيجة كاملة نموذجيّة مطابقة لعقد GET /api/v1/execution/feedback.
const SAMPLE: ExecutionFeedbackResult = {
  generated_at: '2026-06-21T00:00:00+00:00',
  decisions: [
    {
      decision_id: 'dec_1', decision_type: 'irrigation_plan', field_id: 'field_01',
      created_at: '2026-06-10T08:00:00+00:00',
      execution_outcome: 'executed', executed_at: '2026-06-10T09:00:00+00:00',
      exec_note_ar: 'تشغيل ناجح', outcome_measured: true, outcome_success: true,
      loop_status: 'closed_ok', loop_status_ar: 'حلقة مغلقة (نُفِّذ ونجح)',
      color: 'green', note_ar: null,
    },
    {
      decision_id: 'dec_2', decision_type: 'fertilizer_plan', field_id: 'field_02',
      created_at: '2026-06-11T08:00:00+00:00',
      execution_outcome: 'executed', executed_at: '2026-06-11T10:00:00+00:00',
      exec_note_ar: null, outcome_measured: false, outcome_success: null,
      loop_status: 'executed_unmeasured', loop_status_ar: 'نُفِّذ بلا قياس',
      color: 'amber', note_ar: 'نُفِّذ لكن لم تُقَس النتيجة بعد — ليس نجاحاً.',
    },
    {
      decision_id: 'dec_3', decision_type: 'pest_plan', field_id: 'field_03',
      created_at: '2026-06-12T08:00:00+00:00',
      execution_outcome: null, executed_at: null,
      exec_note_ar: null, outcome_measured: false, outcome_success: null,
      loop_status: 'execution_unknown', loop_status_ar: 'يحتاج بيانات (غير مُسجَّل)',
      color: 'gray', note_ar: 'لا قيد في سجلّ التنفيذ — لا يُفترَض مُنفَّذاً.',
    },
  ],
  decision_count: 3,
  by_status: {
    closed_ok: 1, executed_off_plan: 0, executed_unmeasured: 1,
    execution_failed: 0, execution_unknown: 1,
  },
  totals: { executed: 2, failed: 0, measured: 1, closed_ok: 1 },
  closure_rate: 0.5,
  provenance: {
    calibrated: 'not_applicable',
    note_ar: 'حالات الحلقة من سجلّات مُدامة فقط، ولا تُفترَض حالة دون قيد.',
  },
  tenant_id: 'tenant_demo',
};

type Q = Record<string, unknown>;
const qData = (data: unknown): Q => ({ isLoading: false, isError: false, data, refetch: vi.fn() });
const qError = (status: number): Q => ({
  isLoading: false, isError: true, data: undefined,
  error: { response: { status } }, refetch: vi.fn(),
});

function stub(q: Q) {
  vi.mocked(useApiModule.useExecutionFeedback).mockReturnValue(q as never);
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('ExecutionFeedbackPage', () => {
  it('(أ) يعرض التلخيص: نسبة الإغلاق % + رقائق by_status', () => {
    stub(qData(SAMPLE));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText('50%')).toBeInTheDocument();
    expect(screen.getByText('نسبة إغلاق الحلقة')).toBeInTheDocument();
    expect(screen.getByText('إجماليّ القرارات')).toBeInTheDocument();
    // رقائق الحالات: حلقة مغلقة + نُفِّذ بلا قياس + يحتاج بيانات معروضة (شارات + رقائق).
    expect(screen.getAllByText('حلقة مغلقة (نُفِّذ ونجح)').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('نُفِّذ بلا قياس').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('يحتاج بيانات (غير مُسجَّل)').length).toBeGreaterThanOrEqual(1);
  });

  it('(ب) يعرض صفوف القرارات بشارات حالة الحلقة الملوّنة', () => {
    stub(qData(SAMPLE));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText('irrigation_plan')).toBeInTheDocument();
    expect(screen.getByText('fertilizer_plan')).toBeInTheDocument();
    expect(screen.getByText('pest_plan')).toBeInTheDocument();
    // شارة closed_ok خضراء (#16a34a).
    const closedBadge = screen.getAllByText('حلقة مغلقة (نُفِّذ ونجح)').find(
      (el) => el.tagName.toLowerCase() === 'span' && el.className.includes('rounded-full'),
    ) as HTMLElement;
    expect(closedBadge).toBeTruthy();
    expect(closedBadge.style.color).toBe('rgb(22, 163, 74)');
  });

  it('(ج) execution_unknown يُعرَض رماديّاً بـnote_ar لا «نُفِّذ»/أخضر', () => {
    stub(qData(SAMPLE));
    render(<ExecutionFeedbackPage />);
    // الملاحظة الصادقة معروضة.
    expect(screen.getByText(/لا قيد في سجلّ التنفيذ — لا يُفترَض مُنفَّذاً/)).toBeInTheDocument();
    // execution_outcome=null ⇒ «غير مُسجَّل» (لا «نُفِّذ» مُختلَق).
    expect(screen.getByText('غير مُسجَّل')).toBeInTheDocument();
    // شارة الحالة رماديّة (#9ca3af) لا خضراء (#16a34a).
    const unknownBadge = screen.getAllByText('يحتاج بيانات (غير مُسجَّل)').find(
      (el) => el.tagName.toLowerCase() === 'span' && el.className.includes('rounded-full'),
    ) as HTMLElement;
    expect(unknownBadge).toBeTruthy();
    expect(unknownBadge.style.color).toBe('rgb(156, 163, 175)');
    expect(unknownBadge.style.color).not.toBe('rgb(22, 163, 74)');
  });

  it('(د) executed_unmeasured كهرمانيّ لا نجاح (outcome_success=null ⇒ «—»)', () => {
    stub(qData(SAMPLE));
    render(<ExecutionFeedbackPage />);
    // شارة executed_unmeasured كهرمانيّة (#d97706).
    const amberBadge = screen.getAllByText('نُفِّذ بلا قياس').find(
      (el) => el.tagName.toLowerCase() === 'span' && el.className.includes('rounded-full'),
    ) as HTMLElement;
    expect(amberBadge).toBeTruthy();
    expect(amberBadge.style.color).toBe('rgb(217, 119, 6)');
    expect(amberBadge.style.color).not.toBe('rgb(22, 163, 74)'); // ليس أخضر/نجاح
    // النتيجة غير المقيسة تُعرَض «—» (في خلايا outcome_success لقرارين بلا قياس).
    expect(screen.getAllByText('—').length).toBeGreaterThanOrEqual(1);
  });

  it('(هـ) closure_rate:null ⇒ «غير محسوبة» لا 0%', () => {
    stub(qData({
      ...SAMPLE,
      closure_rate: null,
      totals: { executed: 0, failed: 0, measured: 0, closed_ok: 0 },
    }));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText('غير محسوبة')).toBeInTheDocument();
    expect(screen.queryByText('0%')).not.toBeInTheDocument();
  });

  it('does not present unavailable outcome or failure evidence as measured zeros', () => {
    stub(qData({
      ...SAMPLE,
      decisions: [SAMPLE.decisions[1]], decision_count: 1,
      by_status: { closed_ok: 0, executed_off_plan: 0, executed_unmeasured: 1, execution_failed: 0, execution_unknown: 0 },
      totals: { executed: 1, failed: 0, measured: 0, closed_ok: 0 }, closure_rate: null,
      provenance: {
        ...SAMPLE.provenance, independent_outcome_source: 'unavailable', execution_failure_source: 'unavailable',
        decision_window_limit: 200, decision_window_may_be_truncated: true, execution_evidence_truncated: true,
      },
    }));
    render(<ExecutionFeedbackPage />);
    expect(within(screen.getByText('نتائج مقيسة').parentElement!).getByText('غير متاح')).toBeInTheDocument();
    expect(within(screen.getByText('حلقات مغلقة').parentElement!).getByText('غير متاح')).toBeInTheDocument();
    for (const label of screen.getAllByText('فشل التنفيذ')) {
      expect(within(label.parentElement!).getByText('غير متاح')).toBeInTheDocument();
    }
    expect(screen.getByText(/آخر 200 قرار/)).toBeInTheDocument();
    expect(screen.getByText(/لم يُفحص كل دليل تنفيذ/)).toBeInTheDocument();
  });

  it('distinguishes wholly unavailable execution evidence from a covered zero', () => {
    stub(qData({
      ...SAMPLE, decisions: [SAMPLE.decisions[2]], decision_count: 1,
      by_status: { closed_ok: 0, executed_off_plan: 0, executed_unmeasured: 0, execution_failed: 0, execution_unknown: 1 },
      totals: { executed: 0, failed: 0, measured: 0, closed_ok: 0 }, closure_rate: null,
      provenance: { ...SAMPLE.provenance, execution_scope: 'unavailable',
        independent_outcome_source: 'unavailable', execution_failure_source: 'unavailable', decision_window_limit: 200 },
    }));
    render(<ExecutionFeedbackPage />);
    expect(within(screen.getByText('تنفيذ مثبت ضمن التغطية').parentElement!).getByText('غير متاح')).toBeInTheDocument();
    expect(within(screen.getByText('نُفِّذ بلا قياس').parentElement!).getByText('غير متاح')).toBeInTheDocument();
    expect(within(screen.getAllByText('يحتاج بيانات (غير مُسجَّل)')[0].parentElement!).getByText('1')).toBeInTheDocument();
    expect(screen.getByText('القرارات المعروضة')).toBeInTheDocument();
    expect(screen.queryByText('إجماليّ القرارات')).not.toBeInTheDocument();
  });

  it('retains a real zero when sources are available', () => {
    stub(qData({
      ...SAMPLE, decisions: [SAMPLE.decisions[1]], decision_count: 1,
      by_status: { closed_ok: 0, executed_off_plan: 0, executed_unmeasured: 1, execution_failed: 0, execution_unknown: 0 },
      totals: { executed: 1, failed: 0, measured: 0, closed_ok: 0 }, closure_rate: null,
      provenance: { ...SAMPLE.provenance, execution_scope: 'verified_automatic_water_delivery_only', decision_window_limit: 200, independent_outcome_source: 'available', execution_failure_source: 'available' },
    }));
    render(<ExecutionFeedbackPage />);
    expect(within(screen.getByText('نتائج مقيسة').parentElement!).getByText('0')).toBeInTheDocument();
    expect(within(screen.getByText('حلقات مغلقة').parentElement!).getByText('0')).toBeInTheDocument();
    expect(screen.queryByText('غير متاح')).not.toBeInTheDocument();
    expect(screen.getByText('القرارات المعروضة')).toBeInTheDocument();
  });

  it('exposes loading as a live status and does not show invented totals', () => {
    stub({ isLoading: true, isError: false, data: undefined, refetch: vi.fn() });
    render(<ExecutionFeedbackPage />);
    const loading = screen.getByRole('status');
    expect(loading).toHaveAttribute('aria-busy', 'true');
    expect(within(loading).getByText(/جارٍ جلب رصد حلقة التنفيذ/)).toBeInTheDocument();
    expect(screen.queryByText('نتائج مقيسة')).not.toBeInTheDocument();
  });

  it('does not claim no persisted decisions when the bounded visible window is empty', () => {
    stub(qData({
      ...SAMPLE, decisions: [], decision_count: 0, closure_rate: null,
      provenance: { ...SAMPLE.provenance, decision_window_limit: 200, decision_window_may_be_truncated: true },
    }));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText(/لا قرارات ظاهرة ضمن النافذة المحدودة/)).toBeInTheDocument();
    expect(screen.queryByText(/لا قرارات مُدامة بعد/)).not.toBeInTheDocument();
  });

  it.each([
    [{ planned_volume_m3: 100, applied_volume_m3: 1 }, 'وصل الحقل 1 م³ من مخطَّط 100 م³'],
    [{ planned_volume_m3: 777, applied_volume_m3: 3.214 }, 'وصل الحقل 3.21 م³ من مخطَّط 777 م³'],
    [{ planned_volume_m3: 100, applied_volume_m3: 0 }, 'وصل الحقل 0 م³ من مخطَّط 100 م³'],
    [{ applied_volume_m3: 5 }, 'وصل الحقل 5 م³ من مخطَّط غير معروف'],
  ])('يعرض الماء الواصل بجانب المخطَّط %j', (delivery, text) => {
    stub(qData({
      ...SAMPLE,
      decisions: [SAMPLE.decisions[0], { ...SAMPLE.decisions[1], execution_evidence: { deliveries: [delivery] } }],
    }));
    render(<ExecutionFeedbackPage />);
    const lines = screen.getAllByText(/وصل الحقل/);
    expect(lines.map((line) => line.textContent)).toEqual([text]);
  });

  it('كلّ إيصالٍ لقرارٍ واحد له سطره', () => {
    stub(qData({
      ...SAMPLE,
      decisions: [{ ...SAMPLE.decisions[0], execution_evidence: { deliveries: [
        { planned_volume_m3: 100, applied_volume_m3: 40 }, { planned_volume_m3: 60, applied_volume_m3: 60 },
      ] } }],
    }));
    render(<ExecutionFeedbackPage />);
    expect(screen.getAllByText(/وصل الحقل/).map((line) => line.textContent)).toEqual([
      'وصل الحقل 40 م³ من مخطَّط 100 م³', 'وصل الحقل 60 م³ من مخطَّط 60 م³',
    ]);
  });

  it('(و) بانر القراءة فقط + بانر الصدق provenance.note_ar حاضران', () => {
    stub(qData(SAMPLE));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText(/رصد قراءة فقط — لا إصدار أوامر ولا إعادة تنفيذ/)).toBeInTheDocument();
    // عبارة «حالات الحلقة من سجلّات مُدامة فقط» تظهر في عنوان البانر ونصّ provenance.note_ar معاً.
    expect(screen.getAllByText(/حالات الحلقة من سجلّات مُدامة فقط/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/ولا تُفترَض حالة دون قيد/)).toBeInTheDocument();
  });

  it('(ز) 404 ⇒ إشعار «الميزة غير مُفعَّلة»', () => {
    stub(qError(404));
    render(<ExecutionFeedbackPage />);
    expect(screen.getByText(/الميزة غير مُفعَّلة/)).toBeInTheDocument();
    expect(screen.getAllByText(/FEATURE_EXECUTION_FEEDBACK/).length).toBeGreaterThanOrEqual(1);
  });

  it('(ح) 503/خطأ آخر ⇒ حالة خطأ صادقة (لا تلفيق)', () => {
    stub(qError(503));
    render(<ExecutionFeedbackPage />);
    // UI2: تعطل التوفّر (503) ⇒ حالة متدهورة صادقة
    expect(screen.getByText('تعمل رصد حلقة التنفيذ في وضع متدهور')).toBeInTheDocument();
  });
});
