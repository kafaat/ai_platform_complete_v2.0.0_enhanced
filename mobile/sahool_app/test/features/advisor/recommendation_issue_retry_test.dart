import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/features/advisor/data/advisor_api.dart';
import 'package:sahool_app/features/advisor/presentation/recommendations_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/widgets/field_picker.dart';

import '../../core/fake_http.dart';
import 'advisor_test_helpers.dart';
import 'recommendations_test.dart' show pumpRecs;

const _field = FieldChoice(id: 'a', name: 'أ', farmId: 'farm-a');
const _issue = '/api/v1/recommendations/for-field';
const _column = FakeReply(200, {'season_id': 's1', 'recommendations': []});
const _saved = FakeReply(200, {
  'rec_id': 'r',
  'delivered': true,
  'persisted': true,
});
FakeReply _conflict(String reason) => FakeReply(409, {
  'detail': {'code': 'idempotency_conflict', 'reason': reason},
});
List<String> _keys(FakeAdapter adapter) => adapter
    .to(_issue)
    .map((r) => r.headers[kIdempotencyHeader] as String)
    .toList();

void main() {
  test(
    'manual retries after connection loss, unavailable and pending use the same UUID',
    () async {
      var n = 0;
      var outage = false;
      final adapter = FakeAdapter((o) async {
        if (o.method == 'GET') {
          return outage
              ? const FakeReply.fail(DioExceptionType.connectionError)
              : _column;
        }
        return switch (++n) {
          1 => const FakeReply.fail(DioExceptionType.connectionError),
          2 => const FakeReply(503, {'detail': 'recommendation_not_stored'}),
          3 => _conflict('in_progress'),
          _ => _saved,
        };
      });
      final cubit = RecommendationsCubit(fakeAdvisorApi(adapter));
      addTearDown(cubit.close);
      await cubit.selectField(_field);
      for (var i = 1; i <= 4; i++) {
        await cubit.requestEngine(crop: 'قمح', growthStage: 'إشطاء');
        expect(adapter.to(_issue), hasLength(i));
        if (i == 1) {
          outage = true;
          await cubit.load();
        }
        expect(cubit.state.issueConflict, isFalse);
      }
      expect(cubit.state.engine?.canFollowUp, isTrue);
      final keys = _keys(adapter);
      expect(keys.toSet(), hasLength(1));
      expect(
        keys.first,
        matches(
          RegExp(
            r'^[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$',
          ),
        ),
      );
      for (final request in adapter.to(_issue)) {
        expect(request.extra[kDisableTransientRetryExtra], isTrue);
        expect(request.extra[kDurableRetryExtra], isNot(true));
        expect(jsonBody(request.data), jsonBody(adapter.to(_issue).first.data));
      }
      await cubit.requestEngine(crop: 'قمح', growthStage: 'إشطاء');
      expect(_keys(adapter).last, isNot(keys.first));
    },
  );

  test(
    'a changed payload, season, selection or account cannot reuse a pending key',
    () async {
      var season = 's1';
      final tokens = MemoryTokenStore(
        accessToken: fakeJwt(const Duration(hours: 1)),
        owner: 'tenant/one',
      );
      final adapter = FakeAdapter(
        (o) async => o.method == 'GET'
            ? FakeReply(200, {'season_id': season, 'recommendations': []})
            : const FakeReply.fail(DioExceptionType.receiveTimeout),
      );
      final api = AdvisorApi(testClient(adapter, tokens));
      final cubit = RecommendationsCubit(api);
      addTearDown(cubit.close);
      await cubit.selectField(_field);
      await cubit.requestEngine(crop: 'قمح');
      await cubit.requestEngine(crop: 'قمح', growthStage: 'إشطاء');
      await cubit.requestEngine(crop: 'ذرة', growthStage: 'إشطاء');
      season = 's2';
      await cubit.load();
      await cubit.requestEngine(crop: 'ذرة', growthStage: 'إشطاء');
      await cubit.selectField(const FieldChoice(id: 'b', name: 'ب'));
      await cubit.requestEngine(crop: 'ذرة', growthStage: 'إشطاء');
      tokens.switchOwner(
        'tenant/two',
        access: fakeJwt(const Duration(hours: 1), sub: 'two'),
      );
      await cubit.requestEngine(crop: 'ذرة', growthStage: 'إشطاء');
      expect(cubit.state.field, isNull);
      expect(cubit.state.engineError, isNull);
      expect(cubit.state.column, isNull);
      expect(_keys(adapter), hasLength(5));
      final other = RecommendationsCubit(api);
      addTearDown(other.close);
      await other.selectField(const FieldChoice(id: 'b', name: 'ب'));
      await other.requestEngine(crop: 'ذرة', growthStage: 'إشطاء');
      expect(_keys(adapter).toSet(), hasLength(6));
    },
  );

  for (final reason in [
    'payload_mismatch',
    'retention_expired',
    'unknown_conflict',
  ]) {
    testWidgets(
      '409 $reason: refresh only reads and never issues a replacement',
      (tester) async {
        final adapter = FakeAdapter(
          (o) async => o.method == 'GET' ? _column : _conflict(reason),
        );
        await pumpRecs(tester, adapter);
        for (final label in ['اطلب توصية', 'حدّث توصيات الحقل']) {
          await tester.ensureVisible(find.text(label));
          await tester.pumpAndSettle();
          await tester.tap(find.text(label));
          await tester.pumpAndSettle();
          expect(adapter.to(_issue), hasLength(1));
        }
        expect(find.text('اطلب توصية'), findsOneWidget);
        expect(adapter.requests.where((o) => o.method == 'GET'), hasLength(2));
      },
    );
  }
}
