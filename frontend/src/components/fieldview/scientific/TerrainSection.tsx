import { lazy, Suspense, useState } from 'react';
import { useFieldTerrain } from '../../../hooks/useApi';
import { useAuthSessionQueryIdentity } from '../../../hooks/useAuth';
import type { Device } from '../../../services/api';
import type { TerrainSurface } from '../../../services/api/fieldTerrain';
import { terrainAnchor } from '../../maphub/terrainDevice';

const Surface = lazy(() => import('../../maphub/TerrainSurfaceView'));
type Props = { fieldId: string; tenantId: string; devices?: Device[] };

// Same bounds as TerrainSurfaceView. A null is a gap, never ground at zero.
function validGrid(s: TerrainSurface) {
  const rows = s.rows_m;
  if (!Array.isArray(rows) || rows.length < 2 || rows.length > 48 || s.vertical_unit !== 'm') return false;
  const w = rows[0]?.length;
  return w >= 2 && w <= 48 && [s.dx_m, s.dy_m].every(x => x > 0 && Number.isFinite(x * 48)) &&
    rows.every(row => Array.isArray(row) && row.length === w &&
      row.every(z => z === null || Number.isFinite(z))) && rows.some(row => row.some(z => z !== null));
}

function georeferenced(s: TerrainSurface) {
  const g = s.lonlat;
  if (!g || ![g.first, g.east, g.south].every(v => Array.isArray(v) && v.length === 2 && v.every(Number.isFinite))) return false;
  const [a, d] = g.east, [b, e] = g.south;
  return a > 0 && e < 0 && a * e - b * d < 0 &&
    [0, s.rows_m[0].length - 1].every(x => [0, s.rows_m.length - 1].every(y =>
      Math.abs(g.first[0] + x * a + y * b) <= 180 && Math.abs(g.first[1] + x * d + y * e) <= 90));
}

function Transect({ surface, datum, devices }: {surface: TerrainSurface; datum: string; devices: Device[]}) {
  const [south, setSouth] = useState(false);
  const [index, setIndex] = useState<number>();
  const [show3d, setShow3d] = useState(false);
  const { rows_m: rows, dx_m: dx, dy_m: dy } = surface;
  const count = south ? rows[0].length : rows.length;
  const line = Math.min(index ?? Math.floor(count / 2), count - 1);
  const values = south ? rows.map(row => row[line]) : rows[line];
  const valid = values.filter((z): z is number => z !== null);
  const lo = Math.min(...valid), hi = Math.max(...valid);
  const step = south ? dy : dx;
  const x = (i: number) => 16 + 328 * i / (values.length - 1);
  const y = (z: number) => hi === lo ? 56 : 98 - 84 * (z - lo) / (hi - lo);
  const geo = georeferenced(surface);
  const locations = geo ? devices.flatMap(device => {
    const p = terrainAnchor(surface, device.installation);
    if (!p) return [];
    return [{ device, distance: (south ? p.y : p.x) * step,
      offset: Math.abs((south ? p.x : p.y) - line) * (south ? dx : dy) }];
  }) : [];

  return <>
    <p>نموذج الارتفاع · {datum} · تباعد النقاط {step.toFixed(1)} م. المقطع من شبكة السطح ولا يقيس عمق التربة.</p>
    <label>اتجاه المقطع{' '}
      <select value={south ? 'south' : 'east'} onChange={event => {
        setSouth(event.target.value === 'south');
        setIndex(undefined);
      }}>
        <option value="east">من الغرب إلى الشرق</option>
        <option value="south">من الشمال إلى الجنوب</option>
      </select>
    </label>
    <label style={{ display: 'block' }}>{south ? 'العمود من الغرب' : 'الصف من الشمال'} · {line + 1} من {count}
      <input type="range" dir="ltr" style={{ width: '100%' }} min={1} max={count} value={line + 1}
        onChange={event => setIndex(event.target.valueAsNumber - 1)} />
    </label>
    {valid.length ? <>
      <svg viewBox="0 0 360 128" width="100%" role="img" aria-label="ارتفاع السطح على امتداد المقطع" direction="ltr">
        <path stroke="#81928b" fill="none" d="M16 8V106H344"/>
        {values.map((z, i) => z == null ? null : <g key={i}>
          {i > 0 && values[i-1] != null &&
            <line x1={x(i-1)} y1={y(values[i-1]!)} x2={x(i)} y2={y(z)} stroke="#159775" strokeWidth="2"/>}
          <circle cx={x(i)} cy={y(z)} r="2.6" fill="currentColor">
            <title>{(step * i).toFixed(1)} م · {z} م</title>
          </circle>
        </g>)}
        <text x="16" y="123" fontSize="12" fill="currentColor">0 m</text>
        <text x="344" y="123" fontSize="12" textAnchor="end" fill="currentColor">{(step * (values.length-1)).toFixed(1)} m</text>
      </svg>
      <p aria-live="polite">الارتفاع من {lo} إلى {hi} م. المقياس الرأسي متغيّر. الفجوات بلا تقدير.</p>
      <details>
        <summary>جدول المقطع</summary>
        <table style={{width: '100%', textAlign: 'center'}}>
          <thead><tr><th>المسافة (م)</th><th>الارتفاع (م)</th></tr></thead>
          <tbody>{values.map((z,i) => <tr key={i}><td>{(i * step).toFixed(1)}</td><td>{z ?? 'مفقود'}</td></tr>)}</tbody>
        </table>
      </details>
    </> : <p role="status">لا قيم على هذا المقطع. اختر موضعًا آخر.</p>}
    {!geo ? <p>الإسناد الجغرافي غير متاح. لا إسقاط لمواقع الأجهزة.</p> :
      locations.map(({device, distance, offset}) => <p key={device.device_id}>
        {device.name} · عند {distance.toFixed(1)} م من بداية المقطع وبُعد {offset.toFixed(1)} م عنه
      </p>)}
    <button type="button" aria-expanded={show3d} onClick={() => setShow3d(!show3d)}>السطح ثلاثي الأبعاد</button>
    {show3d && <div style={{background:'#132a20', padding:8}}>
      <Suspense fallback={<p>تحميل السطح…</p>}>
        <Surface surface={surface} datum={datum} devices={locations.map(p => p.device)} />
      </Suspense>
    </div>}
  </>;
}

function FieldSection({ fieldId, devices }: Props) {
  const [open, setOpen] = useState(false);
  const q = useFieldTerrain(open ? fieldId : undefined);
  const surface = q.data?.surface;
  const datum = q.data?.terrainSource?.vertical_datum;
  return <section dir="rtl">
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>مقطع تضاريس الحقل</button>
    {open && (q.isError ? <p role="status">تعذّرت قراءة التضاريس.</p>
      : q.isFetching || q.isPlaceholderData ? <p role="status">تحميل التضاريس…</p>
      : !surface || !validGrid(surface) || typeof datum !== 'string' || !datum.trim() || /^(unknown|unspecified|n\/a)$/i.test(datum.trim())
        ? <p role="status">شبكة الارتفاع أو وحدتها أو مرجعها غير متاح.</p>
        : <Transect surface={surface} datum={datum}
            devices={(devices ?? []).filter(d => d.field_id === fieldId && !d.installation_refused)} />)}
  </section>;
}

export function TerrainSection(props: Props) {
  const identity = useAuthSessionQueryIdentity();
  if (!props.fieldId || !props.tenantId || identity?.[0] !== props.tenantId) return null;
  return <FieldSection key={JSON.stringify([identity, props.fieldId])} {...props} />;
}
