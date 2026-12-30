// SAHOOL — lib/services/api_service.dart
//
// واجهة الجلسة والعقود المُثبَّتة. كانت هذه الطبقة تحمل كلّ نقاط التطبيق (1059
// سطراً)؛ انقسمت الآن إلى:
//   • lib/core/network/api_client.dart — Dio الوحيد: المصادقة، تحديث التوكن،
//     إعادة المحاولة، Idempotency-Key، تحويل الأخطاء إلى ApiException.
//   • lib/features/<x>/data/<x>_api.dart — نقاط كلّ ميزة في ملفّها.
//
// ما بقي هنا يبقى لسببين: (1) تفكيك الجلسة والمزامنة دون اتّصال شأنان مشتركان لا
// تملكهما ميزة، و(2) بوّابات CI خارج التطبيق تقرأ هذا الملفّ بالمسار وتفحص نصّه:
//   • scripts/ci/mobile_contract_gate.py: logout (finally + WebSocketService.dispose
//     + clearCache)، وsyncOfflineOperations بلا tenantId من العميل.
//   • tests/mobile/test_phase11_mobile_offline_sync_runtime.py: مسارات
//     /api/ai-agronomist/chat و/api/v1/sync/manifest و/api/v1/sync/status.
//   • tests_v9/test_field_forms_mobile_runtime_wiring.py: `Dio get dio => _dio`.
// لا تُضِف نقاط ميزة هنا. المالك الوحيد لدالّة [askAgent] هو وكيل المستشار.
import 'package:dio/dio.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/core/network/response_cache.dart';
import 'package:sahool_app/core/network/response_shape.dart';
import 'package:sahool_app/core/offline/offline_read_cache.dart';
import 'package:sahool_app/core/session/session_scope.dart';
import 'package:sahool_app/services/auth_service.dart';
import 'package:sahool_app/services/websocket_service.dart';

class ApiService {
  ApiService._internal();
  static final ApiService instance = ApiService._internal();

  ApiClient get _client => ApiClient.instance;
  late final Dio _dio = _client.dio;

  /// عميل Dio القانونيّ المشترك؛ يحافظ على JWT والتتبّع وسياسات retry.
  Dio get dio => _dio;

  /// يمسح كاش الاستجابات (مُنطَّق بالمستخدم) — يُستدعى عند الخروج.
  void clearCache() => ResponseCache.instance.clear();

  // ── المستشار (مسار مُثبَّت؛ يملكه وكيل المستشار) ──────────────────

  /// Runtime AI Advisor الحقيقيّ عبر ai_agronomist (البوّابة: /api/ai-agronomist/chat
  /// ← /v1/chat). العقد من services/ai_agronomist/main.py (AdvisorQuery): `question`
  /// إلزاميّ (min_length=1، max_length=4000)، و`field_id` اختياريّ يربط الإجابة
  /// بحالة الحقل القانونيّة. لا يُرسَل tenant_id: البوّابة تحقنه من JWT. كان العميل
  /// يرسل `message`/`query` فيُرفَض بـ422 دائماً؛ أُزيلا. الاستجابة تُقرأ من
  /// `answer_ar` (انظر features/advisor/data/advisor_models.dart).
  ///
  /// مهلة الاستقبال 120ث (= مهلة البوّابة). تعيد شاشة المستشار المحاولة صراحةً
  /// بالمفتاح الأصلي عند إعلان الخادم دعم إعادة الطلب.
  /// [client] للاختبار فقط (عميل بمحوّل مزيّف)؛ الافتراضيّ العميل المشترك.
  Future<Map<String, dynamic>> askAgent(
    String query, {
    String? fieldId,
    String? selectedImageryDate,
    IdempotencyKey? idempotencyKey,
    int? expectedSessionGeneration,
    ApiClient? client,
  }) async {
    final r = await (client ?? _client).send(
      'POST',
      '/api/ai-agronomist/chat',
      data: {
        'question': query,
        if (fieldId != null && fieldId.isNotEmpty) 'field_id': fieldId,
        if (fieldId != null &&
            fieldId.isNotEmpty &&
            selectedImageryDate != null)
          'selected_imagery_date': selectedImageryDate,
        'language': 'ar',
        'final_k': 5,
      },
      receiveTimeout: const Duration(seconds: 120),
      idempotencyKey: idempotencyKey,
      expectedSessionGeneration: expectedSessionGeneration,
      extra: const {kDisableTransientRetryExtra: true},
    );
    return asJsonMap(r);
  }

  // ── المزامنة دون اتّصال (/api/v1/sync) ─────────────────────────────

  Future<Map<String, dynamic>> getSyncManifest() async =>
      asJsonMap(await _client.get('/api/v1/sync/manifest'));

  Future<Map<String, dynamic>> getSyncStatus() async =>
      asJsonMap(await _client.get('/api/v1/sync/status'));

