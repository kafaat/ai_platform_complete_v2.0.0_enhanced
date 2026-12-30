// Exercise actual feature routes from the RTL More menu, including the normal
// session reader and API interceptor. Replace OS storage and network only.
import 'package:flutter/material.dart';
import 'package:flutter_localizations/flutter_localizations.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/routing/app_router.dart';
import 'package:sahool_app/core/theme/app_theme.dart';
import 'package:sahool_app/features/documents/documents_routes.dart';
import 'package:sahool_app/features/master_data/master_data_routes.dart';
import 'package:sahool_app/features/more/presentation/more_screen.dart';
import 'package:sahool_app/features/operations_hub/presentation/operations_hub_screen.dart';
import 'package:sahool_app/services/auth_service.dart';

import 'fake_http.dart';

void main() {
  for (final role in ['worker', 'viewer', 'platform_admin', null]) {
    testWidgets('record menu and authenticated requests for $role', (t) async {
      FlutterSecureStorage.setMockInitialValues({});
      final token = fakeJwt(const Duration(minutes: 10));
      final auth = AuthService.instance;
      await auth.saveToken(
        token,
        profile: {'user_id': 'u', 'tenant_id': 'farm', 'role': role},
      );
      final adapter = FakeAdapter((o) async => const FakeReply(200, []));
      final dio = ApiClient.instance.dio;
      final original = dio.httpClientAdapter;
      dio.httpClientAdapter = adapter;
      addTearDown(() async {
        dio.httpClientAdapter = original;
        await auth.clearAuth();
      });
      final router = AppRouter(features: [documentsFeature, masterDataFeature]);
      await t.pumpWidget(
        MaterialApp(
          theme: AppTheme.light,
          locale: const Locale('ar'),
          supportedLocales: const [Locale('ar')],
          localizationsDelegates: GlobalMaterialLocalizations.delegates,
          onGenerateRoute: router.onGenerateRoute,
          home: MoreScreen(router: router),
        ),
      );
      await t.pumpAndSettle();
      final hub = hubGroupsFor(
        router,
        router.role,
      ).expand((group) => group.value).map((route) => route.path);
      final reader = role == 'worker' || role == 'viewer';
      for (final path in ['/documents', '/master-data']) {
        final item = find.byKey(ValueKey('more:$path'));
        if (!reader) {
          expect(item, findsNothing);
          expect(hub, isNot(contains(path)));
          continue;
        }
        expect(hub, contains(path));
        await t.tap(item);
        await t.pumpAndSettle();
        expect(find.text('للقراءة فقط'), findsOneWidget);
        expect(find.text('إضافة عنصر'), findsNothing);
        expect(find.text('تسجيل وثيقة'), findsNothing);
        final request = adapter.to('/api/v1$path').single;
        expect(request.method, 'GET');
        expect(request.headers['Authorization'] == 'Bearer $token', isTrue);
        // pageBack() looks for an English tooltip even in an Arabic locale.
        await t.tap(find.byType(BackButton));
        await t.pumpAndSettle();
      }
      expect(adapter.requests.length, reader ? 2 : 0);
    });
  }
}
