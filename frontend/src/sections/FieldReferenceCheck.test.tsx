import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { FieldReferenceCheck } from './FieldReferenceCheck';
import type { ConnectorBinding, Definition, Measurements } from '../services/api/fieldMeasurements';

afterEach(() => { cleanup(); vi.useRealTimers(); });
function props() {
  const now = new Date('2026-06-01T12:00:00');
  vi.useFakeTimers().setSystemTime(now);
  const observed = now.toISOString();
  const profile = {kind:'signed', device_id:'d', certificate:'C', max_minutes:1,
    valid_from:'2026-01-01T00:00:00Z', valid_until:'2027-01-01T00:00:00Z',
    calibration: {standard_low:0, standard_high:100, tolerance:0.5}};
  const binding = {id:'b',status:'approved',key_ready:true,sampled_at:observed,profile} as ConnectorBinding;
  const data = {field_id:'f', season_id:'s', tenant_id:'t', actor_id:'a',
    facts:{C2:{binding_id:'b',bound_device_id:'d',bound_certificate:'C', mode:'auto',
      status:'available', source:'auto', source_ref:'probe:1', observed_at:observed,
      values:{value:60}}}} as unknown as Measurements;
  return {data, binding, def:{code:'C2',unit:'%'} as Definition};
}
function fill(label: RegExp,value:string) {
  fireEvent.change(screen.getByLabelText(label),{target:{value}});
}
function check() {
  fireEvent.click(screen.getByText(/مقارنة ميدانية/));
  fill(/مرجع الأداة/,'مرجع 1'); fill(/القيمة المرجعية/,'٦٠٫٥');
  fill(/وقت المقارنة/,'2026-06-01T12:00');
}
it('exports only a matched reference in the time window and withdraws it at expiry',()=>{
  render(<FieldReferenceCheck {...props()}/>); check();
  expect(screen.getByText('ضمن السماحية')).toBeDefined();
  const link = screen.getByText(/تنزيل نتيجة/).getAttribute('href')!;
  expect(JSON.parse(decodeURIComponent(link.split(',')[1]))).toMatchObject({
    absolute_error:0.5, sample_ref:'probe:1',within_tolerance:true,authority:'none',certificate:'C'});
  fill(/القيمة المرجعية/,'٦١');
  expect(screen.getByText(/خارج السماحية/)).toBeDefined();
  fill(/وقت المقارنة/,'2026-06-01T11:58');
  expect(screen.queryByText(/تنزيل نتيجة/)).toBeNull();
  fill(/وقت المقارنة/,'2026-06-01T12:00');
  act(()=>{ vi.advanceTimersByTime(61000); });
  expect(screen.queryByText(/تنزيل نتيجة/)).toBeNull();
});
it('clears the comparison for a new sample, or when the active source becomes manual',()=>{
  const p = props();
  const ui = render(<FieldReferenceCheck {...p}/>); check();
  p.data.facts.C2.source_ref='probe:2';
  ui.rerender(<FieldReferenceCheck {...p}/>);
  expect(screen.queryByText(/تنزيل نتيجة/)).toBeNull();
  p.data.facts.C2.source='manual';
  ui.rerender(<FieldReferenceCheck {...p}/>);
  expect(screen.queryByText(/مقارنة ميدانية/)).toBeNull();
});
it('does not offer comparison for a detached device or an unavailable verification key',()=>{
  const p=props();
  p.data.facts.C2.bound_device_id='other';
  const ui=render(<FieldReferenceCheck {...p}/>);
  expect(screen.queryByText(/مقارنة ميدانية/)).toBeNull();
  p.data.facts.C2.bound_device_id='d';
  p.binding.key_ready=false;
  ui.rerender(<FieldReferenceCheck {...p}/>);
  expect(screen.queryByText(/مقارنة ميدانية/)).toBeNull();
});
