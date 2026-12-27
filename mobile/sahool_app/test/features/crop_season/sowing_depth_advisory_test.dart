import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/crop_season/data/sowing_depth_advisory.dart';

Map<String, dynamic> payload() => {
  'field_id': 'f', 'season_id': 's', 'input_source': 'field_observations',
  'operational_eligible': false, 'recommended_depth_mm': null,
  'candidate_range_mm': null, 'status': 'reference_only',
  'source': 'reference', 'reference_range_mm': {'min': 20, 'max': 50},
  'field_context': {
    'status': 'hold', 'hold_reasons': ['not_calibrated'], 'hold_reasons_ar': ['لم تُختبر محلياً'],
    'observations': <Map<String, dynamic>>[],
  },
};

SowingDepthAdvisory parse(Map<String, dynamic> json) =>
    SowingDepthAdvisory.fromJson(json, fieldId: 'f', seasonId: 's');

void main() {
  test('reference and hold are preserved', () {
    final d = parse(payload());
    expect(d.minMm, 20);
    expect(d.maxMm, 50);
    expect(d.holdReasons, ['لم تُختبر محلياً']);
  });
  test('the scope and the recorded conditions are carried, and a reason without words is refused', () {
    final json = {...payload(), 'source_scope': 'فيلزم رأيُ مختصّ'};
    (json['field_context'] as Map)['observations'] = [
      {'observation_id': 'a', 'property': 'ec', 'value': 25, 'unit': 'dS/m',
       'status': 'recorded_context', 'observed_at': '2026-12-20', 'decision_eligible': false},
      {'observation_id': 'c', 'property': 'ec', 'value': 4, 'unit': 'dS/m',
       'status': 'recorded_context', 'observed_at': '2026-12-01', 'decision_eligible': false},
      {'observation_id': 'b', 'property': 'ec', 'value': 3, 'unit': 'dS/m',
       'status': 'unverified_context', 'decision_eligible': false},
    ];
    final d = parse(json);
    expect(d.sourceScope, 'فيلزم رأيُ مختصّ');
    expect(d.recordedConditions, ['ملوحة العجينة المشبعة: 25 dS/m (2026-12-20)']);
    (json['field_context'] as Map)['hold_reasons_ar'] = <String>[];
    expect(() => parse(json), throwsFormatException);
  });
  test('no cross-field, cross-season, manual or executable evidence', () {
    for (final change in [
      {'field_id': 'other'}, {'season_id': null}, {'season_id': 'other'},
      {'input_source': 'manual_unverified'}, {'operational_eligible': true},
      {'recommended_depth_mm': 20}, {'candidate_range_mm': {'min': 20, 'max': 30}},
    ]) {
      expect(() => parse({...payload(), ...change}), throwsFormatException);
    }
    expect(() => parse(payload()..remove('recommended_depth_mm')), throwsFormatException);
  });
  test('placement records are separate and do not imply acceptance', () {
    final json = payload();
    final context = json['field_context'] as Map;
    final placed = {'observation_id': 'a', 'property': 'sowing_depth', 'value': 15,
       'status': 'recorded_context', 'source_type': 'field', 'unit': 'mm',
       'source_id': 'row 4', 'procedure_id': 'manual-seed-placement.v1',
       'quality_status': 'accepted', 'observed_at': '2026-12-20T05:30:00+00:00',
       'custody_status': 'authenticated_operator_report_unverified',
       'physical_verification': false, 'decision_eligible': false};
    for (final change in [
      {'source_id': ' '}, {'source_id': null}, {'procedure_id': 'lab'}, {'quality_status': 'suspect'},
      {'observed_at': null}, {'observed_at': '2026-12-20T05:30:00'}, {'source_type': 'sensor'},
      {'custody_status': null}, {'custody_status': 'verified'}, {'physical_verification': null},
      {'physical_verification': true},
      {'status': 'unverified_context', 'physical_verification': true},
    ]) {
      context['observations'] = [{...placed, ...change}];
      expect(() => parse(json), throwsFormatException, reason: '$change');
    }
    context['observations'] = [
      placed,
      {'property': 'sowing_depth', 'status': 'unverified_context',
       'custody_status': 'legacy_report_unverified', 'physical_verification': false,
       'decision_eligible': false},
    ];
    final told = parse(json).recordedPlacements.single;
    expect(told.reporterKnown, true);
    expect(told.depthMm, 15);
    expect(told.sampleId, 'row 4');
    expect(told.observedAt, DateTime.utc(2026, 12, 20, 5, 30));
    expect(parse(json).minMm, 20);
    (context['observations'] as List).add((context['observations'] as List).first);
    expect(() => parse(json), throwsFormatException);
  });
  test('invalid intervals and provenance rejected', () {
    for (final range in [
      {'min': double.nan, 'max': 50}, {'min': 50, 'max': 20},
      {'min': -1, 'max': 50}, {'min': 0, 'max': 301},
      {'min': '20', 'max': 50},
    ]) {
      expect(() => parse({...payload(), 'reference_range_mm': range}), throwsFormatException);
    }
    expect(() => parse({...payload(), 'source': null}), throwsFormatException);
  });
}
