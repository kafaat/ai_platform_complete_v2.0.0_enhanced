import 'dart:io';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_localizations/flutter_localizations.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/theme/app_theme.dart';
import 'package:sahool_app/features/crop_season/data/crop_season_api.dart';
import 'package:sahool_app/features/crop_season/data/harvest_api.dart';
import 'package:sahool_app/features/crop_season/data/season_models.dart';
import 'package:sahool_app/features/crop_season/presentation/harvest_screen.dart';
import 'package:sahool_app/features/crop_season/presentation/seasons_screen.dart';

import '../../core/fake_http.dart';
import '../../core/local_commit_server.dart';

const _scope = {'field_id': 'f1', 'season_id': 's1'};
const _path = '/api/v1/fields/f1/seasons/s1/harvest-reconciliation';
const _reviewPath =
    '/api/v1/harvest-lots?field_id=f1&season_id=s1&review=true';
const _lots = '/api/v1/harvest-lots';
const _event = '$_lots/hl_a/custody-events';
const _lot = {
  'harvest_lot_id': 'hl_a',
  'crop': 'wheat',
  'harvest_date': '2024-06-05',
  'quantity_kg': 4000,
  'weighed': true,
  'harvest_events': 1,
  'status': 'harvested',
};
const _sale = {
  'harvest_lot_id': 'hl_a',
  'custody_event_id': 73,
  'quantity_kg': 100,
  'occurred_at': '2024-06-06T09:00:00+00:00',
  'status': 'unpriced',
  'receipt_line': null,
};
const _review = {
  ..._scope,
  'status': 'closed',
  'crops': ['wheat'],
  'sowing_date': '2024-01-01',
  'season_end': '2024-07-01',
  'area_ha': 3,
  'sealed': false,
  'harvested_area_ha': null,
  'ledger_enabled': true,
  'lots': [_lot],
  'sales': [_sale],
};
final _receipt = {
  ..._scope,
  'crop': 'wheat',
  'quantity_kg': 4000,
  'harvested_area_ha': 2,
  'actual_yield_t_ha': 2,
  'harvest_digest': 'a' * 64,
  'replayed': false,
  'posted_sales': [73],
  'reversed_sales': <int>[],
};
MemoryTokenStore tokens() => MemoryTokenStore(
  accessToken: fakeJwt(const Duration(hours: 1)),
  owner: 'u1',
);

HarvestApi api(FakeAdapter a, [MemoryTokenStore? t]) => CropSeasonApi(
  testClient(a, t ?? tokens()),
).harvest(Season.fromJson(_review));

Widget host(Widget child) => MaterialApp(
  theme: AppTheme.light,
  locale: const Locale('ar'),
  supportedLocales: const [Locale('ar'), Locale('en')],
  localizationsDelegates: GlobalMaterialLocalizations.delegates,
  home: child,
);

Future<void> tap(WidgetTester t, String label) async {
  final f = find.text(label);
  await t.ensureVisible(f);
  await t.tap(f);
  await t.pumpAndSettle();
}

Future<void> fill(WidgetTester t, String key, String value) async {
  await t.enterText(find.byKey(ValueKey(key)), value);
  await t.pump();
}

