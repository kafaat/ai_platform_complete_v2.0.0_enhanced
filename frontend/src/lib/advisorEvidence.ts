// What the advisor's answer rests on, in a form the farmer can check.
//
// The runtime returns publisher, link, revision and page for every retrieved excerpt, a
// structured advisory envelope (human review, limitations, missing evidence) and whether
// retrieval was available at all. The chat used to show four raw evidence ids and a fixed
// "RAG/KG/Field Memory" badge, so none of that reached the screen.

export interface AdvisorCitation {
  chunkId: string;
  publisher: string | null;
  // File name of a tenant-uploaded document; such a reference has no publisher or web link.
  documentName: string | null;
  // Only http(s) links are offered as links; internal schemes stay text.
  href: string | null;
  revision: string | null;
  locator: string | null;
}

export interface AdvisorNotices {
  requiresHumanReview: boolean;
  limitations: string[];
  evidenceMissing: string[];
}

interface EvidenceSourceLike { key: string; label_ar?: string; available?: boolean; count?: number; held_count?: number; result_status?: string }

const LIMITATION_LABELS: Record<string, string> = {
  imagery_date_measurements_unavailable: 'لا تتوفر قياسات موثّقة لتاريخ الصورة المطلوب',
  answered_by_measurement_evidence_only: 'قياس الصورة بتاريخه، بلا نموذج — أدلّة فقط',
  generation_failed_evidence_only: 'فشل التوليد — أدلّة فقط',
  generation_blocked_by_policy_evidence_only: 'محجوب بالسياسة — أدلّة فقط',
  generation_suppressed_evidence_only: 'أُخمِد خرج النموذج — أدلّة فقط',
  generation_disabled_evidence_only: 'لا نموذج مُفعَّل — أدلّة فقط',
  proposed_actions_await_human_approval: 'إجراءات مقترحة بانتظار موافقة بشريّة',
  confidence_unavailable: 'جودة الدليل غير متاحة',
  low_confidence: 'جودة دليل منخفضة',
  tool_calls_truncated: 'اقتُطعت استدعاءات الأدوات',
  tool_audit_unconfirmed: 'لم يتأكّد حفظ سجلّ تدقيق الأدوات.',
};

const REFERENCE_HOLD_LABELS: Record<string, string> = {
  approval_manifest_invalid: 'سجلّ اعتماد المراجع غير صالح',
  excerpt_is_not_an_object: 'بنية المقتطف غير صالحة',
  excerpt_has_no_text: 'المقتطف بلا نص',
  content_digest_mismatch: 'بصمة المقتطف لا تطابق أصله',
  source_revision_missing: 'نسخة المصدر غير موثّقة',
  no_approval_record: 'المقتطف ينتظر الاعتماد',
  approval_record_invalid: 'بيانات الاعتماد غير صالحة',
  approval_not_yet_effective: 'لم يبدأ سريان الاعتماد',
  approval_expired: 'انتهت صلاحية اعتماد المرجع',
  question_crop_unknown: 'لم يُحدّد المحصول',
  crop_not_applicable: 'المرجع خارج نطاق المحصول',
  question_region_unknown: 'لم تُحدّد المنطقة',
  region_not_applicable: 'المرجع خارج نطاق المنطقة',
  jurisdiction_not_applicable: 'المرجع خارج النطاق التنظيمي',
};

const MISSING_LABELS: Record<string, string> = {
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
  imagery_date_measurements_unavailable: LIMITATION_LABELS.imagery_date_measurements_unavailable,
  imagery_date_unverified: 'لم يتأكد وجود مشهد في تاريخ الصورة المطلوب',
  tool_execution_claim_requires_review: 'يتطلّب ادعاء تنفيذ الأداة مراجعة سجلّ الموافقة',
  no_grounding_evidence: 'لا دليل مرجعيّ يسند الإجابة',
  'context_pack:incomplete': 'سياق الحقل غير مكتمل',
  'context_pack:unverified': 'جاهزيّة سياق الحقل غير مؤكَّدة',
  'context_pack:warnings_invalid': 'تنبيهات سياق الحقل غير مقروءة',
};

const RAG_REASON_LABELS: Record<string, string> = {
  tenant_corpus_empty: 'لا توجد قاعدة معرفة مراجَعة لهذا الحساب بعد',
  rag_transport_unavailable: 'خدمة المراجع غير متاحة الآن',
  rag_retrieval_unavailable: 'خدمة المراجع غير متاحة الآن',
  rag_corpus_uninitialized: 'لم تُفهرس قاعدة المراجع بعد',
};

