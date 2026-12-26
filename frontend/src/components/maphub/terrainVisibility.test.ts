import { it, expect } from 'vitest';
import { projectDevice } from './terrainVisibility';
import { terrainTriangles } from './TerrainSurfaceView';
import { terrainAnchor } from './terrainAnchor';

const surface = {
  rows_m:[0,0,10,0,0].map(z=>Array(5).fill(z)), dx_m:10,dy_m:10,vertical_unit:'m' as const,
  grid_wgs84:{lon0:44,lat0:15,dlon:.001,dlat:.001}
};
const device={lat:14.999,lon:44.002,height_m:2};
const mesh=terrainTriangles(surface,terrainAnchor(surface,device))!;
const view=(yaw:number,pitch:number)=>projectDevice(mesh.vertices,mesh.count,yaw*Math.PI/180,pitch*Math.PI/180);
it('occludes a fixed installation only from the low south view',()=>{
  expect(view(0,10)).toBeNull();
  expect(view(180,10)).not.toBeNull();
  expect(view(0,90)).not.toBeNull();
  expect(view(0,70)).not.toBeNull();
});
it('rotates screen position while keeping the same device',()=>{
  expect(view(0,90)!.py).toBeCloseTo(-view(180,90)!.py);
  expect(view(90,90)!.px).toBeCloseTo(-view(0,90)!.py);
});
it('does not project missing or invalid markers',()=>{
  expect(projectDevice(mesh.vertices,mesh.count-1,0,1)).toBeNull();
  expect(view(NaN,90)).toBeNull();
});
it.each([null,undefined])('refuses unknown elevation unit %s',vertical_unit=>{
  expect(terrainAnchor({...surface,vertical_unit},device)).toBeNull();
});
