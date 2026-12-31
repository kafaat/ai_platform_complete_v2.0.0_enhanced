// SAHOOL — features/advisor/data/advisor_models.dart
// نماذج المستشار كما يُرجعها الخادم حرفيّاً — لا حقل يُخترَع ولا قيمة تُستكمَل.
//
// المصادر (أسماء الحقول مقروءة من المنتِج لا مُخمَّنة):
// - المحادثة: services/ai_agronomist/ai_evidence_runtime.py (build_evidence_response):
//   answer_ar · message · generation_status · mode · evidence_sources[{key,label_ar,
//   available,count}] · evidence_ids · confidence · confidence_calibrated ·
//   confidence_basis · advisory_validation{status,claims[{path,value}]} ·
//   ai_context_pack_readiness{warnings} · pending_approvals · approvals_withheld · advisory{limitations,
//   requires_human_review,evidence_missing} · generation_provider/generation_model
//   (حين يُعرَض فقط) · annotations{rag[{chunk_id,publisher,source_uri,source_revision,
//   page,section}],unverified_seed_references[]} · rag_available ·
//   rag_unavailable_reason · audit_event{status,persisted}.
// - توصيات الحقل: services/sahool-platform/api/routers/fields.py (field_recommendations)
//   + api/recommendations_hub.py (Recommendation.to_dict).
// - توصية المحرّك: core/api_adapter.py (handle_recommendation_request) +
//   routers/recommendations.py (get_recommendation).
// - تصعيد الآفة: routers/pest_escalation.py + core/workflow_engine.py (workflow_trace).

import 'package:sahool_app/features/advisor/data/advisor_field_scope.dart';

/// يحوّل قيمة JSON إلى `Map<String, dynamic>` أو null (لا يرمي).
Map<String, dynamic>? _map(Object? v) =>
    v is Map ? v.map((k, val) => MapEntry(k.toString(), val)) : null;

List<Object?> _list(Object? v) => v is List ? v : const [];

String? _str(Object? v) {
  if (v is String) {
    final t = v.trim();
    return t.isEmpty ? null : t;
  }
  return null;
}

num? _num(Object? v) => (v is num && v is! bool && v.isFinite) ? v : null;

/// نصّ أو رقم (الصفحة والإصدار يأتيان بأيّهما).
String? _text(Object? v) => _str(v) ?? _num(v)?.toString();

List<String> _strList(Object? v) =>
    _list(v).map(_str).whereType<String>().toList(growable: false);

// ═══════════════════════════════════════════════════════════════════
// المحادثة
// ═══════════════════════════════════════════════════════════════════

/// مصدر دليل كما يصفه الخادم (بطاقة شفافيّة، لا حمولة خامّ).
class EvidenceSource {
  const EvidenceSource({
    required this.key,
    required this.labelAr,
    required this.available,
    this.count,
    this.resultStatus,
    this.heldCount,
  });

  final String key;
  final String labelAr;
  final bool available;
  final int? count;
  final String? resultStatus;
  final int? heldCount;

  static EvidenceSource? fromJson(Object? raw) {
    final m = _map(raw);
    final key = _str(m?['key']);
    if (m == null || key == null) return null;
    return EvidenceSource(
      key: key,
      labelAr: _str(m['label_ar']) ?? key,
      available: m['available'] == true,
      count: _num(m['count'])?.toInt(),
      resultStatus: _str(m['result_status']),
      heldCount: _num(m['held_count'])?.toInt(),
    );
  }

  Map<String, dynamic> toJson() => {
    'key': key,
    'label_ar': labelAr,
    'available': available,
    if (count != null) 'count': count,
    if (resultStatus != null) 'result_status': resultStatus,
    if (heldCount != null) 'held_count': heldCount,
  };
}

/// مرجع استند إليه الردّ (annotations.rag): الناشر والرابط والإصدار والموضع.
class AdvisorCitation {
  const AdvisorCitation({
    required this.chunkId,
    this.publisher,
    this.sourceUri,
    this.revision,
    this.page,
    this.section,
  });

  final String chunkId;
  final String? publisher;
  final String? sourceUri;
  final String? revision;
  final String? page;
  final String? section;

  /// رابط يُفتَح: http(s) فقط. المخطّطات الداخليّة تبقى نصّاً.
  Uri? get link {
    final uri = sourceUri == null ? null : Uri.tryParse(sourceUri!);
    if (uri == null || uri.host.isEmpty) return null;
    return (uri.scheme == 'http' || uri.scheme == 'https') ? uri : null;
  }

  /// اسم ملفّ مستند رفعه المستأجر (`tenant-upload://<tenant>/<file>`): هو ما
  /// يعرّف المرجع للقارئ، ومعرّف المستأجر لا يُعرَض.
  String? get documentName {
    final m = RegExp(
      r'^tenant-upload://[^/]+/(.+)$',
      caseSensitive: false,
    ).firstMatch(sourceUri ?? '');
    if (m == null) return null;
    final raw = m.group(1)!.split('/').last;
    String name;
    try {
      name = Uri.decodeComponent(raw);
    } on ArgumentError {
      name = raw;
    }
    name = name.trim();
    return name.isEmpty ? null : name;
  }

  /// ما يُعرَض اسماً للمرجع: الناشر، ثمّ اسم المستند، ثمّ معرّف المقتطف.
  String get title => publisher ?? documentName ?? chunkId;

