import {describe,it,expect} from 'vitest';
import {replayDay,wheatSeason} from './ScientificPanel';
import type {SeasonSummary} from '../../../services/api';
import {panelSVG} from './exportPanel';

const season={field_id:'field',season_id:'season',sowing_date:'2026-09-10',crops:['قمح'],status:'active'} as SeasonSummary;
const choose=(...seasons:SeasonSummary[])=>wheatSeason({fieldId:'field',seasons},'2026-11-30');
describe('scientific field gate',()=>{
  it('accepts one active wheat crop and excludes others',()=>{
    expect(choose(season)?.season_id).toBe('season');
    expect(choose(season,season)).toBeNull();
    expect(choose()).toBeNull();
  });
  it.each([{sowing_date:'2026-02-29'},{field_id:'other'},{season_id:' '},{sowing_date:'2026-12-01'},
    {season_end:'2026-11-29'},{status:'planned'},{crops:['maize']},{crops:['wheat','maize']}])('rejects %o',change=>{
    expect(choose({...season,...change})).toBeNull();
  });
  it('exports a name that holds a control character as a readable file',()=>{
    const root=document.createElement('div');
    root.innerHTML='<h3></h3>';
    root.firstElementChild!.textContent='قمح\u0001 الشمال\u000b';
    const xml=panelSVG(root).svg;
    expect(xml).toContain('قمح الشمال');
    expect(xml).not.toMatch(/[^\P{Cc}\t\n\r]/u);
  });
  it('exports labels, true zero and marks without fetching or executing external content',()=>{
    const root=document.createElement('div');
    const p=document.createElement('p');
    p.textContent='قمح <script> 0 ملم';
    root.append(p);
    const ns='http://www.w3.org/2000/svg';
    const svg=document.createElementNS(ns,'svg');
    const rect=document.createElementNS(ns,'rect');
    rect.setAttribute('fill','url(https://example.invalid)');
    rect.setAttribute('onclick','anything()');
    svg.append(rect,document.createElementNS(ns,'image'));
    root.append(svg);
    const xml=panelSVG(root).svg;
    expect(xml).toContain('قمح &lt;script&gt; 0 ملم');
    expect(xml).not.toMatch(/<image|onclick|example.invalid|<script/);
    expect(new DOMParser().parseFromString(xml,'image/svg+xml').querySelector('parsererror')).toBeNull();
  });
});

describe('UTC event replay',()=>{
  const now=Date.parse('2026-03-04T10:00:00Z');
  it('keeps owner days and converts offsets before filtering',()=>{
    expect(replayDay('2026-03-04',now)).toBe('2026-03-04');
    expect(replayDay('2026-03-04T01:00:00+03:00',now)).toBe('2026-03-03');
  });
  it.each(['2026-03-04T10:00:01Z','2026-03-04T02:00:00','2026-02-29','2026-03-03T24:00Z','2026-03-05'])(
    'rejects future, ambiguous or invalid event %s',value=>expect(replayDay(value,now)).toBeNull());
});
