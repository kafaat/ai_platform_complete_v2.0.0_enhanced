import { describe, expect, it } from 'vitest';
import { calibrationErrorAr } from './calibration';

const refused = (detail: unknown) => ({ response: { data: { detail } } });

describe('calibrationErrorAr', () => {
  it('says why an outcome without a stored prediction is not reviewed', () => {
    expect(calibrationErrorAr(refused('review_requires_prediction_from_the_decision')))
      .toContain('لم يأتِ من القرار المحفوظ');
  });

  it('leaves an unknown code to the general message', () => {
    expect(calibrationErrorAr(refused('something_else'))).toBeNull();
    expect(calibrationErrorAr(refused({ code: 'x' }))).toBeNull();
  });
});
