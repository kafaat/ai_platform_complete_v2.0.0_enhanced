// قيم زراعيّة يحدّدها المختصّ للمزرعة (ADR-0064): الوحدة والحدود، ومن قرّرها، وما كان قبلها.
// غير المحدَّد يُعرض «غير محدد» ولا تُقترح له قيمة.
import { useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Button, Card, Pill } from '../ds/atoms';
import { T } from '../ds/tokens';
import { apiErrorMessage } from '../../services/api';
import { when } from '../../lib/farmAssets';
import {
  useAgronomicSettings, useSaveAgronomicSetting,
  type AgronomicSetting, type SettingChange,
} from '../../hooks/useAgronomicSettings';

const GROUPS: { title: string; has: (key: string) => boolean }[] = [
  { title: 'المجسّات والصور', has: (key) => !key.includes('.') },
  { title: 'عمر النصيحة قبل التنفيذ', has: (key) => key.startsWith('advice_max_age_hours.') },
  { title: 'أقلّ كفاءة ريّ مقبولة لكلّ طريقة', has: (key) => key.startsWith('minimum_application_efficiency_pct.') },
];

const input: React.CSSProperties = {
  background: T.card, border: `1px solid ${T.line}`, color: T.ink, outline: 'none',
};
const said = (value: SettingChange['new']) => (value?.value == null ? 'غير محدد' : String(value.value));

function EditForm({ setting, onDone }: { setting: AgronomicSetting; onDone: () => void }) {
  const [number, setNumber] = useState(setting.value == null ? '' : String(setting.value));
  const [who, setWho] = useState('');
  const save = useSaveAgronomicSetting();
  const typed = number.trim() === '' ? NaN : Number(number);
  const inRange = typed >= setting.minimum && typed <= setting.maximum;
  const send = (value: { value: number; decided_by: string } | Record<string, never>) =>
    save.mutate({ scope: setting.scope, key: setting.key, value }, { onSuccess: onDone });

  return (
    <div className="space-y-2 mt-2">
      <label className="block" style={{ fontSize: 12, color: T.muted }}>
        القيمة ({setting.unit_ar})، من {setting.minimum} إلى {setting.maximum}
        <input type="number" step="any" min={setting.minimum} max={setting.maximum} value={number}
          onChange={(e) => setNumber(e.target.value)} className="w-full px-3 py-2 rounded-lg text-sm" style={input} />
      </label>
      <label className="block" style={{ fontSize: 12, color: T.muted }}>
        من قرّرها ومستنده
        <input type="text" maxLength={300} value={who} onChange={(e) => setWho(e.target.value)}
          className="w-full px-3 py-2 rounded-lg text-sm" style={input} />
      </label>
      {number.trim() !== '' && !inRange && (
        <p role="alert" style={{ fontSize: 12, color: T.danger }}>القيمة خارج الحدود.</p>
      )}
      {save.isError && (
        <p role="alert" style={{ fontSize: 12, color: T.danger }}>{apiErrorMessage(save.error, 'تعذّر الحفظ')}</p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button full={false} disabled={!inRange || who.trim().length < 3 || save.isPending}
          onClick={() => send({ value: typed, decided_by: who.trim() })}>حفظ</Button>
        {(setting.value != null || setting.problem) && (
          <Button full={false} tone="gold" disabled={save.isPending} onClick={() => send({})}>إعادته «غير محدد»</Button>
        )}
        <button type="button" onClick={onDone} style={{ fontSize: 13, color: T.muted }}>إغلاق</button>
      </div>
    </div>
  );
}

export default function AgronomicSettingsPanel({ canEdit }: { canEdit: boolean }) {
  const { data, isLoading, isError, error } = useAgronomicSettings();
  const [editing, setEditing] = useState<string | null>(null);

  if (isLoading) return <Loader2 aria-label="جارٍ التحميل" className="w-5 h-5 animate-spin" style={{ color: T.green }} />;
  if (isError) return <p role="alert" style={{ color: T.danger }}>{apiErrorMessage(error, 'تعذّر تحميل القيم الزراعيّة')}</p>;
  if (!data) return <p style={{ color: T.muted }}>الخادم الحاليّ لا يدعم القيم الزراعيّة بعد.</p>;

  const names = new Map(data.settings.map((s) => [`${s.scope}/${s.key}`, s]));
  return (
    <div className="space-y-4" data-testid="agronomic-settings">
      <p style={{ fontSize: 13, color: T.muted }}>
        يحدّد المختصّ الزراعيّ هذه القيم. ما بقي «غير محدد» يعمل النظام فيه كما كان، دون قيمة مفترضة.
      </p>
      {!data.history_kept && (
        <p role="alert" style={{ fontSize: 13, color: T.warn }}>
          الحفظ متوقّف: سجلّ تغيّرات الإعدادات غير مفعّل على الخادم بعد.
        </p>
      )}
      {GROUPS.map((group) => (
        <Card key={group.title}>
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>{group.title}</h3>
          {data.settings.filter((s) => group.has(s.key)).map((setting) => {
            const id = `${setting.scope}/${setting.key}`;
            return (
              <div key={id} role="group" aria-label={setting.label_ar} className="py-3" style={{ borderBottom: `1px solid ${T.line}` }}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span style={{ fontSize: 13, color: T.ink, fontWeight: 600 }}>{setting.label_ar}</span>
                  {setting.problem
                    ? <Pill tone="danger">قيمة مخزّنة غير صالحة</Pill>
                    : setting.value == null
                      ? <Pill tone="neutral">غير محدد</Pill>
                      : <Pill tone="ok">{`${setting.value} ${setting.unit_ar}`}</Pill>}
                </div>
                <p style={{ fontSize: 12, color: T.muted }}>يُستعمل في: {setting.used_by_ar}</p>
                {setting.decided_by && <p style={{ fontSize: 12, color: T.muted }}>قرّرها: {setting.decided_by}</p>}
                {canEdit && data.history_kept && editing !== id && (
                  <button type="button" onClick={() => setEditing(id)} aria-label={`تعديل ${setting.label_ar}`}
                    style={{ fontSize: 13, color: T.green, fontWeight: 700 }}>تعديل</button>
                )}
                {editing === id && <EditForm setting={setting} onDone={() => setEditing(null)} />}
              </div>
            );
          })}
        </Card>
      ))}
      {data.history.length > 0 && (
        <Card>
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>آخر التغييرات</h3>
          <ul aria-label="آخر التغييرات">
            {data.history.slice(0, 20).map((change, at) => (
              <li key={`${change.changed_at}-${at}`} className="py-2" style={{ fontSize: 12, color: T.ink, borderBottom: `1px solid ${T.line}` }}>
                {names.get(`${change.scope}/${change.key}`)?.label_ar ?? change.key}: من {said(change.previous)} إلى {said(change.new)}
                <span style={{ color: T.muted }}> — {when(change.changed_at)}، الحساب {change.changed_by ?? 'غير مسجّل'}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </div>
  );
}
