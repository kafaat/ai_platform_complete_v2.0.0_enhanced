import 'package:sahool_app/core/network/api_client.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/core/network/response_shape.dart';
import 'package:sahool_app/core/utils/formatters.dart';
import 'package:sahool_app/features/farm_book/presentation/farm_book_text.dart';

import 'season_models.dart';

typedef HarvestRow = Map<String, dynamic>;

void _check(
  bool ok, [
  String message = 'بيانات الحصاد لا تطابق العملية. أعد تحميل الموسم.',
]) {
  if (!ok) throw FormatException(message);
}

String _id(dynamic value) {
  _check(
    value is String &&
        value.trim().isNotEmpty &&
        value.length <= 50 &&
        value != '.' &&
        value != '..',
  );
  return value as String;
}

String _day(dynamic value) {
  _check(
    value is String &&
        DateTime.tryParse(value) != null &&
        isoDay(DateTime.parse(value)) == value,
    'تحقق من التاريخ.',
  );
  return value as String;
}

num _positive(dynamic n) {
  final v = num.tryParse('$n');
  _check(v != null && v.isFinite && v > 0);
  return v!;
}

int _kg100(dynamic value) {
  final kg = _positive(value);
  _check(kg <= 9999999999.99 && (kg * 100).round() / 100 == kg);
  return (kg * 100).round();
}

String _decimal(String input, {bool kg = false}) {
  _check(
    !input.contains(RegExp('[,٬]')),
    'استخدم النقطة أو الفاصلة العشرية ٫ فقط.',
  );
  final value = normalizeDigits(input.trim());
  final valid = kg
      ? RegExp(r'^\d{1,10}(?:\.\d{1,2})?$')
      : RegExp(r'^\d{1,8}(?:\.\d{1,6})?$');
  _check(
    valid.hasMatch(value) && num.parse(value) > 0,
    kg
        ? 'أدخل وزناً موجباً بمنزلتين عشريتين كحد أقصى.'
        : 'أدخل قيمة موجبة بثماني خانات صحيحة وست منازل عشرية كحد أقصى.',
  );
  return value;
}

/// An entire screen, including retries, belongs to one session and one season.
class HarvestApi {
  HarvestApi(this._client, this.season)
    : _generation = _client.sessionGeneration;
  final ApiClient _client;
  final int _generation;
  final Season season;

  bool get current => _generation == _client.sessionGeneration;
  String get _path =>
      '/api/v1/fields/${Uri.encodeComponent(_id(season.fieldId))}'
      '/seasons/${Uri.encodeComponent(_id(season.seasonId))}/harvest-reconciliation';
  String get _reviewPath =>
      '/api/v1/harvest-lots?field_id=${Uri.encodeComponent(_id(season.fieldId))}'
      '&season_id=${Uri.encodeComponent(_id(season.seasonId))}&review=true';

  Future<HarvestRow> _send(
    String path, {
    HarvestRow? data,
    IdempotencyKey? key,
  }) async {
    _check(current, 'تغيّرت الجلسة. افتح الموسم مجدداً.');
    final response = await _client.send(
      data == null ? 'GET' : 'POST',
      path,
      data: data,
      idempotencyKey: key,
      expectedSessionGeneration: _generation,
    );
    _check(current, 'تغيّرت الجلسة. افتح الموسم مجدداً.');
    return asJsonMap(response);
  }

  void _scope(HarvestRow response) => _check(
    response['field_id'] == season.fieldId &&
        response['season_id'] == season.seasonId,
  );

  Future<HarvestReview> review() async {
    final s = await _send(_reviewPath);
    _scope(s);
    _check(
      ['active', 'closed'].contains(s['status']) &&
          season.crops.length == 1 &&
          s['crops'] is List &&
          s['crops'].length == 1 &&
          _id(s['crops'][0]) == season.crops.single &&
          s['sowing_date'] != null,
      'يلزم موسم نشط أو مغلق بمحصول واحد وتاريخ زراعة معلوم.',
    );
    return HarvestReview._(this, s);
  }
}

