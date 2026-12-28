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
  return w >= 2 && w <= 48 && [s.dx_m, s.dy_m].every(x => Number.isFinite(x) && x > 0 && Number.isFinite(x * 96)) &&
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

type GridPoint = { x: number; y: number };

// Same NW/SE triangles as terrainAnchor. A square with any absent corner is
// missing from the mesh. On an edge either of the adjacent squares can supply it.
function elevation(rows: TerrainSurface['rows_m'], {x,y}: GridPoint) {
  for (const j of [Math.floor(y), Math.ceil(y)-1]) {
    for (const i of [Math.floor(x), Math.ceil(x)-1]) {
      const nw = rows[j]?.[i], ne = rows[j]?.[i+1], sw = rows[j+1]?.[i], se = rows[j+1]?.[i+1];
      if (nw == null || ne == null || sw == null || se == null) continue;
      const u = x-i, v = y-j;
      const z = u+v <= 1 ? nw+(ne-nw)*u+(sw-nw)*v : se+(sw-se)*(1-u)+(ne-se)*(1-v);
      return Number.isFinite(z) ? Number(z.toFixed(6)) : null;
    }
  }
  return null;
}

// Cut at every row, column and NE–SW triangle edge. Probe interval interiors
// too: two valid endpoints can border a hole and must not be joined across it.
function traverse(surface: TerrainSurface, a: GridPoint, b: GridPoint) {
  const x = b.x-a.x, y = b.y-a.y;
  const cuts = new Set([0,1]);
  for (const n of [Math.abs(x), Math.abs(y), Math.abs(x+y)]) {
    for (let i=1; i<n; i++) cuts.add(i/n);
  }
  const snap = (v:number) => Math.abs(v-Math.round(v)) < 1e-9 ? Math.round(v) : v;
  const at = (t:number) => elevation(surface.rows_m, {x:snap(a.x+x*t), y:snap(a.y+y*t)});
  const points: {t:number; z:number|null}[] = [];
  let previous = 0;
  for (const t of [...cuts].sort((u,v)=>u-v)) {
    const mid = (previous+t)/2;
    if (t && at(mid) === null) points.push({t:mid,z:null});
    points.push({t,z:at(t)});
    previous = t;
  }
  return points;
}

function Transect({ surface, datum, devices }: {surface: TerrainSurface; datum: string; devices: Device[]}) {
  const [direction, setDirection] = useState('east');
  const [index, setIndex] = useState<number>();
  const [show3d, setShow3d] = useState(false);
  const { rows_m: rows, dx_m: dx, dy_m: dy } = surface;
  const lastX = rows[0].length-1, lastY = rows.length-1;
  const [ends, setEnds] = useState([0,0,lastX,lastY]);
  const limits = [lastX,lastY,lastX,lastY];
  const coords = ends.map((v,i)=>Math.min(v,limits[i]));
  const south = direction === 'south', custom = direction === 'custom';
  const count = south ? rows[0].length : rows.length;
  const line = Math.min(index ?? Math.floor(count / 2), count - 1);
  const a = custom ? {x:coords[0],y:coords[1]} : {x:south?line:0, y:south?0:line};
  const b = custom ? {x:coords[2],y:coords[3]} : {x:south?line:lastX, y:south?lastY:line};
  const vx = (b.x-a.x)*dx, vy = (b.y-a.y)*dy;
  const length = Math.hypot(vx,vy);
  const axis = south ? rows.map(row => row[line]) : rows[line];
  const samples = custom ? (length ? traverse(surface,a,b) : []) : axis.map((z,i)=>({t:i/(axis.length-1),z}));
  const values = samples.map(p=>p.z);
  const valid = values.filter((z): z is number => z !== null);
  const lo = Math.min(...valid), hi = Math.max(...valid);
  const step = south ? dy : dx;
  const x = (i: number) => 16 + 328 * samples[i].t;
  const y = (z: number) => hi === lo ? 56 : 98 - 84 * ((z - lo) / (hi - lo));
  const geo = georeferenced(surface);
  const locations = geo && length ? devices.flatMap(device => {
    const p = terrainAnchor(surface, device.installation);
    if (!p) return [];
    const px = (p.x-a.x)*dx, py = (p.y-a.y)*dy;
    const distance = Math.max(0, Math.min(length, px*(vx/length)+py*(vy/length)));
    return [{ device, distance, offset: Math.hypot(px-vx*(distance/length),py-vy*(distance/length)) }];
  }) : [];

  return <>
    <p>نموذج الارتفاع · {datum} · {custom ? 'استيفاء خطي على مثلثات السطح' : `تباعد النقاط ${step.toFixed(1)} م`}. المقطع من شبكة السطح ولا يقيس عمق التربة.</p>
    <label>اتجاه المقطع{' '}
      <select value={direction} onChange={event => {
        setDirection(event.target.value);
        setIndex(undefined);
      }}>
        <option value="east">من الغرب إلى الشرق</option>
        <option value="south">من الشمال إلى الجنوب</option>
        <option value="custom">بين نقطتين من الشبكة</option>
      </select>
    </label>
    {custom ? <fieldset>
      <legend>الأعمدة من الغرب والصفوف من الشمال</legend>
      {['عمود البداية','صف البداية','عمود النهاية','صف النهاية'].map((name,i)=>
        <label key={name} style={{display:'block'}}>{name} · {coords[i]+1} من {limits[i]+1}
          <input type="range" dir="ltr" aria-label={name} style={{width:'100%'}} min={1} max={limits[i]+1}
            value={coords[i]+1} onChange={event=>setEnds(coords.map((v,j)=>j===i ? event.target.valueAsNumber-1 : v))}/>
        </label>)}
    </fieldset> : <label style={{ display: 'block' }}>{south ? 'العمود من الغرب' : 'الصف من الشمال'} · {line + 1} من {count}
      <input type="range" dir="ltr" style={{ width: '100%' }} min={1} max={count} value={line + 1}
        onChange={event => setIndex(event.target.valueAsNumber - 1)} />
    </label>}
    {!length ? <p role="status">اختر نقطتين مختلفتين للمقطع.</p> : valid.length ? <>
      <svg viewBox="0 0 360 128" width="100%" role="img" aria-label="ارتفاع السطح على امتداد المقطع" direction="ltr">
        <path stroke="#81928b" fill="none" d="M16 8V106H344"/>
        {values.map((z, i) => z == null ? null : <g key={i}>
          {i > 0 && values[i-1] != null &&
            <line x1={x(i-1)} y1={y(values[i-1]!)} x2={x(i)} y2={y(z)} stroke="#159775" strokeWidth="2"/>}
          <circle cx={x(i)} cy={y(z)} r="2.6" fill="currentColor">
            <title>{(samples[i].t * length).toFixed(1)} م · {z} م</title>
          </circle>
        </g>)}
        <text x="16" y="123" fontSize="12" fill="currentColor">0 m</text>
        <text x="344" y="123" fontSize="12" textAnchor="end" fill="currentColor">{length.toFixed(1)} m</text>
      </svg>
      <p aria-live="polite">الارتفاع من {lo} إلى {hi} م. المقياس الرأسي متغيّر. الفجوات بلا تقدير.</p>
      <details>
        <summary>جدول المقطع</summary>
        <table style={{width: '100%', textAlign: 'center'}}>
          <thead><tr><th>المسافة (م)</th><th>الارتفاع (م)</th></tr></thead>
          <tbody>{values.map((z,i) => <tr key={i}><td>{(samples[i].t * length).toFixed(1)}</td><td>{z ?? 'مفقود'}</td></tr>)}</tbody>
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
