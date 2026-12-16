// SAHOOL — features/lab_sampling/presentation/lab_results_screen.dart
// نتائج المختبر للحقل بما يتيحه الخادم فعلاً:
//   • سياق المختبر (lab-context): جاهزيّة التربة للتسميد، توفّر تحليل الماء،
//     العوائق والتحذيرات — أعلام بلا قيم.
//   • نتائج العيّنات من GET /lab/samples?sample_id=&include_review=true:
//     قيم دورة المراجعة الحالية، مع الوحدة والطريقة وحالة الاعتماد كما يُصدرها المالك.
//   • أرشيف فحوص التربة القديم منفصل (soil-lab-tests، مُجمَّد للقراءة منذ W1-03).
// الغياب أو تعذّر قراءة النتائج لا يُستبدلان بصفر أو نجاح الأرشيف.
import 'package:flutter/material.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/theme/sahool_tokens.dart';
import 'package:sahool_app/core/theme/tokens.dart';
import 'package:sahool_app/core/utils/formatters.dart';
import 'package:sahool_app/core/widgets/widgets.dart';

import '../data/lab_models.dart';
import '../data/lab_sampling_api.dart';

const String kLegacyArchiveHeader = 'أرشيف فحوص التربة القديم';
const String kLegacyArchiveEmpty =
    'هذا الأرشيف منفصل عن نتائج العيّنات الحالية المعروضة أعلاه؛ فراغه لا يعني غيابها.';

const String kUnitsNotProvided =
    'الوحدات والنطاقات المرجعيّة لكلّ قيمة غير متاحة بعد من الخادم — تُعرَض القيم كما سُجّلت.';

/// بطاقة سياق المختبر.
class LabContextCard extends StatelessWidget {
  const LabContextCard({super.key, this.ctx, this.error});
  final LabContext? ctx;
  final ApiException? error;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final c = ctx;
    return SectionCard(
      title: 'جاهزيّة نتائج المختبر',
      icon: Icons.science_outlined,
      child: error != null
          ? Text(
              error!.messageAr,
              style: context.textStyles.bodyMedium?.copyWith(color: t.danger),
            )
          : c == null
          ? const Text('غير متاح بعد')
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Wrap(
                  spacing: SahoolSpacing.sm,
                  runSpacing: SahoolSpacing.sm,
                  children: [
                    c.soilReadyForFertilizer
                        ? const StatusChip(
                            label: 'التربة جاهزة لقرار التسميد',
                            tone: StatusTone.success,
                          )
                        : const StatusChip(
                            label: 'التربة غير جاهزة لقرار التسميد',
                            tone: StatusTone.warning,
                          ),
                    c.waterLabAvailable
                        ? const StatusChip(
                            label: 'يوجد تحليل ماء ريّ',
                            tone: StatusTone.info,
                          )
                        : const StatusChip(label: 'لا تحليل ماء ريّ'),
                  ],
                ),
                for (final b in c.blockersAr)
                  _line(context, Icons.block, t.danger, b),
                for (final w in c.warningsAr)
                  _line(context, Icons.warning_amber_rounded, t.warning, w),
              ],
            ),
    );
  }

  Widget _line(BuildContext context, IconData icon, Color color, String text) =>
      Padding(
        padding: const EdgeInsetsDirectional.only(top: SahoolSpacing.sm),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Icon(icon, color: color, size: SahoolSizes.iconSm),
            const SizedBox(width: SahoolSpacing.sm),
            Expanded(child: Text(text, style: context.textStyles.bodyMedium)),
          ],
        ),
      );
}

