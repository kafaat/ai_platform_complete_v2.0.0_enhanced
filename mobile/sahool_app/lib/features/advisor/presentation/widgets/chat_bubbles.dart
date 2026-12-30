// SAHOOL — features/advisor/presentation/widgets/chat_bubbles.dart
// فقاعات المحادثة. ردّ المستشار يعرض ما أرسله الخادم فقط: نصّ answer_ar، حالة
// التوليد (ومنها الرفض بالسياسة)، جودة الدليل ووسم «غير معايَر» حين يقوله
// الخادم، مصادر الأدلّة، والقيم المُتحقَّقة (claims). لا نصّ ولا رقم يُخترَع.
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:sahool_app/core/theme/sahool_tokens.dart';
import 'package:sahool_app/core/theme/tokens.dart';
import 'package:sahool_app/core/utils/formatters.dart';
import 'package:sahool_app/core/widgets/widgets.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:url_launcher/url_launcher.dart';

/// وسم الثقة غير المعايَرة (حرفيّاً كما في الويب والعقد).
const String kNotCalibrated = 'غير معايَر';

/// يفتح رابط المرجع في المتصفّح؛ إن تعذّر الفتح يُنسَخ الرابط ليبقى المصدر في المتناول.
Future<void> openCitationLink(BuildContext context, Uri link) async {
  var opened = false;
  try {
    opened = await launchUrl(link, mode: LaunchMode.externalApplication);
  } on Exception {
    opened = false;
  }
  if (!opened && context.mounted) {
    await copyToClipboard(context, link.toString());
  }
}

Future<void> copyToClipboard(BuildContext context, String text) async {
  await Clipboard.setData(ClipboardData(text: text));
  if (!context.mounted) return;
  ScaffoldMessenger.of(context)
    ..hideCurrentSnackBar()
    ..showSnackBar(const SnackBar(content: Text('تم النسخ')));
}

class UserBubble extends StatelessWidget {
  const UserBubble({super.key, required this.entry});
  final ChatEntry entry;

  @override
  Widget build(BuildContext context) {
    final scheme = context.colors;
    return Align(
      alignment: AlignmentDirectional.centerEnd,
      child: ConstrainedBox(
        constraints: BoxConstraints(
          maxWidth: MediaQuery.sizeOf(context).width * 0.82,
        ),
        child: Container(
          margin: const EdgeInsetsDirectional.only(
            start: SahoolSpacing.xxl,
            bottom: SahoolSpacing.md,
          ),
          padding: const EdgeInsets.all(SahoolSpacing.md),
          decoration: BoxDecoration(
            color: scheme.primaryContainer,
            borderRadius: SahoolRadius.lgAll,
          ),
          child: SelectableText(
            entry.text,
            style: context.textStyles.bodyLarge?.copyWith(
              color: scheme.onPrimaryContainer,
            ),
          ),
        ),
      ),
    );
  }
}

