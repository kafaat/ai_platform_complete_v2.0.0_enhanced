// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import type { Device } from '../../../services/api';
import type { FieldTerrain } from '../../../services/api/fieldTerrain';
import { TerrainSection } from './TerrainSection';

const query = vi.hoisted(() => vi.fn());
vi.mock('../../../hooks/useApi', () => ({ useFieldTerrain: query }));
vi.mock('../../../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['owner','user',1] }));

const field = { fieldId: 'wheat', tenantId: 'owner' };
const data: FieldTerrain = {
  computed: false,
  terrainSource: { vertical_datum: 'EGM2008' },
  surface: {
    rows_m: [[0, 5, 6, 8], [0, 2, null, 9], [null, null, null, null]], dx_m: 10, dy_m: 30, vertical_unit: 'm',
    lonlat: { first: [44, 15], east: [0.0001, 0], south: [0, -0.0003] },
  },
};
function open() {
  fireEvent.click(screen.getByRole('button', {name:'مقطع تضاريس الحقل'}));
}
beforeEach(() => query.mockReset().mockReturnValue({ data }));
afterEach(cleanup);

describe('terrain cross-sections', () => {
  it('only requests terrain on demand and drops it on field or tenant switch', () => {
    const {rerender} = render(<TerrainSection {...field} />);
    expect(query).toHaveBeenLastCalledWith(undefined);
    open();
    expect(query).toHaveBeenLastCalledWith('wheat');
    expect(screen.getByRole('img')).toBeTruthy();
    rerender(<TerrainSection {...field} fieldId="other" />);
    expect(screen.queryByRole('img')).toBeNull();
    rerender(<TerrainSection {...field} tenantId="other" />);
    expect(screen.queryByRole('button')).toBeNull();
  });
  it('retains zero, breaks segments across gaps and changes metric spacing with axis', () => {
    render(<TerrainSection {...field} />);
    open();
    expect(screen.getByRole('img').querySelectorAll('line')).toHaveLength(1);
    expect(screen.getByText('مفقود')).toBeTruthy();
    expect(screen.getByText('0')).toBeTruthy();
    fireEvent.change(screen.getByRole('slider'), { target: {value:'3'} });
    expect(screen.queryByRole('img')).toBeNull();
    fireEvent.change(screen.getByRole('combobox'), {target:{value:'south'}});
    expect(screen.getByText('60.0 m')).toBeTruthy();
  });
  it.each([
    { data: undefined }, { data, isError:true }, { data, isPlaceholderData:true },
    { data: { ...data, terrainSource: undefined } },
    ...[{dx_m:0}, {vertical_unit:null}, {rows_m:[[0,1],[1]]}, {rows_m:[[0,1],[Infinity,0]]}]
      .map(change => ({ data:{ ...data, surface: {...data.surface, ...change} } })),
  ])('does not chart incomplete or unbound terrain %#', result => {
    query.mockReturnValue(result);
    render(<TerrainSection {...field} />);
    open();
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.getByRole('status')).toBeTruthy();
  });
  it('projects only surveyed same-field devices onto valid georeferencing', () => {
    const device = { name:'probe', device_id:'p', field_id:'wheat', installation:{lat:15, lon:44, height_m:1} } as Device;
    const props = { ...field, devices: [device, { ...device, name:'excluded', field_id:'foreign' }] };
    const {rerender} = render(<TerrainSection {...props} />);
    open();
    expect(screen.getByText(/probe.*30.0/)).toBeTruthy();
    expect(screen.queryByText(/excluded/)).toBeNull();
    query.mockReturnValue({ data: { ...data, surface: { ...data.surface, lonlat:undefined } } });
    rerender(<TerrainSection {...props} />);
    expect(screen.queryByText(/probe/)).toBeNull();
    expect(screen.getByRole('img')).toBeTruthy();
  });
});

describe('two-point terrain profile', () => {
  function profile(rows_m:(number|null)[][]) {
    query.mockReturnValue({data:{...data,surface:{...data.surface,rows_m}}});
    const device = {name:'probe',device_id:'p',field_id:'wheat',installation:{lat:15,lon:44.0001,height_m:0}} as Device;
    render(<TerrainSection {...field} devices={[device]}/>);
    open();
    fireEvent.change(screen.getByRole('combobox'),{target:{value:'custom'}});
  }
  function move(name:string, value:number) {
    fireEvent.change(screen.getByRole('slider',{name}),{target:{value:String(value)}});
  }
  it('cuts the same triangles as the 3D surface and projects in metres, not grid indices',()=>{
    profile([[1,10],[4,2]]);
    expect(screen.getByText('31.6 m')).toBeTruthy();
    expect(screen.getByText('7')).toBeTruthy(); // NE–SW midpoint, not a bilinear average
    expect(screen.getByText(/probe.*3\.2.*9\.5/)).toBeTruthy();
    move('عمود البداية',2);
    move('صف البداية',2);
    expect(screen.getByRole('status').textContent).toContain('نقطتين مختلفتين');
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByText(/probe/)).toBeNull();
    move('عمود النهاية',1);
    move('صف النهاية',1);
    expect(screen.getByText(/probe.*28\.5.*9\.5/)).toBeTruthy();
    expect(screen.getByRole('img').querySelector('title')?.textContent).toContain('0.0 م · 2');
  });
  it('breaks across a missing square even when both endpoint vertices touch intact squares',()=>{
    profile([[0,1,2,3],[4,5,null,7],[8,9,10,11],[12,13,14,15]]);
    move('عمود البداية',2);
    move('صف البداية',2);
    move('عمود النهاية',3);
    move('صف النهاية',3);
    expect(screen.getByRole('img').querySelectorAll('circle')).toHaveLength(2);
    expect(screen.getByRole('img').querySelectorAll('line')).toHaveLength(0);
    expect(screen.getAllByText('مفقود').length).toBeGreaterThan(0);
  });
  it('breaks where the line crosses a hole between two valid cuts',()=>{
    profile([[0,1,2,3],[4,5,6,7],[8,9,null,11],[12,13,14,15]]);
    move('عمود البداية',1);
    move('صف البداية',3);
    move('عمود النهاية',4);
    move('صف النهاية',1);
    expect(screen.getAllByText('مفقود').length).toBeGreaterThan(0);
  });
  it('clamps a device outside the chosen subsegment to its nearest endpoint',()=>{
    profile([[0,1,2,3],[4,5,6,7]]);
    move('عمود البداية',3);
    move('صف النهاية',1);
    expect(screen.getByText(/probe.*0\.0.*10\.0/)).toBeTruthy();
    expect(screen.getByText('10.0 m')).toBeTruthy();
  });
});
