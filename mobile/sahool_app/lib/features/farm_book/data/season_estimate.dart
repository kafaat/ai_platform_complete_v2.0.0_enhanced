import '../../../core/network/response_shape.dart';

/// Read-only forecast. Booked amounts are never inputs to the simulated profit.
class SeasonEstimate {
  static const path = '/api/v1/economics/feasibility';

  final double hectares;
  final double yieldPerHa;
  final double unitPrice;
  final double? budget;
  final String? fieldId;
  final String? seasonId;

  const SeasonEstimate({
    required this.hectares,
    required this.yieldPerHa,
    required this.unitPrice,
    this.budget,
    this.fieldId,
    this.seasonId,
  });

  bool get scoped =>
      (fieldId?.trim().isNotEmpty ?? false) &&
      (seasonId?.trim().isNotEmpty ?? false);

  Map<String, dynamic> payload() {
    if (hectares <= 0 ||
        [
          hectares,
          yieldPerHa,
          unitPrice,
          ?budget,
        ].any((v) => !v.isFinite || v < 0)) {
      throw const FormatException('invalid forecast');
    }
    return {
      'include_feasibility_digest': true,
      'area_ha': hectares,
      'yield_t_per_ha': yieldPerHa,
      'price_per_t': unitPrice,
      'total_cost': ?budget,
      if (scoped)
        'expense_scope': {
          'field_id': fieldId!.trim(),
          'season_id': seasonId!.trim(),
        },
    };
  }

  Future<SeasonResult> fetch(
    Future<dynamic> Function(String, Map<String, dynamic>) send, {
    String? expectedDigest,
  }) async {
    final digestPattern = RegExp(r'^[0-9a-f]{64}$');
    if (expectedDigest != null && !digestPattern.hasMatch(expectedDigest)) {
      throw const FormatException('invalid expected forecast digest');
    }
    final json = asJsonMap(
      await send(path, {
        ...payload(),
        'expected_feasibility_digest': ?expectedDigest,
      }),
    );
    final digest = json['feasibility_digest'];
    if ((digest != null &&
            (digest is! String || !digestPattern.hasMatch(digest))) ||
        (expectedDigest != null && digest != expectedDigest)) {
      throw const FormatException('forecast changed or invalid digest');
    }
    final revenue = json['expected_revenue'];
    final net = json['net_profit'];
    if (json['supported'] != true ||
        json['complete'] != (budget != null) ||
        revenue is! num ||
        !revenue.isFinite ||
        (budget != null && (net is! num || !net.isFinite)) ||
        (budget == null && net != null)) {
      throw const FormatException('inconsistent forecast');
    }
    final totals = <String, String>{};
    if (scoped) {
      final expenses = asJsonMap(json['season_expenses']);
      if (expenses['field_id'] != fieldId!.trim() ||
          expenses['season_id'] != seasonId!.trim() ||
          expenses['basis'] != 'visible_synced_unreversed_book_expenses' ||
          expenses['included_in_feasibility'] != false) {
        throw const FormatException('unexpected season or accounting basis');
      }
      for (final row in asJsonList(expenses['totals'])) {
        final code = row['currency'];
        final amount = row['amount'];
        if (code is! String ||
            !RegExp(r'^[A-Z]{3}$').hasMatch(code) ||
            totals.containsKey(code) ||
            amount is! String ||
            !RegExp(r'^\d+\.\d{2}$').hasMatch(amount)) {
          throw const FormatException('invalid season expense');
        }
        totals[code] = amount;
      }
    }
    return SeasonResult(
      revenue,
      net as num?,
      scoped ? Map.unmodifiable(totals) : null,
      digest: digest as String?,
    );
  }
}

class SeasonResult {
  const SeasonResult(this.revenue, this.net, this.expenses, {this.digest});
  final String? digest;
  final num revenue;
  final num? net;

  /// Null means no scope. Empty means the server found no posted expenses.
  final Map<String, String>? expenses;
}