class AssistantBubble extends StatelessWidget {
  const AssistantBubble({
    super.key,
    required this.entry,
    this.activeFieldId,
    this.reviewUntil,
  });
  final DateTime? reviewUntil;
  final String? activeFieldId;
  final ChatEntry entry;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final reply = entry.reply;
    final status = generationStatusLabel(reply?.generationStatus);
    return Container(
      margin: const EdgeInsetsDirectional.only(
        end: SahoolSpacing.xl,
        bottom: SahoolSpacing.md,
      ),
      padding: const EdgeInsets.all(SahoolSpacing.md),
      decoration: BoxDecoration(
        color: t.surface,
        border: Border.all(color: t.line),
        borderRadius: SahoolRadius.lgAll,
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              Icon(Icons.psychology_outlined, color: t.success),
              const SizedBox(width: SahoolSpacing.sm),
              Expanded(
                child: Text(
                  'المستشار · ${fmtDateTime(entry.at)}',
                  style: context.textStyles.bodySmall?.copyWith(color: t.muted),
                ),
              ),
              AppIconButton(
                icon: Icons.copy_rounded,
                tooltip: 'نسخ الإجابة',
                onPressed: () => copyToClipboard(context, entry.text),
              ),
            ],
          ),
          if (reply != null && reply.selectedImageryDate != null) ...[
            Text('تاريخ الصورة المطلوب: ${reply.selectedImageryDate}'),
            if (reply.sceneVerified != true)
              const Text('لم يتأكد وجود صورة لهذا اليوم.')
            else if (reply.measurementsAvailable != true)
              const Text('لم تتأكد إتاحة قياسات الصورة.'),
          ],
          if (reply != null &&
              reply.fieldEvidenceLabels.isNotEmpty &&
              reply.fieldId == activeFieldId &&
              entry.fieldId == activeFieldId)
            Text(
              'بيانات الحقل المتاحة في هذا الردّ: ${reply.fieldEvidenceLabels.join('، ')}',
            ),
          if (reviewUntil != null &&
              activeFieldId != null &&
              entry.fieldId == activeFieldId &&
              reply?.fieldId == activeFieldId)
            Text(
              'مقترح من محرّك الري بانتظار مراجعة المختص. تنتهي صلاحيته في ${fmtDateTime(reviewUntil!.toLocal())}. لا يوجد إذن بالتنفيذ.',
              key: const Key('advisor-irrigation-review'),
              style: context.textStyles.bodySmall?.copyWith(color: t.warning),
            ),
          if (reply != null && reply.blockedByPolicy)
            _PolicyNotice(text: status!),
          SelectableText(entry.text, style: context.textStyles.bodyLarge),
          if (reply != null) ...[
            if (status != null && !reply.blockedByPolicy)
              Padding(
                padding: const EdgeInsets.only(top: SahoolSpacing.sm),
                child: Text(
                  status,
                  style: context.textStyles.bodySmall?.copyWith(
                    color: t.warning,
                  ),
                ),
              ),
            _ReplyMeta(reply: reply),
          ],
        ],
      ),
    );
  }
}

class _PolicyNotice extends StatelessWidget {
  const _PolicyNotice({required this.text});
  final String text;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return Container(
      key: const Key('advisor-policy-blocked'),
      margin: const EdgeInsets.only(bottom: SahoolSpacing.sm),
      padding: const EdgeInsets.all(SahoolSpacing.sm),
      decoration: BoxDecoration(
        color: t.warning.withValues(alpha: 0.12),
        borderRadius: SahoolRadius.mdAll,
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(Icons.policy_outlined, color: t.warning),
          const SizedBox(width: SahoolSpacing.sm),
          Expanded(child: Text(text, style: context.textStyles.bodyMedium)),
        ],
      ),
    );
  }
}

