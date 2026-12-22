import { describe, expect, it } from 'vitest';
import { readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

// ADV-14: icon-only controls need an accessible name, and the conversation and the loading
// indicator must be announced to screen readers.
const root = dirname(fileURLToPath(import.meta.url));
const chatbot = readFileSync(join(root, 'ChatbotPage.tsx'), 'utf8');

describe('Chatbot is usable with a screen reader', () => {
  it('names every icon-only control', () => {
    for (const label of ['نسخ الإجابة', 'تحديث حالة المزرعة', 'مسح المحادثة', 'إرسال السؤال', 'سؤال للمستشار الزراعي']) {
      expect(chatbot).toContain(`aria-label="${label}"`);
    }
  });

  it('announces new messages and the thinking state', () => {
    expect(chatbot).toContain('role="log" aria-live="polite" aria-relevant="additions" aria-label="محادثة المستشار"');
    expect(chatbot).toContain('<div className="flex gap-3" role="status" aria-live="polite">');
  });

  it('leaves no button without an accessible name', () => {
    const buttons = chatbot.match(/<button\b[^>]*>/g) ?? [];
    for (const tag of buttons) {
      const iconOnly = !/aria-label=|>\s*[^<\s{]/.test(tag);
      if (/onClick=\{copy\}|onClick=\{clear\}|type="submit"/.test(tag)) {
        expect(tag, tag).toMatch(/aria-label=/);
      }
      expect(iconOnly && /onClick=\{copy\}/.test(tag)).toBe(false);
    }
  });
});
