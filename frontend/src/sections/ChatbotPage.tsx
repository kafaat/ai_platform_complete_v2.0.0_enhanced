
// XSS Protection — escape ALL html entities first, then allow ONLY our own markdown tags.
// السابق (regex لإزالة <script> فقط) كان ضعيفاً: يتجاوزه <img onerror>, <svg>, إلخ.
// النهج الصحيح: نهرب كل HTML أولاً (فلا وسم خام ينجو)، ثم نضيف تنسيقنا الآمن لاحقاً.
const escapeHtml = (s: string) =>
  s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
   .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
// renderMarkdown: يهرب أولاً ثم يطبّق تنسيقنا (bold + bullet) على نصّ آمن.
const renderMarkdown = (s: string) =>
  escapeHtml(s)
    .replace(/\*\*(.*?)\*\*/g, '<strong class="text-emerald-700">$1</strong>')
    .replace(/^•\s/gm, '<span class="text-emerald-500">•</span> ');
// ═══════════════════════════════════════════════════════════════════
// SAHOOL — ChatbotPage موصول بـ AI Agronomist Runtime الحقيقيّ (POST /api/ai-agronomist/chat)
import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import {
  Bot, Send, User, Loader2, Droplets, Bug,
  FlaskConical, ThumbsUp, ThumbsDown, Copy, Clock,
  Trash2, RefreshCw, Sparkles, Leaf, AlertCircle,
  ChevronDown, Wheat, BarChart3, Cpu,
} from 'lucide-react';
import { useAuthStore, useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { can } from '../lib/permissions';
import { useSelectedField } from '../hooks/useSelectedField';
import { kongApi } from '../services/api';
import { describeAdvisorFailure } from '../lib/advisorError';
import {
  advisorSceneDays, recordedFieldProducts, reviewedIrrigationExpiry, advisoryNotices, approvalsWithheldText, auditNotPersistedText, citationsFromAnnotations, confidenceNotMeasuredText, evidenceSourceText,
  ragUnavailableText, sourceBadgeText, unverifiedReferenceCount, type AdvisorCitation, type AdvisorNotices,
} from '@/lib/advisorEvidence';
import { FieldBoundaryProposalPanel } from '../components/maphub/FieldBoundaryProposalPanel';
import { ProductivityZonesPanel } from '../components/maphub/ProductivityZonesPanel';
import { SoilSamplingPlannerPanel } from '../components/maphub/SoilSamplingPlannerPanel';
import { VraPrescriptionPanel } from '../components/maphub/VraPrescriptionPanel';

import { ProposalReview, isObject, proposalRows, type FollowProposal, type ProposalRead } from '../components/maphub/ProposalReview';

interface FieldAiContextPack {
  tenant_id?: string;
  field_id: string;
  days: number;
  ai_context_summary_ar?: string;
  imagery_timeline?: { unique_scene_dates?: number; total_dates?: number; per_indicator?: Record<string, { total?: number }> };
  weather_history?: { available?: boolean; summary?: Record<string, unknown> };
  operations_timeline?: { total?: number };
  drawing_context?: { total?: number; counts_by_kind?: Record<string, number> };
  readiness?: { complete?: boolean; warnings?: string[]; imagery_history_absent?: boolean; imagery_observed_window_days?: number };
}

// نموذج ذكاء قابل للاختيار (يأتي من كتالوج AI_MODELS عبر /api/v1/ai/models).
interface AiModel { id: string; label: string }
interface AiModelsCatalog { default_model?: string | null; available?: boolean; models?: AiModel[] }
interface AiEvidenceSource { key: string; label_ar?: string; available?: boolean; count?: number; held_count?: number; result_status?: string }
// شفافيّة الـHarness (V55 المرحلة ٥): ماذا يرى الوكيل، قدراته، أدواته، وموافقاته.
interface HarnessToolCall { tool?: string; outcome?: string; risk?: string; requires_approval?: boolean; reason?: string; data?: Record<string, unknown> | null }
interface HarnessApproval { id?: string; tool?: string; risk?: string; status?: string; params?: Record<string, unknown>; capability?: string }
interface HarnessTransparency {
  sees?: { field_id?: string | null; active_layer?: string | null; selected_date?: string | null; raster_ready?: boolean; weather_source?: string | null; blind?: boolean };
  notes?: string[];
  capabilities?: string[];
  data_sharing_level?: string;
  tool_calls?: HarnessToolCall[];
  pending_approvals?: HarnessApproval[];
}
interface AiChatResponse {
  selected_imagery_date?: string | null;
  selected_imagery_scene_verified?: boolean;
  selected_imagery_measurements_available?: boolean;
  // The tools' results. `harness.tool_calls` describes the same calls without their data.
  tool_calls?: HarnessToolCall[];
  tenant_id?: string;
  field_id?: string;
  reclamation_evidence?: Record<string, unknown>;
  answer_ar?: string;
  message?: string;
  confidence?: number;
  evidence_ids?: string[];
  evidence_sources?: AiEvidenceSource[];
  mode?: string;
  generation_provider?: string | null;
  generation_model?: string | null;
  generation_status?: string;
  ai_context_pack_readiness?: { warnings?: string[]; imagery_history_absent?: boolean; imagery_observed_window_days?: number } | null;
  harness?: HarnessTransparency | null;
  annotations?: unknown;
  advisory?: unknown;
  rag_available?: boolean;
  rag_unavailable_reason?: string | null;
  confidence_calibrated?: boolean;
  confidence_unscored?: unknown;
  engine_proposals?: unknown;
  audit_event?: { persisted?: boolean; status?: string; advisory_validation?: Record<string, unknown> };
  approvals_withheld?: unknown;
}

// Keep planning data outside the validated prose, clipboard and subsequent requests.
// In evidence-only mode the server already renders it with the original answer.
function reclamationNote(data: AiChatResponse, tenantId?: string, fieldId?: string) {
  const audit = data.audit_event;
  const receipt = audit?.advisory_validation;
  const block = data.reclamation_evidence;
  if (!tenantId || !fieldId || data.tenant_id !== tenantId || data.field_id !== fieldId ||
      data.mode !== 'validated_field_facts' || data.generation_status !== 'validated_structured_facts' ||
      audit?.persisted !== true || audit.status !== 'recorded' || receipt?.status !== 'verified' ||
      receipt.schema_version !== 'sahool.structured_advisory.v1' ||
      receipt.tenant_id !== tenantId || receipt.field_id !== fieldId ||
      !data.answer_ar || receipt.answer_ar !== data.answer_ar ||
      receipt.creates_decision !== false || receipt.executes_action !== false ||
      !Array.isArray(receipt.claims) || !receipt.claims.length ||
      !Array.isArray(receipt.candidate_previews) || receipt.candidate_previews.length !== 0 ||
      block?.source !== 'soil-service' || block.tenant_id !== tenantId || block.field_id !== fieldId ||
      block.execution_authorized !== false || block.local_compliance_evaluated !== false ||
      block.input_quality !== 'caller_supplied_unverified' ||
      typeof block.evidence_digest !== 'string' || !/^[a-f0-9]{64}$/.test(block.evidence_digest) ||
      !Array.isArray(data.evidence_ids) || !data.evidence_ids.includes('soil-service:reclamation:' + block.evidence_digest) ||
      !Array.isArray(block.blocked_actions) || !block.blocked_actions.includes('reclamation_execution')) return;

  const parts: string[] = [];
  for (const key of ['gypsum', 'land_capability']) {
    const item = block[key];
    if (item === null) continue;
    if (!item || typeof item !== 'object' || Array.isArray(item)) return;
    const fact = item as Record<string, unknown>;
    if (fact.input_basis !== 'synthetic' && fact.input_basis !== 'operator_supplied') return;
    const basis = fact.input_basis === 'synthetic' ? 'بيانات افتراضية' : 'بيانات مدخلة يدويًا';
    if (key === 'gypsum') {
      const rate = fact.gypsum_t_per_ha;
      if (fact.status === 'estimated' && typeof rate === 'number' && Number.isFinite(rate) &&
          rate >= 0 && block.blocked_actions.includes('gypsum_rate')) {
        parts.push(`تقدير الجبس ${rate} طن/هكتار (${basis})`);
      } else if (fact.status === 'not_evaluated' && rate === null) parts.push('تعذّر تقدير الجبس');
      else return;
    } else {
      const label = fact.capability_class;
      if (fact.standard !== 'USDA-AH210-INDICATIVE@v1' || fact.calibrated_for_region !== false ||
          !Array.isArray(fact.missing_factors)) return;
      if (fact.status === 'estimated' && !fact.missing_factors.length && typeof label === 'string' &&
          ['I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII'].includes(label)) {
        parts.push(`صنف قدرة الأرض الإرشادي ${label} (${basis})`);
      } else if (fact.status === 'incomplete' && fact.missing_factors.length && label === null) {
        parts.push('تصنيف الأرض غير مكتمل');
      } else return;
    }
  }
  if (parts.length) return parts.join('، ') + '. بيانات غير متحققة للتخطيط فقط، لا تجيز التنفيذ.';
}

interface ChatTurn {
  id: number;
  body: { question: string; field_id?: string; selected_imagery_date?: string; language: 'ar'; final_k: number; model?: string; tool_calls?: ProposalRead[] };
  replayKey?: string;
}
const MODEL_STORE_KEY = 'sahool.ai.model';

function advisorHealth(signal?: AbortSignal) {
  return kongApi.get('/api/ai-agronomist/healthz', { timeout: 4000, signal });
}

function toolDataFor(toolCalls: HarnessToolCall[] | undefined, toolName: string): Record<string, unknown> | null {
  const found = toolCalls?.find((tc) => tc?.tool === toolName && isObject(tc.data) && ['ok', 'executed'].includes(tc.outcome ?? ''));
  return (found?.data as Record<string, unknown>) ?? null;
}

// ── Quick suggestion chips ───────────────────────────────────────
// Questions the advisor can answer from evidence it holds: it explains field data and
// cites references; it does not prescribe irrigation timing, fertiliser or pest control.
const SUGGESTIONS = [
  { icon:Leaf,         text:'ما البيانات المتاحة عن حقلي الآن؟' },
  { icon:BarChart3,    text:'ماذا تُظهر مؤشرات الغطاء النباتي لحقلي؟' },
  { icon:Droplets,     text:'ما بيانات الطقس المسجّلة لحقلي؟' },
  { icon:FlaskConical, text:'هل لحقلي تحليل تربة موثّق؟' },
  { icon:Bug,          text:'ما المراجع المتاحة عن آفات محصولي؟' },
  { icon:Wheat,        text:'ما الذي ينقص لتكتمل بيانات حقلي؟' },
];

// ── TypeWriter hook ──────────────────────────────────────────────
function useTypewriter(text: string, speed = 12, enabled = true) {
  const [displayed, setDisplayed] = useState('');
  const [done, setDone] = useState(false);
  useEffect(() => {
    if (!enabled) { setDisplayed(text); setDone(true); return; }
    setDisplayed(''); setDone(false);
    let i = 0;
    const timer = setInterval(() => {
      i++;
      if (i <= text.length) setDisplayed(text.slice(0, i));
      else { clearInterval(timer); setDone(true); }
    }, speed);
    return () => clearInterval(timer);
  }, [text, speed, enabled]);
  return { displayed, done };
}

// ── Message types ────────────────────────────────────────────────
interface Msg {
  id:        string;
  role:      'user' | 'assistant';
  content:   string;
  timestamp: Date;
  liked?:    boolean;
  disliked?: boolean;
  source?:   'ai-runtime' | 'fallback';
  requestFieldId?: string | null;
  scopedFieldId?: string;
  scopeMismatch?: boolean;
  tokens?:   number;
  confidence?: number;
  mode?: string;
  generationProvider?: string | null;
  generationModel?: string | null;
  generationStatus?: string;
  evidenceIds?: string[];
  evidenceSources?: AiEvidenceSource[];
  readinessWarnings?: string[];
  harness?: HarnessTransparency;
  toolCalls?: HarnessToolCall[];
  citations?: AdvisorCitation[];
  unverifiedReferences?: number;
  notices?: AdvisorNotices;
  ragUnavailable?: string | null;
  confidenceCalibrated?: boolean;
  confidenceNotMeasured?: string | null;
  auditNotPersisted?: string | null;
  approvalsWithheld?: string | null;
  reclamationNote?: string;
  sceneDay?: string;
  datedEvidenceUnavailable?: boolean;
  fieldProducts?: string[];
  reviewExpiry?: number;
}

// ── BotMessage component ─────────────────────────────────────────
function IrrigationReviewNote({ until }: { until: number }) {
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    const refresh = () => setExpired(Date.now() >= until);
    const timer = window.setTimeout(refresh, Math.max(0, until - Date.now()));
    document.addEventListener('visibilitychange', refresh);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [until]);
  if (expired || until <= Date.now()) return null;
  return <p className="text-xs text-sahool-muted">
    مقترح من محرّك الري بانتظار مراجعة المختص. تنتهي صلاحية الجدول في{' '}
    <time dateTime={new Date(until).toISOString()}>{new Date(until).toLocaleString('ar')}</time>. لا يوجد إذن بالتنفيذ.
  </p>;
}

