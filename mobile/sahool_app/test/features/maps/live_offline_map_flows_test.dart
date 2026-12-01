import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_map/flutter_map.dart';
import 'package:flutter_map_mbtiles/flutter_map_mbtiles.dart';
import 'package:flutter_map_pmtiles/flutter_map_pmtiles.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:latlong2/latlong.dart';
import 'package:mbtiles/mbtiles.dart';
import 'package:sahool_app/features/maps/data/offline_pack_store.dart';
import 'package:sahool_app/features/maps/data/offline_tiles.dart';
import 'package:sahool_app/features/maps/draw/boundary_step.dart';
import 'package:sahool_app/features/maps/draw/draw_controller.dart';
import 'package:sahool_app/features/maps/presentation/offline_packs_cubit.dart';
import 'package:sahool_app/features/maps/presentation/offline_packs_screen.dart';
import 'package:sahool_app/features/maps/presentation/widgets/map_tile_source.dart';
import 'package:sahool_app/features/scouting/data/scouting_models.dart';
import 'package:sahool_app/features/scouting/presentation/pins_map.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:shared_preferences_platform_interface/shared_preferences_platform_interface.dart';

import 'map_test_harness.dart';

const _center = LatLng(15.35, 44.2);
const _field = ScoutingField(id: 'f1', nameAr: 'حقل');
const _pin = ScoutingPin(
  pinId: 'p1',
  fieldId: 'f1',
  lat: 15.35,
  lng: 44.2,
  categoryWire: 'pest',
  severityWire: 'high',
);
const _sourceBadge = ValueKey('map-source-badge');
const _attribution = ValueKey('map-attribution');

// Color pixel to distinguish decoded imagery from a blank/missing tile.
final _raster = base64Decode(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9'
  'HQAAAABJRU5ErkJggg==',
);

String _makePack(
  Directory root,
  String name, {
  bool corruptTiles = false,
  MbTilesBounds? bounds,
  int z = 16,
}) {
  final scale = 1 << z;
  final x = ((_center.longitude + 180) / 360 * scale).floor();
  final rad = _center.latitude * math.pi / 180;
  final y =
      ((1 - math.log(math.tan(rad) + 1 / math.cos(rad)) / math.pi) / 2 * scale)
          .floor();
  final path = '${root.path}/$name';
  final db = MbTiles.create(
    mbtilesPath: path,
    metadata: MbTilesMetadata(
      name: name,
      format: 'png',
      bounds: bounds,
      attributionHtml: '<a href="https://example.test">Fixture imagery</a>',
      minZoom: z.toDouble(),
      maxZoom: z.toDouble(),
    ),
  );
  for (var tx = x - 2; tx <= x + 2; tx++) {
    for (var ty = y - 2; ty <= y + 2; ty++) {
      db.putTile(
        z: z,
        x: tx,
        y: scale - 1 - ty,
        bytes: corruptTiles ? base64Decode('dGlsZQ==') : _raster,
      );
    }
  }
  db.dispose();
  return path;
}

Future<void> _pumpUntil(WidgetTester t, Finder finder) async {
  for (var i = 0; i < 50 && finder.evaluate().isEmpty; i++) {
    await t.runAsync(
      () => Future<void>.delayed(const Duration(milliseconds: 10)),
    );
    await t.pump(const Duration(milliseconds: 20));
    expect(
      find.byWidgetPredicate(
        (w) => w is TileLayer && w.tileProvider is NetworkTileProvider,
      ),
      findsNothing,
      reason: 'map must stay offline while loading a selected pack',
    );
  }
  expect(finder, findsWidgets);
}

Finder _decodedTile(String path) => find.descendant(
  of: find.byKey(ValueKey('offline-pack-$path')),
  matching: find.byWidgetPredicate((w) => w is RawImage && w.image != null),
);

String? _text(WidgetTester t, Key key) => t.widget<Text>(find.byKey(key)).data;

