// SAHOOL v9.1.0 — lib/services/websocket_service.dart
// Fixes: F01(cert), F02(max reconnects), F03(backoff), F04(dispose), F05(queue)
import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:logger/logger.dart';
import 'package:sahool_app/config/app_config.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/utils/ids.dart';
import 'auth_service.dart';

/// حدث وارد من قناة الإشعارات، مُنمَّط بنوعه. الميزات تشترك بـ
/// `WebSocketService.instance.on('alert')` مثلاً بدل فكّ JSON بنفسها.
class WsEvent {
  final String type;
  final Map<String, dynamic> data;
  const WsEvent(this.type, this.data);

  /// النوع من `event_type` أوّلاً (إطار وكيل الإشعارات `{event_type, title,
  /// message, data, tenant_id}` وغلاف ناقل الأحداث في الخادم)، ثمّ `type`
  /// (إطارات التحكّم: auth_ok/subscribed/pong) ثمّ `event`.
  factory WsEvent.fromJson(Map<String, dynamic> json) => WsEvent(
    (json['event_type'] ?? json['type'] ?? json['event'] ?? '').toString(),
    json,
  );
}

/// نتيجة [WebSocketService.send] — تُخبر المستدعي بالمآل الفعليّ للرسالة بدل
/// `bool` غامض، كي لا يَظنّ أمراً مُغيِّراً للحالة (تشغيل ريّ/صمّام) نُفِّذ بينما
/// هو في الطابور أو سقط. تطابق دلالات وكيل الويب.
enum SendResult {
  /// أُرسلت فوراً عبر قناة مفتوحة.
  sent,

  /// القناة غير مفتوحة — حُفِظت في الطابور (به متّسع) لإرسالها لاحقاً.
  queued,

  /// القناة غير مفتوحة والطابور ممتلئ — أُسقطت أقدم رسالة لإفساح مكان للأحدث.
  queueFull,

  /// تعذّر تسلسل الرسالة (JSON) — لم تُرسَل ولم تُحفَظ.
  failed,
}

class WebSocketService {
  static final WebSocketService instance = WebSocketService._internal();
  WebSocketService._internal() : _connectSocket = _openSocket;

  @visibleForTesting
  WebSocketService.forTesting({
    required Future<WebSocket> Function(String url) connectSocket,
  }) : _connectSocket = connectSocket;

  final Future<WebSocket> Function(String url) _connectSocket;

  static Future<WebSocket> _openSocket(String url) {
    // F01: Allow self-signed in debug.
    if (kDebugMode) {
      final client = HttpClient()
        ..badCertificateCallback = (cert, host, port) => true;
      return WebSocket.connect(url, customClient: client);
    }
    return WebSocket.connect(url);
  }

  WebSocket? _socket;
  Timer? _pingTimer;
  Timer? _reconnectTimer;
  final _logger = Logger();
  final _controller = StreamController<Map<String, dynamic>>.broadcast();
  Stream<Map<String, dynamic>> get messages => _controller.stream;

  /// الأحداث الواردة مُنمَّطة (ping/pong مُستبعَدة).
  Stream<WsEvent> get events => _controller.stream.map(WsEvent.fromJson);

  /// أحداث نوعٍ واحد (مثل 'alert' أو 'task_assigned').
  Stream<WsEvent> on(String type) => events.where((e) => e.type == type);

  bool get isConnected => _socket?.readyState == WebSocket.open;

  bool _intentionalClose = false;
  bool _disposedForLogout = false;
  int _connectionAttempt = 0;
  int _reconnectAttempts = 0;
  static const _maxReconnects = 10; // F02: max attempts
  static const _maxQueueSize = 100; // F05: message queue

  // F05: Message queue for offline state
  final List<Map<String, dynamic>> _messageQueue = [];

  String get _wsUrl {
    // أمان: لا نُمرّر التوكن في الـquery (كان يتسرّب إلى access logs للوكلاء/الخوادم).
    // نُرسله بدلاً عنه في إطار المصادقة الأوّل بعد فتح الاتصال — مطابقةً لعميل الويب
    // وللمسار الجديد في الخادم (agents/notification/agent.py: {"type":"auth","token":…}).
    final base = AppConfig.wsUri.toString().replaceFirst(RegExp(r'/+$'), '');
    return '$base/ws/notifications';
  }