  /// الموضع داخل المصدر (قسم · صفحة) إن أرسله الخادم.
  String? get locator {
    final parts = [if (section != null) section!, if (page != null) 'ص $page'];
    return parts.isEmpty ? null : parts.join(' · ');
  }

  static AdvisorCitation? fromJson(Object? raw) {
    final m = _map(raw);
    final chunkId = _str(m?['chunk_id']);
    if (m == null || chunkId == null) return null;
    return AdvisorCitation(
      chunkId: chunkId,
      publisher: _str(m['publisher']),
      sourceUri: _str(m['source_uri']),
      revision: _text(m['source_revision']),
      page: _text(m['page']),
      section: _text(m['section']),
    );
  }

  Map<String, dynamic> toJson() => {
    'chunk_id': chunkId,
    if (publisher != null) 'publisher': publisher,
    if (sourceUri != null) 'source_uri': sourceUri,
    if (revision != null) 'source_revision': revision,
    if (page != null) 'page': page,
    if (section != null) 'section': section,
  };
}

/// قيمة مُعلَنة من مالك البيانات تحقّق الخادم من تطابقها رقميّاً
/// (shared/ai/structured_advisory.py: claims[{path,value,product_digest}]).
class AdvisoryClaim {
  const AdvisoryClaim({required this.path, required this.value});
  final String path;
  final String value;

  static AdvisoryClaim? fromJson(Object? raw) {
    final m = _map(raw);
    final path = _str(m?['path']);
    final value = m?['value'];
    if (path == null || value == null) return null;
    return AdvisoryClaim(path: path, value: value.toString());
  }
}

/// حالة التوليد كما يصنّفها الخادم (P1-8): يميّز «لم يُحاوَل» عن «حُوصِر بالسياسة»
/// عن «حُوول وفشل» عن «أُخمِد لعدم التحقّق».
abstract final class GenerationStatus {
  static const notAttempted = 'not_attempted';
  static const blockedByPolicy = 'blocked_by_policy';
  static const attemptedFailed = 'attempted_failed';
  static const suppressedUnvalidated = 'suppressed_unvalidated_output';
  static const suppressedUngrounded = 'suppressed_ungrounded';
  static const validatedFacts = 'validated_structured_facts';
  static const insufficientDatedEvidence = 'insufficient_dated_evidence';
  static const answeredByMeasurement = 'answered_by_measurement';
}

/// تسمية عربيّة صادقة لحالة التوليد. المجهول يُعرَض كما أرسله الخادم.
String? generationStatusLabel(String? status) {
  switch (status) {
    case null:
      return null;
    case GenerationStatus.notAttempted:
      return 'التوليد غير مُفعَّل — الإجابة من الأدلّة فقط.';
    case GenerationStatus.blockedByPolicy:
      return 'رفضت سياسة الذكاء الاصطناعيّ لمؤسّستك توليد إجابة لهذا السؤال؛ '
          'المعروض ملخّص الأدلّة فقط، لا رأي نموذج.';
    case GenerationStatus.attemptedFailed:
      return 'تعذّر التوليد لدى مزوّد النموذج — المعروض ملخّص الأدلّة فقط.';
    case GenerationStatus.insufficientDatedEvidence:
      return 'لا تتوفر قياسات موثّقة للتاريخ المختار؛ المعروض معلومات الأدلّة المتاحة فقط.';
    case GenerationStatus.answeredByMeasurement:
      return 'المعروض قياس الصورة بتاريخه من بيانات الحقل، بلا نموذج.';
    case GenerationStatus.suppressedUnvalidated:
    case GenerationStatus.suppressedUngrounded:
      return 'لم تُعرض إجابة النموذج لأنّ الأدلّة والتحقّق المتاحين لا يكفيان لاعتمادها.';
    case GenerationStatus.validatedFacts:
      return 'قيم مُتحقَّق من تطابقها مع بيانات الحقل المُعلَنة.';
  }
  return 'حالة التوليد: $status';
}

/// قيود الإجابة كما يرمّزها المظروف الاستشاريّ (advisory_contract._limitations).
const Map<String, String> kLimitationLabels = {
  'imagery_date_measurements_unavailable':
      'لا تتوفر قياسات موثّقة للتاريخ المختار',
  'answered_by_measurement_evidence_only':
      'قياس الصورة بتاريخه، بلا نموذج — أدلّة فقط',
  'generation_failed_evidence_only': 'فشل التوليد — أدلّة فقط',
  'generation_blocked_by_policy_evidence_only': 'محجوب بالسياسة — أدلّة فقط',
  'generation_suppressed_evidence_only': 'أُخمِد خرج النموذج — أدلّة فقط',
  'generation_disabled_evidence_only': 'لا نموذج مُفعَّل — أدلّة فقط',
  'proposed_actions_await_human_approval':
      'إجراءات مقترحة بانتظار موافقة بشريّة',
  'confidence_unavailable': 'جودة الدليل غير متاحة',
  'low_confidence': 'جودة دليل منخفضة',
  'tool_calls_truncated': 'اقتُطعت استدعاءات الأدوات',
  'tool_audit_unconfirmed': 'لم يتأكّد حفظ سجلّ تدقيق الأدوات.',
};

