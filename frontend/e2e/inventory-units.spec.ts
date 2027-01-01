import { expect, test } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';

const supplierId = '768b843b-fbe2-4192-922a-b33ec7379757';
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
      { ...baseItem, item_id: 'tiny', name: 'رصيد ضئيل', total_quantity: 0.0001, low_stock: true },
    ] });
  });
  await page.route(url => url.pathname === '/api/v1/inventory/expiring', route => route.fulfill({ json: [] }));
  await page.goto('/ops/inventory');
  const mixed = page.getByRole('row').filter({ hasText: 'صنف متعدد الوحدات' });
  await expect(page.getByLabel(/معرّف الدفعة/)).toHaveCount(0);
  await expect(mixed.getByRole('cell', { name: '2 kg · 1.25 L · 0.0001 وحدة غير محددة', exact: true })).toBeVisible();
  await expect(mixed.getByText('تعذّر تقييم حدّ الطلب')).toBeVisible();
  await expect(mixed.getByText('مخزون منخفض')).toHaveCount(0);
  await expect(page.getByRole('row').filter({ hasText: 'رصيد ضئيل' })
    .getByRole('cell', { name: '0.0001', exact: true })).toBeVisible();
  for (const [item, amount] of [['صنف بلا دفعات', '0'], ['صنف بوحدة واحدة', '6'], ['صنف من خادم أقدم', '8']]) {
    const row = page.getByRole('row').filter({ hasText: item });
    await expect(row.getByRole('cell', { name: amount, exact: true })).toBeVisible();
    await expect(row.getByRole('cell', { name: 'kg', exact: true })).toBeVisible();
    await expect(row.getByText('مخزون منخفض')).toHaveCount(amount === '0' ? 1 : 0);
  }
});

for (const role of ['worker', 'agronomist']) {
  test(`${role} can view inventory without stock management controls`, async ({ page }) => {
    await seedAuthAndRoutes(page, role);
    await page.route(url => url.pathname === '/api/v1/inventory/items', route =>
      route.fulfill({ json: [{ ...baseItem, item_id: 'seed1', name: 'بذور القمح', total_quantity: 1 }] }));
    await page.goto('/ops/inventory');
    await expect(page.getByRole('row').filter({ hasText: 'بذور القمح' })).toBeVisible();
    await expect(page.getByRole('button', { name: /إضافة صنف|إضافة دفعة/ })).toHaveCount(0);
    await expect(page.getByLabel(/معرّف الدفعة/)).toHaveCount(0);
  });
}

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
  const reorder = form.getByLabel(/حدّ إعادة الطلب/);
  for (const invalid of ['0.0001', '100000000000']) {
    await reorder.fill(invalid);
    await expect(form.getByRole('button', { name: 'حفظ الصنف' })).toBeDisabled();
  }
  await reorder.fill('99999999999.999');
  await expect(form.getByRole('button', { name: 'حفظ الصنف' })).toBeEnabled();
  const posted = page.waitForRequest(req => req.method() === 'POST' && new URL(req.url()).pathname === '/api/v1/inventory/items');
  await form.getByRole('button', { name: 'حفظ الصنف' }).click();
  expect((await posted).postDataJSON()).toMatchObject({ category: 'seed', name: 'بذور الاختبار', reorder_level: 99999999999.999 });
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
  const firstUnit = dialog.getByLabel(/وحدة التركيز 1/);
  const secondUnit = dialog.getByLabel(/وحدة التركيز 2/);
  const secondAmount = dialog.getByLabel(/^التركيز 2/);
  await firstUnit.selectOption('% w/w');
  await secondUnit.selectOption('g/kg');
  await secondAmount.fill('875.001');
  await expect(save).toBeDisabled();
  await secondAmount.fill('875');
  await expect(save).toBeEnabled();
  await firstUnit.selectOption('% v/v');
  await secondUnit.selectOption('% v/v');
  await secondAmount.fill('87.501');
  await expect(save).toBeDisabled();
  await secondAmount.fill('87.5');
  await expect(save).toBeEnabled();
  await firstUnit.selectOption('g/L');
  await secondUnit.selectOption('% w/v');
  await secondAmount.fill('101');
  await expect(save).toBeEnabled();
  await secondAmount.fill('4');
  await dialog.getByLabel(/حدّ إعادة الطلب/).fill('-1');
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/حدّ إعادة الطلب/).fill('0');
  await dialog.getByLabel(/وحدة التركيز 1/).selectOption('g/kg');
  await dialog.getByLabel(/^التركيز 1/).fill('960');
  await dialog.getByLabel(/وحدة التركيز 2/).selectOption('% w/w');
  await expect(save).toBeEnabled();
  await dialog.getByLabel(/^التركيز 1/).fill('961');
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/وحدة التركيز 1/).selectOption('% v/v');
  await dialog.getByLabel(/وحدة التركيز 2/).selectOption('% v/v');
  await dialog.getByLabel(/^التركيز 1/).fill('97');
  await expect(save).toBeDisabled();
  await dialog.getByLabel(/^التركيز 1/).fill('12.5');
  await dialog.getByLabel(/وحدة التركيز 1/).selectOption('g/L');
  await dialog.getByLabel(/وحدة التركيز 2/).selectOption('% w/v');
  const itemPost = page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname === items);
  await save.click();
  expect((await itemPost).postDataJSON()).toMatchObject({ category: 'pesticide', composition, reorder_level: 0 });
  await expect(dialog).toHaveCount(0);

  await page.getByRole('button', { name: 'إضافة دفعة' }).click();
  const receive = dialog.getByRole('button', { name: 'حفظ الدفعة' });
  await dialog.getByLabel(/الكميّة/).fill('3');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/رمز الدفعة/).fill(' X-1 ');
  await dialog.getByLabel(/اسم المورّد/).fill(' مورد ');
  await dialog.getByLabel(/تاريخ الإنتاج/).fill('2026-01-01');
  await dialog.getByLabel(/تاريخ الانتهاء/).fill('2026-12-31');
  await dialog.getByLabel(/تاريخ الاستلام/).fill('2025-12-31');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/تاريخ الانتهاء/).fill('2099-12-31');
  await dialog.getByLabel(/تاريخ الاستلام/).fill('2099-01-01');
  await expect(receive).toBeDisabled();
  await expect(dialog.getByText('لا يمكن تسجيل استلام في المستقبل.')).toBeVisible();
  await dialog.getByLabel(/تاريخ الانتهاء/).fill('2026-12-31');
  await dialog.getByLabel(/تاريخ الاستلام/).fill('2026-01-02');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/معرّف المورّد/).fill('not-a-uuid');
  await expect(receive).toBeDisabled();
  await dialog.getByLabel(/معرّف المورّد/).fill(supplierId.toUpperCase());
  await expect(receive).toBeEnabled();
  await dialog.getByLabel(/اسم المورّد/).fill('');
  const batchPost = page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname === batches);
  await receive.click();
  expect((await batchPost).postDataJSON()).toEqual({
    quantity: 3, unit: 'L', batch_code: 'X-1', supplier_id: supplierId,
    production_date: '2026-01-01', received_at: '2026-01-02', expiry_date: '2026-12-31',
  });
  await expect(dialog).toHaveCount(0);
});

