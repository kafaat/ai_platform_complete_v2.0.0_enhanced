import 'package:flutter_test/flutter_test.dart';
import 'package:latlong2/latlong.dart';
import 'package:sahool_app/features/maps/draw/boundary_import.dart';

void main() {
  test('GeoJSON Polygon in a Feature', () {
    final b = parseBoundaryText('''
{"type":"Feature","geometry":{"type":"Polygon","coordinates":
[[[44.2,15.35],[44.21,15.35],[44.21,15.36],[44.2,15.35]]]}}''');
    expect(b.ring.first, const LatLng(15.35, 44.2));
    expect(b.ring, hasLength(4));
    expect(b.notes, isEmpty);
  });

  test('MultiPolygon cannot silently change acreage', () {
    expect(
      () => parseBoundaryText('''
{"type":"MultiPolygon","coordinates":[
 [[[44.2,15.35],[44.21,15.35],[44.21,15.36],[44.2,15.35]],
  [[44.205,15.352],[44.206,15.352],[44.206,15.353],[44.205,15.352]]],
 [[[45.2,15.35],[45.21,15.35],[45.21,15.36],[45.2,15.35]]]]}'''),
      throwsA(isA<BoundaryImportException>()),
    );
  });

  for (final text in [
    '<Polygon xmlns:k-1="urn:kml"><outerBoundaryIs><coordinates>0,0 1,0 0,1 0,0</coordinates></outerBoundaryIs><k-1:innerBoundaryIs/></Polygon>',
    '<kml><Polygon><outerBoundaryIs><coordinates>0,0 1,0 0,1 0,0</coordinates></outerBoundaryIs></Polygon><Polygon><outerBoundaryIs><coordinates>2,2 3,2 2,3 2,2</coordinates ></outerBoundaryIs ></Polygon></kml>',
    '{"type":"Polygon","coordinates":[[[200,95],[1,0],[0,1],[200,95]]]}',
    '<Polygon><outerBoundaryIs><coordinates>200,95 1,0 0,1 200,95</coordinates></outerBoundaryIs></Polygon>',
    '{"type":"Polygon","coordinates":[[[0,0],[1,0],[0,1],[0,0]],[[0,0],[0,1],[1,1],[0,0]]]}',
    '{"type":"Polygon","crs":{"type":"name","properties":{"name":"EPSG:3857"}},"coordinates":[[[0,0],[1,0],[0,1],[0,0]]]}',
    '<Polygon><outerBoundaryIs><coordinates>0,0 1,0 0,1 0,0</coordinates></outerBoundaryIs><innerBoundaryIs/></Polygon>',
  ]) {
    test('reject loss or reprojection: $text', () {
      expect(
        () => parseBoundaryText(text),
        throwsA(isA<BoundaryImportException>()),
      );
    });
  }

  const polygon =
      '"type":"Polygon","coordinates":[[[44.2,15.35],[44.21,15.35],[44.21,15.36],[44.2,15.35]]]';

  for (final crs in [
    'null',
    '{"type":"name","properties":{"name":"EPSG:4326"}}',
    '{"type":"name","properties":{"name":"urn:ogc:def:crs:OGC:1.3:CRS84"}}',
    '{"type":"name","properties":{"name":"urn:ogc:def:crs:EPSG::4326"}}',
  ]) {
    test('WGS84 as the tools write it: $crs', () {
      final b = parseBoundaryText('{"crs":$crs,$polygon}');
      expect(b.ring, hasLength(4));
      expect(b.notes, isEmpty);
    });
  }

  test('a projected name that holds WGS84 is still refused', () {
    expect(
      () => parseBoundaryText(
        '{"crs":{"type":"name","properties":{"name":"WGS84 / UTM zone 38N"}},$polygon}',
      ),
      throwsA(isA<BoundaryImportException>()),
    );
  });

  test('accept one namespaced polygon and reject malformed XML', () {
    const text = '<k-1:Polygon xmlns:k-1="urn:kml"><k-1:outerBoundaryIs>'
        '<k-1:coordinates>0,0 1,0 0,1 0,0</k-1:coordinates >'
        '</k-1:outerBoundaryIs></k-1:Polygon>';
    expect(parseBoundaryText(text).ring, hasLength(4));
    expect(
      () => parseBoundaryText('$text<'),
      throwsA(isA<BoundaryImportException>()),
    );
  });

  test('one polygon beside a label point, a line and an empty feature', () {
    final b = parseBoundaryText('''
{"type":"FeatureCollection","features":[
 {"type":"Feature","geometry":{"type":"Point","coordinates":[44.2,15.35]}},
 {"type":"Feature","geometry":null},
 {"type":"Feature","geometry":{$polygon}},
 {"type":"Feature","geometry":{"type":"LineString","coordinates":[[44,15],[45,15]]}}]}''');
    expect(b.ring, hasLength(4));
    expect(b.notes.single, allOf(contains('Point'), contains('LineString')));
  });

  test('KML: one polygon and its label point', () {
    final b = parseBoundaryText('''
<kml><Placemark><Point><coordinates>44.2,15.35</coordinates></Point></Placemark>
<Placemark><Polygon><outerBoundaryIs><LinearRing><coordinates>
44.2,15.35 44.21,15.35 44.21,15.36 44.2,15.35
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark></kml>''');
    expect(b.ring, hasLength(4));
    expect(b.notes, hasLength(1));
  });

  test('several parts are refused and the full import screen is named', () {
    const ring = '44.2,15.35 44.21,15.35 44.21,15.36 44.2,15.35';
    const part =
        '<Polygon><outerBoundaryIs><coordinates>$ring</coordinates></outerBoundaryIs></Polygon>';
    for (final text in [
      '<kml>$part$part</kml>',
      '{"type":"FeatureCollection","features":['
          '{"type":"Feature","geometry":{$polygon}},{"type":"Feature","geometry":{$polygon}}]}',
    ]) {
      expect(
        () => parseBoundaryText(text),
        throwsA(
          isA<BoundaryImportException>().having(
            (e) => e.messageAr,
            'messageAr',
            contains('استيراد حدود الحقول'),
          ),
        ),
      );
    }
  });

  test('KML outer boundary, altitude ignored', () {
    final b = parseBoundaryText('''
<kml><Placemark><Polygon><outerBoundaryIs><LinearRing><coordinates>
44.2,15.35,0 44.21,15.35,0 44.21,15.36,0 44.2,15.35,0
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark></kml>''');
    expect(b.ring, hasLength(4));
    expect(b.ring[1], const LatLng(15.35, 44.21));
  });

  test('bad input is an honest error, not an empty ring', () {
    expect(
      () => parseBoundaryText('{"type":"Point","coordinates":[1,2]}'),
      throwsA(isA<BoundaryImportException>()),
    );
    expect(
      () => parseBoundaryText('not json'),
      throwsA(isA<BoundaryImportException>()),
    );
  });
}