/// الأدلّة الناقصة كما يرمّزها المظروف (advisory_contract.evidence_missing).
const Map<String, String> kEvidenceMissingLabels = {
  'gap:equipment_execution_unverified': 'لم يتأكد تنفيذ أمر الجهاز',
  'gap:medical_help_required': 'تحتاج الحالة إلى مساعدة طبية عاجلة',
  'gap:measurement_scope_unverified': 'القياس المتاح لا يخصّ الموضوع المطلوب',
  'gap:application_requires_specialist': 'يلزم تقييم مختص قبل التطبيق',
  'gap:reference_verification_required': 'يلزم توثيق المرجع',
  'gap:causality_unverified': 'العلاقة السببية غير مثبتة',
  'gap:livestock_health_unverified': 'تحتاج الماشية إلى فحص بيطري',
  'gap:diagnosis_unverified': 'التشخيص غير مؤكد',
  'gap:surface_sample_verification_required': 'يلزم التحقق من عينة السطح',
  'gap:irrigation_assessment_required': 'تحتاج حالة الري إلى تقييم',
  'gap:soil_moisture_verification_required': 'يلزم توثيق رطوبة التربة',
  'gap:soil_temperature_verification_required': 'يلزم توثيق حرارة التربة',
  'gap:precipitation_amount_unverified': 'كمية المطر غير مؤكدة',
  'gap:field_required': 'يلزم تحديد الحقل',
  'gap:measurement_missing': 'لم يتوفر قياس موثّق',
  'gap:measurement_value_unverified': 'قيمة القياس غير مؤكدة',
  'gap:references_unavailable': 'تعذّر الوصول إلى المراجع',
  'gap:reference_held': 'المرجع قيد المراجعة',
  'gap:reference_missing': 'لا يوجد مرجع مطابق',
  'gap:reference_unverified': 'المرجع غير موثّق',
  'gap:question_needs_context': 'يلزم تحديد المطلوب والفترة',
  'imagery_date_unverified': 'لم يتأكد وجود مشهد في التاريخ المختار',
  'imagery_date_measurements_unavailable':
      'لا تتوفر قياسات موثّقة للتاريخ المختار',
  'tool_execution_claim_requires_review':
      'ادعاء تنفيذ أداة يحتاج مراجعة سجلّ الموافقة',
  'no_grounding_evidence': 'لا دليل مرجعيّ يسند الإجابة',
  'context_pack:incomplete': 'سياق الحقل غير مكتمل',
  'context_pack:unverified': 'جاهزيّة سياق الحقل غير مؤكَّدة',
  'context_pack:warnings_invalid': 'تنبيهات سياق الحقل غير مقروءة',
};

const Map<String, String> kReferenceHoldLabels = {
  'approval_manifest_invalid': 'سجلّ اعتماد المراجع غير صالح',
  'excerpt_is_not_an_object': 'بنية المقتطف غير صالحة',
  'excerpt_has_no_text': 'المقتطف بلا نص',
  'content_digest_mismatch': 'بصمة المقتطف لا تطابق أصله',
  'source_revision_missing': 'نسخة المصدر غير موثّقة',
  'no_approval_record': 'المقتطف ينتظر الاعتماد',
  'approval_record_invalid': 'بيانات الاعتماد غير صالحة',
  'approval_not_yet_effective': 'لم يبدأ سريان الاعتماد',
  'approval_expired': 'انتهت صلاحية اعتماد المرجع',
  'question_crop_unknown': 'لم يُحدّد المحصول',
  'crop_not_applicable': 'المرجع خارج نطاق المحصول',
  'question_region_unknown': 'لم تُحدّد المنطقة',
  'region_not_applicable': 'لا ينطبق على منطقة الحقل',
  'jurisdiction_not_applicable': 'المرجع خارج النطاق التنظيمي',
  'seed_claim_not_verified_against_original':
      'لم تُراجع المعلومة على المصدر الأصلي',
};

/// تسمية رمز دليل ناقص. المجهول يُعرَض كما أرسله الخادم.
String evidenceMissingLabel(String code) {
  final known = kEvidenceMissingLabels[code];
  if (known != null) return known;
  if (code.startsWith('reference_held:')) {
    final reason =
        kReferenceHoldLabels[code.substring('reference_held:'.length)];
    return 'مرجع مستبعد من التوليد: ${reason ?? 'سبب غير متحقق'}';
  }
  if (code.startsWith('gap:')) return 'فجوة معرفة: ${code.substring(4)}';
  if (code.startsWith('context_pack:')) {
    return 'سياق الحقل: ${code.substring(13)}';
  }
  return code;
}

/// سبب غياب المراجع كما يرمّزه الخادم (rag_unavailable_reason).
const Map<String, String> kRagReasonLabels = {
  'tenant_corpus_empty': 'لا توجد قاعدة معرفة مراجَعة لهذا الحساب بعد',
  'rag_transport_unavailable': 'خدمة المراجع غير متاحة الآن',
  'rag_retrieval_unavailable': 'خدمة المراجع غير متاحة الآن',
  'rag_corpus_uninitialized': 'لم تُفهرس قاعدة المراجع بعد',
};

/// A held proposal is not a pending approval. The server alone confirms retry.
class WithheldApprovals {
  const WithheldApprovals._(this.count, this.reason, this.retryable);

  final int count;
  final String? reason;
  final bool retryable;

