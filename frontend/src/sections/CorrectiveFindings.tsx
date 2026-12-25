import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { assertInspectionSession, inspectionScope, inspectionSessionMatches, type InspectionScope } from '../lib/inspectionSession';
import { normalizeRole } from '../lib/permissions';
import { kongApi } from '../services/api';

type State = 'open' | 'action_planned' | 'action_done' | 'closed' | 'reopened';
type Action = 'plan' | 'complete' | 'close' | 'reopen';
type Severity = 'critical' | 'major' | 'minor';
type Finding = {
  finding_id: string; title: string; severity: Severity; state: State; revision: number; owner_user_id: string;
  due_at: string; overdue: boolean; equipment_id: string | null; asset_id: string | null;
  standard_ref: string | null; clause_id: string | null;
};
type Event = {
  revision: number; action: Action | 'raise'; owner_user_id: string; due_at: string; actor: string; note: string;
  maintenance_id: string | null; evidence_task_id: string | null; evidence_version: number | null; occurred_at: string;
};
type Detail = Finding & {
  allowed_actions: Action[]; events: Event[];
  maintenance?: { maintenance_id: string; status: string } | null;
};
type Request = {
  action: Action; expected_revision: number; note: string; owner_user_id?: number; due_at?: string;
  maintenance_id?: string; evidence_task_id?: string; evidence_version?: number;
};
/** Is this stored event the request itself? Compared as the service does: another tab of the same
 *  account may have stored a different one at the same revision. */
const isRequest = (event: Event, request: Request, actor: string) =>
  event.revision === request.expected_revision + 1 && event.actor === actor &&
  event.action === request.action && event.note === request.note &&
  (request.action !== 'plan' || (event.owner_user_id === String(request.owner_user_id) &&
    Date.parse(event.due_at) === Date.parse(request.due_at ?? ''))) &&
  event.maintenance_id === (request.maintenance_id ?? null) &&
  event.evidence_task_id === (request.evidence_task_id ?? null) &&
  event.evidence_version === (request.evidence_version ?? null);
type Handoff = { evidence_approved?: boolean; approved_evidence?: { version: number | null } | null };

const STATE: Record<State, string> = {
  open: 'مفتوحة بلا خطة', action_planned: 'لها خطة', action_done: 'نُفّذ الإجراء وتنتظر التحقق',
  closed: 'مغلقة', reopened: 'أُعيد فتحها',
};
const SEVERITY: Record<Severity, string> = { critical: 'حرجة', major: 'كبيرة', minor: 'صغيرة' };
const ACTION: Record<Action, string> = {
  plan: 'تسجيل خطة الإجراء', complete: 'تأكيد تنفيذ الإجراء', close: 'إغلاق بعد التحقق', reopen: 'إعادة فتح',
};
const EVENT: Record<Event['action'], string> = {
  raise: 'سجّل المخالفة', plan: 'وضع الخطة', complete: 'أكّد التنفيذ', close: 'أغلق المخالفة', reopen: 'أعاد فتحها',
};
const MAINTENANCE: Record<string, string> = { planned: 'مخطّطة', done: 'منجزة', skipped: 'متجاوَزة', cancelled: 'ملغاة' };
// The names field-management-service and v320's guards answer with.
const REFUSAL: Record<string, string> = {
  finding_source_not_reviewed: 'نتيجة التفتيش غير معتمدة، أو تغيّرت بعد اعتمادها.',
  finding_revision_conflict: 'تغيّرت المخالفة منذ فتحها. راجع حالتها ثم أعد المحاولة.',
  action_owner_required: 'لا يؤكد التنفيذ إلا المسؤول المسمّى عنه.',
  action_owner_not_available: 'هذا الحساب لا يستطيع تولّي الإجراء.',
  due_date_not_in_the_future: 'اختر موعدًا لم يمضِ.',
  done_maintenance_required: 'المخالفة على معدّة: اذكر سجل صيانة لها أُنجز بعد تسجيل المخالفة أو بعد آخر إعادة فتح.',
  maintenance_not_for_finding_equipment: 'سجل الصيانة لمعدّة أخرى.',
  maintenance_already_used: 'استُعمل سجل الصيانة هذا في جولة سابقة.',
  self_verification_refused: 'من نفّذ الإجراء لا يغلق المخالفة.',
  closing_evidence_reviewed_by_action_owner: 'اعتمد هذا التفتيشَ من نفّذ الإجراء. يلزم اعتماد شخص آخر.',
  closing_evidence_not_reviewed: 'نتيجة هذا التفتيش غير معتمدة.',
  closing_evidence_predates_action: 'هذا التفتيش أقدم من تنفيذ الإجراء. يلزم تفتيش جديد.',
  closing_evidence_other_equipment: 'هذا التفتيش لمعدّة أخرى.',
  farm_access_denied: 'لا صلاحية لك على هذه المزرعة.',
  permission_denied: 'دورك لا يسمح بهذا الإجراء.',
  account_inactive_or_role_changed: 'حسابك موقوف أو تغيّر دوره. سجّل الدخول من جديد.',
};
/** What the service answered with, undefined when it is not known whether it stored anything. */
function refused(error: unknown): string | undefined {
  const code = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof code === 'string' ? REFUSAL[code] : undefined;
}
function refusal(error: unknown): string {
  return refused(error) ?? 'تعذّر تأكيد الإجراء. راجع حالة المخالفة قبل المحاولة مجددًا.';
}
const FIELD = 'mt-1 block w-full max-w-md rounded border bg-white px-2 py-1';
const BUTTON = 'self-start rounded border px-3 py-1 disabled:opacity-50';
const when = (value: string) => new Date(value).toLocaleString('ar');
// A local time without a zone, as datetime-local gives it, or null.
function instant(value: string): string | null {
  const at = new Date(value);
  return value && !Number.isNaN(at.getTime()) ? at.toISOString() : null;
}

