import 'package:flutter/material.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/theme/tokens.dart';
import 'package:sahool_app/core/widgets/widgets.dart';

import '../data/harvest_api.dart';
import '../data/season_models.dart';

class HarvestScreen extends StatefulWidget {
  const HarvestScreen({super.key, required this.api});
  final HarvestApi api;

  @override
  State<HarvestScreen> createState() => _HarvestScreenState();
}

class _HarvestScreenState extends State<HarvestScreen> {
  late Future<HarvestReview> _review = widget.api.review();
  String? _result;

  Future<void> _open(
    HarvestReview review,
    _Action action, [
    HarvestRow? row,
  ]) async {
    if (!widget.api.current) {
      setState(() => _review = widget.api.review());
      return;
    }
    final result = await Navigator.of(context).push<String>(
      MaterialPageRoute(builder: (_) => _Entry(review, action, row)),
    );
    if (!mounted) return;
    setState(() {
      _result = widget.api.current ? result : null;
      _review = widget.api.review();
    });
  }

  @override
  Widget build(BuildContext context) => AppScaffold(
    title: 'الحصاد والبيع',
    actions: [
      IconButton(
        icon: const Icon(Icons.refresh),
        tooltip: 'تحديث الدفعات',
        onPressed: () => setState(() {
          _result = null;
          _review = widget.api.review();
        }),
      ),
    ],
    body: FutureBuilder<HarvestReview>(
      future: _review,
      builder: (context, snap) {
        if (snap.connectionState != ConnectionState.done) {
          return const LoadingState(message: 'جارٍ تدقيق دفعات الموسم…');
        }
        if (snap.hasError) {
          return ErrorState(
            error: ApiException.from(snap.error!),
            onRetry: () => setState(() => _review = widget.api.review()),
          );
        }
        final r = snap.requireData;
        return ListView(
          padding: const EdgeInsets.all(SahoolSpacing.page),
          children: [
            if (_result != null)
              Semantics(
                liveRegion: true,
                child: SectionCard(
                  icon: Icons.receipt_long,
                  title: 'نتيجة التسجيل',
                  child: Text(_result!),
                ),
              ),
            SectionCard(
              title: r.crop,
              icon: Icons.grass_outlined,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    'الحقل ${widget.api.season.fieldId} · الموسم ${widget.api.season.seasonId}',
                  ),
                  Text('${r.lots.length} دفعة · ${r.total100 / 100} كغ'),
                  if (r.sealed) Text('الحصاد مثبت على ${r.area} هكتار'),
                  if (r.unassigned.isNotEmpty)
                    Text(
                      'دفعات بلا موسم. ثبّت الحصاد من لوحة الويب بعد تأكيد أنها من هذا الموسم · ${r.unassigned.join('، ')}',
                    ),
                  if (!r.ledger)
                    const Text(
                      'دفتر العمليات معطّل. تُسجّل المبيعات بالوزن فقط.',
                    ),
                  if (!r.sealed) ...[
                    const SizedBox(height: SahoolSpacing.md),
                    PrimaryButton(
                      label: _Action.create.label,
                      icon: Icons.add,
                      onPressed: r.lots.length < 1000
                          ? () => _open(r, _Action.create)
                          : null,
                    ),
                    if (r.ready)
                      SecondaryButton(
                        label: _Action.seal.label,
                        onPressed: () => _open(r, _Action.seal),
                      )
                    else if (r.lots.isNotEmpty)
                      const Text(
                        'راجع أوزان الدفعات ومساحة الحقل قبل تثبيت الغلة.',
                      ),
                  ],
                ],
              ),
            ),
            for (final l in r.lots) _lot(r, l),
          ],
        );
      },
    ),
  );

  Widget _lot(HarvestReview r, HarvestRow l) {
    final weighed = l['weighed'] == true;
    return SectionCard(
      title: 'دفعة ${l['harvest_lot_id']}',
      icon: Icons.scale_outlined,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text('${l['harvest_date']} · ${l['quantity_kg']} كغ'),
          if (weighed) ...[
            Text('المتبقي قبل حجوزات السوق ${r.remaining(l)} كغ'),
            if (r.canSell(l))
              SecondaryButton(
                label: _Action.sale.label,
                onPressed: () => _open(r, _Action.sale, l),
              ),
          ] else if (!r.sealed && l['harvest_events'] == 0)
            SecondaryButton(
              label: _Action.weigh.label,
              onPressed: () => _open(r, _Action.weigh, l),
            )
          else
            const Text('تحتاج سلسلة الحيازة إلى مراجعة.'),
          for (final e in r.salesFor(l)) ...[
            const Divider(),
            Text('بيع ${e['custody_event_id']} · ${e['quantity_kg']} كغ'),
            Text(
              DateTime.parse(
                e['occurred_at'],
              ).toLocal().toString().substring(0, 16),
              textDirection: TextDirection.ltr,
            ),
            if (r.ledger) ...[
              Text(switch (e['status']) {
                'posted' => 'إيصال ${e['receipt_line']}',
                'reversed' => 'عُكس الإيراد · ${e['receipt_line']}',
                _ => 'دون إيصال',
              }),
              if (r.ready)
                _receipt(
                  r,
                  e,
                  e['status'] == 'posted' ? _Action.reverse : _Action.post,
                ),
            ],
          ],
        ],
      ),
    );
  }

  Widget _receipt(HarvestReview r, HarvestRow e, _Action action) =>
      SecondaryButton(
        label: e['status'] == 'reversed' ? 'تصحيح الإيصال' : action.label,
        onPressed: () => _open(r, action, e),
      );
}

