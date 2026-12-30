import 'package:dio/dio.dart';
import 'package:sahool_app/core/network/api_exception.dart';

/// سبب 409 تعارض المفتاح كما يميّزه الخادم (D4). null ⇒ 409 من نوع آخر.
abstract final class IdempotencyConflict {
  /// المفتاح محجوز لحمولة أخرى ⇒ تحتاج تدخّلاً، لا إعادة عمياء.
  static const payloadMismatch = 'payload_mismatch';

  /// الأمر الأصليّ ما زال قيد المعالجة ⇒ يُعاد لاحقاً بنفس المفتاح.
  static const inProgress = 'in_progress';

  /// الخادم لم يعد يحفظ نتيجة المفتاح ⇒ ربّما نُفِّذ؛ يحتاج تدخّلاً لا إعادة عمياء.
  static const retentionExpired = 'retention_expired';
}

Object? _responseBody(ApiException e) {
  final c = e.cause;
  return c is DioException ? c.response?.data : null;
}

bool _flag(Object? m, String key) => m is Map && m[key] == true;

/// 409 يحمل علامة إعادة idempotent (`idempotent_replay`/`idempotent` = true) في
/// الجسم أو في `detail`.
bool isIdempotentReplay(ApiException e) {
  if (e.statusCode != 409) return false;
  final body = _responseBody(e);
  for (final m in [body, e.detail]) {
    if (_flag(m, 'idempotent_replay') || _flag(m, 'idempotent')) return true;
  }
  return false;
}

/// سبب 409 تعارض المفتاح: رمز `reason`/`code` الثابت من الخادم أوّلاً (في الجسم
/// أو في `detail`؛ عقد D4: `detail.reason` من api/idempotency.py:_conflict)، ثمّ
/// — لخادمٍ لم يُرقَّ بعد ويرسل نصّاً فقط — نصّ الرسالتين المعروفتين.
/// null ⇒ 409 آخر.
String? idempotencyConflictReason(ApiException e) {
  if (e.statusCode != 409) return null;
  const known = {
    IdempotencyConflict.payloadMismatch,
    IdempotencyConflict.inProgress,
    IdempotencyConflict.retentionExpired,
  };
  for (final m in [_responseBody(e), e.detail]) {
    if (m is! Map) continue;
    for (final k in const ['reason', 'code']) {
      final v = m[k];
      if (v is String && known.contains(v)) return v;
    }
    final inner = m['detail'];
    if (inner is Map) {
      for (final k in const ['reason', 'code']) {
        final v = inner[k];
        if (v is String && known.contains(v)) return v;
      }
    }
  }
  final text = e.detail is String ? e.detail as String : '';
  if (text.contains('قيد المعالجة')) return IdempotencyConflict.inProgress;
  if (text.contains('بحمولةٍ مختلفة') || text.contains('بحمولة مختلفة')) {
    return IdempotencyConflict.payloadMismatch;
  }
  return null;
}

/// 409 «الأمر قيد المعالجة — أعد المحاولة لاحقاً» (api/idempotency.py:_idempotent):
/// الطلب الأصليّ لم يكتمل بعد؛ ليس رفضاً. العقد الحاليّ (D4) سببٌ ثابت في
/// `detail.reason == 'in_progress'`؛ والنصّ القديم مقبولٌ لخادمٍ لم يُرقَّ بعد.
bool isCommandInProgress(ApiException e) =>
    idempotencyConflictReason(e) == IdempotencyConflict.inProgress;
