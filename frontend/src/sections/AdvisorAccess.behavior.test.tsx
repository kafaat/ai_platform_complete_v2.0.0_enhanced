import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { resetSession, session } from '../test/fixtures/decisionSession';
import { canAccess } from '../lib/permissions';
import { kongApi } from '../services/api';
import ApprovalsConsolePage from './ApprovalsConsolePage';
import { ChatbotPage } from './ChatbotPage';

const active = vi.hoisted(() => ({ fieldId: 'field-A' }));
vi.mock('../hooks/useSelectedField', () => ({ useSelectedField: () => active }));
const dispatchPath = '/api/v1/decision/dispatch/decisions';
const pendingPath = '/api/ai-agronomist/approvals/pending';
const healthPath = '/api/ai-agronomist/healthz';
const replaySupport = { request_replay_supported: true };
const modelPath = '/api/v1/ai/models';
const modelStorageKey = 'sahool.ai.model';
const modelCatalog = {
  available: true,
  default_model: 'local-default',
  models: [{ id: 'local-default', label: 'Default' }, { id: 'local-second', label: 'Second' }],
};
const pending = { id: 'a1', tool: 'test-tool', requested_by: '17', status: 'pending' };
function show(page: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter>{page}</MemoryRouter></QueryClientProvider>);
  return client;
}
function network(onRead: (path: string) => unknown = () => ({})) {
  return vi.spyOn(kongApi, 'get').mockImplementation(async path => ({ data: await onRead(path) }));
}
function mockChatReply() {
  return vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { answer_ar: 'جواب', harness: { pending_approvals: [pending] } } });
}
function sendQuestion(text = 'سؤال') {
  const input = screen.getByRole('textbox');
  fireEvent.change(input, { target: { value: text } });
  fireEvent.submit(input.closest('form')!);
}
async function submitQuestion() {
  sendQuestion();
  await screen.findByTestId('ai-approval-card');
}
async function ask() {
  const post = mockChatReply();
  show(<ChatbotPage />);
  await submitQuestion();
  return post;
}
beforeEach(() => { active.fieldId = 'field-A'; session('owner'); Element.prototype.scrollIntoView = vi.fn(); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); resetSession(); });

describe('advisor model choice', () => {
  afterEach(() => localStorage.removeItem(modelStorageKey));

  it.each([
    ['unresolved', () => new Promise(() => undefined)],
    ['unreachable', () => Promise.reject(new Error('catalog unavailable'))],
    ['unavailable', () => ({ ...modelCatalog, available: false })],
    ['missing availability', () => ({ ...modelCatalog, available: undefined })],
  ] as const)('uses the server default while the model catalog is %s', async (_, readCatalog) => {
    localStorage.setItem(modelStorageKey, 'local-second');
    network(path => path === modelPath ? readCatalog() : {});
    const post = mockChatReply();
    await act(async () => { show(<ChatbotPage />); });
    expect(screen.queryByRole('combobox', { name: 'نموذج الذكاء' })).not.toBeInTheDocument();
    await submitQuestion();
    expect(post.mock.calls[0][1]).not.toHaveProperty('model');
  });

  it('uses the server default when the saved preference is absent from the available catalog', async () => {
    localStorage.setItem(modelStorageKey, 'old-model');
    network(path => path === modelPath ? modelCatalog : {});
    const post = mockChatReply();
    show(<ChatbotPage />);
    expect(await screen.findByRole('combobox', { name: 'نموذج الذكاء' })).toHaveValue('local-default');
    await submitQuestion();
    expect(post.mock.calls[0][1]).not.toHaveProperty('model');
  });

  it('hides the picker when malformed and duplicate entries leave only one valid option', async () => {
    localStorage.setItem(modelStorageKey, 'blank-label');
    network(path => path === modelPath ? {
      ...modelCatalog,
      models: [null, { id: 'blank-label', label: ' ' }, modelCatalog.models[0], modelCatalog.models[0]],
    } : {});
    const post = mockChatReply();
    await act(async () => { show(<ChatbotPage />); });
    expect(screen.queryByRole('combobox', { name: 'نموذج الذكاء' })).not.toBeInTheDocument();
    await submitQuestion();
    expect(post.mock.calls[0][1]).not.toHaveProperty('model');
  });

  it('sends a stored preference after the available catalog confirms it', async () => {
    localStorage.setItem(modelStorageKey, 'local-second');
    network(path => path === modelPath ? modelCatalog : {});
    const post = mockChatReply();
    show(<ChatbotPage />);
    expect(await screen.findByRole('combobox', { name: 'نموذج الذكاء' })).toHaveValue('local-second');
    await submitQuestion();
    expect(post.mock.calls[0][1]).toMatchObject({ model: 'local-second' });
  });
});

