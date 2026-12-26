import { projectDevice } from './terrainVisibility';
import SightProfile from './SightProfile';
import { useEffect, useMemo, useRef, useState } from 'react';
import { resolveTerrainDevices } from './terrainDevices';
import { terrainAnchor } from './terrainAnchor';
import type { Device, TerrainSurface } from '../../services/api';

// Local metric coordinates. Use one scale for horizontal and vertical distances.
export function terrainTriangles({ rows_m: rows, dx_m: dx, dy_m: dy }: TerrainSurface, anchor?: ReturnType<typeof terrainAnchor>) {
  if (!Array.isArray(rows) || rows.length < 2 || rows.length > 48 ||
      ![dx, dy].every(v => Number.isFinite(v) && v > 0)) return null;
  const w = rows[0]?.length;
  if (!w || w < 2 || w > 48 || rows.some(row => !Array.isArray(row) || row.length !== w)) return null;
  const values = rows.flat().filter((v): v is number => v !== null);
  if (!values.length || !values.every(Number.isFinite)) return null;
  const lo = Math.min(...values), hi = Math.max(...values);
  const sx = (w - 1) * dx, sy = (rows.length - 1) * dy;
  const upper = Math.max(hi, anchor?.z ?? hi);
  const span = Math.hypot(sx, sy, upper - lo);
  if (!Number.isFinite(span) || span <= 0) return null;
  const vertices: number[] = [];
  function point(x: number, y: number) {
    const z = rows[y][x]!;
    vertices.push((x * dx - sx / 2) / span, (sy / 2 - y * dy) / span,
      (z - lo - (upper - lo) / 2) / span, hi === lo ? 0.5 : (z - lo) / (hi - lo));
  }
  for (let y = 0; y + 1 < rows.length; y++) {
    for (let x = 0; x + 1 < w; x++) {
      if ([rows[y][x], rows[y][x+1], rows[y+1][x], rows[y+1][x+1]].includes(null)) continue;
      point(x,y); point(x,y+1); point(x+1,y);
      point(x+1,y); point(x,y+1); point(x+1,y+1);
    }
  }
  if (!vertices.length) return null;
  const count = vertices.length / 4;
  if (anchor) vertices.push((anchor.x * dx - sx / 2) / span, (sy / 2 - anchor.y * dy) / span,
    (anchor.z - lo - (upper - lo) / 2) / span, -1);
  return { vertices: new Float32Array(vertices), lo, hi, count };
}

const vertex = `#version 300 es
in vec4 position;
uniform vec2 angles;
uniform float pixelRatio;
uniform vec2 scale;
out float elevation;
out vec3 local;
void main(){
  vec2 p = mat2(cos(angles.x),sin(angles.x),-sin(angles.x),cos(angles.x))*position.xy;
  vec2 q = mat2(sin(angles.y),cos(angles.y),cos(angles.y),-sin(angles.y))*vec2(p.y,position.z);
  gl_Position = vec4(vec2(p.x,q.x)*scale, q.y, 1.);
  gl_PointSize = 12.0 * max(1.0, pixelRatio);
  elevation = position.w;
  local = position.xyz;
}`;
const fragment = `#version 300 es
precision highp float;
in float elevation;
in vec3 local;
out vec4 color;
void main(){
  if (elevation < 0.) {
    float r=distance(gl_PointCoord,vec2(.5));
    if(r>.5) discard;
    color=r>.34 ? vec4(1.) : vec4(.93,.18,.09,1.);
    return;
  }
  vec3 n=normalize(cross(dFdx(local),dFdy(local)));
  float light=0.56+0.44*abs(dot(n,normalize(vec3(-.6,.45,.9))));
  vec3 low=mix(vec3(.09,.42,.43),vec3(.53,.77,.48),smoothstep(0.,.6,elevation));
  color=vec4(mix(low,vec3(1.,.84,.52),smoothstep(.55,1.,elevation))*light,1.);
}`;

