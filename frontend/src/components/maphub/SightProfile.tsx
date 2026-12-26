import { useState } from 'react';
import type { TerrainSurface } from '../../services/api';
import { terrainSight } from './terrainSight';

export default function SightProfile({ surface }: { surface: TerrainSurface }) {
  const { rows_m: rows, dx_m: step } = surface;
  const [index, setIndex] = useState(() => {
    const centre = Math.floor(rows.length / 2);
    return rows.map((row,i) => terrainSight(row,step,6,2) ? i : -1)
      .filter(i => i >= 0).sort((a,b) => Math.abs(a-centre)-Math.abs(b-centre))[0] ?? centre;
  });
  const [eye,setEye] = useState(6);
  const [target,setTarget] = useState(2);
  const [wall,setWall] = useState(0);
  const row = Math.min(index,rows.length-1);
  const result = terrainSight(rows[row],step,eye,target,wall);
  const min = result ? Math.min(...result.samples) : 0;
  const max = result ? Math.max(...result.samples,result.left,result.right,result.top) : 1;
  const y = (height: number) => 105-95*(height-min)/(max-min || 1);
  return <details style={{marginTop:8,textAlign:'start',color:'#e4f3ea'}}>
    <summary style={{cursor:'pointer',fontSize:14}}>تجربة خط الرؤية على التضاريس</summary>
    <p>من أول عيّنة إلى آخر عيّنة على صفّ من الغرب إلى الشرق. الارتفاعات فوق الأرض بالمتر، والحاجز افتراضي في المنتصف.</p>
    <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit,minmax(125px,1fr))',gap:6}}>
      {([
        ['الصف من الشمال',row+1,1,rows.length,(v:number)=>setIndex(v-1)],
        ['ارتفاع الراصد',eye,1,50,setEye],
        ['ارتفاع الهدف',target,1,30,setTarget],
        ['ارتفاع الحاجز',wall,0,30,setWall],
      ] as const).map(([label,value,low,high,set]) =>
        <label key={label}>{label} · {value}
          <input style={{width:'100%'}} aria-label={label} type="range" dir="ltr" min={low} max={high}
            value={value} onChange={event=>set(event.target.valueAsNumber)} />
        </label>)}
    </div>
    {result && <svg viewBox="0 0 360 116" width="100%" role="img" aria-label="مقطع ارتفاعات الأرض وشعاع الرؤية">
      <polygon fill="#386e56" points={'10,110 '+result.samples.map((v,i)=>[10+340*i/(result.samples.length-1),y(v)].join(',')).join(' ')+' 350,110'} />
      <path d={`M10 ${y(result.samples[0])} V${y(result.left)} M350 ${y(result.samples[result.samples.length-1])} V${y(result.right)}`} stroke="#bce9ff" strokeWidth="3" />
      {wall>0 && <line x1="180" x2="180" y1={y(result.midGround)} y2={y(result.top)} stroke="#f4bf72" strokeWidth="5" />}
      <line x1="10" x2="350" y1={y(result.left)} y2={y(result.right)} stroke={result.state==='clear'?'#9dfbea':'#ff997f'} strokeWidth="2" />
    </svg>}
    <output aria-live="polite" data-testid="terrain-sight">
      {result ? <>{result.state==='clear'?'مفتوح في النموذج':result.state==='touch'?'تماسّ في النموذج':'محجوب في النموذج'} · طول المقطع {result.distance.toFixed(1)} م · أدنى فرق رأسي <bdi dir="ltr">{result.gap.toFixed(2)}</bdi> م</>
        : 'غير محسوم لوجود فجوة أو نقص في القياسات.'}
    </output>
    <p>المحور الرأسي مكبّر للتوضيح. وقد تكون كلّ عيّنة متوسّط مساحة، فلا تظهر قمّة ضيّقة بينها. لا يشمل النموذج المباني الحقيقية أو الأشجار أو انحناء الأرض. لا تعتمد عليه لتوجيه طائرة أو إثبات رؤية جهاز.</p>
  </details>;
}
