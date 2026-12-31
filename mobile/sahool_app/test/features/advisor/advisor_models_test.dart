// قراءة ردّ المستشار من مفاتيح الخادم الحقيقيّة — answer_ar لا response_ar.
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';

import 'advisor_test_helpers.dart';

void main() {
  test('reads answer_ar, evidence_sources and the uncalibrated flag', () {
    final r = AdvisorReply.fromJson(chatReply(answer: 'جواب الأدلّة'));
    expect(r.answerAr, 'جواب الأدلّة');
    expect(r.confidence, 0.42);
    expect(r.confidenceCalibrated, isFalse);
    expect(r.evidenceSources.map((s) => s.labelAr), ['RAG', 'Knowledge Graph']);
    expect(r.evidenceSources.last.available, isFalse);
    expect(r.requiresHumanReview, isTrue);
    expect(r.limitations, ['generation_disabled_evidence_only']);
  });

  test(
    'the legacy response_ar key is not read (it never existed server-side)',
    () {
      expect(
        () => AdvisorReply.fromJson({'response_ar': 'x', 'response': 'y'}),
        throwsFormatException,
      );
    },
  );

  test('falls back to `message` (the server mirrors answer_ar there)', () {
    expect(AdvisorReply.fromJson({'message': 'm'}).answerAr, 'm');
  });

  test('claims are shown only when the server verified them', () {
    final claims = {
      'claims': [
        {'path': '/soil/ph', 'value': 7.2, 'product_digest': 'd'},
      ],
    };
    final verified = AdvisorReply.fromJson(
      chatReply(validation: {'status': 'verified', ...claims}),
    );
    expect(verified.claims.single.path, '/soil/ph');
    expect(verified.claims.single.value, '7.2');

    final blocked = AdvisorReply.fromJson(
      chatReply(validation: {'status': 'blocked', ...claims}),
    );
    expect(blocked.claims, isEmpty);
  });

  test('withheld approvals are not pending, and survive encrypted-history serialization', () {
    final r = AdvisorReply.fromJson({
      ...chatReply(),
      'approvals_withheld': {
        'count': 2,
        'reason': 'advice_receipt_unconfirmed',
        'retryable': true,
        'retry_with': 'new_idempotency_key',
      },
    });
    expect(r.pendingApprovals, 0);
    expect(r.approvalsWithheld?.notice, contains('لم تُتح للموافقة (2)'));
    expect(r.approvalsWithheld?.notice, contains('طلب جديد'));
    expect(
      AdvisorReply.fromJson(r.toJson()).approvalsWithheld?.notice,
      r.approvalsWithheld?.notice,
    );
  });

  test('withheld approvals permit a new request only for a confirmed retry contract', () {
    for (final reason in ['advice_not_verified', 'PRIVATE', 'constructor']) {
      final r = AdvisorReply.fromJson({
        ...chatReply(),
        'approvals_withheld': {
          'count': 1,
          'reason': reason,
          'retryable': true,
          'retry_with': 'new_idempotency_key',
        },
      });
      expect(r.approvalsWithheld?.notice, contains('لم تُتح للموافقة (1)'));
      expect(r.approvalsWithheld?.notice, isNot(contains('طلب جديد')));
      expect(r.approvalsWithheld?.notice, isNot(contains(reason)));
    }
    for (final count in [0, -1, '2', 1.5, true, null]) {
      final r = AdvisorReply.fromJson({
        ...chatReply(),
        'approvals_withheld': {'count': count},
      });
      expect(r.approvalsWithheld, isNull);
    }
  });

  test('missing confidence stays null (never 0)', () {
    final json = chatReply()..remove('confidence');
    expect(AdvisorReply.fromJson(json).confidence, isNull);
  });

  test('blocked_by_policy is labelled honestly', () {
    final r = AdvisorReply.fromJson(
      chatReply(generationStatus: GenerationStatus.blockedByPolicy),
    );
    expect(r.blockedByPolicy, isTrue);
    expect(generationStatusLabel(r.generationStatus), contains('سياسة'));
  });

  test('an unconfirmed tool audit has an Arabic limitation label', () {
    final reply = AdvisorReply.fromJson(
      chatReply(
        extra: {
          'advisory': {
            'limitations': ['tool_audit_unconfirmed'],
          },
        },
      ),
    );
    expect(
      kLimitationLabels[reply.limitations.single],
      'لم يتأكّد حفظ سجلّ تدقيق الأدوات.',
    );
  });

  test('a measured image reading is not called a switched-off model', () {
    final label = generationStatusLabel('answered_by_measurement');
    expect(label, contains('قياس الصورة بتاريخه'));
    expect(label, isNot(contains('غير مُفعَّل')));
    expect(
      kLimitationLabels['answered_by_measurement_evidence_only'],
      contains('قياس الصورة بتاريخه'),
    );
  });

  test('missing dated measurements explain why generation was withheld', () {
    final r = AdvisorReply.fromJson(
      chatReply(generationStatus: 'insufficient_dated_evidence'),
    );
    expect(
      generationStatusLabel(r.generationStatus),
      contains('قياسات موثّقة'),
    );
    expect(
      generationStatusLabel(r.generationStatus),
      isNot(contains('غير مُفعَّل')),
    );
    expect(
      evidenceMissingLabel('imagery_date_measurements_unavailable'),
      contains('تاريخ المختار'),
    );
  });

  test('a stored entry round-trips through the history map', () {
    final reply = AdvisorReply.fromJson(
      chatReply(
        validation: {
          'status': 'verified',
          'claims': [
            {'path': '/a', 'value': 1},
          ],
        },
      ),
    );
    final entry = ChatEntry(
      role: ChatRole.assistant,
      text: reply.answerAr,
      at: DateTime.utc(2026, 10, 26, 9),
      reply: reply,
      fieldId: 'f-1',
    );
    final back = ChatEntry.fromMap(entry.toMap())!;
    expect(back.reply!.confidenceCalibrated, isFalse);
    expect(back.reply!.claims.single.path, '/a');
    expect(back.reply!.evidenceSources, hasLength(2));
    expect(back.fieldId, 'f-1');
  });

  test('citations name the source and link only http(s)', () {
    final r = AdvisorReply.fromJson(chatReply(extra: evidenceGaps()));
    expect(r.citations.map((c) => c.chunkId), ['c1', 'c2', 'c3']);

    final fao = r.citations[0];
    expect(fao.title, 'FAO');
    expect(fao.link, Uri.parse('https://www.fao.org/x'));
    expect(fao.revision, '2021');
    expect(fao.locator, 'Kc · ص 12');

    final upload = r.citations[1];
    expect(upload.title, 'soil report.pdf');
    expect(upload.title, isNot(contains('tenant-7')));
    expect(upload.link, isNull);

    expect(r.citations[2].link, isNull);
    expect(r.unverifiedReferences, 2);
  });

  test(
    'missing evidence, absent references and an unsaved audit are named',
    () {
      final r = AdvisorReply.fromJson(chatReply(extra: evidenceGaps()));
      expect(r.evidenceMissing.map(evidenceMissingLabel), [
        'لا دليل مرجعيّ يسند الإجابة',
        'فجوة معرفة: soil_ec',
        'new_code',
      ]);
      expect(
        r.ragUnavailableText,
        'لا توجد قاعدة معرفة مراجَعة لهذا الحساب بعد',
      );
      expect(r.auditNotPersistedText, 'لم يُحفَظ سجلّ تدقيق لهذه الإجابة.');

      final unconfirmed = AdvisorReply.fromJson(
        chatReply(
          extra: {
            'rag_available': false,
            'rag_unavailable_reason': 'other_code',
            'audit_event': {'status': 'unconfirmed'},
          },
        ),
      );
      expect(unconfirmed.ragUnavailableText, contains('other_code'));
      expect(
        unconfirmed.auditNotPersistedText,
        'لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.',
      );
    },
  );

  test('names an uninitialized reference collection', () {
    final reply = AdvisorReply.fromJson(
      chatReply(
        extra: {
          'rag_available': false,
          'rag_unavailable_reason': 'RAG_CORPUS_UNINITIALIZED',
        },
      ),
    );
    expect(reply.ragUnavailableText, 'لم تُفهرس قاعدة المراجع بعد');
  });

  test('nothing is claimed when the server reports no gap', () {
    final recorded = AdvisorReply.fromJson(
      chatReply(
        extra: {
          'rag_available': true,
          'audit_event': {'status': 'recorded', 'persisted': true},
        },
      ),
    );
    expect(recorded.ragUnavailableText, isNull);
    expect(recorded.auditNotPersistedText, isNull);

    final silent = AdvisorReply.fromJson(chatReply());
    expect(silent.ragUnavailableText, isNull);
    expect(silent.auditNotPersistedText, isNull);
    expect(silent.citations, isEmpty);
    expect(silent.evidenceMissing, isEmpty);
  });

  test('malformed or contradictory audit reports stay unconfirmed in history', () {
    const unconfirmed = 'لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.';
    const notSaved = 'لم يُحفَظ سجلّ تدقيق لهذه الإجابة.';
    for (final audit in <Object>[
      <String, dynamic>{},
      <Object>[],
      'recorded',
      {'status': 'recorded'},
      {'status': 'recorded', 'persisted': false},
      {'status': 'unconfirmed', 'persisted': true},
      {'status': 'failed', 'persisted': true},
      {'status': 'not_persisted', 'persisted': true},
      {'status': 'constructor', 'persisted': true},
      {'status': 1, 'persisted': true},
      {'status': 'failed', 'persisted': 'false'},
    ]) {
      final reply = AdvisorReply.fromJson({
        'answer_ar': 'جواب',
        'audit_event': audit,
      });
      expect(reply.auditNotPersistedText, unconfirmed);
      expect(
        AdvisorReply.fromJson(reply.toJson()).auditNotPersistedText,
        unconfirmed,
      );
    }
    for (final audit in [
      {'persisted': false},
      {'status': 'skipped'},
    ]) {
      expect(
        AdvisorReply.fromJson({
          'answer_ar': 'جواب',
          'audit_event': audit,
        }).auditNotPersistedText,
        notSaved,
      );
    }
    for (final audit in [null, {'persisted': true}]) {
      expect(
        AdvisorReply.fromJson({
          'answer_ar': 'جواب',
          'audit_event': audit,
        }).auditNotPersistedText,
        isNull,
      );
    }
  });

  test('an answer without an advisory envelope still needs human review', () {
    final bare = AdvisorReply.fromJson({'answer_ar': 'x'});
    expect(bare.requiresHumanReview, isNull);
    expect(bare.needsHumanReview, isTrue);

    final exempt = AdvisorReply.fromJson({
      'answer_ar': 'x',
      'advisory': {'requires_human_review': false},
    });
    expect(exempt.needsHumanReview, isFalse);
  });

  test('evidence gaps survive the history round-trip', () {
    final reply = AdvisorReply.fromJson(chatReply(extra: evidenceGaps()));
    final back = AdvisorReply.fromJson(reply.toJson());
    expect(back.citations.map((c) => c.title), ['FAO', 'soil report.pdf', 'X']);
    expect(back.citations.first.locator, 'Kc · ص 12');
    expect(back.unverifiedReferences, 2);
    expect(back.evidenceMissing, reply.evidenceMissing);
    expect(back.ragUnavailableText, reply.ragUnavailableText);
    expect(back.auditNotPersistedText, reply.auditNotPersistedText);
  });

  test('held reference status survives saving and reopening a reply', () {
    final reply = AdvisorReply.fromJson(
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
        },
      ),
    );
    final restored = AdvisorReply.fromJson(reply.toJson());
    final source = restored.evidenceSources.single.toJson();
    expect(source['result_status'], 'held_for_review');
    expect(source['held_count'], 2);
    expect(source['count'], 0);
  });

  test('field recommendations keep server text and nulls', () {
    final set = FieldRecommendationSet.fromJson({
      'field_id': 'f',
      'weather_available': false,
      'requires_review': true,
      'field_state': {
        'validity': 'partial',
        'reasons_ar': ['لا حسّاس'],
      },
      'recommendations': [
        {
          'category': 'fertilizer',
          'priority': 'high',
          'title_ar': 'سمّد',
          'detail_ar': 'تفصيل',
          'source': 'heuristic',
          'safety': false,
        },
      ],
    }, 'f');
    expect(set.items.single.titleAr, 'سمّد');
    expect(set.weatherAvailable, isFalse);
    expect(set.reasonsAr, ['لا حسّاس']);
    expect(
      () => FieldRecommendationSet.fromJson({}, 'f'),
      throwsFormatException,
    );
  });

  test('only an exact stored GET can confirm a legacy receipt', () {
    const body = {'delivered': true, 'rec_id': 'r'};
    expect(EngineRecommendation.fromJson(body).canFollowUp, isFalse);
    expect(
      EngineRecommendation.fromJson(body, storedId: 'r').canFollowUp,
      isTrue,
    );
    expect(
      () => EngineRecommendation.fromJson(body, storedId: 'x'),
      throwsFormatException,
    );
    expect(
      EngineRecommendation.fromJson({
        ...body,
        'persisted': false,
      }, storedId: 'r').canFollowUp,
      isFalse,
    );
    expect(
      EngineRecommendation.fromJson({
        'delivered': true,
        'persisted': true,
      }).canFollowUp,
      isFalse,
    );
  });

  test('engine recommendation without a yield keeps it null', () {
    final rec = EngineRecommendation.fromJson({
      'delivered': true,
      'rec_id': 'r1',
      'recommendation': {'headline': 'اروِ', 'confidence': 'medium'},
    });
    expect(rec.predictedYieldTHa, isNull);
    expect(rec.headline, 'اروِ');
  });
}
