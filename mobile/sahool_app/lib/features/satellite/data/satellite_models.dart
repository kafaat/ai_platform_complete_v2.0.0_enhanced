// SAHOOL — features/satellite/data/satellite_models.dart
// نماذج مُنمَّطة لمؤشّرات الأقمار: خيار مؤشّر من الكتالوج، نقطة سلسلة زمنيّة،
// والسلسلة نفسها، وقراءة لحظيّة من vegetation /v1/analyze. صدق: كلّ قيمة غائبة
// تبقى null (يعرضها الـUI «غير مقيس») — لا صفر ولا تخمين.

double? _num(Object? v) => v is num && v.isFinite ? v.toDouble() : null;

String? _text(Object? v) => v is String && v.trim().isNotEmpty ? v.trim() : null;

const String kGreennessOnlyNoteAr =
    'يعرض هذا المؤشّر خضرة الغطاء؛ لا يكفي NDVI وحده لتقييم صحّة المحصول.';

/// مؤشّر قابل للاختيار (من GET /api/v1/indicators/catalog).
class IndexOption {
  const IndexOption({required this.id, required this.nameAr, this.category});

  factory IndexOption.fromJson(Map<String, dynamic> j) => IndexOption(
    id: j['id'] as String,
    nameAr: (j['name_ar'] is String && (j['name_ar'] as String).isNotEmpty)
        ? j['name_ar'] as String
        : (j['id'] as String).toUpperCase(),
    category: j['category'] is String ? j['category'] as String : null,
  );

  final String id;
  final String nameAr;
  final String? category;

  @override
  bool operator ==(Object other) => other is IndexOption && other.id == id;

  @override
  int get hashCode => id.hashCode;
}

/// قائمة احتياطيّة حين يتعذّر الكتالوج: معرّفات المؤشّرات التي يخدمها
/// raster-service فعلاً (تطابق FALLBACK_RENDERABLE في الويب). أسماء فقط، لا قيم.
const List<IndexOption> kFallbackIndexOptions = [
  IndexOption(id: 'ndvi', nameAr: 'NDVI', category: 'vegetation'),
  IndexOption(id: 'ndwi', nameAr: 'NDWI', category: 'water'),
  IndexOption(id: 'ndmi', nameAr: 'NDMI (الرطوبة)', category: 'water'),
  IndexOption(id: 'evi', nameAr: 'EVI', category: 'vegetation'),
  IndexOption(id: 'ndre', nameAr: 'NDRE', category: 'vegetation'),
  IndexOption(id: 'savi', nameAr: 'SAVI', category: 'vegetation'),
  IndexOption(id: 'msi', nameAr: 'MSI (الإجهاد المائي)', category: 'water'),
  IndexOption(id: 'salinity', nameAr: 'الملوحة (SI)', category: 'soil'),
];

/// نقطة في السلسلة الزمنيّة لمؤشّر.
class IndexPoint {
  const IndexPoint({required this.date, required this.mean, this.cloudPct});

  final DateTime date;
  final double mean;

  /// نسبة الغيوم إن أرسلها الخادم (null = غير مُبلَّغ).
  final double? cloudPct;
}

/// سلسلة زمنيّة لمؤشّر واحد لحقل واحد.
class IndexSeries {
  const IndexSeries({
    required this.fieldId,
    required this.index,
    required this.available,
    required this.points,
    this.droneCount = 0,
    this.noteAr,
  });

