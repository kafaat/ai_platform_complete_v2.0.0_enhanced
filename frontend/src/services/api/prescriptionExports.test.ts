import { webcrypto } from 'node:crypto';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from './client';
import { createPrescription, fetchPrescriptions } from './fieldDetail';
import { controllerChoices, getControllerPackage } from './prescriptionExports';

const ctx = {fieldId:'f/1', prescriptionId:'r/1', expectedAuthScope:'scope', signal:new AbortController().signal};
const profile = {profile_id:'TC', vendor:'vendor', controller_model:'M', task_controller_version:'4',
  supported_units:['kg/ha'], revision:'v2'};
const artifactId = 'a70af039-aae5-472b-b9dd-772be5287cce';
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it('requests only profiles and refuses duplicate identities or a different scope', async () => {
  const data = {field_id:ctx.fieldId, prescription_id:ctx.prescriptionId, profiles:[profile]};
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data})
    .mockResolvedValueOnce({data:{...data,profiles:[profile,profile]}})
    .mockResolvedValueOnce({data:{...data,field_id:'other'}});
  await expect(controllerChoices(ctx)).resolves.toEqual([profile]);
  expect(get).toHaveBeenCalledWith('/api/v1/fields/f%2F1/prescriptions/r%2F1/export', {
    signal:ctx.signal,expectedAuthScope:'scope',params:{format:'isoxml',profiles_only:true},
  });
  await expect(controllerChoices(ctx)).rejects.toThrow();
  await expect(controllerChoices(ctx)).rejects.toThrow();
});

it('requires a matching digest for both creation and readback, with no inline controller fallback', async () => {
  vi.stubGlobal('crypto',webcrypto);
  const bytes = new Uint8Array([80,75,3,4,54,23]);
  const data = {type:'application/zip',size:bytes.length,arrayBuffer:async () => bytes.buffer};
  const checksum = Array.from(new Uint8Array(await webcrypto.subtle.digest('SHA-256',bytes)),
    b => b.toString(16).padStart(2,'0')).join('');
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data,headers:{'x-artifact-id':artifactId,'x-package-sha256':checksum}})
    .mockResolvedValueOnce({data,headers:{'x-package-sha256':'f'.repeat(64)}});
  await expect(getControllerPackage(ctx,profile)).resolves.toMatchObject({artifactId,checksum});
  expect(get.mock.calls[0][1]?.params).toEqual({format:'isoxml',machine_profile_id:'TC',profile_revision:'v2'});
  await expect(getControllerPackage(ctx,{artifactId})).rejects.toThrow('Invalid ISOXML archive');
  expect(get.mock.calls[1][1]?.params).toEqual({format:'isoxml',artifact_id:artifactId});
  await expect(getControllerPackage(ctx,{...profile,profile_id:''})).rejects.toThrow();
  expect(get).toHaveBeenCalledTimes(2);
});

it('rejects a mixed field response and accepts only persisted or confirmed identical writes', async () => {
  const input = {prescription_id:'r1',product_type:'seed' as const,name:'test',zones:[]};
  const data = {...input,field_id:'f1',persisted:false};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:{field_id:'f1',prescriptions:[{...data,field_id:'f2'}]}});
  vi.spyOn(kongApi,'post').mockResolvedValueOnce({data})
    .mockResolvedValueOnce({data:{...data,field_id:'f2',persisted:true}})
    .mockResolvedValueOnce({data:{...data,idempotent_replay:true}});
  await expect(fetchPrescriptions('f1')).rejects.toThrow('Mismatched');
  await expect(createPrescription('f1',input)).rejects.toThrow('Unconfirmed');
  await expect(createPrescription('f1',input)).rejects.toThrow('Unconfirmed');
  await expect(createPrescription('f1',input)).resolves.toMatchObject({persisted:false});
});
