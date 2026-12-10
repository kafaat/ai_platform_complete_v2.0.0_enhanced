import { test, beforeEach } from 'vitest';
import assert from 'node:assert/strict';
import { readIrrigationDrainageEvidence, assertIrrigationResponseScope } from './irrigationDecisionAids';
beforeEach(()=>{assert.equal(typeof readIrrigationDrainageEvidence,'function');assert.equal(typeof assertIrrigationResponseScope,'function')});
const fixture = {source:'soil-service', assessment_id:'dap-1', assessment_version:'p3-v1', generated_at:'2026-12-09T00:00:00Z', geometry_hash:'synthetic:north', field_id:'shared-field', tenant_id:'tenant-a', risk:0.2, drainage_need:'monitor', limitations:['ksat_unknown']};
const response = {field_id:'shared-field', status:'recommendation_ready', evidence_ids:['soil-service:drainage-assessment:dap-1'], drainage_assessment:fixture};
const verify = (r: unknown) => assertIrrigationResponseScope(r,'tenant-a','shared-field');
test('current owner evidence survives unchanged', () => {verify(response); assert.deepEqual(readIrrigationDrainageEvidence(response,'tenant-a','shared-field'), fixture)});
test('legacy response does not imply a verified assessment', () => { const legacy={field_id:'shared-field'}; verify(legacy); assert.equal(readIrrigationDrainageEvidence(legacy,'tenant-a','shared-field'),null); });
for(const [name, patch] of Object.entries({foreignTenant:{tenant_id:'tenant-b'},foreignField:{field_id:'south'},foreignSource:{source:'caller'},missingVersion:{assessment_version:''},malformedRisk:{risk:2},unknownNeed:{drainage_need:'safe'},malformedLimits:{limitations:['']},missingGeometry:{geometry_hash:''}})){
 test(name+' refused',()=>{const r={...response,drainage_assessment:{...fixture,...patch}}; assert.equal(readIrrigationDrainageEvidence(r,'tenant-a','shared-field'),null); assert.throws(()=>verify(r));});
}
test('foreign top-level field refused',()=>assert.throws(()=>verify({...response,field_id:'south'})));
test('assessment without matching evidence reference refused',()=>assert.throws(()=>verify({...response,evidence_ids:[]})));
test('null explicit assessment refused, rather than mistaken for legacy',()=>assert.throws(()=>verify({...response,drainage_assessment:null})));
test('unknown risk preserved as null; diagnostic limits still visible',()=>{const r={...response,drainage_assessment:{...fixture,risk:null}};verify(r);assert.equal(readIrrigationDrainageEvidence(r,'tenant-a','shared-field')?.risk,null);});
