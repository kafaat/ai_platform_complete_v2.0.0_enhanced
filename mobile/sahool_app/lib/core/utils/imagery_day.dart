// A scene is identified by the owner's acquisition day. Converting a timestamp
// with a UTC offset to local time first can select a different scene.
final _acquisition = RegExp(
  r'^\d{4}-\d{2}-\d{2}(?:[T ](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?)?$',
);

String? acquisitionDay(Object? value) {
  if (value is! String || !_acquisition.hasMatch(value)) return null;
  final day = value.substring(0, 10);
  // Reject calendar rollover (e.g. 30 February) instead of normalising it.
  final midnight = DateTime.tryParse('${day}T00:00:00Z');
  return midnight?.toIso8601String().split('T').first == day ? day : null;
}
