// SAHOOL — features/maps/data/offline_pack_store.dart
// حزم الخرائط بلا اتّصال على الجهاز: السرد والتفعيل والحذف.
//
// أين توضع الحزم: مجلّد `maps/` داخل مستندات التطبيق، وعلى أندرويد أيضاً مجلّد
// `maps/` في تخزين التطبيق الخارجيّ (Android/data/<pkg>/files/maps) الذي يمكن
// النسخ إليه عبر USB أو مدير الملفّات. لا مُنتقي ملفّات في الاعتماديّات اليوم
// (image_picker لا يفتح .mbtiles) — الاستيراد من داخل التطبيق مطلوب كاعتماديّة.
// تنزيل الحزم من الخادم غير متاح: GET /api/raster/v1/offline/packs يتطلّب رمز
// خدمة (X-Agent-Token) لا جلسة مستخدم.
//
// الحزمة المفعّلة تُحفظ كمسار في SharedPreferences (تفضيل محلّيّ لكلّ جهاز).
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:path_provider/path_provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'offline_tiles.dart';

/// حزمة معروفة على القرص (قبل فتحها).
class OfflinePackFile {
  const OfflinePackFile({
    required this.path,
    required this.name,
    required this.format,
    required this.sizeBytes,
    required this.modified,
  });

  final String path;
  final String name;
  final OfflinePackFormat format;
  final int sizeBytes;
  final DateTime modified;
}

typedef DirectoryResolver = Future<List<Directory>> Function();

/// The archive was removed but clearing its stored selection failed.
class OfflinePackDeactivationFailed implements Exception {
  const OfflinePackDeactivationFailed();
}

// Legacy SharedPreferences changes its cache before the platform acknowledges a
// write. All stores using that same preferences instance share one committed path.
class _PackSelection {
  _PackSelection(this.path);
  String? path;
  Future<void> _tail = Future.value();

  Future<void> change(Future<void> Function() operation) {
    final result = _tail.then((_) => operation());
    _tail = result.then<void>((_) {}, onError: (Object _, StackTrace _) {});
    return result;
  }
}

class OfflinePackStore extends ChangeNotifier {
  OfflinePackStore({
    DirectoryResolver? roots,
    Future<SharedPreferences> Function()? prefs,
  }) : _roots = roots ?? defaultPackRoots,
       _prefs = prefs ?? SharedPreferences.getInstance;

  static final OfflinePackStore instance = OfflinePackStore();

  static const activePackKey = 'maps.active_offline_pack';
  static const folderName = 'maps';
  static final _selections = Expando<_PackSelection>();

  _PackSelection _selection(SharedPreferences prefs) =>
      _selections[prefs] ??= _PackSelection(prefs.getString(activePackKey));

  final DirectoryResolver _roots;
  final Future<SharedPreferences> Function() _prefs;

  /// المجلّدات التي تُفحص (تُنشأ إن غابت كي يجد المستخدم مكانها).
  static Future<List<Directory>> defaultPackRoots() async {
    final dirs = <Directory>[];
    final docs = await getApplicationDocumentsDirectory();
    dirs.add(Directory('${docs.path}/$folderName'));
    if (Platform.isAndroid) {
      final ext = await getExternalStorageDirectory();
      if (ext != null) dirs.add(Directory('${ext.path}/$folderName'));
    }
    return dirs;
  }

  /// مسارات المجلّدات المفحوصة (لعرضها للمستخدم).
  Future<List<String>> folders() async => [
    for (final d in await _roots()) d.path,
  ];

  /// كلّ الحزم (.pmtiles/.mbtiles) في المجلّدات، الأحدث أوّلاً.
  Future<List<OfflinePackFile>> list() async {
    final out = <OfflinePackFile>[];
    for (final dir in await _roots()) {
      try {
        if (!await dir.exists()) await dir.create(recursive: true);
        await for (final e in dir.list(followLinks: false)) {
          if (e is! File) continue;
          final format = offlinePackFormatOf(e.path);
          if (format == null) continue;
          final stat = await e.stat();
          out.add(
            OfflinePackFile(
              path: e.path,
              name: e.uri.pathSegments.last,
              format: format,
              sizeBytes: stat.size,
              modified: stat.modified,
            ),
          );
        }
      } on FileSystemException {
        // مجلّد غير مقروء (صلاحيّات) ⇒ نتجاوزه، لا نُسقط القائمة كلّها.
      }
    }
    out.sort((a, b) => b.modified.compareTo(a.modified));
    return out;
  }

  /// اختيار المستخدم يبقى مفعّلاً حتى لو فُقد الملف؛ فتحه يبيّن سبب عدم التوفّر.
  Future<String?> activePath() async => _selection(await _prefs()).path;

  /// Tells mounted maps to reopen the selection after its file may have changed
  /// on disk (restored, replaced) while the selected path stayed the same.
  void revalidate() => notifyListeners();

  Future<void> setActive(String? path) async {
    final prefs = await _prefs();
    final selected = _selection(prefs);
    await selected.change(() => _saveSelection(prefs, selected, path));
  }

  Future<void> _saveSelection(
    SharedPreferences prefs,
    _PackSelection selected,
    String? path,
  ) async {
    try {
      final saved = await (path == null
          ? prefs.remove(activePackKey)
          : prefs.setString(activePackKey, path));
      if (!saved) throw StateError('Could not save the selected offline pack');
    } catch (_) {
      // A platform can report failure after persisting. If readback also fails,
      // keep serving the last confirmed choice to existing and newly opened maps.
      try {
        await prefs.reload();
        final persisted = prefs.getString(activePackKey);
        if (persisted != selected.path) {
          selected.path = persisted;
          notifyListeners();
        }
        if (persisted == path) return; // Readback confirmed the requested state.
      } catch (_) {
        // The last confirmed path remains available to maps.
      }
      rethrow;
    }
    selected.path = path;
    notifyListeners();
  }

  /// يحذف الملف أولاً حتى لا ينتقل المستخدم للشبكة عند تعذّر الحذف.
  Future<void> delete(OfflinePackFile pack) async {
    final prefs = await _prefs();
    final selected = _selection(prefs);
    await selected.change(() async {
      try {
        await File(pack.path).delete();
      } on PathNotFoundException {
        // Already removed; retry clearing a still-selected archive.
      }
      if (selected.path == pack.path) {
        try {
          await _saveSelection(prefs, selected, null);
        } catch (_) {
          // The file is gone. Mounted maps must resolve its availability again.
          notifyListeners();
          throw const OfflinePackDeactivationFailed();
        }
      }
    });
  }
}
