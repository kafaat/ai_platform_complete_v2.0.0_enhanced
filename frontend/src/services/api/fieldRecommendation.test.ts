import { afterEach, describe, expect, it, vi } from 'vitest';
import { kongApi } from './client';
import { fetchFieldRecommendations, getFieldRecommendation } from './fieldRecommendation';

const input = { field_id: 'A', crop: 'طماطم' };

describe('recommendation response contract', () => {
  afterEach(() => { vi.restoreAllMocks(); });

  it.each([
    [403, {detail: 'farm_access_denied'}, 'صلاحية'],
    [422, {detail: 'field_not_in_farm'}, 'المزرعة المحددة'],
    [422, {detail: [{msg: 'internal error'}]}, 'تحقّق من بيانات'],
    [409, {detail: 'field_context_changed'}, 'تغيّر سياق'],
    [422, {detail: 'crop_mismatch'}, 'المحصول المختار'],
    [501, {}, 'المحرّك غير متاح'],
    [503, {}, 'تعذّرت خدمة'],
    [200, {delivered: true, season_id: 'other'}, 'الموسم'],
    [200, {delivered: true, field_id: 'B'}, 'الحقل'],
    [200, {delivered: 'true'}, 'غير مكتملة'],
  ])('rejects non-agronomic reply %i %o', async (status, data, expected) => {
    const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce({ status, data });
    await expect(getFieldRecommendation(input, { seasonId: 'one' })).rejects.toThrow(expected);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('preserves an explicit agronomic refusal for display', async () => {
    const data = { delivered: false, reason_ar: 'لا توجد قياسات' };
    vi.spyOn(kongApi, 'post').mockResolvedValueOnce({status: 422, data});
    expect(await getFieldRecommendation(input)).toEqual(data);
  });

  it.each([
    ['engines_disabled', 'معطّلة'],
    ['insufficient_inputs', 'غير كافية'],
    ['engines_unavailable', 'غير متاحة'],
  ])('explains a list response with %s', async (reason, expected) => {
    vi.spyOn(kongApi, 'get').mockResolvedValueOnce({status: 503, headers: {'x-recommendation-reason': reason}});
    await expect(fetchFieldRecommendations('A')).rejects.toThrow(expected);
  });

  it('rejects a foreign list from a proxy', async () => {
    vi.spyOn(kongApi, 'get').mockResolvedValueOnce({data: {field_id: 'B', recommendations: []}});
    await expect(fetchFieldRecommendations('A')).rejects.toThrow('هوية الحقل');
  });
});
