import 'dart:async';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:hive/hive.dart';
import 'package:sahool_app/core/offline/offline_read_cache.dart';
import 'package:sahool_app/core/session/session_scope.dart';
import 'package:sahool_app/services/api_service.dart';
import 'package:sahool_app/services/auth_service.dart';

import 'fake_http.dart';

const ownerB = CacheScope(tenantId: 'tenant-b', userId: 'B');
final fetched = DateTime.utc(2026, 12, 4);

Future<void> signIn(String user, String token) =>
    AuthService.instance.saveToken(
      token,
      refresh: 'refresh-$user',
      profile: {'user_id': user, 'tenant_id': 'tenant-${user.toLowerCase()}'},
    );

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  final auth = AuthService.instance;
  final api = ApiService.instance;
  final scope = SessionScope.instance;
  final cache = OfflineReadCache.instance;
  late Directory directory;
  late HttpClientAdapter originalAdapter;

  setUp(() async {
    FlutterSecureStorage.setMockInitialValues({});
    directory = await Directory.systemTemp.createTemp('sahool-logout-test-');
    Hive.init(directory.path);
    await Hive.openBox<dynamic>('settings');
    originalAdapter = api.dio.httpClientAdapter;
    await auth.clearAuth();
    await cache.clear();
  });

  tearDown(() async {
    scope.unregister('test-first');
    scope.unregister('test-late');
    api.dio.httpClientAdapter = originalAdapter;
    await auth.clearAuth();
    await cache.clear();
    await Hive.close();
    await directory.delete(recursive: true);
  });

  test('logout revokes local identity before remote I/O completes', () async {
    final entered = Completer<void>();
    final release = Completer<void>();
    final tokenA = fakeJwt(const Duration(hours: 1), sub: 'A');
    await signIn('A', tokenA);
    final adapter = FakeAdapter((request) async {
      if (request.method == 'GET') {
        entered.complete();
        await release.future;
      }
      return const FakeReply(200, {});
    });
    api.dio.httpClientAdapter = adapter;
    final pending = api.logout(refreshToken: 'refresh-A');
    final immediatelyAfterStart = auth.token;
    await entered.future;
    release.complete();
    await pending;
    expect(immediatelyAfterStart, isNull);
    expect(auth.token, isNull);
    expect(adapter.to('/auth/logout').single.data, {
      'refresh_token': 'refresh-A',
    });
    for (final request in adapter.requests) {
      expect(request.headers['Authorization'], 'Bearer $tokenA');
    }
  });

  test(
    'late logout A preserves B and uses only captured A credentials',
    () async {
      final entered = Completer<void>();
      final release = Completer<void>();
      final tokenA = fakeJwt(const Duration(hours: 1), sub: 'A');
      final tokenB = fakeJwt(const Duration(hours: 1), sub: 'B');
      await signIn('A', tokenA);
      scope.register('test-first', (_) => cache.clear());
      final adapter = FakeAdapter((request) async {
        if (request.method == 'GET') {
          entered.complete();
          await release.future;
        }
        return const FakeReply(200, {});
      });
      api.dio.httpClientAdapter = adapter;
      final pending = api.logout(refreshToken: 'refresh-A');
      await entered.future;
      await signIn('B', tokenB);
      await cache.write(ownerB, 'field-plan', {'owner': 'B'}, fetched);
      release.complete();
      await pending;
      expect(auth.token, tokenB);
      expect((await cache.read(ownerB, 'field-plan'))?.data, {'owner': 'B'});
      for (final request in adapter.requests) {
        expect(request.headers['Authorization'], 'Bearer $tokenA');
      }
      expect(adapter.to('/auth/refresh'), isEmpty);
      // AuthService's actual serialized secure-storage writes must retain B too.
      await auth.loadSaved();
      expect(auth.token, tokenB);
    },
  );

  test(
    'remaining cleanup callbacks cannot start after a new session begins',
    () async {
      final entered = Completer<void>();
      final release = Completer<void>();
      var lateCalls = 0;
      final tokenB = fakeJwt(const Duration(hours: 1), sub: 'B');
      await signIn('A', fakeJwt(const Duration(hours: 1), sub: 'A'));
      scope.register('test-first', (_) async {
        entered.complete();
        await release.future;
      });
      scope.register('test-late', (_) async {
        lateCalls++;
        await cache.clear();
      });
      api.dio.httpClientAdapter = FakeAdapter(
        (_) async => const FakeReply(200, {}),
      );
      final pending = api.logout(refreshToken: 'refresh-A');
      await entered.future;
      final identityDuringCleanup = auth.token;
      await signIn('B', tokenB);
      await cache.write(ownerB, 'field-plan', {'owner': 'B'}, fetched);
      release.complete();
      await pending;
      expect(identityDuringCleanup, isNull);
      expect(lateCalls, 0);
      expect(auth.token, tokenB);
      expect((await cache.read(ownerB, 'field-plan'))?.data, {'owner': 'B'});
    },
  );

  test(
    'remote 401 during logout never refreshes or clears the new session',
    () async {
      final entered = Completer<void>();
      final release = Completer<void>();
      final tokenA = fakeJwt(const Duration(hours: 1), sub: 'A');
      final tokenB = fakeJwt(const Duration(hours: 1), sub: 'B');
      await signIn('A', tokenA);
      final adapter = FakeAdapter((request) async {
        if (request.method == 'GET') {
          entered.complete();
          await release.future;
        }
        return const FakeReply(401, {
          'detail': 'ending session already revoked',
        });
      });
      api.dio.httpClientAdapter = adapter;
      final pending = api.logout(refreshToken: 'refresh-A');
      await entered.future;
      await signIn('B', tokenB);
      await cache.write(ownerB, 'field-plan', {'owner': 'B'}, fetched);
      release.complete();
      await pending;
      expect(adapter.to('/auth/refresh'), isEmpty);
      expect(adapter.requests.map((r) => r.path), [
        '/api/v1/notifications/preferences',
        '/auth/logout',
      ]);
      for (final request in adapter.requests) {
        expect(request.headers['Authorization'], 'Bearer $tokenA');
      }
      expect(auth.token, tokenB);
      expect((await cache.read(ownerB, 'field-plan'))?.data, {'owner': 'B'});
      await auth.loadSaved();
      expect(auth.token, tokenB);
    },
  );
}
