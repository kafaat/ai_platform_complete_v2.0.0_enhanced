// SAHOOL — lib/core/offline/cached_loader.dart
// قراءة «الشبكة أوّلاً ثمّ آخر ما حُفِظ»: نجاح الجلب ⇒ يُحفَظ في الكاش المشفَّر
// مع وقته ويُعرض حاليّاً؛ تعذّر الشبكة/الخادم ⇒ تُعرض آخر نسخة محفوظة مع عمرها
// وسبب التعذّر. أمّا 401/403/404/422 فتصعد كما هي: نسخة قديمة لا تُجيب عن
// «لا صلاحيّة» أو «غير موجود» (نفس قاعدة DashboardCubit._staleWorthy).
import 'package:flutter/foundation.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/services/auth_service.dart';

import 'offline_read_cache.dart';

/// نتيجة قراءة: البيانات + وقت جلبها + هل هي من الكاش ولماذا.
@immutable
class CachedResult<T> {
  const CachedResult({
    required this.data,
    required this.fetchedAt,
    this.fromCache = false,
    this.refreshError,
  });

  final T data;

  /// وقت جلب البيانات من الخادم (لا وقت قراءتها من الكاش).
  final DateTime fetchedAt;
  final bool fromCache;

  /// سبب تعذّر التحديث حين [fromCache].
  final ApiException? refreshError;

  Duration age(DateTime now) => now.difference(fetchedAt);
}

/// أخطاء يُعرض معها آخر ما عُرِف.
bool isStaleWorthy(ApiException e) =>
    e.isConnectivity ||
    e.kind == ApiErrorKind.unavailable ||
    e.kind == ApiErrorKind.server ||
    e.kind == ApiErrorKind.rateLimited;

class CachedLoader {
  CachedLoader({
    OfflineReadCache? cache,
    CacheScope? Function()? scope,
    int Function()? sessionGeneration,
    DateTime Function()? clock,
  }) : _cache = cache ?? OfflineReadCache.instance,
       _scope = scope ?? CacheScope.current,
       _sessionGeneration =
           sessionGeneration ?? (() => AuthService.instance.sessionGeneration),
       _clock = clock ?? DateTime.now;

  final OfflineReadCache _cache;
  final CacheScope? Function() _scope;
  final int Function() _sessionGeneration;
  final DateTime Function() _clock;

  /// [fetch] يعيد JSON الخادم الخام (هو ما يُحفَظ)، و[parse] يحوّله ويرمي
  /// FormatException على شكل خاطئ — فلا يُحفَظ ردّ لا يُقرأ.
  Future<CachedResult<T>> load<T>({
    required String key,
    required Future<Object?> Function() fetch,
    required T Function(Object? json) parse,
  }) async {
    final scope = _scope();
    final generation = _sessionGeneration();
    final lease = _cache.captureLease(
      isCurrent: () => _sessionGeneration() == generation && _scope() == scope,
    );
    try {
      final raw = await fetch();
      lease.ensureCurrent();
      final data = parse(raw);
      lease.ensureCurrent();
      final at = _clock();
      if (scope != null) await _cache.write(scope, key, raw, at, lease: lease);
      lease.ensureCurrent();
      return CachedResult(data: data, fetchedAt: at);
    } catch (e) {
      // An old network failure must not fall back to an old owner's cache.
      lease.ensureCurrent();
      final error = ApiException.from(e);
      if (scope == null || !isStaleWorthy(error)) throw error;
      final cached = await _cache.read(scope, key, lease: lease);
      lease.ensureCurrent();
      if (cached == null) throw error;
      T data;
      try {
        data = parse(cached.data);
      } catch (_) {
        lease.ensureCurrent();
        throw error; // نسخة محفوظة لا تُقرأ ⇒ الخطأ الأصليّ، لا بيانات مختلَقة.
      }
      lease.ensureCurrent();
      return CachedResult(
        data: data,
        fetchedAt: cached.fetchedAt,
        fromCache: true,
        refreshError: error,
      );
    }
  }
}