void main() {
  late Directory root;
  late OfflinePackStore store;

  setUp(() {
    root = Directory.systemTemp.createTempSync('sahool_live_maps_');
    SharedPreferences.setMockInitialValues({});
    store = OfflinePackStore(roots: () async => [root]);
  });
  tearDown(() => root.deleteSync(recursive: true));

  testWidgets('activating a pack draws local tiles in the boundary step', (
    t,
  ) async {
    final path = _makePack(root, 'field.mbtiles');
    final controller = DrawController();
    addTearDown(controller.dispose);

    await t.pumpWidget(mapHost(OfflinePacksScreen(store: store)));
    await _pumpUntil(t, find.text('تفعيل'));
    await t.ensureVisible(find.text('تفعيل'));
    await t.tap(find.text('تفعيل'));
    await _pumpUntil(t, find.text('مفعّلة'));
    expect(await t.runAsync(store.activePath), path);

    await t.pumpWidget(
      mapHost(BoundaryStep(controller: controller, initialCenter: _center)),
    );
    expect(find.byType(TileLayer), findsNothing, reason: 'pack resolving');
    await _pumpUntil(t, _decodedTile(path));

    final tile = t.widget<TileLayer>(find.byType(TileLayer));
    expect(tile.tileProvider, isA<MbTilesTileProvider>());
    expect(_text(t, _sourceBadge), 'خريطة محفوظة على الجهاز');
    expect(_text(t, _attribution), contains('field.mbtiles'));
    expect(_text(t, _attribution), contains('Fixture imagery'));
    expect(_text(t, _attribution), isNot(contains('Esri')));

    final map = find.byType(FlutterMap);
    final options = t.widget<FlutterMap>(map).options;
    expect(
      InteractiveFlag.hasRotate(options.interactionOptions.flags),
      isFalse,
    );
    await t.tapAt(t.getCenter(map));
    await t.pump(const Duration(milliseconds: 400));
    expect(
      controller.vertices.single.latitude,
      closeTo(_center.latitude, 0.00001),
    );
    expect(
      controller.vertices.single.longitude,
      closeTo(_center.longitude, 0.00001),
    );
    final handle = find.byKey(const ValueKey('draw-vertex-0'));
    expect(t.getSize(handle).width, greaterThanOrEqualTo(48));
    await t.drag(handle, const Offset(60, 0));
    await t.pump();
    expect(
      controller.vertices.single.longitude,
      greaterThan(_center.longitude),
    );
    controller.undo();
    expect(
      controller.vertices.single.longitude,
      closeTo(_center.longitude, 0.00001),
    );
    await t.pumpWidget(const SizedBox());
  });

  testWidgets('scouting previews local tiles and opens the actual pin', (
    t,
  ) async {
    final path = _makePack(root, 'scouting.mbtiles');
    await store.setActive(path);
    ScoutingPin? selected;
    await t.pumpWidget(
      mapHost(
        ScoutingPinsMap(
          pins: const [_pin],
          field: _field,
          onPinTap: (p) => selected = p,
        ),
      ),
    );
    expect(find.byType(TileLayer), findsNothing, reason: 'pack resolving');
    await _pumpUntil(t, _decodedTile(path));

    final tile = t.widget<TileLayer>(find.byType(TileLayer));
    expect(tile.tileProvider, isA<MbTilesTileProvider>());
    expect(_text(t, _attribution), contains('scouting.mbtiles'));
    final marker = t
        .widget<MarkerLayer>(find.byType(MarkerLayer))
        .markers
        .single;
    expect(marker.point, _center);
    await t.tap(find.byTooltip('آفة حشريّة — شديدة'));
    expect(selected, same(_pin));
    await t.pumpWidget(const SizedBox());
  });

  testWidgets(
    'missing selected pack leaves the boundary editable without tiles',
    (t) async {
      await store.setActive('${root.path}/removed.mbtiles');
      final controller = DrawController();
      addTearDown(controller.dispose);
      await t.pumpWidget(
        mapHost(BoundaryStep(controller: controller, initialCenter: _center)),
      );
      await _pumpUntil(t, find.textContaining('ملفّ الحزمة غير موجود'));
      expect(find.byType(TileLayer), findsNothing);
      expect(_text(t, _sourceBadge), contains('غير متاحة'));

      await t.tapAt(t.getCenter(find.byType(FlutterMap)));
      await t.pump(const Duration(milliseconds: 400));
      expect(controller.vertices, hasLength(1));
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets(
    'corrupt selected pack leaves scouting pins available without tiles',
    (t) async {
      final path = '${root.path}/corrupt.pmtiles';
      File(path).writeAsStringSync('invalid archive');
      await store.setActive(path);
      ScoutingPin? selected;
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            onPinTap: (p) => selected = p,
          ),
        ),
      );
      await _pumpUntil(t, find.textContaining('تعذّر فتح الحزمة'));
      expect(find.byType(TileLayer), findsNothing);
      expect(_text(t, _sourceBadge), contains('غير متاحة'));

      await t.tap(find.byTooltip('آفة حشريّة — شديدة'));
      expect(selected, same(_pin));
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets(
    'a readable archive with damaged tiles reports unavailable imagery',
    (t) async {
      final path = _makePack(root, 'bad-tiles.mbtiles', corruptTiles: true);
      await store.setActive(path);
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(pins: const [_pin], field: _field, onPinTap: (_) {}),
        ),
      );
      await _pumpUntil(t, find.text('بعض بلاطات الحزمة غير متاحة'));
      expect(_decodedTile(path), findsNothing);
      expect(
        t.widget<TileLayer>(find.byType(TileLayer)).tileProvider,
        isA<MbTilesTileProvider>(),
      );
      expect(find.byType(MarkerLayer), findsOneWidget);
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets('a viewport outside the archive bounds shows no local coverage', (
    t,
  ) async {
    final path = _makePack(
      root,
      'bounded.mbtiles',
      bounds: const MbTilesBounds(
        left: 43.0,
        bottom: 14.0,
        right: 45.0,
        top: 16.0,
      ),
    );
    await store.setActive(path);
    await t.pumpWidget(
      mapHost(
        ScoutingPinsMap(
          pins: const [_pin],
          field: const ScoutingField(
            id: 'f1',
            nameAr: 'حقل',
            centerLat: 18.0,
            centerLng: 46.0,
          ),
          onPinTap: (_) {},
        ),
      ),
    );
    await _pumpUntil(t, find.text('الحزمة المحفوظة لا تغطّي المنطقة المعروضة'));
    expect(_decodedTile(path), findsNothing);
    final markers = t.widget<MarkerLayer>(find.byType(MarkerLayer)).markers;
    expect(markers.single.point, _center);

    MapController.of(t.element(find.byType(MarkerLayer))).move(_center, 16);
    await _pumpUntil(t, _decodedTile(path));
    await _pumpUntil(t, find.text('خريطة محفوظة على الجهاز'));
    await t.pumpWidget(const SizedBox());
  });

  test('the offline zoom gate follows the tile budget', () {
    const phone = math.Point<double>(400, 700);
    // ~4.3 view tiles: four levels under the native zoom stay within 1024.
    expect(offlinePackGateZoom(8, phone), closeTo(4.05, 0.01));
    // The Yemen overview (~5.4) shows a zoom-8 pack; zoom 7 hides a zoom-16 one.
    expect(5.4, greaterThan(offlinePackGateZoom(8, phone)));
    expect(7.0, lessThan(offlinePackGateZoom(16, phone)));
    // The gate is never lowered: a zoom-24 pack needs ~20.05, above a 19 cap.
    expect(offlinePackGateZoom(24, phone), closeTo(20.05, 0.01));
    // An unlaid-out view never widens the gate past the budget.
    expect(
      offlinePackGateZoom(16, const math.Point<double>(-1, -1)),
      closeTo(11, 0.01),
    );
  });

  test('a mounted pack layer loads nothing below the gate', () async {
    const phone = math.Point<double>(400, 700);
    MapCamera at(double zoom) => MapCamera(
      crs: const Epsg3857(),
      center: _center,
      zoom: zoom,
      rotation: 0,
      nonRotatedSize: phone,
    );
    TileUpdateEvent move(double from, double to) => TileUpdateEvent(
      mapEvent: MapEventMove(
        source: MapEventSource.mapController,
        oldCamera: at(from),
        camera: at(to),
      ),
    );
    final input = StreamController<TileUpdateEvent>();
    final out = <TileUpdateEvent>[];
    final sub = input.stream
        .transform(offlinePackTileUpdates(16))
        .listen(out.add);
    input
      ..add(move(14, 16)) // within budget: load and prune
      ..add(move(16, 7)) // a fit to wider bounds: prune only, no load
      ..add(move(7, 11)); // still below the ~12.05 gate: prune only
    await input.close();
    await sub.cancel();
    expect(out.map((e) => (e.zoom, e.load, e.prune)).toList(), [
      (16.0, true, true),
      (7.0, false, true),
      (11.0, false, true),
    ]);
  });

  testWidgets(
    'a pack finer than the map ceiling is reported and never drawn',
    (t) async {
      // Scouting caps the camera at 19; a zoom-24 pack needs ~20.05.
      final path = _makePack(root, 'too-fine.mbtiles', z: 24);
      await store.setActive(path);
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            packStore: store,
            onPinTap: (_) {},
          ),
        ),
      );
      await _pumpUntil(
        t,
        find.text('الحزمة المحفوظة أدقّ من أقصى تقريب لهذه الخريطة فلا تُعرض'),
      );
      expect(find.byType(TileLayer), findsNothing);
      expect(find.byType(MarkerLayer), findsOneWidget);
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets(
    'a zoom-16 pack without bounds stays unmounted at the first-field zoom',
    (t) async {
      // Below minNativeZoom flutter_map would enumerate every zoom-16 tile of
      // the zoom-7 view; the layer must stay unmounted, offline, and drawable.
      final path = _makePack(root, 'neighbourhood.mbtiles');
      await store.setActive(path);
      final controller = DrawController();
      addTearDown(controller.dispose);
      await t.pumpWidget(
        mapHost(
          BoundaryStep(
            controller: controller,
            initialCenter: _center,
            initialZoom: 7,
          ),
        ),
      );
      await _pumpUntil(t, find.text('قرّب الخريطة لعرض الحزمة المحفوظة'));
      expect(find.byType(TileLayer), findsNothing);
      final gate = find.byKey(ValueKey('offline-pack-zoom-gate-$path'));
      expect(gate, findsOneWidget);

      await t.tapAt(t.getCenter(find.byType(FlutterMap)));
      await t.pump(const Duration(milliseconds: 400));
      expect(controller.vertices, hasLength(1));

      MapController.of(t.element(gate)).move(_center, 16);
      await _pumpUntil(t, _decodedTile(path));
      await _pumpUntil(t, find.text('خريطة محفوظة على الجهاز'));
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets(
    'a mounted pin map follows pack changes and explicit deactivation',
    (t) async {
      final prior = _makePack(root, 'first.mbtiles');
      final replacement = File(
        'packages/pmtiles/test/fixtures/stamen_toner_z3.pmtiles',
      ).copySync('${root.path}/next.pmtiles').path;
      await store.setActive(prior);
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            packStore: store,
            onPinTap: (_) {},
          ),
        ),
      );
      await _pumpUntil(t, _decodedTile(prior));
      final markerLayer = find.byType(MarkerLayer);
      final originalCamera = MapCamera.of(t.element(markerLayer));
      await store.setActive(replacement);
      await t.pump();
      expect(find.byKey(ValueKey('offline-pack-$prior')), findsNothing);
      await _pumpUntil(t, _decodedTile(replacement));
      final local = t.widget<TileLayer>(find.byType(TileLayer));
      expect(local.tileProvider, isA<PmTilesTileProvider>());
      expect(
        MapCamera.of(t.element(markerLayer)).center,
        originalCamera.center,
      );
      expect(MapCamera.of(t.element(markerLayer)).zoom, originalCamera.zoom);

      await store.setActive(null);
      await t.pump();
      expect(
        t.widget<TileLayer>(find.byType(TileLayer)).urlTemplate,
        contains('arcgisonline.com'),
      );
      expect(
        MapCamera.of(t.element(markerLayer)).center,
        originalCamera.center,
      );
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets(
    'a selected pack restored at the same path reopens after a rescan',
    (t) async {
      final path = '${root.path}/restored.mbtiles';
      await store.setActive(path);
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            packStore: store,
            onPinTap: (_) {},
          ),
        ),
      );
      await _pumpUntil(t, find.textContaining('ملفّ الحزمة غير موجود'));
      expect(find.byType(TileLayer), findsNothing);

      await t.runAsync(() async {
        expect(_makePack(root, 'restored.mbtiles'), path);
        final cubit = OfflinePacksCubit(store);
        await cubit.load();
        await cubit.close();
      });
      await _pumpUntil(t, _decodedTile(path));
      await _pumpUntil(t, find.text('خريطة محفوظة على الجهاز'));
      await t.pumpWidget(const SizedBox());
    },
  );

  test(
    'failed file removal keeps the archive selected and emits no map change',
    () async {
      final path = _makePack(root, 'keep.mbtiles');
      final entry = (await store.list()).single;
      await store.setActive(path);
      var changes = 0;
      store.addListener(() => changes++);
      await expectLater(
        IOOverrides.runZoned(
          () => store.delete(entry),
          createFile: (name) => _UndeletableFile(name),
        ),
        throwsA(isA<FileSystemException>()),
      );
      expect(File(path).existsSync(), isTrue);
      expect(await store.activePath(), path);
      expect(changes, 0);
    },
  );

  test(
    'reads keep the committed choice during a failed write and a queued retry',
    () async {
      final path = '${root.path}/first.mbtiles';
      final platform = _FailingPreferences(path);
      SharedPreferencesStorePlatform.instance = platform;
      final secondStore = OfflinePackStore(roots: () async => [root]);
      expect(await store.activePath(), path);
      platform.blockRemoval = Completer<void>();
      final failed = expectLater(store.setActive(null), throwsStateError);
      await platform.removing.future;
      expect(await secondStore.activePath(), path);
      final next = '${root.path}/next.mbtiles';
      final retry = secondStore.setActive(next);
      platform.failReadback = true;
      platform.blockRemoval!.complete();
      await failed;
      await retry;
      expect(await store.activePath(), next);
    },
  );

  for (final throwing in [false, true]) {
    testWidgets(
      'failed preference writes (throwing=$throwing) keep mounted and new maps on committed tiles',
      (t) async {
        final path = _makePack(root, 'keep.mbtiles');
        final next = _makePack(root, 'other.mbtiles');
        final platform = _FailingPreferences(path, throwing: throwing);
        SharedPreferencesStorePlatform.instance = platform;
        Widget map(OfflinePackStore source) => mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            packStore: source,
            onPinTap: (_) {},
          ),
        );
        await t.pumpWidget(map(store));
        await _pumpUntil(t, _decodedTile(path));
        for (final choice in [next, null]) {
          await expectLater(store.setActive(choice), throwsStateError);
          await t.pump();
          expect(_decodedTile(path), findsWidgets);
          expect(
            (await platform
                .getAll())['flutter.${OfflinePackStore.activePackKey}'],
            path,
          );
          await t.pumpWidget(const SizedBox());
          await t.pumpWidget(map(OfflinePackStore(roots: () async => [root])));
          await _pumpUntil(t, _decodedTile(path));
        }
        await t.pumpWidget(const SizedBox());
      },
    );
  }

  testWidgets(
    'a deleted file with an uncleared selection is unavailable until deactivation succeeds',
    (t) async {
      final path = _makePack(root, 'partial.mbtiles');
      final platform = _FailingPreferences(path);
      SharedPreferencesStorePlatform.instance = platform;
      final cubit = OfflinePacksCubit(store);
      addTearDown(cubit.close);
      await t.runAsync(cubit.load);
      await t.pumpWidget(
        mapHost(
          ScoutingPinsMap(
            pins: const [_pin],
            field: _field,
            packStore: store,
            onPinTap: (_) {},
          ),
        ),
      );
      await _pumpUntil(t, _decodedTile(path));
      await t.runAsync(() => cubit.delete(cubit.state.packs.single));
      expect(File(path).existsSync(), isFalse);
      expect(cubit.state.packs, isEmpty);
      expect(cubit.state.activePath, path);
      expect(cubit.state.message, contains('تعذّر إلغاء تفعيلها'));
      await _pumpUntil(t, find.textContaining('ملفّ الحزمة غير موجود'));
      expect(find.byType(TileLayer), findsNothing);
      platform.fail = false;
      await t.runAsync(cubit.deactivate);
      await t.pump();
      expect(cubit.state.activePath, isNull);
      expect(
        t.widget<TileLayer>(find.byType(TileLayer)).tileProvider,
        isA<NetworkTileProvider>(),
      );
      await t.pumpWidget(const SizedBox());
    },
  );

  testWidgets('superseded and disposed opens release each archive once', (
    t,
  ) async {
    final first = _TrackablePack('/maps/first.mbtiles');
    final latest = _TrackablePack('/maps/latest.mbtiles');
    final abandoned = _TrackablePack('/maps/abandoned.mbtiles');
    final reads = {
      for (final pack in [first, latest, abandoned])
        pack.path: Completer<OfflinePackOpenResult>(),
    };
    final requests = MemoryTileProvider();
    Widget host(_TrackablePack pack) => mapHost(
      MapTileSource(
        offlinePackPath: pack.path,
        openPack: (path) => reads[path]!.future,
        tileProviderFactory: () => requests,
        builder: (_, baseLayer, _) =>
            FlutterMap(children: [if (baseLayer != null) baseLayer]),
      ),
    );

    await t.pumpWidget(host(first));
    await t.pumpWidget(host(latest));
    expect(find.byType(TileLayer), findsNothing);
    reads[latest.path]!.complete(OfflinePackOpenResult.ok(latest));
    await t.pump();
    expect(
      t.widget<TileLayer>(find.byType(TileLayer)).tileProvider,
      latest.tileProvider,
    );
    reads[first.path]!.complete(OfflinePackOpenResult.ok(first));
    await t.pump();
    expect(first.disposals, 1);
    expect(latest.disposals, 0);
    expect(
      t.widget<TileLayer>(find.byType(TileLayer)).tileProvider,
      latest.tileProvider,
    );

    await t.pumpWidget(host(abandoned));
    expect(find.byType(TileLayer), findsNothing);
    expect(latest.disposals, 1);
    await t.pumpWidget(const SizedBox());
    reads[abandoned.path]!.complete(OfflinePackOpenResult.ok(abandoned));
    await t.pump();
    expect(abandoned.disposals, 1);
    expect(requests.requests, 0);
    expect(t.takeException(), isNull);
  });
}

