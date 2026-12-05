import 'dart:async';
import 'dart:io';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:hive/hive.dart';
import 'package:sahool_app/core/offline/cache_backends.dart';
import 'package:sahool_app/core/offline/cached_loader.dart';
import 'package:sahool_app/core/offline/offline_read_cache.dart';
import 'package:sahool_app/features/field_plans/field_plans_routes.dart';
import 'package:sahool_app/core/session/session_scope.dart';
import 'package:sahool_app/services/auth_service.dart';

import 'cached_loader_session_lifecycle_test.dart'
    show ownerA, ownerB, dataA, dataB, parse, outcome, signIn, cancelled;

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUp(() async {
    FlutterSecureStorage.setMockInitialValues({});
    await AuthService.instance.clearAuth();
  });
  tearDown(() => AuthService.instance.clearAuth());

  group('registered cleanup with Hive and production AuthService', () {
    late Directory dir;
    setUp(() async {
      dir = await Directory.systemTemp.createTemp('sahool-cache-session-');
      Hive.init(dir.path);
      await Hive.openBox<dynamic>('settings');
      await OfflineReadCache.instance.clear();
    });
    tearDown(() async {
      await OfflineReadCache.instance.clear();
      await Hive.close();
      await dir.delete(recursive: true);
    });

    test(
      'late A work cannot recreate disk entries/secure keys after registered logout cleanup',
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
        final lifecycle = SessionScope();
        lifecycle.register(
          fieldPlansFeature.id,
          fieldPlansFeature.onSessionEnd!,
        );
        final failed = await lifecycle.endSession(
          const SessionEnd(tenantId: 'tenant-a', userId: 'user-a'),
        );
        expect(failed, isNot(contains('field_plans')));
        await AuthService.instance.clearAuth();
        await signIn(ownerB);
        final b = await CachedLoader().load(
          key: 'recipe',
          fetch: () async => dataB,
          parse: parse,
        );
        final box = Hive.box<dynamic>(kOfflineReadCacheBox);
        final entriesB = box.toMap();
        final keysB = await const FlutterSecureStorage().readAll();
        reply.complete(dataA);
        expect(await load, cancelled);
        expect(b.data, dataB);
        expect(box.toMap(), entriesB);
        expect(await const FlutterSecureStorage().readAll(), keysB);
        // Reopen Hive and a fresh cipher map to inspect the stored result, not only memory.
        await Hive.close();
        Hive.init(dir.path);
        await Hive.openBox<dynamic>('settings');
        expect((await OfflineReadCache().read(ownerB, 'recipe'))?.data, dataB);
      },
    );
  });
}
