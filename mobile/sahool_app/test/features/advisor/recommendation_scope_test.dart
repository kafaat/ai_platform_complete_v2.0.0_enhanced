import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/advisor/presentation/recommendations_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/widgets/field_picker.dart';

import '../../core/fake_http.dart';
import 'advisor_test_helpers.dart';

const _a = FieldChoice(id: 'a', name: 'أ');
const _b = FieldChoice(id: 'b', name: 'ب');
const _ok = FakeReply(200, {'recommendations': []});

void main() {
  for (final stale in [
    const FakeReply(200, {'delivered': true, 'rec_id': 'old'}),
    const FakeReply(422, {'detail': 'field_not_in_farm'}),
  ]) {
    test(
      'A → B → A: late ${stale.status} cannot end the new request',
      () async {
        final first = Completer<FakeReply>();
        final second = Completer<FakeReply>();
        var postCount = 0;
        final api = fakeAdvisorApi(
          FakeAdapter((options) async {
            if (options.method == 'GET') return _ok;
            return (++postCount == 1 ? first : second).future;
          }),
        );
        final cubit = RecommendationsCubit(api);
        addTearDown(cubit.close);
        await cubit.selectField(_a);
        final old = cubit.requestEngine(crop: 'قمح');
        await cubit.selectField(_b);
        expect(cubit.state.requesting, isFalse);
        await cubit.selectField(_a);
        final current = cubit.requestEngine(crop: 'شعير');
        first.complete(stale);
        await old;
        expect(cubit.state.requesting, isTrue);
        expect(cubit.state.engine, isNull);
        expect(cubit.state.engineError, isNull);
        await cubit.requestEngine(crop: 'شعير');
        second.complete(
          const FakeReply(200, {
            'delivered': true,
            'rec_id': 'new',
            'persisted': true,
          }),
        );
        await current;
        expect(postCount, 2);
        expect(cubit.state.engine?.recId, 'new');
        expect(cubit.state.requesting, isFalse);
      },
    );
  }

  test(
    'late field metadata and column cannot replace the latest selection',
    () async {
      final oldMetadata = Completer<List<Map<String, dynamic>>>();
      final oldColumn = Completer<FakeReply>();
      var gets = 0;
      final api = fakeAdvisorApi(
        FakeAdapter((_) async {
          if (++gets == 1) return oldColumn.future;
          return const FakeReply(200, {'recommendations': [], 'crop': 'شعير'});
        }),
      );
      final cubit = RecommendationsCubit(
        api,
        fieldLoader: () => oldMetadata.future,
      );
      addTearDown(cubit.close);
      final old = cubit.openWithFieldId('a');
      await cubit.selectField(_b);
      await cubit.selectField(_a);
      oldMetadata.complete([
        {'field_id': 'a', 'name': 'old name'},
      ]);
      oldColumn.complete(
        const FakeReply(200, {'recommendations': [], 'crop': 'old crop'}),
      );
      await old;
      expect(cubit.state.field?.name, 'أ');
      expect(cubit.state.column?.crop, 'شعير');
      expect(cubit.state.resolvingField, isFalse);
    },
  );

  test('a refreshed season invalidates the previous decision', () async {
    var season = 's1';
    final api = fakeAdvisorApi(
      FakeAdapter((request) async {
        if (request.method == 'GET') {
          return FakeReply(200, {'season_id': season, 'recommendations': []});
        }
        return const FakeReply(200, {
          'field_id': 'a',
          'season_id': 's1',
          'rec_id': 'r',
          'delivered': true,
          'persisted': true,
        });
      }),
    );
    final cubit = RecommendationsCubit(api);
    addTearDown(cubit.close);
    await cubit.selectField(_a);
    await cubit.requestEngine(crop: 'قمح');
    expect(cubit.state.engine?.canFollowUp, isTrue);
    season = 's2';
    await cubit.load();
    expect(cubit.state.engine, isNull);
    await cubit.requestEngine(crop: 'قمح');
    expect(cubit.state.engineError, isNotNull);
    expect(cubit.state.engine, isNull);
  });

  test(
    'a response for a different field never becomes a recommendation',
    () async {
      final api = fakeAdvisorApi(
        FakeAdapter(
          (_) async => const FakeReply(200, {
            'field_id': 'b',
            'recommendations': [],
            'delivered': true,
          }),
        ),
      );
      final cubit = RecommendationsCubit(api);
      addTearDown(cubit.close);
      await cubit.selectField(_a);
      expect(cubit.state.columnPhase, LoadPhase.failed);
      expect(cubit.state.column, isNull);
      await cubit.requestEngine(crop: 'قمح');
      expect(cubit.state.engine, isNull);
      expect(cubit.state.engineError, isNotNull);
    },
  );
}
