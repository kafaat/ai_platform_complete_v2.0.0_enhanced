// Tile selection shared by the field map, boundary editor and scouting.
import 'dart:async';
import 'dart:io';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_map/flutter_map.dart';
import 'package:sahool_app/core/theme/sahool_tokens.dart';
import 'package:sahool_app/core/theme/tokens.dart';

import '../../data/basemaps.dart';
import '../../data/offline_pack_store.dart';
import '../../data/offline_tiles.dart';
import 'map_attribution.dart';

/// User-Agent for network tile requests (OSM/CARTO policy).
const kTileUserAgentPackage = 'ye.sahool.app';

/// Most native tiles an offline pack layer may cover in one view.
///
/// Below its minimum native zoom flutter_map requests every tile of the view at
/// that native zoom, whatever the archive holds: a zoom-16 pack seen at zoom 7
/// is ~4^9 times the visible tiles. Past this budget the layer stays unmounted
/// and the badge asks for a closer view; the network is never substituted.
const kOfflinePackTileBudget = 1024;

/// The lowest camera zoom at which [packMinZoom]'s tiles fit the budget for a
/// view of [viewSize] logical pixels.
///
/// The gate is never lowered to make a pack reachable: a pack whose gate lies
/// above the map's own zoom ceiling is reported as too fine for that map
/// instead of being drawn over budget.
double offlinePackGateZoom(int packMinZoom, math.Point<double> viewSize) {
  final viewTiles = math.max(1.0, (viewSize.x / 256) * (viewSize.y / 256));
  // Each zoom level below the native one multiplies the tile count by four.
  final levels = math.log(kOfflinePackTileBudget / viewTiles) / math.ln2 / 2;
  return packMinZoom.toDouble() - math.max(0.0, levels);
}

/// Drops tile loads whose camera zoom is below the pack's budget gate.
///
/// flutter_map 7 compares `TileLayer.minZoom` with the zoom already clamped to
/// `minNativeZoom`, so `minZoom` cannot refuse these loads. A camera event the
/// mounted layer handles before its builder unmounts it (a zoom-out, a fit to
/// wider bounds) would otherwise enumerate the whole view at the native zoom.
/// Pruning still runs, so tiles that left the view are released.
TileUpdateTransformer offlinePackTileUpdates(int packMinZoom) =>
    TileUpdateTransformer.fromHandlers(
      handleData: (event, sink) {
        if (event.wasTriggeredByTap()) return;
        final gate = offlinePackGateZoom(
          packMinZoom,
          event.camera.nonRotatedSize,
        );
        if (event.zoom < gate) {
          if (event.prune) sink.add(event.pruneOnly());
          return;
        }
        sink.add(event);
      },
    );

/// Owns the base tile source. The caller retains its map camera and vector layers.
class MapTileSource extends StatefulWidget {
  const MapTileSource({
    super.key,
    required this.builder,
    this.basemap = Basemaps.satellite,
    this.showTiles = true,
    this.showOnlineBadge = false,
    this.offlinePackPath,
    this.packStore,
    this.openPack = openOfflinePack,
    this.tileProviderFactory,
    this.onlineAttributions,
    this.extraAttributions = const [],
  }) : assert(offlinePackPath == null || packStore == null);

  /// `online` controls network-only supplemental layers and actions.
  final Widget Function(BuildContext context, Widget? baseLayer, bool online)
  builder;
  final Basemap basemap;
  final bool showTiles;
  final bool showOnlineBadge;

  /// Device filesystem path, or a store whose active selection should be followed.
  final String? offlinePackPath;
  final OfflinePackStore? packStore;
  final OfflinePackOpener openPack;
  final TileProvider Function()? tileProviderFactory;

  final List<String>? onlineAttributions;
  final List<String> extraAttributions;

  @override
  State<MapTileSource> createState() => _MapTileSourceState();
}

class _MapTileSourceState extends State<MapTileSource> {
  int _generation = 0;
  bool _loading = false;
  bool _tileUnavailable = false;
  bool _outsidePackBounds = false;
  bool _belowPackZoom = false;
  bool _packTooFine = false;
  OpenedOfflinePack? _pack;
  String? _error;

  bool get _online =>
      widget.showTiles && !_loading && _pack == null && _error == null;

  @override
  void initState() {
    super.initState();
    widget.packStore?.addListener(_onSelectionChanged);
    _reload();
  }

