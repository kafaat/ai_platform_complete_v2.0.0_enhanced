import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/services/auth_service.dart';
import 'package:sahool_app/services/websocket_service.dart';

import 'fake_http.dart';

/// Only the transport boundary is fake; connect/dispose and AuthService are real.
class _Socket extends Stream<dynamic> implements WebSocket {
  final _incoming = StreamController<dynamic>.broadcast();
  final frames = <Map<String, dynamic>>[];
  int closeCalls = 0;
  int _readyState = WebSocket.open;

  @override
  Duration? pingInterval;
  @override
  int? closeCode;
  @override
  String? closeReason;
  @override
  int get readyState => _readyState;
  @override
  String get extensions => '';
  @override
  String? get protocol => null;
  @override
  Future<void> get done => _incoming.done;

  @override
  void add(dynamic data) {
    if (_readyState != WebSocket.open) throw StateError('socket closed');
    frames.add(jsonDecode(data as String) as Map<String, dynamic>);
  }

  @override
  void addUtf8Text(List<int> bytes) => add(utf8.decode(bytes));

  @override
  void addError(Object error, [StackTrace? stackTrace]) =>
      throw UnsupportedError('unused outgoing error');

  @override
  Future<void> addStream(Stream<dynamic> stream) async {
    await for (final data in stream) {
      add(data);
    }
  }

  @override
  Future<void> close([int? code, String? reason]) {
    closeCalls++;
    closeCode = code;
    closeReason = reason;
    _readyState = WebSocket.closed;
    return _incoming.close();
  }

  @override
  StreamSubscription<dynamic> listen(
    void Function(dynamic)? onData, {
    Function? onError,
    void Function()? onDone,
    bool? cancelOnError,
  }) => _incoming.stream.listen(
    onData,
    onError: onError,
    onDone: onDone,
    cancelOnError: cancelOnError,
  );
}

/// Hold the actual ApiClient refresh request at its HTTP transport boundary.
class _PendingRefreshClient implements HttpClient {
  final entered = Completer<void>();
  final request = Completer<HttpClientRequest>();

