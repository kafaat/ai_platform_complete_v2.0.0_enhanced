import SightProfile from './SightProfile';
import { projectDevice, terrainAnchor } from './terrainDevice';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { Device, TerrainSurface } from '../../services/api';

// Local metric coordinates. Use one scale for horizontal and vertical distances.
export function terrainTriangles(
  { rows_m: rows, dx_m: dx, dy_m: dy }: TerrainSurface, device?: { x: number; y: number; z: number } | null,
) {
  if (!Array.isArray(rows) || rows.length < 2 || rows.length > 48 ||
      ![dx, dy].every(v => Number.isFinite(v) && v > 0)) return null;
  const w = rows[0]?.length;
  if (!w || w < 2 || w > 48 || rows.some(row => !Array.isArray(row) || row.length !== w)) return null;
  const values = rows.flat().filter((v): v is number => v !== null);
  if (!values.length || !values.every(Number.isFinite)) return null;
  const lo = Math.min(...values), hi = Math.max(...values);
  const sx = (w - 1) * dx, sy = (rows.length - 1) * dy;
  // A device above the highest ground still has to fit in the picture.
  const top = Math.max(hi, device?.z ?? hi);
  const span = Math.hypot(sx, sy, top - lo);
  if (!Number.isFinite(span) || span <= 0) return null;
  const vertices: number[] = [];
  const place = (x: number, y: number, z: number) =>
    [(x * dx - sx / 2) / span, (sy / 2 - y * dy) / span, (z - lo - (top - lo) / 2) / span];
  function point(x: number, y: number) {
    const z = rows[y][x]!;
    vertices.push(...place(x, y, z), hi === lo ? 0.5 : (z - lo) / (hi - lo));
  }
  for (let y = 0; y + 1 < rows.length; y++) {
    for (let x = 0; x + 1 < w; x++) {
      if ([rows[y][x], rows[y][x+1], rows[y+1][x], rows[y+1][x+1]].includes(null)) continue;
      point(x,y); point(x,y+1); point(x+1,y);
      point(x+1,y); point(x,y+1); point(x+1,y+1);
    }
  }
  if (!vertices.length) return null;
  return { vertices: new Float32Array(vertices), lo, hi, device: device ? place(device.x, device.y, device.z) : null };
}

const vertex = `#version 300 es
in vec4 position;
uniform vec2 angles;
uniform vec2 scale;
out float elevation;
out vec3 local;
void main(){
  vec2 p = mat2(cos(angles.x),sin(angles.x),-sin(angles.x),cos(angles.x))*position.xy;
  vec2 q = mat2(sin(angles.y),cos(angles.y),cos(angles.y),-sin(angles.y))*vec2(p.y,position.z);
  gl_Position = vec4(vec2(p.x,q.x)*scale, q.y, 1.);
  elevation = position.w;
  local = position.xyz;
}`;
const fragment = `#version 300 es
precision highp float;
in float elevation;
in vec3 local;
out vec4 color;
void main(){
  vec3 n=normalize(cross(dFdx(local),dFdy(local)));
  float light=0.56+0.44*abs(dot(n,normalize(vec3(-.6,.45,.9))));
  vec3 low=mix(vec3(.09,.42,.43),vec3(.53,.77,.48),smoothstep(0.,.6,elevation));
  color=vec4(mix(low,vec3(1.,.84,.52),smoothstep(.55,1.,elevation))*light,1.);
}`;

// The surface fits the smaller side of the canvas. Shared by the shader and the device mark.
const fit = (w: number, h: number) => [1.94 * Math.min(1, h / w), 1.94 * Math.min(1, w / h)];