  static const _reasons = {
    'advice_receipt_not_persisted': 'لم يتأكّد حفظ سجلّ الاستشارة.',
    'advice_receipt_unconfirmed': 'لم يتأكّد حفظ سجلّ الاستشارة.',
    'advice_receipt_field_mismatch':
        'لم يُتحقّق من ارتباط سجلّ الاستشارة بالحقل المطلوب.',
    'advice_receipt_field_required':
        'لم يُتحقّق من ارتباط سجلّ الاستشارة بالحقل المطلوب.',
    'advice_not_verified': 'لم تُعتمد الاستشارة للتحويل إلى إجراء.',
    'approval_not_persisted': 'لم يتأكّد حفظ طلب الموافقة.',
    'approval_write_unconfirmed': 'لم يتأكّد حفظ طلب الموافقة.',
  };
  static const _retryableReasons = {
    'advice_receipt_not_persisted',
    'advice_receipt_unconfirmed',
    'approval_not_persisted',
    'approval_write_unconfirmed',
  };

  static WithheldApprovals? fromJson(Object? value) {
    final json = _map(value);
    final count = json?['count'];
    if (count is! int || count <= 0 || count > 9007199254740991) return null;
    final rawReason = json?['reason'];
    final reason = rawReason is String && _reasons.containsKey(rawReason)
        ? rawReason
        : null;
    return WithheldApprovals._(
      count,
      reason,
      _retryableReasons.contains(reason) &&
          json?['retryable'] == true &&
          json?['retry_with'] == 'new_idempotency_key',
    );
  }

  String get notice {
    final label = _reasons[reason] ?? 'تعذّر إتاحة الموافقة بصورة مؤكّدة.';
    final next = retryable
        ? 'يمكن تقديم طلب جديد بعد التحقّق من الحالة؛ لا تُعِد إرسال الطلب السابق.'
        : 'تحتاج مراجعة الحالة؛ لا تُعاملها كموافقة معلّقة.';
    return 'إجراءات لم تُتح للموافقة ($count) — $label $next';
  }

  Map<String, dynamic> toJson() => {
    'count': count,
    if (reason != null) 'reason': reason,
    'retryable': retryable,
    if (retryable) 'retry_with': 'new_idempotency_key',
  };
}

// Live, owner-supplied context only. Do not copy private digests, paths,
// operations or field-view IDs into citations, prompts or local history.
const _productNames = {
  'weather': 'الطقس',
  'water': 'المياه',
  'soil': 'التربة',
  'spectral': 'القياسات الطيفية',
};
final _hash = RegExp(r'^[a-f0-9]{64}$');
final _viewId = RegExp(r'^field-view:[a-f0-9]{64}$');

List<String> _fieldEvidenceLabels(Object? raw) {
  final view = _map(raw);
  if (view == null ||
      view['schema'] != 'sahool.field_evidence.v1' ||
      view['scope'] != 'field' ||
      view['causal_claim_permitted'] != false ||
      !_viewId.hasMatch(_str(view['evidence_id']) ?? '') ||
      !_hash.hasMatch(_str(view['state_digest']) ?? '') ||
      !_hash.hasMatch(_str(view['evidence_fingerprint']) ?? '')) {
    return const [];
  }
  final labels = <String>{};
  for (final edge in _list(view['edges']).whereType<Map>()) {
    final product = edge['product'];
    final name = _productNames[product];
    final paths = _list(edge['paths']);
    if (name != null &&
        edge['relation'] == 'has_observation' &&
        _hash.hasMatch(_str(edge['source']) ?? '') &&
        paths.isNotEmpty &&
        paths.every((p) => p is String && p.startsWith('/$product/'))) {
      labels.add(name);
    }
  }
  return List.unmodifiable(labels);
}

/// ردّ المستشار كما أرسله الخادم.
class AdvisorReply {
  const AdvisorReply({
    required this.answerAr,
    this.generationStatus,
    this.mode,
    this.evidenceSources = const [],
    this.evidenceIds = const [],
    this.confidence,
    this.confidenceCalibrated,
    this.claims = const [],
    this.readinessWarnings = const [],
    this.pendingApprovals = 0,
    this.approvalsWithheld,
    this.limitations = const [],
    this.requiresHumanReview,
    this.evidenceMissing = const [],
    this.citations = const [],
    this.unverifiedReferences = 0,
    this.ragAvailable,
    this.ragUnavailableReason,
    this.auditStatus,
    this.auditPersisted,
    this.generationProvider,
    this.generationModel,
    this.fieldId,
    this.selectedImageryDate,
    this.sceneVerified,
    this.measurementsAvailable,
    this.fieldEvidenceLabels = const [],
  });

  final String answerAr;
  final String? generationStatus;
  final String? mode;
  final List<EvidenceSource> evidenceSources;
  final List<String> evidenceIds;

  /// جودة الدليل كما يُبلِغ عنها مالكه (confidence_basis)، لا احتمال صحّة. null ⇒
  /// لم يُرسلها الخادم.
  final double? confidence;

  /// false ⇒ «غير معايَر» (الخادم يقولها صراحةً). null ⇒ لم يُصرّح.
  final bool? confidenceCalibrated;

  /// تُملأ فقط حين يقبل الخادم التحقّق (advisory_validation.status == verified).
  final List<AdvisoryClaim> claims;
  final List<String> readinessWarnings;
  final int pendingApprovals;
  final WithheldApprovals? approvalsWithheld;
  final List<String> limitations;
  final bool? requiresHumanReview;