  @override
  Future<HttpClientRequest> openUrl(String method, Uri url) {
    entered.complete();
    return request.future;
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => null;
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  final auth = AuthService.instance;
  WebSocketService? service;
  var sockets = <_Socket>[];

  Future<void> signIn(String owner, String token) => auth.saveToken(
    token,
    refresh: 'refresh-$owner',
    profile: {'user_id': owner, 'tenant_id': 'tenant-$owner'},
  );

  setUp(() async {
    FlutterSecureStorage.setMockInitialValues({});
    service = null;
    sockets = [];
    await auth.clearAuth();
  });

  tearDown(() async {
    await service?.dispose();
    for (final socket in sockets) {
      await socket.close();
    }
    await auth.clearAuth();
  });

  for (final succeeds in [false, true]) {
    test(
      'late A handshake ${succeeds ? 'success' : 'failure'} cannot replace B or reconnect',
      () async {
        final handshakeA = Completer<WebSocket>();
        final handshakeB = Completer<WebSocket>();
        final socketA = _Socket();
        final socketB = _Socket();
        sockets.addAll([socketA, socketB]);
        var calls = 0;
        final ws = service = WebSocketService.forTesting(
          connectSocket: (_) {
            calls++;
            if (calls == 1) return handshakeA.future;
            if (calls == 2) return handshakeB.future;
            throw StateError('unexpected extra connection');
          },
        );
        await signIn('A', fakeJwt(const Duration(hours: 1), sub: 'A'));
        // Record timers scheduled by A without sleeping or advancing real time.
        final timersFromA = <Duration>[];
        final pendingA = runZoned(
          ws.connect,
          zoneSpecification: ZoneSpecification(
            createTimer: (self, parent, zone, duration, callback) {
              timersFromA.add(duration);
              return parent.createTimer(zone, duration, callback);
            },
          ),
        );
        expect(calls, 1);
        await auth.clearAuth();
        await ws.dispose();
        final tokenB = fakeJwt(const Duration(hours: 1), sub: 'B');
        await signIn('B', tokenB);
        final pendingB = ws.connect();
        expect(calls, 2);
        handshakeB.complete(socketB);
        await pendingB;
        expect(socketB.frames, [
          {'type': 'auth', 'token': tokenB},
        ]);

        if (succeeds) {
          handshakeA.complete(socketA);
        } else {
          handshakeA.completeError(StateError('late A handshake failure'));
        }
        await pendingA;

        expect(ws.isConnected, isTrue, reason: 'B must retain its connection');
        expect(auth.token, tokenB);
        expect(
          socketA.frames,
          isEmpty,
          reason: 'A must never send B credentials',
        );
        expect(socketA.closeCalls, succeeds ? 1 : 0);
        expect(socketB.closeCalls, 0);
        expect(
          timersFromA,
          isEmpty,
          reason: 'stale A must not schedule reconnect',
        );
        expect(ws.send({'type': 'ping'}), SendResult.sent);
        expect(socketB.frames.last, {'type': 'ping'});
        expect(calls, 2);
      },
    );
  }

  test(
    'dispose invalidates a pending handshake even without a new login',
    () async {
      final handshake = Completer<WebSocket>();
      final socket = _Socket();
      sockets.add(socket);
      final ws = service = WebSocketService.forTesting(
        connectSocket: (_) => handshake.future,
      );
      final token = fakeJwt(const Duration(hours: 1), sub: 'A');
      await signIn('A', token);
      final pending = ws.connect();
      await ws.dispose();
      handshake.complete(socket);
      await pending;
      expect(ws.isConnected, isFalse);
      expect(socket.frames, isEmpty);
      expect(socket.closeCalls, 1);
      expect(auth.token, token);
    },
  );

  test('an old refresh completion cannot start a handshake for B', () async {
    final transport = _PendingRefreshClient();
    var calls = 0;
    final ws = service = WebSocketService.forTesting(
      connectSocket: (_) async {
        calls++;
        final socket = _Socket();
        sockets.add(socket);
        return socket;
      },
    );
    await signIn('A', fakeJwt(const Duration(minutes: -5), sub: 'A'));
    await HttpOverrides.runZoned(() async {
      final pendingA = ws.connect();
      await transport.entered.future;
      expect(calls, 0);
      await auth.clearAuth();
      await ws.dispose();
      final tokenB = fakeJwt(const Duration(hours: 1), sub: 'B');
      await signIn('B', tokenB);
      await ws.connect();
      expect(calls, 1);
      final socketB = sockets.single;
      transport.request.completeError(
        const SocketException('old A is offline'),
      );
      await pendingA;
      expect(
        calls,
        1,
        reason: 'A must stop after returning from token refresh',
      );
      expect(ws.isConnected, isTrue);
      expect(auth.token, tokenB);
      expect(ws.send({'type': 'ping'}), SendResult.sent);
      expect(socketB.frames.last, {'type': 'ping'});
      expect(socketB.closeCalls, 0);
    }, createHttpClient: (_) => transport);
  });

  test('same-session token refresh remains valid during a handshake', () async {
    final handshake = Completer<WebSocket>();
    final socket = _Socket();
    sockets.add(socket);
    final ws = service = WebSocketService.forTesting(
      connectSocket: (_) => handshake.future,
    );
    await signIn('A', fakeJwt(const Duration(minutes: 5), sub: 'A'));
    final generation = auth.sessionGeneration;
    final pending = ws.connect();
    final refreshed = fakeJwt(const Duration(hours: 1), sub: 'A');
    expect(await auth.saveRefreshedToken(generation, refreshed), isTrue);
    expect(auth.sessionGeneration, generation);
    handshake.complete(socket);
    await pending;
    expect(ws.isConnected, isTrue);
    expect(socket.frames, [
      {'type': 'auth', 'token': refreshed},
    ]);
    expect(socket.closeCalls, 0);
  });
}
