// صورٌ تعذّرت قراءتها تُسمّى، ولا تظهر كأنّ الحقل بلا صور.
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/crop_season/data/season_models.dart';
import 'package:sahool_app/features/crop_season/presentation/season_state_screen.dart';

import '../../core/fake_http.dart';
import 'crop_season_screen_test.dart' show apiFor, bigScreen, host;

const _ndviLabel = 'مؤشّر الغطاء النباتيّ (NDVI)';

Future<void> _open(WidgetTester t, Map<String, dynamic> state) async {
  bigScreen(t);
  final adapter = FakeAdapter((o) async {
    if (o.method == 'GET' && o.path == '/api/v1/fields/f1/seasons/ssn_1/state') {
      return FakeReply(200, state);
    }
    return const FakeReply(404, {'detail': 'not found'});
  });
  await t.pumpWidget(
    host(
      SeasonStateScreen(
        fieldId: 'f1',
        season: Season.fromJson(const {
          'season_id': 'ssn_1',
          'field_id': 'f1',
          'crops': ['wheat'],
          'sowing_date': '2026-03-05',
          'status': 'active',
        }),
        api: apiFor(adapter),
      ),
    ),
  );
  await t.pumpAndSettle();
}

void main() {
  testWidgets('an outage is named and NDVI is not listed as missing', (t) async {
    await _open(t, const {
      'evidence_missing': ['ndvi', 'weather'],
      'imagery_unavailable': {'ndvi': 'raster_lookup_failed'},
    });
    expect(find.text(kImageryUnreadAr), findsOneWidget);
    expect(find.text('إشارات الطقس'), findsOneWidget);
    expect(find.textContaining(_ndviLabel), findsNothing);
    expect(find.textContaining('raster_lookup_failed'), findsNothing);
  });

  testWidgets('an unread NDMI is named', (t) async {
    await _open(t, const {
      'evidence_missing': <String>[],
      'imagery_unavailable': {'ndmi': 'raster_image_unreadable'},
    });
    expect(find.text(kNdmiUnreadAr), findsOneWidget);
    expect(find.text(kImageryUnreadAr), findsNothing);
  });

  testWidgets('a field without images keeps NDVI among the missing', (t) async {
    await _open(t, const {
      'evidence_missing': ['ndvi'],
      'imagery_unavailable': <String, dynamic>{},
    });
    expect(find.text(_ndviLabel), findsOneWidget);
    expect(find.text(kImageryUnreadAr), findsNothing);
    expect(find.text(kNdmiUnreadAr), findsNothing);
  });

  testWidgets('a server that sends no imagery state is read as before', (t) async {
    await _open(t, const {
      'evidence_missing': ['ndvi'],
    });
    expect(find.text(_ndviLabel), findsOneWidget);
    expect(find.text(kImageryUnreadAr), findsNothing);
    expect(find.text(kNdmiUnreadAr), findsNothing);
  });
}
