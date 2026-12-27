import { expect, test } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';

test('keyboard and pointer can open and close equipment maintenance history', async ({ page }) => {
  await seedAuthAndRoutes(page, 'viewer');
  const equipment = {
    equipment_id: 'pump-test', name: 'مضخة الاختبار', type: 'pump',
    status: 'active', operating_hours: 18, purchase_date: null,
  };
  const summary = {
    assets: [equipment],
    intelligence: {
      schema_version: 'equipment_intelligence.v2', readiness: 'unknown', total_assets: 1,
      unavailable: 0, assessment_coverage: 0, service_due: 0, service_not_due: 0,
      service_not_evaluated: 1,
      assessments: [{
        asset_id: equipment.equipment_id, status: 'not_evaluated', basis: null,
        constraints: ['maintenance_policy_missing'],
      }],
    },
  };
  await page.route(url => url.pathname === '/api/v1/equipment', route => {
    const wantsSummary = new URL(route.request().url()).searchParams.get('summary') === 'true';
    return route.fulfill({ json: wantsSummary ? summary : [equipment] });
  });
  const maintenance = '/api/v1/equipment/pump-test/maintenance';
  const record = {
    maintenance_id: 'm-test', kind: 'inspection', status: 'done', scheduled_date: null,
    performed_date: '2026-09-15', cost_usd: 3.75, notes: 'فحص المرشح التجريبي',
  };
  const reference = {
    field_id: 'farm180-pivot-a', task_id: '11111111-2222-4333-8444-555555555555',
    evidence_version: 3, digest: 'a'.repeat(64), approval_revision: 7,
  };
  const linked = {
    maintenance_id: 'm-planned', kind: 'repair', status: 'planned', scheduled_date: null,
    performed_date: null, cost_usd: null, notes: null,
  };
  let referenceVisible = true;
  await page.route(url => url.pathname === maintenance, route => route.fulfill({
    json: [record, referenceVisible ? { ...linked, inspection_reference: reference } : linked],
  }));

  await page.goto('/ops/equipment');
  const row = page.getByRole('row').filter({ hasText: equipment.name });
  await expect(row).toBeVisible();
  const toggle = row.getByRole('button', { name: equipment.name, exact: true });
  await expect(toggle).toBeVisible();
  await toggle.focus();
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Tab');
  await expect(toggle).toBeFocused();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');

  const request = page.waitForRequest(req => new URL(req.url()).pathname === maintenance && req.method() === 'GET');
  await page.keyboard.press('Enter');
  await request;
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  const notes = page.getByText(record.notes, { exact: true });
  await expect(notes).toBeVisible();
  await expect(page.getByText('$3.75', { exact: true })).toBeVisible();
  const evidence = page.getByTestId('maintenance-inspection-reference');
  await expect(evidence).toContainText(reference.field_id);
  await expect(evidence).toContainText(reference.task_id);
  await expect(evidence).toContainText(reference.digest);
  await expect(evidence).toContainText('لا يُعدّ إثبات تنفيذ الصيانة');

  await page.keyboard.press('Space');
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(notes).toHaveCount(0);
  referenceVisible = false;
  const reread = page.waitForRequest(req => new URL(req.url()).pathname === maintenance && req.method() === 'GET');
  await row.getByRole('cell').last().click();
  await reread;
  await expect(notes).toBeVisible();
  await expect(evidence).toHaveCount(0);
  await toggle.click();
  await expect(notes).toHaveCount(0);
});

test('Farm180 keeps an unsaved maintenance draft bound to the selected pump', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  const assets = [
    { equipment_id: 'farm180-pump-a', name: 'مضخة المحور أ', type: 'pump', status: 'active', operating_hours: 18, purchase_date: null },
    { equipment_id: 'farm180-pump-b', name: 'مضخة المحور ب', type: 'pump', status: 'active', operating_hours: 27, purchase_date: null },
  ];
  await page.route(url => url.pathname === '/api/v1/equipment', route => {
    const wantsSummary = new URL(route.request().url()).searchParams.get('summary') === 'true';
    return route.fulfill({ json: wantsSummary ? {
      assets, intelligence: {
        schema_version: 'equipment_intelligence.v2', readiness: 'unknown', total_assets: 2,
        unavailable: 0, assessment_coverage: 0, service_due: 0, service_not_due: 0,
        service_not_evaluated: 2,
        assessments: assets.map(asset => ({
          asset_id: asset.equipment_id, status: 'not_evaluated', basis: null,
          constraints: ['maintenance_policy_missing'],
        })),
      },
    } : assets });
  });
  const writes: { path: string; body: unknown }[] = [];
  await page.route(url => /^\/api\/v1\/equipment\/farm180-pump-[ab]\/maintenance$/.test(url.pathname), route => {
    if (route.request().method() === 'POST') {
      writes.push({ path: new URL(route.request().url()).pathname, body: route.request().postDataJSON() });
      return route.fulfill({ status: 201, json: { maintenance_id: 'synthetic-plan-b', message_ar: 'سُجّلت الصيانة' } });
    }
    return route.fulfill({ json: [] });
  });

  await page.goto('/ops/equipment');
  const pumpA = page.getByRole('button', { name: assets[0].name, exact: true });
  const pumpB = page.getByRole('button', { name: assets[1].name, exact: true });
  const openForm = page.getByRole('button', { name: 'تسجيل صيانة', exact: true });
  const save = page.getByRole('button', { name: 'حفظ الصيانة', exact: true });
  const cost = page.getByLabel('التكلفة (USD)', { exact: true });
  await pumpA.click();
  await openForm.click();
  await cost.fill('37.50');
  const draft = page.locator('form').filter({ has: cost });
  await draft.getByLabel('ملاحظات', { exact: true }).fill('draft for pivot A');
  await draft.getByLabel('النوع', { exact: false }).selectOption('breakdown');
  await expect(cost).toHaveValue('37.50');

  // Change assets without closing the details panel: the draft must be discarded.
  await pumpB.click();
  await expect(pumpB).toHaveAttribute('aria-expanded', 'true');
  await expect(pumpA).toHaveAttribute('aria-expanded', 'false');
  await expect(save).toHaveCount(0);
  expect(writes).toEqual([]);

  await openForm.click();
  await expect(cost).toHaveValue('');
  await expect(draft.getByLabel('ملاحظات', { exact: true })).toHaveValue('');
  await expect(draft.getByLabel('النوع', { exact: false })).toHaveValue('scheduled');
  await cost.fill('12.25');
  await save.click();
  await expect.poll(() => writes).toEqual([{
    path: '/api/v1/equipment/farm180-pump-b/maintenance',
    // No day of execution was given, so the form says plainly that the work is still to do.
    body: { kind: 'scheduled', status: 'planned', cost_usd: 12.25 },
  }]);
});