function BotMessage({ msg, isLatest, activeField, follow }: {
  msg: Msg; isLatest: boolean; activeField?: string | null; follow?: FollowProposal;
}) {
  const field = activeField && activeField === msg.scopedFieldId ? activeField : undefined;
  function review(data: Record<string, unknown> | null, rows: Record<string, unknown>[]) {
    const inScope = field && data?.field_id === field && rows.every(r =>
      r.field_id === undefined || r.field_id === field);
    return {
      rows, fieldId: inScope ? field : undefined,
      follow: Array.isArray(msg.harness?.capabilities) && msg.harness.capabilities.includes('can_read_historical_imagery') ? follow : undefined,
    };
  }
  const { displayed, done } = useTypewriter(msg.content, 10, isLatest);
  const [copied, setCopied] = useState(false);
  const [liked, setLiked]   = useState(msg.liked  || false);
  const [disliked, setDis]  = useState(msg.disliked || false);
  const [approvalStates, setApprovalStates] = useState<Record<string, string>>({});

  const role = useAuthStore(s => s.user?.role);
  const mayDeny = can(role, 'approve', 'agent-tool');
  const denyApproval = async (approval: HarnessApproval) => {
    // Every card here was requested by the current chat user. A second approver uses the console.
    if (!mayDeny) return;
    const key = approval.id || approval.tool || 'approval';
    setApprovalStates(s => ({ ...s, [key]: 'sending' }));
    try {
      // لا نُرسِل approver من العميل: المُعتمِد الرسميّ يُشتقّ خادميّاً من هويّة المستخدِم
      // المُصادَقة عبر البوّابة (X-User-Id، SEC-3.1) — لا يمكن انتحاله بتحرير الحمولة.
      await kongApi.post('/api/ai-agronomist/approvals/deny', {
        approval,
        reason: 'denied_by_user',
      });
      setApprovalStates(s => ({ ...s, [key]: 'denied' }));
    } catch {
      setApprovalStates(s => ({ ...s, [key]: 'failed' }));
    }
  };

  const copy = () => {
    navigator.clipboard?.writeText(msg.content.replace(/\*\*/g, ''));
    setCopied(true); setTimeout(() => setCopied(false), 1500);
  };

  return (
    <div className="flex gap-3">
      <div className="w-8 h-8 rounded-lg bg-emerald-100 flex items-center justify-center shrink-0 mt-0.5">
        <Bot className="w-4 h-4 text-emerald-600" />
      </div>
      <div className="max-w-[82%]">
        <div className="bg-slate-50 border border-slate-100 rounded-2xl rounded-tr-sm px-4 py-3">
          <div className="text-sm leading-relaxed text-slate-700 whitespace-pre-wrap"
            dangerouslySetInnerHTML={{ __html:
              renderMarkdown(isLatest ? displayed : msg.content)
            }}
          />
          {/* Source badge + evidence transparency */}
          {msg.source && (
            <div className="mt-2 pt-2 border-t border-slate-100 space-y-2">
              <span className="text-[10px] text-sahool-muted" data-testid="ai-answer-field">
                {msg.requestFieldId ? `حقل السؤال: ${msg.requestFieldId}` : 'سؤال عامّ بلا حقل'}
              </span>
              {msg.reclamationNote && (
                <p data-testid="ai-reclamation-note" className="rounded-lg bg-amber-50 p-2 text-xs leading-relaxed text-amber-900">
                  {msg.reclamationNote}
                </p>
              )}
              <div className="flex items-center gap-2">
                {msg.source === 'ai-runtime'
                  ? <><Sparkles className="w-3 h-3 text-ops-info" /><span className="text-[10px] text-sahool-muted" data-testid="ai-source-badge">{sourceBadgeText(msg.evidenceSources)}</span></>
                  : <><AlertCircle className="w-3 h-3 text-ops-warning" /><span className="text-[10px] text-ops-warning">تعذّر جلب الأدلة</span></>
                }
                {msg.confidence != null && (
                  <span title="جودة الأدلة كما أبلغت عنها مصادرها؛ ليست احتمال صحة الإجابة" className="text-[10px] text-emerald-800 bg-emerald-50 border border-emerald-100 rounded-full px-1.5 py-0.5">
                    جودة الدليل {Math.round(msg.confidence * 100)}٪{msg.confidenceCalibrated ? '' : ' · غير معايَرة'}
                  </span>
                )}
                {msg.confidence == null && msg.confidenceNotMeasured && (
                  <span data-testid="ai-confidence-not-measured" className="text-[10px] text-amber-800 bg-amber-50 border border-amber-100 rounded-full px-1.5 py-0.5">
                    جودة الدليل غير مقيسة
                  </span>
                )}
                {msg.mode && <span className="text-[10px] text-sahool-muted">{msg.mode}</span>}
                {msg.generationProvider && <span className="text-[10px] text-ops-info">{msg.generationProvider}{msg.generationModel ? ` · ${msg.generationModel}` : ''}</span>}
                {msg.tokens && <span className="text-[10px] text-sahool-text mr-auto">{msg.tokens} token</span>}
              </div>
              {msg.generationStatus?.startsWith('suppressed_') && (
                <p className="text-[11px] text-ops-warning">لم تُعرض إجابة النموذج لأن الأدلة والتحقق المتاحين لا يكفيان لاعتمادها.</p>
              )}
              {msg.evidenceSources && msg.evidenceSources.length > 0 && (
                <div className="flex flex-wrap gap-1" data-testid="ai-evidence-sources">
                  {msg.evidenceSources.slice(0, 6).map(src => (
                    <span key={src.key} className={`text-[10px] rounded-full px-1.5 py-0.5 border ${src.available === true ? 'bg-sky-50 text-ops-info border-sky-100' : 'bg-slate-50 text-sahool-muted border-slate-100'}`}>
                      {evidenceSourceText(src)}
                    </span>
                  ))}
                </div>
              )}
              {msg.evidenceIds && msg.evidenceIds.length > 0 && (
                <div className="text-[10px] text-sahool-muted" data-testid="ai-evidence-ids">
                  أدلة: {msg.evidenceIds.slice(0, 4).join('، ')}
                </div>
              )}
              {msg.citations && msg.citations.length > 0 && (
                <ul className="text-[10px] text-sahool-muted space-y-0.5" data-testid="ai-citations">
                  {msg.citations.slice(0, 5).map(c => (
                    <li key={c.chunkId}>
                      {c.href
                        ? <a href={c.href} target="_blank" rel="noopener noreferrer" className="text-ops-info underline">{c.publisher ?? c.href}</a>
                        : <span>{c.publisher ?? c.documentName ?? c.chunkId}</span>}
                      {c.locator && <span> · {c.locator}</span>}
                      {c.revision && <span> · مراجعة {c.revision}</span>}
                    </li>
                  ))}
                </ul>
              )}
              {msg.confidence == null && msg.confidenceNotMeasured && (
                // Visible text, not a hover tooltip: keyboard and touch users read why too.
                <p className="text-[10px] text-amber-800" data-testid="ai-confidence-not-measured-reasons">{msg.confidenceNotMeasured}</p>
              )}
              {msg.ragUnavailable && (
                <p className="text-[10px] text-ops-warning" data-testid="ai-rag-unavailable">{msg.ragUnavailable}</p>
              )}
              {msg.datedEvidenceUnavailable && (
                <p role="status" className="text-xs text-amber-800">لم يتأكد وجود قياسات للصورة في التاريخ المحدد.</p>
              )}
              {isLatest && msg.reviewExpiry !== undefined && <IrrigationReviewNote until={msg.reviewExpiry} />}
              {!!msg.fieldProducts?.length && (
                <p className="text-xs text-sahool-muted">مشاهدات مسجّلة للحقل · {msg.fieldProducts.join('، ')}</p>
              )}
              {msg.auditNotPersisted && (
                <p className="text-[10px] text-ops-warning" data-testid="ai-audit-not-persisted">{msg.auditNotPersisted}</p>
              )}
              {msg.approvalsWithheld && (
                <p role="status" className="text-[11px] text-ops-warning" data-testid="ai-approvals-withheld">{msg.approvalsWithheld}</p>
              )}
              {!!msg.unverifiedReferences && (
                <p className="text-[10px] text-sahool-muted" data-testid="ai-unverified-references">
                  {msg.unverifiedReferences} مرجع لم يُتحقَّق منه مقابل الأصل، فلم يدخل في الإجابة.
                </p>
              )}
              {msg.notices && (msg.notices.requiresHumanReview || msg.notices.limitations.length > 0 || msg.notices.evidenceMissing.length > 0) && (
                <div className="text-[10px] space-y-0.5" data-testid="ai-advisory-notices">
                  {msg.notices.requiresHumanReview && (
                    <p className="text-ops-warning font-medium">تحتاج مراجعة مختص زراعيّ قبل أيّ تنفيذ.</p>
                  )}
                  {msg.notices.limitations.length > 0 && (
                    <p className="text-sahool-muted">قيود: {msg.notices.limitations.join('؛ ')}</p>
                  )}
                  {msg.notices.evidenceMissing.length > 0 && (
                    <p className="text-sahool-muted">أدلّة ناقصة: {msg.notices.evidenceMissing.join('؛ ')}</p>
                  )}
                </div>
              )}
              {msg.readinessWarnings && msg.readinessWarnings.length > 0 && (
                <div className="text-[10px] text-ops-warning" data-testid="ai-readiness-warnings">
                  تنبيه جاهزية: {msg.readinessWarnings.slice(0, 2).join('؛ ')}
                </div>
              )}
              {/* شفافيّة الوكيل (V55): ماذا يرى، قدراته، الأدوات المستخدمة، والموافقات */}
              {msg.harness && (
                <div className="text-[10px] space-y-1" data-testid="ai-harness-transparency">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className={`rounded-full px-1.5 py-0.5 border ${msg.harness.sees?.blind ? 'bg-amber-50 text-amber-600 border-amber-100' : 'bg-emerald-50 text-emerald-600 border-emerald-100'}`}>
                      {msg.harness.sees?.blind ? 'رؤية منقوصة' : 'يرى الحقل'}
                    </span>
                    {msg.harness.sees?.raster_ready != null && (
                      <span className="text-sahool-muted">الصورة: {msg.harness.sees.raster_ready ? 'جاهزة' : 'غير جاهزة'}</span>
                    )}
                    {msg.harness.data_sharing_level && (
                      <span className="text-sahool-muted">مشاركة: {msg.harness.data_sharing_level}</span>
                    )}
                    {msg.harness.capabilities && (
                      <span className="text-sahool-muted">قدرات: {msg.harness.capabilities.length}</span>
                    )}
                  </div>
                  {msg.harness.notes && msg.harness.notes.length > 0 && (
                    <div className="text-sahool-muted" data-testid="ai-harness-notes">
                      {msg.harness.notes.slice(0, 2).join('؛ ')}
                    </div>
                  )}
                  {msg.harness.tool_calls && msg.harness.tool_calls.length > 0 && (
                    <div className="flex flex-wrap gap-1" data-testid="ai-harness-tools">
                      {msg.harness.tool_calls.slice(0, 6).map((tc, i) => (
                        <span key={`${tc.tool}-${i}`} className="rounded-full px-1.5 py-0.5 border bg-slate-50 text-sahool-muted border-slate-100">
                          {tc.tool} · {tc.outcome}
                        </span>
                      ))}
                    </div>
                  )}
                  {(() => {
                    const data = toolDataFor(msg.toolCalls, 'detect_field_boundaries');
                    return proposalRows(data?.proposed_boundaries).map((row, index) => (
                      <ProposalReview kind="boundary" key={JSON.stringify([field, index])} {...review(data, [row])}>
                        {actions => <FieldBoundaryProposalPanel proposals={[row]} source={String(data?.source ?? 'truecolor')}
                          onAccept={actions.zone} onEdit={actions.edit} onReject={actions.hide} />}
                      </ProposalReview>
                    ));
                  })()}
                  {(() => {
                    const data = toolDataFor(msg.toolCalls, 'generate_productivity_zones');
                    if (!data) return null;
                    const zones = proposalRows(data.zones ?? data.productivity_zones);
                    return <ProposalReview kind="zones" key={"zones-" + field} {...review(data, zones)}>
                      {actions => <ProductivityZonesPanel zones={zones} basis={String(data.basis ?? 'multi_index')}
                        method={String(data.method ?? '')} status={String(data.status ?? '')}
                        reasonCodes={Array.isArray(data.reason_codes) ? data.reason_codes.map(String) : []}
                        classifiedShare={typeof data.classified_field_share === 'number' ? data.classified_field_share : null}
                        limitations={Array.isArray(data.limitations) ? data.limitations.map(String) : []}
                        onAccept={actions.draft} onPlanSoilSampling={actions.sample} onReject={actions.hide} />}
                    </ProposalReview>;
                  })()}
                  {(() => {
                    const data = toolDataFor(msg.toolCalls, 'plan_soil_sampling');
                    if (!data) return null;
                    const plan = data.soil_sampling_plan ?? data.plan;
                    const points = proposalRows(data.sample_points);
                    const matched = [data, plan, ...points].every(part => !isObject(part) ||
                      (part.field_id === undefined || part.field_id === activeField));
                    return <ProposalReview kind="samples" key={"samples-" + field} {...review(matched ? data : null, points)}>
                      {actions => <SoilSamplingPlannerPanel plan={isObject(plan) ? plan : null} samplePoints={points}
                        fieldId={matched && !msg.scopeMismatch && typeof data.field_id === 'string' && data.field_id === activeField &&
                          (!msg.requestFieldId || msg.requestFieldId === activeField) ? data.field_id : undefined}
                        zonesWithoutPoints={Array.isArray(data.zones_without_points) ? data.zones_without_points.map(String) : []}
                        onAccept={actions.draft} onContinueToVra={actions.prescriptions} onReject={actions.hide} />}
                    </ProposalReview>;
                  })()}
                  {(() => {
                    const data = toolDataFor(msg.toolCalls, 'generate_vra_prescription');
                    if (!data || !isObject(data.vra_prescription)) return null;
                    const prescription = data.vra_prescription;
                    const zones = proposalRows(data.prescription_zones);
                    return zones.length ? <ProposalReview kind="vra" key={"vra-" + field} {...review(data, zones)}>
                      {actions => <VraPrescriptionPanel prescription={prescription} zones={zones}
                        warnings={Array.isArray(data.warnings) ? data.warnings.map(String) : []}
                        readinessStatus={isObject(data.readiness_gate) ? String(data.readiness_gate.status ?? '') : undefined}
                        onApprove={actions.prescriptions} onRefine={actions.lab} onReject={actions.hide} />}
                    </ProposalReview> : null;
                  })()}
                  {msg.harness.pending_approvals && msg.harness.pending_approvals.length > 0 && (
                    <div className="space-y-1" data-testid="ai-harness-approvals">
                      {msg.harness.pending_approvals.slice(0, 3).map((approval, i) => {
                        const approvalKey = approval.id || approval.tool || `approval-${i}`;
                        const state = approvalStates[approvalKey] || approval.status || 'pending';
                        const busy = state === 'sending';
                        const closed = state === 'approved' || state === 'denied';
                        return (
                          <div key={`${approvalKey}-${i}`} className="rounded-lg border border-orange-100 bg-orange-50 px-2 py-1" data-testid="ai-approval-card">
                            <div className="flex flex-wrap items-center justify-between gap-1 text-orange-700">
                              <span>بانتظار موافقة: {approval.tool}</span>
                              <span className="rounded-full bg-white px-1.5 py-0.5 text-[9px] text-orange-600">{approval.risk || 'medium'} · {state}</span>
                            </div>
                            <p>يتطلّب الاعتماد مراجعاً آخر مخوّلاً في لوحة الموافقات.</p>
                            {state === 'failed' && <p role="alert">تعذّر تسجيل قرارك. تحقّق من حالة الطلب في لوحة الموافقات.</p>}
                            <div className="mt-1 flex gap-1">
                              <button
                                type="button"
                                disabled
                                className="rounded-md bg-emerald-600 px-2 py-0.5 text-[10px] text-white disabled:opacity-50"
                                data-testid="ai-approval-approve"
                              >
                                موافقة
                              </button>
                              <button
                                type="button"
                                onClick={() => denyApproval(approval)}
                                disabled={busy || closed || !mayDeny}
                                className="rounded-md border border-orange-200 bg-white px-2 py-0.5 text-[10px] text-orange-700 disabled:opacity-50"
                                data-testid="ai-approval-deny"
                              >
                                رفض
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
        {/* Action bar */}
        {done && msg.id !== 'welcome' && (
          <div className="flex items-center gap-0.5 mt-1 px-1">
            <span className="text-[10px] text-sahool-muted">اختيار محلي مؤقت — لا يُرسل كتقييم</span>
            <button aria-label="إعجاب محلي" aria-pressed={liked} onClick={() => { setLiked(v => !v); setDis(false); }}
              className={`p-1.5 rounded-lg transition-colors ${liked ? 'text-emerald-600 bg-emerald-50' : 'text-slate-400 hover:bg-slate-100'}`}>
              <ThumbsUp className="w-3.5 h-3.5" />
            </button>
            <button aria-label="عدم إعجاب محلي" aria-pressed={disliked} onClick={() => { setDis(v => !v); setLiked(false); }}
              className={`p-1.5 rounded-lg transition-colors ${disliked ? 'text-red-500 bg-red-50' : 'text-slate-400 hover:bg-slate-100'}`}>
              <ThumbsDown className="w-3.5 h-3.5" />
            </button>
            <button type="button" aria-label="نسخ الإجابة" onClick={copy}
              className={`p-1.5 rounded-lg transition-colors ${copied ? 'text-emerald-600' : 'text-slate-400 hover:bg-slate-100'}`}>
              <Copy className="w-3.5 h-3.5" />
            </button>
            <span className="text-[10px] text-sahool-text mr-auto flex items-center gap-1">
              <Clock className="w-3 h-3" />
              {msg.timestamp.toLocaleTimeString('ar-SA', { hour:'2-digit', minute:'2-digit' })}
            </span>
          </div>
        )}
      </div>
    </div>
  );
}

// ── Main component ───────────────────────────────────────────────
export function ChatbotPage() {
  const identity = useAuthSessionQueryIdentity();
  const expectedAuthScope = identity ? JSON.stringify([identity[0], String(identity[1])]) : undefined;
  return <AdvisorConversation key={JSON.stringify(identity)} expectedAuthScope={expectedAuthScope} tenantId={identity?.[0] ?? undefined} />;
}

function AdvisorConversation({ expectedAuthScope, tenantId }: { expectedAuthScope?: string; tenantId?: string }) {
  const WELCOME: Msg = {
    // Static greeting: no runtime answered it, so it carries no runtime badge.
    id:'welcome', role:'assistant',
    content:`مرحباً! أنا **المستشار الزراعي** في SAHOOL.\n\nأشرح لك ما تُظهره بيانات حقلك وأعرض الأدلّة والمراجع التي أستند إليها:\n• مؤشرات الغطاء النباتي والصور\n• الطقس المسجّل\n• تحليل التربة والعمليات الموثّقة\n\nلا أصدر توصيات تنفيذيّة (ريّ، تسميد، مكافحة)؛ هذه تحتاج مراجعة مختص زراعيّ.\n\nعمّ تريد أن تسأل؟`,
    timestamp: new Date(),
  };

  const [messages, setMessages] = useState<Msg[]>([WELCOME]);
  const [input, setInput]       = useState('');
  const [loading, setLoading]   = useState(false);
  const [latestId, setLatestId] = useState<string | null>(null);
  const [failedTurn, setFailedTurn] = useState<ChatTurn | null>(null);
  const [aiContext, setAiContext] = useState<FieldAiContextPack | null>(null);
  const [aiContextLoading, setAiContextLoading] = useState(false);
  const [aiContextError, setAiContextError] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const inFlight = useRef<AbortController | null>(null);
  const turnSequence = useRef(0);
  useEffect(() => () => inFlight.current?.abort(), []);

  const { fieldId: activeFieldId } = useSelectedField();
  const [chosenDay, setChosenDay] = useState('');
  const [clarification, setClarification] = useState<ChatTurn['body'] | null>(null);
  const needsDate = clarification?.field_id === activeFieldId ? clarification?.question : undefined;
  const draft = needsDate ?? input;
  const sceneDays = useMemo(() => (
    tenantId && activeFieldId && aiContext?.field_id === activeFieldId && aiContext.tenant_id === tenantId
      ? advisorSceneDays(aiContext.imagery_timeline, new Date().toISOString().slice(0, 10))
      : []
  ), [activeFieldId, tenantId, aiContext]);
  const sceneDay = sceneDays.includes(chosenDay) ? chosenDay : '';

  // حزمة سياق الحقل للذكاء: سنتان من المشاهد/الطقس/الأحداث/المناطق عندما يتوفر حقل نشط.
  useEffect(() => {
    let alive = true;
    setChosenDay('');
    setClarification(null);
    setAiContext(null);
    if (!activeFieldId) {
      setAiContextError(null);
      setAiContextLoading(false);
      return () => { alive = false; };
    }
    setAiContextLoading(true);
    setAiContextError(null);
    kongApi.get(`/api/v1/fields/${activeFieldId}/ai-context-pack`, { params: { days: 730 } })
      .then((res) => {
        if (!alive) return;
        setAiContext(res.data as FieldAiContextPack);
      })
      .catch((err) => {
        if (!alive) return;
        setAiContext(null);
        setAiContextError(err?.response?.data?.detail || err?.message || 'تعذّر تحميل سياق الحقل للذكاء.');
      })
      .finally(() => {
        if (alive) setAiContextLoading(false);
      });
    return () => { alive = false; };
  }, [activeFieldId]);

  // الكتالوج يصف تهيئة المزوّد. لا يُرسل تفضيل محفوظ حتى يؤكّده الكتالوج الحاليّ.
  const [configuredCatalog, setConfiguredCatalog] = useState<{ models: AiModel[]; defaultModel?: string }>();
  const [preferredModel, setPreferredModel] = useState<string>(() => {
    try { return localStorage.getItem(MODEL_STORE_KEY) || ''; } catch { return ''; }
  });
  const aiModels = configuredCatalog?.models ?? [];
  const requestedModel = aiModels.find(model => model.id === preferredModel)?.id;
  const selectedModel = requestedModel ?? configuredCatalog?.defaultModel ?? '';
  useEffect(() => {
    let alive = true;
    kongApi.get('/api/v1/ai/models')
      .then(r => {
        if (!alive) return;
        const data = r.data as AiModelsCatalog | null;
        if (data?.available !== true || !Array.isArray(data.models)) return;
        const models = new Map<string, AiModel>();
        for (const model of data.models) {
          if (typeof model?.id === 'string' && model.id.length > 0 && model.id.length <= 128 &&
              model.id === model.id.trim() && typeof model.label === 'string' && model.label.trim()) {
            models.set(model.id, model);
          }
        }
        setConfiguredCatalog({
          models: [...models.values()],
          defaultModel: typeof data.default_model === 'string' && models.has(data.default_model)
            ? data.default_model : undefined,
        });
      })
      .catch(() => { /* الكتالوج غير متاح ⇒ نكمل بالنموذج الافتراضيّ خادميّاً */ });
    return () => { alive = false; };
  }, []);
  // Honest connection indicator. /api/ai-agronomist/healthz is liveness only (it does not
  // prove RAG/KG readiness), so a green dot means "the advisor answers", never "grounded".
  // Where the advisor is not deployed (e.g. production today) the dot turns grey with a
  // plain message instead of a permanent pulsing green.
  const [advisorReach, setAdvisorReach] = useState<'checking' | 'up' | 'down'>('checking');
  const [requestReplaySupported, setRequestReplaySupported] = useState(false);
  useEffect(() => {
    let current: AbortController | undefined;
    function probe() {
      current?.abort();
      const controller = new AbortController();
      current = controller;
      advisorHealth(controller.signal).then(({ data }) => {
        if (controller.signal.aborted) return;
        setAdvisorReach('up');
        setRequestReplaySupported(data?.request_replay_supported === true);
      }).catch(() => {
        if (controller.signal.aborted) return;
        setAdvisorReach('down');
        setRequestReplaySupported(false);
      });
    }
    probe();
    window.addEventListener('online', probe);
    return () => {
      window.removeEventListener('online', probe);
      current?.abort();
    };
  }, []);
  const onPickModel = (id: string) => {
    if (id && !aiModels.some(model => model.id === id)) return;
    setPreferredModel(id);
    try {
      if (id) localStorage.setItem(MODEL_STORE_KEY, id);
      else localStorage.removeItem(MODEL_STORE_KEY);
    } catch { /* تجاهل تعذّر التخزين */ }
  };

  useEffect(() => { endRef.current?.scrollIntoView({ behavior:'smooth' }); }, [messages]);

  const runTurn = useCallback(async (turn: ChatTurn, replay = false) => {
    if (inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    const { signal } = controller;
    const unsubscribe = useAuthStore.subscribe((state, previous) => {
      if (state.token !== previous.token || state.tenantId !== previous.tenantId ||
          state.user?.id !== previous.user?.id || state.user?.email !== previous.user?.email ||
          state.user?.role !== previous.user?.role || state.isAuthenticated !== previous.isAuthenticated ||
          state.isDemoMode !== previous.isDemoMode) controller.abort();
    });
    setLoading(true);
    setFailedTurn(null);
    const message = { id: `b_${turn.id}`, role: 'assistant' as const, requestFieldId: turn.body.field_id ?? null };
    function publish(next: Msg) {
      setMessages(current => current.some(item => item.id === message.id)
        ? current.map(item => item.id === message.id ? next : item)
        : [...current, next]);
      setLatestId(message.id);
    }
    function finish() {
      unsubscribe();
      if (inFlight.current === controller) {
        inFlight.current = null;
        setLoading(false);
        inputRef.current?.focus();
      }
    }
    try {
      if (replay) {
        const { data } = await advisorHealth(signal);
        if (signal.aborted) return;
        const supported = data?.request_replay_supported === true;
        setRequestReplaySupported(supported);
        if (!supported) {
          setFailedTurn(turn);
          publish({ ...message, source: 'fallback', timestamp: new Date(),
            content: 'إعادة الطلب غير متاحة على الخادم الحالي. يمكنك التحقق من توفرها مجددًا.' });
          return;
        }
      }
      const res = await kongApi.post('/api/ai-agronomist/chat', turn.body, {
        timeout: 120_000, signal,
        ...(turn.body.tool_calls ? { expectedAuthScope } : {}),
        ...(turn.replayKey ? { expectedAuthScope, headers: { 'Idempotency-Key': turn.replayKey } } : {}),
      });
      if (signal.aborted) return;

      const data = res.data as AiChatResponse;
      const reply = data.answer_ar || data.message || 'عذراً، لم أتمكن من الإجابة.';

      publish({
        ...message, source:'ai-runtime',
        content:reply, timestamp:new Date(),
        confidence: data.confidence,
        mode: data.mode,
        generationProvider: data.generation_provider,
        generationModel: data.generation_model,
        generationStatus: data.generation_status,
        evidenceIds: Array.isArray(data.evidence_ids) ? data.evidence_ids : [],
        evidenceSources: Array.isArray(data.evidence_sources) ? data.evidence_sources : [],
        scopeMismatch: (data.tenant_id != null && data.tenant_id !== tenantId)
          || (data.field_id != null && data.field_id !== turn.body.field_id)
          || (data.harness?.sees?.field_id != null && data.harness.sees.field_id !== turn.body.field_id),
        scopedFieldId: expectedAuthScope && turn.body.field_id && data.field_id === turn.body.field_id
          && data.tenant_id === tenantId && data.harness?.sees?.field_id === data.field_id
          && !turn.body.selected_imagery_date ? data.field_id : undefined,
        harness: data.harness || undefined,
        toolCalls: Array.isArray(data.tool_calls) ? data.tool_calls : undefined,
        citations: citationsFromAnnotations(data.annotations),
        unverifiedReferences: unverifiedReferenceCount(data.annotations),
        notices: advisoryNotices(data.advisory),
        ragUnavailable: ragUnavailableText(data.rag_available, data.rag_unavailable_reason),
        confidenceCalibrated: data.confidence_calibrated === true,
        confidenceNotMeasured: confidenceNotMeasuredText(data.confidence, data.confidence_unscored),
        auditNotPersisted: auditNotPersistedText(data.audit_event),
        approvalsWithheld: approvalsWithheldText(data.approvals_withheld),
        reclamationNote: reclamationNote(data, tenantId, turn.body.field_id),
        reviewExpiry: turn.body.selected_imagery_date ? undefined :
          reviewedIrrigationExpiry(data, tenantId, turn.body.field_id, Date.now()),
        fieldProducts: recordedFieldProducts(data, tenantId, turn.body.field_id, turn.body.selected_imagery_date),
        datedEvidenceUnavailable: !!turn.body.selected_imagery_date && (
          data.field_id !== turn.body.field_id || data.tenant_id !== tenantId ||
          data.selected_imagery_date !== turn.body.selected_imagery_date ||
          data.selected_imagery_scene_verified !== true || data.selected_imagery_measurements_available !== true
        ),
        readinessWarnings: Array.isArray(data.ai_context_pack_readiness?.warnings)
          ? data.ai_context_pack_readiness?.warnings
          : [],
      });
    } catch (err) {
      if (signal.aborted) return;
      const failure = describeAdvisorFailure(err);
      if (failure.status === 422 && failure.reasonCode === 'imagery_date_required') {
        setClarification(turn.body);
      }
      if (turn.replayKey && ['network', 'timeout', 'unavailable', 'unconfirmed'].includes(failure.kind)) {
        setFailedTurn(turn);
      }
      publish({ ...message, source: 'fallback', content: failure.messageAr, timestamp: new Date() });
    } finally {
      finish();
    }
  }, [expectedAuthScope, tenantId]);

  function send(text: string, call?: ProposalRead) {
    if (call && (!expectedAuthScope || !activeFieldId || call.params.field_id !== activeFieldId)) return false;
    if (!text.trim() || inFlight.current || (!call && needsDate === text && !sceneDay)) return false;
    const id = ++turnSequence.current;
    const replayKey = requestReplaySupported && expectedAuthScope
      ? Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
      : undefined;
    const turn: ChatTurn = {
      id, replayKey,
      body: {
        question: text, field_id: activeFieldId || undefined, language: 'ar', final_k: 5,
        ...(call ? { tool_calls: [call] } : sceneDay ? { selected_imagery_date: sceneDay } : {}),
        ...(requestedModel ? { model: requestedModel } : {}),
      },
    };
    setMessages(current => [...current, { id: `u_${id}`, role: 'user', content: text, sceneDay: call ? undefined : sceneDay, timestamp: new Date() }]);
    if (!call) {
      setInput('');
      setChosenDay('');
      setClarification(null);
    }
    void runTurn(turn);
    return true;
  }

  const clear = () => {
    if (inFlight.current) return;
    setChosenDay('');
    setClarification(null);
    setMessages([WELCOME]);
    setLatestId(null);
    setFailedTurn(null);
  };

  return (
    // data-theme="light": the card is a fixed light surface, so theme-aware text tokens must resolve to the light palette here.
    <div data-theme="light" className="advisor-card h-[calc(100vh-140px)] flex flex-col bg-white rounded-xl shadow-xs border border-slate-200 font-tajawal overflow-hidden" dir="rtl">

      {/* Header */}
      <div className="flex items-center justify-between px-5 py-3.5 border-b border-slate-100 bg-linear-to-l/srgb from-emerald-50 to-white">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-emerald-600 flex items-center justify-center shadow-md">
            <Bot className="w-5 h-5 text-white" />
          </div>
          <div>
            <h2 className="text-sm font-bold text-slate-800 flex items-center gap-1.5">
              المستشار الزراعي الذكي
              <Sparkles className="w-3.5 h-3.5 text-violet-400" />
            </h2>
            <div className="flex items-center gap-1.5">
              <span
                data-testid="advisor-reach-dot"
                className={`w-1.5 h-1.5 rounded-full ${
                  advisorReach === 'up'
                    ? 'bg-emerald-400 animate-pulse'
                    : advisorReach === 'down'
                      ? 'bg-slate-300'
                      : 'bg-slate-200'
                }`}
              />
              <span className="text-[11px] text-slate-400">
                {advisorReach === 'down'
                  ? 'المستشار غير متاح في هذه البيئة'
                  : advisorReach === 'checking'
                    ? 'جارٍ التحقّق من اتّصال المستشار…'
                    : 'المستشار متّصل — جاهزيّة الأدلّة تُعرَض مع كلّ إجابة'}
              </span>
            </div>
          </div>
        </div>
        <div className="flex items-center gap-1">
          {import.meta.env.VITE_REALTIME_CALL_ENABLED === 'true' && (
            <button type="button" onClick={() => window.location.assign('/realtime-call/')} className="text-sm px-3 py-2 text-emerald-700">مكالمة صوتية</button>
          )}
          {/* منتقي نموذج الذكاء — يظهر فقط حين يوفّر الكتالوج خيارين فأكثر */}
          {aiModels.length > 1 && (
            <div className="relative flex items-center" title="نموذج الذكاء لتحليل الحقول">
              <Cpu className="w-3.5 h-3.5 text-violet-400 absolute right-2 pointer-events-none" />
              <select
                aria-label="نموذج الذكاء"
                value={selectedModel}
                onChange={e => onPickModel(e.target.value)}
                className="appearance-none text-[11px] text-slate-600 bg-slate-50 border border-slate-200 rounded-lg pr-7 pl-6 py-1.5 max-w-[150px] focus:ring-2 focus:ring-violet-300 focus:border-transparent cursor-pointer"
                dir="rtl"
              >
                {!configuredCatalog?.defaultModel && <option value="">افتراضي الخادم</option>}
                {aiModels.map(m => (
                  <option key={m.id} value={m.id}>{m.label}</option>
                ))}
              </select>
              <ChevronDown className="w-3 h-3 text-slate-400 absolute left-2 pointer-events-none" />
            </div>
          )}
          <button type="button" aria-label="تحديث حالة المزرعة" onClick={() => send('ما حالة مزرعتي الآن؟')}
            className="p-2 rounded-lg hover:bg-slate-100 text-slate-400 hover:text-emerald-600 transition-colors" title="تحديث">
            <RefreshCw className="w-4 h-4" />
          </button>
          <button type="button" aria-label="مسح المحادثة" onClick={clear} disabled={loading}
            className="p-2 rounded-lg hover:bg-red-50 text-slate-400 hover:text-red-500 transition-colors" title="مسح">
            <Trash2 className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Field AI context pack status */}
      <div className="px-5 py-2 border-b border-slate-100 bg-slate-50/80">
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-sahool-muted">
          <span className="font-semibold text-slate-700">سياق الحقل للذكاء{activeFieldId ? ` ${activeFieldId}` : ''}:</span>
          {!activeFieldId ? (
            <span>لا يوجد حقل نشط — السؤال عامّ بلا سياق حقل.</span>
          ) : aiContextLoading ? (
            <span className="text-amber-600">جارٍ تجهيز ذاكرة سنتين…</span>
          ) : aiContext && aiContext.field_id === activeFieldId ? (
            <>
              <span className="px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-100">
                {typeof aiContext.imagery_timeline?.unique_scene_dates === 'number'
                  ? `تواريخ الالتقاط الفريدة: ${aiContext.imagery_timeline.unique_scene_dates}`
                  : `سجلات المؤشرات: ${aiContext.imagery_timeline?.total_dates ?? 'غير متاحة'}`}
              </span>
              <span className="px-2 py-0.5 rounded-full bg-sky-50 text-sky-700 border border-sky-100">
                طقس سنتين: {aiContext.weather_history?.available ? 'متاح' : 'غير متاح'}
              </span>
              <span className="px-2 py-0.5 rounded-full bg-violet-50 text-violet-700 border border-violet-100">
                Timeline: {aiContext.operations_timeline?.total ?? 0}
              </span>
              <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700 border border-slate-200">
                مناطق/محاور: {aiContext.drawing_context?.total ?? 0}
              </span>
              {sceneDays.length > 0 && (
                <label className="flex items-center gap-2">
                  تاريخ الصورة
                  <select aria-label="تاريخ الصورة" disabled={loading} value={sceneDay} onChange={e => setChosenDay(e.target.value)}>
                    <option value="">دون تحديد تاريخ</option>
                    {sceneDays.map(day => <option key={day} value={day}>{day}</option>)}
                  </select>
                </label>
              )}
              {aiContext.readiness?.imagery_history_absent && (
                <span className="text-amber-600">لا مشاهد أقمار{typeof aiContext.readiness?.imagery_observed_window_days === 'number' ? ` خلال ${aiContext.readiness.imagery_observed_window_days} يوماً` : ''}؛ شغّل backfill.</span>
              )}
            </>
          ) : (
            <span className="text-rose-600">{aiContextError || 'سياق الحقل غير متاح حالياً.'}</span>
          )}
        </div>
      </div>

      {/* Messages */}
      <div className="flex-1 overflow-y-auto p-4 space-y-4" role="log" aria-live="polite" aria-relevant="additions" aria-label="محادثة المستشار">
        {messages.map((msg) => (
          msg.role === 'user' ? (
            <div key={msg.id} className="flex gap-3 justify-start flex-row-reverse">
              <div className="w-8 h-8 rounded-lg bg-blue-50 flex items-center justify-center shrink-0 mt-0.5">
                <User className="w-4 h-4 text-blue-500" />
              </div>
              <div className="max-w-[75%] bg-emerald-600 text-white rounded-2xl rounded-tl-sm px-4 py-2.5 text-sm leading-relaxed">
                {msg.sceneDay && <p className="text-xs">تاريخ الصورة · {msg.sceneDay}</p>}
                {msg.content}
              </div>
            </div>
          ) : (
            <BotMessage key={msg.id} msg={msg} isLatest={msg.id === latestId}
              activeField={activeFieldId} follow={loading ? undefined : send} />
          )
        ))}

        {failedTurn && !loading && (!failedTurn.body.tool_calls || failedTurn.body.field_id === activeFieldId) && (
          <button type="button" onClick={() => void runTurn(failedTurn, true)}
            className="px-3 py-1.5 rounded-lg border border-emerald-200 text-sm text-emerald-700 hover:bg-emerald-50">
            أعد محاولة السؤال
          </button>
        )}
        {loading && (
          <div className="flex gap-3" role="status" aria-live="polite">
            <div className="w-8 h-8 rounded-lg bg-emerald-100 flex items-center justify-center shrink-0">
              <Bot className="w-4 h-4 text-emerald-600" />
            </div>
            <div className="bg-slate-50 border border-slate-100 rounded-2xl rounded-tr-sm px-4 py-3 flex items-center gap-2">
              <Loader2 className="w-4 h-4 text-emerald-500 animate-spin" />
              <span className="text-sm text-sahool-muted">يفكّر المستشار...</span>
              <span className="flex gap-1">
                {[0,1,2].map(i => (
                  <span key={i} className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-bounce"
                    style={{ animationDelay:`${i*0.15}s` }} />
                ))}
              </span>
            </div>
          </div>
        )}
        <div ref={endRef} />
      </div>

      {/* Suggestions (visible when few messages) */}
      {messages.length <= 2 && (
        <div className="px-4 pb-2">
          <p className="text-[11px] text-sahool-muted mb-2 flex items-center gap-1">
            <Sparkles className="w-3 h-3" /> اقتراحات ذكية:
          </p>
          <div className="flex flex-wrap gap-2">
            {SUGGESTIONS.map((s, i) => {
              const Icon = s.icon;
              return (
                <button key={i} onClick={() => send(s.text)}
                  className="flex items-center gap-1.5 px-3 py-1.5 bg-emerald-50 text-emerald-700 rounded-xl text-xs hover:bg-emerald-100 border border-emerald-100 transition-colors">
                  <Icon className="w-3 h-3" /> {s.text}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Input */}
      <div className="border-t border-slate-100 p-3 bg-white">
        <form onSubmit={e => { e.preventDefault(); send(draft); }}
          className="flex items-center gap-2">
          <div className="flex-1 relative">
            <input ref={inputRef} type="text" value={draft}
              onChange={e => { setClarification(null); setInput(e.target.value); }}
              aria-label="سؤال للمستشار الزراعي"
              placeholder="اسأل عن NDVI، الري، الآفات، التسميد، WOFOST..."
              className="w-full px-4 py-3 bg-slate-50 border border-slate-200 rounded-xl text-sm focus:ring-2 focus:ring-emerald-500 focus:border-transparent transition-all pr-4"
              disabled={loading} />
          </div>
          <button type="submit" aria-label="إرسال السؤال" disabled={loading || !draft.trim() || (!!needsDate && !sceneDay)}
            className="w-11 h-11 flex items-center justify-center bg-emerald-600 text-white rounded-xl hover:bg-emerald-700 disabled:opacity-40 transition-colors shadow-md shrink-0">
            {loading ? <Loader2 className="w-5 h-5 animate-spin" /> : <Send className="w-5 h-5" />}
          </button>
        </form>
        <p className="text-[10px] text-sahool-text text-center mt-1.5">
          SAHOOL AI Runtime · مصادر كلّ إجابة وأدلّتها الناقصة تُعرض أسفلها
        </p>
      </div>
    </div>
  );
}
