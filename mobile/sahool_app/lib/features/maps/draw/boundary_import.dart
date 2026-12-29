// SAHOOL — features/maps/draw/boundary_import.dart
// تحليل نصّ GeoJSON أو KML ملصوق إلى حلقة حدٍّ واحدة تُحمَّل في أداة الرسم،
// فتمرّ بالتحقّق الحاجب نفسه وتُعرَض مساحتها كما سيخزّنها الخادم.
//
// المحرر يحفظ حلقة واحدة فقط. ارفض فقد أجزاء أو ثقوب بدلاً من تغيير المساحة.
import 'dart:convert';

import 'package:latlong2/latlong.dart';
import 'package:xml/xml.dart';

class ImportedBoundary {
  const ImportedBoundary(this.ring, this.notes);
  final List<LatLng> ring;

  /// ملاحظات صادقة عمّا أُهمِل (أجزاء إضافيّة، ثقوب، ارتفاعات).
  final List<String> notes;
}

class BoundaryImportException implements Exception {
  const BoundaryImportException(this.messageAr);
  final String messageAr;
  @override
  String toString() => messageAr;
}

List<LatLng> _ringFromCoords(Object? raw) {
  if (raw is! List) {
    throw const BoundaryImportException('إحداثيّات الحلقة ليست قائمة.');
  }
  final out = <LatLng>[];
  for (final c in raw) {
    if (c is! List || c.length < 2 || c[0] is! num || c[1] is! num) {
      throw const BoundaryImportException(
        'نقطة غير صالحة: المتوقَّع [خطّ الطول، خطّ العرض].',
      );
    }
    final lon = (c[0] as num).toDouble(), lat = (c[1] as num).toDouble();
    if (!lon.isFinite || !lat.isFinite || lon.abs() > 180 || lat.abs() > 90) {
      throw const BoundaryImportException('إحداثيّة غير محدودة في الملفّ.');
    }
    out.add(LatLng(lat, lon));
  }
  return out;
}

/// أسماء WGS84 الجغرافيّ كما تكتبها الأدوات (QGIS وogr2ogr يكتبان CRS84)، مطابَقةً كاملة كما في
/// الخادم (`geospatial_integrity.py`، `_EMBEDDED_WGS84_NAME`).
final _wgs84Name = RegExp(
  r'^(?:EPSG[:/]4326|WGS[ :-]?84|URN:OGC:DEF:CRS:EPSG:[0-9.]*:4326'
  r'|HTTPS?://WWW\.OPENGIS\.NET/DEF/CRS/EPSG/[0-9.]+/4326'
  r'|(?:OGC:)?CRS:?84|URN:OGC:DEF:CRS:OGC:[0-9.]*:CRS84'
  r'|HTTPS?://WWW\.OPENGIS\.NET/DEF/CRS/OGC/[0-9.]+/CRS84)$',
);

/// `crs` غائب أو null يعني WGS84 (RFC 7946). وأيّ اسمٍ آخر يُرفض: أرقامه ليست درجات.
void _checkCrs(Object? crs) {
  if (crs == null) return;
  final properties = crs is Map && crs['type'] == 'name'
      ? crs['properties']
      : null;
  final name = properties is Map ? properties['name'] : null;
  if (name is! String || !_wgs84Name.hasMatch(name.trim().toUpperCase())) {
    throw const BoundaryImportException('يلزم نظام إحداثيات EPSG:4326.');
  }
}

const _fullImport = 'استخدم شاشة «استيراد حدود الحقول».';

/// يجمع مضلّعات GeoJSON (كلّ مضلّع: قائمة حلقات) من أيّ شكل مدعوم. ما ليس مضلّعاً (نقطة تسمية،
/// خطّ، عنصر بلا هندسة) يُعدّ في [skipped] ليُقال، ولا يمنع استيراد المضلّع الذي معه.
void _collectPolygons(
  Object? node,
  List<List<Object?>> out,
  List<String> skipped,
) {
  if (node is! Map) throw const BoundaryImportException('هندسة غير صالحة.');
  _checkCrs(node['crs']);
  switch (node['type']) {
    case 'Polygon':
      final c = node['coordinates'];
      if (c is! List || c.isEmpty) {
        throw const BoundaryImportException('مضلع فارغ.');
      }
      out.add(c);
    case 'MultiPolygon':
      final c = node['coordinates'];
      if (c is! List ||
          c.length != 1 ||
          c.first is! List ||
          (c.first as List).isEmpty) {
        throw const BoundaryImportException(
          'يلزم مضلع واحد لكل حقل. لاستيراد عدة أجزاء $_fullImport',
        );
      }
      out.add(c.first as List);
    case 'Feature':
      if (node['geometry'] == null) {
        skipped.add('بلا هندسة');
      } else {
        _collectPolygons(node['geometry'], out, skipped);
      }
    case 'FeatureCollection':
      final f = node['features'];
      if (f is! List || f.isEmpty) {
        throw const BoundaryImportException('مجموعة فارغة.');
      }
      for (final x in f) {
        _collectPolygons(x, out, skipped);
      }
    case 'Point' || 'MultiPoint' || 'LineString' || 'MultiLineString':
      skipped.add('${node['type']}');
    default:
      throw const BoundaryImportException('يلزم مضلع واحد.');
  }
}

