// Run from tests_v9/test_farm_settings_browser_live_pg.py after the frontend build.
// Only settings cross the process pipe. The browser never receives database credentials.
import { chromium, expect } from '@playwright/test';
import { createServer } from 'vite';
import { createInterface } from 'node:readline';
import { resolve, sep } from 'node:path';
import { existsSync } from 'node:fs';
import { URL } from 'node:url';
import process from 'node:process';

const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const farm = await read();
const vite = await createServer({ configFile: false, server: { middlewareMode: true, hmr: false }, logLevel: 'silent' });
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_BINARY || undefined });
try {
  const { seedAuthAndRoutes } = await vite.ssrLoadModule('/e2e/support/seed.ts');
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const dist = resolve('dist');
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    const path = resolve(dist, url.pathname === '/settings' ? 'index.html' : '.' + url.pathname);
    if (url.origin !== 'http://127.0.0.1:4179' || !path.startsWith(dist + sep)) return route.abort();
    return existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404, body: '' });
  });
  await seedAuthAndRoutes(page, 'owner');
  await page.route('**/api/v1/farms', route => route.fulfill({ json: [{ farm_id: farm.id, name: 'مزرعة الاختبار' }] }));
  await page.route('**/api/v1/settings*', async route => {
    const req = route.request();
    const url = new URL(req.url());
    process.stdout.write(JSON.stringify({ method: req.method(), url: url.pathname + url.search, data: req.postDataJSON() }) + '\n');
    const reply = await read();
    await route.fulfill({ status: reply.status, json: reply.body });
  });
  const panel = page.getByRole('group', { name: farm.label, exact: true });
  const open = async () => {
    await page.goto('http://127.0.0.1:4179/settings', { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: /القيم الزراعيّة/ }).click();
    await expect(panel).toBeVisible({ timeout: 15000 });
  };
  const change = async (value, label) => {
    await panel.getByRole('button', { name: /^تعديل/ }).click();
    await panel.getByLabel(/حالة الربط/).selectOption(value);
    const save = panel.getByRole('button', { name: 'حفظ', exact: true });
    await expect(save).toBeDisabled();
    await panel.getByLabel(/من قرّرها/).fill('اعتماد المزرعة الاختبارية');
    await save.click();
    await expect(panel.getByText(label, { exact: true })).toBeVisible();
    await expect(panel.getByLabel(/حالة الربط/)).toHaveCount(0);
  };
  await open();
  await change('1', 'مفعّل');
  await open();
  await expect(panel.getByText('مفعّل', { exact: true })).toBeVisible();
  await change('0', 'متوقف');
  await open();
  await expect(panel.getByText('متوقف', { exact: true })).toBeVisible();
  await expect(page.getByRole('list', { name: 'آخر التغييرات' }).getByRole('listitem')).toHaveCount(2);
} finally {
  await browser.close();
  await vite.close();
  process.stdin.destroy();
}