describe('advisor workflow', () => {
  it('lets the gateway complete a field question and sends only the selected field identity', async () => {
    network();
    const post = await ask();
    expect(post).toHaveBeenCalledWith('/api/ai-agronomist/chat', expect.objectContaining({ field_id: 'field-A' }), expect.objectContaining({ timeout: 120000 }));
    expect(post.mock.calls[0][1]).not.toHaveProperty('current_field_state');
    expect(post.mock.calls[0][2]?.headers).toBeUndefined();
  });
  it('retries the original keyed turn after an uncertain result, even when the selected field changes', async () => {
    network(path => path === healthPath ? replaySupport : {});
    const post = mockChatReply().mockRejectedValueOnce({
      response: { status: 503, data: { detail: 'advisor_idempotency_result_unconfirmed' } },
    }).mockRejectedValueOnce({
      response: { status: 409, data: { detail: 'advisor_request_in_progress_or_unconfirmed' } },
    });
    show(<ChatbotPage />);
    await screen.findByText(/المستشار متّصل/);

    sendQuestion();
    const retry = await screen.findByRole('button', { name: 'أعد محاولة السؤال' });
    const first = post.mock.calls[0];
    const replayKey = first[2]?.headers?.['Idempotency-Key'];
    expect(replayKey).toMatch(/^[0-9a-f]{32}$/);
    expect(post).toHaveBeenCalledTimes(1);

    active.fieldId = 'field-B';
    fireEvent.click(retry);
    fireEvent.click(await screen.findByRole('button', { name: 'أعد محاولة السؤال' }));
    await screen.findByTestId('ai-approval-card');
    expect(post).toHaveBeenCalledTimes(3);
    expect(screen.getAllByText('سؤال')).toHaveLength(1);
    for (const replay of post.mock.calls.slice(1)) {
      expect(replay[1]).toEqual(first[1]);
      expect(replay[2]?.headers?.['Idempotency-Key']).toBe(replayKey);
    }

    sendQuestion('سؤال آخر');
    await waitFor(() => expect(post).toHaveBeenCalledTimes(4));
    expect(post.mock.calls[3][1]).toMatchObject({ field_id: 'field-B' });
    expect(post.mock.calls[3][2]?.headers?.['Idempotency-Key']).not.toBe(replayKey);
  });
  it('keeps the previous request when the server stops advertising replay', async () => {
    let health: { request_replay_supported?: boolean } = replaySupport;
    network(path => path === healthPath ? health : {});
    const post = mockChatReply().mockRejectedValueOnce(new Error('Network Error'));
    show(<ChatbotPage />);
    await screen.findByText(/المستشار متّصل/);
    sendQuestion();
    const retry = await screen.findByRole('button', { name: 'أعد محاولة السؤال' });

    health = {};
    // Run the typewriter to completion without depending on real-time scheduling.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      await act(async () => { fireEvent.click(retry); });
      act(() => { vi.advanceTimersByTime(1000); });
      expect(screen.getByText(/إعادة الطلب غير متاحة على الخادم الحالي/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
    expect(post).toHaveBeenCalledTimes(1);

    health = replaySupport;
    fireEvent.click(screen.getByRole('button', { name: 'أعد محاولة السؤال' }));
    await screen.findByTestId('ai-approval-card');
    expect(post.mock.calls[1][2]?.headers?.['Idempotency-Key']).toBe(post.mock.calls[0][2]?.headers?.['Idempotency-Key']);
  });
  it('picks up replay support when the connection returns', async () => {
    let online = false;
    network(path => {
      if (path !== healthPath) return {};
      if (!online) throw new Error('offline');
      return replaySupport;
    });
    const post = mockChatReply();
    show(<ChatbotPage />);
    await screen.findByText('المستشار غير متاح في هذه البيئة');
    online = true;
    fireEvent(window, new Event('online'));
    await screen.findByText(/المستشار متّصل/);
    await submitQuestion();
    expect(post.mock.calls[0][2]?.headers?.['Idempotency-Key']).toMatch(/^[0-9a-f]{32}$/);
  });
  it('does not dispatch a retry after a session change during the capability probe', async () => {
    let finishProbe!: (value: typeof replaySupport) => void;
    const deferred = new Promise<typeof replaySupport>(resolve => { finishProbe = resolve; });
    let healthChecks = 0;
    network(path => path === healthPath && ++healthChecks === 2 ? deferred : replaySupport);
    const post = mockChatReply().mockRejectedValueOnce(new Error('Network Error'));
    show(<ChatbotPage />);
    await screen.findByText(/المستشار متّصل/);
    sendQuestion();
    fireEvent.click(await screen.findByRole('button', { name: 'أعد محاولة السؤال' }));
    await waitFor(() => expect(healthChecks).toBe(2));

    await act(async () => {
      session('owner', 'B', 19);
      finishProbe(replaySupport);
    });
    expect(post).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('سؤال')).not.toBeInTheDocument();
  });
  it('displays the selected field without fetching or presenting default-coordinate farm weather as injected evidence', async () => {
    const read = network(path => path.includes('ai-context-pack') ? { field_id: 'field-A', imagery_timeline: { total_dates: 7 } } : {});
    show(<ChatbotPage />);
    await screen.findByText('سجلات المؤشرات: 7');
    expect(read.mock.calls.map(([path]) => path)).not.toContain('/api/v1/weather/current');
    expect(screen.queryByText(/سياق مُحقَن/)).not.toBeInTheDocument();
  });
  it('counts unique acquisition dates even when several indicators cover the same day', async () => {
    network(path => path.includes('ai-context-pack') ? { field_id: 'field-A', imagery_timeline: { total_dates: 3, unique_scene_dates: 1 } } : {});
    show(<ChatbotPage />);
    await screen.findByText('تواريخ الالتقاط الفريدة: 1');
  });
  it.each([401, 403, 503])('keeps an unread dispatch queue distinct from an empty queue for HTTP %i', async status => {
    let failRead!: (error: unknown) => void;
    const deferred = new Promise((_, reject) => { failRead = reject; });
    network(path => path === dispatchPath ? deferred : {});
    show(<ApprovalsConsolePage />);
    expect(screen.getByText('جارٍ قراءة قرارات التوزيع…')).toBeInTheDocument();
    expect(screen.queryByText(/لا قرارات منتظِرة/)).not.toBeInTheDocument();
    await act(async () => { failRead({ response: { status } }); });
    const error = await screen.findByRole('alert');
    expect(error).toHaveTextContent(status === 503 ? /تعذّرت قراءة قرارات التوزيع/ : /صلاحية قراءة قرارات التوزيع/);
    expect(screen.queryByText(/لا قرارات منتظِرة/)).not.toBeInTheDocument();
  });
  it('says the dispatch decisions were not read when the stored session is another tenant', async () => {
    const read = network();
    sessionStorage.setItem('sahool_tenant_id', 'B');
    show(<ApprovalsConsolePage />);
    expect(await screen.findByText(/تعذّر التحقق من جلسة قراءة القرارات/)).toBeInTheDocument();
    expect(screen.queryByText(/لا قرارات منتظِرة/)).not.toBeInTheDocument();
    expect(read.mock.calls.map(([path]) => path)).not.toContain(dispatchPath);
  });
  it('marks prior dispatch rows as stale on outage, hides them after access denial, and scopes decisions to the signed-in tenant', async () => {
    let status = 200;
    network(path => {
      if (path !== dispatchPath) return {};
      if (status !== 200) throw { response: { status } };
      return { decisions: [{ decision_id: 'd1', state: 'pending_approval', action_type: `dispatch-${useAuthStore.getState().tenantId}` }] };
    });
    const client = show(<ApprovalsConsolePage />);
    await screen.findByText('dispatch-A');
    act(() => session('owner', 'B', 19));
    expect(screen.queryByText('dispatch-A')).not.toBeInTheDocument();
    await screen.findByText('dispatch-B');
    status = 503;
    await act(async () => { await client.invalidateQueries({ queryKey: ['dispatch-decisions'] }); });
    expect(await screen.findByRole('alert')).toHaveTextContent(/آخر قراءة ناجحة/);
    expect(screen.getByText('dispatch-B')).toBeInTheDocument();
    status = 403;
    await act(async () => { await client.invalidateQueries({ queryKey: ['dispatch-decisions'] }); });
    await waitFor(() => expect(screen.queryByText('dispatch-B')).not.toBeInTheDocument());
    expect(screen.queryByText(/لا قرارات منتظِرة/)).not.toBeInTheDocument();
  });
  it('retains the field of a completed answer when the selected field changes', async () => {
    network();
    await ask();
    const request = screen.getByTestId('ai-answer-field');
    expect(request).toHaveTextContent('field-A');
    active.fieldId = 'field-B';
    await act(async () => {
      fireEvent.change(screen.getByRole('textbox'), { target: { value: 'سؤال للحقل التالي' } });
    });
    expect(screen.getByText(/سياق الحقل.*field-B/)).toBeInTheDocument();
    expect(screen.getByTestId('ai-answer-field')).toHaveTextContent('field-A');
  });
  it.each([403, 503])('shows a queue read failure for HTTP %i without claiming every request was decided', async status => {
    network(path => { if (path === pendingPath) throw { response: { status } }; return {}; });
    show(<ApprovalsConsolePage />);
    await waitFor(() => expect(screen.queryByText('جارٍ القراءة…')).not.toBeInTheDocument());
    expect(screen.queryByText(/كلّ أدوات الوكيل الحسّاسة/)).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(/الموافقات/);
  });
  it('keeps the previous pending items read-only after a transient refresh failure, and hides them after authorization is lost', async () => {
    let status = 200;
    network(path => {
      if (path !== pendingPath) return {};
      if (status !== 200) throw { response: { status } };
      return { pending: [{ ...pending, requested_by: '18' }], count: 1 };
    });
    const client = show(<ApprovalsConsolePage />);
    await screen.findByText('test-tool');
    expect(screen.getByRole('button', { name: 'اعتمِد' })).toBeEnabled();
    status = 503;
    await act(async () => { await client.invalidateQueries({ queryKey: ['pending-agent-approvals'] }); });
    await screen.findByRole('alert');
    expect(screen.getByText('test-tool')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'اعتمِد' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'ارفض' })).toBeDisabled();
    status = 403;
    await act(async () => { await client.invalidateQueries({ queryKey: ['pending-agent-approvals'] }); });
    await waitFor(() => expect(screen.queryByText('test-tool')).not.toBeInTheDocument());
  });
  it('lets an expert review agent tools without exposing management decisions or approving their own request', async () => {
    session('expert'); network(() => ({ pending: [pending], count: 1 }));
    show(<ApprovalsConsolePage />);
    expect(canAccess('expert', 'approvals-console')).toBe(true);
    await screen.findByText('test-tool');
    expect(screen.getByRole('button', { name: 'اعتمِد' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'ارفض' })).toBeEnabled();
    expect(screen.queryByText(/مرشّحات القرار بانتظار المراجعة/)).not.toBeInTheDocument();
  });
  it('reloads pending approvals under a different tenant before offering actions', async () => {
    network(path => path === pendingPath ? { pending: [{ ...pending, tool: `tool-${useAuthStore.getState().tenantId}` }], count: 1 } : {});
    show(<ApprovalsConsolePage />);
    await screen.findByText('tool-A');
    act(() => session('owner', 'B', 19));
    expect(screen.queryByText('tool-A')).not.toBeInTheDocument();
    await screen.findByText('tool-B');
  });
  it.each([['owner', true], ['farmer', false]] as const)('shows no self-approval in chat for %s', async (role, mayDeny) => {
    session(role); network(); const post = await ask();
    expect(screen.getByTestId('ai-approval-approve')).toBeDisabled();
    const deny = screen.getByTestId('ai-approval-deny') as HTMLButtonElement;
    expect(deny.disabled).toBe(!mayDeny);
    await act(async () => { fireEvent.click(deny); });
    if (mayDeny) {
      expect(post).toHaveBeenLastCalledWith('/api/ai-agronomist/approvals/deny', { approval: pending, reason: 'denied_by_user' });
    } else {
      expect(post).toHaveBeenCalledTimes(1);
    }
  });
});