  /// يتجاهل النقاط بلا تاريخ صالح أو بلا متوسّط رقميّ (لا نقاط مختلقة)،
  /// ويرتّبها زمنيّاً.
  factory IndexSeries.fromJson(
    String fieldId,
    String index,
    Map<String, dynamic> j,
  ) {
    if (j['field_id'] != null && j['field_id'] != fieldId) {
      throw const FormatException('سلسلة الصور لا تخص الحقل المختار.');
    }
    final pts = <IndexPoint>[];
    var drones = 0;
    final raw = j['points'];
    if (j['available'] != false && raw is List) {
      for (final e in raw.whereType<Map>()) {
        final rawDate = e['datetime'] ?? e['date'];
        if (rawDate is! String || rawDate.length < 10) continue;
        // Dart normalizes e.g. 30 February into March. A selected image
        // day must correspond to the day actually present in the series.
        final day = rawDate.substring(0, 10);
        if (DateTime.tryParse(day)?.toIso8601String().split('T').first != day) {
          continue;
        }
        final d = DateTime.tryParse(rawDate);
        final mean = _num(e['mean']);
        if (d == null || mean == null) continue;
        // صورة لم تعتمدها raster-service: لا «آخر قيمة» منها ولا خطّ يمرّ بها.
        if (e['quality_gate_passed'] == false) continue;
        // صورة درون معتمَدة قياسُ يومها: لا خطّ يصلها بصور القمر ولا «آخر قيمة» بينها.
        if (e['drone_image'] == true) {
          drones++;
          continue;
        }
        pts.add(
          IndexPoint(
            date: d,
            mean: mean,
            cloudPct: _num(e['cloud_pct'] ?? e['cloudy_pct']),
          ),
        );
      }
      pts.sort((a, b) => a.date.compareTo(b.date));
    }
    final note = j['note_ar'] ?? j['note'];
    return IndexSeries(
      fieldId: fieldId,
      index: index,
      available: pts.isNotEmpty,
      points: pts,
      droneCount: drones,
      noteAr: note is String && note.isNotEmpty ? note : null,
    );
  }

  final String fieldId;
  final String index;
  final bool available;
  final List<IndexPoint> points;

  /// صور درون معتمَدة خارج الرسم (ADR-0061).
  final int droneCount;
  final String? noteAr;

  String? get droneNoteAr => droneCount == 0
      ? null
      : 'صور درون خارج الرسم: $droneCount؛ لا تُقارَن بصور القمر.';

  IndexPoint? get latest => points.isEmpty ? null : points.last;
}

/// قراءة مؤشّر لحظيّة من vegetation /v1/analyze (indices.{id}).
class IndicatorReading {
  const IndicatorReading({
    required this.id,
    required this.value,
    this.unit,
    this.estimated = false,
    this.actualIndicator,
    this.formulaRef,
  });

  final String id;
  final double? value;

  /// الوحدة المعروضة (null لعديم الأبعاد — لا نعرض "dimensionless").
  final String? unit;

  /// true حين المصدر تقدير لا raster حقيقيّ.
  final bool estimated;

  /// هويّة القيمة التي سمّاها المنتج؛ لا نستنتج MSAVI من مفتاح savi القديم وحده.
  final String? actualIndicator;
  final String? formulaRef;

  String get displayIndicator => valueIndicatorId;
  String get valueIndicatorId => actualIndicator ?? id;

  String? get identityNoteAr =>
      actualIndicator != null && actualIndicator != id
      ? 'القيمة ${actualIndicator!.toUpperCase()}؛ وردت باسم ${id.toUpperCase()}.'
      : null;

  String? get captionAr {
    final parts = [
      if (estimated) 'تقدير',
      if (identityNoteAr != null) identityNoteAr!,
      if (formulaRef != null) 'الصيغة المعلنة: $formulaRef',
    ];
    return parts.isEmpty ? null : parts.join(' · ');
  }
}

/// تصنيف الغطاء كما يُصدره الخادم (health.*). خدمة الغطاء تُعلن صراحةً أنّ تصنيف
/// NDVI وحده **خضرة غطاء** لا حكم صحّة (`semantics=canopy_greenness`،
/// `agronomic_health_assessed=false` مع سبب الامتناع وملاحظة عربيّة). كانت هذه الحقول
/// تُسقَط فيُعرض التصنيف تحت «صحّة الغطاء» — قرار المالك 2026-12-05 (R1 AG-05).
class HealthLabel {
  const HealthLabel({
    required this.status,
    required this.labelAr,
    this.semantics,
    this.noteAr,
    this.abstentionReason,
    this.agronomicHealthAssessed,
  });
  final String status; // excellent/good/fair/poor/critical
  final String labelAr;

  /// canopy_greenness | canopy_greenness_and_moisture_index | null (خادم أقدم).
  final String? semantics;
  final String? noteAr;
  final String? abstentionReason;
  final bool? agronomicHealthAssessed;

