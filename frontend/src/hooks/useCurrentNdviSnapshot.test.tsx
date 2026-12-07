import type { PropsWithChildren } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from './useAuth';
import { useCurrentNDVI } from './useApi';
import { vegetationApi } from '../services/api';
import LastRecordedNdvi from '../components/fieldhealth/LastRecordedNdvi';

function session(tenant:string) {
  const user = { id: 7, email:'fixture@example.test', role:'owner', tenant_id:tenant };
  sessionStorage.setItem('sahool_access_token', tenant);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({tenantId:tenant,token:tenant,user,isAuthenticated:true,isDemoMode:false});
}
afterEach(() => {cleanup(); vi.restoreAllMocks(); useAuthStore.setState(useAuthStore.getInitialState()); sessionStorage.clear();});
function Card({archived}:{archived:boolean}) {
  const query = useCurrentNDVI('same-id',archived);
  return <LastRecordedNdvi fieldId="same-id" reading={query.data} error={query.error}/>;
}
it('mounts the field card against a session-scoped, explicitly historical query; current-only and another tenant do not inherit it', async () => {
  session('A');
  const get=vi.spyOn(vegetationApi,'get').mockResolvedValueOnce({data:{
    field_id:'same-id',real_data:true,available:true,acquisition_date:'2020-03-01', ndvi:{current:0.23},
  }}).mockResolvedValue({data:{field_id:'same-id', available:false, real_data:false,ndvi:{current:null}}});
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  const Wrapper=({children}:PropsWithChildren)=><QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const view=render(<Card archived={true}/>,{wrapper:Wrapper});
  await screen.findByText('NDVI 0.230');
  expect(get).toHaveBeenNthCalledWith(1,'/v1/ndvi/current/same-id',{params:{last_known:true}});
  view.rerender(<Card archived={false}/>);
  await waitFor(()=>expect(get).toHaveBeenCalledTimes(2));
  expect(screen.queryByText('NDVI 0.230')).toBeNull();
  act(()=>session('B'));
  view.rerender(<Card archived={true}/>);
  await waitFor(()=>expect(get).toHaveBeenLastCalledWith('/v1/ndvi/current/same-id',{params:{last_known:true}}));
  expect(get.mock.calls.length).toBeGreaterThanOrEqual(3);
  expect(screen.queryByText('NDVI 0.230')).toBeNull();
  client.clear();
});