class HarvestReview {
  HarvestReview._(this.api, HarvestRow s)
    : lots = asJsonList(s['lots']),
      sales = asJsonList(s['sales']),
      unassigned = asJsonList(
        s['unassigned_lots'] ?? const [],
      ).map((l) => _id(l['harvest_lot_id'])).toList(),
      start = _day(s['sowing_date']),
      end = s['season_end'] == null ? null : _day(s['season_end']),
      fieldArea = s['area_ha'] == null ? null : _positive(s['area_ha']),
      area = s['harvested_area_ha'] == null
          ? null
          : _positive(s['harvested_area_ha']),
      ledger = s['ledger_enabled'] == true {
    _check(
      s['sealed'] == sealed &&
          s['ledger_enabled'] is bool &&
          lots.length <= 1000,
    );
    final ids = <String>{};
    final events = <int>{};
    for (final l in lots) {
      _check(
        ids.add(_id(l['harvest_lot_id'])) &&
            l['crop'] == crop &&
            inSeason(_day(l['harvest_date'])) &&
            l['weighed'] is bool &&
            l['harvest_events'] is int &&
            l['harvest_events'] >= 0 &&
            (!l['weighed'] || l['harvest_events'] == 1),
      );
      _kg100(l['quantity_kg']);
    }
    for (final e in sales) {
      _check(
        ids.contains(e['harvest_lot_id']) &&
            e['custody_event_id'] is int &&
            e['custody_event_id'] > 0 &&
            events.add(e['custody_event_id']) &&
            DateTime.tryParse('${e['occurred_at']}')?.isUtc == true &&
            (!ledger ||
                ['unpriced', 'posted', 'reversed'].contains(e['status'])),
      );
      _kg100(e['quantity_kg']);
    }
  }

  final HarvestApi api;
  final List<HarvestRow> lots, sales;
  final List<String> unassigned;
  final String start;
  final String? end;
  final num? fieldArea, area;
  final bool ledger;

  String get crop => api.season.crops.single;
  bool get sealed => area != null;
  bool inSeason(String date) =>
      date.compareTo(start) >= 0 &&
      (end == null || date.compareTo(end!) <= 0) &&
      date.compareTo(isoDay(DateTime.now())) <= 0;
  Iterable<HarvestRow> salesFor(HarvestRow lot) =>
      sales.where((e) => e['harvest_lot_id'] == lot['harvest_lot_id']);
  // Financial reversals never return stock. Reservations are checked by the server.
  num remaining(HarvestRow lot) =>
      (_kg100(lot['quantity_kg']) -
          salesFor(lot).fold<int>(0, (n, e) => n + _kg100(e['quantity_kg']))) /
      100;
  bool canSell(HarvestRow lot) =>
      lot['weighed'] == true &&
      const {
        'harvested',
        'stored',
        'in_transit',
        'at_market',
      }.contains(lot['status']) &&
      remaining(lot) > 0;
  int get total100 => lots.fold<int>(0, (n, l) => n + _kg100(l['quantity_kg']));
  bool get ready =>
      (sealed || unassigned.isEmpty) &&
      lots.isNotEmpty &&
      fieldArea != null &&
      lots.every((l) => l['weighed'] == true && remaining(l) >= 0);

  HarvestWrite custody({
    required String weight,
    required String date,
    required String time,
    HarvestRow? lot,
    bool sale = false,
  }) {
    _check(lot == null || lots.contains(lot));
    final kg = lot != null && !sale
        ? _positive(lot['quantity_kg'])
        : num.parse(_decimal(weight, kg: true));
    final day = _day(lot?['harvest_date'] ?? normalizeDigits(date.trim()));
    final local = normalizeDigits(time.trim());
    final at = DateTime.tryParse(local);
    _check(
      inSeason(day) &&
          at != null &&
          !at.isAfter(DateTime.now()) &&
          at.toIso8601String().substring(0, 16).replaceFirst('T', ' ') ==
              local &&
          isoDay(at).compareTo(day) >= 0,
      'تحقق من تاريخ الحصاد ووقت الحدث المحلي.',
    );
    if (sale) {
      _check(
        lot != null && canSell(lot) && kg <= remaining(lot),
        'الكمية تتجاوز رصيد الدفعة الموزونة.',
      );
      for (final e in salesFor(lot!)) {
        final prior = DateTime.parse(e['occurred_at']);
        _check(
          !prior.isAfter(at!) &&
              !(prior.isAtSameMomentAs(at) &&
                  _positive(e['quantity_kg']) == kg),
          'راجع وقت البيع. هناك بيع مطابق أو أحدث.',
        );
      }
    } else {
      _check(
        !sealed &&
            (lot == null ? lots.length < 1000 : lot['harvest_events'] == 0),
        'لا يمكن إضافة وزن لهذه الدفعة.',
      );
    }
    final id = lot?['harvest_lot_id'] as String?;
    final create = lot == null
        ? {
            'field_id': api.season.fieldId,
            'season_id': api.season.seasonId,
            'crop': crop,
            'harvest_date': day,
            'quantity_kg': kg,
          }
        : null;
    final event = {
      'event_type': sale ? 'sales' : 'harvest',
      'quantity_kg': kg,
      'occurred_at': at!.toUtc().toIso8601String(),
    };
    return HarvestWrite._(
      this,
      event,
      '${id ?? crop} · $day\n$kg كغ · $local\n'
      '${sale ? 'يُخصم الوزن من الدفعة. يتطلب تسجيل الإيراد إيصالاً منفصلاً.' : 'سيُسجّل الوزن في سلسلة الحيازة.'}',
      create: create,
      lotId: id,
    );
  }

