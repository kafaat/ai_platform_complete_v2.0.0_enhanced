import { expect, test, type Page } from '@playwright/test';
import { FIELDS } from './fixtures/fields';
import { seedAuthAndRoutes } from './support/seed';
import server from '../src/test/fixtures/uiContractP1.server.json' with { type: 'json' };

// Real browser, built app, real query/mutation observers and DTO adapters.
// Only HTTP responses and the seeded session are synthetic. These witnesses do
// not establish backend computation, login/token validation or tenant isolation.
const FIELD = FIELDS[0].field_id;
const OTHER_FIELD = FIELDS[1].field_id;
const SIMULATE = '/api/v1/simulate/what-if';
const DECISION = 'browser_closure_decision';
const OTHER_DECISION = 'browser_closure_other';
const INITIAL_TIME = Date.parse('2026-12-07T10:00:00Z');

function collectPageErrors(page: Page) {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  return errors;
}

function simulatedResult(fieldId: string, scenario: string, run: number) {
  return {
    field_id: fieldId, scenario, available: true, simulated: true,
    calibrated: false, model_role: 'screening_only', season_complete: true,
    progress_pct: 100, baseline_yield_t_ha: 2.22, action_yield_t_ha: 3.33,
    water_saved_mm: 40, recommended_action_helps: true,
    note_ar: `شاهد المتصفح من التشغيل ${run}`,
  };
}

async function openWhatIf(page: Page) {
  await seedAuthAndRoutes(page, 'owner');
  // Expert mode also mounts this unrelated POST reader. The shared seed's []
  // fallback violates its discriminated response contract (inputs is required).
  // Exercise the existing honest unavailable state instead of inventing a model
  // recommendation just to open the WOFOST controls under test.
  await page.route(/\/api\/v1\/fields\/[^/]+\/irrigation-recommendation(?:\?|$)/, async route => {
    expect(route.request().method()).toBe('POST');
    await route.fulfill({ status: 503, json: { detail: 'unrelated irrigation fixture unavailable' } });
  });
  // The separate MPC capability object requires modeled_capabilities/not_modeled
  // arrays. Its own unavailable branch also avoids the seed's invalid [] success.
  await page.route(url => url.pathname === '/api/v1/irrigation/mpc/capabilities', async route => {
    expect(route.request().method()).toBe('GET');
    await route.fulfill({ status: 503, json: { detail: 'unrelated MPC capabilities fixture unavailable' } });
  });
  await page.goto('/fields/map-center', { waitUntil: 'domcontentloaded' });
  await page.getByTestId(`field-${FIELD}`).click();
  await page.getByTestId('fieldview-mode-toggle').getByRole('button', { name: 'وضع الخبير', exact: true }).click();
  const card = page.getByTestId('gis-temporal-ops');
  await card.getByRole('button', { name: /محاكاة ماذا-لو/ }).click();
  await card.locator('#wi-lat').fill('15.35');
  await card.locator('#wi-lon').fill('44.2');
  await card.locator('#wi-crop').fill('wheat');
  await card.locator('#wi-plant').fill('2026-01-01');
  await expect(card.getByRole('button', { name: 'حاكِ', exact: true })).toBeEnabled();
  return card;
}

