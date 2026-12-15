// قرار المالك 2026-12-05 (R1 AG-05): التطبيق يحمل حقول دلالة تصنيف الغطاء التي
// يُصدرها الخادم بدل إسقاطها، فلا يُعرض تصنيف NDVI وحده حكماً على صحّة المحصول.
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/satellite/data/satellite_models.dart';

void main() {
  test('preserves actual MSAVI identity and legacy SAVI key separately', () {
    final snapshot = IndicatorSnapshot.fromJson('f1', {
      'indices': {
        'savi': {
          'value': 0.42,
          'actual_indicator': 'msavi',
          'formula_ref': 'raster_quality.INDICATOR_FORMULAS.msavi',
        },
        'ndvi': {'value': 0.5},
      },
    });
    final reading = snapshot.reading('savi')!;
    expect(reading.id, 'savi');
    expect(reading.value, 0.42);
    expect(reading.actualIndicator, 'msavi');
    expect(reading.displayIndicator, 'msavi');
    expect(reading.formulaRef, 'raster_quality.INDICATOR_FORMULAS.msavi');
    expect(snapshot.reading('ndvi')!.displayIndicator, 'ndvi');
  });

  test('keeps the greenness semantics and abstention from the analyze response', () {
    final snap = IndicatorSnapshot.fromJson('f1', {
      'indices': {
        'ndvi': {'value': 0.31, 'source': 'raster-service'},
      },
      'health': {
        'status': 'poor',
        'label_ar': 'خضرة منخفضة',
        'semantics': 'canopy_greenness',
        'agronomic_health_assessed': false,
        'abstention_reason': 'crop_stage_and_season_context_unavailable',
        'note_ar': 'تصنيف لخضرة الغطاء من NDVI وحده، لا حكم على صحّة المحصول',
      },
    });
    final h = snap.health!;
    expect(h.labelAr, 'خضرة منخفضة');
    expect(h.semantics, 'canopy_greenness');
    expect(h.agronomicHealthAssessed, isFalse);
    expect(h.abstentionReason, 'crop_stage_and_season_context_unavailable');
    expect(h.noteAr, contains('لا حكم على صحّة المحصول'));
    expect(h.isGreennessOnly, isTrue);
  });

  test('an older server without the fields still parses', () {
    final snap = IndicatorSnapshot.fromJson('f1', {
      'indices': {
        'ndvi': {'value': 0.6, 'source': 'raster-service'},
      },
      'health': {'status': 'good', 'label_ar': 'جيد'},
    });
    expect(snap.health!.labelAr, 'جيد');
    expect(snap.health!.semantics, isNull);
    expect(snap.health!.noteAr, isNull);
    expect(snap.health!.isGreennessOnly, isFalse);
  });

  test('combined greenness/moisture abstention stays readable without note_ar', () {
    final snap = IndicatorSnapshot.fromJson('f1', {
      'indices': {'ndvi': {'value': 0.8}},
      'health': {
        'status': 'excellent',
        'label_ar': 'ممتاز',
        'semantics': 'canopy_greenness_and_moisture_index',
        'agronomic_health_assessed': false,
        'abstention_reason': 'crop_stage_and_season_context_unavailable',
      },
    });
    expect(snap.health!.noteAr, isNull);
    expect(snap.health!.displayNoteAr, contains('لم تُقيَّم صحّة المحصول'));
    expect(snap.health!.displayNoteAr, contains('مرحلة النموّ والموسم'));
  });

  test('declared MSAVI identity and formula survive the analyze parser', () {
    final snap = IndicatorSnapshot.fromJson('f1', {
      'indices': {
        'savi': {
          'value': 0.55,
          'actual_indicator': 'msavi',
          'formula_ref': 'raster_quality.INDICATOR_FORMULAS.msavi',
        },
      },
    });
    final r = snap.reading('savi')!;
    expect(r.valueIndicatorId, 'msavi');
    expect(r.formulaRef, 'raster_quality.INDICATOR_FORMULAS.msavi');
    expect(r.identityNoteAr, contains('القيمة MSAVI'));
    expect(r.identityNoteAr, contains('وردت باسم SAVI'));
    const legacy = IndicatorReading(id: 'savi', value: 0.55);
    expect(legacy.valueIndicatorId, 'savi');
    expect(legacy.identityNoteAr, isNull);
    expect(legacy.formulaRef, isNull);
  });
}
