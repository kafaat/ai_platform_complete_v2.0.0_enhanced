/** Orthographic projection used by TerrainSurfaceView. Test the anchor centre
 * against the actual triangles, so visible edges of a large icon cannot leak
 * around a ridge. Coordinates are normalized and angles are in radians.
 */
export function projectDevice(vertices: Float32Array, count: number, az: number, el: number) {
  if (!count || count % 3 || vertices.length !== (count+1)*4) return null;
  const c=Math.cos(az), s=Math.sin(az), sin=Math.sin(el), cos=Math.cos(el);
  const k=count*4;
  const x=vertices[k], y=vertices[k+1], z=vertices[k+2];
  const px=c*x-s*y, py=sin*(s*x+c*y)+cos*z;
  const depth=cos*(s*x+c*y)-sin*z;
  if (![px,py,depth].every(Number.isFinite)) return null;
  const u=[0,0,0], v=[0,0,0], d=[0,0,0];
  for(let i=0;i<k;i+=12) {
    for(let j=0;j<3;j++) {
      const t=i+4*j;
      const dx=vertices[t]-x, dy=vertices[t+1]-y, dz=vertices[t+2]-z;
      const north=s*dx+c*dy;
      u[j]=c*dx-s*dy;
      v[j]=sin*north+cos*dz;
      d[j]=cos*north-sin*dz;
    }
    const a=u[1]*v[2]-u[2]*v[1], b=u[2]*v[0]-u[0]*v[2], f=u[0]*v[1]-u[1]*v[0];
    const area=a+b+f;
    if (area===0 || a/area < -1e-8 || b/area < -1e-8 || f/area < -1e-8) continue;
    if ((a*d[0]+b*d[1]+f*d[2])/area < -1e-8) return null;
  }
  return {px,py};
}