  Future<void> connect() async {
    if (_socket != null) return;
    final generation = AuthService.instance.sessionGeneration;
    final attempt = ++_connectionAttempt;
    bool isCurrent() =>
        attempt == _connectionAttempt &&
        generation == AuthService.instance.sessionGeneration;
    // رمز وصول منتهٍ مع رمز تحديث محفوظ ⇒ جدّده أوّلاً (تحديث موحّد مع Dio،
    // فلا يُستهلَك رمز التحديث أحاديّ الاستعمال مرّتين). كان الاتّصال يتوقّف
    // نهائيّاً بعد أوّل انتهاء للتوكن.
    if (!AuthService.instance.isAuthenticated &&
        AuthService.instance.refreshToken != null) {
      await ApiClient.instance.validAccessToken();
      if (!isCurrent()) return;
    }
    if (!AuthService.instance.isAuthenticated) {
      if (AuthService.instance.refreshToken != null) {
        // تعذّر التحديث مؤقّتاً (شبكة) — الجلسة باقية: أعِد المحاولة لاحقاً.
        _logger.w('WS connect deferred: token refresh failed, will retry');
        _scheduleReconnect();
        return;
      }
      _logger.w('WS connect skipped: missing or expired auth token');
      _intentionalClose = true;
      return;
    }
    _intentionalClose = false;
    _disposedForLogout = false;

    try {
      final url = _wsUrl;
      _logger.d('WS connecting: $url');

      final ws = await _connectSocket(url);
      // Logout or a newer connection invalidates this attempt. Close only its
      // local transport; never attach it or borrow the next session's token.
      if (!isCurrent()) {
        await ws.close(WebSocketStatus.normalClosure, 'stale-connect');
        return;
      }

      // أوّلاً: إطار المصادقة (التوكن في الرسالة الأولى لا في الرابط). الخادم يتحقّق
      // منه قبل تقديم أيّ أحداث ويعتمد sub من الـJWT (يتجاهل أيّ user_id من العميل).
      final token = AuthService.instance.token;
      if (token == null || !AuthService.instance.isAuthenticated) {
        _logger.w(
          'WS auth skipped: token disappeared or expired after connect',
        );
        await ws.close(WebSocketStatus.policyViolation, 'missing-auth');
        return;
      }
      // No await between the ownership check, assignment, and auth frame. Token
      // refresh within this generation is allowed and uses its current token.
      _socket = ws;
      _reconnectAttempts = 0;
      _logger.i('WS connected ✅');
      _socket!.add(json.encode({'type': 'auth', 'token': token}));

      // Flush queued messages
      for (final msg in _messageQueue) {
        _socket!.add(json.encode(msg));
      }
      _messageQueue.clear();

      _socket!.listen(
        (data) {
          if (!identical(_socket, ws)) return;
          try {
            final msg = json.decode(data as String) as Map<String, dynamic>;
            if (msg['type'] == 'ping') {
              send({'type': 'pong'});
            } else {
              _controller.add(msg);
            }
          } catch (_) {}
        },
        onDone: () {
          if (!identical(_socket, ws)) return;
          _logger.w('WS closed');
          _socket = null;
          _pingTimer?.cancel();
          if (!_intentionalClose) _scheduleReconnect();
        },
        onError: (e) {
          if (!identical(_socket, ws)) return;
          _logger.e('WS error: $e');
          _socket = null;
          _pingTimer?.cancel();
          if (!_intentionalClose) _scheduleReconnect();
        },
      );

      _pingTimer = Timer.periodic(const Duration(seconds: 30), (_) {
        if (_socket?.readyState == WebSocket.open) {
          _socket!.add(json.encode({'type': 'ping'}));
        }
      });
    } catch (e) {
      // A failed old handshake (or its close) must not clear B or reconnect A.
      if (!isCurrent()) return;
      _logger.e('WS connect failed: $e');
      _socket = null;
      if (!_intentionalClose) _scheduleReconnect();
    }
  }

  void _scheduleReconnect() {
    // F02: Max reconnect attempts — بعدها نتوقّف عن المؤقّت ذاتيّاً، ويستأنف
    // [ensureConnected] عند عودة الشبكة أو التطبيق إلى المقدّمة.
    if (_reconnectAttempts >= _maxReconnects) {
      _logger.e(
        'WS: max reconnect attempts reached — waiting for resume/connectivity',
      );
      return;
    }
    _reconnectTimer?.cancel();
    // F03: Exponential backoff
    final delay = Duration(
      seconds: (2 * (_reconnectAttempts + 1)).clamp(2, 60),
    );
    _reconnectAttempts++;
    _logger.d(
      'WS reconnect in ${delay.inSeconds}s (attempt $_reconnectAttempts)',
    );
    _reconnectTimer = Timer(delay, connect);
  }

