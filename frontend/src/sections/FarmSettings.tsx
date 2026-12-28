import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Button, Card } from '../components/ds/atoms';
import { Input, Select } from '../components/ds/forms';
import { T } from '../components/ds/tokens';
import { useFarms } from '../hooks/useApi';
import { useAuthSessionQueryIdentity, useAuthStore } from '../hooks/useAuth';
import { assertInspectionSession, inspectionScope, type InspectionScope } from '../lib/inspectionSession';
import { canManage } from '../lib/permissions';
import { farmSelectorLabels as labels } from '../lib/farmSettings';
import { western } from '../lib/sessionRequests';
import { kongApi } from '../services/api';

const keys = ['sensor_difference', 'advice_max_age_hours', 'irrigation_min_efficiency_pct', 'ndvi_change'];
type Definition = {
  label_ar: string; unit: string; selectors: string[]; minimum: number; maximum: number;
  minimum_exclusive: boolean; integer: boolean; selector_maximum: Record<string, number>;
};
type Setting = {
  farm_id: string; scope: 'farm'; key: string; version: number; value: Record<string, number>;
  updated_by: string | null; updated_at: string | null; can_manage: boolean; definition: Definition;
};
type Draft = { version: number; fields: Record<string, string> };

function inBounds(n: number, d: Definition, selector: string) {
  return Number.isFinite(n) && (!d.integer || Number.isInteger(n))
    && (d.minimum_exclusive ? n > d.minimum : n >= d.minimum)
    && n <= (d.selector_maximum[selector] ?? d.maximum);
}

// Older servers may ignore farm_id and return a tenant list. Never edit that as a farm.
function checkRow(row: Setting, farmId: string) {
  const d = row?.definition;
  if (!d || row.scope !== 'farm' || row.farm_id !== farmId || !keys.includes(row.key)
    || !Number.isSafeInteger(row.version) || row.version < 0 || !d.unit || !d.label_ar
    || !Array.isArray(d.selectors) || !d.selectors.length || !d.selector_maximum
    || !d.selectors.every(s => Object.prototype.hasOwnProperty.call(labels, s)) || new Set(d.selectors).size !== d.selectors.length
    || !Number.isFinite(d.minimum) || !Number.isFinite(d.maximum)
    || !row.value || typeof row.value !== 'object' || Array.isArray(row.value)
    || !Object.entries(row.value).every(([k, v]) => d.selectors.includes(k) && inBounds(v, d, k))) {
    throw new Error('Invalid farm setting');
  }
  return row;
}

const cacheKey = (context: InspectionScope, farmId: string) => ['mc-settings', 'farm', context.session, farmId];

async function readRows<T>(context: InspectionScope, farmId: string, signal: AbortSignal,
  history?: { history_key: string; version: number }) {
  assertInspectionSession(context);
  const { data } = await kongApi.get<T[]>('/api/v1/settings', {
    params: { scope: 'farm', farm_id: farmId, ...history }, signal, expectedAuthScope: context.authScope,
  });
  assertInspectionSession(context);
  return data;
}

type Revision = Pick<Setting, 'farm_id' | 'key' | 'version' | 'updated_by' | 'updated_at'> & {
  before: Setting['value']; after: Setting['value']; unit: string;
};