test('completed what-if results stay invalidated through field and scenario round trips until an explicit run', async ({ page }) => {
  const pageErrors = collectPageErrors(page);
  const calls: Array<{ field_id: string; scenario: string }> = [];
  // Install after seedAuthAndRoutes, because Playwright uses the last matching route.
  const card = await openWhatIf(page);
  await page.route(url => url.pathname.startsWith('/api/v1/simulate/'), async route => {
    expect(new URL(route.request().url()).pathname).toBe(SIMULATE);
    expect(route.request().method()).toBe('POST');
    const body = route.request().postDataJSON();
    expect(body).toMatchObject({ field_id: FIELD, scenario: 'reduce_irrigation', crop: 'wheat', planting_date: '2026-01-01' });
    calls.push(body);
    await route.fulfill({ json: simulatedResult(body.field_id, body.scenario, calls.length) });
  });
  await card.getByRole('button', { name: 'حاكِ', exact: true }).click();
  await expect(card.getByText('شاهد المتصفح من التشغيل 1', { exact: true })).toBeVisible();
  expect(calls).toHaveLength(1);

  await page.getByTestId(`field-${OTHER_FIELD}`).click();
  await expect(card.getByText('شاهد المتصفح من التشغيل 1', { exact: true })).toHaveCount(0);
  await page.getByTestId(`field-${FIELD}`).click();
  await expect(card.getByText('شاهد المتصفح من التشغيل 1', { exact: true })).toHaveCount(0);
  expect(calls).toHaveLength(1);

  await card.getByRole('button', { name: 'حاكِ', exact: true }).click();
  await expect(card.getByText('شاهد المتصفح من التشغيل 2', { exact: true })).toBeVisible();
  await card.locator('#wi-scn').selectOption('no_irrigation');
  await expect(card.getByText('شاهد المتصفح من التشغيل 2', { exact: true })).toHaveCount(0);
  await card.locator('#wi-scn').selectOption('reduce_irrigation');
  await expect(card.getByText('شاهد المتصفح من التشغيل 2', { exact: true })).toHaveCount(0);
  expect(calls).toHaveLength(2);

  await card.getByRole('button', { name: 'حاكِ', exact: true }).click();
  await expect(card.getByText('شاهد المتصفح من التشغيل 3', { exact: true })).toBeVisible();
  expect(calls).toHaveLength(3);
  expect(pageErrors).toEqual([]);
});

test('a pending what-if response cannot revive after a scenario round trip or overwrite the next explicit run', async ({ page }) => {
  const pageErrors = collectPageErrors(page);
  const card = await openWhatIf(page);
  let releaseFirst!: () => void;
  const firstGate = new Promise<void>(resolve => { releaseFirst = resolve; });
  let calls = 0;
  await page.route(url => url.pathname.startsWith('/api/v1/simulate/'), async route => {
    expect(new URL(route.request().url()).pathname).toBe(SIMULATE);
    expect(route.request().method()).toBe('POST');
    const body = route.request().postDataJSON();
    expect(body).toMatchObject({ field_id: FIELD, scenario: 'reduce_irrigation' });
    const run = ++calls;
    if (run === 1) await firstGate;
    await route.fulfill({ json: simulatedResult(body.field_id, body.scenario, run) });
  });
  try {
    await card.getByRole('button', { name: 'حاكِ', exact: true }).click();
    await expect.poll(() => calls).toBe(1);
    await card.locator('#wi-scn').selectOption('no_irrigation');
    await card.locator('#wi-scn').selectOption('reduce_irrigation');
    // The old request must no longer own the current observer's pending state.
    await expect(card.getByRole('button', { name: 'حاكِ', exact: true })).toBeEnabled();
    expect(calls).toBe(1);
    await expect(card.getByText('شاهد المتصفح من التشغيل 1', { exact: true })).toHaveCount(0);

    await card.getByRole('button', { name: 'حاكِ', exact: true }).click();
    await expect(card.getByText('شاهد المتصفح من التشغيل 2', { exact: true })).toBeVisible();
    const lateResponse = page.waitForResponse(response => new URL(response.url()).pathname === SIMULATE);
    releaseFirst();
    await (await lateResponse).finished();
    // Two rendering frames settle browser delivery and React's queued observer update.
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await expect(card.getByText('شاهد المتصفح من التشغيل 2', { exact: true })).toBeVisible();
    await expect(card.getByText('شاهد المتصفح من التشغيل 1', { exact: true })).toHaveCount(0);
    expect(calls).toBe(2);
    expect(pageErrors).toEqual([]);
  } finally {
    releaseFirst();
  }
});