  @override
  void didUpdateWidget(MapTileSource oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.packStore != oldWidget.packStore) {
      oldWidget.packStore?.removeListener(_onSelectionChanged);
      widget.packStore?.addListener(_onSelectionChanged);
    }
    if (widget.packStore != oldWidget.packStore ||
        widget.offlinePackPath != oldWidget.offlinePackPath ||
        widget.showTiles != oldWidget.showTiles) {
      _reload();
    }
  }

  void _onSelectionChanged() => setState(_reload);

  void _reload() {
    final generation = ++_generation;
    final previous = _pack;
    _pack = null;
    _error = null;
    _tileUnavailable = false;
    _outsidePackBounds = false;
    _belowPackZoom = false;
    _packTooFine = false;
    if (previous != null) {
      // Let FlutterMap detach its tile listeners before closing the archive.
      WidgetsBinding.instance.addPostFrameCallback((_) {
        unawaited(previous.dispose());
      });
    }
    final path = widget.offlinePackPath;
    final store = widget.packStore;
    _loading = widget.showTiles && (path != null || store != null);
    if (_loading) unawaited(_resolve(generation, path, store, widget.openPack));
  }

  bool _isCurrent(int generation) => mounted && generation == _generation;

  Future<void> _resolve(
    int generation,
    String? explicitPath,
    OfflinePackStore? store,
    OfflinePackOpener openPack,
  ) async {
    OfflinePackOpenResult? result;
    String? error;
    try {
      final path = explicitPath ?? await store?.activePath();
      if (!_isCurrent(generation)) return;
      if (path != null) result = await openPack(path);
    } catch (_) {
      error = 'تعذّر قراءة اختيار خريطة الأساس';
    }
    if (!_isCurrent(generation)) {
      await result?.pack?.dispose();
      return;
    }
    setState(() {
      _loading = false;
      _pack = result?.pack;
      _error = error ?? result?.error;
    });
  }

  @override
  void dispose() {
    widget.packStore?.removeListener(_onSelectionChanged);
    _generation++;
    unawaited(_pack?.dispose());
    super.dispose();
  }

  Widget? _baseLayer() {
    final pack = _pack;
    if (pack != null) {
      final bounds = pack.bounds;
      final packMinZoom = pack.minZoom;
      return KeyedSubtree(
        key: ObjectKey(pack),
        child: Builder(
          builder: (context) {
            final camera = MapCamera.of(context);
            final gate = packMinZoom == null
                ? null
                : offlinePackGateZoom(packMinZoom, camera.nonRotatedSize);
            final ceiling = MapOptions.of(context).maxZoom;
            final tooFine = gate != null && ceiling != null && gate > ceiling;
            final tooFar = gate != null && camera.zoom < gate;
            final layer = TileLayer(
              key: ValueKey('offline-pack-${pack.path}'),
              tileProvider: pack.tileProvider,
              tileBounds: bounds,
              // Refuses loads below the gate even for an event the layer
              // handles before this builder unmounts it.
              tileUpdateTransformer: packMinZoom == null
                  ? null
                  : offlinePackTileUpdates(packMinZoom),
              minNativeZoom: packMinZoom ?? 0,
              maxNativeZoom: pack.maxZoom ?? 19,
              userAgentPackageName: kTileUserAgentPackage,
              errorTileCallback: (_, _, _) {
                if (mounted && identical(pack, _pack) && !_tileUnavailable) {
                  setState(() => _tileUnavailable = true);
                }
              },
            );
            _reportPackTooFine(pack, tooFine);
            _reportBelowPackZoom(pack, tooFar);
            if (tooFar) {
              _reportOutsideBounds(pack, false);
              return SizedBox.shrink(
                key: ValueKey('offline-pack-zoom-gate-${pack.path}'),
              );
            }
            if (bounds != null) {
              _reportOutsideBounds(
                pack,
                !bounds.isOverlapping(camera.visibleBounds),
              );
            }
            return layer;
          },
        ),
      );
    }
    if (!_online) return null;
    return _NetworkBasemap(
      key: ValueKey(widget.basemap.id),
      basemap: widget.basemap,
      tileProviderFactory: widget.tileProviderFactory,
    );
  }

  void _reportOutsideBounds(OpenedOfflinePack pack, bool outside) {
    if (_outsidePackBounds == outside) return;
    // Outside tileBounds there are no tile requests to report as unavailable.
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted && identical(_pack, pack) && _outsidePackBounds != outside) {
        setState(() => _outsidePackBounds = outside);
      }
    });
  }

  void _reportPackTooFine(OpenedOfflinePack pack, bool tooFine) {
    if (_packTooFine == tooFine) return;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted && identical(_pack, pack) && _packTooFine != tooFine) {
        setState(() => _packTooFine = tooFine);
      }
    });
  }

  void _reportBelowPackZoom(OpenedOfflinePack pack, bool below) {
    if (_belowPackZoom == below) return;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted && identical(_pack, pack) && _belowPackZoom != below) {
        setState(() => _belowPackZoom = below);
      }
    });
  }

  String? get _sourceLabel {
    if (_error case final String error) {
      return 'الخريطة المحفوظة غير متاحة ($error)';
    }
    if (_loading) return 'جارٍ التحقّق من خريطة الأساس…';
    if (_packTooFine) {
      return 'الحزمة المحفوظة أدقّ من أقصى تقريب لهذه الخريطة فلا تُعرض';
    }
    if (_belowPackZoom) return 'قرّب الخريطة لعرض الحزمة المحفوظة';
    if (_outsidePackBounds) return 'الحزمة المحفوظة لا تغطّي المنطقة المعروضة';
    if (_tileUnavailable) return 'بعض بلاطات الحزمة غير متاحة';
    if (_pack != null) return 'خريطة محفوظة على الجهاز';
    return widget.showOnlineBadge && _online ? 'خريطة الشبكة' : null;
  }

  @override
  Widget build(BuildContext context) {
    final online = _online;
    final pack = _pack;
    final source = _sourceLabel;
    return Stack(
      fit: StackFit.expand,
      children: [
        widget.builder(context, _baseLayer(), online),
        if (source != null)
          PositionedDirectional(
            top: SahoolSpacing.sm,
            start: 60,
            end: 60,
            child: Align(
              alignment: AlignmentDirectional.topCenter,
              child: IgnorePointer(
                child: _SourceBadge(
                  text: source,
                  warning:
                      _error != null ||
                      _tileUnavailable ||
                      _outsidePackBounds ||
                      _belowPackZoom ||
                      _packTooFine,
                ),
              ),
            ),
          ),
        PositionedDirectional(
          bottom: SahoolSpacing.xs,
          start: SahoolSpacing.xs,
          child: MapAttribution(
            sources: [
              if (online)
                ...(widget.onlineAttributions ?? [widget.basemap.attribution]),
              if (pack != null)
                'خريطة محفوظة: ${File(pack.path).uri.pathSegments.last}',
              if (pack?.attribution case final String attribution) attribution,
              ...widget.extraAttributions,
            ],
          ),
        ),
      ],
    );
  }
}