function text(value: unknown): string | null {
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

function strings(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map(text).filter((v): v is string => v !== null);
}

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

// Uploaded documents are cited as `tenant-upload://<tenant>/<file name>`: the name is the
// only thing that identifies them to the reader, and the tenant id is not shown.
function uploadedDocumentName(uri: string | null): string | null {
  const match = uri ? /^tenant-upload:\/\/[^/]+\/(.+)$/i.exec(uri) : null;
  if (!match) return null;
  const name = match[1].split('/').pop() ?? '';
  try {
    return decodeURIComponent(name).trim() || null;
  } catch {
    return name.trim() || null;
  }
}

export function citationsFromAnnotations(annotations: unknown): AdvisorCitation[] {
  const rag = record(annotations)?.rag;
  if (!Array.isArray(rag)) return [];
  const seen = new Set<string>();
  const out: AdvisorCitation[] = [];
  for (const raw of rag) {
    const item = record(raw);
    const chunkId = text(item?.chunk_id);
    if (!item || !chunkId || seen.has(chunkId)) continue;
    seen.add(chunkId);
    const uri = text(item.source_uri);
    const page = text(item.page);
    const section = text(item.section);
    out.push({
      chunkId,
      publisher: text(item.publisher),
      documentName: uploadedDocumentName(uri),
      href: uri && /^https?:\/\//i.test(uri) ? uri : null,
      revision: text(item.source_revision),
      locator: [section, page ? `ص ${page}` : null].filter(Boolean).join(' · ') || null,
    });
  }
  return out;
}

// References that were retrieved but never checked against their original: the runtime keeps
// them out of the answer and returns pointers only.
export function unverifiedReferenceCount(annotations: unknown): number {
  const refs = record(annotations)?.unverified_seed_references;
  return Array.isArray(refs) ? refs.length : 0;
}

export function advisoryNotices(advisory: unknown): AdvisorNotices {
  const env = record(advisory);
  return {
    // Fail-safe like the server: an absent or malformed envelope means review is required.
    requiresHumanReview: env?.requires_human_review !== false,
    limitations: strings(env?.limitations).map((code) => LIMITATION_LABELS[code] ?? code),
    evidenceMissing: strings(env?.evidence_missing).map((code) => {
      if (MISSING_LABELS[code]) return MISSING_LABELS[code];
      if (code.startsWith('reference_held:')) {
        const reason = code.slice('reference_held:'.length);
        return Object.prototype.hasOwnProperty.call(REFERENCE_HOLD_LABELS, reason) ? REFERENCE_HOLD_LABELS[reason] : 'مرجع محجوز للمراجعة';
      }
      if (code.startsWith('gap:')) return `فجوة معرفة: ${code.slice(4)}`;
      if (code.startsWith('context_pack:')) return `سياق الحقل: ${code.slice(13)}`;
      return code;
    }),
  };
}

// A withheld proposal is not a pending approval. Never replay a settled answer;
// the owner explicitly decides whether a new request can be made.
export function approvalsWithheldText(value: unknown): string | null {
  const hold = record(value);
  const count = hold?.count;
  if (typeof count !== 'number' || !Number.isSafeInteger(count) || count <= 0) return null;
  let reason = 'تعذّر إتاحة الموافقة بصورة مؤكّدة.';
  switch (hold?.reason) {
    case 'advice_receipt_not_persisted':
    case 'advice_receipt_unconfirmed':
      reason = 'لم يتأكّد حفظ سجلّ الاستشارة.';
      break;
    case 'advice_receipt_field_mismatch':
    case 'advice_receipt_field_required':
      reason = 'لم يُتحقّق من ارتباط سجلّ الاستشارة بالحقل المطلوب.';
      break;
    case 'advice_not_verified':
      reason = 'لم تُعتمد الاستشارة للتحويل إلى إجراء.';
      break;
    case 'approval_not_persisted':
    case 'approval_write_unconfirmed':
      reason = 'لم يتأكّد حفظ طلب الموافقة.';
      break;
  }
  const retryableReason = [
    'advice_receipt_not_persisted', 'advice_receipt_unconfirmed',
    'approval_not_persisted', 'approval_write_unconfirmed',
  ].some(code => code === hold?.reason);
  const next = retryableReason && hold?.retryable === true && hold?.retry_with === 'new_idempotency_key'
    ? 'يمكن تقديم طلب جديد بعد التحقّق من الحالة؛ لا تُعِد إرسال الطلب السابق.'
    : 'تحتاج مراجعة الحالة؛ لا تُعاملها كموافقة معلّقة.';
  return `إجراءات لم تُتح للموافقة (${count}) — ${reason} ${next}`;
}

export function ragUnavailableText(ragAvailable: unknown, reason: unknown): string | null {
  if (ragAvailable !== false) return null;
  const code = text(reason);
  const label = code ? RAG_REASON_LABELS[code.toLowerCase()] : null;
  return label ?? `المراجع غير متاحة لهذه الإجابة${code ? ` (${code})` : ''}`;
}

const PRODUCT_LABELS: Record<string, string> = {
  soil: 'التربة',
  weather: 'الطقس',
  spectral: 'الطيف',
  field_state: 'حالة الحقل',
};

const UNSCORED_LABELS: Record<string, string> = {
  product_absent: 'غير متاح',
  quality_not_validated: 'جودته غير معتمدة',
  not_operationally_eligible: 'غير مؤهَّل تشغيليّاً',
  limitations_declared: 'أعلن مالكه قيوداً',
  no_numeric_confidence: 'لا يُصدر مالكه درجة ثقة',
  confidence_out_of_range: 'درجة ثقته خارج المدى',
  not_canonical_field_state: 'لا حالة حقل قانونيّة',
};

// AI-EVIDENCE-QUALITY-STRUCTURAL-ZERO-01: with no product declaring a confidence the runtime
// returns ``confidence: null``. It is shown as not measured, with why each product did not
// count, never as "0%".
export function confidenceNotMeasuredText(confidence: unknown, unscored: unknown): string | null {
  if (typeof confidence === 'number') return null;
  const reasons = record(unscored);
  const parts = reasons
    ? Object.entries(reasons).map(([product, code]) => {
        const c = text(code);
        return `${PRODUCT_LABELS[product] ?? product}: ${(c && UNSCORED_LABELS[c]) ?? c ?? 'غير معروف'}`;
      })
    : [];
  return parts.length ? `جودة الدليل غير مقيسة — ${parts.join(' · ')}` : 'جودة الدليل غير مقيسة';
}

// Presentation status is distinct from `available`, which means that the
// answer actually contains usable evidence. A reachable KG with zero edges
// must not be announced as an outage; the same applies to a tenant RAG corpus
// with no approved readable content. Older responses retain legacy wording.
export function evidenceSourceText(src: EvidenceSourceLike): string {
  const label = src.label_ar || src.key;
  const description = typeof src.count === 'number' ? `${label} · ${src.count}` : label;
  switch (src.result_status) {
    case 'held_for_review': return `${label} · مراجع محجوزة للمراجعة${typeof src.held_count === 'number' ? ` (${src.held_count})` : ''}`;
    case 'no_results': return `${description} · لا نتائج`;
    case 'unavailable': return `${description} · غير متاح`;
    case 'not_queried': return `${description} · لم يُستعلم`;
    case 'unknown': return `${description} · الحالة غير مؤكدة`;
    case 'has_results': return description;
    default: return src.available === true
      ? description
      : `${description} · ${src.available === false ? 'غير متاح' : 'التوافر غير مؤكّد'}`;
  }
}

// The badge names only the sources this answer actually had.
export function sourceBadgeText(sources: readonly EvidenceSourceLike[] | undefined): string {
  const available = (sources ?? [])
    .filter((s) => s.available === true)
    .map((s) => s.label_ar || s.key);
  return available.length
    ? `SAHOOL AI Runtime · ${available.join(' · ')}`
    : 'SAHOOL AI Runtime · بلا أدلّة متاحة';
}

// The advisory envelope does not report a failed audit write, so it is shown on its own:
// an answer whose record was not saved must not look like a recorded consultation.
export function auditNotPersistedText(auditEvent: unknown): string | null {
  if (auditEvent == null) return null; // Legacy answer with no audit report.
  const unconfirmed = 'لم يتأكّد حفظ سجلّ تدقيق لهذه الإجابة.';
  const notSaved = 'لم يُحفَظ سجلّ تدقيق لهذه الإجابة.';
  const event = record(auditEvent);
  if (!event || (event.persisted != null && typeof event.persisted !== 'boolean')) return unconfirmed;
  const { status, persisted } = event;
  // Retain legacy persisted-only replies; an explicit but incomplete or contradictory
  // report must not imply either a confirmed write or a confirmed failure.
  if (status == null) return persisted === true ? null : persisted === false ? notSaved : unconfirmed;
  if (status === 'recorded') return persisted === true ? null : unconfirmed;
  if (persisted === true || status === 'unconfirmed') return unconfirmed;
  if (status === 'failed' || status === 'not_persisted' || status === 'skipped') return notSaved;
  return unconfirmed;
}

// The owner assigns the acquisition day. Preserve its calendar day even with an offset.
export function advisorSceneDays(timeline: unknown, today: string): string[] {
  const source = record(timeline);
  const indicators = record(source?.per_indicator);
  if (source?.available !== true || !indicators) return [];
  const days = new Set<string>();
  for (const entry of Object.values(indicators)) {
    const block = record(entry);
    if (block?.available !== true || !Array.isArray(block.dates)) continue;
    for (const item of block.dates) {
      const obj = record(item);
      const raw = obj ? obj.date ?? obj.acquisition_date ?? obj.acquisition_datetime : item;
      if (typeof raw !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:$|[T ])/.test(raw) || !Number.isFinite(Date.parse(raw))) continue;
      const day = raw.slice(0, 10);
      const midnight = Date.parse(day);
      if (day <= today && Number.isFinite(midnight) && new Date(midnight).toISOString().slice(0, 10) === day) days.add(day);
    }
  }
  return Array.from(days).sort().reverse();
}

