import 'dart:async';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:qr_flutter/qr_flutter.dart';
import 'package:sahool_app/features/realtime/device_lease_api.dart';
import 'package:sahool_app/features/realtime/device_lease_screen.dart';

const device = 'aa:bb:cc:dd:ee:ff';
const client = '00000000-0000-4000-8000-000000000001';
const id = '0123456789abcdef0123456789abcdef';
const root = '/api/v1/realtime/xiaozhi/leases';
final secret = 'x' * 43;

class Harness {
  Harness() {
    final dio = Dio(BaseOptions(baseUrl: 'https://farm.example'));
    dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (req, handler) async {
          calls.add(req);
          final create = req.method == 'POST';
          if (create) await delay?.future;
          final status = create ? created : deleted;
          final response = Response<Map<String, dynamic>>(
            requestOptions: req,
            statusCode: status,
            data: create ? result : {'session_id': id, 'status': 'CLOSED'},
          );
          if (status >= 300) {
            handler.reject(
              DioException.badResponse(
                statusCode: status,
                requestOptions: req,
                response: response,
              ),
            );
          } else {
            handler.resolve(response);
          }
        },
      ),
    );
    api = DeviceLeaseApi(
      dio: dio,
      now: () => now,
      accessToken: () async => 'user-${session.value}',
    );
  }
  final calls = <RequestOptions>[];
  final session = ValueNotifier(1);
  late final DeviceLeaseApi api;
  int created = 201, deleted = 200;
  DateTime now = DateTime.fromMillisecondsSinceEpoch(1000000);
  Completer<void>? delay;
  final result = <String, dynamic>{
    'token': secret,
    'session_id': id,
    'device_id': device,
    'client_id': client,
    'expires_at': 1030.3,
    'voice_read_only': true,
    'reconnect_requires_new_lease': true,
    'websocket': {
      'url': 'wss://farm.example/xiaozhi/v1/',
      'version': 1,
      'token': secret,
    },
  };

  Future<DeviceLease> enroll({bool voice = true, String mac = device}) =>
      api.create(
        fieldId: 'field-a',
        device: mac,
        client: client,
        consent: true,
        voiceConsent: voice,
        current: () => session.value == 1,
      );

  Widget page([String field = 'field-a']) => MaterialApp(
    home: DeviceLeaseScreen(
      fieldId: field,
      api: api,
      session: session,
      now: () => now,
    ),
  );

  Future<void> submit(WidgetTester tester) async {
    await tester.pumpWidget(page());
    expect(calls, isEmpty);
    await tester.enterText(find.byType(TextField).first, device);
    await tester.enterText(find.byType(TextField).last, client);
    await tester.tap(find.byType(CheckboxListTile).first);
    await tester.pump(const Duration(milliseconds: 50));
    expect(
      tester.widget<FilledButton>(find.byType(FilledButton)).onPressed,
      isNull,
    );
    await tester.tap(find.byType(CheckboxListTile).last);
    await tester.pump(const Duration(milliseconds: 50));
    await tester.tap(find.byType(FilledButton));
    await tester.tap(find.byType(FilledButton));
    await tester.pump(const Duration(milliseconds: 50));
    expect(calls.length, 1);
  }
}