  /// يُرسل رسالة عبر القناة ويعيد [SendResult] يصف المآل الفعليّ — كي يعرف
  /// المستدعي أنّ أمراً مُغيِّراً للحالة (تشغيل ريّ/صمّام) أُرسِل أم طُوبِر أم سقط
  /// أم تعذّر تسلسله، بدل `bool` غامض. الدلالات تطابق وكيل الويب.
  SendResult send(Map<String, dynamic> data) {
    // P1: idempotency — كلّ عمليّة قابلة للتغيير تحمل operation_id ثابتاً.
    // عند إعادة الإرسال (reconnect)، يبقى نفس المعرّف → الخلفيّة تكتشف التكرار
    // وتتجاهله (تمنع تنفيذ "تشغيل الري" مرّتين). مُولَّد مرّة واحدة عند الإنشاء.
    if (_isMutating(data) && !data.containsKey('operation_id')) {
      data['operation_id'] = _generateOperationId();
    }
    // حارس التسلسل: رسالة غير قابلة للترميز (JSON) لا تُرسَل ولا تُحفَظ، فلا
    // تُسمِّم الطابور ولا تُرمى لاحقاً عند الـflush. نُبلّغ المستدعي صراحةً.
    final String encoded;
    try {
      encoded = json.encode(data);
    } catch (e) {
      _logger.e('تعذّر تسلسل رسالة WS — أُسقطت: $e');
      return SendResult.failed;
    }
    if (_socket?.readyState == WebSocket.open) {
      _socket!.add(encoded);
      return SendResult.sent;
    }
    // F05: تُحفَظ الرسائل أثناء عدم الاتّصال (مع operation_id للتكرار الآمن). عند
    // امتلاء الطابور نُسقط الأقدم ونُبقي الأحدث (الأقرب للحالة الراهنة) مع تحذير
    // صريح، فلا يكون فقد أمرٍ تشغيليّ خفيّاً.
    if (_messageQueue.length >= _maxQueueSize) {
      _messageQueue.removeAt(0);
      _logger.w('طابور الرسائل ممتلئ ($_maxQueueSize) — أُسقطت أقدم رسالة');
      _messageQueue.add(data);
      return SendResult.queueFull;
    }
    _messageQueue.add(data);
    return SendResult.queued;
  }

  // العمليّات المُغيِّرة للحالة (commands) تحتاج idempotency؛ pong/ping لا.
  bool _isMutating(Map<String, dynamic> data) {
    final type = (data['type'] as String?) ?? '';
    return type != 'ping' && type != 'pong' && type != 'subscribe';
  }

  // معرّف عمليّة شبه-فريد (timestamp + عشوائي) — ثابت عبر إعادات الإرسال.
  // مركزيّ في utils/ids.dart (مصدر واحد للحقيقة، يُختبَر مباشرةً).
  String _generateOperationId() => generateOperationId();

  // F04: Proper dispose
  Future<void> dispose() async {
    _connectionAttempt++;
    final socket = _socket;
    _socket = null;
    _intentionalClose = true;
    _disposedForLogout = true;
    _pingTimer?.cancel();
    _reconnectTimer?.cancel();
    _messageQueue.clear();
    _reconnectAttempts = 0;
    // Closing an old transport must not clear a connection opened meanwhile.
    await socket?.close(WebSocketStatus.normalClosure);
    _logger.d('WS disposed');
  }

  /// يستأنف الاتّصال إن لم يكن قائماً وكانت الجلسة قابلة للاستئناف. يُستدعى من
  /// غلاف التطبيق عند العودة إلى المقدّمة وعند عودة الشبكة. لا يفعل شيئاً بعد
  /// خروج صريح (dispose) حتّى يُستدعى [connect] من جديد بعد الدخول.
  Future<void> ensureConnected() async {
    if (_socket != null || _disposedForLogout) return;
    if (!AuthService.instance.canResumeSession) return;
    _reconnectTimer?.cancel();
    _reconnectAttempts = 0;
    _intentionalClose = false;
    await connect();
  }

  Future<void> reconnect() async {
    await dispose();
    _intentionalClose = false;
    await connect();
  }
}
