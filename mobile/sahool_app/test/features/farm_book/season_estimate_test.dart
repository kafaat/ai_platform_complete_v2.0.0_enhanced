import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/farm_book/data/farm_book_models.dart';
import 'package:sahool_app/features/farm_book/data/season_estimate.dart';
import 'package:sahool_app/features/farm_book/presentation/season_estimate_dialog.dart';

const entry = FarmBookEntry(
  entryId: 'one',
  entryType: 'expense',
  paymentMethod: 'cash',
  category: 'labor',
  amount: 14,
  currency: 'YER',
  occurredOn: '2026-04-04',
  fieldId: 'f',
  seasonId: 's',
);
const query = SeasonEstimate(
  hectares: 2.5,
  yieldPerHa: 4,
  unitPrice: 300,
  budget: 750,
  fieldId: 'f',
  seasonId: 's',
);

Map<String, dynamic> response({String season = 's', bool included = false}) => {
  'feasibility_digest': 'a' * 64,
  'supported': true,
  'complete': true,
  'expected_revenue': 3000,
  'net_profit': 2250,
  'season_expenses': {
    'field_id': 'f',
    'season_id': season,
    'basis': 'visible_synced_unreversed_book_expenses',
    'included_in_feasibility': included,
    'totals': [
      {'currency': 'USD', 'amount': '12.35', 'entries': 1},
      {'currency': 'YER', 'amount': '240.00', 'entries': 2},
    ],
  },
};

void main() {
  test('requested digest is mandatory on first evaluation', () async {
    await expectLater(
      query.fetch((_, _) async => response()..remove('feasibility_digest')),
      throwsFormatException,
    );
  });

  test(
    'pin requires the same digest and rejects legacy responses on repeat',
    () async {
      final digest = 'a' * 64;
      final valid = {...response(), 'feasibility_digest': digest};
      final estimate = await query.fetch((_, _) async => valid);
      expect(estimate.digest, digest);
      await query.fetch((_, body) async {
        expect(body['expected_feasibility_digest'], digest);
        return valid;
      }, expectedDigest: digest);
      for (final data in [
        response()..remove('feasibility_digest'),
        {...valid, 'feasibility_digest': 'b' * 64},
      ]) {
        await expectLater(
          query.fetch((_, _) async => data, expectedDigest: digest),
          throwsFormatException,
        );
      }
    },
  );

  test('incomplete scope is omitted; explicit zero budget retained', () {
    const unscoped = SeasonEstimate(
      hectares: 1,
      yieldPerHa: 2,
      unitPrice: 3,
      budget: 0,
      fieldId: 'f',
    );
    expect(unscoped.payload(), {
      'include_feasibility_digest': true,
      'area_ha': 1,
      'yield_t_per_ha': 2,
      'price_per_t': 3,
      'total_cost': 0,
    });
  });
  test('rejects stale season and mixed ledger/estimate', () async {
    for (final invalid in [
      response(season: 'other'),
      response(included: true),
    ]) {
      await expectLater(
        query.fetch((_, _) async => invalid),
        throwsFormatException,
      );
    }
  });
  testWidgets('Arabic estimate and posted expenses stay separate', (
    tester,
  ) async {
    var calls = 0;
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: SeasonEstimateDialog(
            entry: entry,
            send: (path, body) async {
              calls++;
              expect(path, '/api/v1/economics/feasibility');
              expect(body, query.payload());
              return response();
            },
          ),
        ),
      ),
    );
    final fields = find.byType(TextField);
    for (final (index, value) in ['٢٫٥', '٤', '٣٠٠', '٧٥٠'].indexed) {
      await tester.enterText(fields.at(index), value);
    }
    await tester.tap(find.text('احسب'));
    await tester.pumpAndSettle();
    expect(calls, 1);
    expect(find.text('12.35 USD'), findsOneWidget);
    expect(find.text('240.00 YER'), findsOneWidget);
    await tester.enterText(fields.first, '٣');
    await tester.pump();
    expect(find.text('12.35 USD'), findsNothing);
  });
}
