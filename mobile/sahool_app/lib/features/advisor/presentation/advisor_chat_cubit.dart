// SAHOOL — features/advisor/presentation/advisor_chat_cubit.dart
// حالة محادثة المستشار: السجلّ المشفّر لكلّ مستخدم، الإرسال (واحد في كلّ مرّة)،
// الخطأ الصادق مع «أعد المحاولة» دون تكرار سؤال المستخدم، وسياق الحقل.
import 'dart:async';

import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/core/utils/imagery_day.dart';
import 'package:sahool_app/features/advisor/data/advisor_api.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:sahool_app/features/advisor/data/chat_history_store.dart';
import 'package:sahool_app/features/advisor/data/irrigation_review.dart';

/// حدّ الخادم لطول السؤال (AdvisorQuery.question max_length=4000).
const int kMaxQuestionLength = 4000;
const kChooseImageDay = 'حدّد تاريخ الصورة المقصودة ثم أعد السؤال.';

/// سؤال فشل إرساله — يُعاد كما هو (نفس الحقل) دون إضافة رسالة مستخدم ثانية.
class FailedAsk {
  const FailedAsk({
    required this.question,
    required this.error,
    this.fieldId,
    this.selectedImageryDate,
    this.idempotencyKey,
  });
  final String question;
  final String? fieldId;
  final String? selectedImageryDate;
  final IdempotencyKey? idempotencyKey;
  final ApiException error;
}

class AdvisorChatState {
  const AdvisorChatState({
    this.loadingHistory = true,
    this.persistent = false,
    this.messages = const [],
    this.sending = false,
    this.failure,
    this.fieldId,
    this.selectedImageryDate,
    this.fieldName,
    this.inputError,
    this.clarifyImage,
    this.reviewUntil,
  });

  final bool loadingHistory;

  /// false ⇒ السجلّ في الذاكرة فقط (لا هويّة/لا مفتاح آمن) — يُعلَن للمستخدم.
  final bool persistent;
  final List<ChatEntry> messages;
  final bool sending;
  final FailedAsk? failure;
  final String? fieldId;
  final String? selectedImageryDate;
  final String? fieldName;
  final String? inputError;
  // A rejected, editable draft has no replay key or remembered image date.
  final String? clarifyImage;
  final DateTime? reviewUntil;

  AdvisorChatState copyWith({
    bool? loadingHistory,
    bool? persistent,
    List<ChatEntry>? messages,
    bool? sending,
    FailedAsk? Function()? failure,
    String? Function()? fieldId,
    String? Function()? selectedImageryDate,
    String? Function()? fieldName,
    String? Function()? inputError,
    String? Function()? clarifyImage,
    DateTime? Function()? reviewUntil,
  }) => AdvisorChatState(
    loadingHistory: loadingHistory ?? this.loadingHistory,
    persistent: persistent ?? this.persistent,
    messages: messages ?? this.messages,
    sending: sending ?? this.sending,
    failure: failure != null ? failure() : this.failure,
    fieldId: fieldId != null ? fieldId() : this.fieldId,
    selectedImageryDate: selectedImageryDate != null
        ? selectedImageryDate()
        : this.selectedImageryDate,
    fieldName: fieldName != null ? fieldName() : this.fieldName,
    inputError: inputError != null ? inputError() : this.inputError,
    clarifyImage: clarifyImage != null ? clarifyImage() : this.clarifyImage,
    reviewUntil: reviewUntil != null ? reviewUntil() : this.reviewUntil,
  );
}

class AdvisorChatCubit extends Cubit<AdvisorChatState> {
  AdvisorChatCubit({
    required AdvisorApi api,
    required Future<AdvisorChatHistory> history,
    this.tenantId,
    String? fieldId,
    String? fieldName,
    String? selectedImageryDate,
    DateTime Function()? clock,
  }) : _api = api,
       _historyFuture = history,
       _clock = clock ?? DateTime.now,
       _sessionGeneration = api.sessionGeneration,
       super(
         AdvisorChatState(
           fieldId: fieldId,
           fieldName: fieldName,
           selectedImageryDate: _imageDay(
             fieldId,
             selectedImageryDate,
             (clock ?? DateTime.now)(),
           ),
         ),
       );

