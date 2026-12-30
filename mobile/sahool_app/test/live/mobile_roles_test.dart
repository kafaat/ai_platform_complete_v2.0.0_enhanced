// Opt in via tests_v9/test_live_mobile_role_lab.py. Uses the real ApiClient over
// loopback with a memory token store; no HTTP adapter or canned responses.
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/core/permissions/permissions.dart';
import 'package:sahool_app/features/devices/data/devices_api.dart';
import 'package:sahool_app/features/documents/data/documents_api.dart';
import 'package:sahool_app/features/equipment/data/equipment_api.dart';
import 'package:sahool_app/features/farms/data/farms_api.dart';
import 'package:sahool_app/features/farms/presentation/farm_permissions.dart';
import 'package:sahool_app/features/fields/data/fields_api.dart';
import 'package:sahool_app/features/inventory/data/inventory_api.dart';
import 'package:sahool_app/features/master_data/data/master_data_api.dart';

import '../core/fake_http.dart' show MemoryTokenStore;

void main() {
  final path = Platform.environment['MOBILE_ROLE_LAB'];
  test(
    'role boundaries and tenant isolation via real mobile HTTP',
    () async {
      final fixture = jsonDecode(await File(path!).readAsString()) as Map;
      final url = fixture['url'] as String;
      final uri = Uri.parse(url);
      expect(uri.host, '127.0.0.1');
      expect(uri.scheme, 'http');
      String? farm;
      String? field;
      final errors = <String>[];
      final counts = <String, int>{};
      for (final entry in (fixture['roles'] as Map).entries) {
        final role = entry.key as String;
        final tokens = MemoryTokenStore(
          accessToken: entry.value['access_token'] as String,
          refreshToken: entry.value['refresh_token'] as String,
          owner: role,
        );
        final client = ApiClient(
          baseUrl: url,
          tokens: tokens,
          retryBaseDelay: Duration.zero,
          retryJitterMs: 1,
        );
        final farms = FarmsApi(client);
        final fields = FieldsApi(client);
        final devices = DevicesApi(client);
        final docs = DocumentsApi(client);
        final catalog = MasterDataApi(client);
        final equipment = EquipmentApi(client);
        final inventory = InventoryApi(client);
        final tenant = role != 'other_tenant';
        final canRead = role != 'platform_admin';
        var checks = 0;
        Future<T?> check<T>(
          String operation,
          bool allowed,
          Future<T> Function() call,
        ) async {
          checks++;
          try {
            final result = await call();
            if (allowed) return result;
            errors.add('$role/$operation unexpected grant');
          } on ApiException catch (e) {
            if (allowed || e.statusCode != 403) {
              errors.add('$role/$operation HTTP ${e.statusCode}');
            }
          } catch (e) {
            errors.add('$role/$operation ${e.runtimeType}');
          }
          return null;
        }

        final refreshed = await Future.wait([
          client.refreshAccessToken(),
          client.refreshAccessToken(),
        ]);
        if (refreshed.first == null ||
            refreshed.first != refreshed.last ||
            tokens.refreshToken == entry.value['refresh_token']) {
          errors.add('$role refresh');
        }
        if (tenant) {
          final key = IdempotencyKey.generate();
          Future<Map<String, dynamic>> create() =>
              farms.createFarm({'name': 'mobile farm'}, idempotencyKey: key);
          final created = await check(
            'farm.create',
            canCreateFarm(normalizeRole(role)),
            create,
          );
          if (role == 'owner') {
            farm = created?['farm_id'] as String?;
            final replay = await check('farm.replay', true, create);
            if (farm == null || replay?['farm_id'] != farm) {
              errors.add('farm identity');
            }
          }
          final x = role == 'manager' ? 44.21 : 44.20;
          final saved = await check(
            'field.create',
            canCreateField(role),
            () => fields.createField(
              name: 'mobile $role',
              farmId: farm,
              crop: 'wheat',
              geometry: {
                'type': 'Polygon',
                'coordinates': [
                  [
                    [x, 15.35],
                    [x + .002, 15.35],
                    [x + .002, 15.352],
                    [x, 15.352],
                    [x, 15.35],
                  ],
                ],
              },
              idempotencyKey: IdempotencyKey.generate(),
            ),
          );
          if (role == 'owner') {
            field = saved?['field_id'] as String?;
            if (field == null) errors.add('field identity');
          }
          await check(
            'document.create',
            canRegisterDocument(role),
            () => docs.createDocument({
              'title': 'report $role',
              'category': 'report',
              'field_id': field,
            }, idempotencyKey: IdempotencyKey.generate()),
          );
          await check(
            'master.create',
            canAddMasterData(role),
            () => catalog.createMasterDataEntry({
              'code': 'mobile-$role',
              'category': 'crop',
              'name_ar': 'محصول تجريبي',
            }, idempotencyKey: IdempotencyKey.generate()),
          );
          await check(
            'equipment.create',
            canManage(role),
            () => equipment.createEquipment({
              'name': 'test $role',
              'type': 'tractor',
            }, idempotencyKey: IdempotencyKey.generate()),
          );
          await check(
            'inventory.create',
            canManage(role),
            () => inventory.createInventoryItem({
              'name': 'seed $role',
              'category': 'seed',
            }, idempotencyKey: IdempotencyKey.generate()),
          );
          await check(
            'device.create',
            canManage(role),
            () => devices.registerDevice({
              'name': 'probe $role',
              'type': 'weather_station',
              'field_id': field,
            }, idempotencyKey: IdempotencyKey.generate()),
          );
        }
        final lists = {
          'farms': farms.listFarms,
          'fields': fields.listFields,
          'devices': devices.listDevices,
          'inventory': inventory.getInventoryItems,
          'equipment': equipment.getEquipment,
          'documents': () => docs.listDocuments(),
          'master': () => catalog.getMasterData('crop'),
        };
        for (final resource in lists.entries) {
          final rows = await check(resource.key, canRead, resource.value);
          if (rows != null && tenant != rows.isNotEmpty) {
            errors.add('$role/${resource.key} visibility');
          }
        }
        if (field != null) {
          final history = await check(
            'history',
            canRead,
            () => client.get('/api/v1/fields/$field/history'),
          );
          if (canRead &&
              (history is! Map ||
                  history['error'] != null ||
                  (history['events'] as List).isNotEmpty != tenant)) {
            errors.add('$role/history visibility');
          }
        }
        if (!tenant && field != null) {
          try {
            await fields.getField(field);
            errors.add('cross-tenant field returned');
          } on ApiException catch (e) {
            if (e.statusCode != 404) {
              errors.add('cross-tenant HTTP ${e.statusCode}');
            }
          }
        }
        if (tokens.clears != 0) errors.add('$role lost session');
        // Only the synthetic role and a count. Never emit credentials.
        counts[role] = checks;
      }
      final report = File.fromUri(File(path).parent.uri.resolve('report.json'));
      await report.writeAsString(
        jsonEncode({'checks': counts, 'errors': errors}),
      );
      expect(errors, isEmpty);
    },
    skip: path == null,
    timeout: const Timeout(Duration(minutes: 3)),
  );
}