type Place = { context: InspectionScope; fieldId: string; taskId: string };
const fieldPath = (fieldId: string) => '/api/v1/field-tasks/fields/' + encodeURIComponent(fieldId);
const findingsPath = (fieldId: string) => fieldPath(fieldId) + '/corrective-findings';

async function read<T>(context: InspectionScope, path: string, signal: AbortSignal): Promise<T> {
  assertInspectionSession(context);
  const { data } = await kongApi.get<T>(path, { signal, expectedAuthScope: context.authScope });
  assertInspectionSession(context);
  return data;
}
async function send(context: InspectionScope, path: string, body: object): Promise<Detail> {
  assertInspectionSession(context);
  const { data } = await kongApi.post<Detail>(path, body, { expectedAuthScope: context.authScope });
  assertInspectionSession(context);
  return data;
}

type Owner = { person: string; due: string };
const western = (value: string) => value.trim().replace(/[٠-٩]/g, digit => String(digit.charCodeAt(0) - 0x0660));
const isAccount = (person: string) => /^[1-9]\d{0,9}$/.test(person) && Number(person) <= 2147483647;
/** Who does the work and until when. The list of names needs field:edit; an agronomist who may
 *  raise a finding but not read the list writes the account number. */
function OwnerFields({ context, fieldId, value, onChange }: {
  context: InspectionScope; fieldId: string; value: Owner; onChange: (next: Owner) => void;
}) {
  const listed = ['owner', 'manager'].includes(normalizeRole(context.session[2]));
  const team = useQuery({
    queryKey: ['inspection-assignees', context.scope, fieldId, ...context.session.slice(1)],
    enabled: listed && inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: async ({ signal }) => (await read<{ assignees: { id: number; full_name: string }[] }>(
      context, fieldPath(fieldId) + '/inspection-assignees', signal)).assignees,
  });
  return <>
    {listed && !team.isError
      ? <label className="block">المسؤول عن الإجراء <select className={FIELD} value={value.person} onChange={e => onChange({ ...value, person: e.target.value })}>
        <option value="">{team.data?.length === 0 ? 'لا أحد متاح لهذا الحقل' : 'اختر المسؤول'}</option>
        {team.data?.map(p => <option key={p.id} value={p.id}>{p.full_name}</option>)}
      </select></label>
      : <label className="block">رقم حساب المسؤول عن الإجراء <input className={FIELD} inputMode="numeric" value={value.person}
        onChange={e => onChange({ ...value, person: western(e.target.value) })} />
        {value.person && !isAccount(value.person) && <span role="status">ليس رقم حساب صالحًا.</span>}</label>}
    <label className="block">موعد الإنجاز <input className={FIELD} type="datetime-local" value={value.due}
      onChange={e => onChange({ ...value, due: e.target.value })} /></label>
  </>;
}
function ownerBody({ person, due }: Owner) {
  const due_at = instant(due);
  return isAccount(person) && due_at ? { owner_user_id: Number(person), due_at } : null;
}