  static String? _imageDay(String? fieldId, String? day, DateTime now) {
    if (fieldId == null ||
        fieldId.trim().isEmpty ||
        day == null ||
        day.length != 10) {
      return null;
    }
    final today = now.toUtc().toIso8601String().split('T').first;
    return day.compareTo(today) <= 0 ? acquisitionDay(day) : null;
  }

  final AdvisorApi _api;
  final String? tenantId;
  final Future<AdvisorChatHistory> _historyFuture;
  final DateTime Function() _clock;
  final int _sessionGeneration;
  AdvisorChatHistory? _history;
  int _context = 0;
  int _dayRead = 0;
  Timer? _reviewTimer;

  @override
  Future<void> close() {
    _reviewTimer?.cancel();
    return super.close();
  }

  void checkCurrentScope() {
    if (isClosed) return;
    if (!_sessionIsCurrent) {
      _reviewTimer?.cancel();
      emit(const AdvisorChatState(loadingHistory: false));
    } else if (state.reviewUntil?.isAfter(_clock()) == false) {
      emit(state.copyWith(reviewUntil: () => null));
    }
  }

  /// قفل متزامن: يُضبَط قبل أوّل await فلا تمرّ ضغطتان متتاليتان.
  bool _busy = false;

  bool get _sessionIsCurrent =>
      !isClosed && _api.sessionGeneration == _sessionGeneration;

  Future<AdvisorChatHistory> _ready() async => _history ??= await _historyFuture
      .catchError((Object _) => MemoryChatHistory() as AdvisorChatHistory);

  Future<void> init() async {
    final h = await _ready();
    List<ChatEntry> items;
    try {
      items = await h.load();
    } catch (_) {
      items = const [];
    }
    if (!_sessionIsCurrent) return;
    emit(
      state.copyWith(
        loadingHistory: false,
        persistent: h.persistent,
        messages: List.unmodifiable(items),
      ),
    );
  }

  void setField(String? id, String? name) {
    if (!_sessionIsCurrent) return;
    _context++;
    _reviewTimer?.cancel();
    emit(
      state.copyWith(
        reviewUntil: () => null,
        fieldId: () => (id == null || id.isEmpty) ? null : id,
        fieldName: () => name,
        selectedImageryDate: () => null,
        inputError: () => null,
        clarifyImage: () => null,
        failure: state.failure?.selectedImageryDate == null ? null : () => null,
      ),
    );
  }

  /// Fetch only on demand. A slow or unavailable picker must not block chat.
  Future<void> chooseImageDay(
    Future<String?> Function(List<String>) pick,
  ) async {
    final field = state.fieldId;
    final tenant = tenantId;
    if (!_sessionIsCurrent || state.sending || _busy || field == null) return;
    final scope = _context;
    final read = ++_dayRead;
    bool current() =>
        _sessionIsCurrent && scope == _context && read == _dayRead && !_busy;
    List<String> days;
    try {
      days = tenant == null || tenant.isEmpty
          ? const []
          : await _api.imageryDays(
              fieldId: field,
              tenantId: tenant,
              expectedSessionGeneration: _sessionGeneration,
              now: _clock(),
            );
    } catch (_) {
      if (current()) {
        emit(
          state.copyWith(
            inputError: () => 'تعذّر تحميل تواريخ الصور لهذا الحقل.',
          ),
        );
      }
      return;
    }
    if (!current()) return;
    if (days.isEmpty) {
      emit(
        state.copyWith(
          inputError: () => 'لا توجد تواريخ صور مؤكّدة لهذا الحقل.',
        ),
      );
      return;
    }
    final selected = await pick(List.unmodifiable(days));
    if (!current() || selected == null || !days.contains(selected)) return;
    _context++;
    _reviewTimer?.cancel();
    emit(
      state.copyWith(
        selectedImageryDate: () => selected,
        inputError: () => null,
        failure: () => null,
        reviewUntil: () => null,
      ),
    );
  }

  void clearImageDay() {
    if (!_sessionIsCurrent || state.sending) return;
    _context++;
    emit(
      state.copyWith(
        selectedImageryDate: () => null,
        inputError: () => state.clarifyImage == null ? null : kChooseImageDay,
      ),
    );
  }

