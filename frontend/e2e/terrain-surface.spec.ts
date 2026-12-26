// سطح التضاريس على WebGL2 حقيقيّ (SwiftShader): يُرسَم، ويدور، ويتبدّل مع الحقل، ويعود بعد فقد السياق.
// البيانات اصطناعيّة في طبقة HTTP. لا يقيس مطابقة البكسل على بطاقة رسوم حقيقيّة.
import { test, expect, type Page } from '@playwright/test';
import { seedAuthAndRoutes } from './support/seed';
import { FIELDS } from './fixtures/fields';
import { expectReadableText } from './support/readability';

const [FIRST, SECOND, THIRD] = FIELDS.map((field) => field.field_id);
const hill = (base: number, holes = false) => Array.from({ length: 24 }, (_, y) =>
  Array.from({ length: 30 }, (_, x) => holes && x < 15 ? null
    : base + 40 * Math.exp(-((x - 20) ** 2 + (y - 8) ** 2) / 30) + y));

function terrain(id: string) {
  if (id === THIRD) return { field_id: id, dem_auto_fill: { computed: { field_id: id, computed: false, source: 'dem-not-configured' } } };
  const rows_m = id === FIRST ? hill(1200) : hill(300, true);
  return {
    field_id: id,
    terrain_preview: { field_id: id, surface: { rows_m, dx_m: 30, dy_m: 30,
      ...(id === FIRST ? { vertical_unit: 'm', block: [1, 1], left_out: [0, 0] } : { vertical_unit: null, block: [3, 2], left_out: [2, 1] }) },
    source: { vertical_datum: 'EGM2008' } },
    dem_auto_fill: { computed: { field_id: id, computed: true, source: 'dem', elevation_m: { min: 1, max: 9, mean: 5 } } },
  };
}

const canvas = (page: Page) => page.getByRole('img', { name: 'شبكة ارتفاعات الحقل' });

// ما يراه المستخدم: لقطة الرسم نفسه، لا قراءة من ذاكرة السياق (تُمحى بعد العرض).
async function picture(page: Page) {
  const shot = await canvas(page).screenshot();
  return page.evaluate(async (data) => {
    const image = await createImageBitmap(await (await fetch(`data:image/png;base64,${data}`)).blob());
    const board = new OffscreenCanvas(image.width, image.height).getContext('2d')!;
    board.drawImage(image, 0, 0);
    const { data: px } = board.getImageData(0, 0, image.width, image.height);
    let drawn = 0, high = 0, hash = 1;
    for (let i = 0; i < px.length; i += 4) {
      if (Math.abs(px[i + 1] - px[1]) > 40) drawn += 1;
      if (px[i] > 120 && px[i] > px[i + 1] && px[i + 1] > px[i + 2]) high += 1;
      hash = Math.imul(hash ^ (px[i] + 256 * px[i + 1] + 65536 * px[i + 2]), 16777619);
    }
    return { share: drawn / (px.length / 4), high, hash };
  }, shot.toString('base64'));
}

async function openTerrain(page: Page, id: string) {
  await page.goto('/fields/map-center', { waitUntil: 'domcontentloaded' });
  await page.getByTestId(`field-${id}`).first().click();
  await page.getByTestId('btn-mode-3d').click();
}

test.beforeEach(async ({ page }) => {
  await seedAuthAndRoutes(page);
  await page.route((url) => /\/api\/v1\/fields\/[^/]+\/terrain$/.test(url.pathname), (route) => {
    const url = new URL(route.request().url());
    expect(url.searchParams.get('include_surface')).toBe('true');
    return route.fulfill({ json: terrain(url.pathname.split('/')[4]) });
  });
});

