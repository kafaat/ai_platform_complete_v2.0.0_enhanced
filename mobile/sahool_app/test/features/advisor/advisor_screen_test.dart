// شاشة المستشار: answer_ar يُعرَض، «غير معايَر» حين يقوله الخادم، 422 يُعرَض
// بصدق مع «أعد المحاولة» دون تكرار السؤال، الرفض بالسياسة معلَن، ولا كاميرا آفات.
import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/features/advisor/data/advisor_api.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_chat_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_screen.dart';
import 'package:sahool_app/features/advisor/presentation/widgets/chat_bubbles.dart';

import '../../core/fake_http.dart';
import 'advisor_test_helpers.dart';

const _chatPath = '/api/ai-agronomist/chat';
const _healthPath = '/api/ai-agronomist/healthz';

Future<void> pumpAdvisor(
  WidgetTester tester,
  FakeAdapter adapter, {
  AdvisorChatHistory? history,
  String? fieldId,
}) async {
  await tester.pumpWidget(
    hostApp(
      AdvisorScreen(
        api: fakeAdvisorApi(adapter),
        history: Future.value(history ?? MemoryChatHistory()),
        fieldId: fieldId,
        fieldName: fieldId == null ? null : 'الحقل الشماليّ',
      ),
    ),
  );
  await tester.pumpAndSettle();
}

Future<void> ask(WidgetTester tester, String text) async {
  await tester.enterText(find.byKey(const Key('advisor-input')), text);
  await tester.tap(find.byTooltip('إرسال'));
  await tester.pumpAndSettle();
}