for (const status of [403, 503]) {
  test(`field readiness and completeness handle a cached 200 followed by ${status}`, async ({ page }) => {
    const pageErrors = collectPageErrors(page);
    await seedAuthAndRoutes(page, 'owner');
    // The map's workspace object has required field/layers/timeline members;
    // [] is not a valid success fixture. Its existing 503 UI is independent of
    // the readiness/completeness readers whose real transitions are measured.
    await page.route(/\/api\/v1\/fields\/[^/]+\/workspace(?:\?|$)/, async route => {
      expect(route.request().method()).toBe('GET');
      await route.fulfill({ status: 503, json: { detail: 'unrelated workspace fixture unavailable' } });
    });
    await page.clock.setFixedTime(INITIAL_TIME);
    let responseStatus = 200;
    const calls = { readiness: 0, 'data-completeness': 0 };
    await page.route(/\/api\/v1\/fields\/[^/]+\/(?:readiness|data-completeness)(?:\?|$)/, async route => {
      expect(route.request().method()).toBe('GET');
      const path = new URL(route.request().url()).pathname;
      const kind = path.endsWith('/readiness') ? 'readiness' : 'data-completeness';
      expect(path).toBe(`/api/v1/fields/${FIELD}/${kind}`);
      calls[kind] += 1;
      const data = kind === 'readiness'
        ? { field_id: FIELD, score: 73, calibrated: false, items: [{ key: 'browser_readiness', label_ar: 'تفصيل جاهزية خاص', status: 'complete' }] }
        : { field_id: FIELD, score_pct: 85, present: ['تفصيل اكتمال خاص'], missing: [], improvements_ar: [] };
      await route.fulfill({ status: responseStatus, json: responseStatus === 200 ? data : { detail: 'browser refresh witness' } });
    });
    await page.goto(`/fields/${FIELD}/workspace?tab=overview`, { waitUntil: 'domcontentloaded' });
    const readiness = page.getByRole('region', { name: 'جاهزية الحقل', exact: true });
    const completeness = page.getByRole('region', { name: 'اكتمال بيانات الحقل', exact: true });
    await expect(readiness.getByText('73', { exact: true })).toBeVisible();
    await expect(readiness.getByText('تفصيل جاهزية خاص', { exact: true })).toBeVisible();
    await expect(readiness.getByText('غير معايرة', { exact: true })).toBeVisible();
    await expect(completeness.getByText('85', { exact: true })).toBeVisible();
    await expect(completeness.getByText('تفصيل اكتمال خاص', { exact: true })).toBeVisible();
    expect(calls).toEqual({ readiness: 1, 'data-completeness': 1 });

    // Advance Date only, then use real tab navigation to remount stale queries.
    // No browser reload/query-client injection: the prior successful cache survives.
    responseStatus = status;
    await page.clock.setFixedTime(INITIAL_TIME + 61_000);
    const tabs = page.getByRole('navigation', { name: 'تبويبات مساحة عمل الحقل' });
    await tabs.getByRole('button', { name: 'الخريطة', exact: true }).click();
    await expect(readiness).toHaveCount(0);
    await tabs.getByRole('button', { name: 'نظرة عامة', exact: true }).click();
    await expect.poll(() => calls.readiness).toBeGreaterThan(1);
    await expect.poll(() => calls['data-completeness']).toBeGreaterThan(1);
    if (status === 403) {
      for (const panel of [readiness, completeness]) {
        await expect(panel.getByText('لا تملك صلاحية عرض هذه البيانات', { exact: true })).toBeVisible();
        await expect(panel.getByText(/بيانات قديمة غير محدَّثة/)).toHaveCount(0);
      }
      await expect(readiness.getByText('73', { exact: true })).toHaveCount(0);
      await expect(readiness.getByText('تفصيل جاهزية خاص', { exact: true })).toHaveCount(0);
      await expect(readiness.getByText('غير معايرة', { exact: true })).toHaveCount(0);
      await expect(completeness.getByText('85', { exact: true })).toHaveCount(0);
      await expect(completeness.getByText('تفصيل اكتمال خاص', { exact: true })).toHaveCount(0);
    } else {
      const stamp = await page.evaluate(time => new Date(time).toLocaleString('ar'), INITIAL_TIME);
      await expect(readiness.getByText('جاهزية الحقل تعمل في وضع متدهور', { exact: true })).toBeVisible();
      await expect(completeness.getByText('اكتمال البيانات تعمل في وضع متدهور', { exact: true })).toBeVisible();
      for (const panel of [readiness, completeness]) {
        const stale = panel.getByRole('status').filter({ hasText: 'بيانات قديمة غير محدَّثة' });
        await expect(stale).toBeVisible();
        await expect(stale).toContainText(stamp);
      }
      await expect(readiness.getByText('73', { exact: true })).toBeVisible();
      await expect(completeness.getByText('85', { exact: true })).toBeVisible();
    }
    expect(pageErrors).toEqual([]);
  });

  test(`Decision Studio preserves unknown policy and handles cached explanation/evidence/outcome after ${status}`, async ({ page }) => {
    const pageErrors = collectPageErrors(page);
    await seedAuthAndRoutes(page, 'owner');
    await page.clock.setFixedTime(INITIAL_TIME);
    let responseStatus = 200;
    const calls = { primary: 0, other: 0 };
    const native = server.decision_explain;
    const fixture = {
      ...native, decision_id: DECISION,
      explanation: {
        ...native.explanation,
        policy: { ...native.explanation.policy, auto: null },
        final: { ...native.explanation.final, recommended_action: 'إجراء خاص مخزّن' },
      },
      outcomes: [{ outcome_id: 'browser_outcome', stage: 'نتيجة ميدانية خاصة', metrics: {}, success: true, created_at: '2026-12-06T09:00:00Z' }],
      evidence: { source: 'دليل خاص مخزّن' },
    };
    await page.route(/\/api\/v1\/decision\//, async route => {
      expect(route.request().method()).toBe('GET');
      const path = new URL(route.request().url()).pathname;
      expect([`/api/v1/decision/${DECISION}/explain`, `/api/v1/decision/${OTHER_DECISION}/explain`]).toContain(path);
      if (path === `/api/v1/decision/${OTHER_DECISION}/explain`) {
        calls.other += 1;
        await route.fulfill({ json: { ...fixture, decision_id: OTHER_DECISION } });
      } else {
        calls.primary += 1;
        await route.fulfill({ status: responseStatus, json: responseStatus === 200 ? fixture : { detail: 'browser refresh witness' } });
      }
    });
    await page.goto('/advanced/decision-studio', { waitUntil: 'domcontentloaded' });
    const input = page.getByPlaceholder('dec_...');
    await input.fill(DECISION);
    await page.getByRole('button', { name: 'اشرح القرار', exact: true }).click();
    await expect(page.getByText('طريقة الاختيار غير مسجّلة', { exact: true })).toBeVisible();
    await expect(page.getByText('يدويّة', { exact: true })).toHaveCount(0);
    await expect(page.getByText('تلقائيّة (auto)', { exact: true })).toHaveCount(0);
    for (const text of ['إجراء خاص مخزّن', 'دليل خاص مخزّن', 'نتيجة ميدانية خاصة']) {
      await expect(page.getByText(text, { exact: true })).toBeVisible();
    }
    expect(calls).toEqual({ primary: 1, other: 0 });

    responseStatus = status;
    await page.clock.setFixedTime(INITIAL_TIME + 301_000);
    await input.fill(OTHER_DECISION);
    await page.getByRole('button', { name: 'اشرح القرار', exact: true }).click();
    await expect(page.getByText(OTHER_DECISION, { exact: true })).toBeVisible();
    await input.fill(DECISION);
    await page.getByRole('button', { name: 'اشرح القرار', exact: true }).click();
    await expect(page.getByText('تعذّر جلب شرح القرار', { exact: true })).toBeVisible();
    expect(calls).toEqual({ primary: 2, other: 1 });
    for (const text of ['إجراء خاص مخزّن', 'دليل خاص مخزّن', 'نتيجة ميدانية خاصة']) {
      if (status === 403) await expect(page.getByText(text, { exact: true })).toHaveCount(0);
      else await expect(page.getByText(text, { exact: true })).toBeVisible();
    }
    if (status === 403) {
      await expect(page.getByText('طريقة الاختيار غير مسجّلة', { exact: true })).toHaveCount(0);
      await expect(page.getByText(/بيانات قديمة غير محدَّثة/)).toHaveCount(0);
    } else {
      const stamp = await page.evaluate(time => new Date(time).toLocaleString('ar'), INITIAL_TIME);
      const stale = page.getByRole('status').filter({ hasText: 'بيانات قديمة غير محدَّثة' });
      await expect(stale).toContainText(stamp);
      await expect(page.getByText('طريقة الاختيار غير مسجّلة', { exact: true })).toBeVisible();
    }
    expect(pageErrors).toEqual([]);
  });
}