// One id per request as written, for as long as the card is on the page: a request whose answer was
// lost is the same one when it is written again, also in a form that was closed meanwhile.
type Requests = Map<string, string>;
function RaiseFinding({ context, fieldId, taskId, version, requests, onDone }: Place & {
  version: number; requests: Requests; onDone: (f: Detail) => void;
}) {
  const cache = useQueryClient();
  const [title, setTitle] = useState('');
  const [note, setNote] = useState('');
  const [severity, setSeverity] = useState<Severity>('major');
  const [owner, setOwner] = useState<Owner>({ person: '', due: '' });
  const named = ownerBody(owner);
  const raise = useMutation({
    mutationFn: async () => {
      const body = { source_task_id: taskId, source_evidence_version: version, severity,
        title: title.trim(), note: note.trim(), ...named };
      const content = JSON.stringify([context.session, fieldId, body]);
      const client_operation_id = requests.get(content) ?? crypto.randomUUID();
      requests.set(content, client_operation_id);
      const finding = await send(context, findingsPath(fieldId), { ...body, client_operation_id });
      requests.delete(content);
      return finding;
    },
    onSuccess: finding => { if (inspectionSessionMatches(context)) onDone(finding); },
    // Read again whatever the answer was: a finding whose answer was lost shows in the list.
    onSettled: () => {
      if (inspectionSessionMatches(context)) void cache.invalidateQueries({ queryKey: ['corrective-findings', context.scope, fieldId] });
    },
  });
  return <form aria-label="تسجيل مخالفة" className="my-2 border-r-2 pr-3 flex flex-col gap-2" onSubmit={e => { e.preventDefault(); raise.mutate(); }}>
    <p>تُسجَّل على النسخة المعتمدة {version} من نتيجة هذا التفتيش.</p>
    <label className="block">المخالفة <input className={FIELD} value={title} maxLength={200} onChange={e => setTitle(e.target.value)} /></label>
    <label className="block">الدرجة <select className={FIELD} value={severity} onChange={e => setSeverity(e.target.value as Severity)}>
      {(Object.keys(SEVERITY) as Severity[]).map(s => <option key={s} value={s}>{SEVERITY[s]}</option>)}
    </select></label>
    <label className="block">الوصف وما يجب تصحيحه <textarea className={FIELD} value={note} maxLength={4000} onChange={e => setNote(e.target.value)} /></label>
    <OwnerFields context={context} fieldId={fieldId} value={owner} onChange={setOwner} />
    <button type="submit" className={BUTTON} disabled={raise.isPending || !title.trim() || !note.trim() || !named}>تسجيل المخالفة</button>
    {raise.isError && <p role="alert">{refusal(raise.error)}</p>}
  </form>;
}

/** The approved version of this inspection, null when there is none, undefined when that is not known. */
type Version = number | null | undefined;
const NOT_KNOWN = 'تعذّر معرفة هل نتيجة هذا التفتيش معتمدة. أعد فتح القسم للمحاولة مجددًا.';

