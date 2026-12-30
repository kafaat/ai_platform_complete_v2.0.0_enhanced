import 'package:dio/dio.dart';

import '../../core/network/api_client.dart';

final _mac = RegExp(r'^([a-f0-9]{2}:){5}[a-f0-9]{2}$');
final _uuid = RegExp(r'^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$');
final _session = RegExp(r'^[a-f0-9]{32}$');
final _secret = RegExp(r'^[A-Za-z0-9_-]{43}$');

bool validDeviceId(String value) => _mac.hasMatch(value.toLowerCase());
bool validClientId(String value) => _uuid.hasMatch(value.toLowerCase());

class DeviceLease {
  const DeviceLease._(
    this.id,
    this.token,
    this.url,
    this.expiresAt,
    this.release,
  );
  // Lifecycle cleanup must never use a replacement account. The callback
  // has access to one fixed lease URL only and is never serialized.
  final Future<bool> Function() release;
  final String id;
  final String token;
  final String url;
  final DateTime expiresAt;
}

enum LeaseFailure { consent, invalid, conflict, unavailable, denied, uncertain }

/// Only the configured HTTPS authority receives a user credential. Keep the
/// one-shot operation out of refresh retries, cache, logging and offline sync.
class DeviceLeaseApi {
  DeviceLeaseApi({
    Dio? dio,
    Future<String?> Function()? accessToken,
    DateTime Function()? now,
  }) : _dio = dio ?? ApiClient.instance.dio,
       _access = accessToken ?? ApiClient.instance.validAccessToken,
       _now = now ?? DateTime.now {
    _origin = Uri.parse(_dio.options.baseUrl);
    if (_origin.scheme != 'https' ||
        _origin.host.isEmpty ||
        _origin.userInfo.isNotEmpty ||
        _origin.hasQuery ||
        _origin.hasFragment ||
        !{'', '/'}.contains(_origin.path) ||
        _origin.port == 0) {
      throw LeaseFailure.invalid;
    }
  }

  final Dio _dio;
  late final Uri _origin;
  final Future<String?> Function() _access;
  final DateTime Function() _now;

  Options _options(String access) => Options(
    followRedirects: false,
    sendTimeout: const Duration(seconds: 8),
    receiveTimeout: const Duration(seconds: 15),
    extra: {'skip_auth': true, kDisableTransientRetryExtra: true},
    headers: {'Authorization': 'Bearer $access', 'Cache-Control': 'no-store'},
  );

  Future<DeviceLease> create({
    required String fieldId,
    required String device,
    required String client,
    required bool consent,
    required bool voiceConsent,
    required bool Function() current,
  }) async {
    if (!consent || !voiceConsent) throw LeaseFailure.consent;
    if (!validDeviceId(device) ||
        !validClientId(client) ||
        fieldId.trim().isEmpty ||
        fieldId.length > 128) {
      throw LeaseFailure.invalid;
    }
    final access = await _access();
    if (!current() || access == null || access.isEmpty) {
      throw LeaseFailure.denied;
    }
    try {
      final result = await _dio.post<Map<String, dynamic>>(
        '/api/v1/realtime/xiaozhi/leases',
        options: _options(access),
        data: {
          'field_id': fieldId,
          'device_id': device.toLowerCase(),
          'client_id': client.toLowerCase(),
          'consent': consent,
          'voice_consent': voiceConsent,
        },
      );
      final body = result.data;
      final id = body?['session_id'];
      if (result.statusCode != 201 ||
          body == null ||
          id is! String ||
          !_session.hasMatch(id)) {
        throw LeaseFailure.uncertain;
      }
      try {
        if (!current()) throw LeaseFailure.denied;
        return _validate(body, id, device, client, () => _revoke(id, access));
      } catch (_) {
        // A late or invalid success still created a server-side lease. Use
        // the originating credential only, never that of a replacement user.
        try {
          await _revoke(id, access);
        } catch (_) {
          // The server's own lease timer remains authoritative.
        }
        rethrow;
      }
    } on DioException catch (e) {
      throw switch (e.response?.statusCode) {
        409 => LeaseFailure.conflict,
        401 || 403 => LeaseFailure.denied,
        422 => LeaseFailure.invalid,
        429 || 503 => LeaseFailure.unavailable,
        _ => LeaseFailure.uncertain,
      };
    }
  }

  DeviceLease _validate(
    Map<String, dynamic> body,
    String id,
    String device,
    String client,
    Future<bool> Function() release,
  ) {
    final ws = body['websocket'];
    final token = body['token'];
    final expiry = body['expires_at'];
    final now = _now().millisecondsSinceEpoch / 1000;
    if (ws is! Map ||
        ws['version'] != 1 ||
        ws['url'] is! String ||
        token is! String ||
        !_secret.hasMatch(token) ||
        ws['token'] != token ||
        body['device_id'] != device.toLowerCase() ||
        body['client_id'] != client.toLowerCase() ||
        body['voice_read_only'] != true ||
        body['reconnect_requires_new_lease'] != true ||
        expiry is! num ||
        !expiry.isFinite ||
        expiry <= now ||
        expiry > now + 305) {
      throw LeaseFailure.uncertain;
    }
    final expectedUrl =
        'wss://${Uri.parse(_origin.origin).authority}/xiaozhi/v1/';
    if (ws['url'] != expectedUrl) throw LeaseFailure.uncertain;
    return DeviceLease._(
      id,
      token,
      expectedUrl,
      DateTime.fromMillisecondsSinceEpoch((expiry * 1000).floor(), isUtc: true),
      release,
    );
  }

  /// False means unavailable (404), not a confirmed closure.
  Future<bool> close(String id, {required bool Function() current}) async {
    if (!_session.hasMatch(id)) throw LeaseFailure.invalid;
    if (!current()) throw LeaseFailure.denied;
    final access = await _access();
    if (!current() || access == null || access.isEmpty) {
      throw LeaseFailure.denied;
    }
    return _revoke(id, access);
  }

  Future<bool> _revoke(String id, String access) async {
    try {
      final result = await _dio.delete<Map<String, dynamic>>(
        '/api/v1/realtime/xiaozhi/leases/$id',
        options: _options(access),
      );
      if (result.statusCode != 200 ||
          result.data?['session_id'] != id ||
          result.data?['status'] != 'CLOSED') {
        throw LeaseFailure.uncertain;
      }
      return true;
    } on DioException catch (e) {
      if (e.response?.statusCode == 404) return false;
      throw LeaseFailure.uncertain;
    }
  }
}
