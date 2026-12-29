import { test, expect } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';
import { FIELDS } from './fixtures/fields';

// Run against a build with VITE_SCI_WHEAT_FIELD_ID=fld-sanaa.
test('wheat panel compares scoped readings, exports and clears on field change', async ({page})=>{
  test.skip(process.env.VITE_SCI_WHEAT_FIELD_ID !== FIELDS[0].field_id, 'requires the isolated wheat pilot build');
  const field = FIELDS[0].field_id;
  const yesterday = new Date(Date.now()-86400000).toISOString().slice(0,10);
  const season = {field_id:field,tenant_id:'default',crops:['wheat'],season_id:'s1',status:'active',
    sowing_date:yesterday, stages:[],season_end:null};
  await seedAuthAndRoutes(page);
  // Unavailable optional services return a 404, never an array masquerading as a typed object.
  await page.route('**/api/**',route=>{
    const path=new URL(route.request().url()).pathname;
    return /^\/api\/v1\/(fields(\/[^/]+)?|devices|alerts|farms|weather\/(current|forecast))\/?$/.test(path) || path.endsWith('.png')
      ? route.fallback() : route.fulfill({status:404,json:{}});
  });
  await page.route('**/fields/'+field+'/seasons',r=>r.fulfill({json:[season]}));
  await page.route('**/fields/'+field+'/ai-context-pack**',r=>r.fulfill({json:{
    tenant_id:'default',field_id:field,active_season:season,generated_at:new Date(Date.now()-60000).toISOString(),
    ai_context_summary_ar:'ملخص خاص بالتجربة',readiness:{complete:false}}}));
  await page.goto('/fields/map-center',{waitUntil:'domcontentloaded'});
  await page.getByTestId('field-'+field).first().click();
  // Expert mode starts two independent POST queries for its other cards.
  // Wait for their fixture responses before opening the wheat panel. Keep
  // observing every non-read request during comparison and both exports.
  await Promise.all([
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.request().method() === 'POST'
        && url.pathname === `/api/v1/fields/${field}/irrigation-recommendation`;
    }),
    page.waitForResponse(response => {
      const url = new URL(response.url());
      return response.request().method() === 'POST'
        && url.pathname === '/api/v1/field-intelligence/analyze'
        && url.searchParams.get('field_id') === field;
    }),
    page.getByTestId('fieldview-mode-toggle').getByText('وضع الخبير').click(),
  ]);
  const writes:string[]=[];
  page.on('request',req=>{if(!['GET','HEAD','OPTIONS'].includes(req.method())) writes.push(new URL(req.url()).pathname);});
  await page.getByText('مقطع القمح والتربة',{exact:true}).click();
  const view=page.getByTestId('wheat-science');
  await expect(view.locator('svg')).toHaveCount(4);
  await view.getByText('سياق المستشار الحالي').click();
  await expect(view.getByText('ملخص خاص بالتجربة')).toBeVisible();
  await view.locator('input[type=date]').fill(yesterday);
  await expect(view.getByText('ملخص خاص بالتجربة')).toHaveCount(0);
  for(const name of ['SVG','PNG']){
    const download=page.waitForEvent('download');
    await view.getByRole('button',{name,exact:true}).click();
    const file=await download;
    expect(file.suggestedFilename()).toBe('wheat-'+yesterday+'.'+name.toLowerCase());
    expect(await file.failure()).toBeNull();
  }
  expect(writes).toEqual([]);
  await page.getByTestId('field-'+FIELDS[1].field_id).first().click();
  await expect(view).toHaveCount(0);
});