/// A lab reading exactly as received: Dart's shortest round-trip digits (no rounding),
/// with the app's thousands grouping and no trailing ".0" on whole numbers.
/// Magnitudes below 1e-6 or from 1e21 keep Dart's exponent form (e.g. "1e-7").
String _reading(num v) {
  if (!v.isFinite) return kNotMeasured;
  final isWhole = v is double && v == v.truncateToDouble() && v.abs() < 1e15;
  final s = (isWhole ? v.toInt() : v).toString();
  if (s.contains('e')) return s;
  final negative = s.startsWith('-');
  final body = negative ? s.substring(1) : s;
  final dot = body.indexOf('.');
  final whole = dot < 0 ? body : body.substring(0, dot);
  final fraction = dot < 0 ? '' : body.substring(dot);
  final grouped = whole.replaceAllMapped(RegExp(r'\B(?=(\d{3})+(?!\d))'), (_) => ',');
  return '${negative ? '-' : ''}$grouped$fraction';
}

String _value(Object? v) {
  if (v == null) return kNotMeasured;
  // Lab readings are measurements, not rounded dashboard summaries.
  if (v is num) return _reading(v);
  if (v is Map || v is List) return v.toString();
  final s = v.toString();
  return s.isEmpty ? kNotMeasured : s;
}

class LabResultsScreen extends StatefulWidget {
  const LabResultsScreen({super.key, required this.fieldId, this.api});
  final String fieldId;
  final LabSamplingApi? api;

  @override
  State<LabResultsScreen> createState() => _LabResultsScreenState();
}

class _LabResultsScreenState extends State<LabResultsScreen> {
  late Future<(
    LabContext?, ApiException?, List<LabSampleResults>,
    List<Map<String, dynamic>>, ApiException?
  )> _future;

  LabSamplingApi get _api => widget.api ?? LabSamplingApi.instance;

  @override
  void initState() {
    super.initState();
    _future = _load();
  }

  Future<(
    LabContext?, ApiException?, List<LabSampleResults>,
    List<Map<String, dynamic>>, ApiException?
  )> _load() async {
    LabContext? ctx;
    ApiException? ctxErr;
    try {
      ctx = await _api.getLabContext(widget.fieldId);
    } catch (e) {
      ctxErr = ApiException.from(e);
    }
    // النتائج القانونية هي المحتوى الرئيسيّ: فشلها خطأ، لا قائمة فارغة ولا fallback.
    final samples = await _api.listSampleResults(widget.fieldId);
    var tests = <Map<String, dynamic>>[];
    ApiException? archiveErr;
    try {
      tests = await _api.listSoilLabTests(widget.fieldId);
    } catch (e) {
      archiveErr = ApiException.from(e);
    }
    return (ctx, ctxErr, samples, tests, archiveErr);
  }

  @override
  Widget build(BuildContext context) => AppScaffold(
    title: 'نتائج المختبر',
    body: FutureBuilder(
      future: _future,
      builder: (context, snap) {
        if (snap.connectionState != ConnectionState.done) {
          return const LoadingState();
        }
        if (snap.hasError) {
          return ErrorState(
            error: ApiException.from(snap.error!),
            onRetry: () => setState(() => _future = _load()),
          );
        }
        final (ctx, ctxErr, samples, tests, archiveErr) = snap.data!;
        final t = context.tokens;
        return ListView(
          padding: const EdgeInsets.all(SahoolSpacing.page),
          children: [
            LabContextCard(ctx: ctx, error: ctxErr),
            const ListSectionHeader('نتائج العيّنات الحالية'),
            const Text(
              'القيم من دورة مراجعة كلّ عيّنة، ووحداتها وطرقها كما سُجّلت. '
              'القيمة التي تنتظر المراجعة ليست نتيجة معتمدة؛ النطاقات المرجعيّة غير مُبلّغة.',
            ),
            if (samples.isEmpty)
              const EmptyState(
                title: 'لا عيّنات مختبر مسجّلة لهذا الحقل',
                message: 'يمكن تسجيل عيّنة من صفحة عيّنات المختبر.',
                icon: Icons.science_outlined,
              ),
            for (final sample in samples) _SampleResultsCard(sample),
            const ListSectionHeader(kLegacyArchiveHeader),
            Text(
              kUnitsNotProvided,
              style: context.textStyles.bodySmall?.copyWith(color: t.muted),
            ),
            if (archiveErr != null)
              ErrorState(
                error: archiveErr,
                onRetry: () => setState(() => _future = _load()),
              )
            else if (tests.isEmpty)
              const EmptyState(
                title: 'لا سجلّات في الأرشيف القديم',
                message: kLegacyArchiveEmpty,
                icon: Icons.science_outlined,
              ),
            for (final test in tests) _TestCard(test),
          ],
        );
      },
    ),
  );
}

