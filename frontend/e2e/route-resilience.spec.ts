// Exercise the actual router and lazy chunks under a partial API outage.
// PW_ROUTE_SWEEP=1 opts into the full desktop and mobile route matrix.
import { expect, test } from '@playwright/test';
import { ALL_ROUTES } from '../src/lib/routes';
import { seedAuthAndRoutes } from './support/seed';

test.use({ video: 'off' });
const full = process.env.PW_ROUTE_SWEEP === '1';
const critical = new Set(['devices', 'recommendations', 'field-workspace', 'chatbot']);
const partial: Record<string, string> = {
  'field-ranking': 'غير متاح', 'problem-fields': 'نتائج جزئية', economics: 'غير متاح',
  'analyze-cabin': '— نقطة', 'tasks-cabin': '— مهمّة', scouting: '— ملاحظة',
};
test.describe.configure({ mode: 'parallel' });
for (const route of ALL_ROUTES.filter(r => full || critical.has(r.id))) {
  for (const width of full ? [1280, 390] : [390]) {
    test(`resilience ${route.id} ${width}`, async ({page}, info) => {
      const errors: string[] = [];
      const unavailable = new Set<string>();
      const missingChunks: string[] = [];
      page.on('pageerror', err => errors.push(err.message));
      page.on('response', r => {
        if (r.status() >= 400 && ['stylesheet', 'script'].includes(r.request().resourceType())) {
          missingChunks.push(new URL(r.url()).pathname);
        }
      });
      await page.setViewportSize({width, height: 900});
      await seedAuthAndRoutes(page, 'owner');
      await page.route('**/api/**', async request => {
        const path = new URL(request.request().url()).pathname;
        if (/^\/api\/v1\/(?:fields|farms|alerts|devices)\/?$/.test(path)) return request.fallback();
        unavailable.add(path);
        return request.fulfill({status: 503, json: {detail: 'test_service_unavailable'}});
      });
      await page.goto(route.path, {waitUntil:'domcontentloaded'});
      const main = page.locator('#sahool-main');
      try {
        await expect(main).toContainText(/\S/, {timeout: 25000});
        // Unknown quantities must not be reported as measured zero during the outage.
        if (partial[route.id]) await expect(main).toContainText(partial[route.id]);
        await page.evaluate(() => document.fonts.ready);
        await expect.poll(() => main.evaluate(el => el.scrollWidth - el.clientWidth),
          {timeout: 9000}).toBeLessThanOrEqual(1);
        await expect(page.locator('body')).not.toContainText('حدث خطأ غير متوقع');
        expect(new URL(page.url()).pathname).toBe(route.path);
        expect(errors).toEqual([]);
        expect(missingChunks).toEqual([]);
      } finally {
        const text = await main.count() ? await main.innerText() : await page.locator('body').innerText();
        const state = text.includes('هذه الميزة غير') ? 'flag' :
          text.includes('لا تملك صلاحيّة') ? 'access' : 'render';
        const overflow = await main.count() ? await main.evaluate(el => el.scrollWidth - el.clientWidth) : null;
        await info.attach('route-state', {contentType:'application/json',body:JSON.stringify({
          id:route.id, path:route.path, label:route.label, width, state, overflow,
          errors, missingChunks, unavailable:[...unavailable], text:text.slice(0,140),
        })});
      }
    });
  }
}
