import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { CorrectiveFindings } from './CorrectiveFindings';

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false }));
});

const field = '/api/v1/field-tasks/fields/wheat';
const list = field + '/corrective-findings';
const scope = { expectedAuthScope: JSON.stringify(['tenant', '6']) };
const approved = { evidence_approved: true, approved_evidence: { version: 3 } };
const row = {
  finding_id: 'f-1', title: 'تسرّب في الوصلة', severity: 'major', state: 'open', revision: 1, owner_user_id: '5',
  due_at: '2026-12-20T00:00:00Z', overdue: true, equipment_id: null as string | null, asset_id: null,
  standard_ref: null as string | null, clause_id: null as string | null,
};
const raised = { revision: 1, action: 'raise', owner_user_id: '5', due_at: row.due_at, actor: '6', note: 'الوصلة رطبة',
  maintenance_id: null, evidence_task_id: null, evidence_version: null, occurred_at: '2026-12-10T00:00:00Z' };
const detail = { ...row, allowed_actions: ['plan'], events: [raised] };

function signIn(role = 'owner', token = 'fixture-token') {
  const user = { id: '6', email: 'a@example.test', role, tenant_id: 'tenant', full_name: 'A' } as never;
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({ token, tenantId: 'tenant', isAuthenticated: true, isDemoMode: false, user }));
}

async function open({ role = 'owner', findings = [row] as unknown[], one = detail as unknown, handoff = approved as unknown, truncated = false } = {}) {
  signIn(role);
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === list) return { data: { findings, truncated } };
    if (url === list + '/f-1') return { data: one };
    if (url === field + '/tasks/t1/handoff' && handoff instanceof Error) throw handoff;
    if (url === field + '/tasks/t1/handoff') return { data: handoff };
    if (url === field + '/inspection-assignees') return { data: { assignees: [{ id: 5, full_name: 'سالم' }] } };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <CorrectiveFindings fieldId="wheat" taskId="t1" />
  </QueryClientProvider>);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'المخالفات والإجراءات التصحيحية' }));
  return get;
}
const write = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const refuse = (detailCode: unknown) => Object.assign(new Error('refused'), { response: { data: { detail: detailCode } } });
const show = async () => fireEvent.click(await screen.findByRole('button', { name: row.title }));

it('names a late finding, its owner and what it waits for, and says when the list is cut', async () => {
  await open({ truncated: true });
  expect(await screen.findByText(/كبيرة · مفتوحة بلا خطة/)).toHaveTextContent('المسؤول 5');
  expect(screen.getByText(/· متأخرة/)).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent('أول مئة مخالفة فقط');
});

it('raises a finding on the approved version, and repeats the same request with the same id', async () => {
  await open({ findings: [] });
  expect(await screen.findByText('لا مخالفات مسجلة على هذا الحقل.')).toBeInTheDocument();
  fireEvent.click(await screen.findByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' }));
  await screen.findByRole('option', { name: 'سالم' });
  const button = screen.getByRole('button', { name: 'تسجيل المخالفة' });
  write('المخالفة', ' تسرّب ');
  write('الوصف وما يجب تصحيحه', 'الوصلة رطبة');
  write('المسؤول عن الإجراء', '5');
  expect(button).toBeDisabled();
  write('موعد الإنجاز', '2027-01-05T08:00');
  const post = vi.spyOn(kongApi, 'post').mockRejectedValueOnce(new Error('lost')).mockRejectedValueOnce(refuse('due_date_not_in_the_future'))
    .mockResolvedValue({ data: detail });
  fireEvent.click(button);
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الإجراء');
  fireEvent.click(button);
  await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('اختر موعدًا لم يمضِ.'));
  write('موعد الإنجاز', '2027-01-06T08:00');
  fireEvent.click(button);
  await waitFor(() => expect(screen.queryByLabelText('تسجيل مخالفة')).not.toBeInTheDocument());
  const [first, second, third] = post.mock.calls.map(([, body]) => body as Record<string, unknown>);
  expect(post).toHaveBeenNthCalledWith(1, list, {
    source_task_id: 't1', source_evidence_version: 3, severity: 'major', title: 'تسرّب', note: 'الوصلة رطبة',
    owner_user_id: 5, due_at: new Date('2027-01-05T08:00').toISOString(), client_operation_id: first.client_operation_id,
  }, scope);
  expect(second).toEqual(first);
  expect(third.client_operation_id).not.toBe(first.client_operation_id);
});