function History({ context, row }: { context: InspectionScope; row: Setting }) {
  const [version, show] = useState(0);
  const history = useQuery({
    queryKey: [...cacheKey(context, row.farm_id), row.key, version], enabled: version > 0, gcTime: 0, retry: false,
    queryFn: async ({ signal }) => {
      const [r] = await readRows<Revision>(context, row.farm_id, signal, { history_key: row.key, version });
      if (r?.farm_id !== row.farm_id || r.key !== row.key || r.version !== version) throw new Error('Invalid revision');
      checkRow({ ...row, value: r.before }, row.farm_id);
      checkRow({ ...row, value: r.after }, row.farm_id);
      return r;
    },
  });
  const r = history.data;
  return <div className="space-y-2 text-sm">
    <button type="button" className="underline" aria-expanded={!!version} onClick={() => show(version ? 0 : row.version)}>
      سجل التغييرات
    </button>
    {!!version && <div className="space-y-2 rounded-lg p-3" style={{ background: T.card2 }}>
      <div className="flex items-center justify-between">
        <button type="button" className="underline disabled:opacity-50" disabled={version <= 1} onClick={() => show(version - 1)}>السابق</button>
        <span>الإصدار {version} من {row.version}</span>
        <button type="button" className="underline disabled:opacity-50" disabled={version >= row.version} onClick={() => show(version + 1)}>التالي</button>
      </div>
      {history.isError ? <p role="alert">تعذّرت قراءة السجل.</p> : !r ? <p>جارٍ جلب السجل…</p> : <>
        <p className="break-all text-xs"><bdi>{r.updated_by}</bdi> · <time dir="ltr">{r.updated_at}</time></p>
        {row.definition.selectors.filter(s => r.before[s] !== r.after[s]).map(s => <p key={s}>
          {labels[s] ?? s} · من {r.before[s] ?? 'غير محدد'} إلى {r.after[s] ?? 'غير محدد'} ({r.unit})
        </p>)}
      </>}
    </div>}
  </div>;
}

function SettingCard({ context, row, loading, reload }: {
  context: InspectionScope; row: Setting; loading: boolean; reload: () => void;
}) {
  const cache = useQueryClient();
  const [draft, setDraft] = useState<Draft | null>(null);
  const { definition: d, farm_id: farmId, key } = row;
  const writer = row.can_manage === true && canManage(context.session[2] ?? undefined);
  const save = useMutation({
    retry: false,
    mutationFn: async (change: { value: Setting['value']; expected_version: number }) => {
      assertInspectionSession(context);
      const { data } = await kongApi.put<Setting>('/api/v1/settings', { scope: 'farm', farm_id: farmId, key, ...change },
        { expectedAuthScope: context.authScope });
      assertInspectionSession(context);
      if (checkRow(data, farmId).key !== key || data.version <= change.expected_version) throw new Error('Unconfirmed change');
      return data;
    },
    onSuccess: async saved => {
      await cache.cancelQueries({ queryKey: cacheKey(context, farmId), exact: true });
      cache.setQueryData<Setting[]>(cacheKey(context, farmId), list =>
        list?.map(item => item.key === key && item.version < saved.version ? saved : item));
      setDraft(null);
    },
  });
  const status = (save.error as { response?: { status?: number } } | null)?.response?.status;
  const stale = status === 409 || (draft && draft.version !== row.version);
  const locked = !writer || save.isPending || loading || !!stale;
  const value: Setting['value'] = {};
  const errors: Record<string, string> = {};
  const fields: Record<string, string> = draft?.fields ?? {};
  for (const selector of d.selectors) {
    const raw = western(fields[selector] ?? String(row.value[selector] ?? ''));
    if (!raw) continue;
    const n = Number(raw);
    if (!/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(raw) || !inBounds(n, d, selector)) {
      errors[selector] = d.integer ? 'أدخل عددًا صحيحًا ضمن الحدود.' : 'أدخل رقمًا ضمن الحدود.';
    } else value[selector] = n;
  }
  const changed = d.selectors.some(k => row.value[k] !== value[k]);
  return <Card className="space-y-3">
    <h3 className="text-sm font-bold">{d.label_ar}</h3>
    {key === 'advice_max_age_hours' && <p className="text-xs" style={{ color: T.warn }}>
      حفظ المدة لا يفعّل فحص عمر المشورة. يبقى الفحص معطّلًا ما لم يُفعّل بصورة مستقلة.
    </p>}
    <div className={d.selectors.length > 1 ? 'grid gap-3 sm:grid-cols-2' : ''}>
      {d.selectors.map(s => {
        const max = d.selector_maximum[s] ?? d.maximum;
        const range = d.minimum_exclusive ? 'أكثر من ' + d.minimum : 'من ' + d.minimum;
        return <Input key={s} label={labels[s] ?? s} inputMode="decimal" placeholder="غير محدد"
          disabled={locked} value={fields[s] ?? String(row.value[s] ?? '')}
          hint={range + ' إلى ' + max + ' ' + d.unit + (d.integer ? ' (عدد صحيح)' : '')} error={errors[s]}
          onChange={v => {
            save.reset();
            setDraft({ version: draft?.version ?? row.version, fields: { ...fields, [s]: v } });
          }} />;
      })}
    </div>
    <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
      <div className="break-all" style={{ color: T.muted }}>
        {Object.keys(row.value).length ? 'المصدر · إعداد المزرعة' : 'غير محدد'}
        {' · الإصدار '}{row.version}
        {row.updated_by && <> · عدّله <bdi>{row.updated_by}</bdi></>}
        {row.updated_at && <> · <time dir="ltr">{row.updated_at}</time></>}
      </div>
      {writer && <Button full={false} disabled={locked || !draft || !changed || !!Object.keys(errors).length}
        onClick={() => draft && save.mutate({ value, expected_version: draft.version })}>
        {save.isPending ? 'جارٍ الحفظ…' : 'حفظ ' + d.label_ar}
      </Button>}
    </div>
    {writer && row.version > 0 && <History key={row.version} context={context} row={row} />}
    {stale ? <div role="alert" style={{ color: T.warn }}>
      تغيّر هذا الإعداد. لم تُحفظ تعديلاتك.{' '}
      <button type="button" className="underline" onClick={() => { save.reset(); setDraft(null); reload(); }}>
        تجاهل المسودة وجلب أحدث إصدار
      </button>
    </div> : save.isError ? <p role="alert" style={{ color: T.danger }}>
      {status === 403 ? 'لا تملك صلاحية تعديل هذه المزرعة.' : 'تعذّر تأكيد الحفظ. راجع القيم وأعد تحميل الإعدادات.'}
    </p> : save.isSuccess && save.data.version === row.version && <p role="status">تم حفظ الإعداد.</p>}
  </Card>;
}