void main() {
  for (final role in [
    'viewer',
    'agronomist',
    'worker',
    'unrecognized',
    'manager',
    'owner',
  ]) {
    testWidgets('closed harvest entry permission for $role', (t) async {
      t.view.physicalSize = const Size(720, 2400);
      t.view.devicePixelRatio = 1;
      addTearDown(t.view.reset);
      final a = FakeAdapter(
        (o) async => switch (o.path) {
          '/api/v1/fields/f1/seasons' => const FakeReply(200, [_review]),
          _reviewPath => const FakeReply(200, _review),
          _ => FakeReply(200, {'available': false, 'crops': []}),
        },
      );
      await t.pumpWidget(
        host(
          CropSeasonScreen(
            fieldId: 'f1',
            role: role,
            api: CropSeasonApi(testClient(a, tokens())),
          ),
        ),
      );
      await t.pumpAndSettle();
      const label = 'تسجيل الحصاد والبيع';
      if (['owner', 'manager'].contains(role)) {
        await tap(t, label);
        expect(a.to(_reviewPath), hasLength(1));
        expect(find.text('دفعة حصاد جديدة'), findsOneWidget);
      } else {
        expect(find.text(label), findsNothing);
        expect(a.to(_reviewPath), isEmpty);
      }
    });
  }

  testWidgets('review before writing and resume at lost weighing response', (
    t,
  ) async {
    var failed = false;
    final a = FakeAdapter((o) async {
      if (o.path == _reviewPath) {
        return FakeReply(200, {..._review, 'lots': [], 'sales': []});
      }
      if (o.path == _lots) {
        return FakeReply(201, {
          ..._scope,
          ..._lot,
          'phi_check': {
            'limitations': ['phi_unknown'],
          },
        });
      }
      if (!failed) {
        failed = true;
        return const FakeReply.fail(DioExceptionType.receiveTimeout);
      }
      return FakeReply(201, {
        ...o.data as Map,
        'custody_event_id': 1,
        'harvest_lot_id': 'hl_a',
      });
    });
    await t.pumpWidget(host(HarvestScreen(api: api(a))));
    await t.pumpAndSettle();
    await tap(t, 'دفعة حصاد جديدة');
    await fill(t, 'day', '2024-06-05');
    await fill(t, 'kg', '٤٠٠٠');
    await fill(t, 'at', '2024-06-05 13:15');
    await tap(t, 'مراجعة العملية');
    expect(a.to(_lots), isEmpty);
    await tap(t, 'تأكيد التسجيل');
    await tap(t, 'إعادة المحاولة بنفس البيانات');
    expect(a.to(_lots).single.data, {
      ..._scope,
      'crop': 'wheat',
      'harvest_date': '2024-06-05',
      'quantity_kg': 4000,
    });
    final events = a.to(_event);
    expect(events, hasLength(2));
    expect(events.first.data, {
      'quantity_kg': 4000,
      'event_type': 'harvest',
      'occurred_at': DateTime(2024, 6, 5, 13, 15).toUtc().toIso8601String(),
    });
    expect(events.first.data, events.last.data);
    final key = events.first.headers['Idempotency-Key'];
    expect(key, isNotEmpty);
    expect(events.last.headers['Idempotency-Key'], key);
    expect(a.to(_lots).single.headers['Idempotency-Key'], isNot(key));
    expect(find.textContaining('فترة الأمان'), findsOneWidget);
  });

  for (final status in ['rejected', 'sold']) {
    testWidgets(
      'no new sale for a $status lot, prior receipts remain visible',
      (t) async {
        final a = FakeAdapter(
          (o) async => FakeReply(200, {
            ..._review,
            'lots': [
              {..._lot, 'status': status},
            ],
          }),
        );
        await t.pumpWidget(host(HarvestScreen(api: api(a))));
        await t.pumpAndSettle();
        expect(find.text('تسجيل بيع'), findsNothing);
        expect(find.textContaining('بيع 73'), findsOneWidget);
        expect(a.to(_event), isEmpty);
      },
    );
  }

  testWidgets('sale custody works without ledger and does not book revenue', (
    t,
  ) async {
    final a = FakeAdapter(
      (o) async => o.path == _reviewPath
          ? FakeReply(200, {..._review, 'ledger_enabled': false})
          : FakeReply(201, {
              ...o.data as Map,
              'custody_event_id': 74,
              'harvest_lot_id': 'hl_a',
            }),
    );
    await t.pumpWidget(host(HarvestScreen(api: api(a))));
    await t.pumpAndSettle();
    expect(find.text('إضافة إيصال'), findsNothing);
    await tap(t, 'تسجيل بيع');
    await fill(t, 'kg', '3900.01');
    await fill(t, 'at', '2024-08-02 12:00');
    await tap(t, 'مراجعة العملية');
    expect(find.textContaining('تتجاوز رصيد'), findsOneWidget);
    await fill(t, 'kg', '١٢٫٥٠');
    await tap(t, 'مراجعة العملية');
    await tap(t, 'تأكيد التسجيل');
    expect(a.to(_reviewPath), isNotEmpty);
    expect(a.to(_path), isEmpty);
    expect(a.to(_event).single.data, {
      'quantity_kg': 12.5,
      'event_type': 'sales',
      'occurred_at': DateTime(2024, 8, 2, 12).toUtc().toIso8601String(),
    });
    expect(find.textContaining('لم يُقيّد إيراد'), findsOneWidget);
  });

  testWidgets('explicit final lot set, area, price and receipt', (t) async {
    t.view.physicalSize = const Size(640, 1350);
    t.view.devicePixelRatio = 1;
    addTearDown(t.view.reset);
    final a = FakeAdapter(
      (o) async => FakeReply(200, o.method == 'GET' ? _review : _receipt),
    );
    await t.pumpWidget(host(HarvestScreen(api: api(a))));
    await t.pumpAndSettle();
    await tap(t, 'إضافة إيصال');
    await fill(t, 'area', '٢');
    await fill(t, 'price', '١٢٫٥');
    await fill(t, 'currency', 'yer');
    await fill(t, 'ref', 'r-5');
    await tap(t, 'مراجعة العملية');
    expect(find.textContaining('التثبيت نهائي'), findsOneWidget);
    expect(a.requests.where((q) => q.method == 'POST'), isEmpty);
    await tap(t, 'تأكيد التسجيل');
    expect(a.to(_path).singleWhere((q) => q.method == 'POST').data, {
      'lot_ids': ['hl_a'],
      'harvested_area_ha': '2',
      'sales': [
        {
          'custody_event_id': 73,
          'receipt_line': 'r-5',
          'unit_price': '12.5',
          'currency': 'YER',
        },
      ],
    });
    expect(find.textContaining('الغلة المثبتة 2 طن'), findsOneWidget);
  });

  for (final reversed in [true, false]) {
    testWidgets(
      'bind correction to reversed receipt or existing manual income $reversed',
      (t) async {
        t.view.physicalSize = const Size(720, 1650);
        t.view.devicePixelRatio = 1;
        addTearDown(t.view.reset);
        final a = FakeAdapter(
          (o) async => FakeReply(
            200,
            o.method == 'GET'
                ? {
                    ..._review,
                    'sealed': true,
                    'harvested_area_ha': 2,
                    'sales': [
                      if (reversed)
                        {..._sale, 'status': 'reversed', 'receipt_line': 'old'}
                      else
                        _sale,
                    ],
                  }
                : {
                    ..._receipt,
                    'economics': {
                      'excluded_currencies': ['USD'],
                      'farm_book': {
                        'excluded': [
                          {
                            'amount': '9000',
                            'currency': 'YER',
                            'category': 'subsidy',
                          },
                        ],
                      },
                    },
                  },
          ),
        );
        await t.pumpWidget(host(HarvestScreen(api: api(a))));
        await t.pumpAndSettle();
        await tap(t, reversed ? 'تصحيح الإيصال' : 'إضافة إيصال');
        if (!reversed) await fill(t, 'manual', 'manual-A');
        await fill(t, 'price', '12');
        await fill(t, 'currency', 'yer');
        await fill(t, 'ref', 'r-6');
        await tap(t, 'مراجعة العملية');
        await tap(t, 'تأكيد التسجيل');
        final data =
            a.to(_path).singleWhere((q) => q.method == 'POST').data as Map;
        expect(data['sales'], [
          {
            'custody_event_id': 73,
            'receipt_line': 'r-6',
            'unit_price': '12',
            'currency': 'YER',
            if (reversed)
              'replaces_receipt_line': 'old'
            else
              'manual_revenue_id': 'manual-A',
          },
        ]);
        expect(find.textContaining('دعم/منحة · 9000 YER'), findsOneWidget);
        expect(find.textContaining('USD'), findsOneWidget);
      },
    );
  }
  test('unassigned lot blocks first seal', () async {
    final a = FakeAdapter(
      (o) async => FakeReply(200, {
        ..._review,
        'unassigned_lots': [
          {'harvest_lot_id': 'orphan'},
        ],
      }),
    );
    final r = await api(a).review();
    expect(r.ready, isFalse);
    expect(r.unassigned, ['orphan']);
  });

  test('stale account response cannot start weighing', () async {
    final token = tokens();
    final a = FakeAdapter((o) async {
      if (o.method == 'GET') return const FakeReply(200, _review);
      token.switchOwner('u2');
      return FakeReply(201, {..._scope, ..._lot, 'harvest_lot_id': 'hl_b'});
    });
    final review = await api(a, token).review();
    final op = review.custody(
      weight: '4000',
      date: '2024-06-05',
      time: '2024-06-05 10:00',
    );
    await expectLater(op.submit(), throwsA(isA<FormatException>()));
    await expectLater(op.submit(), throwsA(isA<FormatException>()));
    expect(a.to(_lots), hasLength(1));
    expect(a.to(_event), isEmpty);
  });

  test(
    'reject mixed scope, duplicate lots, invalid numbers and out of season dates',
    () async {
      for (final bad in [
        {'field_id': 'f2'},
        {'season_id': 's2'},
        {
          'crops': ['rice'],
        },
        {
          'lots': [_lot, _lot],
        },
      ]) {
        final a = FakeAdapter(
          (o) async => FakeReply(200, {..._review, ...bad}),
        );
        await expectLater(api(a).review(), throwsA(isA<FormatException>()));
      }
      final a = FakeAdapter((o) async => const FakeReply(200, _review));
      final r = await api(a).review();
      for (final kg in ['0', '١,٥', '-1', '1.345', 'Infinity', 'NaN']) {
        expect(
          () => r.custody(
            weight: kg,
            date: '2024-06-01',
            time: '2024-06-01 09:00',
          ),
          throwsFormatException,
        );
      }
      for (final date in ['2023-12-01', '2024-02-31', '2024-07-02']) {
        expect(
          () => r.custody(weight: '3', date: date, time: '2024-08-02 09:00'),
          throwsFormatException,
        );
      }
      expect(() => r.reconcile(harvestedArea: '3.1'), throwsFormatException);
      expect(a.requests, hasLength(1));
    },
  );

  test(
    'resume missing weight without creating lot, reject wrong custody',
    () async {
      final a = FakeAdapter(
        (o) async => o.method == 'GET'
            ? FakeReply(200, {
                ..._review,
                'lots': [
                  {..._lot, 'weighed': false, 'harvest_events': 0},
                ],
                'sales': [],
              })
            : FakeReply(201, {
                ...o.data as Map,
                'custody_event_id': 1,
                'harvest_lot_id': 'other',
              }),
      );
      final r = await api(a).review();
      expect(r.ready, isFalse);
      final op = r.custody(
        weight: '',
        date: '',
        time: '2024-06-06 09:00',
        lot: r.lots.single,
      );
      await expectLater(op.submit(), throwsFormatException);
      expect(a.to(_lots), isEmpty);
      expect(a.to(_event), hasLength(1));
    },
  );

  test(
    'sealed area immutable, reversal does not replenish physical stock',
    () async {
      final a = FakeAdapter(
        (o) async => o.method == 'GET'
            ? FakeReply(200, {
                ..._review,
                'sealed': true,
                'harvested_area_ha': 2,
                'sales': [
                  {..._sale, 'status': 'posted', 'receipt_line': 'A'},
                ],
              })
            : FakeReply(200, {
                ..._receipt,
                'posted_sales': [],
                'reversed_sales': [73],
              }),
      );
      final r = await api(a).review();
      expect(
        () => r.custody(
          weight: '100',
          date: '2024-06-05',
          time: '2024-06-05 09:00',
        ),
        throwsFormatException,
      );
      expect(
        () => r.reconcile(
          harvestedArea: '1',
          sale: r.sales.single,
          reference: 'A',
          reason: 'خطأ',
        ),
        throwsFormatException,
      );
      final op = r.reconcile(
        harvestedArea: '1',
        sale: r.sales.single,
        reference: 'B',
        reason: 'خطأ',
      );
      await op.submit();
      expect(a.requests.last.data, {
        'lot_ids': ['hl_a'],
        'harvested_area_ha': '2',
        'reversals': [
          {
            'custody_event_id': 73,
            'receipt_line': 'B',
            'posted_receipt_line': 'A',
            'reason': 'خطأ',
          },
        ],
      });
      expect(r.remaining(r.lots.single), 3900);
    },
  );

  test('reject server denial and mismatched receipt', () async {
    var blocked = true;
    final a = FakeAdapter(
      (o) async => o.method == 'GET'
          ? const FakeReply(200, _review)
          : blocked
          ? const FakeReply(403)
          : FakeReply(200, {..._receipt, 'season_id': 'other'}),
    );
    final r = await api(a).review();
    final op = r.reconcile(harvestedArea: '2');
    await expectLater(
      op.submit(),
      throwsA(
        isA<ApiException>().having((e) => e.isForbidden, 'forbidden', true),
      ),
    );
    blocked = false;
    await expectLater(op.submit(), throwsFormatException);
  });

  test(
    'real loopback HTTP loses a committed sale response, retry records exactly one event',
    () async {
      final prior = HttpOverrides.current;
      HttpOverrides.global = null;
      addTearDown(() => HttpOverrides.global = prior);
      final server = await LocalCommitServer.start(
        createPath: _event,
        make: (n, body) => {
          ...body,
          'harvest_lot_id': 'hl_a',
          'custody_event_id': 73 + n,
        },
      );
      addTearDown(server.close);
      server.getResponses[_lots] = _review;
      server.plan.add(const CommitThenDrop());
      final api = HarvestApi(
        realClient(server, tokens()),
        Season.fromJson(_review),
      );
      final r = await api.review();
      final sale = r.custody(
        weight: '3.25',
        date: '',
        time: '2024-06-07 10:00',
        sale: true,
        lot: r.lots.single,
      );
      await expectLater(sale.submit(), throwsA(isA<ApiException>()));
      expect(server.resources, hasLength(1));
      expect(await sale.submit(), contains('سُجّل البيع'));
      expect(server.creates, hasLength(2));
      expect(server.creates.first.key, isNotEmpty);
      expect(server.creates.last.key, server.creates.first.key);
      expect(server.creates.last.body, server.creates.first.body);
      expect(server.resources, hasLength(1));
    },
  );

  test(
    'new batch response lost before a retry does not change scope or key',
    () async {
      var failed = false;
      final a = FakeAdapter((o) async {
        if (o.path == _reviewPath) {
          return FakeReply(200, {..._review, 'lots': [], 'sales': []});
        }
        if (!failed) {
          failed = true;
          return const FakeReply.fail(DioExceptionType.receiveTimeout);
        }
        return FakeReply(201, {..._scope, ..._lot, 'season_id': 'changed'});
      });
      final r = await api(a).review();
      final operation = r.custody(
        weight: '4000',
        date: '2024-06-05',
        time: '2024-06-05 10:00',
      );
      await expectLater(operation.submit(), throwsA(isA<ApiException>()));
      await expectLater(operation.submit(), throwsFormatException);
      final requests = a.to(_lots);
      expect(requests, hasLength(2));
      expect(
        requests.last.headers['Idempotency-Key'],
        requests.first.headers['Idempotency-Key'],
      );
      expect(requests.first.data, requests.last.data);
      expect(a.to(_event), isEmpty);
    },
  );
}