void main() {
  test('guard origin, device, consent and session before sending', () async {
    for (final base in [
      'http://farm.example',
      'https://user@farm.example',
      'https://farm.example/?q=1',
    ]) {
      expect(
        () => DeviceLeaseApi(
          dio: Dio(BaseOptions(baseUrl: base)),
          accessToken: () async => 'user',
        ),
        throwsA(LeaseFailure.invalid),
      );
    }
    final h = Harness();
    await expectLater(h.enroll(voice: false), throwsA(LeaseFailure.consent));
    await expectLater(h.enroll(mac: 'bad'), throwsA(LeaseFailure.invalid));
    await expectLater(
      h.api.close('../', current: () => true),
      throwsA(LeaseFailure.invalid),
    );
    h.session.value++;
    await expectLater(h.enroll(), throwsA(LeaseFailure.denied));
    expect(h.calls, isEmpty);
  });

  test(
    'one POST, correlated owner DELETE and no redirects or device token sent to HTTP',
    () async {
      final h = Harness();
      final lease = await h.enroll();
      expect(lease.id, id);
      expect(lease.token, secret);
      expect(lease.toString(), isNot(contains(secret)));
      expect(await h.api.close(lease.id, current: () => true), isTrue);
      expect(h.calls.map((c) => '${c.method} ${c.path}'), [
        'POST $root',
        'DELETE $root/$id',
      ]);
      expect(h.calls.first.data, {
        'field_id': 'field-a',
        'device_id': device,
        'client_id': client,
        'consent': true,
        'voice_consent': true,
      });
      for (final req in h.calls) {
        expect(req.followRedirects, isFalse);
        expect(req.headers['Authorization'], 'Bearer user-1');
        expect(req.headers['Cache-Control'], 'no-store');
        expect(req.uri.query, isEmpty);
      }
    },
  );

  for (final mutation in <String, dynamic>{
    'device_id': 'ab:bb:cc:dd:ee:ff',
    'expires_at': 1306,
    'client_id': 'other',
    'voice_read_only': false,
    'token': 'bad',
    'reconnect_requires_new_lease': false,
    'websocket': {
      'token': secret,
      'url': 'wss://foreign.example/xiaozhi/v1/',
      'version': 1,
    },
  }.entries) {
    test('reject and revoke inconsistent ${mutation.key}', () async {
      final h = Harness();
      h.result[mutation.key] = mutation.value;
      await expectLater(h.enroll(), throwsA(LeaseFailure.uncertain));
      expect(h.calls.last.path, '$root/$id');
    });
  }
  testWidgets(
    'secret hidden by default, unavailable is distinct from successful revocation',
    (tester) async {
      final h = Harness()..deleted = 404;
      await h.submit(tester);
      expect(find.text(secret), findsNothing);
      await tester.tap(find.text('عرض رمز الجهاز'));
      await tester.pump(const Duration(milliseconds: 50));
      expect(find.byType(QrImageView), findsOneWidget);
      expect(find.text(secret), findsOneWidget);
      await tester.ensureVisible(find.text('إلغاء الحجز'));
      await tester.tap(find.text('إلغاء الحجز'));
      await tester.pump(const Duration(milliseconds: 50));
      expect(find.text(secret), findsNothing);
      expect(find.text('الحجز غير متاح.'), findsOneWidget);
      expect(h.calls.length, 2);
    },
  );

  testWidgets(
    'lost DELETE does not claim success and offers retry without exposing secret',
    (tester) async {
      final h = Harness()..deleted = 503;
      await h.submit(tester);
      await tester.tap(find.text('إلغاء الحجز'));
      await tester.pump(const Duration(milliseconds: 50));
      expect(find.textContaining('لم يتأكد الإلغاء'), findsOneWidget);
      expect(find.text('عرض رمز الجهاز'), findsNothing);
      h.deleted = 200;
      await tester.tap(find.text('إلغاء الحجز'));
      await tester.pump(const Duration(milliseconds: 50));
      expect(find.text('أُلغي الحجز.'), findsOneWidget);
      expect(h.calls.length, 3);
    },
  );

  testWidgets('late create cleaned up only by originating account', (
    tester,
  ) async {
    final h = Harness()..delay = Completer();
    await h.submit(tester);
    h.session.value++;
    h.delay!.complete();
    await tester.pump(const Duration(milliseconds: 50));
    expect(h.calls.last.method, 'DELETE');
    expect(h.calls.last.headers['Authorization'], 'Bearer user-1');
    expect(find.text('عرض رمز الجهاز'), findsNothing);
  });
  testWidgets('expired lease removed and never automatically renewed', (
    tester,
  ) async {
    final h = Harness();
    await h.submit(tester);
    h.now = h.now.add(const Duration(seconds: 32));
    await tester.pump(const Duration(seconds: 1));
    expect(find.textContaining('انتهت مهلة'), findsOneWidget);
    expect(find.text('عرض رمز الجهاز'), findsNothing);
    expect(h.calls.length, 1);
  });
  testWidgets('account change removes an already visible device token', (
    tester,
  ) async {
    final h = Harness();
    await h.submit(tester);
    await tester.tap(find.text('عرض رمز الجهاز'));
    await tester.pump(const Duration(milliseconds: 50));
    h.session.value++;
    await tester.pump(const Duration(milliseconds: 50));
    expect(find.text(secret), findsNothing);
    expect(h.calls.map((r) => r.method), ['POST', 'DELETE']);
    expect(h.calls.last.headers['Authorization'], 'Bearer user-1');
    expect(
      h.calls.where((r) => r.headers['Authorization'] == 'Bearer user-2'),
      isEmpty,
    );
  });
  testWidgets('leaving the field releases the old lease', (tester) async {
    final h = Harness();
    await h.submit(tester);
    await tester.pumpWidget(h.page('field-b'));
    await tester.pump(const Duration(milliseconds: 50));
    expect(h.calls.last.path, '$root/$id');
    expect(find.text(secret), findsNothing);
    expect(
      tester.widget<TextField>(find.byType(TextField).first).controller!.text,
      isEmpty,
    );
  });
  testWidgets('no retries on active lease conflict', (tester) async {
    final h = Harness()..created = 409;
    await h.submit(tester);
    expect(find.textContaining('يوجد حجز قائم'), findsOneWidget);
    expect(h.calls.length, 1);
  });

  testWidgets(
    'background transitions send one revocation and wipe disclosure',
    (tester) async {
      final h = Harness();
      await h.submit(tester);
      await tester.tap(find.text('عرض رمز الجهاز'));
      await tester.pump(const Duration(milliseconds: 50));
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await tester.pump(const Duration(milliseconds: 50));
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pump(const Duration(milliseconds: 50));
      expect(h.calls.map((c) => c.method), ['POST', 'DELETE']);
      expect(find.text(secret), findsNothing);
      expect(find.byType(QrImageView), findsNothing);
    },
  );

  testWidgets('back navigation releases the current user’s lease', (
    tester,
  ) async {
    final h = Harness();
    await h.submit(tester);
    await tester.pumpWidget(const SizedBox());
    await tester.pump(const Duration(milliseconds: 50));
    expect(h.calls.map((c) => c.method), ['POST', 'DELETE']);
  });
}
