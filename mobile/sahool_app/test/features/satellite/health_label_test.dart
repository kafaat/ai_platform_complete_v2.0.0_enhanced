// قرار المالك 2026-12-05 (R1 AG-05): التطبيق يحمل حقول دلالة تصنيف الغطاء التي
// يُصدرها الخادم بدل إسقاطها، فلا يُعرض تصنيف NDVI وحده حكماً على صحّة المحصول.
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/satellite/data/satellite_models.dart';

void main() {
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
}