  /// رموز الأدلّة الناقصة (advisory.evidence_missing).
  final List<String> evidenceMissing;
  final List<AdvisorCitation> citations;

  /// مراجع استُبعدت لأنّ مصدرها غير متحقَّق منه.
  final int unverifiedReferences;

  /// false ⇒ لم تتوفّر المراجع لهذه الإجابة. null ⇒ لم يُصرّح الخادم.
  final bool? ragAvailable;
  final String? ragUnavailableReason;

  /// حالة سجلّ التدقيق كما أرسلها الخادم؛ التقرير المشوَّه غير مؤكّد.
  /// عند غياب الحالة و`persisted` معاً لم يرسل الخادم تقريراً.
  final String? auditStatus;
  final bool? auditPersisted;
  final String? generationProvider;
  final String? generationModel;
  final String? fieldId;
  final String? selectedImageryDate;
  final bool? sceneVerified;
  final bool? measurementsAvailable;
  final List<String> fieldEvidenceLabels;

  bool get blockedByPolicy =>
      generationStatus == GenerationStatus.blockedByPolicy;

  /// غياب المظروف أو الحقل لا يعني «لا تحتاج مراجعة»: الإعفاء يقوله الخادم صراحةً.
  bool get needsHumanReview => requiresHumanReview != false;

  /// نصّ غياب المراجع، أو null حين لم يقل الخادم إنّها غائبة.
  String? get ragUnavailableText {
    if (ragAvailable != false) return null;
    final code = ragUnavailableReason;
    final label = code == null ? null : kRagReasonLabels[code.toLowerCase()];
    return label ??
        'المراجع غير متاحة لهذه الإجابة${code == null ? '' : ' ($code)'}';
  }

  /// إجابة لم يُحفَظ سجلّها يجب ألّا تبدو استشارةً مسجَّلة. null ⇒ حُفِظ السجلّ أو
  /// لم يُرسِل الخادم حالته.
  String? get auditNotPersistedText {
    const unconfirmed = 'لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.';
    const notSaved = 'لم يُحفَظ سجلّ تدقيق لهذه الإجابة.';
    // Legacy persisted-only replies still have meaning. Explicit incomplete or
    // contradictory reports prove neither a saved event nor a failed write.
    if (auditStatus == null) return auditPersisted == false ? notSaved : null;
    if (auditStatus == 'recorded') {
      return auditPersisted == true ? null : unconfirmed;
    }
    if (auditStatus == 'unconfirmed' || auditPersisted == true) {
      return unconfirmed;
    }
    if (auditStatus == 'failed' ||
        auditStatus == 'not_persisted' ||
        auditStatus == 'skipped') {
      return notSaved;
    }
    return unconfirmed;
  }

  /// يقرأ استجابة /v1/chat. يرمي [FormatException] إن غاب نصّ الإجابة: الشكل
  /// الخاطئ خطأ، لا إجابة فارغة.
  factory AdvisorReply.fromJson(
    Map<String, dynamic> json, {
    String? currentFieldId,
    String? currentTenantId,
  }) {
    final answer = _str(json['answer_ar']) ?? _str(json['message']);
    if (answer == null) {
      throw const FormatException('لم يُرجع المستشار نصّ إجابة (answer_ar).');
    }
    final validation = _map(json['advisory_validation']);
    final verified = validation?['status'] == 'verified';
    final advisory = _map(json['advisory']);
    final readiness = _map(json['ai_context_pack_readiness']);
    final annotations = _map(json['annotations']);
    final rawAudit = json['audit_event'];
    final audit = _map(rawAudit);
    final rawStatus = audit?['status'];
    final rawPersisted = audit?['persisted'];
    final malformedAudit =
        rawAudit != null &&
        (audit == null ||
            (rawStatus != null && rawStatus is! String) ||
            (rawPersisted != null && rawPersisted is! bool) ||
            (rawStatus == null && rawPersisted == null));
    final scope = AdvisorFieldScope(
      tenantId: currentTenantId,
      fieldId: currentFieldId,
    );
    final currentFieldView =
        scope.chatAudit(json, acceptLegacyAudit: true) != null;
    final seenChunks = <String>{};
    return AdvisorReply(
      answerAr: answer,
      fieldEvidenceLabels: currentFieldView
          ? _fieldEvidenceLabels(annotations?['field_evidence'])
          : const [],
      generationStatus: _str(json['generation_status']),
      mode: _str(json['mode']),
      evidenceSources: _list(json['evidence_sources'])
          .map(EvidenceSource.fromJson)
          .whereType<EvidenceSource>()
          .toList(growable: false),
      evidenceIds: _strList(json['evidence_ids']),
      confidence: _num(json['confidence'])?.toDouble(),
      confidenceCalibrated: json['confidence_calibrated'] is bool
          ? json['confidence_calibrated'] as bool
          : null,
      claims: verified
          ? _list(validation?['claims'])
                .map(AdvisoryClaim.fromJson)
                .whereType<AdvisoryClaim>()
                .toList(growable: false)
          : const [],
      readinessWarnings: _strList(readiness?['warnings']),
      pendingApprovals: _list(json['pending_approvals']).length,
      approvalsWithheld: WithheldApprovals.fromJson(json['approvals_withheld']),
      limitations: _strList(advisory?['limitations']),
      requiresHumanReview: advisory?['requires_human_review'] is bool
          ? advisory!['requires_human_review'] as bool
          : null,
      evidenceMissing: _strList(advisory?['evidence_missing']),
      citations: _list(annotations?['rag'])
          .map(AdvisorCitation.fromJson)
          .whereType<AdvisorCitation>()
          .where((c) => seenChunks.add(c.chunkId))
          .toList(growable: false),
      unverifiedReferences: _list(
        annotations?['unverified_seed_references'],
      ).length,
      ragAvailable: json['rag_available'] is bool
          ? json['rag_available'] as bool
          : null,
      ragUnavailableReason: _str(json['rag_unavailable_reason']),
      // Preserve audit uncertainty through the encrypted history even when
      // the original report was an empty or malformed non-null object.
      auditStatus: malformedAudit
          ? 'unconfirmed'
          : rawStatus is String
          ? rawStatus
          : null,
      auditPersisted: rawPersisted is bool ? rawPersisted : null,
      generationProvider: _str(json['generation_provider']),
      generationModel: _str(json['generation_model']),
      fieldId: _str(json['field_id']),
      selectedImageryDate: _str(json['selected_imagery_date']),
      sceneVerified: json['selected_imagery_scene_verified'] is bool
          ? json['selected_imagery_scene_verified'] as bool
          : null,
      measurementsAvailable:
          json['selected_imagery_measurements_available'] is bool
          ? json['selected_imagery_measurements_available'] as bool
          : null,
    );
  }