function FindingDetail({ context, fieldId, taskId, version, findingId }: Place & { version: Version; findingId: string }) {
  const cache = useQueryClient();
  const path = findingsPath(fieldId) + '/' + encodeURIComponent(findingId);
  const key = ['corrective-finding', context.scope, fieldId, findingId, ...context.session.slice(1)];
  const query = useQuery({
    queryKey: key, enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: ({ signal }) => read<Detail>(context, path, signal),
  });
  const [note, setNote] = useState('');
  const [maintenance, setMaintenance] = useState('');
  const [owner, setOwner] = useState<Owner>({ person: '', due: '' });
  const named = ownerBody(owner);
  const empty = () => { setNote(''); setMaintenance(''); setOwner({ person: '', due: '' }); };
  const act = useMutation({
    mutationFn: (request: Request) => send(context, path + '/actions', request),
    onSuccess: () => {
      if (inspectionSessionMatches(context)) empty();
    },
    // The owner's record is read again whatever the answer was: a lost answer may have been stored.
    onSettled: async (_data, error, request) => {
      if (!inspectionSessionMatches(context)) return;
      await Promise.all([
        cache.invalidateQueries({ queryKey: key }),
        cache.invalidateQueries({ queryKey: ['corrective-findings', context.scope, fieldId] }),
      ]);
      // Was it stored although its answer was lost? Then it must not stand ready to be sent again.
      const stored = error && !refused(error) && cache.getQueryData<Detail>(key)?.events.some(
        event => isRequest(event, request, String(context.session[1])));
      if (stored && inspectionSessionMatches(context)) { empty(); act.reset(); }
    },
  });
  if (query.isError) return <p role="alert">تعذّر جلب المخالفة</p>;
  const data = query.data;
  if (!data) return <p>جارٍ جلب المخالفة…</p>;
  const onEquipment = data.equipment_id !== null;
  // The service takes no other spelling, and answers one with a refusal that names no field.
  const badMaintenance = maintenance !== '' && !/^[A-Za-z0-9_-]{1,50}$/.test(maintenance);
  const request = (action: Action): Request => ({
    action, expected_revision: data.revision, note: note.trim(),
    ...(action === 'plan' && named ? named : {}),
    ...(action === 'close' && typeof version === 'number' ? { evidence_task_id: taskId, evidence_version: version } : {}),
    ...((action === 'plan' || action === 'complete') && maintenance ? { maintenance_id: maintenance } : {}),
  });
  const ready = (action: Action) => !!note.trim() && (action !== 'plan' || !!named) &&
    (action !== 'close' || typeof version === 'number') && (action !== 'complete' || !onEquipment || !!maintenance) &&
    !(badMaintenance && (action === 'plan' || action === 'complete'));
  return <div className="my-2 space-y-2 border-r-2 pr-3">
    {data.equipment_id && <p>المعدّة: {data.equipment_id}</p>}
    {data.standard_ref && <p>البند: {data.standard_ref} · {data.clause_id} (كما كتبه المفتش؛ لم يُراجَع على نص المعيار)</p>}
    {data.maintenance && <p>سجل الصيانة: {data.maintenance.maintenance_id} · {MAINTENANCE[data.maintenance.status] ?? data.maintenance.status}</p>}
    <ol aria-label="سجل المخالفة">{data.events.map(event => <li key={event.revision}>
      {event.actor} {EVENT[event.action]} · {event.note} · {when(event.occurred_at)}
    </li>)}</ol>
    {data.allowed_actions.length > 0 && <fieldset disabled={act.isPending} className="flex flex-col gap-2">
      <label className="block">الملاحظة <textarea className={FIELD} value={note} maxLength={4000} onChange={e => setNote(e.target.value)} /></label>
      {data.allowed_actions.includes('plan') && <OwnerFields context={context} fieldId={fieldId} value={owner} onChange={setOwner} />}
      {onEquipment && data.allowed_actions.some(a => a === 'plan' || a === 'complete') &&
        <><label className="block">رقم سجل الصيانة <input className={FIELD} value={maintenance} maxLength={50}
          aria-invalid={badMaintenance} onChange={e => setMaintenance(e.target.value.trim())} /></label>
        {badMaintenance && <p role="alert">رقم سجل الصيانة أحرف لاتينية وأرقام و«-» و«_» فقط.</p>}</>}
      {data.allowed_actions.includes('close') && version !== undefined && <p>{version === null
        ? 'للإغلاق افتح المخالفة من بطاقة تفتيش جديد معتمد أُجري بعد تنفيذ الإجراء.'
        : `يُغلَق بالنسخة المعتمدة ${version} من نتيجة هذا التفتيش. يجب أن يكون أحدث من تنفيذ الإجراء.`}</p>}
      <div className="flex flex-wrap gap-2">{data.allowed_actions.map(action =>
        <button key={action} type="button" className={BUTTON} disabled={act.isPending || query.isFetching || !ready(action)}
          onClick={() => act.mutate(request(action))}>{ACTION[action]}</button>)}</div>
    </fieldset>}
    {act.isError && <p role="alert">{refusal(act.error)}</p>}
  </div>;
}