it('keeps the id of a request whose answer was lost, and reads the list again', async () => {
  const get = await open({ findings: [] });
  const raise = async (title: string) => {
    fireEvent.click(await screen.findByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' }));
    await screen.findByRole('option', { name: 'سالم' });
    write('المخالفة', title);
    write('الوصف وما يجب تصحيحه', 'رطوبة');
    write('المسؤول عن الإجراء', '5');
    write('موعد الإنجاز', '2027-01-05T08:00');
    fireEvent.click(screen.getByRole('button', { name: 'تسجيل المخالفة' }));
  };
  const post = vi.spyOn(kongApi, 'post').mockRejectedValueOnce(new Error('lost')).mockResolvedValue({ data: detail });
  const reads = () => get.mock.calls.filter(([url]) => url === list).length;
  await screen.findByText(/لا مخالفات/);
  const before = reads();
  await raise('تسرّب');
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الإجراء');
  await waitFor(() => expect(reads()).toBe(before + 1));
  // The whole section is closed and opened, and the same finding written again.
  const section = screen.getByRole('button', { name: 'المخالفات والإجراءات التصحيحية' });
  fireEvent.click(section);
  fireEvent.click(section);
  await raise('تسرّب');
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.queryByLabelText('تسجيل مخالفة')).not.toBeInTheDocument());
  // Once it is answered, the same words are another finding.
  await raise('تسرّب');
  await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
  await waitFor(() => expect(screen.queryByLabelText('تسجيل مخالفة')).not.toBeInTheDocument());
  const ids = post.mock.calls.map(([, body]) => (body as { client_operation_id: string }).client_operation_id);
  expect(ids[1]).toBe(ids[0]);
  expect(ids[2]).not.toBe(ids[0]);
});

it('says so when it cannot tell whether the inspection is approved, instead of calling it unapproved', async () => {
  await open({ handoff: new Error('503'), one: { ...detail, state: 'action_done', revision: 3, allowed_actions: ['close'] } });
  await show();
  expect(await screen.findByText(/تعذّر معرفة هل نتيجة هذا التفتيش معتمدة/)).toHaveAttribute('role', 'alert');
  await screen.findByLabelText('الملاحظة');
  write('الملاحظة', 'لا تسرّب');
  expect(screen.getByRole('button', { name: 'إغلاق بعد التحقق' })).toBeDisabled();
  expect(screen.queryByText(/بعد اعتماد نتيجة|بطاقة تفتيش جديد معتمد/)).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' })).not.toBeInTheDocument();
});

// As the service answers: the same instant, written in its own way.
const planned = { ...raised, revision: 2, action: 'plan', note: 'استبدال الوصلة',
  due_at: new Date('2027-01-05T08:00').toISOString().replace('.000Z', '+00:00') };