test('السطح يُرسَم ويدور ويعود إلى ما كان @gating', async ({ page }) => {
  await openTerrain(page, FIRST);
  await expectReadableText(page.getByText(/المرجع EGM2008/));
  await expectReadableText(page.getByText('الدوران', { exact: true }));
  await expectReadableText(page.getByText(/الفراغات بلا قياس/));
  const first = await picture(page);
  expect(first.share).toBeGreaterThan(0.1);
  await page.getByLabel('الدوران').fill('50');
  expect((await picture(page)).hash).not.toBe(first.hash);
  await page.getByLabel('الدوران').fill('-28');
  expect((await picture(page)).hash).toBe(first.hash);
  await page.getByLabel('الميل').fill('90');
  expect((await picture(page)).hash).not.toBe(first.hash);
});

test('حقلٌ آخر يعرض سطحه وفجواته، وحقلٌ بلا نموذج لا يعرض مشهداً @gating', async ({ page }) => {
  await openTerrain(page, FIRST);
  await expect(page.getByText(/الارتفاع من 1200\.0/)).toBeVisible();
  await page.getByLabel('الدوران').fill('0');
  const whole = await picture(page);
  await expect(page.getByText(/من خلايا النموذج/)).toHaveCount(0);
  await expect(page.getByText(/خارج الرسم على الحافّة/)).toHaveCount(0);
  await expect(page.getByText('تجربة خط الرؤية على التضاريس')).toBeVisible();
  await page.getByTestId(`field-${SECOND}`).first().click();
  // نموذجٌ أدقّ من الرسم ولا يعلن وحدته: يُقال ذلك تحت السطح، ولا يُحكَم على الرؤية.
  await expectReadableText(page.getByText(/متوسّطات الارتفاع من 300\./));
  await expectReadableText(page.getByText(/متوسّط 3×2 من خلايا النموذج/));
  await expectReadableText(page.getByText(/2 من صفوف الجنوب و1 من أعمدة الشرق/));
  await expectReadableText(page.getByText(/لا يعلن النموذج وحدة ارتفاعه/));
  await expect(page.getByText('تجربة خط الرؤية على التضاريس')).toHaveCount(0);
  await expect(page.getByText(/الارتفاع من 1200/)).toHaveCount(0);
  await expect(page.getByLabel('الدوران')).toHaveValue('-28');
  await page.getByLabel('الدوران').fill('0');
  const half = await picture(page);
  expect(half.share).toBeGreaterThan(0.02);
  expect(half.share).toBeLessThan(0.75 * whole.share);
  // العودة إلى حقلٍ جوابُه محفوظ: سطحُه هو، بزاويته الابتدائيّة لا بزاوية ما قبله.
  await page.getByTestId(`field-${FIRST}`).first().click();
  await expect(page.getByText(/الارتفاع من 1200\.0/)).toBeVisible();
  await expect(page.getByLabel('الدوران')).toHaveValue('-28');
  await page.getByTestId(`field-${THIRD}`).first().click();
  await expect(page.getByText(/غير مُهيّأ بعد على الخادم/)).toBeVisible();
  await expect(canvas(page)).toHaveCount(0);
});

test('القريب المرتفع يحجب ما خلفه من الجهتين @gating', async ({ page }) => {
  const rows_m = Array.from({ length: 24 }, (_, y) => Array.from({ length: 30 }, () => 1200 + Math.max(0, 300 - 100 * Math.abs(y - 3))));
  await page.route(/\/terrain\?/, (route) => route.fulfill({ json: {
    ...terrain(FIRST), terrain_preview: { field_id: FIRST, surface: { rows_m, dx_m: 30, dy_m: 30 } } } }));
  await openTerrain(page, FIRST);
  await expect(page.getByText(/المرجع غير محدّد/)).toBeVisible();
  await page.getByLabel('الميل').fill('20');
  await page.getByLabel('الدوران').fill('0');
  const south = await picture(page);
  await page.getByLabel('الدوران').fill('180');
  const north = await picture(page);
  expect(south.high).toBeGreaterThan(500);
  expect(north.high / south.high).toBeGreaterThan(0.95);
});

