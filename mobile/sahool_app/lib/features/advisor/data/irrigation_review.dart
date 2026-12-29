// The advisor only surfaces a pending review. Do not copy proposal records,
// actions, receipts or quantities into the message, history, or a new request.
final _receipt = RegExp(
  r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
  caseSensitive: false,
);

final _zonedTime = RegExp(
  r'^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$',
);

DateTime? _instant(Object? raw) {
  if (raw is! String || !_zonedTime.hasMatch(raw)) return null;
  final day = raw.substring(0, 10);
  // DateTime.parse otherwise silently rolls dates such as 30 February forward.
  if (DateTime.tryParse(
        '${day}T00:00:00Z',
      )?.toIso8601String().split('T').first !=
      day) {
    return null;
  }
  return DateTime.tryParse(raw);
}

/// Return only the current specialist notification's expiry. A role from the
/// device cannot grant eligibility in place of the server's verified specialty.
DateTime? reviewedIrrigationExpiry(
  Map<String, dynamic> response, {
  required String? tenantId,
  required String? fieldId,
  required DateTime now,
}) {
  if (tenantId == null ||
      tenantId.trim().isEmpty ||
      fieldId == null ||
      fieldId.trim().isEmpty ||
      response['tenant_id'] != tenantId ||
      response['field_id'] != fieldId ||
      response['selected_imagery_date'] != null ||
      response['endpoint_mode'] != 'chat') {
    return null;
  }
  final event = response['audit_event'];
  final review = response['engine_proposals'];
  if (event is! Map ||
      event['status'] != 'recorded' ||
      event['persisted'] != true ||
      event['entity_id'] != fieldId ||
      event['event_type'] != 'ai.suggestion.generated') {
    return null;
  }
  final receipt = event['receipt_id'];
  if (receipt is! String ||
      !_receipt.hasMatch(receipt) ||
      receipt == '00000000-0000-0000-0000-000000000000') {
    return null;
  }
  if (review is! Map ||
      review['schema_version'] != 'sahool.engine_proposal_review.v1' ||
      review['tenant_id'] != tenantId ||
      review['field_id'] != fieldId ||
      review['verified_specialty'] != 'irrigation' ||
      review['enabled'] != true ||
      review['read_only'] != true ||
      review['requires_human_review'] != true ||
      review['computed_in_request'] != false ||
      review['model_may_alter_amounts'] != false) {
    return null;
  }
  final proposals = review['proposals'];
  if (proposals is! List) return null;
  for (final item in proposals.whereType<Map>()) {
    final validity = item['validity'];
    if (item['tenant_id'] != tenantId ||
        item['field_id'] != fieldId ||
        item['proposal_kind'] != 'irrigation' ||
        item['owning_service'] != 'sahool-platform' ||
        item['status'] != 'awaiting_specialist_review' ||
        item['approved'] != false ||
        item['execution_allowed'] != false ||
        item['executable'] != false ||
        item['requires_human_review'] != true ||
        item['recommendation_only'] != true ||
        item['computed_in_request'] != false ||
        validity is! Map ||
        validity['state'] != 'current' ||
        validity['basis'] != 'owner_schedule_horizon') {
      continue;
    }
    final start = _instant(validity['valid_from']);
    final end = _instant(validity['valid_until']);
    if (start != null &&
        end != null &&
        !start.isAfter(now) &&
        end.isAfter(now)) {
      return end;
    }
  }
  return null;
}
