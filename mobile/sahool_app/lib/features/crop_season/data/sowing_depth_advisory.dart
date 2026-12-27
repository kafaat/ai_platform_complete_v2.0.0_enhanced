/// A depth a person reported for this season; nobody has verified it independently.
class RecordedSeedPlacement {
  const RecordedSeedPlacement(
      this.depthMm, this.sampleId, this.observedAt, this.reporterKnown);

  final double depthMm;
  final String sampleId;
  final DateTime observedAt;
  /// The server took it from a signed-in person; an older record does not say from whom.
  final bool reporterKnown;
}

/// Read-only, field-scoped reference. Never represents a machine setpoint.
class SowingDepthAdvisory {
  const SowingDepthAdvisory._(this.minMm, this.maxMm, this.source, this.sourceScope,
      this.status, this.holdReasons, this.messageAr, this.recordedPlacements,
      this.recordedConditions);

  final double? minMm;
  final double? maxMm;
  final String? source;
  /// Whom the reference speaks for, and where a specialist is needed.
  final String? sourceScope;
  final String status;
  final List<String> holdReasons;
  final String messageAr;
  final List<RecordedSeedPlacement> recordedPlacements;
  /// Moisture, temperature and salinity as recorded: shown, never judged here.
  final List<String> recordedConditions;

  static const _personReport = 'authenticated_operator_report_unverified';
  static const _conditions = {
    'soil_moisture': 'رطوبة التربة',
    'soil_temperature': 'حرارة التربة',
    'ec': 'ملوحة العجينة المشبعة',
    'bulk_ec': 'التوصيل الكهربائي الظاهري',
  };
  static const _units = {
    'vwc_pct': '% حجماً',
    'available_pct': '% من الماء المتاح',
    'degC': '°م',
  };

  factory SowingDepthAdvisory.fromJson(
    Map<String, dynamic> json, {
    required String fieldId,
    required String seasonId,
  }) {
    if (json['field_id'] != fieldId ||
        json['season_id'] != seasonId ||
        json['input_source'] != 'field_observations' ||
        json['operational_eligible'] != false ||
        !json.containsKey('recommended_depth_mm') ||
        json['recommended_depth_mm'] != null ||
        !json.containsKey('candidate_range_mm') ||
        json['candidate_range_mm'] != null) {
      throw const FormatException('Untrusted sowing depth context');
    }
    final context = json['field_context'];
    if (context is! Map ||
        context['status'] != 'hold' ||
        context['observations'] is! List ||
        context['hold_reasons'] is! List ||
        context['hold_reasons_ar'] is! List ||
        (context['hold_reasons'] as List).length !=
            (context['hold_reasons_ar'] as List).length ||
        json['status'] is! String) {
      throw const FormatException('Missing sowing depth context');
    }
    final reasons = context['hold_reasons_ar'] as List;
    if (reasons.any((r) => r is! String || r.trim().isEmpty)) {
      throw const FormatException('Invalid hold reasons');
    }
    final recorded = <RecordedSeedPlacement>[];
    final conditions = <String>[];
    final toldConditions = <String>{};
    final ids = <String>{};
    for (final item in context['observations'] as List) {
      if (item is! Map || item['decision_eligible'] != false) {
        throw const FormatException('Untrusted field observation');
      }
      final label = _conditions[item['property']];
      final reading = item['value'];
      if (label != null && item['status'] == 'recorded_context' &&
          reading is num && reading.isFinite &&
          // Newest first: one line for each property of each kind of source.
          toldConditions.add('${item['property']}/${item['source_type']}')) {
        conditions.add('$label: $reading '
            '${_units[item['unit']] ?? item['unit'] ?? '(بلا وحدة)'}'
            ' (${item['observed_at'] ?? '—'})');
      }
      if (item['property'] != 'sowing_depth') continue;
      final custody = item['custody_status'];
      if (item['physical_verification'] != false ||
          (custody != _personReport && custody != 'legacy_report_unverified')) {
        throw const FormatException('Invalid placement custody');
      }
      if (item['status'] != 'recorded_context') continue;
      final id = item['observation_id'];
      final n = item['value'];
      final sample = item['source_id'];
      final at = item['observed_at'];
      // Without a zone DateTime.tryParse answers this phone's local time: refused, not guessed.
      final observed = at is String ? DateTime.tryParse(at) : null;
      if (id is! String || id.isEmpty || !ids.add(id) ||
          item['source_type'] != 'field' || item['unit'] != 'mm' ||
          item['procedure_id'] != 'manual-seed-placement.v1' ||
          item['quality_status'] != 'accepted' ||
          sample is! String || sample.trim().isEmpty ||
          observed == null || !observed.isUtc ||
          n is! num || !n.isFinite || n < 0 || n > 300) {
        throw const FormatException('Invalid recorded placement');
      }
      recorded.add(RecordedSeedPlacement(
          n.toDouble(), sample, observed, custody == _personReport));
    }
    double? min;
    double? max;
    final range = json['reference_range_mm'];
    final source = json['source'];
    if (range != null) {
      if (range is! Map || range['min'] is! num || range['max'] is! num ||
          source is! String || source.trim().isEmpty) {
        throw const FormatException('Invalid reference provenance');
      }
      min = (range['min'] as num).toDouble();
      max = (range['max'] as num).toDouble();
      if (!min.isFinite || !max.isFinite || min < 0 || min >= max || max > 300) {
        throw const FormatException('Invalid reference interval');
      }
    }
    return SowingDepthAdvisory._(
      min, max, source is String ? source : null,
      json['source_scope'] is String ? json['source_scope'] as String : null,
      json['status'] as String, List<String>.unmodifiable(reasons.cast<String>()),
      json['message_ar'] is String ? json['message_ar'] as String : '',
      List<RecordedSeedPlacement>.unmodifiable(recorded),
      List<String>.unmodifiable(conditions),
    );
  }
}
