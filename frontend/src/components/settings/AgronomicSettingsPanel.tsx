// قيم زراعيّة يحدّدها المختصّ للمزرعة (ADR-0064): الوحدة والحدود، ومن قرّرها، وما كان قبلها.
// غير المحدَّد يُعرض «غير محدد» ولا تُقترح له قيمة.
import { useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Button, Card, Pill } from '../ds/atoms';
import { T } from '../ds/tokens';
import { apiErrorMessage } from '../../services/api';
import { getAuthScope } from '../../lib/authStorage';
import { when } from '../../lib/farmAssets';
import { useFarms } from '../../hooks/useApi';
import {
  useAgronomicSettings, useSaveAgronomicSetting,
  type AgronomicSetting, type SettingChange,
} from '../../hooks/useAgronomicSettings';

const CLAIM = 'advice.claim_earliest';
const claimLabel = (n: number) => n === 1 ? 'أقرب انتهاء للدليل أو الطلب' : 'عمر الطلب بعد القبول';
const linkLabel = (n: number) => n === 1 ? 'مفعّل' : 'متوقف';
const GROUPS: { title: string; has: (key: string) => boolean }[] = [
  { title: 'ربط خدمات المزرعة', has: (key) => key.startsWith('links.') },
  { title: 'المجسّات والصور', has: (key) => !key.includes('.') },
  { title: 'عمر النصيحة قبل التنفيذ', has: (key) => key === CLAIM || key.startsWith('advice_max_age_hours.') },
  { title: 'أقلّ كفاءة ريّ مقبولة لكلّ طريقة', has: (key) => key.startsWith('minimum_application_efficiency_pct.') },
];

const input: React.CSSProperties = {
  background: T.card, border: `1px solid ${T.line}`, color: T.ink, outline: 'none',
};
const said = (value: SettingChange['previous'], key: string) => (
  value.problem ? 'قيمة غير صالحة' : value.value == null ? 'غير محدد' : key.startsWith('links.') ? linkLabel(value.value) : key === CLAIM ? claimLabel(value.value) : String(value.value));

