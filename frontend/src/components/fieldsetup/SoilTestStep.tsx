// ═══════════════════════════════════════════════════════════════
// SAHOOL — fieldsetup/SoilTestStep.tsx  (الخطوة 3 من معالج تهيئة الحقل)
// فحوص التربة — اختياريّة. R3 FM-01: كانت تحفظ عبر
//   POST /api/v1/fields/{field_id}/soil-lab-tests
// وهو مُجمَّد منذ W1-03 (410 legacy_soil_lab_tests_frozen؛ soil_lab_results هو المخزن الوحيد).
// المسار القانونيّ: POST /api/v1/lab/samples (موقع الجمع + عمقا العيّنة إلزاميّان) ثمّ
// POST /api/v1/lab/soil-results — والمعالج لا يجمع الموقع ولا العمق، واختلاقهما (مثل مركز
// الحقل) يُسجّل عيّنة بموقع لم تُجمَع منه. لذا تقول الخطوة أين تُسجَّل النتائج ولا تُرسِل شيئاً.
// ═══════════════════════════════════════════════════════════════
import { FlaskConical } from 'lucide-react';
import StepShell from './StepShell';
import type { FieldSetupStepProps } from './types';

export default function SoilTestStep({
  ctx, onNext, onSkip, onBack, canGoBack, stepIndex, stepTotal,
}: FieldSetupStepProps) {
  return (
    <StepShell
      title="فحوص التربة المخبريّة"
      subtitle={`${ctx.fieldName} · اختياريّة`}
      icon={<FlaskConical className="w-5 h-5" />}
      stepIndex={stepIndex}
      stepTotal={stepTotal}
      optional
      canGoBack={canGoBack}
      onBack={onBack}
      onSkip={onSkip}
      onNext={onNext}
      nextLabel="متابعة"
    >
      <p className="text-xs text-slate-400 leading-relaxed">
        لا تحفظ هذه الخطوة نتائج فحص التربة. تُسجَّل العيّنة (موقع الجمع وعمقها) ثمّ نتيجتها
        المخبريّة من صفحة <strong className="text-emerald-400">«عينات وتحاليل التربة والمياه»</strong>،
        وتصبح النتيجة مصدراً للتوصيات بعد اعتمادها.
      </p>
    </StepShell>
  );
}