  /// الشكل المحفوظ في السجلّ المشفّر: نفس مفاتيح الخادم (يُعاد قراؤه بـfromJson).
  Map<String, dynamic> toJson() => {
    'answer_ar': answerAr,
    if (generationStatus != null) 'generation_status': generationStatus,
    if (mode != null) 'mode': mode,
    'evidence_sources': [for (final s in evidenceSources) s.toJson()],
    'evidence_ids': evidenceIds,
    if (confidence != null) 'confidence': confidence,
    if (confidenceCalibrated != null)
      'confidence_calibrated': confidenceCalibrated,
    if (claims.isNotEmpty)
      'advisory_validation': {
        'status': 'verified',
        'claims': [
          for (final c in claims) {'path': c.path, 'value': c.value},
        ],
      },
    if (readinessWarnings.isNotEmpty)
      'ai_context_pack_readiness': {'warnings': readinessWarnings},
    'pending_approvals': List<int>.filled(pendingApprovals, 0),
    if (approvalsWithheld != null)
      'approvals_withheld': approvalsWithheld!.toJson(),
    'advisory': {
      'limitations': limitations,
      if (requiresHumanReview != null)
        'requires_human_review': requiresHumanReview,
      if (evidenceMissing.isNotEmpty) 'evidence_missing': evidenceMissing,
    },
    if (citations.isNotEmpty || unverifiedReferences > 0)
      'annotations': {
        'rag': [for (final c in citations) c.toJson()],
        if (unverifiedReferences > 0)
          'unverified_seed_references': List<int>.filled(
            unverifiedReferences,
            0,
          ),
      },
    if (ragAvailable != null) 'rag_available': ragAvailable,
    if (ragUnavailableReason != null)
      'rag_unavailable_reason': ragUnavailableReason,
    if (auditStatus != null || auditPersisted != null)
      'audit_event': {
        if (auditStatus != null) 'status': auditStatus,
        if (auditPersisted != null) 'persisted': auditPersisted,
      },
    if (generationProvider != null) 'generation_provider': generationProvider,
    if (generationModel != null) 'generation_model': generationModel,
    if (fieldId != null) 'field_id': fieldId,
    if (selectedImageryDate != null)
      'selected_imagery_date': selectedImageryDate,
    if (sceneVerified != null) 'selected_imagery_scene_verified': sceneVerified,
    if (measurementsAvailable != null)
      'selected_imagery_measurements_available': measurementsAvailable,
  };
}

enum ChatRole { user, assistant }

/// رسالة في سجلّ المحادثة. الأخطاء لا تُحفَظ (حالة عابرة تُعرَض مع «أعد المحاولة»).
class ChatEntry {
  const ChatEntry({
    required this.role,
    required this.text,
    required this.at,
    this.reply,
    this.fieldId,
  });

  final ChatRole role;
  final String text;
  final DateTime at;
  final AdvisorReply? reply;
  final String? fieldId;

  Map<String, dynamic> toMap() => {
    'role': role.name,
    'text': text,
    'at': at.toUtc().toIso8601String(),
    if (fieldId != null) 'field_id': fieldId,
    if (reply != null) 'reply': reply!.toJson(),
  };

  /// يُعيد null لسجلّ تالف بدل أن يُسقط السجلّ كلّه.
  static ChatEntry? fromMap(Object? raw) {
    final m = _map(raw);
    if (m == null) return null;
    final role = ChatRole.values.where((r) => r.name == m['role']).firstOrNull;
    final text = _str(m['text']);
    final at = DateTime.tryParse(m['at']?.toString() ?? '');
    if (role == null || text == null || at == null) return null;
    AdvisorReply? reply;
    final r = _map(m['reply']);
    if (r != null) {
      try {
        reply = AdvisorReply.fromJson(r);
      } on FormatException {
        reply = null;
      }
    }
    return ChatEntry(
      role: role,
      text: text,
      at: at,
      reply: reply,
      fieldId: _str(m['field_id']),
    );
  }
}

