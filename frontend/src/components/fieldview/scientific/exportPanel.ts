// Build a standalone document using only text nodes and the geometry used by this panel.
const ns = 'http://www.w3.org/2000/svg';
const allowed = new Set('svg g line circle rect ellipse polygon polyline path text title'.split(' '));
const geometry = new Set(('viewBox x y x1 y1 x2 y2 cx cy rx ry r d points transform stroke fill stroke-width '+
  'stroke-dasharray stroke-linecap text-anchor font-size width height opacity direction').split(' '));
function copyShape(el: Element): SVGElement | null {
  if (el.namespaceURI !== ns || !allowed.has(el.localName)) return null;
  const copy = document.createElementNS(ns,el.localName);
  for (const attr of Array.from(el.attributes)) {
    if (!geometry.has(attr.name)) continue;
    if (['stroke','fill'].includes(attr.name) && !/^(#[\da-f]{3,8}|none|white|currentColor)$/i.test(attr.value)) continue;
    copy.setAttribute(attr.name,attr.value);
  }
  if (['text','title'].includes(el.localName)) copy.textContent = el.textContent;
  else for (const node of Array.from(el.children)) {
    const child = copyShape(node);
    if (child) copy.append(child);
  }
  return copy;
}

export function panelSVG(panel: HTMLElement) {
  const root = document.createElementNS(ns,'svg');
  const bg = document.createElementNS(ns,'rect');
  bg.setAttribute('width','100%'); bg.setAttribute('height','100%'); bg.setAttribute('fill','#ffffff');
  root.setAttribute('lang','ar');
  root.setAttribute('role','img');
  const title=document.createElementNS(ns,'title');
  title.textContent=panel.querySelector('h3')?.textContent || 'مقطع القمح والتربة';
  root.append(title,bg);
  let y=20;
  const line = (s:string,heading=false) => {
    for(const chunk of s.trim().match(/.{1,38}(?:\s|$)|.{1,38}/gu) ?? []) {
      const t = document.createElementNS(ns,'text');
      t.setAttribute('x','770'); t.setAttribute('y',String(y+=34)); t.setAttribute('direction','rtl');
      t.setAttribute('font-size',heading?'23':'18'); t.setAttribute('fill','#153e33');
      if(heading)t.setAttribute('font-weight','bold');
      t.textContent=chunk; root.append(t);
    }
  };
  for (const el of Array.from(panel.querySelectorAll('h3,h4,p,small,caption,tr,svg,[aria-current="step"],label'))) {
    if (el.closest('button')) continue;
    if (el.localName === 'svg') {
      const shape = copyShape(el);
      if(!shape) continue;
      const wheat = el.getAttribute('viewBox')==='0 0 64 92';
      if(wheat && !el.parentElement?.hasAttribute('aria-current'))continue;
      shape.setAttribute('x','80'); shape.setAttribute('y',String(y+12));
      shape.setAttribute('width','640'); shape.setAttribute('height',wheat?'110':'360');
      root.append(shape); y+=wheat?130:380;
    } else if (el.localName === 'tr') {
      line(Array.from(el.children,c=>c.textContent).join('  ·  '));
    } else if(el.localName === 'label') {
      const select = el.querySelector('select');
      line(select ? select.selectedOptions[0]?.textContent ?? '' : el.textContent ?? '');
    } else line(el.textContent ?? '',/^h/.test(el.localName));
  }
  line('تاريخ إنشاء التقرير UTC · '+new Date().toISOString());
  root.setAttribute('width','800');root.setAttribute('height',String(y+28));
  root.setAttribute('viewBox','0 0 800 '+(y+28));
  root.setAttribute('font-family','Arial, sans-serif');
  // A control character in a name is not XML: the file would not open.
  const svg=new XMLSerializer().serializeToString(root).replace(/[^\P{Cc}\t\n\r]/gu,'');
  return {svg,height:y+28};
}

function save(url:string,name:string) {
  const a=document.createElement('a');
  a.href=url; a.download=name; a.click();
  setTimeout(()=>URL.revokeObjectURL(url),60_000);
}
export async function exportPanel(panel: HTMLElement,day:string,format:'SVG'|'PNG'|'طباعة / PDF') {
  if(format==='طباعة / PDF') {
    const frame=document.createElement('iframe');
    frame.style.cssText='position:fixed;left:-200vw;width:800px;height:1000px';
    frame.title='معاينة تقرير القمح للطباعة';
    document.body.append(frame);
    try {
      const doc=frame.contentDocument!;
      doc.documentElement.lang='ar';doc.documentElement.dir='rtl';
      const copy=panel.cloneNode(true) as HTMLElement;
      copy.querySelectorAll('details').forEach(el=>{el.open=true;});
      copy.querySelectorAll('button,canvas,script,iframe,input').forEach(el=>el.remove());
      copy.querySelectorAll('select').forEach((el,i)=>el.replaceWith(panel.querySelectorAll('select')[i].selectedOptions[0]?.textContent??''));
      doc.title='قمح · '+day;
      const style=doc.createElement('style');
      style.textContent='@page{size:A4;margin:14mm}body{font:12pt/1.6 sans-serif;overflow-wrap:anywhere;color:#173f38}h3,h4,caption{break-after:avoid}svg,tr,fieldset{break-inside:avoid}svg{max-width:100%}table{width:100%;border-collapse:collapse}th,td{padding:3px;border:1px solid #bbb}';
      doc.head.append(style);
      const stamp=doc.createElement('small');
      stamp.textContent='تاريخ إنشاء التقرير UTC · '+new Date().toISOString();
      doc.body.append(copy,stamp);
      await doc.fonts.ready;
      if(panel.isConnected) frame.contentWindow!.print();
    } finally {setTimeout(()=>frame.remove(),1000);}
    return;
  }
  const {svg,height}=panelSVG(panel);
  const url=URL.createObjectURL(new Blob([svg],{type:'image/svg+xml;charset=utf-8'}));
  const name='wheat-'+day;
  if(format==='SVG') return save(url,name+'.svg');
  try {
    if(height>14000)throw new Error('size');
    const image=new Image();image.src=url;await image.decode();
    const canvas=document.createElement('canvas');
    canvas.width=800; canvas.height=height;
    canvas.getContext('2d')!.drawImage(image,0,0);
    const png=await new Promise<Blob|null>(resolve=>canvas.toBlob(resolve,'image/png'));
    if(!png)throw new Error('encoding');
    if(panel.isConnected)save(URL.createObjectURL(png),name+'.png');
  } finally {URL.revokeObjectURL(url);}
}
