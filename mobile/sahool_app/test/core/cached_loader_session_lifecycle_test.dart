import 'dart:async';
import 'dart:io';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:hive/hive.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/offline/cache_backends.dart';
import 'package:sahool_app/core/offline/cached_loader.dart';
import 'package:sahool_app/core/offline/offline_read_cache.dart';
import 'package:sahool_app/core/session/session_scope.dart';
import 'package:sahool_app/services/auth_service.dart';

const ownerA = CacheScope(tenantId: 'tenant-a', userId: 'user-a');
const ownerB = CacheScope(tenantId: 'tenant-b', userId: 'user-b');
const dataA = {'owner': 'A', 'rate': 120};
const dataB = {'owner': 'B', 'rate': 30};
final fetched = DateTime.utc(2026, 12, 4);
const offline = ApiException(kind: ApiErrorKind.network, messageAr: 'لا اتصال');
final cancelled = isA<ApiException>().having(
  (e) => e.kind,
  'kind',
  ApiErrorKind.cancelled,
);

Map<String, Object?> parse(Object? value) =>
    Map<String, Object?>.from(value! as Map);
Future<Object?> outcome(Future<dynamic> task) =>
    task.then<Object?>((value) => value, onError: (Object error) => error);

/// Deterministic interleaving: no timer, sleep or event-loop polling.
class Gate {
  final entered = Completer<void>();
  final release = Completer<void>();
  Future<void> wait() async {
    entered.complete();
    await release.future;
  }
}

class GatedStore extends MemoryRawCacheStore {
  Gate? readGate;
  String? readKey;
  Gate? putGate;
  String? putKey;
  bool failClear = false;

  @override
  Future<String?> get(String key) async {
    if (key == readKey && readGate != null) {
      final gate = readGate!;
      readGate = null;
      await gate.wait();
    }
    return super.get(key);
  }

  @override
  Future<void> put(String key, String value) async {
    if (key == putKey && putGate != null) {
      final gate = putGate!;
      putGate = null;
      await gate.wait();
    }
    await super.put(key, value);
  }

  @override
  Future<void> clear() async {
    if (failClear) throw StateError('test disk clear failure');
    await super.clear();
  }
}

class GatedVault extends MemoryCacheKeyVault {
  Gate? readGate;
  final written = <String>[];
  @override
  Future<List<int>?> read(String scopeId) async {
    final gate = readGate;
    readGate = null;
    if (gate != null) await gate.wait();
    return super.read(scopeId);
  }

  @override
  Future<void> write(String scopeId, List<int> key) async {
    written.add(scopeId);
    await super.write(scopeId, key);
  }
}

