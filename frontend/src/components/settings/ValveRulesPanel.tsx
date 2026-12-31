// تبويب «الري والصمامات» (ADR-0068): توقيت المزرعة، وساعات قواعد الفتح وأيّامها وحدّها ومهلتها، وتحويل
// القاعدة القديمة إلى توقيت المزرعة. الإغلاق ومدّة الفتح القصوى والإيقاف الطارئ ليست إعدادات.
import { useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Button, Card, Pill } from '../ds/atoms';
import { T } from '../ds/tokens';
import { apiErrorMessage } from '../../services/api';
import type {
  Conversion, RuleEdit, RuleHours, RuleSchedule, ValveChange, ValveRule, ValveRules, ZoneSeen,
} from '../../services/api/valveRules';
import { useSaveTimezone, useSaveValveRule, useValveRules } from '../../hooks/useValveRules';
import { inUtc, offsetMinutes, timezoneNames } from '../../lib/farmTimezones';
import { when } from '../../lib/farmAssets';
import FarmChoice, { inputStyle } from './FarmChoice';

/** 0 = الإثنين، كما يقرؤها الخادم. */
const DAYS = ['الإثنين', 'الثلاثاء', 'الأربعاء', 'الخميس', 'الجمعة', 'السبت', 'الأحد'];
const WEEK = [5, 6, 0, 1, 2, 3, 4];
/** ما يخزّنه الجدول لقاعدة بلا حدّ؛ والصفر يُقرأ مثله. */
const NO_LIMIT = 999;

const small: React.CSSProperties = { fontSize: 12, color: T.muted };
const danger: React.CSSProperties = { fontSize: 12, color: T.danger };
const box = 'w-full px-3 py-2 rounded-lg text-sm';

const daysText = (days: unknown) => (
  !Array.isArray(days) ? 'كلّ الأيّام'
    : days.length === 0 ? 'لا يوم'
      : WEEK.filter((day) => days.includes(day)).map((day) => DAYS[day]).join('، '));
const hoursText = (hours: RuleHours | null) => {
  if (!hours) return 'غير معروف';
  const { start, end, days } = hours;
  const window = start && end
    ? `من ${start.slice(0, 5)} إلى ${end.slice(0, 5)}${start > end ? ' من اليوم التالي' : ''}` : 'اليوم كلّه';
  return `${window}، ${daysText(days)}`;
};
const offsetText = (minutes: number) => {
  const two = (n: number) => String(n).padStart(2, '0');
  const size = Math.abs(minutes);
  return `UTC${minutes < 0 ? '−' : '+'}${two(Math.floor(size / 60))}:${two(size % 60)}`;
};
const lengthText = (minutes: number) => {
  const [hours, rest] = [Math.floor(minutes / 60), minutes % 60];
  return [hours && `${hours} ساعة`, rest && `${rest} دقيقة`].filter(Boolean).join(' و');
};
const limitText = (runs: unknown) => (Number(runs) >= NO_LIMIT || !runs ? 'بلا حدّ' : String(runs));
const minutesText = (seconds: unknown) => `${Math.round(Number(seconds) / 6) / 10} دقيقة`;
/** رقمٌ كما يُكتب بأيّ لوحة مفاتيح عربيّة أو لاتينيّة، أو null إن لم يكن رقمًا. */
const typedNumber = (text: string) => {
  const latin = text.trim().replace(/[٠-٩۰-۹]/g, (digit) => String(digit.charCodeAt(0) & 15)).replace('٫', '.');
  return /^\d+(\.\d+)?$/.test(latin) ? Number(latin) : null;
};
const ruleName = (rule: ValveRule) => rule.name || `قاعدة ${rule.device}`;

function Schedule({ of }: { of: RuleSchedule }) {
  return (
    <>
      <p style={{ fontSize: 13, color: T.ink }}>بتوقيت المزرعة: {hoursText(of.farm)}</p>
      <p style={small}>يقابله بتوقيت UTC: {hoursText(of.utc)}</p>
    </>
  );
}