export default function TerrainSurfaceView({ surface, datum, devices = [] }: {
  surface: TerrainSurface; datum?: string; devices?: Device[];
}) {
  const [picked, setPicked] = useState('');
  const [scale, setScale] = useState<number[] | null>(null);
  const device = devices.find((d) => d.device_id === picked);
  const { lat, lon, height_m } = device?.installation ?? {};
  const anchor = useMemo(() => terrainAnchor(surface,
    lat != null && lon != null && height_m != null ? { lat, lon, height_m } : null), [surface, lat, lon, height_m]);
  const mesh = useMemo(() => terrainTriangles(surface, anchor), [surface, anchor]);
  const canvas = useRef<HTMLCanvasElement>(null);
  const draw = useRef<((yaw: number, pitch: number) => void) | null>(null);
  const [yaw, setYaw] = useState(-28);
  const [pitch, setPitch] = useState(42);
  const [range, setRange] = useState<number[] | null>(null);
  const [lost, setLost] = useState(false);
  useEffect(() => {
    const element = canvas.current;
    if (!element) return;
    const pause = (event: Event) => { event.preventDefault(); setLost(true); };
    const resume = () => setLost(false);
    element.addEventListener('webglcontextlost', pause);
    element.addEventListener('webglcontextrestored', resume);
    return () => {
      element.removeEventListener('webglcontextlost', pause);
      element.removeEventListener('webglcontextrestored', resume);
    };
  }, []);
  useEffect(() => {
    const target = canvas.current;
    setRange(null);
    if (!target || !mesh || lost) return;
    const gl = target.getContext('webgl2', { antialias: true, depth: true });
    if (!gl) return;
    const program = gl.createProgram(), buffer = gl.createBuffer();
    const shaders: WebGLShader[] = [];
    function release() {
      shaders.forEach(s => gl?.deleteShader(s));
      gl?.deleteBuffer(buffer);
      gl?.deleteProgram(program);
    }
    if (!program || !buffer) { release(); return; }
    for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]] as const) {
      const shader = gl.createShader(type);
      if (!shader) { release(); return; }
      shaders.push(shader);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) { release(); return; }
      gl.attachShader(program, shader);
    }
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) { release(); return; }
    gl.useProgram(program);
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, mesh.vertices, gl.STATIC_DRAW);
    const pos = gl.getAttribLocation(program, 'position');
    gl.enableVertexAttribArray(pos);
    gl.vertexAttribPointer(pos, 4, gl.FLOAT, false, 0, 0);
    gl.enable(gl.DEPTH_TEST);
    const angles = gl.getUniformLocation(program, 'angles'), zoom = gl.getUniformLocation(program, 'scale');
    let az = 0, el = 0;
    const render = () => {
      if (gl.isContextLost()) return;
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      const w = Math.round(target.clientWidth * ratio), h = Math.round(target.clientHeight * ratio);
      if (!w || !h) return;
      if (target.width !== w || target.height !== h) { target.width = w; target.height = h; }
      gl.viewport(0,0,w,h);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      gl.uniform2f(angles, az, el);
      const [across, up] = fit(w, h);
      gl.uniform2f(zoom, across, up);
      setScale((was) => was?.[0] === across && was[1] === up ? was : [across, up]);
      gl.drawArrays(gl.TRIANGLES, 0, mesh.vertices.length / 4);
    };
    draw.current = (a,b) => { az = a*Math.PI/180; el = b*Math.PI/180; render(); };
    const observer = new ResizeObserver(render);
    observer.observe(target);
    setRange([mesh.lo, mesh.hi]);
    return () => { observer.disconnect(); draw.current = null; release(); };
  }, [mesh, lost]);
  useEffect(() => { draw.current?.(yaw,pitch); }, [yaw,pitch,range]);
  const [down, across] = surface.block ?? [1, 1], [south, east] = surface.left_out ?? [0, 0];
  const averaged = down * across > 1;
  const mark = useMemo(() => mesh?.device ? projectDevice(mesh.vertices, mesh.device, yaw, pitch) : null, [mesh, yaw, pitch]);
  const seen = range && scale && mark && !mark.hidden;
  return <section style={{ width:'100%', maxWidth:580, fontSize:12, color:'#cdddd2' }} aria-label="تضاريس الحقل ثلاثية الأبعاد">
    <div style={{position:'relative'}}>
      <canvas ref={canvas} role="img" aria-label="شبكة ارتفاعات الحقل"
        style={{width:'100%',height:range ? 260 : 0,display:'block'}} />
      {seen && <span role="img" aria-label={`موضع ${device?.name}`} style={{position:'absolute',
        left:`${50 + 50 * scale[0] * mark.px}%`,top:`${50 - 50 * scale[1] * mark.py}%`,
        transform:'translate(-50%,-50%)',width:14,height:14,boxSizing:'border-box',borderRadius:'50%',
        background:'#ed2e17',border:'2px solid #fff',boxShadow:'0 0 0 2px #0d1611',pointerEvents:'none'}} />}
    </div>
    {range ? <>
      <div>{averaged ? 'متوسّطات الارتفاع' : 'الارتفاع'} من {range[0].toFixed(1)} إلى {range[1].toFixed(1)} م · المرجع {datum || 'غير محدّد'}</div>
      {averaged && <div>كلّ نقطة متوسّط {down}×{across} من خلايا النموذج، فقد تكون أعلى أرض الحقل وأخفضها خارج هذا المدى.</div>}
      {(south > 0 || east > 0) && <div>خارج الرسم على الحافّة: {south} من صفوف الجنوب و{east} من أعمدة الشرق.</div>}
      <div style={{display:'flex',flexWrap:'wrap',justifyContent:'center',gap:12}}>
        <label>الدوران <input dir="ltr" type="range" min="-180" max="180" value={yaw} onChange={e=>setYaw(+e.target.value)} /></label>
        <label>الميل <input dir="ltr" type="range" min="10" max="90" value={pitch} onChange={e=>setPitch(+e.target.value)} /></label>
      </div>
      <div>الشمال إلى الأعلى حين يكون الدوران 0، والفراغات بلا قياس. لا يشمل العرض المباني الحقيقية.</div>
      {devices.length > 0 && <div>
        <label>جهاز على السطح <select value={device?.device_id ?? ''} onChange={(e) => setPicked(e.target.value)} style={{maxWidth:'100%',color:'#14201a',background:'#e2e8f0'}}>
          <option value="">اختر جهازاً</option>
          {devices.map((d) => <option key={d.device_id} value={d.device_id}>{d.name} · {d.device_id}</option>)}
        </select></label>
        {device && <div role="status">{device.online ? 'متصل' : 'غير متصل'} · {
          device.installation_refused ? 'سجلّ موقعه لا يطابق هذا الحقل أو حدوده، فلا يُرسَم.'
            : !device.installation ? 'لا موقع تركيب مسجَّلاً له.'
            : surface.vertical_unit !== 'm' ? 'موقعه مسجَّل، ولا يُرسَم على نموذجٍ لا يعلن وحدة ارتفاعه.'
            : !mark ? 'موقعه مسجَّل، لكنّه في فجوة بلا قياس أو على حافّة خارج الشبكة المرسومة.'
            : mark.hidden ? 'تحجبه التضاريس من هذه الزاوية.'
            : `العلامة الحمراء عند ارتفاع ${device.installation.height_m} م فوق الأرض.`}</div>}
      </div>}
      {surface.vertical_unit === 'm' ? <SightProfile surface={surface} />
        : <div>لا يعلن النموذج وحدة ارتفاعه، فالأرقام مفترَضة بالمتر وتجربة خط الرؤية متوقّفة.</div>}
    </> : <span>تعذّر رسم السطح. تبقى إحصاءات الحقل متاحة عند توفّرها.</span>}
  </section>;
}