Future<void> signIn(CacheScope owner, {String token = 'test-access'}) =>
    AuthService.instance.saveToken(
      token,
      profile: {
        'user_id': owner.userId,
        'tenant_id': owner.tenantId,
        'role': 'farmer',
      },
    );

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() async {
    FlutterSecureStorage.setMockInitialValues({});
    await AuthService.instance.clearAuth();
  });
  tearDown(() => AuthService.instance.clearAuth());

  group('CachedLoader owns its originating cache and auth session', () {
    test(
      'clear alone invalidates a late successful fetch and prevents key recreation',
      () async {
        final store = MemoryRawCacheStore();
        final vault = MemoryCacheKeyVault();
        final cache = OfflineReadCache(store: store, vault: vault);
        final reply = Completer<Object?>();
        final load = outcome(
          CachedLoader(
            cache: cache,
            scope: () => ownerA,
          ).load(key: 'recipe', fetch: () => reply.future, parse: parse),
        );
        await cache.clear();
        reply.complete(dataA);
        expect(await load, cancelled);
        expect(store.entries, isEmpty);
        expect(vault.keys, isEmpty);
      },
    );

    for (final read in [true, false]) {
      test(
        'clear invalidates a ${read ? 'read' : 'write'} already waiting in the storage queue',
        () async {
          final store = GatedStore();
          final vault = MemoryCacheKeyVault();
          final cache = OfflineReadCache(store: store, vault: vault);
          await cache.write(ownerB, 'recipe', dataB, fetched);
          final gate = Gate();
          store.readKey = cache.storageKeyFor(ownerB, 'block');
          store.readGate = gate;
          final blocker = outcome(cache.read(ownerB, 'block'));
          await gate.entered.future;
          // This operation captures the old epoch NOW, while its body is queued.
          final queued = outcome(
            read
                ? cache.read(ownerA, 'recipe')
                : cache.write(ownerA, 'recipe', dataA, fetched),
          );
          final clear = cache.clear();
          final bWrite = cache.write(ownerB, 'recipe', dataB, fetched);
          gate.release.complete();
          expect(await blocker, cancelled);
          expect(await queued, cancelled);
          await clear;
          await bWrite;
          expect(
            store.entries.keys,
            unorderedEquals([
              OfflineReadCache.activeScopeKey,
              cache.storageKeyFor(ownerB, 'recipe'),
            ]),
          );
          expect(vault.keys.keys, [defaultScopeId(ownerB)]);
          expect((await cache.read(ownerB, 'recipe'))?.data, dataB);
        },
      );
    }

    test(
      'late network failure after clear cannot enter A and wipe B',
      () async {
        final store = MemoryRawCacheStore();
        final vault = MemoryCacheKeyVault();
        final cache = OfflineReadCache(store: store, vault: vault);
        await cache.write(ownerA, 'recipe', dataA, fetched);
        final reply = Completer<Object?>();
        final load = outcome(
          CachedLoader(
            cache: cache,
            scope: () => ownerA,
          ).load(key: 'recipe', fetch: () => reply.future, parse: parse),
        );
        await cache.clear();
        await cache.write(ownerB, 'recipe', dataB, fetched);
        final bEntries = Map.of(store.entries);
        final bKeys = Map.of(vault.keys);
        reply.completeError(offline);
        expect(await load, cancelled);
        expect(store.entries, bEntries);
        expect(vault.keys, bKeys);
      },
    );

    for (final next in [ownerA, ownerB]) {
      test(
        'AuthService logout/login invalidates old work even for ${next.userId}',
        () async {
          await signIn(ownerA);
          final store = MemoryRawCacheStore();
          final vault = MemoryCacheKeyVault();
          final cache = OfflineReadCache(store: store, vault: vault);
          final reply = Completer<Object?>();
          final load = outcome(
            CachedLoader(
              cache: cache,
            ).load(key: 'recipe', fetch: () => reply.future, parse: parse),
          );
          await AuthService.instance.clearAuth();
          await signIn(next);
          await cache.write(next, 'recipe', dataB, fetched);
          final nextEntries = Map.of(store.entries);
          reply.complete(dataA);
          expect(await load, cancelled);
          expect(store.entries, nextEntries);
        },
      );
    }

    for (final fallback in [false, true]) {
      test(
        '${fallback ? 'read' : 'write'} rechecks owner after awaiting active scope, before wiping B',
        () async {
          final store = GatedStore();
          final vault = MemoryCacheKeyVault();
          final cache = OfflineReadCache(store: store, vault: vault);
          await cache.write(ownerB, 'recipe', dataB, fetched);
          final bEntries = Map.of(store.entries);
          final bKeys = Map.of(vault.keys);
          var current = ownerA;
          final gate = Gate();
          store.readKey = OfflineReadCache.activeScopeKey;
          store.readGate = gate;
          final load = outcome(
            CachedLoader(cache: cache, scope: () => current).load(
              key: 'recipe',
              fetch: () async {
                if (fallback) throw offline;
                return dataA;
              },
              parse: parse,
            ),
          );
          await gate.entered.future;
          current = ownerB;
          gate.release.complete();
          expect(await load, cancelled);
          expect(store.entries, bEntries);
          expect(vault.keys, bKeys);
        },
      );
    }

    test(
      'an invalidated vault read cannot create a key after its await',
      () async {
        final store = MemoryRawCacheStore();
        final vault = GatedVault();
        final gate = Gate();
        vault.readGate = gate;
        final cache = OfflineReadCache(store: store, vault: vault);
        final load = outcome(
          CachedLoader(
            cache: cache,
            scope: () => ownerA,
          ).load(key: 'recipe', fetch: () async => dataA, parse: parse),
        );
        await gate.entered.future;
        final clear = cache.clear();
        final bWrite = cache.write(ownerB, 'recipe', dataB, fetched);
        gate.release.complete();
        expect(await load, cancelled);
        await clear;
        await bWrite;
        expect(vault.written, [defaultScopeId(ownerB)]);
        expect((await cache.read(ownerB, 'recipe'))?.data, dataB);
      },
    );

    test(
      'clear waits for an already-started ciphertext write before B writes',
      () async {
        final store = GatedStore();
        final vault = MemoryCacheKeyVault();
        final cache = OfflineReadCache(store: store, vault: vault);
        final gate = Gate();
        store.putKey = cache.storageKeyFor(ownerA, 'recipe');
        store.putGate = gate;
        final load = outcome(
          CachedLoader(
            cache: cache,
            scope: () => ownerA,
          ).load(key: 'recipe', fetch: () async => dataA, parse: parse),
        );
        await gate.entered.future;
        final clear = cache.clear();
        final bWrite = cache.write(ownerB, 'recipe', dataB, fetched);
        gate.release.complete();
        expect(await load, cancelled);
        await clear;
        await bWrite;
        expect(
          store.entries.keys,
          unorderedEquals([
            OfflineReadCache.activeScopeKey,
            cache.storageKeyFor(ownerB, 'recipe'),
          ]),
        );
        expect(vault.keys.keys, [defaultScopeId(ownerB)]);
        expect((await cache.read(ownerB, 'recipe'))?.data, dataB);
      },
    );

    test(
      'parse side effects cannot return a result after clearing its cache',
      () async {
        final cache = OfflineReadCache(
          store: MemoryRawCacheStore(),
          vault: MemoryCacheKeyVault(),
        );
        Future<void>? clear;
        final load = outcome(
          CachedLoader(cache: cache, scope: () => ownerA).load(
            key: 'recipe',
            fetch: () async => dataA,
            parse: (value) {
              clear = cache.clear();
              return parse(value);
            },
          ),
        );
        expect(await load, cancelled);
        await clear;
      },
    );

    test('same-session token renewal permits the pending fetch', () async {
      await signIn(ownerA);
      final auth = AuthService.instance;
      final cache = OfflineReadCache(
        store: MemoryRawCacheStore(),
        vault: MemoryCacheKeyVault(),
      );
      final reply = Completer<Object?>();
      final load = CachedLoader(
        cache: cache,
      ).load(key: 'recipe', fetch: () => reply.future, parse: parse);
      final generation = auth.sessionGeneration;
      expect(
        await auth.saveRefreshedToken(generation, 'renewed-access'),
        isTrue,
      );
      expect(auth.sessionGeneration, generation);
      reply.complete(dataA);
      expect((await load).data, dataA);
      expect((await cache.read(ownerA, 'recipe'))?.data, dataA);
    });

    test(
      'a restarted cache retains same-owner offline reads and authenticated ciphertext',
      () async {
        await signIn(ownerA);
        final store = MemoryRawCacheStore();
        final vault = MemoryCacheKeyVault();
        await OfflineReadCache(
          store: store,
          vault: vault,
        ).write(ownerA, 'recipe', dataA, fetched);
        final reopened = OfflineReadCache(store: store, vault: vault);
        final loaded = await CachedLoader(
          cache: reopened,
        ).load(key: 'recipe', fetch: () async => throw offline, parse: parse);
        expect(loaded.fromCache, isTrue);
        expect(loaded.data, dataA);
        expect(loaded.fetchedAt, fetched.toLocal());
        expect(loaded.refreshError, same(offline));
      },
    );

    test(
      'cleanup failure is reported, still destroys keys, and blocks cache until retried',
      () async {
        final store = GatedStore();
        final vault = MemoryCacheKeyVault();
        final cache = OfflineReadCache(store: store, vault: vault);
        await cache.write(ownerA, 'recipe', dataA, fetched);
        final lifecycle = SessionScope()
          ..register('cache', (_) => cache.clear());
        store.failClear = true;
        expect(await lifecycle.endSession(const SessionEnd()), ['cache']);
        expect(vault.keys, isEmpty);
        await cache.write(ownerB, 'recipe', dataB, fetched);
        expect(
          vault.keys,
          isEmpty,
          reason: 'failed cleanup is not permission to write again',
        );
        expect(await cache.read(ownerA, 'recipe'), isNull);
        store.failClear = false;
        await cache.write(ownerB, 'recipe', dataB, fetched);
        expect((await cache.read(ownerB, 'recipe'))?.data, dataB);
        expect(
          store.entries.keys,
          isNot(contains(cache.storageKeyFor(ownerA, 'recipe'))),
        );
      },
    );
  });

  group('Hive disk lifecycle with real AuthService and key-vault adapter', () {
    late Directory directory;
    setUp(() async {
      directory = await Directory.systemTemp.createTemp('sahool-cache-lease-');
      Hive.init(directory.path);
      await Hive.openBox<dynamic>('settings');
      await OfflineReadCache.instance.clear();
    });
    tearDown(() async {
      await OfflineReadCache.instance.clear();
      await Hive.close();
      await directory.delete(recursive: true);
    });

    test(
      'cleanup followed by B login survives late A completion and disk reopen',
      () async {
        await signIn(ownerA);
        final reply = Completer<Object?>();
        final load = outcome(
          CachedLoader().load(
            key: 'recipe',
            fetch: () => reply.future,
            parse: parse,
          ),
        );
        final lifecycle = SessionScope()
          ..register('field_plans', (_) => OfflineReadCache.instance.clear());
        expect(
          await lifecycle.endSession(
            const SessionEnd(tenantId: 'tenant-a', userId: 'user-a'),
          ),
          isEmpty,
        );
        await AuthService.instance.clearAuth();
        await signIn(ownerB);
        await CachedLoader().load(
          key: 'recipe',
          fetch: () async => dataB,
          parse: parse,
        );
        final entriesB = Hive.box<dynamic>(kOfflineReadCacheBox).toMap();
        final keysB = await const FlutterSecureStorage().readAll();
        reply.complete(dataA);
        expect(await load, cancelled);
        expect(Hive.box<dynamic>(kOfflineReadCacheBox).toMap(), entriesB);
        expect(await const FlutterSecureStorage().readAll(), keysB);
        await Hive.close();
        Hive.init(directory.path);
        await Hive.openBox<dynamic>('settings');
        expect((await OfflineReadCache().read(ownerB, 'recipe'))?.data, dataB);
      },
    );
  });
}
