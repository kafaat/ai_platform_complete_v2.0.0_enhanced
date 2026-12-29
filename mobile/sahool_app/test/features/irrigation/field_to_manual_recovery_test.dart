import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/irrigation/data/irrigation_api.dart';
import 'package:sahool_app/features/irrigation/data/manual_recovery.dart';
import 'package:sahool_app/features/irrigation/presentation/ledger/manual_acknowledgements.dart';
import 'package:sahool_app/features/offline_sync/data/operation_ledger.dart';

import '../../core/fake_http.dart';
import '../offline_sync/operation_test_support.dart';

void main() {
  late MemoryTokenStore tokens;
  late IrrigationApi api;
  late String farm;
  late bool lost, enabled, manage;
  final disk = <String, String>{};
  final keys = <String>[];
  OperationLedger reopen() =>
      ledgerFor(tokens, MemoryOperationStore(disk), lookup: (id) async => true);
  Future<ManualRecovery> open() => ManualRecovery.open(api, reopen(), 'f');
  setUp(() {
    disk.clear();
    keys.clear();
    farm = 'farm1';
    enabled = true;
    manage = true;
    lost = false;
    tokens = MemoryTokenStore(accessToken: jwtFor('owner'));
    api = IrrigationApi(
      testClient(
        FakeAdapter((options) async {
          if (options.path == '/api/v1/fields/f' &&
              options.queryParameters['view'] == 'integrations') {
            return FakeReply(200, {
              'tenant_id': 't1',
              'farm_id': farm,
              'field_id': 'f',
              'links': {'manual': enabled},
              'can_confirm_manual': manage,
            });
          }
          if (options.path == IrrigationApi.manualPath &&
              options.queryParameters['field_id'] == 'f') {
            return const FakeReply(200, [
              {
                'execution_id': 'e1',
                'season_id': 's',
                'field_id': 'f',
                'state': 'stopped',
                'started_at': '2026-10-09T03:00:00Z',
                'stopped_at': '2026-10-09T04:00:00Z',
              },
            ]);
          }
          if (options.method == 'POST' &&
              options.path == '${IrrigationApi.manualPath}/e1/confirm') {
            keys.add(
              options.headers.entries
                  .singleWhere((e) => e.key.toLowerCase() == 'idempotency-key')
                  .value
                  .toString(),
            );
            if (lost)
              return const FakeReply.fail(DioExceptionType.receiveTimeout);
            return FakeReply(200, {
              'execution_id': 'e1',
              'as_applied_digest': 'a' * 64,
            });
          }
          throw StateError(options.path);
        }),
        tokens,
      ),
    );
  });
  test(
    'lost receipt stays scoped through restart, sign-out and farm changes',
    () async {
      final access = await open();
      final row = (await access.records()).single;
      expect(
        () => access.measured(row, 20, 10, 1, 0, ''),
        throwsFormatException,
      );
      final op = access.operation('e1');
      lost = true;
      expect(
        await op.submit(access.measured(row, 10, 20, 1, 0, '')),
        isA<CreateUnconfirmed>(),
      );
      expect(disk, hasLength(1));
      final sent = keys.length;
      expect(sent, greaterThan(0));
      tokens.accessToken = null;
      await expectLater(open(), throwsStateError);
      tokens.accessToken = jwtFor('other');
      expect(await op.recover(), isA<CreateNotSaved>());
      expect(await (await open()).operation('e1').restore(), isNull);
      tokens.accessToken = jwtFor('owner');
      farm = 'farm2';
      expect(await (await open()).operation('e1').restore(), isNull);
      farm = 'farm1';
      final restored = (await open()).operation('e1');
      expect(await restored.restore(), isA<CreateUnconfirmed>());
      expect(keys, hasLength(sent));
      lost = false;
      final response = await restored.recover();
      expect(response, isA<CreateConfirmed>());
      expect((response as CreateConfirmed).result['execution_id'], 'e1');
      expect(keys.toSet(), hasLength(1));
      expect(keys.length, greaterThan(sent));
      expect(disk, isEmpty);
    },
  );
  testWidgets('field settings gate measured acknowledgement', (tester) async {
    enabled = false;
    await tester.pumpWidget(
      MaterialApp(
        home: ManualAcknowledgements(api: api, ledger: reopen(), field: 'f'),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('e1'), findsNothing);
    enabled = true;
    await tester.tap(find.byIcon(Icons.refresh));
    await tester.pumpAndSettle();
    await tester.tap(find.text('e1'));
    await tester.pumpAndSettle();
    for (final e in ['١٠', '٢٠', '١٠٠', '٠'].asMap().entries) {
      await tester.enterText(find.byType(TextField).at(e.key), e.value);
    }
    final action = find.text('إقرار القراءة المقاسة');
    await tester.ensureVisible(action);
    await tester.tap(action);
    await tester.pumpAndSettle();
    expect(keys, hasLength(1));
    expect(find.textContaining('حُفظ الإقرار'), findsOneWidget);
  });
  testWidgets(
    'manual records remain visible after write permission is removed',
    (tester) async {
      await tester.pumpWidget(
        MaterialApp(
          home: ManualAcknowledgements(api: api, ledger: reopen(), field: 'f'),
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text('e1'));
      await tester.pumpAndSettle();
      expect(find.byType(FilledButton), findsOneWidget);
      manage = false;
      await tester.tap(find.byIcon(Icons.refresh));
      await tester.pumpAndSettle();
      expect(find.text('e1'), findsOneWidget);
      expect(find.textContaining('للقراءة فقط'), findsOneWidget);
      expect(find.byType(FilledButton), findsNothing);
      expect(keys, isEmpty);
    },
  );
}