describe('advisor field evidence selection', () => {
  const imagery = {available: true, per_indicator: {
    ndvi: {available: true, dates: ['2024-02-29', {date:'2024-02-29'}, '2024-02-31', '2099-01-01']},
    ndre: {available: false, dates: ['2024-02-01']},
  }};
  const evidence = {schema: 'sahool.field_evidence.v1', causal_claim_permitted: false,
    scope: 'field', evidence_id: 'field-view:abc', state_digest: 'owner',
    edges: [{relation: 'has_observation', product: 'weather', source: 'owner', paths: ['/weather/rain_mm']}]};
  const response = { tenant_id: 'A', field_id: 'field-A', answer_ar: 'جواب',
    annotations: {field_evidence: evidence}, audit_event: {persisted:true} };

  it('sends an explicit acquisition day only for the selected field and marks unverified measurements', async () => {
    network(path => path.endsWith('/ai-context-pack')
      ? { tenant_id: 'A',field_id: active.fieldId, imagery_timeline: imagery } : {});
    const post = vi.spyOn(kongApi,'post').mockResolvedValue({data: response});
    show(<ChatbotPage />);
    const date = await screen.findByRole('combobox',{name:'تاريخ الصورة'});
    expect(date).toHaveValue('');
    expect(screen.getAllByRole('option')).toHaveLength(2);
    fireEvent.change(date, {target:{value:'2024-02-29'}});
    await act(async () => { sendQuestion(); });
    expect(post.mock.calls[0][1]).toEqual({field_id:'field-A',selected_imagery_date:'2024-02-29',
      question:'سؤال',language:'ar',final_k:5});
    expect(await screen.findByText(/لم يتأكد وجود قياسات/)).toBeVisible();
    expect(screen.queryByText(/مشاهدات مسجّلة للحقل/)).toBeNull();
    active.fieldId = 'field-B';
    fireEvent.change(screen.getByRole('textbox'), {target:{value:'حقل آخر'}});
    await waitFor(() => expect(screen.getByRole('combobox',{name:'تاريخ الصورة'})).toHaveValue(''));
    await act(async () => { sendQuestion(); });
    expect(post.mock.calls[1][1]).not.toHaveProperty('selected_imagery_date');
    expect(screen.queryByText(/مشاهدات مسجّلة للحقل/)).toBeNull();
  });

  it('corrects an ambiguous follow-up with a fresh key and consumes each selected date once', async () => {
    network(path => path === healthPath ? replaySupport : path.endsWith('/ai-context-pack')
      ? {tenant_id: 'A', field_id: active.fieldId, imagery_timeline: imagery} : {});
    const post = vi.spyOn(kongApi,'post').mockResolvedValue({data: response})
      .mockResolvedValueOnce({data: response})
      .mockRejectedValueOnce({response: {status: 422, data: {detail: {code: 'imagery_date_required', message_ar: 'untrusted'}}}});
    show(<ChatbotPage />);
    await screen.findByText(/المستشار متّصل/);
    const day = await screen.findByRole('combobox', {name:'تاريخ الصورة'});
    fireEvent.change(day, {target:{value:'2024-02-29'}});
    await act(async () => { sendQuestion('ماذا ترى؟'); });
    expect(day).toHaveValue('');
    const question = 'وماذا عن الثانية؟';
    await act(async () => { sendQuestion(question); });
    expect(post.mock.calls[1][1]).not.toHaveProperty('selected_imagery_date');
    expect(await screen.findByText(/حدّد تاريخ الصورة المقصودة/)).toBeVisible();
    expect(screen.queryByText('untrusted')).toBeNull();
    expect(screen.queryByRole('button', { name: 'أعد محاولة السؤال' })).toBeNull();
    expect(screen.getByRole('textbox')).toHaveValue(question);
    const send = screen.getByRole('button', {name:'إرسال السؤال'});
    expect(send).toBeDisabled();
    fireEvent.change(day, {target:{value:'2024-02-29'}});
    expect(post).toHaveBeenCalledTimes(2);
    await act(async () => { fireEvent.click(send); });
    expect(post.mock.calls[2][1]).toMatchObject({question, field_id:'field-A', selected_imagery_date:'2024-02-29'});
    const keys = post.mock.calls.map(call => call[2]?.headers?.['Idempotency-Key']);
    expect(new Set(keys).size).toBe(3);
    expect(keys.every(key => typeof key === 'string')).toBe(true);
    expect(day).toHaveValue('');
  });

  it('shows only the non-causal product inventory of a logged undated answer for this field', async () => {
    network();
    vi.spyOn(kongApi,'post').mockResolvedValue({data: response});
    show(<ChatbotPage />);
    await act(async () => { sendQuestion(); });
    expect(await screen.findByText(/مشاهدات مسجّلة للحقل.*الطقس/)).toBeVisible();
    expect(screen.queryByText(/field-view:abc/)).toBeNull();
  });
});