// This panel is an inventory of recorded evidence, never an approval or a receipt.
export function recordedFieldProducts(
  data: { field_id?: string; tenant_id?: string; selected_imagery_date?: string | null; annotations?: unknown; audit_event?: unknown },
  tenant: string | undefined, field: string | undefined, requestedDay?: string,
): string[] {
  if (!tenant || !field || tenant !== data.tenant_id || field !== data.field_id || requestedDay ||
    data.selected_imagery_date != null || record(data.audit_event)?.persisted !== true) return [];
  const view = record(record(data.annotations)?.field_evidence);
  if (view?.schema !== 'sahool.field_evidence.v1' || view.scope !== 'field' ||
      view.causal_claim_permitted !== false || !text(view.evidence_id)?.startsWith('field-view:') ||
      !text(view.state_digest) || !Array.isArray(view.edges)) return [];
  const products = new Set<string>();
  for (const item of view.edges) {
    const edge = record(item);
    const product = text(edge?.product);
    if (edge?.relation !== 'has_observation' || !product || !Object.prototype.hasOwnProperty.call(PRODUCT_LABELS, product)
      || !text(edge.source) || !Array.isArray(edge.paths) || !edge.paths.length ||
      !edge.paths.every((path: unknown) => typeof path === 'string' && path.startsWith(`/${product}/`))) continue;
    products.add(PRODUCT_LABELS[product]);
  }
  return Array.from(products);
}