enum _Action {
  create('دفعة حصاد جديدة'),
  weigh('استكمال الوزن'),
  sale('تسجيل بيع'),
  seal('تثبيت الحصاد'),
  post('إضافة إيصال'),
  reverse('عكس الإيراد');

  const _Action(this.label);
  final String label;
}

class _Entry extends StatefulWidget {
  const _Entry(this.review, this.action, this.row);
  final HarvestReview review;
  final _Action action;
  final HarvestRow? row;
  @override
  State<_Entry> createState() => _EntryState();
}

class _EntryState extends State<_Entry> {
  final _fields = <String, TextEditingController>{};
  HarvestWrite? _write;
  String? _error;
  bool _sending = false;
  bool _sent = false;
  String _get(String name) => _fields[name]?.text ?? '';

  @override
  void dispose() {
    for (final f in _fields.values) {
      f.dispose();
    }
    super.dispose();
  }

  void _prepare() {
    final r = widget.review;
    try {
      final write = switch (widget.action) {
        _Action.create || _Action.weigh || _Action.sale => r.custody(
          weight: _get('kg'),
          date: _get('day'),
          time: _get('at'),
          lot: widget.row,
          sale: widget.action == _Action.sale,
        ),
        _ => r.reconcile(
          harvestedArea: _get('area'),
          sale: widget.row,
          reference: _get('ref'),
          manualRevenue: _get('manual'),
          price: _get('price'),
          currency: _get('currency'),
          reason: _get('reason'),
        ),
      };
      FocusScope.of(context).unfocus();
      setState(() {
        _write = write;
        _error = null;
      });
    } catch (e) {
      setState(() => _error = ApiException.from(e).messageAr);
    }
  }

  Future<void> _confirm() async {
    if (_sending || _write == null) return;
    setState(() {
      _sending = true;
      _sent = true;
      _error = null;
    });
    try {
      final result = await _write!.submit();
      if (mounted) Navigator.of(context).pop(result);
    } catch (e) {
      if (mounted) {
        setState(() {
          _error = ApiException.from(e).messageAr;
          _sending = false;
        });
      }
    }
  }

  Future<void> _choose(TextEditingController field, bool withTime) async {
    final now = DateTime.now();
    final first = DateTime.parse(
      widget.row?['harvest_date'] ?? widget.review.start,
    );
    if (first.isAfter(now)) return;
    final day = DateTime.tryParse(_get('day'));
    final end = withTime || widget.review.end == null
        ? now
        : DateTime.parse(widget.review.end!);
    final last = end.isBefore(now) ? end : now;
    if (first.isAfter(last)) return;
    final date = await showDatePicker(
      context: context,
      firstDate: first,
      lastDate: last,
      initialDate: day != null && !day.isAfter(last) && !day.isBefore(first)
          ? day
          : last,
    );
    if (date == null || !mounted) return;
    if (!withTime) {
      field.text = isoDay(date);
      return;
    }
    final time = await showTimePicker(
      context: context,
      initialTime: TimeOfDay.now(),
    );
    if (time == null || !mounted) return;
    field.text =
        '${isoDay(date)} ${time.hour.toString().padLeft(2, '0')}:${time.minute.toString().padLeft(2, '0')}';
  }