describe('specialist irrigation summary', () => {
  const proposal = {
    tenant_id:'A', field_id:'field-A', proposal_kind:'irrigation', owning_service:'sahool-platform',
    status:'awaiting_specialist_review', requires_human_review:true, approved:false,
    execution_allowed:false, executable:false, recommendation_only:true, computed_in_request:false,
    validity:{state:'current', basis:'owner_schedule_horizon',
      valid_from:new Date(Date.now()-60_000).toISOString(), valid_until:new Date(Date.now()+300_000).toISOString()},
    amounts:{dose:'private-dose'}, actions:['private-action'], source_record:{record_id:'private-id'},
  };
  it.each(['verified','no specialty','wrong field','expired','no receipt','execution allowed'])('specialist irrigation summary with %s', async mode => {
    network();
    vi.spyOn(kongApi,'post').mockResolvedValue({data: {
      tenant_id:'A',field_id:'field-A',answer_ar:'ملخص الحقل',audit_event:{
        status:'recorded',persisted:true,entity_id:'field-A',event_type:'ai.suggestion.generated',
        receipt_id:mode==='no receipt'?null:'c5375a10-0b9a-4c32-8477-8a99450dc47b',
      },
      engine_proposals:{schema_version:'sahool.engine_proposal_review.v1',tenant_id:'A',field_id:'field-A',
        verified_specialty:mode==='no specialty'?undefined:'irrigation', enabled:true, read_only:true,
        computed_in_request:false,requires_human_review:true,model_may_alter_amounts:false,
        proposals:[{...proposal,field_id:mode==='wrong field'?'another':'field-A',
          execution_allowed:mode==='execution allowed',
          validity:mode==='expired'?{...proposal.validity,valid_until:'2020-01-01T00:00:00Z'}:proposal.validity}],
      },
    }});
    show(<ChatbotPage />);
    await act(async () => { sendQuestion(); });
    expect(await screen.findByText('ملخص الحقل')).toBeVisible();
    expect(!!screen.queryByText(/بانتظار مراجعة المختص/)).toBe(mode==='verified');
    expect(document.body.textContent).not.toContain('private-');
  });
});

