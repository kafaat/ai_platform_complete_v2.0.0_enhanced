// SAHOOL — features/maps/data/offline_tiles.dart
// فتح حزمة بلاطات على الجهاز (PMTiles أو MBTiles) لتُرسَم كخريطة أساس بلا شبكة.
//
// • الحزمتان **نقطيّتان فقط** (png/jpg/webp): flutter_map_pmtiles 1.0.5 و
//   flutter_map_mbtiles 1.0.4 مزوّدا بلاطات raster. حزمة متّجهة (mvt/pbf) تُرفَض
//   بسبب صريح بدل خريطة فارغة صامتة.
// • ملفّ مفقود/تالف ⇒ [OfflinePackOpenResult.error] وتبقى الطبقات المتّجهة قابلة للاستخدام.
// • المالك يغلق الحزمة بـ[OpenedOfflinePack.dispose] (قاعدة SQLite / ملفّ PMTiles).
//   TileLayer يستدعي dispose على مزوّده عند زواله؛ المزوّدان هنا لا يملكان المصدر
//   فإغلاقه مسؤوليّة الحزمة وحدها.
import 'dart:io';

import 'package:flutter_map/flutter_map.dart';
import 'package:flutter_map_mbtiles/flutter_map_mbtiles.dart';
import 'package:flutter_map_pmtiles/flutter_map_pmtiles.dart';
import 'package:latlong2/latlong.dart';
import 'package:mbtiles/mbtiles.dart';

enum OfflinePackFormat { pmtiles, mbtiles }

typedef OfflinePackOpener = Future<OfflinePackOpenResult> Function(String);

/// صيغة الحزمة من امتداد الملفّ؛ null ⇒ ليست حزمة بلاطات.
OfflinePackFormat? offlinePackFormatOf(String path) {
  final p = path.toLowerCase();
  if (p.endsWith('.pmtiles')) return OfflinePackFormat.pmtiles;
  if (p.endsWith('.mbtiles')) return OfflinePackFormat.mbtiles;
  return null;
}

/// حزمة مفتوحة جاهزة للرسم.
class OpenedOfflinePack {
  OpenedOfflinePack._(
    this.path,
    this.format,
    this.tileProvider,
    this._close, {
    this.minZoom,
    this.maxZoom,
    this.bounds,
    this.attribution,
  });

  final String path;
  final OfflinePackFormat format;
  final int? minZoom;
  final int? maxZoom;
  final LatLngBounds? bounds;
  final String? attribution;

  /// مزوّد البلاطات (واحد لكلّ حزمة كي لا تُعاد تحميل البلاطات مع كلّ بناء):
  /// [PmTilesTileProvider] أو [MbTilesTileProvider].
  final TileProvider tileProvider;
  final Future<void> Function() _close;
  bool _disposed = false;

  Future<void> dispose() async {
    if (_disposed) return;
    _disposed = true;
    try {
      await _close();
    } catch (_) {
      // إغلاق أفضل-جهد.
    }
  }
}

/// نتيجة محاولة فتح حزمة: إمّا [pack] أو [error] عربيّ صريح.
class OfflinePackOpenResult {
  const OfflinePackOpenResult.ok(OpenedOfflinePack this.pack) : error = null;
  const OfflinePackOpenResult.failed(String this.error) : pack = null;
  final OpenedOfflinePack? pack;
  final String? error;
}

/// يفتح الحزمة في [path]. لا يرمي أبداً (fail-safe).
Future<OfflinePackOpenResult> openOfflinePack(String path) async {
  final format = offlinePackFormatOf(path);
  if (format == null) {
    return const OfflinePackOpenResult.failed(
      'صيغة غير مدعومة: الحزمة يجب أن تكون \u200E.pmtiles أو \u200E.mbtiles',
    );
  }
  try {
    final file = File(path);
    if (!await file.exists()) {
      return const OfflinePackOpenResult.failed('ملفّ الحزمة غير موجود');
    }
    switch (format) {
      case OfflinePackFormat.pmtiles:
        final provider = await PmTilesTileProvider.fromSource(
          file.absolute.path,
        );
        final archive = provider.archive;
        var accepted = false;
        try {
          final formatName = archive.tileType.name;
          final invalid = _validateRaster(
            formatName,
            archive.minZoom,
            archive.maxZoom,
          );
          if (invalid != null) return invalid;
          final metadata = await archive.metadata;
          final pack = OpenedOfflinePack._(
            path,
            format,
            provider,
            archive.close,
            minZoom: archive.minZoom,
            maxZoom: archive.maxZoom,
            bounds: _bounds(
              archive.minPosition.latitude,
              archive.minPosition.longitude,
              archive.maxPosition.latitude,
              archive.maxPosition.longitude,
            ),
            attribution: _plainAttribution(
              metadata is Map ? metadata['attribution'] : null,
            ),
          );
          accepted = true;
          return OfflinePackOpenResult.ok(pack);
        } finally {
          if (!accepted) await archive.close();
        }
      case OfflinePackFormat.mbtiles:
        final db = MbTiles(mbtilesPath: path, gzip: false);
        var accepted = false;
        try {
          final meta = db.getMetadata();
          final minZoom = meta.minZoom?.round();
          final maxZoom = meta.maxZoom?.round();
          final invalid = _validateRaster(
            meta.format.toLowerCase(),
            minZoom,
            maxZoom,
          );
          if (invalid != null) return invalid;
          // يختبر بنية جدول البلاطات؛ وجود بلاطة في هذا الموضع ليس شرطاً.
          db.getTile(z: 0, x: 0, y: 0);
          final b = meta.bounds;
          final pack = OpenedOfflinePack._(
            path,
            format,
            MbTilesTileProvider(mbtiles: db, silenceTileNotFound: false),
            () async => db.dispose(),
            minZoom: minZoom,
            maxZoom: maxZoom,
            bounds: b == null
                ? null
                : _bounds(b.bottom, b.left, b.top, b.right),
            attribution: _plainAttribution(meta.attributionHtml),
          );
          accepted = true;
          return OfflinePackOpenResult.ok(pack);
        } finally {
          if (!accepted) db.dispose();
        }
    }
  } catch (_) {
    return const OfflinePackOpenResult.failed(
      'تعذّر فتح الحزمة (ملفّ تالف أو غير مقروء)',
    );
  }
}

OfflinePackOpenResult? _validateRaster(
  String format,
  int? minZoom,
  int? maxZoom,
) {
  if (format == 'pbf' || format == 'mvt') {
    return const OfflinePackOpenResult.failed(
      'حزمة متّجهة — التطبيق يعرض الحزم النقطيّة فقط',
    );
  }
  if (!const {'png', 'jpg', 'jpeg', 'webp', 'avif'}.contains(format)) {
    return const OfflinePackOpenResult.failed('صيغة بلاطات غير مدعومة');
  }
  if ((minZoom ?? 0) < 0 || (maxZoom ?? 19) < (minZoom ?? 0)) {
    return const OfflinePackOpenResult.failed('نطاق تكبير الحزمة غير صالح');
  }
  return null;
}

String? _plainAttribution(Object? value) =>
    value is String ? value.replaceAll(RegExp(r'<[^>]*>'), '').trim() : null;

LatLngBounds? _bounds(double s, double w, double n, double e) {
  if (![s, w, n, e].every((v) => v.isFinite)) return null;
  if (s >= n || w >= e) return null;
  return LatLngBounds(LatLng(s, w), LatLng(n, e));
}
