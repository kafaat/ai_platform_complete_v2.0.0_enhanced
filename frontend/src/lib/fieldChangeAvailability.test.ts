import { describe, expect, it } from 'vitest';
import { changeThresholdNote, unavailableFieldChangeMessage } from './fieldChangeAvailability';

describe('field-change availability message (raster → UI truth)', () => {
  it('distinguishes true COG imagery from an unassessable comparison', () => {
    const message = unavailableFieldChangeMessage({
      available: false, real_data: true, status: 'not_assessable',
      reason_codes: ['no_common_valid_pixels'],
    });
    expect(message).toContain('لا توجد بكسلات صالحة مشتركة');
    expect(message).not.toContain('لا توجد بيانات COG');
  });

  it('does not invent COG imagery when either date is missing', () => {
    expect(unavailableFieldChangeMessage({ available: false, real_data: false }))
      .toContain('لا توجد بيانات COG');
  });

  it('preserves authoritative refusal notes from raster-service', () => {
    expect(unavailableFieldChangeMessage({
      available: false, real_data: false, note: 'change_grid_quality_gate_failed',
    })).toBe('change_grid_quality_gate_failed');
  });

  it('does not claim success when the refusal reason is not recognized', () => {
    const message = unavailableFieldChangeMessage({
      available: false, real_data: true, status: 'not_assessable',
      reason_codes: ['future_reason_code'],
    });
    expect(message).toContain('لم تتحقّق شروط تقييم التغيّر');
    expect(message).not.toContain('لا توجد بيانات COG');
  });
});

describe('who set the smallest change the map counts', () => {
  it('names the farm setting with its value, and says when it could not be read', () => {
    expect(changeThresholdNote({ slight: 0.07, slight_from: 'farm_setting' })).toContain('إعداد المزرعة (0.07)');
    const unread = changeThresholdNote({ slight: 0.05, slight_from: 'service_default_farm_value_unread' });
    expect(unread).toContain('تعذّرت قراءة إعداد المزرعة');
    expect(unread).toContain('(0.05)');
  });

  it('says nothing for the default, and shows no value that is not a number', () => {
    for (const from of ['service_default', 'request', undefined]) {
      expect(changeThresholdNote({ slight: 0.05, slight_from: from })).toBe('');
    }
    expect(changeThresholdNote(undefined)).toBe('');
    expect(changeThresholdNote({ slight: 'x', slight_from: 'farm_setting' })).not.toContain('x');
  });
});