describe('scoped proposal review', () => {
  const boundary = { type: 'Polygon', coordinates: [[[44,15],[45,15],[45,16],[44,15]]] };
  const zone = { zone_id: 'one', productivity_class: 'high', geometry: boundary };
  const field = { field_id: 'field-A' };
  function Location() {
    const location = useLocation();
    return <output data-testid="handoff">{JSON.stringify([location.pathname, location.state])}</output>;
  }
  function propose(overrides = {}, capabilities = ['can_read_historical_imagery']) {
    network();
    const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {
      answer_ar: 'مسوّدة', tenant_id: 'A', ...field,
      harness: {sees: field, capabilities},
      tool_calls: [
        {tool: 'detect_field_boundaries', outcome: 'executed', data: {...field, proposed_boundaries: [{geometry: boundary}]}},
        {tool: 'generate_productivity_zones', outcome: 'executed', data: {...field, productivity_zones: [{...zone, rate: 999}]}},
        {tool: 'plan_soil_sampling', outcome: 'executed', data: {...field, soil_sampling_plan: {plan_id: 'P'},
          sample_points: [{sample_id: 'S', zone_id: 'one', point: {coordinates: [44,15]}}]}},
        {tool: 'generate_vra_prescription', outcome: 'executed', data: {...field, vra_prescription: {product_type: 'lime'},
          prescription_zones: [{zone_id: 'one', rate: 123}]}},
      ],
      ...overrides,
    } });
    const view = render(<MemoryRouter><ChatbotPage /><Location /></MemoryRouter>);
    sendQuestion();
    return {post, view};
  }

  it('validates the edited outline, isolates the draft question and submits only a read tool', async () => {
    const {post} = propose();
    fireEvent.click(await screen.findByTestId('field-boundary-edit'));
    const editor = screen.getByLabelText(/تعديل حدود التحليل/);
    const confirm = screen.getByRole('button', {name: 'إرسال للتحليل فقط'});
    fireEvent.change(editor, {target: {value: '{"type":"Polygon","coordinates":[[[1,2],[1,2]]]}' }});
    expect(confirm).toBeDisabled();
    expect(post).toHaveBeenCalledTimes(1);
    const changed = {...boundary, coordinates: [[[41,15],[44,15],[44,16],[41,15]]]};
    fireEvent.change(editor, {target: {value: JSON.stringify({...changed, extra: true})}});
    fireEvent.click(confirm);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(post.mock.calls[1][1]).toMatchObject({...field, tool_calls: [
      {tool:'generate_productivity_zones', params:{...field, boundary:changed}},
    ]});
    expect(JSON.stringify(post.mock.calls[1][1])).not.toContain('extra');
    expect(post.mock.calls[1][2]).toHaveProperty('expectedAuthScope', JSON.stringify(['A','17']));
  });

  it('cancels the sampling preview and strips stray rates from a confirmed request', async () => {
    const {post} = propose();
    const plan = await screen.findByTestId('productivity-zones-soil-sampling');
    fireEvent.click(plan);
    fireEvent.click(screen.getByRole('button', {name:'إلغاء'}));
    expect(post).toHaveBeenCalledTimes(1);
    fireEvent.click(plan);
    fireEvent.click(screen.getByRole('button', {name: 'إرسال للتحليل فقط'}));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect((post.mock.calls[1][1] as {tool_calls: unknown[]}).tool_calls).toEqual([
      {tool:'plan_soil_sampling', params:{...field, sampling_strategy:'zone', zones:[zone]}},
    ]);
  });

  it('invalidates a preview and sampling links on field switch', async () => {
    const {view, post} = propose();
    fireEvent.click(await screen.findByTestId('field-boundary-accept'));
    active.fieldId = 'field-B';
    await act(async () => view.rerender(<MemoryRouter><ChatbotPage /><Location /></MemoryRouter>));
    expect(screen.queryByRole('group', {name:'مراجعة التحليل'})).toBeNull();
    expect(screen.queryByText('تسجيل عينة من هذه النقطة')).toBeNull();
    expect(screen.queryByTestId('vra-approve')).toBeNull();
    active.fieldId = 'field-A';
    await act(async () => view.rerender(<MemoryRouter><ChatbotPage /><Location /></MemoryRouter>));
    expect(screen.queryByRole('group', {name:'مراجعة التحليل'})).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each([{tenant_id:'other'}, {field_id:'other'}, {harness:{sees:{field_id:'other'}}}])(
    'does not offer a scoped action for a mismatched reply %j', async overrides => {
      propose(overrides);
      await screen.findByTestId('vra-prescription-panel');
      expect(screen.queryByTestId('vra-approve')).toBeNull();
      expect(screen.queryByTestId('field-boundary-edit')).toBeNull();
      expect(screen.queryByTestId('soil-sampling-accept')).toBeNull();
      expect(screen.queryByText('تسجيل عينة من هذه النقطة')).toBeNull();
    });

  it('withholds analysis without a grant, hides locally and restores without sending decisions', async () => {
    const {post} = propose({}, []);
    fireEvent.click(await screen.findByTestId('productivity-zones-reject'));
    expect(screen.queryByTestId('productivity-zones-panel')).toBeNull();
    fireEvent.click(screen.getByText('استعادة العرض'));
    expect(screen.getByTestId('productivity-zones-panel')).toBeVisible();
    expect(screen.queryByTestId('productivity-zones-soil-sampling')).toBeNull();
    expect(screen.queryByTestId('field-boundary-accept')).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it.each([['vra-approve','prescriptions'], ['vra-refine','lab-sampling'], ['soil-sampling-vra-next','prescriptions']])(
    'passes only the current field from %s to %s', async (action, page) => {
      const {post} = propose();
      fireEvent.click(await screen.findByTestId(action));
      expect(JSON.parse(screen.getByTestId('handoff').textContent!)).toEqual(['/health/'+page, {fieldId:'field-A'}]);
      expect(screen.getByTestId('vra-export-disabled')).toBeDisabled();
      expect(post).toHaveBeenCalledTimes(1);
    });
  it('downloads only draft features for the current field without rates or approval', async () => {
    const {post, view} = propose();
    const urls = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:test');
    const links: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function(this: HTMLAnchorElement) {
      links.push(this.download);
    });
    fireEvent.click(await screen.findByTestId('productivity-zones-accept'));
    fireEvent.click(screen.getByTestId('soil-sampling-accept'));
    expect(links).toEqual(['sahool-zones-draft.geojson', 'sahool-samples-draft.geojson']);
    view.unmount();
    const read = (blob: Blob) => new Promise<string>(resolve => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.readAsText(blob);
    });
    const drafts = await Promise.all(urls.mock.calls.map(([blob]) => read(blob as Blob)));
    for (const text of drafts) {
      expect(JSON.parse(text).features[0].properties).toMatchObject({...field, status:'draft'});
      expect(text).not.toContain('rate');
    }
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('withholds the download and registration of an invalid sample point', async () => {
    propose({tool_calls:[{tool:'plan_soil_sampling', outcome:'executed', data:{
      ...field, soil_sampling_plan:{plan_id:'P'},
      sample_points:[{sample_id:'S', zone_id:'one', point:{coordinates:[181,15]}}],
    }}]});
    await screen.findByTestId('soil-sampling-planner-panel');
    expect(screen.queryByText('تسجيل عينة من هذه النقطة')).toBeNull();
    expect(screen.queryByTestId('soil-sampling-accept')).toBeNull();
  });
});
