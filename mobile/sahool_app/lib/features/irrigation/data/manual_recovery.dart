import 'dart:convert';
import 'package:sahool_app/features/irrigation/data/irrigation_api.dart';
import 'package:sahool_app/features/offline_sync/data/operation_ledger.dart';
import 'package:sahool_app/features/offline_sync/data/outbox_record.dart';

/// User-initiated acknowledgements only. This never registers an automatic outbox operation.
class ManualRecovery {
  ManualRecovery(
    this.api,
    this.ledger,
    this.field,
    this.farm,
    this.owner,
    this.canConfirm,
  );
  final IrrigationApi api;
  final OperationLedger ledger;
  final String field;
  final String farm;
  final OutboxOwner owner;
  final bool canConfirm;

  static Future<ManualRecovery> open(
    IrrigationApi api,
    OperationLedger ledger,
    String field,
  ) async {
    final owner = ledger.currentOwner();
    if (owner == null) throw StateError('انتهت الجلسة');
    final result = await api.manualAccess(field);
    final farm = result['farm_id'];
    if (ledger.currentOwner() != owner ||
        result['field_id'] != field ||
        result['tenant_id'] != owner.tenantId ||
        farm is! String ||
        farm.isEmpty ||
        result['links']?['manual'] != true) {
      throw StateError('الربط متوقف أو تغير نطاق الحساب');
    }
    return ManualRecovery(
      api,
      ledger,
      field,
      farm,
      owner,
      result['can_confirm_manual'] == true,
    );
  }

  bool get active => ledger.currentOwner() == owner;

  Future<List<Map<String, dynamic>>> records() async {
    if (!active) throw StateError('تغير الحساب');
    final rows = await api.manualRecords(field);
    if (!active ||
        rows.any(
          (r) => r['field_id'] != field || r['execution_id'] is! String,
        )) {
      throw StateError('تغير نطاق القراءة');
    }
    return rows;
  }

  CreateOperation operation(String execution) {
    if (!active || !canConfirm || execution.isEmpty)
      throw StateError('لا توجد عملية متاحة');
    return CreateOperation(
      ledger: ledger,
      kind: 'irrigation.manual.confirm',
      scope: jsonEncode([farm, field, execution]),
      method: 'POST',
      path:
          '${IrrigationApi.manualPath}/${Uri.encodeComponent(execution)}/confirm',
      send: (payload, key) {
        if (!active ||
            payload['recovery_farm_id'] != farm ||
            payload['recovery_field_id'] != field) {
          throw StateError('تغير نطاق العملية');
        }
        return api.acknowledgeStopped(execution, payload, key);
      },
    );
  }

  Map<String, dynamic> measured(
    Map<String, dynamic> row,
    double start,
    double end,
    double ratio,
    double interruptions,
    String reason,
  ) {
    final from = DateTime.tryParse(row['started_at']?.toString() ?? '');
    final to = DateTime.tryParse(row['stopped_at']?.toString() ?? '');
    if (!active ||
        row['field_id'] != field ||
        row['state'] != 'stopped' ||
        from == null ||
        to == null ||
        !to.isAfter(from) ||
        ![start, end, ratio, interruptions].every((v) => v.isFinite) ||
        start < 0 ||
        end < start ||
        ratio <= 0 ||
        ratio > 1 ||
        interruptions < 0 ||
        interruptions > to.difference(from).inSeconds / 60) {
      throw const FormatException(
        'راجع توقيت العملية والعداد ونسبة الإنجاز والتوقف',
      );
    }
    return {
      'recovery_field_id': field,
      'recovery_farm_id': farm,
      'confirmation': {
        'started_at': from.toUtc().toIso8601String(),
        'stopped_at': to.toUtc().toIso8601String(),
        'meter_start_m3': start,
        'meter_end_m3': end,
        'completion_ratio': ratio,
        'interruptions_minutes': interruptions,
        if (reason.trim().isNotEmpty) 'deviation_reason': reason.trim(),
      },
    };
  }
}
