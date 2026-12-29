import { western } from './sessionRequests';

/** Persian digits, and the direction marks a phone may paste unseen beside a number. */
const plain = (text: string) => text.replace(/[\u200e\u200f\u061c]/g, '')
  .replace(/[\u06f0-\u06f9]/g, digit => String(digit.charCodeAt(0) - 0x06f0));

/** The number in a plain text box; null when it is empty. Other text is refused, never replaced:
 *  the error's message is Arabic, for the page to show, and names the box. */
export function typedNumber(box: string, text: string): number | null {
  const typed = western(plain(text));
  if (typed === '') return null;
  const value = Number(typed);
  if (Number.isFinite(value)) return value;
  throw new Error(`${box}: «${text.trim()}» ليس رقمًا مقروءًا.`);
}

/** The same for a box that the calculation cannot do without. */
export function requiredNumber(box: string, text: string): number {
  const value = typedNumber(box, text);
  if (value === null) throw new Error(`${box}: اكتب رقمًا.`);
  return value;
}
