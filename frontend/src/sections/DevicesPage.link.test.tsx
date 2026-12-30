import {cleanup,fireEvent,render,screen} from '@testing-library/react';
import {MemoryRouter} from 'react-router';
import {afterEach,expect,it,vi} from 'vitest';
import {RegisterDeviceForm} from './DevicesPage';

const {register}=vi.hoisted(()=>({register:vi.fn()}));
vi.mock('../hooks/useApi',()=>({useRegisterDevice:()=>({mutateAsync:register,isPending:false})}));
vi.mock('../hooks/useSelectedField',()=>({useSelectedField:()=>({options:[{id:'wanted',name:'الهدف'},{id:'else',name:'آخر'}],
  isLoading:false,isError:false,fieldId:'else'})}));
vi.mock('../services/websocket',()=>({toastStore:{add:vi.fn()}}));
afterEach(()=>{cleanup();vi.clearAllMocks();});

function mount(field:string) {
  render(<MemoryRouter initialEntries={['/ops/devices?field_id='+field+'&season_id=S&measurement=C2&types=weather_station,other']}>
    <RegisterDeviceForm/></MemoryRouter>);
  fireEvent.change(screen.getByPlaceholderText(/مستشعر رطوبة/),{target:{value:'station'}});
  fireEvent.click(screen.getByRole('button',{name:'تسجيل الجهاز'}));
}

it('locks registration to a visible target and returns to the same season and measurement',async()=>{
  register.mockResolvedValue({device_id:'registered'});
  mount('wanted');
  expect(register).toHaveBeenCalledWith({field_id:'wanted',name:'station',type:'weather_station'});
  expect((await screen.findByRole('link',{name:/العودة/})).getAttribute('href')).toBe('/fields/wanted/workspace?tab=measurements&measurement=C2&season_id=S');
});
it('never silently registers a device on the last active field when the link is invalid',()=>{
  mount('missing');
  expect(register).not.toHaveBeenCalled();
  expect(screen.getByRole('alert')).toBeDefined();
});