class _ReplyMeta extends StatelessWidget {
  const _ReplyMeta({required this.reply});
  final AdvisorReply reply;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final small = context.textStyles.bodySmall;
    final confidence = reply.confidence;
    final ragUnavailable = reply.ragUnavailableText;
    final auditNotPersisted = reply.auditNotPersistedText;
    final withheld = reply.approvalsWithheld;
    return Padding(
      padding: const EdgeInsets.only(top: SahoolSpacing.sm),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Divider(color: t.line, height: SahoolSpacing.lg),
          Wrap(
            spacing: SahoolSpacing.sm,
            runSpacing: SahoolSpacing.xs,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              Text(
                'جودة الدليل: ${confidence == null ? kNotMeasured : fmtPct(confidence, fraction: true)}',
                style: small,
              ),
              if (reply.confidenceCalibrated == false)
                const StatusChip(
                  label: kNotCalibrated,
                  tone: StatusTone.warning,
                  icon: Icons.tune_outlined,
                ),
              if (reply.needsHumanReview)
                const StatusChip(
                  label: 'يحتاج مراجعة بشريّة',
                  tone: StatusTone.info,
                  icon: Icons.person_search_outlined,
                ),
              if (reply.generationProvider != null)
                Text(
                  [
                    reply.generationProvider,
                    reply.generationModel,
                  ].whereType<String>().join(' · '),
                  style: small?.copyWith(color: t.muted),
                ),
            ],
          ),
          if (reply.evidenceSources.isNotEmpty) ...[
            const SizedBox(height: SahoolSpacing.sm),
            Text('مصادر الأدلّة', style: context.textStyles.titleSmall),
            const SizedBox(height: SahoolSpacing.xs),
            Wrap(
              spacing: SahoolSpacing.xs,
              runSpacing: SahoolSpacing.xs,
              children: [
                for (final s in reply.evidenceSources)
                  StatusChip(
                    label: s.resultStatus == 'held_for_review'
                        ? '${s.labelAr} · مراجع معلّقة للمراجعة${s.heldCount == null ? '' : ': ${s.heldCount}'}'
                        : s.available
                        ? (s.count != null
                              ? '${s.labelAr} · ${s.count}'
                              : s.labelAr)
                        : '${s.labelAr} · غير متاح',
                    tone: s.resultStatus == 'held_for_review'
                        ? StatusTone.warning
                        : s.available
                        ? StatusTone.info
                        : StatusTone.neutral,
                    icon: s.resultStatus == 'held_for_review'
                        ? Icons.warning_amber_outlined
                        : s.available
                        ? Icons.check_circle_outline
                        : Icons.remove_circle_outline,
                  ),
              ],
            ),
          ],
          if (ragUnavailable != null)
            Padding(
              key: const Key('advisor-rag-unavailable'),
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                ragUnavailable,
                style: small?.copyWith(color: t.warning),
              ),
            ),
          if (reply.citations.isNotEmpty) ...[
            const SizedBox(height: SahoolSpacing.sm),
            Text('المراجع', style: context.textStyles.titleSmall),
            Column(
              key: const Key('advisor-citations'),
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                for (final c in reply.citations) _CitationLine(citation: c),
              ],
            ),
          ],
          if (reply.unverifiedReferences > 0)
            Padding(
              key: const Key('advisor-unverified-references'),
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                'استُبعدت ${reply.unverifiedReferences} مراجع غير متحقَّق من مصدرها.',
                style: small?.copyWith(color: t.muted),
              ),
            ),
          if (reply.evidenceMissing.isNotEmpty)
            Padding(
              key: const Key('advisor-evidence-missing'),
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                'أدلّة ناقصة: ${reply.evidenceMissing.map(evidenceMissingLabel).join('، ')}',
                style: small?.copyWith(color: t.warning),
              ),
            ),
          if (auditNotPersisted != null)
            Padding(
              key: const Key('advisor-audit-not-persisted'),
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                auditNotPersisted,
                style: small?.copyWith(color: t.warning),
              ),
            ),
          if (reply.claims.isNotEmpty) ...[
            const SizedBox(height: SahoolSpacing.sm),
            Text(
              'قيم مُعلَنة من مالك البيانات (تطابق رقميّ، لا شهادة علميّة)',
              style: context.textStyles.titleSmall,
            ),
            for (final c in reply.claims)
              Text('• ${c.path}: ${c.value}', style: small),
          ],
          if (reply.readinessWarnings.isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                'تنبيه جاهزيّة: ${reply.readinessWarnings.take(3).join('؛ ')}',
                style: small?.copyWith(color: t.warning),
              ),
            ),
          if (withheld != null)
            Padding(
              key: const Key('advisor-approvals-withheld'),
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Semantics(
                liveRegion: true,
                child: Text(
                  withheld.notice,
                  style: small?.copyWith(color: t.warning),
                ),
              ),
            ),
          if (reply.pendingApprovals > 0)
            Padding(
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                'إجراءات مقترحة بانتظار موافقة بشريّة (${reply.pendingApprovals}) — '
                'لا تُنفَّذ من المحادثة.',
                style: small?.copyWith(color: t.info),
              ),
            ),
          if (reply.limitations.isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: SahoolSpacing.sm),
              child: Text(
                'قيود: ${reply.limitations.map((l) => kLimitationLabels[l] ?? l).join('، ')}',
                style: small?.copyWith(color: t.muted),
              ),
            ),
        ],
      ),
    );
  }
}