function FieldFindings({ context, fieldId, taskId, requests }: Place & { requests: Requests }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [raising, setRaising] = useState(false);
  const enabled = inspectionSessionMatches(context);
  const list = useQuery({
    queryKey: ['corrective-findings', context.scope, fieldId, ...context.session.slice(1)],
    enabled, retry: false, gcTime: 0,
    queryFn: ({ signal }) => read<{ findings: Finding[]; truncated: boolean }>(context, findingsPath(fieldId), signal),
  });
  const handoff = useQuery({
    queryKey: ['inspection-handoff', context.scope, fieldId, taskId, ...context.session.slice(1)],
    enabled, retry: false, gcTime: 0,
    queryFn: ({ signal }) => read<Handoff>(context, fieldPath(fieldId) + '/tasks/' + encodeURIComponent(taskId) + '/handoff', signal),
  });
  // Only the current, approved version of this inspection can start or close a finding.
  const version: Version = handoff.isError || !handoff.data ? undefined
    : (handoff.data.evidence_approved === true && handoff.data.approved_evidence?.version) || null;
  const reviewer = ['owner', 'manager', 'agronomist'].includes(normalizeRole(context.session[2]));
  return <div className="space-y-2">
    {list.isError ? <p role="alert">تعذّر جلب مخالفات الحقل</p>
      : !list.data ? <p>جارٍ جلب مخالفات الحقل…</p>
      : <>
        {list.data.findings.length === 0 && <p>لا مخالفات مسجلة على هذا الحقل.</p>}
        <ul className="space-y-2">{list.data.findings.map(f => <li key={f.finding_id}>
          <button type="button" className="underline" aria-expanded={selected === f.finding_id}
            onClick={() => setSelected(selected === f.finding_id ? null : f.finding_id)}>{f.title}</button>
          <span> · {SEVERITY[f.severity]} · {STATE[f.state]}
            {f.state !== 'closed' && <> · المسؤول {f.owner_user_id} · الموعد {when(f.due_at)}</>}
            {f.overdue && <strong> · متأخرة</strong>}</span>
          {selected === f.finding_id && <FindingDetail key={f.finding_id} context={context} fieldId={fieldId}
            taskId={taskId} version={version} findingId={f.finding_id} />}
        </li>)}</ul>
        {list.data.truncated && <p role="status">تظهر أول مئة مخالفة فقط، والمفتوحة قبل المغلقة.</p>}
      </>}
    {handoff.isError && <p role="alert">{NOT_KNOWN}</p>}
    {reviewer && version === null && <p>تُسجَّل المخالفة بعد اعتماد نتيجة هذا التفتيش.</p>}
    {reviewer && !!version && <button type="button" className={BUTTON} aria-expanded={raising} onClick={() => setRaising(!raising)}>مخالفة جديدة من هذا التفتيش</button>}
    {raising && !!version && <RaiseFinding context={context} fieldId={fieldId} taskId={taskId} version={version}
      requests={requests} onDone={finding => { setRaising(false); setSelected(finding.finding_id); }} />}
  </div>;
}

/** The field's corrective findings, opened from an inspection task: raise one from its approved
 *  result, follow the plan and the work, and close it with a later approved inspection. */
export function CorrectiveFindings({ fieldId, taskId }: { fieldId: string; taskId: string }) {
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const [open, setOpen] = useState(false);
  const requests = useRef<Requests>(new Map());
  const context = inspectionScope(session, token);
  if (!context) return null;
  return <section aria-label="المخالفات والإجراءات التصحيحية" className="my-2 space-y-2 text-sm">
    <button type="button" className="underline" aria-expanded={open} onClick={() => setOpen(!open)}>المخالفات والإجراءات التصحيحية</button>
    {open && <FieldFindings key={JSON.stringify([context.session, fieldId, taskId])}
      context={context} fieldId={fieldId} taskId={taskId} requests={requests.current} />}
  </section>;
}

export default CorrectiveFindings;