  HarvestWrite reconcile({
    required String harvestedArea,
    HarvestRow? sale,
    String reference = '',
    String manualRevenue = '',
    String price = '',
    String currency = '',
    String reason = '',
  }) {
    _check(ready, 'راجع أوزان الدفعات ومساحة الحقل.');
    final ha = sealed ? area!.toString() : _decimal(harvestedArea);
    _check(num.parse(ha) <= fieldArea!, 'المساحة المحصودة تتجاوز مساحة الحقل.');
    final body = <String, dynamic>{
      'lot_ids': lots.map((l) => l['harvest_lot_id']).toList(),
      'harvested_area_ha': ha,
    };
    var summary = '${lots.length} دفعة · ${total100 / 100} كغ · $ha هكتار';
    if (!sealed) {
      summary += '\nالتثبيت نهائي لكل الدفعات والمساحة. تأكد من اكتمال الحصاد.';
    }
    if (sale != null) {
      final ref = reference.trim();
      _check(
        ledger &&
            sales.contains(sale) &&
            ['unpriced', 'posted', 'reversed'].contains(sale['status']),
      );
      _check(
        RegExp(r'^\S{1,128}$').hasMatch(ref) && ref != sale['receipt_line'],
        'أدخل مرجع سطر جديداً بلا مسافات.',
      );
      final line = {
        'custody_event_id': sale['custody_event_id'],
        'receipt_line': ref,
      };
      summary +=
          '\n${sale['harvest_lot_id']} · بيع ${sale['custody_event_id']} · ${sale['quantity_kg']} كغ · $ref';
      if (sale['status'] != 'posted') {
        final manual = manualRevenue.trim();
        final replacing = sale['status'] == 'reversed';
        _check(
          manual.isEmpty ||
              (!replacing && RegExp(r'^\S{1,128}$').hasMatch(manual)),
          'تحقق من معرّف الإيراد اليدوي.',
        );
        if (replacing) summary += '\nتصحيح إيصال ${sale['receipt_line']}';
        if (manual.isNotEmpty) {
          summary += '\nربط بالقيد اليدوي $manual دون إضافة إيراد ثانٍ';
        }
        final code = currency.trim().toUpperCase();
        final unit = _decimal(price);
        _check(
          RegExp(r'^[A-Z]{3}$').hasMatch(code),
          'أدخل رمز العملة من ثلاثة أحرف إنجليزية.',
        );
        body['sales'] = [
          {
            ...line,
            'unit_price': unit,
            'currency': code,
            if (replacing) 'replaces_receipt_line': sale['receipt_line'],
            if (manual.isNotEmpty) 'manual_revenue_id': manual,
          },
        ];
        summary += '\n$unit $code لكل كغ';
      } else {
        _check(
          reason.trim().isNotEmpty && reason.trim().length <= 500,
          'أدخل سبب عكس الإيراد.',
        );
        body['reversals'] = [
          {
            ...line,
            'posted_receipt_line': sale['receipt_line'],
            'reason': reason.trim(),
          },
        ];
        summary += '\nعكس الإيراد دون إعادة الكمية للمخزون. ${reason.trim()}';
      }
    }
    return HarvestWrite._(this, body, summary);
  }
}