it.each([
  ['stored', planned, ''],
  ['stored from another tab for another owner', { ...planned, owner_user_id: '7' }, 'استبدال الوصلة'],
  ['stored from another tab with another note', { ...planned, note: 'شدّ الوصلة' }, 'استبدال الوصلة'],
  ['stored from another tab for another date', { ...planned, due_at: '2027-02-01T08:00:00+00:00' }, 'استبدال الوصلة'],
  ['stored from another tab with a maintenance record', { ...planned, maintenance_id: 'mnt_9' }, 'استبدال الوصلة'],
  ['refused, for one stored from another tab', planned, 'استبدال الوصلة',
    refuse('finding_revision_conflict'), 'تغيّرت المخالفة منذ فتحها'],
  ['refused, because the account was stopped', null, 'استبدال الوصلة',
    refuse('account_inactive_or_role_changed'), 'حسابك موقوف أو تغيّر دوره'],
  ['stored by somebody else', { ...planned, actor: '9' }, 'استبدال الوصلة'],
  ['not stored', null, 'استبدال الوصلة'],
])('a plan whose answer was lost does not stay ready to be sent again when it was %s', async (_name, event, left, answered: Error = new Error('lost'), said = 'تعذّر تأكيد الإجراء') => {
  const get = await open();
  await show();
  await screen.findByRole('option', { name: 'سالم' });
  write('الملاحظة', 'استبدال الوصلة');
  write('المسؤول عن الإجراء', '5');
  write('موعد الإنجاز', '2027-01-05T08:00');
  const answer = get.getMockImplementation()!;
  let end = () => {};
  vi.spyOn(kongApi, 'post').mockImplementation(() => new Promise((_, reject) => { end = () => reject(answered); }));
  const reads = get.mock.calls.filter(([url]) => url === list + '/f-1').length;
  fireEvent.click(screen.getByRole('button', { name: 'تسجيل خطة الإجراء' }));
  await waitFor(() => expect(screen.getByLabelText('الملاحظة')).toBeDisabled()); // nothing typed now would be wiped
  if (event) get.mockImplementation(async url => url === list + '/f-1'
      ? { data: { ...detail, state: 'action_planned', revision: 2, events: [raised, event] } } : answer(url));
  end();
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === list + '/f-1')).toHaveLength(reads + 1));
  if (left) expect(await screen.findByRole('alert')).toHaveTextContent(said);
  else await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
  await waitFor(() => expect(screen.getByLabelText('الملاحظة')).toHaveValue(left));
});

it.each([
  ['an unapproved result', { evidence_approved: false, approved_evidence: { version: 3 } }],
  ['no result', { approved_evidence: null }],
])('offers no new finding on %s', async (_name, handoff) => {
  await open({ handoff });
  expect(await screen.findByText('تُسجَّل المخالفة بعد اعتماد نتيجة هذا التفتيش.')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' })).not.toBeInTheDocument();
});

it('offers a worker no new finding, and only the actions the server allows', async () => {
  await open({ role: 'worker', one: { ...detail, state: 'action_planned', revision: 2, allowed_actions: ['complete'] } });
  await show();
  expect(await screen.findByRole('button', { name: 'تأكيد تنفيذ الإجراء' })).toBeDisabled();
  expect(screen.queryByRole('button', { name: 'إغلاق بعد التحقق' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' })).not.toBeInTheDocument();
  expect(screen.queryByLabelText('موعد الإنجاز')).not.toBeInTheDocument();
});

it('lets an agronomist name the owner by account number, without the list they may not read', async () => {
  const get = await open({ role: 'agronomist' });
  fireEvent.click(await screen.findByRole('button', { name: 'مخالفة جديدة من هذا التفتيش' }));
  write('المخالفة', 'تسرّب');
  write('الوصف وما يجب تصحيحه', 'رطوبة');
  write('موعد الإنجاز', '2027-01-05T08:00');
  const account = screen.getByLabelText(/^رقم حساب المسؤول عن الإجراء/);
  for (const wrong of ['سالم', '2147483648']) {
    fireEvent.change(account, { target: { value: wrong } });
    expect(screen.getByRole('button', { name: 'تسجيل المخالفة' })).toBeDisabled();
    expect(screen.getByText('ليس رقم حساب صالحًا.')).toBeInTheDocument();
  }
  fireEvent.change(account, { target: { value: '٥' } });
  expect(account).toHaveValue('5');
  expect(screen.queryByText('ليس رقم حساب صالحًا.')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'تسجيل المخالفة' })).toBeEnabled();
  expect(get.mock.calls.some(([url]) => url.includes('assignees'))).toBe(false);
});

it('asks for the maintenance record before work on equipment is confirmed, and reads the record again', async () => {
  const get = await open({ one: { ...detail, state: 'action_planned', revision: 2, equipment_id: 'eqp_1', allowed_actions: ['complete'] } });
  await show();
  const button = await screen.findByRole('button', { name: 'تأكيد تنفيذ الإجراء' });
  write('الملاحظة', 'استُبدلت الوصلة');
  expect(button).toBeDisabled();
  // A number the service would refuse without naming the field is told here, before it is sent.
  write('رقم سجل الصيانة', 'صيانة ٩');
  expect(screen.getByRole('alert')).toHaveTextContent('أحرف لاتينية وأرقام');
  expect(button).toBeDisabled();
  for (const accepted of ['MNT-2026-9', 'mnt_9']) {
    write('رقم سجل الصيانة', accepted);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(button).toBeEnabled();
  }
  const reads = get.mock.calls.filter(([url]) => url === list + '/f-1').length;
  const post = vi.spyOn(kongApi, 'post').mockRejectedValue(refuse('maintenance_not_for_finding_equipment'));
  fireEvent.click(button);
  expect(await screen.findByRole('alert')).toHaveTextContent('سجل الصيانة لمعدّة أخرى.');
  expect(post).toHaveBeenCalledWith(list + '/f-1/actions',
    { action: 'complete', expected_revision: 2, note: 'استُبدلت الوصلة', maintenance_id: 'mnt_9' }, scope);
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === list + '/f-1')).toHaveLength(reads + 1));
  // What was written stays, so it can be corrected.
  expect(screen.getByLabelText('الملاحظة')).toHaveValue('استُبدلت الوصلة');
});

