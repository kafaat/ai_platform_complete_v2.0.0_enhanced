import { describe, expect, it } from 'vitest';
import { readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

// ADV-14: source-level pins for the labels and live regions. The rendered-DOM check that every
// button has an accessible name is ChatbotAccessibility.behavior.test.tsx (A9-04).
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
});
