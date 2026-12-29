import 'package:sahool_app/core/utils/imagery_day.dart';

/// Only expose the owner's recorded acquisition days to the picker. Discard
/// the rest of the context pack without storing it or sending it to chat.
List<String> advisorImageryDays(
  Map<String, dynamic> pack, {
  required String tenantId,
  required String fieldId,
  required DateTime now,
}) {
  bool matches(Map m) =>
      (!m.containsKey('field_id') || m['field_id'] == fieldId) &&
      (!m.containsKey('tenant_id') || m['tenant_id'] == tenantId);
  if (tenantId.trim().isEmpty ||
      fieldId.trim().isEmpty ||
      pack['tenant_id'] != tenantId ||
      pack['field_id'] != fieldId) {
    return const [];
  }
  final timeline = pack['imagery_timeline'];
  if (timeline is! Map || !matches(timeline) || timeline['available'] != true) {
    return const [];
  }
  final indicators = timeline['per_indicator'];
  if (indicators is! Map) return const [];
  final today = now.toUtc().toIso8601String().split('T').first;
  final days = <String>{};
  for (final block in indicators.values.whereType<Map>()) {
    if (!matches(block) || block['available'] != true) continue;
    final dates = block['dates'];
    if (dates is! List) continue;
    for (final row in dates) {
      if (row is Map &&
          (!matches(row) ||
              row['available'] == false ||
              row['quality_gate_passed'] == false ||
              row['drone_image'] == true)) {
        continue;
      }
      final day = acquisitionDay(
        row is Map
            ? row['date'] ??
                  row['acquisition_date'] ??
                  row['acquisition_datetime']
            : row,
      );
      if (day != null && day.compareTo(today) <= 0) days.add(day);
    }
  }
  return days.toList()..sort((a, b) => b.compareTo(a));
}
