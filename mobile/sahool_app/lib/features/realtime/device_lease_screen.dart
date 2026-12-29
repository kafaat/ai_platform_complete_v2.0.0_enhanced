import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:qr_flutter/qr_flutter.dart';

import '../../services/auth_service.dart';
import 'device_lease_api.dart';

bool get nativeDeviceLeasesEnabled =>
    const bool.fromEnvironment('SAHOOL_XIAOZHI_ENABLED') &&
    !kIsWeb &&
    (defaultTargetPlatform == TargetPlatform.android ||
        defaultTargetPlatform == TargetPlatform.iOS);

class DeviceLeaseScreen extends StatefulWidget {
  const DeviceLeaseScreen({
    required this.fieldId,
    super.key,
    this.api,
    this.session,
    this.now,
  });
  final String fieldId;
  @visibleForTesting
  final DeviceLeaseApi? api;
  @visibleForTesting
  final ValueListenable<int>? session;
  @visibleForTesting
  final DateTime Function()? now;

  @override
  State<DeviceLeaseScreen> createState() => _DeviceLeaseScreenState();
}

class _DeviceLeaseScreenState extends State<DeviceLeaseScreen>
    with WidgetsBindingObserver {
  final _device = TextEditingController();
  final _client = TextEditingController();
  late final _session = widget.session ?? AuthService.instance.sessionChanges;
  late final int _owner;
  DeviceLeaseApi? _api;
  DeviceLease? _lease;
  Timer? _tick;
  bool _consent = false,
      _voice = false,
      _reveal = false,
      _busy = false,
      _active = true;
  String? _message;
  int _version = 0;

  DateTime get _now => widget.now?.call() ?? DateTime.now();
  bool get _sameOwner => _session.value == _owner;

  @override
  void initState() {
    super.initState();
    _owner = _session.value;
    _session.addListener(_invalidate);
    WidgetsBinding.instance.addObserver(this);
    if (widget.api != null ||
        (nativeDeviceLeasesEnabled && AuthService.instance.isAuthenticated)) {
      try {
        _api = widget.api ?? DeviceLeaseApi();
      } on LeaseFailure {
        _api = null;
      }
    }
  }

  @override
  void didUpdateWidget(DeviceLeaseScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.fieldId != oldWidget.fieldId) _invalidate();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    final foreground = state == AppLifecycleState.resumed;
    if (foreground == _active) return;
    _active = foreground;
    if (!_active) {
      _invalidate();
    } else {
      setState(() {});
    }
  }

  void _invalidate() {
    _version++;
    _device.clear();
    _client.clear();
    _consent = _voice = _reveal = false;
    _message = null;
    _releaseDetached();
    if (mounted) setState(() {});
  }

  void _releaseDetached() {
    final lease = _lease;
    _forget();
    if (lease != null && !_busy) {
      unawaited(lease.release().then<void>((_) {}, onError: (Object _) {}));
    }
  }

  void _forget() {
    _tick?.cancel();
    _lease = null;
    _reveal = false;
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _session.removeListener(_invalidate);
    _version++;
    _releaseDetached();
    _device.dispose();
    _client.dispose();
    super.dispose();
  }

  Future<void> _create() async {
    if (_busy || !_active || !_sameOwner || _lease != null) return;
    final version = _version;
    bool current() => mounted && _sameOwner && _active && version == _version;
    setState(() {
      _busy = true;
      _message = null;
    });
    try {
      final lease = await _api!.create(
        fieldId: widget.fieldId,
        device: _device.text.trim(),
        client: _client.text.trim(),
        consent: _consent,
        voiceConsent: _voice,
        current: current,
      );
      if (!current()) {
        await lease.release();
        return;
      }
      _consent = _voice = false;
      _lease = lease;
      _tick = Timer.periodic(const Duration(seconds: 1), (_) {
        if (!_now.isBefore(lease.expiresAt)) {
          _forget();
          _message = 'انتهت مهلة الحجز. يتطلب الاتصال حجزًا جديدًا.';
        }
        setState(() {});
      });
    } catch (error) {
      if (current()) {
        _message = switch (error) {
          LeaseFailure.invalid => 'تحقق من عنوان الجهاز ومعرّف العميل.',
          LeaseFailure.conflict =>
            'يوجد حجز قائم لهذا الحساب أو الجهاز. انتظر انتهاءه.',
          LeaseFailure.denied =>
            'تعذر التحقق من صلاحية الحقل أو سياسة الصوت المحلي.',
          LeaseFailure.unavailable => 'بوابة الصوت غير متاحة حاليًا.',
          _ => 'لم يتأكد إنشاء الحجز. انتظر حتى خمس دقائق قبل المحاولة مجددًا.',
        };
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _close() async {
    final lease = _lease;
    if (lease == null || _busy || !_sameOwner) return;
    final version = _version;
    setState(() {
      _busy = true;
      _reveal = false;
      _message = null;
    });
    try {
      final closed = await _api!.close(lease.id, current: () => _sameOwner);
      if (mounted && _sameOwner && _lease == lease && _version == version) {
        _forget();
        _message = closed ? 'أُلغي الحجز.' : 'الحجز غير متاح.';
      }
    } catch (_) {
      if (mounted && _lease == lease) {
        _message =
            'لم يتأكد الإلغاء. أعد محاولة الإلغاء أو انتظر انتهاء المهلة.';
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final lease = _lease;
    final enabled =
        !_busy &&
        _consent &&
        _voice &&
        validDeviceId(_device.text.trim()) &&
        validClientId(_client.text.trim());
    return Scaffold(
      appBar: AppBar(title: const Text('ربط جهاز صوتي')),
      body:
          !_active ||
              !_sameOwner ||
              _api == null ||
              widget.fieldId.trim().isEmpty
          ? const Center(
              child: Text('يتطلب الربط جلسة صالحة وبوابة صوت محلية مفعّلة.'),
            )
          : SafeArea(
              child: ListView(
                padding: const EdgeInsets.all(20),
                children: [
                  Text(
                    'الحقل ${widget.fieldId}',
                    style: Theme.of(context).textTheme.titleMedium,
                  ),
                  const Text(
                    'استشارة محلية للقراءة فقط. يُلغى الحجز عند مغادرة الشاشة أو وضع التطبيق في الخلفية إن أمكن. تنتهي صلاحيته خلال خمس دقائق كحد أقصى.',
                  ),
                  const SizedBox(height: 16),
                  if (lease == null) ...[
                    TextField(
                      controller: _device,
                      enabled: !_busy,
                      textDirection: TextDirection.ltr,
                      autocorrect: false,
                      enableSuggestions: false,
                      onChanged: (_) => setState(() {}),
                      decoration: const InputDecoration(
                        labelText: 'عنوان الجهاز MAC',
                        hintText: 'aa:bb:cc:dd:ee:ff',
                      ),
                    ),
                    TextField(
                      controller: _client,
                      enabled: !_busy,
                      textDirection: TextDirection.ltr,
                      autocorrect: false,
                      enableSuggestions: false,
                      onChanged: (_) => setState(() {}),
                      decoration: const InputDecoration(
                        labelText: 'معرّف العميل UUID',
                      ),
                    ),
                    CheckboxListTile(
                      title: const Text('أوافق على ربط هذا الجهاز بالحقل.'),
                      value: _consent,
                      onChanged: _busy
                          ? null
                          : (v) => setState(() => _consent = v == true),
                    ),
                    CheckboxListTile(
                      title: const Text('أوافق على معالجة الصوت محليًا.'),
                      value: _voice,
                      onChanged: _busy
                          ? null
                          : (v) => setState(() => _voice = v == true),
                    ),
                    FilledButton(
                      onPressed: enabled ? _create : null,
                      child: const Text('إنشاء حجز مؤقت'),
                    ),
                  ] else ...[
                    const Text('صدر الحجز. اتصال الجهاز غير مؤكد.'),
                    Text(
                      'تنتهي الصلاحية خلال ${lease.expiresAt.difference(_now).inSeconds.clamp(0, 305)} ثانية',
                    ),
                    Text(lease.url, textDirection: TextDirection.ltr),
                    const Text(
                      'انقل الرمز لمرة واحدة إلى إعداد الجهاز فقط. لا تحفظه أو تشاركه.',
                    ),
                    if (!_busy && _message == null) ...[
                      OutlinedButton(
                        onPressed: () => setState(() => _reveal = !_reveal),
                        child: Text(_reveal ? 'إخفاء الرمز' : 'عرض رمز الجهاز'),
                      ),
                      if (_reveal && _now.isBefore(lease.expiresAt))
                        ExcludeSemantics(
                          child: Column(
                            children: [
                              QrImageView(
                                data: lease.token,
                                size: 188,
                                backgroundColor: Colors.white,
                              ),
                              Text(
                                lease.token,
                                textDirection: TextDirection.ltr,
                              ),
                            ],
                          ),
                        ),
                    ],
                    FilledButton(
                      onPressed: _busy ? null : _close,
                      child: const Text('إلغاء الحجز'),
                    ),
                  ],
                  if (_busy) const LinearProgressIndicator(),
                  if (_message != null)
                    Semantics(liveRegion: true, child: Text(_message!)),
                ],
              ),
            ),
    );
  }
}