void main() {
  testWidgets('renders answer_ar, evidence and the uncalibrated label', (
    tester,
  ) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(200, chatReply(answer: 'المصادر المتاحة: RAG.')),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'متى أروي؟');

    expect(find.text('متى أروي؟'), findsOneWidget);
    expect(find.text('المصادر المتاحة: RAG.'), findsOneWidget);
    expect(find.text(kNotCalibrated), findsOneWidget);
    expect(find.textContaining('جودة الدليل: 42'), findsOneWidget);
    expect(find.text('RAG · 3'), findsOneWidget);
    expect(find.text('Knowledge Graph · غير متاح'), findsOneWidget);
    expect(find.text('يحتاج مراجعة بشريّة'), findsOneWidget);
  });

  testWidgets('shows references, missing evidence and the unsaved audit', (
    tester,
  ) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(200, chatReply(extra: evidenceGaps())),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'ما المراجع المتاحة؟');

    expect(find.byKey(const Key('advisor-citations')), findsOneWidget);
    expect(find.text('• FAO'), findsOneWidget);
    expect(find.text('إصدار 2021 · Kc · ص 12'), findsOneWidget);
    expect(find.text('• soil report.pdf'), findsOneWidget);
    expect(find.byKey(const Key('advisor-citation-link-c1')), findsOneWidget);
    expect(find.byKey(const Key('advisor-citation-link-c2')), findsNothing);
    expect(find.byKey(const Key('advisor-citation-link-c3')), findsNothing);
    expect(find.textContaining('tenant-7'), findsNothing);
    expect(
      find.text('لا توجد قاعدة معرفة مراجَعة لهذا الحساب بعد'),
      findsOneWidget,
    );
    expect(
      find.text('استُبعدت 2 مراجع غير متحقَّق من مصدرها.'),
      findsOneWidget,
    );
    expect(
      find.text(
        'أدلّة ناقصة: لا دليل مرجعيّ يسند الإجابة، فجوة معرفة: soil_ec، new_code',
      ),
      findsOneWidget,
    );
    expect(find.text('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.'), findsOneWidget);
  });

  testWidgets(
    'names held references and the remaining review reasons in Arabic',
    (tester) async {
      final adapter = FakeAdapter(
        (_) async => FakeReply(
          200,
          chatReply(
            extra: {
              'evidence_sources': [
                {
                  'key': 'rag',
                  'label_ar': 'RAG',
                  'available': false,
                  'count': 0,
                  'result_status': 'held_for_review',
                  'held_count': 2,
                },
              ],
              'advisory': {
                'requires_human_review': true,
                'evidence_missing': [
                  'reference_held:region_not_applicable',
                  'reference_held:approval_expired',
                  'imagery_date_unverified',
                  'tool_execution_claim_requires_review',
                ],
              },
            },
          ),
        ),
      );
      await pumpAdvisor(tester, adapter);
      await ask(tester, 'راجع أدلة هذا الحقل');

      expect(find.text('RAG · مراجع معلّقة للمراجعة: 2'), findsOneWidget);
      expect(find.textContaining('لا ينطبق على منطقة الحقل'), findsOneWidget);
      expect(find.textContaining('انتهت صلاحية اعتماد المرجع'), findsOneWidget);
      expect(find.textContaining('التاريخ المختار'), findsOneWidget);
      expect(find.textContaining('ادعاء تنفيذ أداة'), findsOneWidget);
      expect(find.textContaining('reference_held:'), findsNothing);
      expect(find.textContaining('imagery_date_unverified'), findsNothing);
      expect(find.text('RAG · 0'), findsNothing);
      expect(find.text('يحتاج مراجعة بشريّة'), findsOneWidget);
    },
  );

  testWidgets('withheld proposals are not rendered as pending approvals', (
    tester,
  ) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(
        200,
        chatReply(extra: {
          'approvals_withheld': {
            'count': 2,
            'reason': 'advice_receipt_unconfirmed',
            'retryable': true,
            'retry_with': 'new_idempotency_key',
          },
        }),
      ),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'ما حالة الحقل؟');

    expect(find.byKey(const Key('advisor-approvals-withheld')), findsOneWidget);
    expect(find.textContaining('لم تُتح للموافقة (2)'), findsOneWidget);
    expect(find.textContaining('طلب جديد'), findsOneWidget);
    expect(find.textContaining('بانتظار موافقة بشريّة (2)'), findsNothing);
    expect(adapter.requests.where((r) => r.path == _chatPath), hasLength(1));
  });

  testWidgets('a malformed audit report is visible as unconfirmed', (
    tester,
  ) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(200, chatReply(extra: {'audit_event': {}})),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'راجع أدلة هذا الحقل');

    expect(find.byKey(const Key('advisor-audit-not-persisted')), findsOneWidget);
    expect(find.text('لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.'), findsOneWidget);
    expect(find.text('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.'), findsNothing);
    expect(adapter.requests.where((r) => r.path == _chatPath), hasLength(1));
  });

  testWidgets('no gap notice appears when the server reports none', (
    tester,
  ) async {
    final adapter = FakeAdapter((_) async => FakeReply(200, chatReply()));
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'سؤال');

    for (final key in const [
      'advisor-citations',
      'advisor-rag-unavailable',
      'advisor-unverified-references',
      'advisor-evidence-missing',
      'advisor-audit-not-persisted',
      'advisor-approvals-withheld',
    ]) {
      expect(find.byKey(Key(key)), findsNothing);
    }
  });

  testWidgets('sends field_id when chatting from a field', (tester) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(200, chatReply(fieldId: 'f-9')),
    );
    await pumpAdvisor(tester, adapter, fieldId: 'f-9');
    expect(find.text('السياق: حقل الحقل الشماليّ'), findsOneWidget);
    await ask(tester, 'كيف حال الحقل؟');
    final body = jsonBody(adapter.to(_chatPath).single.data);
    expect(body['question'], 'كيف حال الحقل؟');
    expect(body['field_id'], 'f-9');
  });

  testWidgets('a 422 is shown honestly; retry resends without a duplicate', (
    tester,
  ) async {
    var calls = 0;
    final adapter = FakeAdapter((options) async {
      if (options.path == _healthPath) return const FakeReply(503);
      return ++calls == 1
          ? FakeReply(422, fastApi422())
          : FakeReply(200, chatReply());
    });
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'سؤال');

    expect(find.byKey(const Key('advisor-failure')), findsOneWidget);
    expect(find.textContaining('رفض الخادم السؤال (422)'), findsOneWidget);
    expect(find.textContaining('Field required'), findsOneWidget);
    // لا إجابة مُلفَّقة ولا نصّ «لم أتمكن…» بدل الخطأ.
    expect(find.byType(AssistantBubble), findsNothing);

    await tester.tap(find.text('أعد المحاولة'));
    await tester.pumpAndSettle();
    final attempts = adapter.to(_chatPath);
    expect(attempts, hasLength(2));
    expect(jsonBody(attempts.last.data)['question'], 'سؤال');
    expect(
      attempts.every((r) => r.headers[kIdempotencyHeader] == null),
      isTrue,
    );
    expect(adapter.to(_healthPath), hasLength(1));
    expect(find.text('سؤال'), findsOneWidget, reason: 'no duplicate user turn');
    expect(find.byType(AssistantBubble), findsOneWidget);
    expect(find.byKey(const Key('advisor-failure')), findsNothing);
  });

  testWidgets('manual retry keeps the key and field through outages', (
    tester,
  ) async {
    var supportsReplay = true;
    var calls = 0;
    final adapter = FakeAdapter((options) async {
      if (options.path == _healthPath) {
        return FakeReply(200, {'request_replay_supported': supportsReplay});
      }
      return switch (++calls) {
        1 => const FakeReply.fail(DioExceptionType.receiveTimeout),
        2 => const FakeReply(409, {
          'detail': 'advisor_request_in_progress_or_unconfirmed',
        }),
        _ => FakeReply(200, chatReply()),
      };
    });
    await pumpAdvisor(tester, adapter, fieldId: 'f-first');
    await ask(tester, 'سؤال');

    expect(adapter.to(_chatPath), hasLength(1));
    final first = adapter.to(_chatPath).single;
    final key = first.headers[kIdempotencyHeader];
    expect(key, matches(RegExp(r'^[0-9a-f-]{36}$')));
    final context = tester.element(find.byKey(const Key('advisor-input')));
    final cubit = context.read<AdvisorChatCubit>();
    cubit.setField('f-next', 'الحقل الثاني');
    await tester.pumpAndSettle();

    await tester.tap(find.text('أعد المحاولة'));
    await tester.pumpAndSettle();
    expect(find.textContaining('تعذّر تأكيد نتيجته'), findsOneWidget);
    expect(find.byType(AssistantBubble), findsNothing);

    supportsReplay = false;
    await tester.tap(find.text('أعد المحاولة'));
    await tester.pumpAndSettle();
    expect(adapter.to(_chatPath), hasLength(2));
    expect(
      find.textContaining('تعذّر التحقّق من إمكانية استعادة'),
      findsOneWidget,
    );

    supportsReplay = true;
    await tester.tap(find.text('أعد المحاولة'));
    await tester.pumpAndSettle();
    final attempts = adapter.to(_chatPath);
    expect(attempts, hasLength(3));
    for (final attempt in attempts) {
      expect(attempt.headers[kIdempotencyHeader], key);
      expect(attempt.data, first.data);
      expect(jsonBody(attempt.data)['field_id'], 'f-first');
    }
    expect(find.text('سؤال'), findsOneWidget);
    expect(find.byType(AssistantBubble), findsOneWidget);

    await ask(tester, 'سؤال');
    final freshAttempts = adapter.to(_chatPath);
    expect(freshAttempts, hasLength(4));
    final fresh = freshAttempts.last;
    expect(fresh.headers[kIdempotencyHeader], isNot(key));
    expect(jsonBody(fresh.data)['field_id'], 'f-next');
    final userTurns = cubit.state.messages.where(
      (m) => m.role == ChatRole.user,
    );
    expect(userTurns.map((m) => m.fieldId), ['f-first', 'f-next']);
  });

  test(
    'a session switch during capability discovery sends no chat POST',
    () async {
      final entered = Completer<void>();
      final response = Completer<FakeReply>();
      final tokens = MemoryTokenStore(
        owner: 'first',
        accessToken: fakeJwt(const Duration(hours: 1), sub: 'first'),
      );
      final adapter = FakeAdapter((_) {
        entered.complete();
        return response.future;
      });
      final cubit = AdvisorChatCubit(
        api: AdvisorApi(testClient(adapter, tokens)),
        history: Future.value(MemoryChatHistory()),
      );
      addTearDown(cubit.close);
      final send = cubit.send('سؤال الحساب الأول');
      await entered.future;
      tokens.switchOwner(
        'next',
        access: fakeJwt(const Duration(hours: 1), sub: 'next'),
      );
      response.complete(
        const FakeReply(200, {'request_replay_supported': true}),
      );
      await send;

      expect(await cubit.send('سؤال آخر'), isFalse);
      expect(adapter.to(_healthPath), hasLength(1));
      expect(adapter.to(_chatPath), isEmpty);
    },
  );

  testWidgets('typing indicator while waiting; a second send is blocked', (
    tester,
  ) async {
    final gate = Completer<FakeReply>();
    final adapter = FakeAdapter(
      (options) async => options.path == _healthPath
          ? const FakeReply(200)
          : await gate.future,
    );
    await pumpAdvisor(tester, adapter);
    await tester.enterText(find.byKey(const Key('advisor-input')), 'أوّل');
    await tester.tap(find.byTooltip('إرسال'));
    await tester.pump();
    await tester.pump();
    expect(find.byKey(const Key('advisor-typing')), findsOneWidget);

    await tester.enterText(find.byKey(const Key('advisor-input')), 'ثانٍ');
    await tester.tap(find.byTooltip('جارٍ الإرسال'));
    await tester.pump();
    expect(adapter.to(_chatPath), hasLength(1));

    gate.complete(FakeReply(200, chatReply()));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('advisor-typing')), findsNothing);
    expect(find.byType(AssistantBubble), findsOneWidget);
  });

  testWidgets('generation refused by policy is announced, not hidden', (
    tester,
  ) async {
    final adapter = FakeAdapter(
      (_) async => FakeReply(
        200,
        chatReply(
          answer: 'لم تتوفر أدلة كافية للإجابة عن السؤال.',
          generationStatus: GenerationStatus.blockedByPolicy,
        ),
      ),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'رأيك؟');
    expect(find.byKey(const Key('advisor-policy-blocked')), findsOneWidget);
    expect(find.textContaining('رفضت سياسة الذكاء الاصطناعيّ'), findsOneWidget);
  });

  testWidgets('copy puts the answer on the clipboard', (tester) async {
    String? copied;
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') {
          copied = (call.arguments as Map)['text'] as String?;
        }
        return null;
      },
    );
    final adapter = FakeAdapter(
      (_) async => FakeReply(200, chatReply(answer: 'انسخني')),
    );
    await pumpAdvisor(tester, adapter);
    await ask(tester, 'س');
    await tester.tap(find.byTooltip('نسخ الإجابة'));
    await tester.pumpAndSettle();
    expect(copied, 'انسخني');
    expect(find.text('تم النسخ'), findsOneWidget);
  });

  testWidgets('saved history of this user is shown on open', (tester) async {
    final history = MemoryChatHistory([
      ChatEntry(
        role: ChatRole.assistant,
        text: 'جواب سابق',
        at: DateTime.utc(2026, 10, 1),
        reply: AdvisorReply.fromJson(chatReply(answer: 'جواب سابق')),
      ),
    ]);
    await pumpAdvisor(
      tester,
      FakeAdapter((_) async => const FakeReply(500)),
      history: history,
    );
    expect(find.text('جواب سابق'), findsOneWidget);
  });

  testWidgets('no pest camera in the advisor; scouting is linked instead', (
    tester,
  ) async {
    final adapter = FakeAdapter((_) async => FakeReply(200, chatReply()));
    await pumpAdvisor(tester, adapter);
    // الزرّ القديم (أيقونة كاميرا بتلميح) في شريط الإدخال اختفى.
    expect(find.byTooltip('تشخيص الآفات بالصورة'), findsNothing);
    await tester.scrollUntilVisible(
      find.text('تشخيص الآفات بالصورة'),
      200,
      scrollable: find.byType(Scrollable).first,
    );
    expect(find.textContaining('الاستكشاف الميدانيّ'), findsOneWidget);
  });

  test('error wording: 502 without field context names the cause', () {
    final text = advisorChatErrorText(
      apiError(502, {
        'detail': {'dependency': 'canonical-field-state', 'field_id': 'f'},
      }),
    );
    expect(text, contains('سياق الحقل'));
  });
}
