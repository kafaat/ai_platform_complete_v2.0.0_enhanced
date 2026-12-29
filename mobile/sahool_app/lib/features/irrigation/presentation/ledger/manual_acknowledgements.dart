import 'package:flutter/material.dart';
import 'package:sahool_app/features/irrigation/data/irrigation_api.dart';
import 'package:sahool_app/features/irrigation/data/manual_recovery.dart';
import 'package:sahool_app/features/offline_sync/data/operation_ledger.dart';

class ManualAcknowledgements extends StatefulWidget {
  const ManualAcknowledgements({
    super.key,
    required this.api,
    required this.field,
    required this.ledger,
  });
  final IrrigationApi api;
  final String field;
  final OperationLedger ledger;

  @override
  State<ManualAcknowledgements> createState() => _ManualList();
}

class _ManualList extends State<ManualAcknowledgements> {
  late Future<(ManualRecovery, List<Map<String, dynamic>>)> load = _fetch();

  Future<(ManualRecovery, List<Map<String, dynamic>>)> _fetch() async {
    final access = await ManualRecovery.open(
      widget.api,
      widget.ledger,
      widget.field,
    );
    return (access, await access.records());
  }

  @override
  Widget build(BuildContext context) => Directionality(
    textDirection: TextDirection.rtl,
    child: Scaffold(
      appBar: AppBar(
        title: const Text('إقرارات الري اليدوي'),
        actions: [
          IconButton(
            onPressed: () => setState(() {
              load = _fetch();
            }),
            icon: const Icon(Icons.refresh),
            tooltip: 'تحديث',
          ),
        ],
      ),
      body: FutureBuilder(
        future: load,
        builder: (context, snapshot) {
          if (snapshot.connectionState != ConnectionState.done) {
            return const Center(child: CircularProgressIndicator());
          }
          if (!snapshot.hasData || !snapshot.data!.$1.active) {
            return const Center(
              child: Text(
                'تعذرت القراءة. راجع تفعيل الربط والصلاحية والاتصال.',
              ),
            );
          }
          final (access, rows) = snapshot.data!;
          if (rows.isEmpty) {
            return const Center(child: Text('لا توجد عمليات يدوية'));
          }
          return ListView(
            children: [
              for (final row in rows)
                if (access.canConfirm)
                  _Acknowledgement(
                    key: ObjectKey(row),
                    access: access,
                    row: row,
                  )
                else
                  ListTile(
                    title: Text(row['execution_id'] as String),
                    subtitle: Text(
                      'للقراءة فقط · ${row["state"]} · ${row["as_applied_digest"] ?? ""}',
                    ),
                  ),
            ],
          );
        },
      ),
    ),
  );
}

class _Acknowledgement extends StatefulWidget {
  const _Acknowledgement({
    required super.key,
    required this.access,
    required this.row,
  });
  final ManualRecovery access;
  final Map<String, dynamic> row;
  @override
  State<_Acknowledgement> createState() => _Editor();
}

class _Editor extends State<_Acknowledgement> {
  late final CreateOperation op = widget.access.operation(
    widget.row['execution_id'] as String,
  );
  bool busy = true, pending = false, done = false;
  String note = '';
  final inputs = List.generate(5, (_) => TextEditingController());
  @override
  void initState() {
    super.initState();
    _restore();
  }

  Future<void> _restore() async {
    try {
      final prior = await op.restore();
      if (!mounted) return;
      pending = prior is CreateUnconfirmed;
      done = prior is CreateNotSaved;
      if (done) note = 'تعذرت قراءة السجل الآمن';
    } catch (_) {
      done = true;
      note = 'تعذرت قراءة السجل الآمن';
    }
    if (mounted) {
      setState(() {
        busy = false;
      });
    }
  }

  @override
  void dispose() {
    for (final input in inputs) {
      input.dispose();
    }
    super.dispose();
  }

  double number(int i) {
    final raw = inputs[i].text.trim().replaceAll('٫', '.');
    final normalized = raw.replaceAllMapped(
      RegExp('[٠-٩۰-۹]'),
      (m) => (m[0]!.codeUnitAt(0) % 16).toString(),
    );
    return double.parse(normalized);
  }

  Future<void> submit() async {
    if (busy || done || !widget.access.active) return;
    setState(() {
      busy = true;
    });
    try {
      final result = pending
          ? await op.recover()
          : await op.submit(
              widget.access.measured(
                widget.row,
                number(0),
                number(1),
                number(2) / 100,
                number(3),
                inputs[4].text,
              ),
            );
      if (!mounted || !widget.access.active) return;
      pending = result is CreateUnconfirmed;
      done = result is CreateConfirmed;
      if (result is CreateConfirmed) {
        note =
            'حُفظ الإقرار · ${result.result["execution_id"]} · ${result.result["as_applied_digest"]}';
      } else {
        note = pending
            ? 'النتيجة غير محسومة. استعد الإيصال بالمفتاح المحفوظ.'
            : 'لم يُحفظ الإقرار. راجع البيانات والصلاحية.';
      }
    } on FormatException {
      note = 'أدخل قراءتي العداد ونسبة الإنجاز ودقائق التوقف بأرقام صالحة.';
    } catch (_) {
      note = 'تعذرت مصالحة الإيصال. حدّث السجل.';
    } finally {
      if (mounted) {
        setState(() {
          busy = false;
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    if (!widget.access.active) return const SizedBox.shrink();
    final row = widget.row;
    final time = DateTime.tryParse(
      row['stopped_at']?.toString() ?? '',
    )?.toLocal();
    const labels = [
      'قراءة البداية م³',
      'قراءة النهاية م³',
      'الإنجاز %',
      'دقائق التوقف',
      'سبب الانحراف عند الحاجة',
    ];
    return Card(
      child: ExpansionTile(
        title: Text('${row["execution_id"]}'),
        subtitle: Text('${row["state"]} · ${time ?? "لا يوجد توقيت توقف"}'),
        children: [
          if (row['as_applied_digest'] != null)
            SelectableText(row['as_applied_digest'].toString()),
          if (!busy && !done && !pending && row['state'] == 'stopped')
            for (var i = 0; i < labels.length; i++)
              TextField(
                controller: inputs[i],
                decoration: InputDecoration(labelText: labels[i]),
                keyboardType: i == 4
                    ? TextInputType.text
                    : const TextInputType.numberWithOptions(decimal: true),
              ),
          if (!done && (pending || row['state'] == 'stopped'))
            FilledButton(
              onPressed: busy ? null : submit,
              child: Text(
                pending ? 'استعادة الإيصال' : 'إقرار القراءة المقاسة',
              ),
            ),
          if (note.isNotEmpty) SelectableText(note),
        ],
      ),
    );
  }
}
