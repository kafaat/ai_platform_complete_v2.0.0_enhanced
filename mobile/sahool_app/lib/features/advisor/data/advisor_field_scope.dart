/// IDs come from the active session and field selection. Never infer one from
/// the response or accept a blank identifier as an exact match.
final class AdvisorFieldScope {
  const AdvisorFieldScope({required this.tenantId, required this.fieldId});

  final String? tenantId;
  final String? fieldId;

  bool matches(Map record) =>
      tenantId?.trim().isNotEmpty == true &&
      fieldId?.trim().isNotEmpty == true &&
      record['tenant_id'] == tenantId &&
      record['field_id'] == fieldId;

  /// Only the evidence inventory accepts older persisted-only audit events.
  Map? chatAudit(Map response, {bool acceptLegacyAudit = false}) {
    if (!matches(response) ||
        response['selected_imagery_date'] != null ||
        response['endpoint_mode'] != 'chat') {
      return null;
    }
    final event = response['audit_event'];
    if (event is! Map || event['persisted'] != true) return null;
    final status = event['status'];
    if (status == 'recorded' || (acceptLegacyAudit && status == null)) {
      return event;
    }
    return null;
  }
}
