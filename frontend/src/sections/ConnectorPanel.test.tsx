import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import { ConnectorPanel } from './ConnectorPanel';
import { ScientificResults } from './ScientificResults';
import type { ScientificAssessment } from '../services/api/fieldRecommendation';
import type { ConnectorBinding, Definition, Measurements } from '../services/api/fieldMeasurements';

afterEach(cleanup);
const profile = {device_id:'dev1',certificate:'Cal',valid_from:'2020-01-01T00:00:00Z',
  valid_until:'2099-01-01T00:00:00Z',max_minutes:60};
const binding:ConnectorBinding={id:'binding',profile:{...profile,kind:'soil'},status:'pending',submitted_by:'2',review_note:null};
function mount(kind:'station'|'soil'|'signed', b?:ConnectorBinding,actor='1') {
  const save=vi.fn();
  const data={can_configure:true,can_review:true,actor_id:actor, reviewable_codes:['S1'],
    bindings:{S1:b}, connector_options:{S1:{kind,types:['other'],max_minutes:60}},
    devices:[{device_id:'dev1',name:'Sensor',type:'other'},{device_id:'dev2',name:'Camera',type:'camera'}]} as unknown as Measurements;
  render(<MemoryRouter><ConnectorPanel data={data} def={{code:'S1',unit:'%'} as Definition} save={save}/></MemoryRouter>);
  return save;
}
function fill(name:RegExp,value:string) {
  fireEvent.change(screen.getByLabelText(name),{target:{value}});
}
function setup() {
  fireEvent.click(screen.getByText('ربط جهاز ومعايرته'));
  expect(screen.queryByText(/Camera/)).toBeNull();
  fill(/الجهاز المرتبط/,'dev1'); fill(/مرجع شهادة/,'Cal'); fill(/بدء المعايرة/,'2020-01-01T00:00');
  fill(/انتهاء المعايرة/,'2099-01-01T00:00');fill(/أقصى عمر/,'٦٠');
}
it('requires a measured verification point and maps Arabic digits to canonical numbers',()=>{
  const save=mount('signed');
  setup();
  fill(/رمز القناة/,'A2');fill(/وحدة الإشارة/,'mV');
  fill(/الخام الدنيا/,'١٠');fill(/الخام العليا/,'90'); fill(/المرجعية الدنيا/,'0');fill(/المرجعية العليا/,'100');
  fill(/قراءة التحقق/,'50');fill(/مرجع التحقق/,'58');fill(/الخطأ المطلق/,'0.5');
  fireEvent.click(screen.getByText('إرسال الربط للمراجعة'));
  expect(save).not.toHaveBeenCalled();
  fill(/مرجع التحقق/,'50');
  fireEvent.click(screen.getByText('إرسال الربط للمراجعة'));
  expect(save).toHaveBeenCalledWith({action:'bind',profile:expect.objectContaining({device_id:'dev1',max_minutes:60,channel:'A2',raw_unit:'mV',
    calibration:{low:10,high:90,standard_low:0,standard_high:100,check:50,standard_check:50,tolerance:0.5}})});
});
it('does not accept an inverted probe interval',()=>{
  const save=mount('soil');setup();fill(/بداية العمق/,'20');fill(/نهاية العمق/,'5');
  fireEvent.click(screen.getByText('إرسال الربط للمراجعة'));expect(save).not.toHaveBeenCalled();
  fill(/نهاية العمق/,'40');fireEvent.click(screen.getByText('إرسال الربط للمراجعة'));
  expect(save.mock.calls[0][0].profile).toMatchObject({depth_from_cm:20,depth_to_cm:40});
});
it('keeps station totals under the weather owner',()=>{
  const save=mount('station'); setup();expect(screen.queryByLabelText(/رمز القناة/)).toBeNull();
  fireEvent.click(screen.getByText('إرسال الربط للمراجعة'));
  expect(save.mock.calls[0][0].profile).not.toHaveProperty('calibration');
});
it('does not allow an operator to approve their own binding',()=>{
  mount('soil',binding,'2');expect(screen.queryByText('حفظ قرار المعايرة')).toBeNull();
});
it('requires explicit review and a separate disconnection confirmation',()=>{
  const save=mount('soil',binding);
  fill(/القرار/,'rejected');fill(/ملاحظات المراجع/,'الشهادة غير مطابقة');
  fireEvent.click(screen.getByText('حفظ قرار المعايرة'));
  expect(save.mock.calls[0][0]).toMatchObject({action:'review_binding',binding_id:'binding',decision:'rejected'});
  fireEvent.click(screen.getByText('إلغاء تخصيص الجهاز'));expect(save).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText('تأكيد فك الربط'));expect(save.mock.calls[1][0]).toEqual({action:'unbind',binding_id:'binding'});
});
const sample:ScientificAssessment={schema:'measurement_science.v1',facts_id:'a',calibrated:false,decision_authority:'none',analyses:[
  {engine:'soil',label_ar:'السعة',inputs:['S8'],status:'available',missing:[],note_ar:'مرجع',outputs:[{key:'mm',value:0,label_ar:'عمق',unit:'mm'}]},
  {engine:'etc',label_ar:'استهلاك',inputs:[],status:'missing',missing:['C4'],note_ar:'نقص',outputs:[{key:'mm',value:99,label_ar:'كمية',unit:'mm'}]},
]};
it('keeps zero outputs independent from unavailable branches',()=>{
  render(<ScientificResults assessment={sample} factsId="a"/>);
  expect(screen.getByText('0 mm')).toBeDefined();expect(screen.queryByText('99 mm')).toBeNull();
  expect(screen.getByText(/C4/)).toBeDefined();
});
it('rejects scientific output for a previous fact snapshot',()=>{
  render(<ScientificResults assessment={sample} factsId="b"/>);expect(screen.queryByText('0 mm')).toBeNull();
});
