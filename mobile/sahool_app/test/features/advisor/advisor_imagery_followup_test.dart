import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/features/advisor/data/advisor_api.dart';
import 'package:sahool_app/features/advisor/data/advisor_imagery.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_chat_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_screen.dart';
import 'package:sahool_app/services/auth_service.dart';

import '../../core/fake_http.dart';
import 'advisor_screen_test.dart' show ask;
import 'advisor_test_helpers.dart';

const _chat = '/api/ai-agronomist/chat';
const _packPath = '/api/v1/fields/A/ai-context-pack';
const _first = '2025-09-01';
const _second = '2025-08-31';
const _ambiguous = 'وماذا عن الثانية؟';
const _prompt = FakeReply(422, {
  'detail': {'code': 'imagery_date_required', 'message_ar': kChooseImageDay},
});
const _pack = {
  'field_id': 'A',
  'tenant_id': 'own',
  'ai_context_summary_ar': 'private-summary',
  'imagery_timeline': {
    'available': true,
    'per_indicator': {
      'ndvi': {
        'available': true,
        'dates': [
          {'date': '2025-08-31T00:10:00+03:00'},
          {'date': '2025-08-30', 'quality_gate_passed': false},
          {'date': '2025-08-29', 'drone_image': true},
          {'date': '2025-08-28', 'field_id': 'B'},
          {'date': '2025-08-27', 'tenant_id': 'other'},
          {'date': '2025-08-26', 'available': false},
          '2025-02-30',
          '2025-09-04T24:00:00Z',
          '2025-09-01BAD',
          '2999-01-01',
          _first,
        ],
      },
      'ndre': {
        'available': true,
        'dates': [_first, _second],
      },
      'ndwi': {
        'available': false,
        'dates': ['2025-08-25'],
      },
    },
  },
};
const _health = FakeReply(200, {'request_replay_supported': true});
const _input = Key('advisor-input');

FakeReply _answer([String? date]) => FakeReply(
  200,
  chatReply(
    fieldId: 'A',
    answer: 'إجابة الحقل',
    extra: {
      'tenant_id': 'own',
      if (date != null) 'selected_imagery_date': date,
      if (date != null) 'selected_imagery_scene_verified': true,
      if (date != null) 'selected_imagery_measurements_available': true,
    },
  ),
);