ImportedBoundary parseGeoJsonBoundary(String text) {
  Object? decoded;
  try {
    decoded = json.decode(text.trim());
  } on FormatException {
    throw const BoundaryImportException('النصّ ليس JSON صالحاً.');
  }
  final polys = <List<Object?>>[];
  final skipped = <String>[];
  _collectPolygons(decoded, polys, skipped);
  if (polys.isEmpty) {
    throw const BoundaryImportException(
      'لا يوجد Polygon أو MultiPolygon في GeoJSON.',
    );
  }
  if (polys.length != 1 || polys.single.length != 1) {
    throw const BoundaryImportException(
      'لا يمكن تحرير عدة أجزاء أو ثقوب دون تغيير المساحة. $_fullImport',
    );
  }
  return ImportedBoundary(_ringFromCoords(polys.single.single), [
    if (skipped.isNotEmpty)
      'أُهمِلت عناصر ليست مضلّعات: ${skipped.toSet().join('، ')}.',
  ]);
}

ImportedBoundary parseKmlBoundary(String text) {
  final XmlDocument document;
  try {
    document = XmlDocument.parse(text);
  } on XmlException {
    throw const BoundaryImportException('ملف KML غير صالح.');
  }
  Iterable<XmlElement> named(XmlNode from, String name) => from.descendants
      .whereType<XmlElement>()
      .where((element) => element.name.local == name);
  final polygons = named(document, 'Polygon');
  if (polygons.isEmpty) {
    throw const BoundaryImportException('لا يوجد Polygon في KML.');
  }
  if (polygons.length != 1 ||
      named(document, 'outerBoundaryIs').length != 1 ||
      named(document, 'innerBoundaryIs').isNotEmpty ||
      named(polygons.single, 'coordinates').length != 1 ||
      named(polygons.single, 'outerBoundaryIs').length != 1) {
    throw const BoundaryImportException(
      'يلزم حد KML واحد بلا ثقوب. لعدة أجزاء أو ثقوب $_fullImport',
    );
  }
  final coordinates = named(
    polygons.single.descendants.whereType<XmlElement>().firstWhere(
      (element) => element.name.local == 'outerBoundaryIs',
    ),
    'coordinates',
  );
  if (coordinates.length != 1) {
    throw const BoundaryImportException('حدّ KML بلا إحداثيّات.');
  }
  final ring = <LatLng>[];
  for (final tuple in coordinates.single.innerText.trim().split(RegExp(r'\s+'))) {
    if (tuple.isEmpty) continue;
    final parts = tuple.split(',');
    final lon = parts.isNotEmpty ? double.tryParse(parts[0]) : null;
    final lat = parts.length > 1 ? double.tryParse(parts[1]) : null;
    if (lon == null ||
        lat == null ||
        !lon.isFinite ||
        !lat.isFinite ||
        lon.abs() > 180 ||
        lat.abs() > 90) {
      throw BoundaryImportException('إحداثيّة KML غير صالحة: «$tuple».');
    }
    ring.add(LatLng(lat, lon));
  }
  return ImportedBoundary(ring, [
    if (named(document, 'coordinates').length > 1)
      'أُهمِلت عناصر ليست مضلّعات (نقاط أو خطوط).',
  ]);
}

/// يكتشف الصيغة من المحتوى: يبدأ بـ`<` ⇒ KML، وإلّا GeoJSON.
ImportedBoundary parseBoundaryText(String text) {
  final t = text.trim();
  if (t.isEmpty) throw const BoundaryImportException('النصّ فارغ.');
  return t.startsWith('<') ? parseKmlBoundary(t) : parseGeoJsonBoundary(t);
}
