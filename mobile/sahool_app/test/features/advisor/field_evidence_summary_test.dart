import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/advisor/data/advisor_field_scope.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/presentation/advisor_chat_cubit.dart';
import 'package:sahool_app/features/advisor/presentation/widgets/chat_bubbles.dart';

import '../../core/fake_http.dart';
import 'advisor_test_helpers.dart';

final _digest = 'a' * 64;
final _view = {
  'schema': 'sahool.field_evidence.v1',
  'scope': 'field',
  'causal_claim_permitted': false,
  'evidence_id': 'field-view:$_digest',
  'evidence_fingerprint': _digest,
  'state_digest': _digest,
  'edges': [
    for (final product in ['weather', 'weather', 'soil', 'private-product'])
      {
        'relation': 'has_observation',
        'product': product,
        'paths': ['/$product/private_value'],
        'source': _digest,
      },
    {
      'relation': 'has_observation',
      'product': 'water',
      'paths': ['/soil/x'],
      'source': _digest,
    },
    {'relation': 'has_current_season', 'season_id': 'private-id'},
    {
      'relation': 'has_recorded_operations',
      'visible_counts': {'pesticide': 311},
    },
  ],
};

Map<String, dynamic> _reply({Map<String, dynamic>? view}) => chatReply(
  fieldId: 'A',
  extra: {
    'tenant_id': 'own',
    'audit_event': {'persisted': true, 'status': 'recorded'},
    'annotations': {'field_evidence': view ?? _view},
  },
);

void main() {
  test(
    'legacy persisted-only audit supports labels without granting specialist review',
    () {
      final json = _reply()..['audit_event'] = {'persisted': true};
      final reply = AdvisorReply.fromJson(
        json,
        currentTenantId: 'own',
        currentFieldId: 'A',
      );
      expect(reply.fieldEvidenceLabels, ['الطقس', 'التربة']);
      const scope = AdvisorFieldScope(tenantId: 'own', fieldId: 'A');
      expect(scope.chatAudit(json), isNull);
      for (final blank in [null, '', '  ']) {
        expect(
          AdvisorFieldScope(
            tenantId: blank,
            fieldId: 'A',
          ).matches({'tenant_id': blank, 'field_id': 'A'}),
          isFalse,
        );
        expect(
          AdvisorFieldScope(
            tenantId: 'own',
            fieldId: blank,
          ).matches({'tenant_id': 'own', 'field_id': blank}),
          isFalse,
        );
      }
    },
  );

  testWidgets('only observed product labels are shown in the same live field', (
    tester,
  ) async {
    final cubit = AdvisorChatCubit(
      api: fakeAdvisorApi(
        FakeAdapter(
          (o) async => o.path.endsWith('/chat')
              ? FakeReply(200, _reply())
              : const FakeReply(200, {}),
        ),
      ),
      history: Future.value(MemoryChatHistory()),
      tenantId: 'own',
      fieldId: 'A',
    );
    addTearDown(cubit.close);
    final sending = cubit.send('ما البيانات المتاحة؟');
    await tester.pumpAndSettle();
    await sending;
    final entry = cubit.state.messages.last;
    expect(entry.reply?.fieldEvidenceLabels, ['الطقس', 'التربة']);
    expect(entry.reply?.evidenceIds, ['rag:1']);
    expect(entry.toMap().toString(), isNot(contains(_digest)));
    expect(entry.toMap().toString(), isNot(contains('private')));
    expect(
      ChatEntry.fromMap(entry.toMap())?.reply?.fieldEvidenceLabels,
      isEmpty,
    );
    for (final active in ['A', 'B']) {
      await tester.pumpWidget(
        hostApp(
          Scaffold(
            body: SingleChildScrollView(
              child: AssistantBubble(entry: entry, activeFieldId: active),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(
        find.textContaining('بيانات الحقل المتاحة في هذا الردّ: الطقس، التربة'),
        active == 'A' ? findsOneWidget : findsNothing,
      );
      expect(find.textContaining('private'), findsNothing);
    }
  });

  test(
    'scope, version, privacy and persistence are required for field labels',
    () {
      for (final json in [
        {..._reply(), 'field_id': 'B'},
        {..._reply(), 'tenant_id': 'other'},
        {
          ..._reply(),
          'audit_event': {'persisted': false},
        },
        {..._reply(), 'selected_imagery_date': '2025-09-18'},
        {..._reply(), 'endpoint_mode': 'voice'},
        _reply(view: {..._view, 'scope': 'other'}),
        _reply(view: {..._view, 'causal_claim_permitted': true}),
        _reply(view: {..._view, 'schema': 'unknown'}),
        _reply(view: {..._view, 'evidence_id': 'private'}),
        _reply(
          view: {
            ..._view,
            'edges': ['private'],
          },
        ),
      ]) {
        final reply = AdvisorReply.fromJson(
          json,
          currentFieldId: 'A',
          currentTenantId: 'own',
        );
        expect(reply.fieldEvidenceLabels, isEmpty);
        expect(reply.answerAr, isNotEmpty);
      }
    },
  );
}