void main() {
  test(
    'imagery choices keep the source calendar day and reject invalid scope or dates',
    () {
      List<String> days(Map<String, dynamic> pack) => advisorImageryDays(
        pack,
        tenantId: 'own',
        fieldId: 'A',
        now: DateTime.utc(2025, 12),
      );
      expect(days(_pack), [_first, _second]);
      expect(days({..._pack, 'field_id': 'B'}), isEmpty);
      expect(days({..._pack, 'tenant_id': 'other'}), isEmpty);
      expect(
        days({
          ..._pack,
          'imagery_timeline': {'available': false},
        }),
        isEmpty,
      );
    },
  );

  testWidgets(
    'clarification preserves the draft and needs explicit image selection and send',
    (tester) async {
      FlutterSecureStorage.setMockInitialValues({});
      await AuthService.instance.saveToken(
        fakeJwt(const Duration(hours: 1)),
        profile: {'tenant_id': 'own', 'user_id': 'person'},
      );
      addTearDown(AuthService.instance.clearAuth);
      var calls = 0;
      final adapter = FakeAdapter((o) async {
        if (o.path == _packPath) return const FakeReply(200, _pack);
        if (o.path != _chat) return _health;
        return switch (++calls) {
          1 => _answer(_first),
          2 => _prompt,
          3 => _answer(_second),
          _ => _answer(),
        };
      });
      final history = MemoryChatHistory();
      await tester.pumpWidget(
        hostApp(
          AdvisorScreen(
            fieldId: 'A',
            selectedImageryDate: _first,
            api: fakeAdvisorApi(adapter),
            history: Future.value(history),
          ),
        ),
      );
      await tester.pumpAndSettle();
      await ask(tester, 'ما النتيجة في هذه الصورة؟');
      expect(find.textContaining('إزالة التاريخ'), findsNothing);
      await ask(tester, _ambiguous);
      final cubit = tester.element(find.byKey(_input)).read<AdvisorChatCubit>();
      expect(cubit.state.failure, isNull);
      expect(
        tester.widget<TextField>(find.byKey(_input)).controller!.text,
        _ambiguous,
      );
      expect(find.text(kChooseImageDay), findsOneWidget);
      expect(find.text('أعد المحاولة'), findsNothing);
      expect(adapter.to(_packPath), isEmpty);
      await tester.tap(find.byTooltip('إرسال'));
      await tester.pumpAndSettle();
      expect(adapter.to(_chat), hasLength(2));
      await tester.tap(find.byTooltip('اختيار تاريخ الصورة'));
      await tester.pumpAndSettle();
      expect(find.text(_second), findsOneWidget);
      expect(find.textContaining('private-'), findsNothing);
      await tester.tap(find.text(_second));
      await tester.pumpAndSettle();
      expect(adapter.to(_chat), hasLength(2));
      expect(
        adapter.to(_packPath).single.queryParameters['include_weather'],
        false,
      );
      expect(cubit.state.selectedImageryDate, _second);
      await tester.tap(find.byTooltip('إرسال'));
      await tester.pumpAndSettle();
      expect(cubit.state.selectedImageryDate, isNull);
      expect(
        tester.widget<TextField>(find.byKey(_input)).controller!.text,
        isEmpty,
      );
      expect(
        (await history.load()).where((e) => e.text == _ambiguous),
        hasLength(1),
      );
      await ask(tester, 'أريد الحالة الحالية');
      final posts = adapter.to(_chat);
      expect(posts.map((o) => jsonBody(o.data)['selected_imagery_date']), [
        _first,
        null,
        _second,
        null,
      ]);
      expect(
        posts.map((o) => o.headers[kIdempotencyHeader]).toSet(),
        hasLength(4),
      );
      expect(jsonBody(posts[2].data), {
        'question': _ambiguous,
        'field_id': 'A',
        'language': 'ar',
        'final_k': 5,
        'selected_imagery_date': _second,
      });
    },
  );

  test(
    'a missing date list does not prevent an independent question',
    () async {
      final adapter = FakeAdapter(
        (o) async => o.path == _packPath
            ? const FakeReply(503, {})
            : o.path == _chat
            ? _answer()
            : _health,
      );
      final cubit = AdvisorChatCubit(
        tenantId: 'own',
        fieldId: 'A',
        api: fakeAdvisorApi(adapter),
        history: Future.value(MemoryChatHistory()),
      );
      addTearDown(cubit.close);
      await cubit.chooseImageDay((_) async => fail('no dates expected'));
      expect(cubit.state.inputError, isNotNull);
      await cubit.send('هل يوجد موسم؟');
      expect(cubit.state.messages.last.text, 'إجابة الحقل');
      expect(adapter.to(_packPath), hasLength(1));
      expect(
        jsonBody(
          adapter.to(_chat).single.data,
        ).containsKey('selected_imagery_date'),
        isFalse,
      );
    },
  );

  test(
    'a picker result cannot cross A to B to A or a session change',
    () async {
      final tokens = MemoryTokenStore(
        accessToken: fakeJwt(const Duration(hours: 1)),
        owner: 'own/user',
      );
      final adapter = FakeAdapter((o) async => const FakeReply(200, _pack));
      final cubit = AdvisorChatCubit(
        tenantId: 'own',
        fieldId: 'A',
        api: AdvisorApi(testClient(adapter, tokens)),
        history: Future.value(MemoryChatHistory()),
      );
      addTearDown(cubit.close);
      await cubit.chooseImageDay((choices) async {
        cubit.setField('B', 'ب');
        cubit.setField('A', 'أ');
        return choices.first;
      });
      expect(cubit.state.selectedImageryDate, isNull);
      await cubit.chooseImageDay((choices) async {
        tokens.switchOwner(
          'another/user',
          access: fakeJwt(const Duration(hours: 1)),
        );
        return choices.last;
      });
      expect(cubit.state.selectedImageryDate, isNull);
      expect(await cubit.send(_ambiguous), isFalse);
      expect(adapter.to(_chat), isEmpty);
    },
  );

  test(
    'a delayed picker is discarded when chat proceeds without a date',
    () async {
      final gate = Completer<FakeReply>();
      final started = Completer<void>();
      final adapter = FakeAdapter((o) async {
        if (o.path == _packPath) {
          started.complete();
          return gate.future;
        }
        return o.path == _chat ? _answer() : _health;
      });
      final cubit = AdvisorChatCubit(
        tenantId: 'own',
        fieldId: 'A',
        api: fakeAdvisorApi(adapter),
        history: Future.value(MemoryChatHistory()),
      );
      addTearDown(cubit.close);
      final loading = cubit.chooseImageDay((_) async => fail('stale picker'));
      await started.future;
      await cubit.send('السؤال الحالي');
      gate.complete(const FakeReply(200, _pack));
      await loading;
      expect(cubit.state.messages.last.text, 'إجابة الحقل');
      expect(cubit.state.selectedImageryDate, isNull);
    },
  );

  test('a dated failure is not retried after changing fields', () async {
    final adapter = FakeAdapter(
      (o) async => o.path == _chat
          ? const FakeReply.fail(DioExceptionType.receiveTimeout)
          : _health,
    );
    final cubit = AdvisorChatCubit(
      tenantId: 'own',
      fieldId: 'A',
      selectedImageryDate: _first,
      api: fakeAdvisorApi(adapter),
      history: Future.value(MemoryChatHistory()),
    );
    addTearDown(cubit.close);
    await cubit.send('ما حال الصورة؟');
    expect(cubit.state.failure?.selectedImageryDate, _first);
    cubit.setField('B', 'ب');
    await cubit.retry();
    expect(cubit.state.failure, isNull);
    expect(cubit.state.selectedImageryDate, isNull);
    expect(adapter.to(_chat), hasLength(1));
  });

  testWidgets(
    'an existing chat route does not restore the previous session image',
    (tester) async {
      final tokens = MemoryTokenStore(
        accessToken: fakeJwt(const Duration(hours: 1)),
        owner: 'own/user',
      );
      final api = AdvisorApi(
        testClient(FakeAdapter((o) async => _health), tokens),
      );
      Widget route() => hostApp(
        AdvisorScreen(
          fieldId: 'A',
          selectedImageryDate: _first,
          api: api,
          history: Future.value(MemoryChatHistory()),
        ),
      );
      await tester.pumpWidget(route());
      await tester.pumpAndSettle();
      expect(find.textContaining('إزالة التاريخ'), findsOneWidget);
      tokens.switchOwner(
        'other/user',
        access: fakeJwt(const Duration(hours: 1)),
      );
      await tester.pumpWidget(route());
      await tester.pumpAndSettle();
      final cubit = tester.element(find.byKey(_input)).read<AdvisorChatCubit>();
      expect(cubit.state.fieldId, isNull);
      expect(cubit.state.selectedImageryDate, isNull);
      expect(find.textContaining('إزالة التاريخ'), findsNothing);
    },
  );
  for (final delayed in ['health', 'response']) {
    test(
      'dated request superseded during $delayed cannot cross field scope',
      () async {
        final wait = Completer<FakeReply>();
        final started = Completer<void>();
        final adapter = FakeAdapter((o) async {
          if ((o.path == _chat) == (delayed == 'response')) {
            started.complete();
            return wait.future;
          }
          return o.path == _chat ? _answer(_first) : _health;
        });
        final cubit = AdvisorChatCubit(
          tenantId: 'own',
          fieldId: 'A',
          selectedImageryDate: _first,
          api: fakeAdvisorApi(adapter),
          history: Future.value(MemoryChatHistory()),
        );
        addTearDown(cubit.close);
        final request = cubit.send('ما تفاصيل الصورة؟');
        await started.future;
        cubit.setField('B', 'ب');
        cubit.setField('A', 'أ');
        wait.complete(delayed == 'health' ? _health : _answer(_first));
        await request;
        expect(adapter.to(_chat), hasLength(delayed == 'health' ? 0 : 1));
        expect(cubit.state.selectedImageryDate, isNull);
        expect(cubit.state.failure, isNull);
        expect(cubit.state.sending, isFalse);
        expect(cubit.state.messages, hasLength(1));
      },
    );
  }

  testWidgets(
    'a manual retry returning imagery_date_required restores an editable draft only',
    (tester) async {
      var calls = 0;
      final adapter = FakeAdapter((o) async {
        if (o.path != _chat) return _health;
        return switch (++calls) {
          1 => const FakeReply.fail(DioExceptionType.receiveTimeout),
          2 => _prompt,
          _ => _answer(),
        };
      });
      await tester.pumpWidget(
        hostApp(
          AdvisorScreen(
            fieldId: 'A',
            api: fakeAdvisorApi(adapter),
            history: Future.value(MemoryChatHistory()),
          ),
        ),
      );
      await tester.pumpAndSettle();
      await ask(tester, _ambiguous);
      await tester.tap(find.text('أعد المحاولة'));
      await tester.pumpAndSettle();
      expect(find.text('أعد المحاولة'), findsNothing);
      expect(
        tester.widget<TextField>(find.byKey(_input)).controller!.text,
        _ambiguous,
      );
      expect(adapter.to(_chat), hasLength(2));
      await ask(tester, 'ما الحالة الحالية للحقل؟');
      expect(find.text('إجابة الحقل'), findsOneWidget);
      final keys = adapter
          .to(_chat)
          .map((e) => e.headers[kIdempotencyHeader])
          .toList();
      expect(keys[0], keys[1]);
      expect(keys[2], isNot(keys[1]));
    },
  );
}