// Store only the expiry instant of a live, specialist-scoped owner response.
// Quantities, actions and record identifiers must never enter message history.
export function reviewedIrrigationExpiry(
  data: { field_id?: string; tenant_id?: string; selected_imagery_date?: string | null; audit_event?: unknown; engine_proposals?: unknown },
  tenant: string | undefined, field: string | undefined, now: number,
): number | undefined {
  if (!tenant || !field || data.tenant_id !== tenant || data.field_id !== field || data.selected_imagery_date) return;
  const event = record(data.audit_event);
  const review = record(data.engine_proposals);
  if (event?.status !== 'recorded' || event.persisted !== true || event.entity_id !== field ||
    event.event_type !== 'ai.suggestion.generated' || !text(event.receipt_id) ||
    review?.schema_version !== 'sahool.engine_proposal_review.v1' || review.tenant_id !== tenant ||
    review.field_id !== field || review.verified_specialty !== 'irrigation' ||
    review.enabled !== true || review.read_only !== true || review.requires_human_review !== true ||
    review.computed_in_request !== false || review.model_may_alter_amounts !== false ||
    !Array.isArray(review.proposals)) return;
  for (const candidate of review.proposals) {
    const item = record(candidate);
    const validity = record(item?.validity);
    if (item?.tenant_id !== tenant || item.field_id !== field || item.proposal_kind !== 'irrigation' ||
      item.owning_service !== 'sahool-platform' || item.status !== 'awaiting_specialist_review' ||
      item.approved !== false || item.execution_allowed !== false || item.executable !== false ||
      item.requires_human_review !== true || item.recommendation_only !== true || item.computed_in_request !== false ||
      validity?.state !== 'current' || validity.basis !== 'owner_schedule_horizon') continue;
    const start = text(validity.valid_from);
    const end = text(validity.valid_until);
    const zone = /(?:Z|[+-]\d\d:\d\d)$/;
    if (start && end && zone.test(start) && zone.test(end) &&
        Date.parse(start) <= now && Date.parse(end) > now) return Date.parse(end);
  }
}