class _SampleResultsCard extends StatelessWidget {
  const _SampleResultsCard(this.record);
  final LabSampleResults record;

  @override
  Widget build(BuildContext context) {
    final sample = record.sample;
    return Padding(
      padding: const EdgeInsetsDirectional.only(top: SahoolSpacing.md),
      child: SectionCard(
        title: '${sample.isSoil ? 'عيّنة تربة' : 'عيّنة ماء'} — ${sample.barcode ?? sample.sampleId}',
        icon: Icons.biotech_outlined,
        trailing: StatusChip(label: sample.status?.labelAr ?? sample.statusRaw),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text('تاريخ العيّنة: ${fmtIsoDate(sample.sampledOn)}'),
            if (record.results.isEmpty)
              const Text('لا قيم قابلة للعرض في دورة المراجعة الحالية لهذه العيّنة.'),
            for (final result in record.results)
              Padding(
                padding: const EdgeInsetsDirectional.only(top: SahoolSpacing.md),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Text(result.analyte, style: context.textStyles.titleSmall),
                    Text(_value(result.value), style: context.textStyles.titleMedium),
                    Text('الوحدة: ${result.unit ?? 'غير مُبلّغة'}'),
                    Text('طريقة القياس: ${result.methodCode ?? 'غير مُبلّغة'}'),
                    Text('تاريخ القياس: ${fmtIsoDate(result.observedAt)}'),
                    Text('مرجع النتيجة: ${result.resultId}'),
                    StatusChip(
                      label: result.qualityLabelAr,
                      tone: result.qualityStatus == 'approved'
                          ? StatusTone.success
                          : StatusTone.warning,
                    ),
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class _TestCard extends StatelessWidget {
  const _TestCard(this.test);
  final Map<String, dynamic> test;

  @override
  Widget build(BuildContext context) {
    final t = context.tokens;
    final status = LabSampleStatus.parse(test['status']);
    final result = test['result'] is Map
        ? (test['result'] as Map).cast<String, dynamic>()
        : const <String, dynamic>{};
    return Padding(
      padding: const EdgeInsetsDirectional.only(top: SahoolSpacing.md),
      child: SectionCard(
        title: test['lab_name']?.toString() ?? 'فحص تربة',
        icon: Icons.biotech_outlined,
        trailing: StatusChip(
          label: status?.labelAr ?? test['status']?.toString() ?? '—',
          tone:
              status == LabSampleStatus.published ||
                  status == LabSampleStatus.approved
              ? StatusTone.success
              : StatusTone.neutral,
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              'تاريخ العيّنة: ${fmtIsoDate(test['sampled_on']?.toString())}',
              style: context.textStyles.bodyMedium?.copyWith(color: t.muted),
            ),
            if (result.isEmpty)
              const Padding(
                padding: EdgeInsetsDirectional.only(top: SahoolSpacing.sm),
                child: Text('لا قيم مسجّلة بعد'),
              ),
            for (final e in result.entries)
              Padding(
                padding: const EdgeInsetsDirectional.only(
                  top: SahoolSpacing.xs,
                ),
                child: Row(
                  children: [
                    Expanded(
                      child: Text(
                        e.key,
                        textDirection: TextDirection.ltr,
                        textAlign: TextAlign.start,
                        style: context.textStyles.bodyMedium?.copyWith(
                          color: t.muted,
                        ),
                      ),
                    ),
                    Text(_value(e.value), style: context.textStyles.titleSmall),
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}