function FarmRows({ context, farmId }: { context: InspectionScope; farmId: string }) {
  const query = useQuery({
    queryKey: cacheKey(context, farmId), retry: false, gcTime: 0,
    queryFn: async ({ signal }) => {
      const data = await readRows<Setting>(context, farmId, signal);
      if (!Array.isArray(data) || data.length !== keys.length || new Set(data.map(r => r.key)).size !== keys.length) {
        throw new Error('Missing farm settings');
      }
      return data.map(r => checkRow(r, farmId));
    },
  });
  if (query.isError) return <p role="alert">تعذّرت قراءة إعدادات المزرعة. <button type="button" className="underline"
    onClick={() => void query.refetch()}>إعادة المحاولة</button></p>;
  if (!query.data) return <p role="status">جارٍ جلب إعدادات المزرعة…</p>;
  return <>
    <p className="text-sm" style={{ color: T.muted }}>
      {canManage(context.session[2] ?? undefined) && query.data.some(row => row.can_manage)
        ? 'تُحفظ كل مجموعة على حدة. لإزالة قيمة، امسحها ثم احفظ المجموعة.' : 'عرض فقط'}
    </p>
    {query.data.map(row => <SettingCard key={row.key} context={context} row={row}
      loading={query.isFetching} reload={() => void query.refetch()} />)}
  </>;
}

function FarmPicker({ context }: { context: InspectionScope }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  if (farms.isError) return <p role="alert">تعذّر جلب المزارع.</p>;
  if (!farms.data) return <p role="status">جارٍ جلب المزارع…</p>;
  if (!farms.data.length) return <p>لا مزارع مسجلة.</p>;
  const farmId = farms.data.some(f => f.farm_id === chosen) ? chosen : farms.data.length === 1 ? farms.data[0].farm_id : '';
  return <div className="space-y-4" style={{ color: T.ink }}>
    <Select label="المزرعة" placeholder="اختر المزرعة" value={farmId} onChange={setChosen}
      options={farms.data.map(f => ({ value: f.farm_id, label: f.name }))} />
    {farmId && <FarmRows key={farmId} context={context} farmId={farmId} />}
  </div>;
}

export default function FarmSettings() {
  const context = inspectionScope(useAuthSessionQueryIdentity(), useAuthStore(s => s.token));
  if (!context) return <p>سجّل الدخول لعرض إعدادات المزرعة.</p>;
  return <FarmPicker key={JSON.stringify(context.session)} context={context} />;
}