it('a maintenance number the service refuses holds back only what sends it', async () => {
  await open({ one: { ...detail, equipment_id: 'eqp_1', allowed_actions: ['plan', 'complete', 'close', 'reopen'] } });
  await show();
  await screen.findByRole('option', { name: 'سالم' });
  await screen.findByText(/يُغلَق بالنسخة المعتمدة 3/);
  write('الملاحظة', 'لا تسرّب');
  write('المسؤول عن الإجراء', '5');
  write('موعد الإنجاز', '2027-01-05T08:00');
  const enabled = () => ['تسجيل خطة الإجراء', 'تأكيد تنفيذ الإجراء', 'إغلاق بعد التحقق', 'إعادة فتح'].map(name =>
    !(screen.getByRole('button', { name }) as HTMLButtonElement).disabled);
  write('رقم سجل الصيانة', 'mnt_9');
  expect(enabled()).toEqual([true, true, true, true]);
  write('رقم سجل الصيانة', 'mnt 9');
  expect(enabled()).toEqual([false, false, true, true]);
});

it('closes with this inspection only when its result is approved', async () => {
  const done = { ...detail, state: 'action_done', revision: 3, allowed_actions: ['close', 'reopen'] };
  await open({ one: done });
  await show();
  const button = await screen.findByRole('button', { name: 'إغلاق بعد التحقق' });
  expect(await screen.findByText(/يُغلَق بالنسخة المعتمدة 3/)).toBeInTheDocument();
  expect(button).toBeDisabled();
  write('الملاحظة', 'لا تسرّب');
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: done });
  fireEvent.click(button);
  await waitFor(() => expect(post).toHaveBeenCalledWith(list + '/f-1/actions',
    { action: 'close', expected_revision: 3, note: 'لا تسرّب', evidence_task_id: 't1', evidence_version: 3 }, scope));
  await waitFor(() => expect(screen.getByLabelText('الملاحظة')).toHaveValue(''));
});