test('inventory trace follows scoped receipts and clears old results on a denied lookup', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  await page.route(url => ['/api/v1/inventory/items', '/api/v1/inventory/expiring'].includes(url.pathname),
    route => route.fulfill({ json: [] }));
  const batchId = 'batch+1/2';
  const cursor = 'opaque+page/2=';
  const seen: (string | null)[][] = [];
  await page.route(url => url.pathname === '/api/v1/farm-ledger/operations', route => {
    const params = new URL(route.request().url()).searchParams;
    const id = params.get('inventory_batch_id');
    const position = params.get('inventory_cursor');
    seen.push([id, position]);
    if (id !== batchId) return route.fulfill({ status: 403, json: { detail: 'inventory_trace_requires_inventory_manage' } });
    const second = position === cursor;
    return route.fulfill({ json: {
      source: 'retained_deduction_receipts', total: 1, truncated: !second,
      ...(!second ? { next_inventory_cursor: cursor } : {}),
      entries: [{
        operation_id: second ? 'op2' : 'op1', operation_date: '2026-12-28', operation_type: 'spray',
        batch_id: id, batch_code: 'L01', farm_id: 'farm-1', field_id: second ? 'field-B' : 'field-A',
        season_id: 'season-1', supplier: 'supplier-1', on_hold: true, deducted: '1.25', deducted_unit: 'L',
      }],
    } });
  });
  await page.goto('/ops/inventory');
  const input = page.getByLabel(/معرّف الدفعة/);
  const search = page.getByRole('button', { name: 'عرض الإيصالات' });
  await input.fill(batchId);
  await search.click();
  await expect(page.getByText(/field-A/)).toBeVisible();
  await page.getByRole('button', { name: 'الصفحة التالية' }).click();
  await expect(page.getByText(/field-B/)).toBeVisible();
  await input.fill('other');
  await expect(page.getByText(/field-B/)).toHaveCount(0);
  await search.click();
  await expect(page.getByText(/لا تملك صلاحية تتبّع الدفعات/)).toBeVisible();
  expect(seen).toEqual([[batchId, null], [batchId, cursor], ['other', null]]);
});

test('expiring batch shortcut rejects a legacy unfiltered ledger instead of showing unrelated operations', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  await page.route(url => url.pathname === '/api/v1/inventory/items', route => route.fulfill({ json: [] }));
  await page.route(url => url.pathname === '/api/v1/inventory/expiring', route => route.fulfill({ json: [
    { batch_id: 'L12', item_id: 'p1', name: 'مبيد', quantity: 0.0001, unit: 'L', expiry_date: '2027-01-22' },
  ] }));
  await page.route(url => url.pathname === '/api/v1/farm-ledger/operations', route =>
    route.fulfill({ json: { total: 1, entries: [{ field_id: 'unrelated-field' }] } }));
  await page.goto('/ops/inventory');
  await expect(page.getByRole('cell', { name: '0.0001', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'تتبّع الدفعة' }).click();
  await expect(page.getByLabel(/معرّف الدفعة/)).toHaveValue('L12');
  await expect(page.getByText(/تعذّر تحميل الإيصالات/)).toBeVisible();
  await expect(page.getByText(/unrelated-field/)).toHaveCount(0);
});


