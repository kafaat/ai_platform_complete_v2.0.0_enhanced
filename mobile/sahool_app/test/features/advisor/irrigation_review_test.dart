import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/data/irrigation_review.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_chat_cubit.dart';
import 'package:sahool_app/services/auth_service.dart';

import '../../core/fake_http.dart';
import 'advisor_screen_test.dart' show ask, pumpAdvisor;
import 'advisor_test_helpers.dart';

const _chat = '/api/ai-agronomist/chat';
const _receipt = 'c5375a10-0b9a-4c32-8477-8a99450dc47b';

Map<String, dynamic> _reply(DateTime now) => chatReply(
  fieldId: 'A',
  answer: 'موجز الحقل',
  extra: {
    'tenant_id': 'own',
    'audit_event': {
      'entity_id': 'A',
      'event_type': 'ai.suggestion.generated',
      'status': 'recorded',
      'persisted': true,
      'receipt_id': _receipt,
    },
    'engine_proposals': {
      'schema_version': 'sahool.engine_proposal_review.v1',
      'tenant_id': 'own',
      'field_id': 'A',
      'verified_specialty': 'irrigation',
      'enabled': true,
      'read_only': true,
      'requires_human_review': true,
      'computed_in_request': false,
      'model_may_alter_amounts': false,
      'proposals': [
        {
          'field_id': 'A',
          'tenant_id': 'own',
          'proposal_kind': 'irrigation',
          'owning_service': 'sahool-platform',
          'status': 'awaiting_specialist_review',
          'approved': false,
          'execution_allowed': false,
          'executable': false,
          'requires_human_review': true,
          'recommendation_only': true,
          'computed_in_request': false,
          'validity': {
            'state': 'current',
            'basis': 'owner_schedule_horizon',
            'valid_from': now
                .subtract(const Duration(minutes: 1))
                .toUtc()
                .toIso8601String(),
            'valid_until': now
                .add(const Duration(seconds: 30))
                .toUtc()
                .toIso8601String(),
          },
          'amounts': {'dose': 'private-dose'},
          'source_record': {'record_id': 'private-schedule'},
          'actions': ['private-action'],
          'presentation_ar': 'private-text',
        },
      ],
    },
  },
);

void main() {
  test('only a live, unambiguous, recorded specialist observation passes', () {
    final now = DateTime.utc(2026, 3, 1);
    DateTime? expiry(Map<String, dynamic> data) =>
        reviewedIrrigationExpiry(data, tenantId: 'own', fieldId: 'A', now: now);
    expect(expiry(_reply(now)), now.add(const Duration(seconds: 30)));
    final cases = <String, Map<String, dynamic>>{
      'response': {
        'tenant_id': 'other',
        'field_id': 'B',
        'endpoint_mode': 'explain',
        'selected_imagery_date': '2026-02-28',
      },
      'audit': {
        'entity_id': 'B',
        'event_type': 'other',
        'status': 'failed',
        'persisted': false,
        'receipt_id': '00000000-0000-0000-0000-000000000000',
      },
      'review': {
        'schema_version': 'other',
        'tenant_id': 'other',
        'field_id': 'B',
        'verified_specialty': null,
        'enabled': false,
        'read_only': false,
        'requires_human_review': false,
        'computed_in_request': true,
        'model_may_alter_amounts': true,
        'proposals': {},
      },
      'item': {
        'tenant_id': 'other',
        'field_id': 'B',
        'proposal_kind': 'other',
        'owning_service': 'other',
        'status': 'approved',
        'approved': true,
        'execution_allowed': true,
        'executable': true,
        'requires_human_review': false,
        'recommendation_only': false,
        'computed_in_request': true,
      },
      'validity': {
        'state': 'expired',
        'basis': 'other',
        'valid_from': '2026-02-30T00:00:00Z',
        'valid_until': '2026-03-01T00:00:00Z',
      },
    };
    for (final section in cases.entries) {
      for (final field in section.value.entries) {
        final data =
            jsonDecode(jsonEncode(_reply(now))) as Map<String, dynamic>;
        final review = data['engine_proposals'];
        final item = review['proposals'][0];
        final target = switch (section.key) {
          'response' => data,
          'audit' => data['audit_event'],
          'review' => review,
          'item' => item,
          _ => item['validity'],
        };
        target[field.key] = field.value;
        expect(expiry(data), isNull, reason: '${section.key} / ${field.key}');
      }
    }
    final data = jsonDecode(jsonEncode(_reply(now))) as Map<String, dynamic>;
    final validity = data['engine_proposals']['proposals'][0]['validity'];
    validity['valid_until'] = '2026-03-01T04:00:00';
    expect(expiry(data), isNull);
    validity['valid_until'] = '2026-03-01T04:00:00+03:00';
    expect(expiry(data), DateTime.utc(2026, 3, 1, 1));
    validity['valid_from'] = '2026-03-01T03:01:00+03:00';
    expect(expiry(data), isNull);
  });

  testWidgets(
    'review notice expires, stays out of history and disappears on field change',
    (tester) async {
      FlutterSecureStorage.setMockInitialValues({});
      await AuthService.instance.saveToken(
        fakeJwt(const Duration(hours: 1)),
        profile: {'tenant_id': 'own', 'user_id': 'specialist'},
      );
      addTearDown(AuthService.instance.clearAuth);
      final adapter = FakeAdapter(
        (o) async => o.path == _chat
            ? FakeReply(200, _reply(DateTime.now()))
            : const FakeReply(200, {}),
      );
      final history = MemoryChatHistory();
      await pumpAdvisor(tester, adapter, fieldId: 'A', history: history);
      await ask(tester, 'ما حالة الحقل؟');
      final notice = find.byKey(const Key('advisor-irrigation-review'));
      expect(notice, findsOneWidget);
      expect(find.textContaining('بانتظار مراجعة المختص'), findsOneWidget);
      expect(find.textContaining('private-'), findsNothing);
      final stored = jsonEncode((await history.load()).last.toMap());
      for (final value in [
        'private-',
        _receipt,
        'valid_until',
        'engine_proposals',
      ]) {
        expect(stored, isNot(contains(value)));
      }
      await tester.pump(const Duration(seconds: 31));
      await tester.pumpAndSettle();
      expect(notice, findsNothing);
      await ask(tester, 'هل تغيّر شيء؟');
      expect(notice, findsOneWidget);
      final cubit = tester.element(notice).read<AdvisorChatCubit>();
      cubit.setField('B', 'ب');
      cubit.setField('A', 'أ');
      await tester.pumpAndSettle();
      expect(notice, findsNothing);
      expect(adapter.to(_chat), hasLength(2));
      expect(
        jsonBody(adapter.to(_chat).last.data).toString(),
        isNot(contains('private-')),
      );
    },
  );

  test('a late reply after A to B to A cannot surface a review', () async {
    final response = Completer<FakeReply>();
    final started = Completer<void>();
    final adapter = FakeAdapter((o) async {
      if (o.path != _chat) return const FakeReply(200, {});
      started.complete();
      return response.future;
    });
    final cubit = AdvisorChatCubit(
      api: fakeAdvisorApi(adapter),
      history: Future.value(MemoryChatHistory()),
      tenantId: 'own',
      fieldId: 'A',
    );
    addTearDown(cubit.close);
    final pending = cubit.send('ما حالة الحقل؟');
    await started.future;
    cubit.setField('B', 'ب');
    cubit.setField('A', 'أ');
    response.complete(FakeReply(200, _reply(DateTime.now())));
    await pending;
    expect(cubit.state.messages.last.text, 'موجز الحقل');
    expect(cubit.state.reviewUntil, isNull);
  });
}