class _TrackablePack implements OpenedOfflinePack {
  _TrackablePack(this.path);

  @override
  final String path;
  @override
  final format = OfflinePackFormat.mbtiles;
  @override
  final tileProvider = MemoryTileProvider();
  @override
  final int? minZoom = null;
  @override
  final int? maxZoom = null;
  @override
  final LatLngBounds? bounds = null;
  @override
  final String? attribution = null;

  int disposals = 0;

  @override
  Future<void> dispose() async => disposals++;
}

class _UndeletableFile extends Fake implements File {
  _UndeletableFile(this.path);
  @override
  final String path;
  @override
  Future<bool> exists() async => true;
  @override
  Future<File> delete({bool recursive = false}) async =>
      throw FileSystemException('fixture denies deletion', path);
}

class _FailingPreferences extends InMemorySharedPreferencesStore {
  _FailingPreferences(String path, {this.throwing = false})
    : super.withData({'flutter.${OfflinePackStore.activePackKey}': path});
  final bool throwing;
  bool fail = true;
  bool failReadback = false;
  Completer<void>? blockRemoval;
  final removing = Completer<void>();

  @override
  Future<Map<String, Object>> getAll() {
    if (failReadback) throw StateError('fixture readback unavailable');
    return super.getAll();
  }

  bool _reject() {
    if (throwing) throw StateError('fixture storage unavailable');
    return false;
  }

  @override
  Future<bool> remove(String key) async {
    if (blockRemoval != null) {
      removing.complete();
      await blockRemoval!.future;
      fail = false; // The queued replacement write can now commit.
      return false;
    }
    return fail ? _reject() : super.remove(key);
  }

  @override
  Future<bool> setValue(String valueType, String key, Object value) async =>
      fail ? _reject() : super.setValue(valueType, key, value);
}