  Future<Map<String, dynamic>> syncOfflineOperations(
    List<Map<String, dynamic>> operations, {
    String? since,
  }) async {
    // Tenant isolation is derived from the JWT on the server. The mobile client must
    // not send tenant_id in the body; doing so can create drift or a future tenant
    // spoofing footgun if a backend handler accidentally trusts request JSON.
    final r = await _client.post(
      '/api/v1/sync',
      query: since != null ? {'since': since} : null,
      data: {'operations': operations},
    );
    return asJsonMap(r);
  }

  // ── رمز الدفع (FCM) ────────────────────────────────────────────────
  // عقد الخادم: لا مسار تسجيل رمز مفرد — push_token يُدار ضمن تفضيلات الإشعار
  // (PUT /api/v1/notifications/preferences، upsert يستبدل الصفّ كاملاً). لذا نقرأ
  // التفضيلات أوّلاً ثمّ نعيد إرسالها معدَّلة، كي لا نمحو القنوات الأخرى.

  /// يسجّل رمز جهاز FCM للمستخدم الحاليّ. إن تعذّرت قراءة التفضيلات نتوقّف
  /// (نرمي الخطأ) بدل إرسال صفّ فارغ يمحو بريد/SMS/واتساب المُفعَّلة سابقاً.
  Future<void> registerPushToken(String token) =>
      _updatePushPreferences(enabled: true, token: token);

  /// يُلغي رمز الدفع لهذا الجهاز (عند الخروج)، فلا يتلقّى الجهاز المشترك
  /// تنبيهات المستخدم السابق.
  Future<void> unregisterPushToken() =>
      _updatePushPreferences(enabled: false, token: null);

  Future<void> _updatePushPreferences({
    required bool enabled,
    required String? token,
  }) async {
    final prefs = asJsonMap(
      await _client.get('/api/v1/notifications/preferences'),
    );
    await _client.put(
      '/api/v1/notifications/preferences',
      data: {...prefs, 'push_enabled': enabled, 'push_token': token},
    );
  }

  // ── الخروج ───────────────────────────────────────────────────────

  /// Best-effort remote revocation uses only the credentials captured at logout.
  /// It must never refresh or borrow the next account's token after local clear.
  Future<void> _revokeRemoteSession(String? token, String? refreshToken) async {
    final cancellation = CancelToken();
    final headers = <String, String>{
      if (token != null) 'Authorization': 'Bearer $token',
    };
    try {
      await (() async {
        if (token != null) {
          try {
            final prefs = asJsonMap(
              await _client.send(
                'GET',
                '/api/v1/notifications/preferences',
                authenticated: false,
                headers: headers,
                cancelToken: cancellation,
                extra: {kDurableRetryExtra: true},
              ),
            );
            await _client.send(
              'PUT',
              '/api/v1/notifications/preferences',
              data: {...prefs, 'push_enabled': false, 'push_token': null},
              authenticated: false,
              headers: headers,
              cancelToken: cancellation,
            );
          } catch (_) {
            // Push registration failure does not prevent session revocation.
          }
        }
        if (cancellation.isCancelled) return;
        await _client.send(
          'POST',
          '/auth/logout',
          data: refreshToken != null ? {'refresh_token': refreshToken} : {},
          authenticated: false,
          headers: headers,
          cancelToken: cancellation,
        );
      })().timeout(const Duration(seconds: 10));
    } catch (_) {
      // Local revocation is independent of connectivity or server availability.
    } finally {
      cancellation.cancel('logout_finished');
    }
  }

  /// Revoke locally before the first await. Cache cleanup is queued immediately,
  /// while remote revocation continues with the captured ending credentials.
  Future<void> logout({String? refreshToken}) async {
    final auth = AuthService.instance;
    final generation = auth.sessionGeneration;
    final token = auth.token;
    final endingRefresh = refreshToken ?? auth.refreshToken;
    final ending = SessionEnd(tenantId: auth.tenantId, userId: auth.userId);
    // clearIfGeneration changes in-memory identity synchronously; storage is
    // serialized with later logins by AuthService, so it cannot erase B later.
    final authCleanup = auth.clearIfGeneration(generation);
    final clearedGeneration = auth.sessionGeneration;
    Future<void> remoteCleanup = Future<void>.value();
    try {
      remoteCleanup = _revokeRemoteSession(token, endingRefresh);
    } finally {
      final socketCleanup = WebSocketService.instance.dispose();
      clearCache();
      // Start the shared cache barrier now, even if an earlier feature cleanup
      // waits and a later field_plans callback is cancelled by a new login.
      final cacheCleanup = OfflineReadCache.instance.clear();
      final featureCleanup = SessionScope.instance.endSession(
        ending,
        isCurrent: () => auth.sessionGeneration == clearedGeneration,
      );
      await Future.wait<void>([
        authCleanup.then<void>((_) {}),
        socketCleanup,
        cacheCleanup,
        featureCleanup.then<void>((_) {}),
        remoteCleanup,
      ]);
    }
  }
}
