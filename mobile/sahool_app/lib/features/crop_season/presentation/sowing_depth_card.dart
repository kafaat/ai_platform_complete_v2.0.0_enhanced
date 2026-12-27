import 'package:flutter/material.dart';
import 'package:sahool_app/core/widgets/widgets.dart';
import '../data/crop_season_api.dart';
import '../data/sowing_depth_advisory.dart';

class SowingDepthCard extends StatefulWidget {
  const SowingDepthCard({
    super.key, required this.fieldId, required this.seasonId, required this.api,
  });
  final String fieldId;
  final String seasonId;
  final CropSeasonApi api;

  @override
  State<SowingDepthCard> createState() => _SowingDepthCardState();
}

class _SowingDepthCardState extends State<SowingDepthCard> {
  Future<SowingDepthAdvisory>? _request;

  @override
  void didUpdateWidget(covariant SowingDepthCard oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.fieldId != widget.fieldId ||
        oldWidget.seasonId != widget.seasonId || oldWidget.api != widget.api) {
      _request = null;
    }
  }

  @override
  Widget build(BuildContext context) => SectionCard(
    title: 'عمق البذار',
    icon: Icons.eco_outlined,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        const Text('مرجع إرشادي فقط؛ لا يُستخدم لضبط آلة البذار.'),
        OutlinedButton(
          onPressed: () => setState(() {
            _request = widget.api.getSowingDepth(widget.fieldId, widget.seasonId);
          }),
          child: const Text('جلب دليل الحقل'),
        ),
        if (_request != null)
          FutureBuilder<SowingDepthAdvisory>(
            key: ObjectKey(_request),
            future: _request,
            builder: (context, snapshot) {
              if (snapshot.connectionState != ConnectionState.done) {
                return const LinearProgressIndicator();
              }
              final d = snapshot.data;
              if (snapshot.hasError || d == null) {
                return const Text('دليل الحقل أو الموسم غير متاح؛ لا يُستنتج العمق.');
              }
              return Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  if (d.minMm != null)
                    Text('النطاق المرجعي: ${d.minMm}–${d.maxMm} مم'),
                  if (d.source != null) Text('المصدر: ${d.source}'),
                  if (d.sourceScope != null) Text(d.sourceScope!),
                  if (d.recordedPlacements.isEmpty)
                    const Text('عمق البذار المقاس: لا توجد سجلات مقبولة.'),
                  for (final p in d.recordedPlacements)
                    Text('عمق مقيس، لم يُتحقق منه في الحقل وليس لضبط الآلة: ${p.depthMm} مم'
                      ' — ${p.reporterKnown ? 'بلاغ شخص مسجّل الدخول' : 'سجل سابق لا يُعرف من أبلغ به'}'
                      ' — العينة: ${p.sampleId}'
                      ' — ${p.observedAt.toLocal().toString().substring(0, 16)}'),
                  for (final reading in d.recordedConditions)
                    Text('$reading — أحدث قراءة مسجّلة، لم يُحكم عليها'),
                  if (d.messageAr.isNotEmpty) Text(d.messageAr),
                  if (d.holdReasons.isNotEmpty)
                    Text('مراجعة مطلوبة: ${d.holdReasons.join('، ')}'),
                  const Text('العمق التنفيذي غير معتمد.'),
                ],
              );
            },
          ),
      ],
    ),
  );
}