class _NetworkBasemap extends StatefulWidget {
  const _NetworkBasemap({
    super.key,
    required this.basemap,
    this.tileProviderFactory,
  });

  final Basemap basemap;
  final TileProvider Function()? tileProviderFactory;

  @override
  State<_NetworkBasemap> createState() => _NetworkBasemapState();
}

class _NetworkBasemapState extends State<_NetworkBasemap> {
  // TileLayer disposes the provider on removal.
  late final _provider =
      widget.tileProviderFactory?.call() ??
      NetworkTileProvider(silenceExceptions: true);

  @override
  Widget build(BuildContext context) {
    final basemap = widget.basemap;
    return TileLayer(
      key: ValueKey('basemap-layer-${basemap.id}'),
      urlTemplate: basemap.resolvedUrl,
      subdomains: basemap.subdomains,
      retinaMode: basemap.retina && RetinaMode.isHighDensity(context),
      maxNativeZoom: basemap.maxZoom,
      userAgentPackageName: kTileUserAgentPackage,
      tileProvider: _provider,
    );
  }
}

class _SourceBadge extends StatelessWidget {
  const _SourceBadge({required this.text, required this.warning});

  final String text;
  final bool warning;

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final tokens = context.tokens;
    return Semantics(
      liveRegion: true,
      child: DecoratedBox(
        decoration: BoxDecoration(
          color: scheme.surface.withValues(alpha: 0.88),
          borderRadius: SahoolRadius.smAll,
        ),
        child: Padding(
          padding: const EdgeInsetsDirectional.symmetric(
            horizontal: SahoolSpacing.sm,
            vertical: SahoolSpacing.xs,
          ),
          child: Text(
            text,
            key: const ValueKey('map-source-badge'),
            style: TextStyle(
              fontSize: SahoolType.caption,
              color: warning ? tokens.warning : tokens.ink,
            ),
          ),
        ),
      ),
    );
  }
}