it.each([
  ['this inspection', { evidence_task_id: 't1', evidence_version: 3 }, ''],
  ['another inspection', { evidence_task_id: 't2', evidence_version: 3 }, 'لا تسرّب'],
  ['another version of it', { evidence_task_id: 't1', evidence_version: 2 }, 'لا تسرّب'],
])('a closing whose answer was lost is recognised only when it was stored with %s', async (_name, evidence, left) => {
  const done = { ...detail, state: 'action_done', revision: 3, allowed_actions: ['close', 'reopen'] };
  const get = await open({ one: done });
  await show();
  await screen.findByText(/يُغلَق بالنسخة المعتمدة 3/);
  write('الملاحظة', 'لا تسرّب');
  const answer = get.getMockImplementation()!;
  const closed = { ...done, state: 'closed', revision: 4, allowed_actions: ['reopen'],
    events: [raised, { ...raised, revision: 4, action: 'close', note: 'لا تسرّب', ...evidence }] };
  vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    get.mockImplementation(async url => url === list + '/f-1' ? { data: closed } : answer(url));
    throw new Error('lost');
  });
  fireEvent.click(screen.getByRole('button', { name: 'إغلاق بعد التحقق' }));
  await screen.findByText(/أغلق المخالفة/);
  if (left) expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الإجراء');
  else await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
  await waitFor(() => expect(screen.getByLabelText('الملاحظة')).toHaveValue(left));
});

it('does not close without an approved inspection, though it can reopen', async () => {
  await open({ handoff: {}, one: { ...detail, state: 'action_done', revision: 3, allowed_actions: ['close', 'reopen'] } });
  await show();
  expect(await screen.findByText(/افتح المخالفة من بطاقة تفتيش جديد معتمد/)).toBeInTheDocument();
  write('الملاحظة', 'عاد التسرّب');
  expect(screen.getByRole('button', { name: 'إغلاق بعد التحقق' })).toBeDisabled();
  expect(screen.getByRole('button', { name: 'إعادة فتح' })).toBeEnabled();
});

it('says that a named clause was not checked against its standard', async () => {
  await open({ one: { ...detail, standard_ref: 'fao56@1998', clause_id: '7.2' } });
  await show();
  expect(await screen.findByText(/fao56@1998 · 7\.2/)).toHaveTextContent('لم يُراجَع على نص المعيار');
});

it('says so when the findings cannot be read, and never shows an empty field instead', async () => {
  signIn();
  vi.spyOn(kongApi, 'get').mockRejectedValue(new Error('503'));
  render(<QueryClientProvider client={new QueryClient()}><CorrectiveFindings fieldId="wheat" taskId="t1" /></QueryClientProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'المخالفات والإجراءات التصحيحية' }));
  expect(await screen.findByText('تعذّر جلب مخالفات الحقل')).toHaveAttribute('role', 'alert');
  expect(screen.queryByText(/لا مخالفات/)).not.toBeInTheDocument();
});

it('drops what was written when another login opens', async () => {
  await open();
  await show();
  await screen.findByRole('button', { name: 'تسجيل خطة الإجراء' });
  write('الملاحظة', 'old-login-only');
  signIn('owner', 'fixture-new-token');
  await waitFor(() => expect(screen.queryByLabelText('الملاحظة')).not.toBeInTheDocument());
  expect(await screen.findByRole('button', { name: row.title })).toHaveAttribute('aria-expanded', 'false');
});

it('plans the action only with an owner and a date, then reads the field again', async () => {
  const get = await open();
  await show();
  const button = await screen.findByRole('button', { name: 'تسجيل خطة الإجراء' });
  await screen.findByRole('option', { name: 'سالم' });
  write('الملاحظة', 'استبدال الوصلة');
  write('المسؤول عن الإجراء', '5');
  expect(button).toBeDisabled();
  write('موعد الإنجاز', '2027-01-05T08:00');
  const reads = get.mock.calls.filter(([url]) => url === list).length;
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: detail });
  fireEvent.click(button);
  await waitFor(() => expect(post).toHaveBeenCalledWith(list + '/f-1/actions', { action: 'plan', expected_revision: 1,
    note: 'استبدال الوصلة', owner_user_id: 5, due_at: new Date('2027-01-05T08:00').toISOString() }, scope));
  await waitFor(() => expect(get.mock.calls.filter(([url]) => url === list)).toHaveLength(reads + 1));
});
