import { describe, expect, it } from 'vitest';
import {
  advisoryNotices, approvalsWithheldText, auditNotPersistedText, citationsFromAnnotations, confidenceNotMeasuredText, evidenceSourceText,
  ragUnavailableText, sourceBadgeText, unverifiedReferenceCount,
} from './advisorEvidence';

describe('citationsFromAnnotations', () => {
  it('names the publisher, links only http(s) sources, and keeps page and revision', () => {
    const citations = citationsFromAnnotations({
      rag: [
        { chunk_id: 'c1', publisher: 'FAO', source_uri: 'https://www.fao.org/x', source_revision: '2021', page: 12, section: 'Kc' },
        { chunk_id: 'c2', publisher: null, source_uri: 'sahool://seed-quarantine/7' },
        { chunk_id: 'c3', publisher: 'X', source_uri: 'javascript:alert(1)' },
      ],
    });
    expect(citations).toEqual([
      { chunkId: 'c1', publisher: 'FAO', documentName: null, href: 'https://www.fao.org/x', revision: '2021', locator: 'Kc · ص 12' },
      { chunkId: 'c2', publisher: null, documentName: null, href: null, revision: null, locator: null },
      { chunkId: 'c3', publisher: 'X', documentName: null, href: null, revision: null, locator: null },
    ]);
  });

  it('names an uploaded document by its file name and never shows the tenant id', () => {
    const [upload, encoded, bare] = citationsFromAnnotations({
      rag: [
        { chunk_id: 'u1', source_uri: 'tenant-upload://tenant-7/دليل الري.pdf', source_revision: 'sha256:ab' },
        { chunk_id: 'u2', source_uri: 'tenant-upload://tenant-7/soil%20report.pdf' },
        { chunk_id: 'u3', source_uri: 'tenant-upload://tenant-7/' },
      ],
    });
    expect(upload).toEqual({
      chunkId: 'u1', publisher: null, documentName: 'دليل الري.pdf', href: null, revision: 'sha256:ab', locator: null,
    });
    expect(encoded.documentName).toBe('soil report.pdf');
    expect(bare.documentName).toBeNull();
  });

  it('drops duplicates and entries without an id, and tolerates a malformed payload', () => {
    expect(citationsFromAnnotations({ rag: [{ chunk_id: 'a' }, { chunk_id: 'a' }, { publisher: 'P' }, null] })).toHaveLength(1);
    expect(citationsFromAnnotations(null)).toEqual([]);
    expect(citationsFromAnnotations({ rag: 'x' })).toEqual([]);
  });
});

describe('unverifiedReferenceCount', () => {
  it('counts references the runtime withheld from the answer', () => {
    expect(unverifiedReferenceCount({ unverified_seed_references: [{}, {}] })).toBe(2);
    expect(unverifiedReferenceCount({})).toBe(0);
  });
});

describe('advisoryNotices', () => {
  it('requires human review when the envelope is absent or does not say otherwise', () => {
    expect(advisoryNotices(undefined).requiresHumanReview).toBe(true);
    expect(advisoryNotices({ requires_human_review: 'no' }).requiresHumanReview).toBe(true);
    expect(advisoryNotices({ requires_human_review: false }).requiresHumanReview).toBe(false);
  });

  it('translates known codes and keeps unknown ones visible', () => {
    const notices = advisoryNotices({
      limitations: ['low_confidence', 'tool_audit_unconfirmed', 'new_code'],
      evidence_missing: ['no_grounding_evidence', 'gap:soil_ph', 'context_pack:weather_history_absent'],
    });
    expect(notices.limitations).toEqual(['جودة دليل منخفضة', 'لم يتأكّد حفظ سجلّ تدقيق الأدوات.', 'new_code']);
    expect(notices.evidenceMissing).toEqual([
      'لا دليل مرجعيّ يسند الإجابة',
      'فجوة معرفة: soil_ph',
      'سياق الحقل: weather_history_absent',
    ]);
  });
});

describe('ragUnavailableText', () => {
  it('is silent unless the runtime declared retrieval unavailable', () => {
    expect(ragUnavailableText(true, null)).toBeNull();
    expect(ragUnavailableText(undefined, 'TENANT_CORPUS_EMPTY')).toBeNull();
  });

  it('explains an empty corpus and reports any other reason code', () => {
    expect(ragUnavailableText(false, 'TENANT_CORPUS_EMPTY')).toBe('لا توجد قاعدة معرفة مراجَعة لهذا الحساب بعد');
    expect(ragUnavailableText(false, 'RAG_CORPUS_UNINITIALIZED')).toBe('لم تُفهرس قاعدة المراجع بعد');
    expect(ragUnavailableText(false, 'rag_upstream_http_503')).toContain('rag_upstream_http_503');
    expect(ragUnavailableText(false, null)).toBe('المراجع غير متاحة لهذه الإجابة');
  });
});