export default function TerrainSurfaceView({ surface, datum, devices, fieldId }: {
  surface: TerrainSurface; datum?: string; devices?: Device[]; fieldId?: string;
}) {
  const [picked, setPicked] = useState('');
  const options = resolveTerrainDevices(devices, fieldId);
  const selected = options.find(d => d.device_id === picked);
  const installation = selected?.installation;
  const lat = installation?.lat, lon = installation?.lon, height = installation?.height_m;
  const anchor = useMemo(() => terrainAnchor(surface,
    lat != null && lon != null && height != null ? {lat,lon,height_m:height} : null),
    [surface,lat,lon,height]);
  const ring = useRef<HTMLSpanElement>(null);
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
    const indicator = ring.current;
    if (indicator) indicator.hidden = true;
    const mesh = terrainTriangles(surface, anchor);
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
    const angles = gl.getUniformLocation(program, 'angles'), scale = gl.getUniformLocation(program, 'scale');
    const pixelRatio = gl.getUniformLocation(program, 'pixelRatio');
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
      const sx=1.94*Math.min(1,h/w), sy=1.94*Math.min(1,w/h);
      gl.uniform2f(scale,sx,sy);
      gl.uniform1f(pixelRatio,ratio);
      gl.drawArrays(gl.TRIANGLES, 0, mesh.count);
      const projected = anchor && projectDevice(mesh.vertices,mesh.count,az,el);
      if (indicator) {
        indicator.hidden = !projected;
        if (projected) {
          indicator.style.left = (50 + 50*sx*projected.px) + '%';
          indicator.style.top = (50 - 50*sy*projected.py) + '%';
        }
      }
      if (projected) gl.drawArrays(gl.POINTS, mesh.count, 1);
    };
    draw.current = (a,b) => { az = a*Math.PI/180; el = b*Math.PI/180; render(); };
    const observer = new ResizeObserver(render);
    observer.observe(target);
    setRange([mesh.lo, mesh.hi]);
    return () => { observer.disconnect(); draw.current = null; release(); };
  }, [surface, lost, anchor]);
  useEffect(() => { draw.current?.(yaw,pitch); }, [yaw,pitch,range]);
  return <section style={{ width:'100%', maxWidth:580, fontSize:12 }} aria-label="تضاريس الحقل ثلاثية الأبعاد">
    {devices && (options.length ? <div>
      <label>جهاز الحقل <select aria-label="جهاز الحقل" value={selected?.device_id ?? ''}
        style={{ maxWidth:'100%' }} onChange={e => setPicked(e.target.value)}>
        <option value="">اختر جهازًا</option>
        {options.map(d => <option key={d.device_id} value={d.device_id}>{d.name} · {d.device_id}</option>)}
      </select></label>
      {selected && <div role="status">
        {selected.online ? 'متصل' : 'غير متصل'} · آخر ظهور {selected.last_seen_at ?? 'غير متاح'}
        <div>{!installation ? 'لا يوجد موقع تركيب موثّق.'
          : !anchor ? 'تعذّرت مطابقة الموقع مع سطح مقاس.'
          : range ? `العلامة الحمراء عند ارتفاع ${installation.height_m} م فوق السطح التقريبي وقد تحجبها التضاريس.`
          : 'تعذّر عرض موقع الجهاز.'}</div>
      </div>}
    </div> : <div>لا توجد أجهزة متاحة لهذا الحقل.</div>)}
    <div style={{position:'relative',width:'100%'}}>
    <canvas ref={canvas} aria-label="شبكة ارتفاعات الحقل"
      style={{width:'100%',height:range ? 185 : 0,display:'block'}} />
    <span ref={ring} hidden aria-hidden="true" data-testid="device-anchor"
      style={{position:'absolute',transform:'translate(-50%,-50%)',width:17,height:17,
        border:'2px solid #fff',borderRadius:'50%',boxShadow:'0 0 0 2px #a1160d',pointerEvents:'none'}} />
    </div>
    {range ? <>
      {surface.vertical_unit !== 'm' && <div>وحدة ارتفاع المصدر غير مؤكدة. المعاينة تفترض المتر ولا تعرض مواقع الأجهزة.</div>}
      <div>الارتفاع من {range[0].toFixed(1)} إلى {range[1].toFixed(1)} م · المرجع {datum || 'غير محدّد'}</div>
      <div style={{display:'flex',flexWrap:'wrap',justifyContent:'center',gap:12}}>
        <label>الدوران <input dir="ltr" type="range" min="-180" max="180" value={yaw} onChange={e=>setYaw(+e.target.value)} /></label>
        <label>الميل <input dir="ltr" type="range" min="10" max="90" value={pitch} onChange={e=>setPitch(+e.target.value)} /></label>
      </div>
      <div>الفراغات بلا قياس. لا يشمل العرض المباني الحقيقية.</div>
      {surface.vertical_unit === 'm' && <SightProfile surface={surface} />}
      {selected && <div>تجربة المقطع مستقلة عن موقع الجهاز المختار.</div>}
    </> : <span>تعذّر رسم السطح. تبقى إحصاءات الحقل متاحة عند توفّرها.</span>}
  </section>;
}