for (const role of ['worker', 'agronomist']) {
  test(`inventory stays read-only for ${role}`, async ({ page }) => {
    await seedAuthAndRoutes(page, role);
    await page.route(url => url.pathname === '/api/v1/inventory/items', route =>
      route.fulfill({ json: [{ ...baseItem, item_id: 'r', name: 'صنف للقراءة', total_quantity: 1 }] }));
    await page.route(url => url.pathname === '/api/v1/inventory/expiring', route => route.fulfill({ json: [] }));
    await page.goto('/ops/inventory');
    await expect(page.getByText('صنف للقراءة').first()).toBeVisible();
    await expect(page.getByRole('button', { name: /إضافة (صنف|دفعة)/ })).toHaveCount(0);
  });
}
test('owner reviews suppliers with retry-safe keys and uses the returned revision for revocation', async ({ page }) => {
  await seedAuthAndRoutes(page, 'owner');
  const requests: { key: string; body: unknown }[] = [];
  await page.route(url => url.pathname === '/api/v1/inventory/items', route => {
    const req = route.request();
    if (req.method() !== 'POST') return route.fulfill({ json: [] });
    const body = req.postDataJSON();
    requests.push({ key: req.headers()['idempotency-key'], body });
    if (requests.length === 1) return route.fulfill({ status: 503, json: {} });
    return route.fulfill({ json: { supplier_id: supplierId, action: body.action, revision: requests.length - 1 } });
  });
  await page.goto('/ops/inventory');
  await page.getByText('مراجعة اعتماد المورّد').click();
  await page.getByLabel(/معرّف المورّد/).fill(supplierId);
  await page.getByLabel(/رقم المراجعة الحالي/).fill('0');
  await page.getByLabel(/مرجع قرار/).fill(' R-01 ');
  const approve = page.getByRole('button', { name: 'حفظ الاعتماد' });
  await page.getByLabel(/بداية الاعتماد/).fill('2027-01-01');
  await page.getByLabel(/نهاية الاعتماد/).fill('2026-12-31');
  await expect(approve).toBeDisabled();
  await page.getByLabel(/نهاية الاعتماد/).fill('2028-01-01');
  await approve.click();
  await expect(page.getByText(/لم يتأكد حفظ المراجعة/)).toBeVisible();
  await approve.click();
  await expect(page.getByLabel(/رقم المراجعة الحالي/)).toHaveValue('1');
  expect(requests[0].key).toBeTruthy();
  expect(requests[0].body).toEqual({
    supplier_id: supplierId, action: 'approve_supplier', approval_ref: 'R-01', expected_revision: 0,
    approved_from: '2027-01-01', approved_until: '2028-01-01',
  });
  expect(requests[1]).toEqual(requests[0]);
  await page.getByLabel('إلغاء الاعتماد الحالي').check();
  await page.getByLabel(/مرجع قرار/).fill('R-02');
  await page.getByRole('button', { name: 'تأكيد إلغاء الاعتماد' }).click();
  await expect(page.getByLabel(/رقم المراجعة الحالي/)).toHaveValue('2');
  expect(requests[2].key).not.toEqual(requests[0].key);
  expect(requests[2].body).toEqual({
    supplier_id: supplierId, action: 'revoke_supplier', approval_ref: 'R-02', expected_revision: 1,
  });
});

test('manager can receive ordinary stock without a supplier but cannot review approval', async ({ page }) => {
  await seedAuthAndRoutes(page, 'manager');
  await page.route(url => url.pathname === '/api/v1/inventory/items', route =>
    route.fulfill({ json: [{ ...baseItem, item_id: 'seed1', name: 'بذور', total_quantity: 1 }] }));
  await page.goto('/ops/inventory');
  await page.getByRole('button', { name: 'إضافة دفعة' }).click();
  await expect(page.getByText('مراجعة اعتماد المورّد')).toHaveCount(0);
  const dialog = page.getByRole('dialog');
  const receive = dialog.getByRole('button', { name: 'حفظ الدفعة' });
  const quantity = dialog.getByLabel(/الكميّة/);
  for (const invalid of ['-1', '0.0001', '1e-4', '1.0000000000000001', '100000000000']) {
    await quantity.fill(invalid);
    await expect(receive).toBeDisabled();
  }
  for (const valid of ['0', '0.001', '1.0010', '1e-3', '99999999999.999']) {
    await quantity.fill(valid);
    await expect(receive).toBeEnabled();
  }
  await dialog.getByLabel(/معرّف المورّد/).fill('invalid');
  await expect(receive).toBeDisabled();
});
