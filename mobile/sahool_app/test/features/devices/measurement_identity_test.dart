import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/devices/data/devices_models.dart';

void main() {
  test('keeps depth and provenance separate through delayed retries', () {
    TelemetryPoint point([Map<String, dynamic> overrides = const {}]) =>
        TelemetryPoint.fromJson({
          'device_id': 'probe',
          'sensor_type': 'soil_moisture',
          'value': 21.5,
          'unit': '%',
          'depth_from_cm': 0,
          'depth_to_cm': 20,
          'channel_id': 'a',
          'calibration_id': 'v1',
          'recorded_at': '2026-12-24T11:00:00Z',
          'recorded_at_declared': true,
          'received_at': '2026-12-24T12:00:00Z',
          'measurement_key': 'recent',
          ...overrides,
        });

    final old = point({
      'measurement_key': 'old',
      'recorded_at': '2026-12-24T10:00:00Z',
      'received_at': '2026-12-24T14:00:00Z',
    });
    final series = SensorSeries.group([
      point(),
      point({'depth_from_cm': 20, 'depth_to_cm': 40}),
      point({'unit': 'm3/m3'}),
      point({'channel_id': 'b'}),
      point({'calibration_id': 'v2'}),
      point({'device_id': 'other'}),
      point({'recorded_at_declared': false}),
      old,
      old,
    ]);

    expect(series, hasLength(7));
    final shallow = series.singleWhere((s) => s.points.length == 2);
    expect(shallow.points.first, old);
    expect(shallow.latest!.receivedAt, DateTime.utc(2026, 12, 24, 12));
    expect(shallow.label, contains('0.0–20.0 سم'));
    expect(shallow.label, contains('v1'));
  });

  test('a second value for one instant never replaces the first', () {
    TelemetryPoint point(double value, {bool? conflict}) =>
        TelemetryPoint.fromJson({
          'device_id': 'probe',
          'sensor_type': 'soil_moisture',
          'value': value,
          'unit': '%',
          'recorded_at': '2026-12-24T11:00:00Z',
          'measurement_key': 'k$value',
          'measurement_conflict': ?conflict,
        });

    for (final raw in [
      [point(22), point(55, conflict: true), point(44, conflict: true)],
      [point(55, conflict: true), point(44, conflict: true), point(22)],
    ]) {
      final series = SensorSeries.group(raw);
      expect(series, hasLength(2));
      expect(series.first.latest!.value, 22);
      expect(series.first.label, isNot(contains('قيمة ثانية')));
      expect(series.last.points, hasLength(2));
      expect(series.last.label, contains('قيمة ثانية مختلفة للوقت نفسه'));
    }
  });
}
