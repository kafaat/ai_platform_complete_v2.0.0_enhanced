import { useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { getAuthScope } from '../lib/authStorage';
import { can } from '../lib/permissions';
import { planInspectionMaintenance } from '../lib/inspectionMaintenancePlan';
import { kongApi } from '../services/api';

type Event = {
  revision: number; action: 'accept' | 'reassign' | 'submit' | 'return' | 'approve' | 'reopen'; assignee: string; previous_assignee: string;
  actor: string; occurred_at: string; reason: string | null; evidence_version?: number | null;
};
// v274 (gap P3): a version names the pin's scout photo evidence record (id + content digest), never a URL.
type Evidence = {
  version: number | null; photo_evidence_id: string | null; photo_content_sha256: string | null;
  notes?: string | null; equipment_id?: string | null; digest?: string; recorded_by?: string; recorded_at?: string;
};
type ApprovedEquipmentReference = { equipment_id: string; evidence_version: number; digest: string; approval_revision: number };
type History = {
  approved_equipment_reference?: ApprovedEquipmentReference;
  revision: number; accepted: boolean; review_state?: Event['action'] | 'assigned'; assigned_to: string; initial_assignee: string;
  assigned_by: string; assigned_at: string; events: Event[]; can_submit: boolean;
  evidence?: Evidence[]; approved_evidence?: Evidence | null; current_evidence?: Evidence; evidence_approved?: boolean; evidence_pending_review?: boolean; can_review: boolean; can_accept: boolean; can_reassign: boolean;
};
function EvidenceLine({ label, item }: { label: string; item: Evidence }) {
  return <p>{label}{item.version != null && ' ' + item.version}
    {' · '}{item.photo_evidence_id ? 'صورة الدبوس ' + (item.photo_content_sha256 ?? '').slice(0, 12) : 'بلا صورة'}
    {item.notes && <> · {item.notes}</>}
    {item.equipment_id && <> · المعدّة المصرّح بها: {item.equipment_id}</>}</p>;
}

// Only a current, exactly versioned owner approval may trigger an equipment read.
// A declared equipment ID is not a proof of ownership, field assignment or authority to act.
function currentApprovedEquipment(data: History | undefined) {
  const approved = data?.approved_evidence;
  const current = data?.current_evidence;
  const reference = data?.approved_equipment_reference;
  if (!reference || reference.approval_revision !== data?.revision || data?.evidence_approved !== true || data.review_state !== 'approve' ||
      !approved || !current || approved.version == null || approved.version <= 0 ||
      approved.version !== current.version || !approved.digest ||
      !/^[a-f0-9]{64}$/.test(approved.digest) || approved.digest !== current.digest ||
      !approved.equipment_id || !/^[A-Za-z0-9_-]{1,50}$/.test(approved.equipment_id) ||
      approved.equipment_id !== current.equipment_id ||
      reference.equipment_id !== approved.equipment_id || reference.digest !== approved.digest ||
      reference.evidence_version !== approved.version) return null;
  return {version:approved.version, digest:approved.digest, equipmentId:approved.equipment_id,
    approvalRevision:reference.approval_revision};
}

type InspectionSession = NonNullable<ReturnType<typeof useAuthSessionQueryIdentity>>;
type InspectionScope = { session: InspectionSession; scope: string; authScope: string; token: string };

function inspectionSessionMatches({ session, scope, authScope, token }: InspectionScope): boolean {
  const state = useAuthStore.getState();
  return state.isAuthenticated && !state.isDemoMode && state.token === token &&
    state.tenantId === scope && (state.user?.id ?? state.user?.email ?? null) === session[1] &&
    (state.user?.role ?? null) === session[2] && getAuthScope() === authScope;
}

function assertInspectionSession(context: InspectionScope) {
  if (!inspectionSessionMatches(context)) throw new Error('Inspection session changed');
}

type EquipmentAsset = { equipment_id: string; name: string };
function ApprovedEquipmentRead({context, fieldId, taskId, version, digest, equipmentId, approvalRevision}: {
  context: InspectionScope; fieldId: string; taskId: string;
  version: number; digest: string; equipmentId: string; approvalRevision: number;
}) {
  const {scope: tenant, session, authScope} = context;
  const [, principal, role, sessionRevision] = session;
  const enabled = inspectionSessionMatches(context);
  const query = useQuery({
    // Equipment mutations invalidate the existing tenant prefix. No cache or
    // pending result is reused across account, role, task or evidence changes.
    queryKey: ['equipment', tenant, 'inspection-readback', principal, role, sessionRevision, fieldId, taskId, version, digest, equipmentId, approvalRevision],
    enabled, staleTime:0, gcTime:0, retry:false, refetchOnMount:'always',
    queryFn: async ({signal}) => {
      assertInspectionSession(context);
      const response = await kongApi.get<EquipmentAsset[]>('/api/v1/equipment', {signal, expectedAuthScope: authScope});
      assertInspectionSession(context);
      if (!Array.isArray(response.data)) throw new Error('Invalid equipment response');
      const matches = response.data.filter(asset => asset && asset.equipment_id === equipmentId);
      if (matches.length === 0) return null;
      if (matches.length !== 1 || typeof matches[0].name !== 'string' || !matches[0].name.trim()) {
        throw new Error('Invalid or ambiguous equipment identity');
      }
      return {name: matches[0].name};
    },
  });
  const maintenance = useQuery({
    queryKey: ['equipment', tenant, 'inspection-maintenance-readback', principal, role, sessionRevision, fieldId, taskId, version, digest, equipmentId, approvalRevision],
    enabled: enabled && !query.isFetching && !query.isError && !!query.data,
    staleTime:0, gcTime:0, retry:false, refetchOnMount:'always',
    queryFn: async ({signal}) => {
      assertInspectionSession(context);
      const response = await kongApi.get<unknown>('/api/v1/equipment/' + encodeURIComponent(equipmentId) + '/maintenance', {signal, expectedAuthScope: authScope});
      assertInspectionSession(context);
      if (!Array.isArray(response.data)) throw new Error('Invalid maintenance response');
      const matches = response.data.filter(row => {
        const ref = row?.inspection_reference;
        return ref && ref.field_id === fieldId && ref.task_id === taskId &&
          ref.evidence_version === version && ref.digest === digest && ref.approval_revision === approvalRevision;
      });
      if (matches.length === 0) return null;
      const row = matches[0];
      if (matches.length !== 1 || typeof row.maintenance_id !== 'string' || !row.maintenance_id.trim() ||
          !['scheduled','repair'].includes(row.kind) || !['planned','done','cancelled'].includes(row.status)) {
        throw new Error('Invalid or ambiguous inspection maintenance record');
      }
      return {id:row.maintenance_id as string, status:row.status as 'planned' | 'done' | 'cancelled'};
    },
  });
  const cache = useQueryClient();
  const active = useRef<AbortController | null>(null);
  const attempt = useRef<string | null>(null);
  useEffect(() => () => active.current?.abort(), []);
  const canPlan = enabled && can(role ?? undefined, 'manage', 'equipment') &&
    !query.isFetching && !query.isError && !!query.data &&
    !maintenance.isFetching && !maintenance.isError && maintenance.data === null;
  const plan = useMutation({
    mutationFn: async () => {
      if (!canPlan || active.current) throw new Error('Maintenance plan is not available');
      const controller = new AbortController();
      active.current = controller;
      const unsubscribe = useAuthStore.subscribe(() => {
        if (!inspectionSessionMatches(context)) controller.abort();
      });
      const assertCurrent = () => {
        if (controller.signal.aborted || !can(role ?? undefined, 'manage', 'equipment')) {
          throw new Error('Maintenance plan context changed');
        }
        assertInspectionSession(context);
      };
      try {
        attempt.current ??= crypto.randomUUID();
        const handoff = '/api/v1/field-tasks/fields/' + encodeURIComponent(fieldId) +
          '/tasks/' + encodeURIComponent(taskId) + '/handoff';
        const endpoint = '/api/v1/equipment/' + encodeURIComponent(equipmentId) + '/maintenance';
        const config = {signal: controller.signal, expectedAuthScope: authScope};
        await planInspectionMaintenance(fieldId, taskId, {version, digest, equipmentId, approvalRevision}, {
          assertCurrent,
          readApproval: async () => currentApprovedEquipment((await kongApi.get<History>(handoff, config)).data),
          create: async body => (await kongApi.post(endpoint, body, {
            ...config, headers: {'Idempotency-Key': attempt.current!},
          })).data,
        });
      } finally {
        unsubscribe();
        if (active.current === controller) active.current = null;
      }
    },
    onSettled: async () => {
      if (!inspectionSessionMatches(context)) return;
      await Promise.all([
        cache.invalidateQueries({queryKey: ['equipment', tenant]}),
        cache.invalidateQueries({queryKey: ['inspection-handoff', tenant, fieldId, taskId, ...session.slice(1)]}),
      ]);
    },
  });
  if (!enabled) return null;
  return <div aria-label="مطابقة المعدّة مع سجل المالك">
    {query.isFetching || query.isPending ? <p>جارٍ التحقق من المعدّة عبر سجل المالك…</p>
      : query.isError || query.data === undefined ? <p role="alert">تعذّر التحقق من المعدّة عبر سجل المالك</p>
      : query.data === null ? <p>لم تظهر المعدّة المصرّح بها في سجل معدات المستأجر</p>
      : <p>مطابقة سجل المعدّات: {query.data.name} · {equipmentId}</p>}
    <p>هذا تحقق للهوية ضمن سجل المستأجر فقط؛ لا يُنشئ أمر صيانة ولا يمنح إذن تشغيل، ولا يثبت تخصيص المعدّة للحقل.</p>
    {!query.isFetching && !query.isError && query.data && <div aria-label="سجل الصيانة المرتبط بالتفتيش">
      {maintenance.isFetching || maintenance.isPending ? <p>جارٍ جلب سجل الصيانة من المالك…</p>
        : maintenance.isError || maintenance.data === undefined ? <p role="alert">تعذّر التحقق من سجل الصيانة المرتبط</p>
        : maintenance.data === null ? <p>لم يرد سجل صيانة مطابق؛ لا يثبت ذلك عدم وجوده أو جاهزية عقد الربط.</p>
        : <><p>صيانة مرتبطة بالتفتيش: {maintenance.data.id}</p>
          <p>الحالة: {{planned:'مخططة', done:'مكتملة وفق سجل المالك', cancelled:'ملغاة'}[maintenance.data.status]}</p></>}
      {canPlan && !plan.isSuccess && <button type="button" disabled={plan.isPending}
        onClick={() => plan.mutate()}>طلب تسجيل خطة إصلاح مرتبطة بالتفتيش</button>}
      {plan.isError && <p role="alert">تعذّر تأكيد تسجيل الخطة. راجع سجل المالك والاعتماد قبل إعادة الطلب.</p>}
      {plan.isSuccess && maintenance.data === null && <p role="status">أُرسل الطلب؛ لم يتأكد سجل الصيانة بعد.
        <button type="button" onClick={() => void maintenance.refetch()}>إعادة قراءة السجل</button></p>}
    </div>}
  </div>;
}

type Command = {
  action: Event['action']; expected_revision: number; assigned_to?: number; reason?: string; notes?: string;
  evidence_version?: number; photo_evidence_id?: string; equipment_id?: string;
};

export function InspectionHandoff({fieldId, taskId, tenant}: {fieldId: string; taskId: string; tenant?: string}) {
  const session = useAuthSessionQueryIdentity();
  const token = useAuthStore(s => s.token);
  const scope = session?.[0];
  const authScope = getAuthScope();
  if (!session || !scope || !session[2] || !token || !authScope ||
      (tenant !== undefined && tenant !== scope) ||
      authScope !== JSON.stringify([scope, String(session[1])])) return null;
  const context = {session, scope, authScope, token};
  // Remount forms and owner reads on a different account, login, field or task.
  // The token itself is never part of a React key or query cache key.
  return <InspectionHandoffSession key={JSON.stringify([session, fieldId, taskId])}
    fieldId={fieldId} taskId={taskId} context={context} />;
}

function InspectionHandoffSession({fieldId, taskId, context}: {fieldId: string; taskId: string; context: InspectionScope}) {
  const {scope, session, authScope} = context;
  const cache = useQueryClient();
  const key = ['inspection-handoff', scope, fieldId, taskId, ...session.slice(1)];
  // field-management-service owns the hand-off (nginx: /api/v1/field-tasks/ -> /internal/field-tasks/).
  const fieldPath = '/api/v1/field-tasks/fields/' + encodeURIComponent(fieldId);
  const path = fieldPath + '/tasks/' + encodeURIComponent(taskId) + '/handoff';
  const query = useQuery({
    queryKey: key, enabled: inspectionSessionMatches(context), retry: false, gcTime: 0,
    queryFn: async ({signal}) => {
      assertInspectionSession(context);
      const response = await kongApi.get<History>(path, {signal, expectedAuthScope: authScope});
      assertInspectionSession(context);
      return response.data;
    },
  });
  const data = query.data;
  const approvedEquipment = currentApprovedEquipment(data);
  const [person, setPerson] = useState('');
  const [reason, setReason] = useState('');
  const [finding, setFinding] = useState('');
  const [equipment, setEquipment] = useState('');
  const team = useQuery({
    queryKey: ['inspection-assignees', scope, fieldId, ...session.slice(1)],
    enabled: inspectionSessionMatches(context) && !!data?.can_reassign, retry: false, gcTime: 0,
    queryFn: async ({signal}) => {
      assertInspectionSession(context);
      const response = await kongApi.get<{assignees: {id: number; full_name: string}[]}>(fieldPath + '/inspection-assignees', {signal, expectedAuthScope: authScope});
      assertInspectionSession(context);
      return response.data.assignees;
    },
  });
  const change = useMutation({
    mutationFn: async ({action, ...args}: Command) => {
      assertInspectionSession(context);
      const review = ['submit','return','approve'].includes(action);
      const response = await kongApi.post<History>(path + '/' + (review ? 'finding' : action),
        review ? {...args, action} : args, {expectedAuthScope: authScope});
      assertInspectionSession(context);
      return response.data;
    },
    onSuccess: state => {
      if (!inspectionSessionMatches(context)) return;
      cache.setQueryData(key, state);
      void cache.invalidateQueries({queryKey: ['pin-inspection', scope, fieldId]});
      void cache.invalidateQueries({queryKey: ['tasks', scope]});
      setPerson(''); setReason(''); setFinding(''); setEquipment('');
    },
    onError: () => { if (inspectionSessionMatches(context)) void query.refetch(); },
  });
  if (query.isError) return <p role="alert">تعذّر جلب سجل تسليم التفتيش</p>;
  if (!data) return <p>جارٍ جلب سجل التسليم…</p>;
  // A review names the exact evidence version that was submitted (the last event's).
  const submitted = data.events[data.events.length - 1]?.evidence_version ?? null;
  const submittedEvidence = data.evidence?.find(item => item.version === submitted)
    ?? (data.current_evidence?.version === submitted ? data.current_evidence : undefined);
  return <section aria-label="سجل تسليم التفتيش" className="space-y-2">
    <p>المستلم الحالي {data.assigned_to} · {data.accepted ? 'قَبِل التكليف' : 'بانتظار تأكيد الاستلام'}</p>
    {data.review_state === 'submit' && <p>رُفعت النتيجة وبانتظار المراجعة</p>}
    {data.review_state === 'return' && <p>أعيدت الزيارة للاستكمال. راجع تعليق المراجع في السجل.</p>}
    {data.review_state === 'approve' && (data.evidence_approved === true
      ? <p>اعتُمدت النتيجة الفنية</p>
      : <p>الاعتماد السابق لا يثبت صلاحية الدليل الحالي</p>)}
    {data.approved_evidence && <EvidenceLine label="النسخة المعتمدة" item={data.approved_evidence} />}
    {approvedEquipment && <ApprovedEquipmentRead key={JSON.stringify([approvedEquipment.equipmentId,
      approvedEquipment.version, approvedEquipment.digest, approvedEquipment.approvalRevision])}
      context={context} fieldId={fieldId} taskId={taskId} {...approvedEquipment} />}
    {data.can_review && submittedEvidence
      ? <EvidenceLine label="نسخة بانتظار المراجعة" item={submittedEvidence} />
      : data.current_evidence && data.approved_evidence && data.current_evidence.version !== data.approved_evidence.version
        && <EvidenceLine label="نسخة بانتظار المراجعة" item={data.current_evidence} />}
    {data.evidence_pending_review && data.approved_evidence && <p role="status">تغيّرت أدلة التفتيش (الملاحظات أو الصورة أو المعدّة) بعد الاعتماد. لا تُغلق الزيارة قبل اعتماد النسخة الجديدة</p>}
    <details><summary>سجل التسليم</summary>
      <p>كلّف {data.assigned_by} المفتش {data.initial_assignee} · {new Date(data.assigned_at).toLocaleString('ar')}</p>
      <ol>{data.events.map(event => <li key={event.revision}>
        {event.action === 'accept' ? 'أكّد الاستلام ' + event.actor
          : event.action !== 'reassign'
            ? ({reopen:'أعاد فتح الزيارة', submit:'رفع النتيجة', approve:'اعتمد النتيجة', return:'طلب الاستكمال'}[event.action] + ' · ' + event.actor + (event.reason ? ' · ' + event.reason : ''))
          : 'أعاد ' + event.actor + ' الإسناد من ' + event.previous_assignee + ' إلى ' + event.assignee + ' · ' + event.reason}
        {' · '}{new Date(event.occurred_at).toLocaleString('ar')}
      </li>)}</ol>
      {!!data.evidence?.length && <ol aria-label="نسخ الأدلة">{data.evidence.map(item =>
        <li key={item.version}><EvidenceLine label="النسخة" item={item} /></li>)}</ol>}
    </details>
    {(data.can_submit || data.can_review) && <div>
      <label>{data.can_submit ? 'نتيجة التفتيش والملاحظات' : 'تعليق المراجع'}
        <textarea maxLength={2000} value={finding} onChange={e => setFinding(e.target.value)} />
      </label>
      {data.can_submit && <label>معرّف المعدّة (اختياري؛ يخضع للتحقق عند طلب الصيانة)
        <input value={equipment} maxLength={50} onChange={e => setEquipment(e.target.value)} />
      </label>}
      {(data.can_submit ? ['submit'] as const : ['approve','return'] as const).map(action =>
        <button key={action} type="button" disabled={change.isPending || !finding.trim() || (action === 'submit' && !!equipment && !/^[A-Za-z0-9_-]{1,50}$/.test(equipment))}
          onClick={() => change.mutate(action === 'submit'
            ? {action, reason:finding.trim(), notes:finding.trim(), expected_revision:data.revision,
               ...(data.current_evidence?.photo_evidence_id ? {photo_evidence_id:data.current_evidence.photo_evidence_id} : {}),
               ...(equipment ? {equipment_id:equipment} : {})}
            : {action, reason:finding.trim(), expected_revision:data.revision, evidence_version:submitted ?? undefined})}>
          {{submit:'رفع النتيجة للمراجعة', approve:'اعتماد نتيجة التفتيش', return:'إعادة للاستكمال'}[action]}
        </button>)}
    </div>}
    {data.can_accept && <button type="button" disabled={change.isPending} onClick={() =>
      change.mutate({action:'accept', expected_revision:data.revision})}>تأكيد استلام الزيارة</button>}
    {data.can_reassign && <div className="flex flex-wrap gap-2">
      <label>المستلم البديل <select value={person} onChange={e => setPerson(e.target.value)}>
        <option value="">اختر المستلم</option>
        {team.data?.filter(p => String(p.id) !== data.assigned_to).map(p => <option key={p.id} value={p.id}>{p.full_name}</option>)}
      </select></label>
      <label>سبب إعادة الإسناد <input value={reason} maxLength={500} onChange={e => setReason(e.target.value)} /></label>
      <button type="button" disabled={change.isPending || !person || !reason.trim()} onClick={() =>
        change.mutate({action:'reassign', expected_revision:data.revision, assigned_to:Number(person), reason:reason.trim()})}>إعادة إسناد الزيارة</button>
      {team.isError && <span role="alert">تعذّر جلب المستلمين</span>}
    </div>}
    {change.isError && <p role="alert">تعذّر تأكيد الإجراء. راجع سجل التسليم قبل المحاولة مجدداً.</p>}
  </section>;
}

export default InspectionHandoff;