/// مرجع واحد: اسمه (رابطاً إن كان http(s))، ثمّ الإصدار والموضع.
class _CitationLine extends StatelessWidget {
  const _CitationLine({required this.citation});
  final AdvisorCitation citation;

  @override
  Widget build(BuildContext context) {
    final small = context.textStyles.bodySmall;
    final link = citation.link;
    final details = [
      if (citation.revision != null) 'إصدار ${citation.revision}',
      if (citation.locator != null) citation.locator!,
    ].join(' · ');
    final title = Text(
      '• ${citation.title}',
      style: link == null
          ? small
          : small?.copyWith(
              color: context.colors.primary,
              decoration: TextDecoration.underline,
            ),
    );
    return Padding(
      padding: const EdgeInsets.only(top: SahoolSpacing.xs),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (link == null)
            title
          else
            InkWell(
              key: Key('advisor-citation-link-${citation.chunkId}'),
              onTap: () => openCitationLink(context, link),
              child: title,
            ),
          if (details.isNotEmpty)
            Text(details, style: small?.copyWith(color: context.tokens.muted)),
        ],
      ),
    );
  }
}

/// مؤشّر «المستشار يكتب…» مع تنبيه المهلة (حتى دقيقتين على شبكة ضعيفة).
class TypingIndicator extends StatelessWidget {
  const TypingIndicator({super.key});

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return Semantics(
      liveRegion: true,
      label: 'المستشار يكتب',
      child: Container(
        key: const Key('advisor-typing'),
        margin: const EdgeInsetsDirectional.only(
          end: SahoolSpacing.xl,
          bottom: SahoolSpacing.md,
        ),
        padding: const EdgeInsets.all(SahoolSpacing.md),
        decoration: BoxDecoration(
          color: t.surface,
          border: Border.all(color: t.line),
          borderRadius: SahoolRadius.lgAll,
        ),
        child: Row(
          children: [
            SizedBox(
              width: 20,
              height: 20,
              child: CircularProgressIndicator(
                strokeWidth: 2,
                color: t.success,
              ),
            ),
            const SizedBox(width: SahoolSpacing.md),
            Expanded(
              child: Text(
                'المستشار يكتب… قد يستغرق حتى دقيقتين.',
                style: context.textStyles.bodyMedium?.copyWith(color: t.muted),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// بطاقة فشل الإرسال: نصّ صادق + «أعد المحاولة» (لا تُعرض لـ401/403 حيث الإعادة لا تفيد).
class FailureCard extends StatelessWidget {
  const FailureCard({
    super.key,
    required this.message,
    required this.question,
    this.onRetry,
  });

  final String message;
  final String question;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    return Container(
      key: const Key('advisor-failure'),
      margin: const EdgeInsetsDirectional.only(
        end: SahoolSpacing.xl,
        bottom: SahoolSpacing.md,
      ),
      padding: const EdgeInsets.all(SahoolSpacing.md),
      decoration: BoxDecoration(
        color: t.danger.withValues(alpha: 0.10),
        border: Border.all(color: t.danger.withValues(alpha: 0.4)),
        borderRadius: SahoolRadius.lgAll,
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(Icons.error_outline, color: t.danger),
              const SizedBox(width: SahoolSpacing.sm),
              Expanded(
                child: Semantics(
                  liveRegion: true,
                  child: Text(message, style: context.textStyles.bodyMedium),
                ),
              ),
            ],
          ),
          if (onRetry != null) ...[
            const SizedBox(height: SahoolSpacing.sm),
            SecondaryButton(
              label: 'أعد المحاولة',
              icon: Icons.refresh_rounded,
              onPressed: onRetry,
            ),
          ],
        ],
      ),
    );
  }
}
