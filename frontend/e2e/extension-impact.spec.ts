import { expect, test } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';
import { FIELDS } from './fixtures/fields';

// Exercise the mounted reports route in Chromium with isolated HTTP fixtures.
// This checks the client contract only. The PostgreSQL suite covers the owner.
test('seasonal extension evidence is opt-in and clears on revoked access', async ({page}) => {
  await seedAuthAndRoutes(page, 'agronomist');
  const field = FIELDS[0];
  const season = 'wheat-season';
  await page.route('**/api/v1/reports/field/*/summary', route => route.fulfill({ json: field }));
  const requests: URL[] = [];
  await page.route('**/api/v1/decision/impact**', route => {
    requests.push(new URL(route.request().url()));
    if (requests.length > 1) return route.fulfill({status:403, json:{}});
    return route.fulfill({json:{
      field_id:field.field_id, season_id:season, revision:1, advisory_only:true, consent_active:false,
      can_review:false, review_status:'pending', impact:null, impact_evidence_current:null, counts:{register:1},
      events:[{event_id:'register-1', revision:1, kind:'register', recorded_at:'2026-03-20T12:00:00Z'}],
    }});
  });
  await page.setViewportSize({width:390, height:844});
  await page.goto('/fields/' + field.field_id + '/workspace?tab=reports&season_id=' + season);
  const panel = page.getByRole('region', {name:'مراجعة أثر الإرشاد'});
  await expect(panel).toBeVisible();
  expect(requests).toHaveLength(0);
  await panel.getByRole('button', {name:'عرض الأدلة'}).click();
  await expect(panel).toContainText('لا تتوفر مقارنة');
  expect(requests[0].searchParams.get('field_id')).toBe(field.field_id);
  expect(requests[0].searchParams.get('extension_season_id')).toBe(season);
  await panel.locator('summary').click();
  await expect(panel.getByText('register-1')).toBeVisible();
  await panel.getByRole('button', {name:'تحديث الأدلة'}).click();
  await expect(panel.getByRole('alert')).toContainText('لا تملك صلاحية');
  await expect(panel.getByText('register-1')).toHaveCount(0);
});
