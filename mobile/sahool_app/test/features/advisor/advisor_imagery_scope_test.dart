import 'package:flutter/material.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/advisor/advisor_paths.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_chat_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_screen.dart';

import '../../core/fake_http.dart';
import 'advisor_screen_test.dart' show ask;
import 'advisor_test_helpers.dart';

const _path = '/api/ai-agronomist/chat';
const _day = '2025-09-17';

void main() {
  testWidgets('the chosen day follows the original field on replay only', (
    tester,
  ) async {
    var n = 0;
    final adapter = FakeAdapter((o) async {
      if (o.path != _path) {
        return const FakeReply(200, {'request_replay_supported': true});
      }
      if (++n == 1) return const FakeReply(422, {'detail': 'validation'});
      return FakeReply(
        200,
        chatReply(
          fieldId: n == 2 ? 'A' : 'B',
          extra: n == 2
              ? {
                  'selected_imagery_date': _day,
                  'selected_imagery_scene_verified': false,
                }
              : null,
        ),
      );
    });
    final route = Uri.parse(
      AdvisorPaths.chatFor('A', selectedImageryDate: _day),
    );
    final history = MemoryChatHistory();
    await tester.pumpWidget(
      hostApp(
        AdvisorScreen(
          fieldId: route.queryParameters['field_id'],
          selectedImageryDate: route.queryParameters['selected_imagery_date'],
          api: fakeAdvisorApi(adapter),
          history: Future.value(history),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.textContaining('إزالة التاريخ'), findsOneWidget);
    await ask(tester, 'هل توجد صورة؟');
    final cubit = tester
        .element(find.byKey(const Key('advisor-input')))
        .read<AdvisorChatCubit>();
    expect(find.textContaining('إزالة التاريخ'), findsNothing);
    await tester.tap(find.text('أعد المحاولة'));
    await tester.pumpAndSettle();
    final first = jsonBody(adapter.to(_path).first.data);
    expect(first['field_id'], 'A');
    expect(first['selected_imagery_date'], _day);
    expect(first.containsKey('current_field_state'), isFalse);
    expect(jsonBody(adapter.to(_path).last.data), first);
    expect(find.text('لم يتأكد وجود صورة لهذا اليوم.'), findsOneWidget);
    final stored = ChatEntry.fromMap((await history.load()).last.toMap());
    expect(stored?.reply?.selectedImageryDate, _day);
    expect(stored?.reply?.sceneVerified, isFalse);
    cubit.setField('B', 'ب');
    await tester.pumpAndSettle();
    await ask(tester, 'ماذا عن الحقل الجديد؟');
    final fresh = jsonBody(adapter.to(_path).last.data);
    expect(fresh['field_id'], 'B');
    expect(fresh.containsKey('selected_imagery_date'), isFalse);
  });

  test('a mismatched date cannot appear as the selected image', () async {
    final adapter = FakeAdapter(
      (o) async => o.path != _path
          ? const FakeReply(200, {})
          : FakeReply(
              200,
              chatReply(
                fieldId: 'A',
                extra: {'selected_imagery_date': '2025-09-18'},
              ),
            ),
    );
    final cubit = AdvisorChatCubit(
      api: fakeAdvisorApi(adapter),
      history: Future.value(MemoryChatHistory()),
      fieldId: 'A',
      selectedImageryDate: _day,
    );
    addTearDown(cubit.close);
    await cubit.send('ماذا عن الصورة؟');
    expect(cubit.state.failure, isNotNull);
    expect(cubit.state.messages.single.role, ChatRole.user);
  });

  test(
    'an absent field or invalid date never becomes an image selection',
    () async {
      for (final (field, date) in [
        (null, _day),
        ('A', '2025-02-30'),
        ('A', 'invalid'),
        ('A', '2999-12-31'),
      ]) {
        final cubit = AdvisorChatCubit(
          api: fakeAdvisorApi(FakeAdapter((_) async => const FakeReply(200))),
          history: Future.value(MemoryChatHistory()),
          fieldId: field,
          selectedImageryDate: date,
        );
        expect(cubit.state.selectedImageryDate, isNull);
        await cubit.close();
      }
    },
  );
}