describe('evidenceSourceText', () => {
  it('distinguishes a reachable KG with no edges from an outage', () => {
    expect(evidenceSourceText({ key: 'knowledge_graph', label_ar: 'Knowledge Graph', count: 0, available: false, result_status: 'no_results' })).toBe('Knowledge Graph · 0 · لا نتائج');
    expect(evidenceSourceText({ key: 'knowledge_graph', count: 0, available: false, result_status: 'unavailable' })).toBe('knowledge_graph · 0 · غير متاح');
  });

  it('distinguishes an empty tenant corpus from a transport outage', () => {
    expect(evidenceSourceText({ key: 'rag', label_ar: 'RAG', count: 0, available: false, result_status: 'no_results' })).toBe('RAG · 0 · لا نتائج');
    expect(evidenceSourceText({ key: 'rag', label_ar: 'RAG', count: 0, available: false, result_status: 'unavailable' })).toBe('RAG · 0 · غير متاح');
  });

  it('does not equate no query, unknown availability and usable evidence', () => {
    expect(evidenceSourceText({ key: 'knowledge_graph', count: 0, available: false, result_status: 'not_queried' })).toContain('لم يُستعلم');
    expect(evidenceSourceText({ key: 'knowledge_graph', count: 0, result_status: 'unknown' })).toContain('الحالة غير مؤكدة');
    expect(evidenceSourceText({ key: 'rag', count: 2, available: true, result_status: 'has_results' })).toBe('rag · 2');
  });

  it('preserves the legacy behavior for responses without result_status', () => {
    expect(evidenceSourceText({ key: 'rag', count: 0, available: false })).toBe('rag · 0 · غير متاح');
    expect(evidenceSourceText({ key: 'rag', count: 0 })).toContain('التوافر غير مؤكّد');
  });
});

describe('sourceBadgeText', () => {
  it('names only the sources the answer had', () => {
    expect(sourceBadgeText([
      { key: 'rag', label_ar: 'RAG', available: false },
      { key: 'field_state', label_ar: 'حالة الحقل', available: true },
    ])).toBe('SAHOOL AI Runtime · حالة الحقل');
    expect(sourceBadgeText([])).toBe('SAHOOL AI Runtime · بلا أدلّة متاحة');
    expect(sourceBadgeText(undefined)).toBe('SAHOOL AI Runtime · بلا أدلّة متاحة');
  });
});

describe('auditNotPersistedText', () => {
  it('flags an answer whose audit record was not saved, and only then', () => {
    expect(auditNotPersistedText({ status: 'failed', persisted: false })).toBe('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.');
    expect(auditNotPersistedText({ status: 'not_persisted', persisted: false })).toBe('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.');
    expect(auditNotPersistedText({ status: 'unconfirmed' })).toBe('لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.');
    expect(auditNotPersistedText({ status: 'recorded', persisted: true })).toBeNull();
    expect(auditNotPersistedText(undefined)).toBeNull();
  });

  it('distinguishes malformed or contradictory audit reports from a confirmed failed write', () => {
    const unconfirmed = 'لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.';
    for (const audit of [
      {}, [], 'recorded', { status: 'recorded' }, { status: 'recorded', persisted: false },
      { status: 'unconfirmed', persisted: true }, { status: 'failed', persisted: true },
      { status: 'not_persisted', persisted: true }, { status: 'constructor', persisted: true },
      { status: 1, persisted: true }, { status: 'failed', persisted: 'false' },
    ]) expect(auditNotPersistedText(audit)).toBe(unconfirmed);
    expect(auditNotPersistedText({ persisted: false })).toBe('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.');
    expect(auditNotPersistedText({ status: 'skipped' })).toBe('لم يُحفَظ سجلّ تدقيق لهذه الإجابة.');
    expect(auditNotPersistedText({ persisted: true })).toBeNull();
    expect(auditNotPersistedText(null)).toBeNull();
  });
});

