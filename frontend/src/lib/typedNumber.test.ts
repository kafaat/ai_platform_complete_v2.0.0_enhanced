import { describe, expect, it } from 'vitest';
import { requiredNumber, typedNumber } from './typedNumber';

describe('typedNumber', () => {
  it.each([
    ['12', 12], [' 1.5 ', 1.5], ['-3', -3], ['1e3', 1000], ['٣٫٥', 3.5], ['٣.٥', 3.5], ['۱۲', 12],
    ['\u200f12\u200e', 12], ['\u061c١٢', 12], ['0', 0], ['', null], [' \u200f ', null],
  ])('reads %j', (text, expected) => { expect(typedNumber('b', text)).toBe(expected); });

  // Whether a comma is a decimal point or groups thousands is the person's to say.
  it.each(['12x', '1,000', '3,5', '1 000', 'Infinity', '1e400', 'NaN', '--1'])('refuses %j by name', text => {
    expect(() => typedNumber('المطر', text)).toThrow(`المطر: «${text}» ليس رقمًا مقروءًا.`);
  });

  it('asks for what is needed', () => {
    expect(() => requiredNumber('المطر', ' ')).toThrow('المطر: اكتب رقمًا.');
    expect(requiredNumber('المطر', '٠')).toBe(0);
  });
});
