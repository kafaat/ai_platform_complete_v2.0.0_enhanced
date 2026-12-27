import { describe, expect, it } from 'vitest';
import { terrainSight } from './terrainSight';

describe('terrainSight', () => {
  it.each([[6,4,'blocked'],[14,8,'touch'],[22,12,'clear']] as const)(
    'lesson observer %i', (h,mid,state) => {
      const result = terrainSight([0,0,0,0], 10,h,2,8);
      expect(result?.midRay).toBe(mid);
      expect(result?.state).toBe(state);
      expect(result?.distance).toBe(30);
    });
  it('tests the full transect and ignores missing margins', () => {
    const r = terrainSight([null,1200,1210,1200,1200,1200,null],5,3,3);
    expect(r).toMatchObject({state:'blocked',gap:-7,at:5,distance:20});
  });
  it('uses the ground at the screen, including between two samples', () => {
    expect(terrainSight([100,110],6,5,5,5)).toMatchObject({midGround:105,top:110,state:'touch'});
  });
  it('keeps negative elevations and zero valid', () => {
    expect(terrainSight([-5,0,-5],5,6,6)?.gap).toBe(1);
  });
  it.each([[],[null],[1],[0,null,0],[0,NaN],[Infinity,0],Array(49).fill(1)].map(row => ({row})))(
    'rejects incomplete or malformed rows $row', ({row}) => expect(terrainSight(row,5,2,2)).toBeNull());
  it.each([[0,1,1,0],[1,0,2,0],[1,1,-1,0],[1,1,1,-1],[1,1,1,NaN]])(
    'rejects invalid units %i %i %i %i',(dx,h,t,s)=>expect(terrainSight([0,0],dx,h,t,s)).toBeNull());
});