describe('confidenceNotMeasuredText', () => {
  it('is silent when the runtime measured a confidence, including a measured zero', () => {
    expect(confidenceNotMeasuredText(0.8, {})).toBeNull();
    expect(confidenceNotMeasuredText(0, { soil: 'product_absent' })).toBeNull();
  });

  it('says not measured, never 0%, and names why each product did not count', () => {
    const textOut = confidenceNotMeasuredText(null, {
      soil: 'product_absent',
      weather: 'no_numeric_confidence',
      spectral: 'limitations_declared',
    });
    expect(textOut).toBe(
      'جودة الدليل غير مقيسة — التربة: غير متاح · الطقس: لا يُصدر مالكه درجة ثقة · الطيف: أعلن مالكه قيوداً',
    );
    expect(textOut).not.toContain('0٪');
  });

  it('keeps an unknown reason code visible and works without reasons', () => {
    expect(confidenceNotMeasuredText(undefined, { weather: 'new_code' })).toBe('جودة الدليل غير مقيسة — الطقس: new_code');
    expect(confidenceNotMeasuredText(null, null)).toBe('جودة الدليل غير مقيسة');
  });
});

it('separates withheld references from an outage and explains evidence holds without displaying their raw content', () => {
  const label = evidenceSourceText({ key: 'rag', available: false, count: 0, result_status: 'held_for_review' });
  expect(label).toContain('مراجعة');
  const reasons = advisoryNotices({ evidence_missing: ['reference_held:region_not_applicable', 'reference_held:approval_expired', 'imagery_date_unverified', 'tool_execution_claim_requires_review', 'reference_held:PRIVATE EXCERPT'] }).evidenceMissing;
  expect(reasons[0]).toContain('المنطقة');
  expect(reasons[1]).toContain('انته');
  expect(reasons[2]).toContain('تاريخ');
  expect(reasons[3]).toContain('تنفيذ');
  expect(reasons.join(' ')).not.toContain('PRIVATE EXCERPT');
});

it('separates retained reference count from usable evidence and explains date-limited generation', () => {
  expect(evidenceSourceText({ key: 'rag', available: false, count: 0, held_count: 7, result_status: 'held_for_review' })).toContain('7');
  const notices = advisoryNotices({ limitations: ['imagery_date_measurements_unavailable'] });
  expect(notices.limitations[0]).toContain('قياسات');
});

it('names an image reading told as measured, not a switched-off model', () => {
  const [label] = advisoryNotices({ limitations: ['answered_by_measurement_evidence_only'] }).limitations;
  expect(label).toContain('قياس الصورة بتاريخه');
  expect(label).not.toContain('مُفعَّل');
});

it('explains unavailable dated measurements when generation is disabled and only missing evidence is supplied', () => {
  const notices = advisoryNotices({ evidence_missing: ['imagery_date_measurements_unavailable'] });
  expect(notices.evidenceMissing).toEqual(['لا تتوفر قياسات موثّقة لتاريخ الصورة المطلوب']);
});

describe('held reference labels (lab 1790-v1 F1)', () => {
  it.each(['constructor', 'toString', '__proto__'])('labels an inherited object key %s as a generic hold, never a prototype value', (reason) => {
    expect(advisoryNotices({ evidence_missing: [`reference_held:${reason}`] }).evidenceMissing).toEqual(['مرجع محجوز للمراجعة']);
  });
});


describe('approvalsWithheldText', () => {
  it('distinguishes a retryable hold and asks for a new request only after checking the state', () => {
    const notice = approvalsWithheldText({
      count: 2, reason: 'approval_write_unconfirmed', retryable: true, retry_with: 'new_idempotency_key',
    });
    expect(notice).toContain('لم تُتح للموافقة (2)');
    expect(notice).toContain('طلب جديد');
    expect(notice).toContain('بعد التحقّق');
  });

  it('never suggests a new request for an unverified, unknown, or inconsistent hold', () => {
    for (const reason of ['advice_not_verified', 'PRIVATE', 'constructor']) {
      const notice = approvalsWithheldText({
        count: 1, reason, retryable: true, retry_with: 'new_idempotency_key',
      });
      expect(notice).toContain('لم تُتح للموافقة (1)');
      expect(notice).not.toContain('طلب جديد');
      expect(notice).not.toContain(reason);
    }
    expect(approvalsWithheldText({
      count: 1, reason: 'approval_not_persisted', retryable: false, retry_with: 'new_idempotency_key',
    })).not.toContain('طلب جديد');
    expect(approvalsWithheldText({
      count: 1, reason: 'approval_not_persisted', retryable: true,
    })).not.toContain('طلب جديد');
  });

  it('is silent without a valid positive integer hold count', () => {
    for (const input of [undefined, [], {}, { count: 0 }, { count: -1 }, { count: '2' }, { count: 1.5 }]) {
      expect(approvalsWithheldText(input)).toBeNull();
    }
  });
});
