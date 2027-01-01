import { expect, test } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';

const baseItem = { category: 'seed', unit: 'kg', reorder_level: 5 };

test('inventory shows separate batch quantities and preserves comparable and legacy stock', async ({ page }) => {
  await seedAuthAndRoutes(page, 'viewer');
  await page.route(url => url.pathname === '/api/v1/inventory/items', route => {
    expect(new URL(route.request().url()).searchParams.get('unit_breakdown')).toBe('true');
    return route.fulfill({ json: [
      { ...baseItem, item_id: 'mixed', name: 'صنف متعدد الوحدات', total_quantity: null, low_stock: null,
        quantities_by_unit: [{ unit: 'kg', quantity: 2 }, { unit: 'L', quantity: 1.25 }, { unit: null, quantity: 0.0001 }] },
      { ...baseItem, item_id: 'empty', name: 'صنف بلا دفعات', total_quantity: 0, low_stock: true, quantities_by_unit: [] },
      { ...baseItem, item_id: 'known', name: 'صنف بوحدة واحدة', total_quantity: 6, low_stock: false,
        quantities_by_unit: [{ unit: 'kg', quantity: 6 }] },
      { ...baseItem, item_id: 'legacy', name: 'صنف من خادم أقدم', total_quantity: 8, low_stock: false },
    ] });
  });
  await page.route(url => url.pathname === '/api/v1/inventory/expiring', route => route.fulfill({ json: [] }));
  await page.goto('/ops/inventory');
  const mixed = page.getByRole('row').filter({ hasText: 'صنف متعدد الوحدات' });
  await expect(mixed.getByRole('cell', { name: '2 kg · 1.25 L · 0.0001 وحدة غير محددة', exact: true })).toBeVisible();
  await expect(mixed.getByText('تعذّر تقييم حدّ الطلب')).toBeVisible();
  await expect(mixed.getByText('مخزون منخفض')).toHaveCount(0);
  for (const [item, amount] of [['صنف بلا دفعات', '0'], ['صنف بوحدة واحدة', '6'], ['صنف من خادم أقدم', '8']]) {
    const row = page.getByRole('row').filter({ hasText: item });
    await expect(row.getByRole('cell', { name: amount, exact: true })).toBeVisible();
    await expect(row.getByRole('cell', { name: 'kg', exact: true })).toBeVisible();
    await expect(row.getByText('مخزون منخفض')).toHaveCount(amount === '0' ? 1 : 0);
  }
});

test('the Arabic category choices submit the inventory API enum', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  await page.route(url => url.pathname === '/api/v1/inventory/items', route =>
    route.request().method() === 'POST'
      ? route.fulfill({ status: 201, json: { item_id: 'seed-test' } })
      : route.fulfill({ json: [] }));
  await page.goto('/ops/inventory');
  await page.getByRole('button', { name: 'إضافة صنف', exact: true }).click();
  const form = page.getByRole('dialog');
  const select = form.getByRole('combobox', { name: /الفئة/ });
  const categories = [
    ['أسمدة', 'fertilizer'], ['مبيدات', 'pesticide'], ['بذور', 'seed'],
    ['قطع غيار', 'spare_part'], ['أخرى', 'other'],
  ];
  for (const [label, value] of categories) {
    await expect(select.getByRole('option', { name: label, exact: true })).toHaveAttribute('value', value);
  }
  await select.selectOption({ label: 'بذور' });
  await form.getByPlaceholder('مثال: يوريا 46%').fill('بذور الاختبار');
  const posted = page.waitForRequest(req => req.method() === 'POST' && new URL(req.url()).pathname === '/api/v1/inventory/items');
  await form.getByRole('button', { name: 'حفظ الصنف' }).click();
  expect((await posted).postDataJSON()).toMatchObject({ category: 'seed', name: 'بذور الاختبار' });
  await expect(form).toHaveCount(0);
});

test('pesticide labels carry explicit concentration units and require traceable receipts', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  const items = '/api/v1/inventory/items';
  const batches = `${items}/pest-test/batches`;
  const composition = {
    formulation: 'SC',
    active_ingredients: [
      { name: 'Alpha', concentration: 12.5, unit: 'g/L' },
      { name: 'Beta', concentration: 4, unit: '% w/v' },
    ],
  };
  await page.route(url => url.pathname === items, route =>
    route.request().method() === 'POST'
      ? route.fulfill({ status: 201, json: { item_id: 'pest-test' } })
      : route.fulfill({ json: [
        { item_id: 'pest-test', name: 'مبيد تجريبي', category: 'pesticide', composition, unit: 'L', total_quantity: 0 },
      ] }));
  await page.route(url => url.pathname === batches, route => route.fulfill({ status: 201, json: {} }));
  await page.route(url => url.pathname === '/api/v1/inventory/expiring', route => route.fulfill({ json: [] }));
  await page.goto('/ops/inventory');
  await page.getByRole('button', { name: 'إضافة صنف', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('combobox', { name: /الفئة/ }).selectOption('pesticide');
  await dialog.getByLabel(/الاسم/).fill('مبيد تجريبي');
  const save = dialog.getByRole('button', { name: 'حفظ الصنف' });
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/صيغة المستحضر/).fill(' SC ');
  await dialog.getByLabel(/المادة الفعالة 1/).fill(' Alpha ');
  await dialog.getByLabel(/^التركيز 1/).fill('12.5');
  await dialog.getByLabel(/وحدة التركيز 1/).selectOption('g/L');
  await dialog.getByRole('button', { name: 'إضافة مادة فعالة' }).click();
  await dialog.getByLabel(/المادة الفعالة 2/).fill('alpha');
  await dialog.getByLabel(/^التركيز 2/).fill('4');
  await dialog.getByLabel(/وحدة التركيز 2/).selectOption('% w/v');
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/المادة الفعالة 2/).fill('Beta');
  await dialog.getByLabel(/حدّ إعادة الطلب/).fill('-1');
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/حدّ إعادة الطلب/).fill('0');
  const itemPost = page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname === items);
  await save.click();
  expect((await itemPost).postDataJSON()).toMatchObject({ category: 'pesticide', composition, reorder_level: 0 });
  await expect(dialog).toHaveCount(0);

  await page.getByRole('button', { name: 'إضافة دفعة' }).click();
  const receive = dialog.getByRole('button', { name: 'حفظ الدفعة' });
  await dialog.getByLabel(/الكميّة/).fill('3');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/رمز الدفعة/).fill(' X-1 ');
  await dialog.getByLabel(/المورّد/).fill(' مورد ');
  await dialog.getByLabel(/تاريخ الإنتاج/).fill('2026-01-01');
  await dialog.getByLabel(/تاريخ الانتهاء/).fill('2026-12-31');
  await dialog.getByLabel(/تاريخ الاستلام/).fill('2025-12-31');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/تاريخ الاستلام/).fill('2026-01-02');
  const batchPost = page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname === batches);
  await receive.click();
  expect((await batchPost).postDataJSON()).toEqual({
    quantity: 3, unit: 'L', batch_code: 'X-1', supplier: 'مورد',
    production_date: '2026-01-01', received_at: '2026-01-02', expiry_date: '2026-12-31',
  });
  await expect(dialog).toHaveCount(0);
});