/// One frozen intent. Resume at custody after a successful creation, even when
/// the custody response was lost. Each step retains its own idempotency key.
class HarvestWrite {
  HarvestWrite._(
    this.review,
    this._body,
    this.summary, {
    HarvestRow? create,
    String? lotId,
  }) : _create = create,
       _lotId = lotId;
  final HarvestReview review;
  final String summary;
  final HarvestRow _body;
  final HarvestRow? _create;
  final _lotKey = IdempotencyKey.generate(),
      _eventKey = IdempotencyKey.generate();
  String? _lotId;
  bool _limited = false;

  Future<String> submit() async {
    final api = review.api;
    if (_create != null && _lotId == null) {
      final lot = await api._send(
        '/api/v1/harvest-lots',
        data: _create,
        key: _lotKey,
      );
      _check(_create.entries.every((e) => lot[e.key] == e.value));
      final id = _id(lot['harvest_lot_id']);
      _check(!review.lots.any((l) => l['harvest_lot_id'] == id));
      _limited = lot['phi_check']?['limitations']?.isNotEmpty == true;
      _lotId = id;
    }
    if (_lotId != null) {
      final e = await api._send(
        '/api/v1/harvest-lots/${Uri.encodeComponent(_lotId!)}/custody-events',
        data: _body,
        key: _eventKey,
      );
      _check(
        e['harvest_lot_id'] == _lotId &&
            e['event_type'] == _body['event_type'] &&
            e['custody_event_id'] is int &&
            e['custody_event_id'] > 0 &&
            e['quantity_kg'] == _body['quantity_kg'] &&
            DateTime.parse(
              e['occurred_at'],
            ).isAtSameMomentAs(DateTime.parse(_body['occurred_at'])),
      );
      if (e['event_type'] == 'sales') {
        return 'سُجّل البيع. لم يُقيّد إيراد بهذه الخطوة.';
      }
      return _limited
          ? 'سُجّل الوزن. فترة الأمان بعد الرش غير مؤكدة. راجع المختص.'
          : 'سُجّل وزن الدفعة.';
    }
    // Server deduplicates a reconciliation by seal, custody event and receipt.
    final r = await api._send(api._path, data: _body);
    api._scope(r);
    final reverse = _body.containsKey('reversals');
    final actions = _body[reverse ? 'reversals' : 'sales'];
    final changed = r[reverse ? 'reversed_sales' : 'posted_sales'];
    _check(
      r['crop'] == review.crop &&
          r['replayed'] is bool &&
          _positive(r['harvested_area_ha']) ==
              num.parse(_body['harvested_area_ha']) &&
          (_positive(r['quantity_kg']) * 100).round() == review.total100 &&
          RegExp(r'^[a-f0-9]{64}$').hasMatch('${r['harvest_digest']}') &&
          (actions == null ||
              r['replayed'] == true ||
              (changed is List &&
                  changed.contains(actions.first['custody_event_id']))),
    );
    final detail = actions == null
        ? ''
        : reverse
        ? 'عُكس الإيراد. '
        : 'قُيّد الإيصال. ';
    final notes = <String>[
      '$detailالغلة المثبتة ${_positive(r['actual_yield_t_ha'])} طن/هكتار.',
    ];
    final outcomes = r['outcomes'];
    if (outcomes is Map &&
        outcomes['conflict'] is num &&
        outcomes['conflict'] > 0) {
      notes.add('تعذّرت مطابقة نتائج توصيات سابقة. راجعها منفصلة.');
    }
    final economics = r['economics'];
    if (economics is Map) {
      final codes = economics['excluded_currencies'] ?? economics['currencies'];
      if (codes is List && codes.isNotEmpty) {
        notes.add('عملات خارج الحساب المعروض ${codes.join('، ')}');
      }
      final book = economics['farm_book'];
      if (book is Map && book['excluded'] is List) {
        for (final item in book['excluded'] as List) {
          if (item is Map) {
            notes.add(
              'خارج هامش الحصاد · ${categoryLabel('${item['category']}')} · ${item['amount']} ${item['currency']}',
            );
          }
        }
      }
    }
    return notes.join('\n');
  }
}
