import 'package:flutter/material.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/utils/formatters.dart';

import '../data/farm_book_models.dart';
import '../data/season_estimate.dart';
import 'farm_book_text.dart';

class SeasonEstimateDialog extends StatefulWidget {
  const SeasonEstimateDialog({super.key, required this.entry, this.send});
  final FarmBookEntry entry;
  final Future<dynamic> Function(String, Map<String, dynamic>)? send;

  @override
  State<SeasonEstimateDialog> createState() => _SeasonEstimateDialogState();
}

class _SeasonEstimateDialogState extends State<SeasonEstimateDialog> {
  final fields = List.generate(4, (_) => TextEditingController());
  SeasonResult? result;
  String? error;
  bool busy = false;

  @override
  void dispose() {
    for (final field in fields) {
      field.dispose();
    }
    super.dispose();
  }

  double? _read(int i) {
    final raw = fields[i].text.trim();
    if (raw.contains(',') || raw.contains('٬')) return null;
    final value = parseLocalizedNum(raw);
    return value != null && value.isFinite && value >= 0 ? value : null;
  }

  Future<void> _calculate() async {
    if (busy) return;
    final area = _read(0);
    final yieldRate = _read(1);
    final price = _read(2);
    final budget = _read(3);
    if (area == null ||
        area <= 0 ||
        yieldRate == null ||
        price == null ||
        (fields[3].text.trim().isNotEmpty && budget == null)) {
      setState(() {
        result = null;
        error = 'أدخل مساحة موجبة وقيماً غير سالبة دون فواصل الآلاف.';
      });
      return;
    }
    final previous = result?.digest;
    setState(() {
      error = null;
      result = null;
      busy = true;
    });
    try {
      final query = SeasonEstimate(
        hectares: area,
        yieldPerHa: yieldRate,
        unitPrice: price,
        budget: budget,
        fieldId: widget.entry.fieldId,
        seasonId: widget.entry.seasonId,
      );
      final value = await query.fetch(
        widget.send ??
            (path, body) => ApiClient.instance.post(path, data: body),
        expectedDigest: previous,
      );
      if (mounted) setState(() => result = value);
    } on Object {
      if (mounted) {
        setState(
          () => error = previous == null
              ? 'تعذّر تحميل التقدير. تحقّق من الاتصال والبيانات.'
              : 'تعذّر تأكيد التقدير السابق. أعد الحساب.',
        );
      }
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final currency = widget.entry.currency;
    final labels = [
      'المساحة بالهكتار',
      'الغلة بالطن لكل هكتار',
      'سعر الطن ($currency)',
      'تكلفة متوقعة اختيارية ($currency)',
    ];
    return AlertDialog(
      scrollable: true,
      title: const Text('تقدير جدوى المحصول'),
      content: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisSize: MainAxisSize.min,
        children: [
          for (var i = 0; i < fields.length; i++)
            TextField(
              controller: fields[i],
              enabled: !busy,
              decoration: InputDecoration(labelText: labels[i]),
              keyboardType: const TextInputType.numberWithOptions(
                decimal: true,
              ),
              onChanged: (_) => setState(() {
                result = null;
                error = null;
              }),
            ),
          const SizedBox(height: 12),
          if (busy) const LinearProgressIndicator(),
          if (error case final String message) Text(message),
          if (result case final SeasonResult forecast) ...[
            Text('الإيراد المتوقع ${fmtMoney(forecast.revenue, currency)}'),
            if (forecast.net != null)
              Text('صافي الربح المتوقع ${fmtMoney(forecast.net, currency)}'),
            if (forecast.expenses case final Map<String, String> totals) ...[
              Text(
                'مصروفات الموسم ${widget.entry.seasonId} للحقل ${widget.entry.fieldId}',
              ),
              if (totals.isEmpty) const Text('لا توجد مصروفات متزامنة ظاهرة.'),
              for (final row in totals.entries)
                Text(
                  '${row.value} ${row.key}',
                  textDirection: TextDirection.ltr,
                ),
              const Text('المصروفات المسجّلة مفصولة عن التقدير.'),
            ] else
              const Text('عرض المصروفات يتطلب قيداً مرتبطاً بحقل وموسم.'),
          ],
        ],
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('إغلاق'),
        ),
        FilledButton(
          onPressed: busy ? null : _calculate,
          child: Text(result?.digest == null ? 'احسب' : 'تحقّق من التقدير'),
        ),
      ],
    );
  }
}