  /// يُرجع true إن قُبل السؤال (فيُفرَّغ حقل الإدخال).
  Future<bool> send(String text) async {
    if (!_sessionIsCurrent || _busy || state.sending) return false;
    final question = text.trim();
    if (question.isEmpty) return false;
    if (state.clarifyImage == question && state.selectedImageryDate == null) {
      emit(state.copyWith(inputError: () => kChooseImageDay));
      return false;
    }
    if (question.length > kMaxQuestionLength) {
      emit(
        state.copyWith(
          inputError: () =>
              'السؤال أطول من الحدّ المسموح ($kMaxQuestionLength حرف) — اختصره.',
        ),
      );
      return false;
    }
    _dayRead++;
    _busy = true;
    try {
      await _sendAccepted(question, state.fieldId, state.selectedImageryDate);
    } finally {
      _busy = false;
    }
    return true;
  }

  Future<void> _sendAccepted(
    String question,
    String? fieldId,
    String? imageDay,
  ) async {
    final context = _context;
    final previous = state.messages.lastOrNull;
    if (question == state.clarifyImage &&
        previous?.role == ChatRole.user &&
        previous?.text == question &&
        previous?.fieldId == fieldId) {
      // Same visible draft, corrected input. Issue a fresh request, never a replay.
      await _ask(question, fieldId, imageDay, context: context);
      return;
    }
    final h = await _ready();
    if (!_sessionIsCurrent || (imageDay != null && context != _context)) return;
    final entry = ChatEntry(
      role: ChatRole.user,
      text: question,
      at: _clock(),
      fieldId: fieldId,
    );
    await _persist(h, entry);
    if (!_sessionIsCurrent || (imageDay != null && context != _context)) return;
    emit(
      state.copyWith(
        messages: List.unmodifiable([...state.messages, entry]),
        inputError: () => null,
      ),
    );
    await _ask(question, fieldId, imageDay, context: context);
  }

  /// يعيد إرسال آخر سؤال فشل (نفس الحقل) دون إضافة رسالة مستخدم جديدة.
  Future<void> retry() async {
    final f = state.failure;
    if (f == null || !_sessionIsCurrent || _busy || state.sending) return;
    _dayRead++;
    _busy = true;
    try {
      await _ask(
        f.question,
        f.fieldId,
        f.selectedImageryDate,
        context: _context,
        previousFailure: f,
      );
    } finally {
      _busy = false;
    }
  }

