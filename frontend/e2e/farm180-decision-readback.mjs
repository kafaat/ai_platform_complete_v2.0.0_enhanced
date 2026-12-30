// Run only through test_farm180_browser_readback.py. JWTs stay in the local process pipe.
import assert from 'node:assert/strict';
import console from 'node:console';
import process from 'node:process';
import { createInterface } from 'node:readline';
import { chromium } from '@playwright/test';
import { createServer } from 'vite';

const input = createInterface({input: process.stdin})[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const seed = await read();
const vite = await createServer({
  optimizeDeps: {include: ['react','react-dom/client']},
  logLevel: 'error', configFile: false, esbuild: {jsx: 'automatic'},
  server: {port: 0, host: '127.0.0.1', hmr: false, proxy: {'/api': seed.gateway}},
  plugins: [{name:'isolated-history',
    resolveId(id) { if (id === '/history-runtime.js') return id; },
    load(id) { if (id === '/history-runtime.js') return "import * as React from 'react'; import * as Client from 'react-dom/client'; export {React, Client}"; },
    configureServer(server) {
    server.middlewares.use('/history-fixture', (_req, res) => {
      res.setHeader('Content-Type', 'text/html');
      res.end('<!doctype html><main id="history"></main>');
    });
  }}],
});
await vite.listen();
const browser = await chromium.launch({executablePath: process.env.CHROMIUM_BINARY, headless:true});
const base = 'http://127.0.0.1:' + vite.httpServer.address().port;
async function open(identity, hidden = false) {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(base + '/history-fixture');
  const count = await page.evaluate(async ({identity, field, season}) => {
    const {user, token, tenantId} = identity;
    const {STORAGE_KEYS} = await import('/src/lib/authStorage.ts');
    globalThis.sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
    globalThis.sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
    globalThis.sessionStorage.setItem(STORAGE_KEYS.tenantId, tenantId);
    const {useAuthStore} = await import('/src/hooks/useAuth.ts');
    useAuthStore.setState({user, token, tenantId, isAuthenticated:true, isDemoMode:false});
    const {loadIrrigationCandidates} = await import('/src/services/api/decisionPlanHistory.ts');
    const {PlanRecord} = await import('/src/components/approvals/DecisionPlanHistory.tsx');
    const {React, Client} = await import('/history-runtime.js');
    const root = Client.createRoot(globalThis.document.getElementById('history'));
    const reload = async () => {
      const rows = await loadIrrigationCandidates(field, season);
      if (rows.length) root.render(React.createElement(PlanRecord, {candidate:rows[0], reload}));
      return rows.length;
    };
    return reload();
  }, {identity,field:seed.field,season:seed.season});
  assert.equal(count, hidden ? 0 : 1);
  return page;
}
try {
  for (const identity of seed.denied) await (await open(identity, true)).close();
  const first = await open(seed.actors[0]);
  await first.getByText('إنشاء خطة مهمة بشرية فقط').click();
  await first.getByLabel('سبب تفويض هذه الخطة').fill('Reviewed weather and resource references in the local scenario');
  await first.getByText('حفظ التفويض فقط').click();
  let queued;
  let writes = 0;
  await first.route('**/execute', async route => {
    writes++;
    const result = await route.fetch();
    assert.equal(result.status(), 200);
    queued = await result.json();
    await route.abort('connectionreset'); // response lost after commit
  });
  await first.getByText(/طلب مهمة بشرية من/).click();
  await first.getByText(/طلب محفوظ .*queued/).waitFor();
  assert.equal(writes, 1);
  assert.equal(queued.state, 'queued');
  const rid = queued.execution_request_id;
  assert.ok((await first.locator('main').innerText()).includes(rid));
  await first.close();
  const restored = await open(seed.actors[1]);
  await restored.getByText(rid, {exact:false}).first().waitFor();
  assert.equal(await restored.getByText(/طلب مهمة بشرية من/).count(), 0);
  await restored.close();
  console.log(JSON.stringify({rid}));
  const {receipt, attempt} = await read();
  const final = await open(seed.actors[1]);
  await final.getByText('إيصال مطابق ' + receipt).waitFor();
  await final.getByText('محاولة التسليم ' + attempt).waitFor();
  await final.locator('[name=state]').selectOption('verified_success');
  await final.locator('[name=snapshot]').fill('field-report-' + rid);
  await final.locator('[name=measurement]').fill('water');
  await final.locator('[name=observed_value]').fill('2.5');
  await final.locator('[name=unit]').fill('mm');
  await final.getByText('تثبيت النتيجة الميدانية').click();
  await final.locator('[name=model]').fill(seed.model);
  await final.getByText('إسناد النتيجة دون تدريب').click();
  await final.getByText(/إسناد التعلّم .*النموذج/).waitFor();
  const reopened = await open(seed.actors[0]);
  await reopened.getByText(/إسناد التعلّم .*النموذج/).waitFor();
  console.log(JSON.stringify({text:await reopened.locator('main').innerText()}));
} finally {
  await browser.close();
  await vite.close();
  process.stdin.destroy();
}
