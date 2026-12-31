import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { PrescriptionExportPanel } from './PrescriptionExportPanel';
import type { SavedPrescription } from '../services/api/fieldDetail';
import { controllerChoices, getControllerPackage } from '../services/api/prescriptionExports';

vi.mock('../lib/authStorage', () => ({ getAuthScope: () => 'session' }));
vi.mock('../services/api/prescriptionExports', () => ({ controllerChoices: vi.fn(), getControllerPackage: vi.fn() }));
const rx: SavedPrescription = {
  field_id:'farm-field', prescription_id:'rx1', product_type:'fertility', name:'manual',
  zones:[{geometry:{}, rate:25, unit:'kg/ha', rate_basis:'product', product_ref:'P'}],
};
const profile = {profile_id:'TC', revision:'v1', vendor:'vendor', controller_model:'model',
  task_controller_version:'4', supported_units:['kg/ha']};
const panel = (data = rx) => <PrescriptionExportPanel rx={data} scope="session" key={data.prescription_id} />;
async function start(units = profile.supported_units) {
  vi.mocked(controllerChoices).mockResolvedValueOnce([{...profile, supported_units:units}]);
  const view = render(panel());
  fireEvent.click(screen.getByText('تحميل ملفات التحكم'));
  const select = await screen.findByRole('combobox');
  expect(screen.queryByText(/تأكيد إنشاء/)).toBeNull();
  fireEvent.change(select, {target: {value:'TC'}});
  return view;
}
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.restoreAllMocks(); });

describe('machinery review', () => {
  it('keeps an unknown mass basis out of export', () => {
    render(panel({...rx, zones:[{...rx.zones[0], rate_basis:null}]}));
    expect(screen.getByText(/مرجع منتج واحد/)).toBeVisible();
    expect(screen.queryByRole('button')).toBeNull();
  });
  it('rejects a controller with incompatible units before creating an artifact', async () => {
    await start(['seeds/ha']);
    expect(screen.getByRole('alert')).toHaveTextContent('لا يدعم');
    expect(screen.queryByText(/تأكيد إنشاء/)).toBeNull();
    expect(getControllerPackage).not.toHaveBeenCalled();
  });
  it('requires a new selection after the controller changes', async () => {
    await start();
    vi.mocked(getControllerPackage).mockRejectedValueOnce({response:{status:409}});
    fireEvent.click(screen.getByText(/تأكيد إنشاء/));
    expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر ملف التحكم');
    expect(getControllerPackage).toHaveBeenCalledWith(expect.objectContaining({
      expectedAuthScope:'session', fieldId:rx.field_id, prescriptionId:'rx1',
    }),profile);
    expect(screen.queryByRole('combobox')).toBeNull();
  });
  it('cancels an outstanding download on a new prescription, even if transport ignores abort', async () => {
    const view = await start();
    let release!: () => void;
    vi.mocked(getControllerPackage).mockImplementationOnce(() => new Promise(resolve => {
      release = () => resolve({artifactId:'id',checksum:'sha',blob:new Blob()});
    }));
    const download = vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(() => undefined);
    const button = screen.getByText(/تأكيد إنشاء/);
    fireEvent.click(button);
    fireEvent.click(button);
    expect(getControllerPackage).toHaveBeenCalledTimes(1);
    const {signal} = vi.mocked(getControllerPackage).mock.calls[0][0];
    view.rerender(panel({...rx,prescription_id:'rx2'}));
    expect(signal.aborted).toBe(true);
    await act(async () => release());
    expect(download).not.toHaveBeenCalled();
    expect(screen.queryByText(/إعادة تنزيل/)).toBeNull();
  });
});