  Widget _field(String key, String label, {bool decimal = false}) {
    final field = _fields.putIfAbsent(key, () => TextEditingController());
    final date = key == 'day' || key == 'at';
    return Padding(
      padding: const EdgeInsets.only(bottom: SahoolSpacing.md),
      child: TextField(
        key: ValueKey(key),
        controller: field,
        textDirection: key == 'reason' ? TextDirection.rtl : TextDirection.ltr,
        keyboardType: decimal
            ? const TextInputType.numberWithOptions(decimal: true)
            : TextInputType.text,
        decoration: InputDecoration(
          labelText: label,
          hintText: date
              ? (key == 'day' ? 'YYYY-MM-DD' : 'YYYY-MM-DD HH:mm')
              : null,
          suffixIcon: date
              ? IconButton(
                  icon: const Icon(Icons.calendar_today_outlined),
                  tooltip: 'اختيار $label',
                  onPressed: () => _choose(field, key == 'at'),
                )
              : null,
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final a = widget.action;
    final r = widget.review;
    final row = widget.row;
    final custody = [_Action.create, _Action.weigh, _Action.sale].contains(a);
    return PopScope<String>(
      canPop: !_sending,
      child: AppScaffold(
        title: a.label,
        showBack: !_sending,
        body: ListView(
          padding: const EdgeInsets.all(SahoolSpacing.page),
          children: [
            Text(
              '${r.crop} · الحقل ${r.api.season.fieldId} · الموسم ${r.api.season.seasonId}',
            ),
            if (row != null)
              Text('دفعة ${row['harvest_lot_id']} · ${row['quantity_kg']} كغ'),
            const SizedBox(height: SahoolSpacing.md),
            if (_write == null) ...[
              if (custody) ...[
                if (a == _Action.create) _field('day', 'تاريخ الحصاد'),
                if (a != _Action.weigh)
                  _field(
                    'kg',
                    a == _Action.sale
                        ? 'الوزن المباع بالكيلوغرام'
                        : 'وزن الدفعة بالكيلوغرام',
                    decimal: true,
                  ),
                _field(
                  'at',
                  a == _Action.sale ? 'وقت البيع المحلي' : 'وقت الوزن المحلي',
                ),
              ] else ...[
                if (!r.sealed) ...[
                  Text(
                    'مساحة الحقل ${r.fieldArea} هكتار. سيُثبت الحصاد لكامل الدفعات.',
                  ),
                  _field('area', 'المساحة المحصودة بالهكتار', decimal: true),
                ],
                if (!r.sealed)
                  for (final l in r.lots)
                    Text('${l['harvest_lot_id']} · ${l['quantity_kg']} كغ'),
                if (row != null) _field('ref', 'مرجع سطر الإيصال'),
                if (a == _Action.post) ...[
                  if (row?['status'] == 'unpriced')
                    _field('manual', 'معرّف إيراد يدوي مطابق (اختياري)'),
                  _field('price', 'سعر الكيلوغرام', decimal: true),
                  _field('currency', 'رمز العملة'),
                ],
                if (a == _Action.reverse) _field('reason', 'سبب عكس الإيراد'),
              ],
            ] else
              SectionCard(
                title: 'راجع البيانات قبل التأكيد',
                child: Text(_write!.summary),
              ),
            if (_error != null)
              Text(
                _error!,
                style: TextStyle(color: Theme.of(context).colorScheme.error),
              ),
            if (_sent && !_sending)
              const Text(
                'أعد المحاولة بنفس البيانات أو ارجع وراجع السجلات قبل إنشاء عملية أخرى.',
              ),
            const SizedBox(height: SahoolSpacing.md),
            if (_write == null)
              PrimaryButton(label: 'مراجعة العملية', onPressed: _prepare)
            else ...[
              PrimaryButton(
                label: _sent ? 'إعادة المحاولة بنفس البيانات' : 'تأكيد التسجيل',
                loading: _sending,
                onPressed: _confirm,
              ),
              if (!_sent)
                SecondaryButton(
                  label: 'تعديل البيانات',
                  onPressed: () => setState(() => _write = null),
                ),
            ],
          ],
        ),
      ),
    );
  }
}
