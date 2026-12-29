import { western } from './sessionRequests';

/** The number in a plain text box; null when it is empty. Other text is refused, never replaced:
 *  the error's message is Arabic, for the page to show, and names the box. */
export function typedNumber(box: string, text: string): number | null {
  if (text.trim() === '') return null;
  const value = Number(western(text));
  if (Number.isFinite(value)) return value;
  throw new Error(`${box}: «${text.trim()}» ليس رقمًا مقروءًا.`);
}

/** The same for a box that the calculation cannot do without. */
export function requiredNumber(box: string, text: string): number {
  const value = typedNumber(box, text);
  if (value === null) throw new Error(`${box}: اكتب رقمًا.`);
  return value;
}