// ═══════════════════════════════════════════════════════════════════
// توصيات الحقل (GET /api/v1/fields/{id}/recommendations)
// ═══════════════════════════════════════════════════════════════════

class FieldRecommendationItem {
  const FieldRecommendationItem({
    required this.category,
    required this.priority,
    required this.titleAr,
    required this.detailAr,
    this.source,
    this.safety = false,
  });

  final String category;
  final String priority;
  final String titleAr;
  final String detailAr;
  final String? source;
  final bool safety;

  static FieldRecommendationItem? fromJson(Object? raw) {
    final m = _map(raw);
    final title = _str(m?['title_ar']);
    if (m == null || title == null) return null;
    return FieldRecommendationItem(
      category: _str(m['category']) ?? '',
      priority: _str(m['priority']) ?? '',
      titleAr: title,
      detailAr: _str(m['detail_ar']) ?? '',
      source: _str(m['source']),
      safety: m['safety'] == true,
    );
  }
}

/// Read the owner's assessment verbatim. Never infer that an engine ran
/// from the presence or absence of a recommendation in its category.
class FieldEngineResult {
  const FieldEngineResult({
    required this.id,
    required this.status,
    this.missing = const [],
    this.reasonCode,
    this.nextStepAr,
  });

  final String id;
  final String status;
  final List<String> missing;
  final String? reasonCode;
  final String? nextStepAr;

  static FieldEngineResult? fromJson(Object? raw) {
    final m = _map(raw);
    final id = _str(m?['id']);
    final status = _str(m?['status']);
    if (m == null || id == null || status == null) return null;
    return FieldEngineResult(
      id: id,
      status: status,
      missing: _strList(m['missing']),
      reasonCode: _str(m['reason_code']),
      nextStepAr: _str(m['next_step_ar']),
    );
  }
}

class FieldRecommendationSet {
  const FieldRecommendationSet({
    required this.fieldId,
    required this.items,
    this.seasonId,
    this.snapshotId,
    this.completeness,
    this.engineResults = const [],
    this.crop,
    this.stage,
    this.weatherAvailable,
    this.requiresReview,
    this.validity,
    this.executionMode,
    this.confidenceLevel,
    this.reasonsAr = const [],
  });

  final String fieldId;
  final List<FieldRecommendationItem> items;
  final String? seasonId;
  final String? snapshotId;
  final String? completeness;
  final List<FieldEngineResult> engineResults;
  final String? crop;
  final String? stage;
  final bool? weatherAvailable;
  final bool? requiresReview;
  final String? validity;
  final String? executionMode;
  final String? confidenceLevel;
  final List<String> reasonsAr;

  factory FieldRecommendationSet.fromJson(
    Map<String, dynamic> json,
    String fieldId,
  ) {
    if (json['field_id'] != null && json['field_id'] != fieldId) {
      throw const FormatException('لا تخصّ القائمة الحقل المختار.');
    }
    final recs = json['recommendations'];
    if (recs is! List) {
      throw const FormatException(
        'استجابة التوصيات بلا قائمة recommendations.',
      );
    }
    final fs = _map(json['field_state']);
    return FieldRecommendationSet(
      fieldId: fieldId,
      seasonId: _str(json['season_id']),
      snapshotId: _str(json['snapshot_id']),
      completeness: _str(json['completeness']),
      engineResults: _list(json['engine_results'])
          .map(FieldEngineResult.fromJson)
          .whereType<FieldEngineResult>()
          .toList(growable: false),
      items: recs
          .map(FieldRecommendationItem.fromJson)
          .whereType<FieldRecommendationItem>()
          .toList(growable: false),
      crop: _str(json['crop']),
      stage: _str(json['stage']),
      weatherAvailable: json['weather_available'] is bool
          ? json['weather_available'] as bool
          : null,
      requiresReview: json['requires_review'] is bool
          ? json['requires_review'] as bool
          : null,
      validity: _str(fs?['validity']),
      executionMode: _str(fs?['execution_mode']),
      confidenceLevel: _str(fs?['confidence_level']),
      reasonsAr: _strList(fs?['reasons_ar']),
    );
  }
}

const Map<String, String> kRecommendationCategoryAr = {
  'irrigation': 'الريّ',
  'fertilizer': 'التسميد',
  'disease': 'الأمراض',
  'yield': 'الحصاد',
};

const Map<String, String> kPriorityAr = {
  'high': 'أولويّة عالية',
  'medium': 'أولويّة متوسّطة',
  'low': 'أولويّة منخفضة',
};

// ═══════════════════════════════════════════════════════════════════
// توصية المحرّك (POST /recommendations/for-field · GET /recommendations/{rec_id})
// ═══════════════════════════════════════════════════════════════════

class EngineRecommendation {
  const EngineRecommendation({
    required this.delivered,
    this.persisted,
    this.requiresReview = false,
    this.recId,
    this.seasonId,
    this.reasonAr,
    this.headline,
    this.qualityGrade,
    this.status,
    this.confidence,
    this.nextActionAr,
    this.predictedYieldTHa,
    this.crossReferenceNoteAr,
    this.fieldId,
    this.farmId,
    this.crop,
    this.issuedAt,
  });

  final bool delivered;
  final bool? persisted;
  final bool requiresReview;
  bool get canFollowUp => delivered && persisted == true && recId != null;
  final String? recId;
  final String? seasonId;