  Future<void> _ask(
    String question,
    String? fieldId,
    String? imageDay, {
    required int context,
    FailedAsk? previousFailure,
  }) async {
    _reviewTimer?.cancel();
    emit(
      state.copyWith(
        sending: true,
        failure: () => null,
        reviewUntil: () => null,
        // A selection applies to this turn only. Only a retry of this exact
        // request may reuse its date without another explicit selection.
        selectedImageryDate: () => null,
        clarifyImage: () => null,
        inputError: () => null,
      ),
    );
    bool currentTurn() {
      if (!_sessionIsCurrent) return false;
      if (imageDay == null || context == _context) return true;
      emit(state.copyWith(sending: false));
      return false;
    }

    var key = previousFailure?.idempotencyKey;
    try {
      if (previousFailure == null || key != null) {
        final supportsReplay = await _api.supportsRequestReplay();
        if (!currentTurn()) return;
        if (previousFailure == null) {
          key = supportsReplay ? IdempotencyKey.generate() : null;
        } else if (!supportsReplay) {
          throw const ApiException(
            kind: ApiErrorKind.unavailable,
            messageAr:
                'تعذّر التحقّق من إمكانية استعادة ردّ السؤال السابق. '
                'تحقّق من الاتصال ثم أعد المحاولة.',
          );
        }
      }
      final json = await _api.askAgent(
        question,
        fieldId: fieldId,
        selectedImageryDate: imageDay,
        idempotencyKey: key,
        expectedSessionGeneration: _sessionGeneration,
      );
      if (!currentTurn()) return;
      if (json['selected_imagery_date'] != imageDay ||
          (imageDay != null &&
              (json['field_id'] != fieldId ||
                  (tenantId != null && json['tenant_id'] != tenantId)))) {
        throw const FormatException(
          'لم يؤكّد المستشار الحقل وتاريخ الصورة المطلوبين.',
        );
      }
      final reply = AdvisorReply.fromJson(
        json,
        currentTenantId: tenantId,
        currentFieldId: context == _context && fieldId == state.fieldId
            ? fieldId
            : null,
      );
      final entry = ChatEntry(
        role: ChatRole.assistant,
        text: reply.answerAr,
        at: _clock(),
        reply: reply,
        fieldId: fieldId,
      );
      final h = await _ready();
      if (!currentTurn()) return;
      await _persist(h, entry);
      if (!currentTurn()) return;
      // Only this live answer can display the notice, never a restored turn.
      final now = _clock();
      final expiry =
          context == _context &&
              fieldId == state.fieldId &&
              imageDay == null &&
              !reply.blockedByPolicy
          ? reviewedIrrigationExpiry(
              json,
              tenantId: tenantId,
              fieldId: fieldId,
              now: now,
            )
          : null;
      if (expiry != null) {
        _reviewTimer = Timer(expiry.difference(now), () {
          if (!isClosed) emit(state.copyWith(reviewUntil: () => null));
        });
      }
      emit(
        state.copyWith(
          sending: false,
          reviewUntil: () => expiry,
          messages: List.unmodifiable([...state.messages, entry]),
        ),
      );
    } catch (e) {
      if (!currentTurn()) return;
      final error = ApiException.from(e);
      final detail = error.detail;
      if (error.statusCode == 422 &&
          detail is Map &&
          detail['code'] == 'imagery_date_required') {
        final active = context == _context && state.fieldId == fieldId;
        emit(
          state.copyWith(
            sending: false,
            failure: () => null,
            selectedImageryDate: () => null,
            clarifyImage: () => active ? question : null,
            inputError: () => active ? kChooseImageDay : null,
          ),
        );
        return;
      }
      emit(
        state.copyWith(
          sending: false,
          failure: () => FailedAsk(
            question: question,
            fieldId: fieldId,
            selectedImageryDate: imageDay,
            idempotencyKey: key,
            error: error,
          ),
        ),
      );
    }
  }

  Future<void> clearHistory() async {
    final h = await _ready();
    try {
      await h.clear();
    } catch (_) {
      // المسح المحلّيّ أفضل-جهد؛ القائمة المعروضة تُفرَّغ على أيّ حال.
    }
    if (isClosed) return;
    _context++;
    _reviewTimer?.cancel();
    emit(
      state.copyWith(
        messages: const [],
        selectedImageryDate: () => null,
        inputError: () => null,
        clarifyImage: () => null,
        failure: () => null,
        reviewUntil: () => null,
      ),
    );
  }

  Future<void> _persist(AdvisorChatHistory h, ChatEntry entry) async {
    try {
      await h.append(entry);
    } catch (_) {
      // فشل الحفظ لا يُسقط المحادثة الجارية.
    }
  }
}

/// نصّ الخطأ الصادق لفشل المحادثة. رسائل 401/403/404/503 عقدٌ لا تُستبدَل.
String advisorChatErrorText(ApiException e) {
  final detail = e.detail;
  if (e.statusCode == 409 &&
      detail == 'advisor_request_in_progress_or_unconfirmed') {
    return 'السؤال السابق قيد المعالجة أو تعذّر تأكيد نتيجته. '
        'أعد المحاولة للتحقّق من الطلب نفسه.';
  }
  if (e.statusCode == 502 && detail is Map) {
    final dep = detail['dependency']?.toString();
    if (dep == 'canonical-field-state') {
      return 'تعذّر جلب سياق الحقل من المنصّة؛ الخادم يرفض الإجابة الخاصّة بحقل '
          'حين يغيب سياقه. أزِل ربط الحقل أو أعد المحاولة لاحقاً.';
    }
    if (dep != null) {
      return 'تعذّر الوصول إلى مصدر الأدلّة ($dep) — لم تُولَّد إجابة.';
    }
  }
  if (e.kind == ApiErrorKind.validation) {
    return 'رفض الخادم السؤال (422): ${e.messageAr}';
  }
  if (e.kind == ApiErrorKind.timeout) {
    return '${e.messageAr} (مهلة المستشار ${kAdvisorTimeout.inSeconds} ثانية)';
  }
  return e.messageAr;
}