function EditForm({ farmId, setting, onDone, onRefused }: {
  farmId: string; setting: AgronomicSetting; onDone: () => void; onRefused: (reason: string) => void;
}) {
  const [number, setNumber] = useState(setting.value == null ? '' : String(setting.value));
  const [who, setWho] = useState('');
  // الإصدار الذي رآه حين فتح النموذج، لا ما جُلب بعده.
  const [seen] = useState(setting.version);
  const save = useSaveAgronomicSetting(farmId, onRefused);
  const typed = number.trim() === '' ? NaN : Number(number);
  const inRange = typed >= setting.minimum && typed <= setting.maximum;
  const changed = setting.version !== seen && !save.isPending && !save.isSuccess;
  const send = (value: { value: number; decided_by: string } | Record<string, never>) =>
    save.mutate({ key: setting.key, expected_version: seen, value }, { onSuccess: onDone });

  return (
    <div className="space-y-2 mt-2">
      <label className="block" style={{ fontSize: 12, color: T.muted }}>
        {setting.key === CLAIM || setting.key.startsWith('links.') ? <>
          {setting.key === CLAIM ? 'سياسة الاستلام' : 'حالة الربط'}
          <select value={number} onChange={e => setNumber(e.target.value)} style={input}
            className="w-full px-3 py-2 rounded-lg text-sm">
            <option value="">اختر سياسة</option>
            {[1, 0].map(n => <option key={n} value={n}>{setting.key === CLAIM ? claimLabel(n) : linkLabel(n)}</option>)}
          </select>
        </> : <>
        القيمة ({setting.unit_ar})، من {setting.minimum} إلى {setting.maximum}
        <input type="number" step="any" min={setting.minimum} max={setting.maximum} value={number}
          onChange={(e) => setNumber(e.target.value)} className="w-full px-3 py-2 rounded-lg text-sm" style={input} />
        </>}
      </label>
      <label className="block" style={{ fontSize: 12, color: T.muted }}>
        من قرّرها ومستنده
        <input type="text" maxLength={300} value={who} onChange={(e) => setWho(e.target.value)}
          className="w-full px-3 py-2 rounded-lg text-sm" style={input} />
      </label>
      {number.trim() !== '' && !inRange && (
        <p role="alert" style={{ fontSize: 12, color: T.danger }}>القيمة خارج الحدود.</p>
      )}
      {changed && (
        <p role="alert" style={{ fontSize: 12, color: T.danger }}>
          تغيّرت القيمة بعد أن فتحت النموذج. أغلقه وراجعها، ثم افتحه من جديد إن أردت تعديلها.
        </p>
      )}
      {save.isError && !changed && (
        <p role="alert" style={{ fontSize: 12, color: T.danger }}>{apiErrorMessage(save.error, 'تعذّر الحفظ')}</p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button full={false} disabled={changed || !inRange || who.trim().length < 3 || save.isPending}
          onClick={() => send({ value: typed, decided_by: who.trim() })}>حفظ</Button>
        {(setting.value != null || setting.problem) && (
          <Button full={false} tone="gold" disabled={changed || save.isPending} onClick={() => send({})}>إعادته «غير محدد»</Button>
        )}
        <button type="button" onClick={onDone} style={{ fontSize: 13, color: T.muted }}>إغلاق</button>
      </div>
    </div>
  );
}

function FarmValues({ farmId, fieldServicesOnly = false }: { farmId: string; fieldServicesOnly?: boolean }) {
  const [editing, setEditing] = useState<string | null>(null);
  const [unsaved, setUnsaved] = useState<string | null>(null);
  const closeDraft = () => setEditing(null);
  const saveRefused = (reason: string) => {
    closeDraft();
    setUnsaved(reason);
  };
  const { data, isLoading, error, isPaused, isPlaceholderData, refetch } = useAgronomicSettings(farmId, closeDraft);

  if (isPaused) return <p role="status">ننتظر عودة الاتصال للتحقق من الإعدادات.</p>;
  if (fieldServicesOnly && (error || isPlaceholderData))
    return <div role="alert">تعذّر تأكيد حالة الربط.
      <button type="button" className="mx-2 underline" onClick={() => void refetch()}>إعادة المحاولة</button>
    </div>;
  if (isLoading) return <Loader2 aria-label="جارٍ التحميل" className="w-5 h-5 animate-spin" style={{ color: T.green }} />;
  // رُفض الوصول: لا يبقى ما جُلب قبله ولا نموذجٌ مفتوح، حتى جوابٍ مخوَّل. وانقطاع الشبكة وحده لا يخفيه.
  if (data && 'refused' in data) return <p role="alert" style={{ color: T.danger }}>{data.refused}</p>;
  if (!data && error) return <p role="alert" style={{ color: T.danger }}>{apiErrorMessage(error, 'تعذّر تحميل القيم الزراعيّة')}</p>;
  if (!data) return <p style={{ color: T.muted }}>الخادم الحاليّ لا يدعم القيم الزراعيّة بعد.</p>;

  const settings = fieldServicesOnly ? data.settings.filter(s => s.key === 'links.field_services') : data.settings;
  if (fieldServicesOnly && settings.length !== 1)
    return <p role="alert">إعداد أدوات تشغيل الحقل غير متاح لهذه المزرعة.</p>;
  const history = fieldServicesOnly ? data.history.filter(c => c.key === 'links.field_services') : data.history;
  const names = new Map(settings.map((s) => [s.key, s]));
  return (
    <>
      {unsaved && <p role="alert" style={{ color: T.danger }}>لم يُحفظ التغيير. {unsaved}</p>}
      {fieldServicesOnly && data.can_manage !== true && <p role="status">يمكنك العرض فقط. اطلب التعديل من مسؤول المزرعة.</p>}
      {GROUPS.filter(group => settings.some(s => group.has(s.key))).map((group) => (
        <Card key={group.title}>
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>{group.title}</h3>
          {settings.filter((s) => group.has(s.key)).map((setting) => {
            const id = setting.key;
            return (
              <div key={id} role="group" aria-label={setting.label_ar} className="py-3" style={{ borderBottom: `1px solid ${T.line}` }}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span style={{ fontSize: 13, color: T.ink, fontWeight: 600 }}>{setting.label_ar}</span>
                  {setting.problem
                    ? <Pill tone="danger">قيمة مخزّنة غير صالحة</Pill>
                    : setting.value == null
                      ? <Pill tone="neutral">غير محدد</Pill>
                      : <Pill tone="ok">{id.startsWith('links.') ? linkLabel(setting.value) : id === CLAIM ? claimLabel(setting.value) : `${setting.value} ${setting.unit_ar}`}</Pill>}
                </div>
                <p style={{ fontSize: 12, color: T.muted }}>يُستعمل في: {setting.used_by_ar}</p>
                {setting.decided_by && <p style={{ fontSize: 12, color: T.muted }}>قرّرها: {setting.decided_by}</p>}
                {data.can_manage === true && editing !== id && (
                  <button type="button" onClick={() => { setUnsaved(null); setEditing(id); }} aria-label={`تعديل ${setting.label_ar}`}
                    style={{ fontSize: 13, color: T.green, fontWeight: 700 }}>تعديل</button>
                )}
                {data.can_manage === true && editing === id && <EditForm farmId={farmId} setting={setting} onDone={closeDraft} onRefused={saveRefused} />}
              </div>
            );
          })}
        </Card>
      ))}
      {history.length > 0 && (
        <Card>
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>آخر التغييرات</h3>
          <ul aria-label="آخر التغييرات">
            {history.slice(0, 20).map((change, at) => (
              <li key={`${change.changed_at}-${at}`} className="py-2" style={{ fontSize: 12, color: T.ink, borderBottom: `1px solid ${T.line}` }}>
                {names.get(change.key)?.label_ar ?? change.key}: من {said(change.previous, change.key)} إلى {said(change.new, change.key)}
                <span style={{ color: T.muted }}> — {when(change.changed_at)}، الحساب {change.changed_by ?? 'غير مسجّل'}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </>
  );
}

export default function AgronomicSettingsPanel({ fieldServicesFarm }: { fieldServicesFarm?: string }) {
  const farms = useFarms();
  const [chosen, setChosen] = useState('');
  if (farms.isPaused) return <p role="status">ننتظر عودة الاتصال للتحقق من المزارع.</p>;
  if (farms.isError && !farms.data) return <div role="alert" style={{ color: T.danger }}>
    تعذّر جلب المزارع
    <button type="button" className="mx-2 underline" onClick={() => void farms.refetch()}>إعادة المحاولة</button>
  </div>;
  if (!farms.data) return <Loader2 aria-label="جارٍ التحميل" className="w-5 h-5 animate-spin" style={{ color: T.green }} />;
  if (farms.data.length === 0) return <p style={{ color: T.muted }}>لا مزارع مسجّلة.</p>;

  if (fieldServicesFarm) {
    const farm = farms.data.find(item => item.farm_id === fieldServicesFarm);
    if (!farm || farms.isError || farms.isPlaceholderData)
      return <div role="alert">
        تعذّر تأكيد المزرعة في قائمة مزارع هذا الحساب.
        <button type="button" className="mx-2 underline" onClick={() => void farms.refetch()}>تحديث قائمة المزارع</button>
      </div>;
    return (
      <div className="space-y-3">
        <p>تسري هذه الإعدادات على جميع حقول مزرعة <strong>{farm.name}</strong>.</p>
        <FarmValues key={JSON.stringify([getAuthScope(), fieldServicesFarm])} farmId={fieldServicesFarm} fieldServicesOnly />
      </div>
    );
  }

  const farmId = chosen || (farms.data.length === 1 ? farms.data[0].farm_id : '');
  return (
    <div className="space-y-4" data-testid="agronomic-settings">
      <p style={{ fontSize: 13, color: T.muted }}>
        يحدّد المختصّ الزراعيّ هذه القيم لكلّ مزرعة. ما بقي «غير محدد» يعمل النظام فيه كما كان، دون قيمة مفترضة.
      </p>
      <label className="block" style={{ fontSize: 13, color: T.ink }}>
        المزرعة
        <select value={farmId} onChange={(e) => setChosen(e.target.value)} className="w-full px-3 py-2 rounded-lg text-sm" style={input}>
          <option value="">اختر المزرعة</option>
          {farms.data.map((farm) => <option key={farm.farm_id} value={farm.farm_id}>{farm.name}</option>)}
        </select>
      </label>
      {farmId && <FarmValues key={JSON.stringify([getAuthScope(), farmId])} farmId={farmId} />}
    </div>
  );
}
