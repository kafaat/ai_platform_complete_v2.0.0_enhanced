import { expect, test } from '@playwright/test';
import { FIELDS } from './fixtures/fields';
import { seedAuthAndRoutes } from './support/seed';

test.use({ video: 'off' });

const [field, other] = FIELDS;
const pending = { field_id: field.field_id, task_id: 't1', task_type: 'irrigation', status: 'pending', priority: 1 };
const noise = [
  { ...pending, task_id: 'closed', status: 'completed' },
  { ...pending, field_id: other.field_id, task_id: 'elsewhere' },
];

for (const response of ['pending', 'empty', 'unavailable'] as const) {
  test(`expert operations links to the selected field with ${response} tasks`, async ({ page }) => {
    const requests: string[] = [];
    await seedAuthAndRoutes(page, 'owner');
    await page.route('**/api/**', route => {
      const url = new URL(route.request().url());
      if (url.pathname === '/api/v1/tasks') {
        const id = url.searchParams.get('field_id');
        if (id) {
          requests.push(id);
          return route.fulfill({ json: { tasks: [{ ...pending, title_ar: 'مراجعة ريّ الحقل' }] } });
        }
        return response === 'unavailable' ? route.fulfill({ status: 503, json: {} })
          : route.fulfill({ json: { tasks: response === 'pending' ? [pending, ...noise] : noise } });
      }
      return /^\/api\/v1\/(fields(\/[^/]+)?|devices|alerts|farms|weather\/(current|forecast))\/?$/.test(url.pathname) ||
        url.pathname.endsWith('.png') ? route.fallback() : route.fulfill({ status: 404, json: {} });
    });
    await page.goto('/', { waitUntil: 'domcontentloaded' });
    await page.getByTestId('field-' + field.field_id).first().click();
    await page.getByTestId('fieldview-mode-toggle').getByText('وضع الخبير').click();
    const operations = page.getByTestId('operations-center');
    const tasks = operations.getByTestId('ops-tasks');
    const deck = page.getByTestId('fieldview-insight-strip');
    await expect(tasks).toBeEnabled();
    if (response === 'unavailable') {
      await expect(tasks).toContainText('تعذّرت القراءة');
      await expect(operations).not.toContainText('0 مهمّة');
      await expect(deck).toContainText('عدد المهام غير متاح');
      await expect(deck).not.toContainText('لا توجد مهام');
    } else {
      await expect(operations).toContainText((response === 'pending' ? '1' : '0') + ' مهمّة مفتوحة');
      await expect(deck).toContainText(response === 'pending' ? '1 مهمة/عملية' : 'لا توجد مهام مفتوحة');
    }
    const shortcut = response === 'empty' ? deck.getByRole('button', { name: 'فتح المهام' }) : tasks;
    await shortcut.click();
    await expect(page).toHaveURL(new RegExp('/fields/' + field.field_id + '/workspace[?]tab=operations$'));
    await expect(page.getByText('مراجعة ريّ الحقل')).toBeVisible();
    expect(requests).toEqual([field.field_id]);
  });
}