function ZoneCard({ tab }: { tab: ValveRules }) {
  const [draft, setDraft] = useState<{ zone: string; seen: ZoneSeen } | null>(null);
  const save = useSaveTimezone(tab.farm_id);
  const zone = draft?.zone ?? '';
  const next = zone ? offsetMinutes(zone) : null;
  const moved = tab.rules.filter((rule) => !rule.closes && rule.time_basis === 'farm_local');
  const by = next === null || tab.utc_offset_minutes === null ? null : next - tab.utc_offset_minutes;
  const held = tab.timezone_valid ? [] : moved.filter((rule) => rule.enabled);
  const stale = draft !== null && !save.isPending && !save.isSuccess
    && (draft.seen.zone !== tab.timezone || draft.seen.rules !== tab.rules_version);
  const names = [...new Set([...(tab.timezone && tab.timezone_valid ? [tab.timezone] : []), ...timezoneNames()])];

  return (
    <Card>
      <div role="group" aria-label="توقيت المزرعة">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>توقيت المزرعة</h3>
          {tab.timezone_valid
            ? <Pill tone="ok">{tab.timezone}{tab.utc_offset_minutes !== null && ` (${offsetText(tab.utc_offset_minutes)})`}</Pill>
            : <Pill tone="danger">{tab.timezone ? `غير صالح: ${tab.timezone}` : 'غير محدد'}</Pill>}
        </div>
        <p style={small}>تُقرأ عليه ساعات القواعد وأيّامها وحدّها اليوميّ. ما نُفّذ وسجلّ التدقيق يبقيان بتوقيت UTC.</p>
        {!tab.timezone_valid && <p style={danger}>لا تفتح قاعدةٌ على توقيت المزرعة صمّامًا قبل تحديده. الإغلاق لا ينتظره.</p>}
        {tab.clocks_move && <p style={small}>ساعات هذه المنطقة تتغيّر خلال السنة، فما يقابلها بتوقيت UTC أدناه هو لليوم.</p>}
        {tab.can_manage && !draft && (
          <button type="button" onClick={() => { save.reset(); setDraft({ zone: tab.timezone_valid ? tab.timezone ?? '' : '', seen: { zone: tab.timezone, rules: tab.rules_version } }); }}
            style={{ fontSize: 13, color: T.green, fontWeight: 700 }}>تعديل توقيت المزرعة</button>
        )}
        {tab.can_manage && draft && (
          <div className="space-y-2 mt-2">
            <label className="block" style={small}>
              المنطقة الزمنيّة
              <select value={zone} onChange={(e) => setDraft({ ...draft, zone: e.target.value })} className={box} style={inputStyle}>
                <option value="">اختر المنطقة</option>
                {names.map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
            {zone && zone !== draft.seen.zone && (
              <div role="alert" style={{ fontSize: 12, color: T.warn }}>
                <p>تبقى الساعات المكتوبة أرقامها، وتتحرّك معها أوقات التشغيل الفعليّة ويوم المزرعة في سجلّاتها.</p>
                {moved.length > 0 && by !== null && by !== 0 && (
                  <p>تفتح {by > 0 ? 'أبكر' : 'أبعد'} من موعدها الحاليّ بمقدار {lengthText(Math.abs(by))}: {moved.map(ruleName).join('، ')}.</p>
                )}
                {held.length > 0 && (
                  <p>كانت هذه القواعد لا تفتح لغياب التوقيت، وقد تبدأ الفتح بعد حفظه: {held.map(ruleName).join('، ')}.</p>
                )}
                {by === 0 && <p>الفرق عن UTC اليوم هو نفسه، فلا يتحرّك شيء اليوم.</p>}
              </div>
            )}
            {stale && <p role="alert" style={danger}>تغيّر توقيت المزرعة أو قاعدة تتحرّك معه بعد أن فتحت النموذج. راجع القواعد أدناه، ثم أغلقه وافتحه من جديد.</p>}
            {save.isError && !stale && <p role="alert" style={danger}>{apiErrorMessage(save.error, 'تعذّر الحفظ')}</p>}
            <div className="flex flex-wrap gap-2">
              <Button full={false} disabled={!zone || zone === draft.seen.zone || stale || save.isPending}
                onClick={() => save.mutate({ timezone: zone, seen: draft.seen }, { onSuccess: () => setDraft(null) })}>حفظ التوقيت</Button>
              <button type="button" onClick={() => setDraft(null)} style={{ fontSize: 13, color: T.muted }}>إغلاق</button>
            </div>
          </div>
        )}
      </div>
    </Card>
  );
}

type SaveRule = ReturnType<typeof useSaveValveRule>;

function FormEnd({ save, stale, disabled, label, onSave, onDone }: {
  save: SaveRule; stale: boolean; disabled: boolean; label: string; onSave: () => void; onDone: () => void;
}) {
  return (
    <>
      {stale && <p role="alert" style={danger}>تغيّرت القاعدة أو توقيت المزرعة بعد أن فتحت النموذج. أغلقه وراجعها، ثم افتحه من جديد.</p>}
      {save.isError && !stale && <p role="alert" style={danger}>{apiErrorMessage(save.error, 'تعذّر الحفظ')}</p>}
      <div className="flex flex-wrap gap-2">
        <Button full={false} disabled={disabled || stale || save.isPending} onClick={onSave}>{label}</Button>
        <button type="button" onClick={onDone} style={{ fontSize: 13, color: T.muted }}>إغلاق</button>
      </div>
    </>
  );
}

const UTC_DAY = { '-1': ' من اليوم السابق', 0: '', 1: ' من اليوم التالي' };

function EditForm({ rule, offset, save, stale, seen, onDone }: {
  rule: ValveRule; offset: number | null; save: SaveRule; stale: boolean; seen: string; onDone: () => void;
}) {
  const onFarm = rule.time_basis === 'farm_local';
  const stored = rule.schedule.farm;
  const [first] = useState({
    whole: !stored?.start, start: stored?.start?.slice(0, 5) ?? '', end: stored?.end?.slice(0, 5) ?? '',
    days: stored?.days ?? WEEK, unlimited: !rule.max_daily_runs || rule.max_daily_runs >= NO_LIMIT,
    runs: !rule.max_daily_runs || rule.max_daily_runs >= NO_LIMIT ? '' : String(rule.max_daily_runs),
    wait: String(rule.cooldown_sec / 60),
  });
  const [form, setForm] = useState(first);
  const set = (change: Partial<typeof first>) => setForm((old) => ({ ...old, ...change }));

  const edit: RuleEdit = {};
  if (onFarm && (form.whole !== first.whole || (!form.whole && (form.start !== first.start || form.end !== first.end)))) {
    edit.time_window_start = form.whole ? null : form.start;
    edit.time_window_end = form.whole ? null : form.end;
  }
  if (onFarm && [...form.days].sort().join() !== [...first.days].sort().join()) edit.days_of_week = [...form.days].sort();
  const runs = typedNumber(form.runs);
  const wait = typedNumber(form.wait);
  if (form.unlimited !== first.unlimited || (!form.unlimited && form.runs !== first.runs)) {
    edit.max_daily_runs = form.unlimited ? NO_LIMIT : runs ?? undefined;
  }
  if (form.wait !== first.wait) edit.cooldown_sec = Math.round((wait ?? 0) * 60);
  // لماذا لا يُحفَظ بعد. الحقل الفارغ ليس «بلا حدّ».
  const why = [
    !form.whole && !(form.start && form.end) && 'اكتب بداية الساعات ونهايتها، أو اختر اليوم كلّه.',
    form.days.length === 0 && 'اختر يومًا واحدًا على الأقلّ.',
    !form.unlimited && !(runs !== null && Number.isInteger(runs) && runs >= 1 && runs < NO_LIMIT)
      && `اكتب الحدّ اليوميّ عددًا صحيحًا من 1 إلى ${NO_LIMIT - 1}، أو اختر «بلا حدّ».`,
    wait === null && 'اكتب المهلة بالدقائق رقمًا، وصفر إن لم تُرَد مهلة.',
  ].filter(Boolean);
  const utc = (clock: string) => {
    if (!clock || offset === null) return 'غير معروف';
    const at = inUtc(clock, offset);
    return `${at.time}${UTC_DAY[at.day]}`;
  };

  return (
    <div className="space-y-2 mt-2">
      {onFarm ? (
        <>
          <label className="flex items-center gap-2" style={small}>
            <input type="checkbox" checked={form.whole} onChange={(e) => set({ whole: e.target.checked })} />
            يُسمح بالفتح في اليوم كلّه
          </label>
          {!form.whole && (
            <div className="flex flex-wrap gap-2">
              {([['start', 'بداية الساعات'], ['end', 'نهاية الساعات']] as const).map(([side, label]) => (
                <label key={side} className="flex-1" style={small}>
                  {label} (توقيت المزرعة)
                  <input type="time" value={form[side]} onChange={(e) => set({ [side]: e.target.value })} className={box} style={inputStyle} />
                  <span>بتوقيت UTC: {utc(form[side])}</span>
                </label>
              ))}
            </div>
          )}
          {!form.whole && form.start > form.end && form.end && (
            <p style={{ fontSize: 12, color: T.warn }}>تعبر منتصف الليل: ما بعده يُحسب لليوم الذي بدأت فيه.</p>
          )}
          <fieldset>
            <legend style={small}>الأيّام (يوم المزرعة الذي تبدأ فيه الساعات)</legend>
            <div className="flex flex-wrap gap-3">
              {WEEK.map((day) => (
                <label key={day} className="flex items-center gap-1" style={{ fontSize: 12, color: T.ink }}>
                  <input type="checkbox" checked={form.days.includes(day)}
                    onChange={(e) => set({ days: e.target.checked ? [...form.days, day] : form.days.filter((d) => d !== day) })} />
                  {DAYS[day]}
                </label>
              ))}
            </div>
          </fieldset>
        </>
      ) : <p style={small}>تُعدَّل ساعات هذه القاعدة وأيّامها بعد تحويلها إلى توقيت المزرعة.</p>}
      <label className="flex items-center gap-2" style={small}>
        <input type="checkbox" checked={form.unlimited} onChange={(e) => set({ unlimited: e.target.checked })} />
        بلا حدّ لعدد الفتحات في اليوم
      </label>
      {!form.unlimited && (
        <label className="block" style={small}>
          أقصى عدد فتحات في اليوم
          <input type="text" inputMode="numeric" value={form.runs} onChange={(e) => set({ runs: e.target.value })} className={box} style={inputStyle} />
        </label>
      )}
      <label className="block" style={small}>
        المهلة بين فتحتين (دقيقة)
        <input type="text" inputMode="decimal" value={form.wait} onChange={(e) => set({ wait: e.target.value })} className={box} style={inputStyle} />
      </label>
      {why.map((reason) => <p key={String(reason)} role="status" style={danger}>{reason}</p>)}
      <FormEnd save={save} stale={stale} label="حفظ" onDone={onDone} disabled={why.length > 0 || Object.keys(edit).length === 0}
        onSave={() => save.mutate({ version: seen, edit }, { onSuccess: onDone })} />
    </div>
  );
}

const MEANINGS: { how: Conversion; title: string }[] = [
  { how: 'same_time', title: 'تبقى تفتح في الوقت الفعليّ نفسه، وتُكتب ساعاتها بتوقيت المزرعة' },
  { how: 'same_hours', title: 'كانت الساعات مقصودة بتوقيت المزرعة: تبقى الأرقام ويتغيّر الوقت الفعليّ' },
];

function ConvertForm({ rule, clocksMove, save, stale, seen, onDone }: {
  rule: ValveRule; clocksMove: boolean | null; save: SaveRule; stale: boolean; seen: string; onDone: () => void;
}) {
  const [how, setHow] = useState<Conversion | null>(null);
  const [sure, setSure] = useState(false);
  // ما رآه حين فتح النموذج: لا يتبدّل تحت يده.
  const [shown] = useState({ before: rule.schedule, after: rule.conversions });
  if (!shown.after) return null;
  return (
    <div className="space-y-2 mt-2">
      <div role="group" aria-label="قبل التحويل"><p style={small}>قبل التحويل</p><Schedule of={shown.before} /></div>
      {MEANINGS.map(({ how: one, title }) => (
        <div key={one} className="rounded-lg p-2" style={{ border: `1px solid ${how === one ? T.green : T.line}` }}>
          <label className="flex items-center gap-2" style={{ fontSize: 13, color: T.ink, fontWeight: 600 }}>
            <input type="radio" name={`convert-${rule.rule_id}`} checked={how === one} onChange={() => { setHow(one); setSure(false); }} />
            {title}
          </label>
          <div role="group" aria-label={`بعد التحويل: ${title}`}><p style={small}>بعد التحويل</p><Schedule of={shown.after![one]} /></div>
        </div>
      ))}
      {clocksMove && (
        <p style={{ fontSize: 12, color: T.warn }}>
          ساعات هذه المنطقة تتغيّر خلال السنة: يبقى الوقت الفعليّ كما كان حتى تتغيّر، ثم تتبع القاعدة ساعة المزرعة. وما يقابلها بتوقيت UTC هنا هو لليوم.
        </p>
      )}
      <label className="flex items-center gap-2" style={{ fontSize: 13, color: T.ink }}>
        <input type="checkbox" checked={sure} disabled={!how} onChange={(e) => setSure(e.target.checked)} />
        راجعت الجدول قبل التحويل وبعده لهذه القاعدة
      </label>
      <p style={small}>لا تعود القاعدة إلى توقيت UTC من هذه الشاشة.</p>
      <FormEnd save={save} stale={stale} label="تأكيد التحويل" onDone={onDone} disabled={!how || !sure}
        onSave={() => how && save.mutate({ version: seen, edit: { convert: how } }, { onSuccess: onDone })} />
    </div>
  );
}

function RuleCard({ rule, tab }: { rule: ValveRule; tab: ValveRules }) {
  const [open, setOpen] = useState<{ form: 'edit' | 'convert'; seen: string } | null>(null);
  const save = useSaveValveRule(tab.farm_id, rule.rule_id);
  const start = (form: 'edit' | 'convert') => { save.reset(); setOpen({ form, seen: rule.version }); };
  const done = () => setOpen(null);
  const stale = open !== null && open.seen !== rule.version && !save.isPending && !save.isSuccess;
  const name = ruleName(rule);
  const link: React.CSSProperties = { fontSize: 13, color: T.green, fontWeight: 700 };

  return (
    <div role="group" aria-label={name} className="py-3" style={{ borderBottom: `1px solid ${T.line}` }}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span style={{ fontSize: 13, color: T.ink, fontWeight: 600 }}>{name}</span>
        <span className="flex gap-1">
          <Pill tone={rule.closes ? 'neutral' : 'ok'}>{rule.closes ? 'إغلاق' : 'فتح'}</Pill>
          {!rule.enabled && <Pill tone="neutral">متوقفة</Pill>}
        </span>
      </div>
      <p style={small}>
        {rule.field_name ?? 'حقل غير مسمّى'}، الصمّام {rule.device}، حين{' '}
        <bdi dir="ltr">{rule.sensor} {rule.operator} {rule.threshold ?? '؟'}</bdi>
      </p>
      {rule.closes
        ? <p style={{ fontSize: 13, color: T.ink }}>تُغلق في أيّ وقت يتحقّق فيه شرطها: لا ساعات ولا أيّام ولا حدّ ولا مهلة.</p>
        : (
          <>
            <Schedule of={rule.schedule} />
            <p style={small}>الحدّ اليوميّ: {limitText(rule.max_daily_runs)}. المهلة بين فتحتين: {minutesText(rule.cooldown_sec)}.</p>
          </>
        )}
      {rule.notes.length > 0 && (
        <ul aria-label={`ما يُراجَع في ${name}`} style={{ fontSize: 12, color: T.warn }}>
          {rule.notes.map((note) => <li key={note.message_ar}>{note.message_ar}</li>)}
        </ul>
      )}
      {tab.can_manage && !rule.closes && !open && (
        <div className="flex flex-wrap gap-4">
          <button type="button" onClick={() => start('edit')} aria-label={`تعديل ${name}`} style={link}>تعديل</button>
          {rule.conversions && (
            <button type="button" onClick={() => start('convert')} aria-label={`تحويل ${name} إلى توقيت المزرعة`} style={link}>تحويل إلى توقيت المزرعة</button>
          )}
        </div>
      )}
      {tab.can_manage && open?.form === 'edit' && (
        <EditForm rule={rule} offset={tab.utc_offset_minutes} save={save} stale={stale} seen={open.seen} onDone={done} />
      )}
      {tab.can_manage && open?.form === 'convert' && (
        <ConvertForm rule={rule} clocksMove={tab.clocks_move} save={save} stale={stale} seen={open.seen} onDone={done} />
      )}
    </div>
  );
}

const CHANGED: Record<string, [string, (value: unknown) => string]> = {
  timezone: ['توقيت المزرعة', (v) => (v ? String(v) : 'غير محدد')],
  time_basis: ['توقيت القاعدة', (v) => (v === 'farm_local' ? 'المزرعة' : 'UTC')],
  time_window_start: ['البداية', (v) => (v ? String(v).slice(0, 5) : 'اليوم كلّه')],
  time_window_end: ['النهاية', (v) => (v ? String(v).slice(0, 5) : 'اليوم كلّه')],
  days_of_week: ['الأيّام', daysText],
  max_daily_runs: ['الحدّ اليوميّ', limitText],
  cooldown_sec: ['المهلة', minutesText],
};
const changeText = ({ previous, new: now }: ValveChange) => Object.entries(CHANGED)
  .filter(([field]) => now && previous && field in now && field in previous && String(now[field]) !== String(previous[field]))
  .map(([field, [label, text]]) => `${label}: من ${text(previous![field])} إلى ${text(now![field])}`)
  .join('؛ ');

function FarmValves({ farmId }: { farmId: string }) {
  const { data, isLoading, error } = useValveRules(farmId);
  if (isLoading) return <Loader2 aria-label="جارٍ التحميل" className="w-5 h-5 animate-spin" style={{ color: T.green }} />;
  if (data && 'refused' in data) return <p role="alert" style={{ color: T.danger }}>{data.refused}</p>;
  if (!data) return <p role="alert" style={{ color: T.danger }}>{apiErrorMessage(error, 'تعذّر تحميل قواعد الصمامات')}</p>;

  const names = new Map(data.rules.map((rule) => [rule.rule_id, ruleName(rule)]));
  return (
    <>
      {error && <p role="alert" style={{ color: T.danger }}>تعذّر التحديث الآن. ما يلي هو آخر ما قُرئ.</p>}
      <ZoneCard tab={data} />
      <Card>
        <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>قواعد الصمامات</h3>
        {data.rules.length === 0 && <p style={small}>لا قواعد لصمامات هذه المزرعة.</p>}
        {data.rules.map((rule) => <RuleCard key={rule.rule_id} rule={rule} tab={data} />)}
        {!!data.rules_without_farm && (
          <p style={{ fontSize: 12, color: T.warn }}>
            قواعد لا تقع على أيّ مزرعة: {data.rules_without_farm}. حقلها أو صمّامها غير مسجّل، فلا تعمل ولا تظهر هنا.
          </p>
        )}
      </Card>
      <Card>
        <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>ليس من الإعدادات</h3>
        <p style={small}>الإغلاق مسموح في كلّ وقت. حدود الأمان لمدّة الفتح والإيقاف الطارئ ثابتة، والتنفيذ والتدقيق يُحفظان بتوقيت UTC.</p>
      </Card>
      {data.history.length > 0 && (
        <Card>
          <h3 style={{ fontSize: 14, fontWeight: 700, color: T.brownSoft }}>آخر التغييرات</h3>
          <ul aria-label="آخر التغييرات">
            {data.history.slice(0, 20).map((change, at) => (
              <li key={`${change.changed_at}-${at}`} className="py-2" style={{ fontSize: 12, color: T.ink, borderBottom: `1px solid ${T.line}` }}>
                {change.rule_id && `${names.get(change.rule_id) ?? change.rule_id}: `}{changeText(change) || 'تغيير غير مقروء'}
                <span style={{ color: T.muted }}> — {when(change.changed_at)}، الحساب {change.changed_by ?? 'غير مسجّل'}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </>
  );
}

export default function ValveRulesPanel() {
  return (
    <div className="space-y-4" data-testid="valve-rules-settings">
      <p style={{ fontSize: 13, color: T.muted }}>متى يُسمح لقواعد الفتح الآليّ أن تفتح صمّامًا. تعديلها هنا لا يفتح صمّامًا ولا يشغّل قاعدة.</p>
      <FarmChoice>{(farmId) => <FarmValves key={farmId} farmId={farmId} />}</FarmChoice>
    </div>
  );
}