  /// سبب الحجب (delivered=false) كما كتبه الخادم.
  final String? reasonAr;
  final String? headline;
  final String? qualityGrade;
  final String? status;

  /// ثقة المحرّك نصّيّة (high/medium/low/…) — لا رقم مُشتقّ.
  final String? confidence;
  final String? nextActionAr;

  /// null ⇒ «غير معايَر بعد» (لا رقم وهميّ).
  final double? predictedYieldTHa;
  final String? crossReferenceNoteAr;
  final String? fieldId;
  final String? farmId;
  final String? crop;
  final DateTime? issuedAt;

  /// التوصية المحجوبة تُعرض وتُرفض، ولا تُقبل للتنفيذ (الخادم يرفض قبولها أيضًا).
  bool get canAccept => canFollowUp && !requiresReview && status != 'blocked';

  factory EngineRecommendation.fromJson(
    Map<String, dynamic> json, {
    String? storedId,
  }) {
    // Only a successful read of this exact stored record can stand in for
    // a legacy GET endpoint that does not return a persistence flag.
    final id = _str(json['rec_id']);
    if (storedId != null && storedId != id) {
      throw const FormatException('معرّف سجل التوصية غير مطابق.');
    }
    if (json['delivered'] is! bool) {
      throw const FormatException('استجابة التوصية بلا حقل delivered.');
    }
    final rec = _map(json['recommendation']) ?? const <String, dynamic>{};
    return EngineRecommendation(
      delivered: json['delivered'] as bool,
      recId: id,
      // A review flag survives the transition from POST to a stored detail.
      // A malformed flag does not grant permission to accept the result.
      requiresReview: [json, rec].any(
        (m) =>
            m.containsKey('requires_review') && m['requires_review'] != false,
      ),
      persisted: json['persisted'] is bool
          ? json['persisted'] as bool
          : storedId != null && !json.containsKey('persisted')
          ? true
          : null,
      seasonId: _str(json['season_id']),
      reasonAr: _str(json['reason_ar']),
      headline: _str(rec['headline']),
      qualityGrade: _str(rec['quality_grade']),
      status: _str(rec['status']),
      confidence: _str(rec['confidence']),
      nextActionAr: _str(rec['next_action_ar']),
      predictedYieldTHa: _num(rec['predicted_yield_t_ha'])?.toDouble(),
      crossReferenceNoteAr: _str(json['cross_reference_note_ar']),
      fieldId: _str(json['field_id']),
      farmId: _str(json['farm_id']),
      crop: _str(json['crop']),
      issuedAt: DateTime.tryParse(_str(json['issued_at']) ?? ''),
    );
  }
}

const Map<String, String> kEngineConfidenceAr = {
  'high': 'ثقة عالية',
  'medium': 'ثقة متوسّطة',
  'low': 'ثقة منخفضة',
  'none': 'بلا ثقة كافية',
  'blocked': 'محجوبة',
  'unknown': 'غير معروفة',
};

// ═══════════════════════════════════════════════════════════════════
// تصعيد الآفة (POST /api/v1/pest-escalation/run)
// ═══════════════════════════════════════════════════════════════════

class PestWorkflow {
  const PestWorkflow({
    required this.workflowId,
    required this.status,
    this.currentStep,
    this.completedSteps = const [],
    this.error,
    this.context = const {},
    this.stepResults = const {},
    this.execution,
  });

  final String workflowId;
  final String status;
  final String? currentStep;
  final List<String> completedSteps;
  final String? error;
  final Map<String, dynamic> context;

  /// نتائج الخطوات كما أعادها الخادم (step_results)؛ execute منها هو نتيجة التنفيذ
  /// الحقيقيّة (executed + execution_ref، أو executed=false مع السبب). W3-07.
  final Map<String, dynamic> stepResults;

  /// الخادم يميز بين اكتمال التدفّق وإثبات الإجراء الماديّ. غيابه يعني خادماً أقدم.
  final Map<String, dynamic>? execution;

  bool get suspended => status == 'suspended';

  factory PestWorkflow.fromJson(Map<String, dynamic> json) {
    final wf = _map(json['workflow']);
    final id = _str(wf?['workflow_id']);
    final status = _str(wf?['status']);
    if (wf == null || id == null || status == null) {
      throw const FormatException('استجابة التصعيد بلا workflow.');
    }
    return PestWorkflow(
      workflowId: id,
      status: status,
      currentStep: _str(wf['current_step']),
      completedSteps: _strList(wf['completed_steps']),
      error: _str(wf['error']),
      context: _map(json['context']) ?? const {},
      stepResults: _map(json['step_results']) ?? const {},
      execution: _map(json['execution']),
    );
  }
}

const Map<String, String> kWorkflowStatusAr = {
  'running': 'قيد التشغيل',
  'suspended': 'مُعلَّق بانتظار موافقة الخبير',
  'completed': 'مكتمل',
  'failed': 'فشل',
  'compensated': 'مُعوَّض (تراجع)',
  'compensation_failed': 'فشل التراجع — يحتاج تدخّلاً',
};

const Map<String, String> kWorkflowStepAr = {
  'detect': 'الرصد',
  'confirm': 'التأكيد',
  'recommend': 'التوصية',
  'await_approval': 'انتظار الموافقة',
  'execute': 'التنفيذ',
  'follow_up': 'المتابعة',
};