  /// true حين يقول الخادم إنّ التصنيف ليس حكم صحّة زراعيّاً.
  bool get isGreennessOnly =>
      agronomicHealthAssessed == false ||
      (semantics?.startsWith('canopy_greenness') ?? false);

  /// يظهر الامتناع حتى عندما لا يرسل الفرع المركّب note_ar.
  String get displayNoteAr {
    final abstention =
        abstentionReason == 'crop_stage_and_season_context_unavailable'
        ? 'لم تُقيَّم صحّة المحصول لغياب مرحلة النموّ والموسم.'
        : isGreennessOnly
        ? 'لم تُقيَّم صحّة المحصول؛ المعروض تصنيف لخضرة الغطاء فقط.'
        : kGreennessOnlyNoteAr;
    return [if (noteAr != null) noteAr!, abstention].toSet().join(' ');
  }
}

/// لقطة المؤشّرات الحاليّة لحقل.
class IndicatorSnapshot {
  const IndicatorSnapshot({
    required this.fieldId,
    required this.readings,
    this.health,
    this.observedAt,
  });

  /// يقرأ الشكل الفعليّ (indices خريطة {value, unit, source, estimated}) ويتسامح
  /// مع الشكلين القديمين (قائمة indicators أو مفاتيح رقميّة عليا).
  factory IndicatorSnapshot.fromJson(String fieldId, Map<String, dynamic> j) {
    final out = <IndicatorReading>[];
    DateTime? observed;
    final indices = j['indices'];
    if (indices is Map) {
      indices.forEach((k, v) {
        if (v is Map) {
          final unit = v['unit'];
          out.add(
            IndicatorReading(
              id: '$k',
              value: _num(v['value']),
              unit: _displayUnit(unit),
              estimated: v['estimated'] == true,
              actualIndicator: _text(v['actual_indicator']),
              formulaRef: _text(v['formula_ref']),
            ),
          );
          final at = DateTime.tryParse('${v['data_available_at'] ?? ''}');
          if (at != null && (observed == null || at.isAfter(observed!))) {
            observed = at;
          }
        } else if (v is num) {
          out.add(IndicatorReading(id: '$k', value: v.toDouble()));
        }
      });
    } else if (j['indicators'] is List) {
      for (final m in (j['indicators'] as List).whereType<Map>()) {
        out.add(
          IndicatorReading(
            id: '${m['id'] ?? m['name'] ?? ''}',
            value: _num(m['value']),
            unit: _displayUnit(m['unit']),
            actualIndicator: _text(m['actual_indicator']),
            formulaRef: _text(m['formula_ref']),
          ),
        );
      }
    } else {
      j.forEach((k, v) {
        if (v is num) out.add(IndicatorReading(id: k, value: v.toDouble()));
      });
    }
    HealthLabel? health;
    final h = j['health'];
    if (h is Map) {
      final label = h['label_ar'];
      final status = h['status'];
      if (label is String && label.isNotEmpty) {
        final semantics = h['semantics'];
        final note = h['note_ar'];
        final abstention = h['abstention_reason'];
        final assessed = h['agronomic_health_assessed'];
        health = HealthLabel(
          status: status is String ? status : '',
          labelAr: label,
          semantics: semantics is String && semantics.isNotEmpty ? semantics : null,
          noteAr: note is String && note.isNotEmpty ? note : null,
          abstentionReason:
              abstention is String && abstention.isNotEmpty ? abstention : null,
          agronomicHealthAssessed: assessed is bool ? assessed : null,
        );
      }
    }
    return IndicatorSnapshot(
      fieldId: fieldId,
      readings: out,
      health: health,
      observedAt: observed,
    );
  }

  final String fieldId;
  final List<IndicatorReading> readings;
  final HealthLabel? health;
  final DateTime? observedAt;

  IndicatorReading? reading(String id) {
    for (final r in readings) {
      if (r.id == id) return r;
    }
    return null;
  }
}

String? _displayUnit(Object? unit) {
  if (unit is! String || unit.isEmpty) return null;
  if (unit == 'dimensionless') return null;
  if (unit == 'm2/m2') return 'م²/م²';
  return unit;
}
