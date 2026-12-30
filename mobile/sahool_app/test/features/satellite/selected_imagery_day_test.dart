import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/permissions/permissions.dart';
import 'package:sahool_app/features/fields/data/fields_api.dart';
import 'package:sahool_app/features/satellite/data/satellite_api.dart';
import 'package:sahool_app/features/satellite/data/satellite_models.dart';
import 'package:sahool_app/features/satellite/presentation/satellite_screen.dart';

import '../fields/harness.dart';
import 'satellite_screen_test.dart' show backend;

void main() {
  test('do not use an image from a different field', () {
    expect(
      () => IndexSeries.fromJson('a', 'ndvi', {'field_id': 'b'}),
      throwsFormatException,
    );
  });

  testWidgets('only real visible days can open an explicit advisor context', (
    tester,
  ) async {
    final b = backend();
    b.routes['/api/raster/v1/fields/f1/timeseries'] = (_) => ok({
      'available': true,
      'points': [
        {'datetime': '2025-01-12T01:00:00+03:00', 'mean': 0.5},
        {'datetime': '2025-03-22', 'mean': 0.4},
        {'datetime': '2025-02-30', 'mean': 0.2},
        {'datetime': '2025-04-02', 'mean': 0.6, 'drone_image': true},
        {'datetime': '2025-05-04', 'mean': 0.3, 'quality_gate_passed': false},
      ],
    });
    await tester.pumpWidget(
      host(
        SatelliteScreen(
          api: SatelliteApi(b.client),
          fieldsApi: FieldsApi(b.client),
          role: () => AppRole.viewer,
        ),
        routes: {
          '/advisor?field_id=f1&selected_imagery_date=2025-01-12': (_) =>
              const Text('selected'),
        },
      ),
    );
    await tester.pumpAndSettle();
    final menu = find.text('اسأل المستشار عن صورة محددة');
    await tester.ensureVisible(menu);
    await tester.pumpAndSettle();
    await tester.tap(menu);
    await tester.pumpAndSettle();
    expect(find.byType(PopupMenuItem<String>), findsNWidgets(2));
    await tester.tap(find.text('2025-01-12'));
    await tester.pumpAndSettle();
    expect(find.text('selected'), findsOneWidget);
  });
}