test('فقد سياق الرسم يُعلَن ثمّ يعود السطح كما كان @gating', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await openTerrain(page, FIRST);
  await expect(page.getByText(/المرجع EGM2008/)).toBeVisible();
  const before = await picture(page);
  await canvas(page).evaluate((element) => {
    const lose = (element as HTMLCanvasElement).getContext('webgl2')!.getExtension('WEBGL_lose_context')!;
    (window as unknown as { back: () => void }).back = () => lose.restoreContext();
    lose.loseContext();
  });
  await expect(page.getByText(/تعذّر رسم السطح/)).toBeVisible();
  await page.evaluate(() => (window as unknown as { back: () => void }).back());
  await expect(page.getByText(/المرجع EGM2008/)).toBeVisible();
  expect((await picture(page)).hash).toBe(before.hash);
  expect(errors).toEqual([]);
});

test('العرض الضيّق يبقي السطح ومقطع الرؤية داخل الشاشة @gating', async ({ page }) => {
  await openTerrain(page, FIRST);
  await expect(page.getByText(/المرجع EGM2008/)).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByText('تجربة خط الرؤية على التضاريس').click();
  const verdict = page.getByTestId('terrain-sight');
  await verdict.scrollIntoViewIfNeeded();
  await expect(verdict).toBeInViewport();
  await expectReadableText(verdict);
  await expectReadableText(page.getByText(/لا تعتمد عليه لتوجيه طائرة/));
  await page.getByLabel('الصف من الشمال').fill('23'); // صفٌّ بعيدٌ عن التلّ
  await expect(verdict).toContainText('مفتوح');
  await page.getByLabel('ارتفاع الحاجز').fill('30');
  await expect(verdict).toContainText('محجوب');
  const box = (await canvas(page).boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  expect((await picture(page)).share).toBeGreaterThan(0.1);
});

test.describe('باللمس', () => {
  test.use({ hasTouch: true, isMobile: true });
  for (const [width, height] of [[360, 800], [844, 390], [320, 640]] as const) {
    test(`السطح يُدار ومقطع الرؤية يُجرَّب بالإصبع على ${width}×${height} @gating`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await page.goto('/fields/map-center', { waitUntil: 'domcontentloaded' });
      await page.getByTestId(`field-${FIRST}`).first().tap();
      const options = page.getByRole('button', { name: 'خيارات الخريطة' });
      if (await options.isVisible()) await options.tap();
      await page.getByTestId('btn-mode-3d').tap();
      await expect(page.getByText(/المرجع EGM2008/)).toBeVisible();
      const press = async (target: ReturnType<Page['getByLabel']>, share = 0.5) => {
        await target.scrollIntoViewIfNeeded();
        const box = (await target.boundingBox())!;
        await target.tap({ position: { x: box.width * share, y: box.height / 2 } });
      };
      const before = await picture(page);
      const turn = page.getByRole('slider').first();
      const from = await turn.inputValue();
      await press(turn, 0.85);
      expect(await turn.inputValue()).not.toBe(from);
      expect((await picture(page)).hash).not.toBe(before.hash);
      await press(page.getByText('تجربة خط الرؤية على التضاريس'));
      const verdict = page.getByTestId('terrain-sight');
      await press(page.getByLabel('الصف من الشمال'), 0.95); // صفٌّ بعيدٌ عن التلّ
      await expect(verdict).toContainText('مفتوح');
      await press(page.getByLabel('ارتفاع الحاجز'), 0.4);
      await expect(verdict).toContainText('محجوب');
      const box = (await canvas(page).boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
    });
  }

  test('تدوير الهاتف يبقي المشهد كما وُضع @gating', async ({ page }) => {
    await page.setViewportSize({ width: 360, height: 800 });
    await page.goto('/fields/map-center', { waitUntil: 'domcontentloaded' });
    await page.getByTestId(`field-${FIRST}`).first().tap();
    await page.getByRole('button', { name: 'خيارات الخريطة' }).tap();
    await page.getByTestId('btn-mode-3d').tap();
    await page.getByText('تجربة خط الرؤية على التضاريس').tap();
    await page.getByRole('slider').first().fill('144');
    await page.getByLabel('الصف من الشمال').fill('23');
    await page.getByLabel('ارتفاع الحاجز').fill('17');
    const verdict = page.getByTestId('terrain-sight');
    await expect(verdict).toContainText('محجوب');
    const said = await verdict.textContent();
    for (const [width, height] of [[800, 360], [360, 800]] as const) {
      await page.setViewportSize({ width, height });
      await expect(page.getByRole('slider').first()).toHaveValue('144');
      await expect(page.getByLabel('ارتفاع الحاجز')).toHaveValue('17');
      expect(await verdict.textContent()).toBe(said);
      const box = (await canvas(page).boundingBox())!;
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
      expect((await picture(page)).share).toBeGreaterThan(0.1);
    }
  });
});

test('الجهاز المختار يُعلَّم على السطح ويختفي خلف المرتفع، ومن لا موقع له لا يُعلَّم @gating', async ({ page }) => {
  const rows_m = Array.from({ length: 24 }, (_, y) => Array.from({ length: 30 }, () => 1200 + Math.max(0, 300 - 100 * Math.abs(y - 12))));
  const lonlat = { first: [44, 15], east: [0.0003, 0], south: [0, -0.0003] };
  await page.route(/\/terrain\?/, (route) => route.fulfill({ json: { ...terrain(FIRST), terrain_preview: {
    field_id: FIRST, surface: { rows_m, dx_m: 30, dy_m: 30, vertical_unit: 'm', lonlat } } } }));
  const device = (device_id: string, over = {}) => (
    { device_id, field_id: FIRST, name: `صمّام ${device_id}`, type: 'actuator', online: true, last_seen_at: null, ...over });
  await page.route(/\/api\/v1\/devices\?/, (route) => {
    expect(new URL(route.request().url()).searchParams.get('include_installation')).toBe('true');
    return route.fulfill({ json: [
      device('north', { installation: { lat: 15 - 5 * 0.0003, lon: 44 + 14.5 * 0.0003, height_m: 2 } }),
      device('unplaced', { installation: null, installation_refused: false }),
      device('refused', { installation: null, installation_refused: true }),
      device('elsewhere', { field_id: SECOND }),
    ] });
  });
  await openTerrain(page, FIRST);
  const choose = page.getByLabel('جهاز على السطح'), mark = page.getByRole('img', { name: 'موضع صمّام north' });
  await expect(choose.locator('option')).toHaveCount(4);
  await expect(mark).toHaveCount(0);
  await choose.selectOption('north');
  await expectReadableText(choose);
  await page.getByLabel('الدوران').fill('0');
  await page.getByLabel('الميل').fill('90');
  await expectReadableText(page.getByText(/العلامة الحمراء عند ارتفاع 2 م/));
  const [board, dot] = [(await canvas(page).boundingBox())!, (await mark.boundingBox())!];
  // منظورٌ من فوق: عرض الشبكة 870 م وطولها 690 م، والجهاز على 5 من 23 خطوةً من الشمال.
  const span = Math.hypot(870, 690, 302), unit = 1.94 * Math.min(board.width, board.height) / 2 / span;
  expect(dot.x + dot.width / 2).toBeCloseTo(board.x + board.width / 2, 0);
  expect(Math.abs(board.y + board.height / 2 - (dot.y + dot.height / 2) - (345 - 150) * unit)).toBeLessThan(2);
  await page.getByLabel('الميل').fill('10');
  await expect(page.getByText('تحجبه التضاريس من هذه الزاوية.')).toBeVisible();
  await expect(mark).toHaveCount(0);
  await page.getByLabel('الدوران').fill('180');
  await expect(mark).toBeVisible();
  await choose.selectOption('unplaced');
  await expect(page.getByText(/لا موقع تركيب مسجَّلاً له/)).toBeVisible();
  await choose.selectOption('refused');
  await expectReadableText(page.getByText(/لا يطابق هذا الحقل أو حدوده/));
  await expect(mark).toHaveCount(0);
});
