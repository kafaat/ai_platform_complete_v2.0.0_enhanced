// كشف الآفات في الاستكشاف: field_id يُرسل دائماً (كان المستشار يرسله بلا حقل
// فيرفضه الخادم 422)، حالة «يتطلّب اتّصالاً»، وعرض النتيجة/الفشل كما ردّه الخادم.
import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/features/scouting/data/device_sources.dart';
import 'package:sahool_app/features/scouting/data/scouting_models.dart';
import 'package:sahool_app/features/scouting/presentation/pest_detect_cubit.dart';
import 'package:sahool_app/features/scouting/presentation/pest_detect_screen.dart';

import '../../core/fake_http.dart';
import 'scouting_fakes.dart';

const _detected = FakeReply(200, {
  'field_id': 'f1',
  'crop': 'wheat',
  'detections': [
    {
      'class_id': 0,
      'class_name': 'aphid',
      'arabic_name': 'منّ',
      'confidence': 0.91,
      'severity': 'medium',
      'action_policy': 'observation_only',
    },
  ],
  'alert_ar': '🐛 **تنبيه كشف آفة — درجة نموذج مرتفعة**',
  'model_version': 'pest-v2',
  'sync_status': 'synced',
});

void main() {
  group('PestDetectCubit', () {
    test('a permanent sync rejection is a completed detection and cannot be retried', () async {
      final (api, adapter) = fakeApi((o) async => const FakeReply(200, {
        'detections': [], 'sync_status': 'rejected',
        'sync_rejection': {'http_status': 422, 'disposition': 'dead_letter'},
      }));
      final c = PestDetectCubit(
        field: sanaaField, api: api, photos: FakePhotos(photo: jpegPhoto()),
        connectivity: connectivity(online: true),
      );
      await c.captureAndDetect();
      final result = (c.state as PestDetectDone).result;
      expect(result.syncRejected, isTrue);
      expect(result.syncRejection!.httpStatus, 422);
      expect(result.syncRejection!.disposition, 'dead_letter');
      await c.retry();
      expect(adapter.requests, hasLength(1));
      expect(c.state, isA<PestDetectDone>());
      await c.close();
    });

    test('only queued means retry pending; missing identity and unknown states do not', () {
      for (final state in ['not_synced_identity', 'not_synced_no_tenant', 'future_state', null]) {
        final result = PestDetectResult.fromJson({'detections': [], 'sync_status': state});
        expect(result.syncLabelAr, isNot(contains('بانتظار')));
        expect(result.syncLabelAr, isNot(contains('سُجّلت')));
      }
      final queued = PestDetectResult.fromJson({'detections': [], 'sync_status': 'queued'});
      expect(queued.syncLabelAr, contains('بانتظار إعادة محاولة'));
      expect(queued.syncRejected, isFalse);
    });

    test('sends field_id and the field crop in the multipart form', () async {
      final (api, adapter) = fakeApi((o) async => _detected);
      final c = PestDetectCubit(
        field: sanaaField,
        api: api,
        photos: FakePhotos(photo: jpegPhoto()),
        connectivity: connectivity(online: true),
      );
      await c.captureAndDetect();
      final form = adapter.requests.single.data! as FormData;
      final fields = {for (final e in form.fields) e.key: e.value};
      expect(fields['field_id'], 'f1');
      expect(fields['crop'], 'wheat');
      expect(c.state, isA<PestDetectDone>());
      final done = c.state as PestDetectDone;
      expect(done.result.detections.single.labelAr, 'منّ');
    });

    test('offline: nothing is sent and the state says so', () async {
      final (api, adapter) = fakeApi((o) async => _detected);
      final photos = FakePhotos(photo: jpegPhoto());
      final c = PestDetectCubit(
        field: sanaaField,
        api: api,
        photos: photos,
        connectivity: connectivity(online: false),
      );
      await c.captureAndDetect();
      expect(c.state, isA<PestDetectOffline>());
      expect(adapter.requests, isEmpty);
      expect(photos.calls, 0);
    });

    test('503 keeps the server detail (model not provisioned)', () async {
      final (api, _) = fakeApi(
        (o) async => unavailable('نموذج كشف الآفات غير مُجهَّز على هذه الحافة'),
      );
      final c = PestDetectCubit(
        field: sanaaField,
        api: api,
        photos: FakePhotos(photo: jpegPhoto()),
        connectivity: connectivity(online: true),
      );
      await c.captureAndDetect();
      final s = c.state as PestDetectFailed;
      expect(s.serverDetail, contains('غير مُجهَّز'));
    });

    test('retry re-sends the last photo without a new capture', () async {
      var n = 0;
      final (api, adapter) = fakeApi(
        (o) async =>
            n++ == 0 ? const FakeReply(400, {'detail': 'x'}) : _detected,
      );
      final photos = FakePhotos(photo: jpegPhoto());
      final c = PestDetectCubit(
        field: sanaaField,
        api: api,
        photos: photos,
        connectivity: connectivity(online: true),
      );
      await c.captureAndDetect();
      expect(c.state, isA<PestDetectFailed>());
      await c.retry();
      expect(c.state, isA<PestDetectDone>());
      expect(photos.calls, 1);
      expect(adapter.requests, hasLength(2));
    });

    test('the crop scope chooses what is proposed, and abstaining is kept', () {
      final r = PestDetectResult.fromJson({
        'detections': [
          {'class_name': 'rust', 'arabic_name': 'صدأ', 'confidence': 0.95, 'crop_scope': 'out_of_scope'},
          {'class_name': 'aphid', 'arabic_name': 'منّ', 'confidence': 0.7, 'crop_scope': 'in_scope'},
        ],
      });
      expect(r.detections.first.outOfCrop, isTrue);
      expect(r.leading!.labelAr, 'منّ');
      expect(r.abstained, isFalse);
      // جوابٌ من حافّةٍ أقدم بلا نطاق محصول يبقى مقترحاً.
      final old = PestDetectResult.fromJson({
        'detections': [{'class_name': 'aphid', 'confidence': 0.7}],
      });
      expect(old.leading!.className, 'aphid');
      expect(PestDetectResult.fromJson({'detections': [], 'abstained': true}).abstained, isTrue);
    });

    test('camera denial is reported, nothing sent', () async {
      final (api, adapter) = fakeApi((o) async => _detected);
      final c = PestDetectCubit(
        field: sanaaField,
        api: api,
        photos: FakePhotos(
          error: const PhotoCaptureException('إذن الكاميرا مرفوض'),
        ),
        connectivity: connectivity(online: true),
      );
      await c.captureAndDetect();
      expect((c.state as PestDetectIdle).message, 'إذن الكاميرا مرفوض');
      expect(adapter.requests, isEmpty);
    });
  });

  group('PestDetectScreen', () {
    Future<void> open(WidgetTester t, FakeHandler handler) async {
      t.view.physicalSize = const Size(800, 2400);
      t.view.devicePixelRatio = 1;
      addTearDown(t.view.reset);
      final (api, _) = fakeApi(handler);
      await t.pumpWidget(
        host(
          PestDetectScreen(
            field: sanaaField,
            deps: testDeps(api: api),
          ),
        ),
      );
      await t.tap(find.text('التقاط صورة'));
      await t.pumpAndSettle();
    }

    testWidgets('shows labels and confidence from the server', (t) async {
      await open(t, (o) async => _detected);
      expect(find.text('منّ'), findsOneWidget);
      expect(find.text('درجة النموذج 91٪'), findsOneWidget);
      expect(find.textContaining('تنبيه كشف آفة'), findsOneWidget);
      expect(find.textContaining('**'), findsNothing);
      expect(find.textContaining('pest-v2'), findsOneWidget);
    });

    testWidgets('permanent rejection is not shown as queued', (t) async {
      await open(t, (o) async => const FakeReply(200, {
        'detections': [],
        'sync_status': 'rejected',
        'sync_rejection': {'http_status': 422, 'disposition': 'dead_letter'},
      }));
      expect(find.textContaining('رفضت المنصّة مزامنة النتيجة'), findsOneWidget);
      expect(find.textContaining('النتيجة بانتظار إعادة محاولة المزامنة'), findsNothing);
    });

    testWidgets('unknown sync state is not shown as queued', (t) async {
      await open(t, (o) async => const FakeReply(200, {
        'detections': [],
        'sync_status': 'future_state',
      }));
      expect(find.textContaining('حالة مزامنة النتيجة غير مُبلّغة أو غير معروفة'), findsOneWidget);
      expect(find.textContaining('النتيجة بانتظار إعادة محاولة المزامنة'), findsNothing);
    });

    testWidgets('no detections is said plainly', (t) async {
      await open(
        t,
        (o) async =>
            const FakeReply(200, {'detections': [], 'sync_status': 'queued'}),
      );
      expect(find.textContaining('النتيجة بانتظار إعادة محاولة المزامنة'), findsOneWidget);
      expect(
        find.textContaining('لم يكتشف النموذج آفات فوق عتبة الدرجة'),
        findsOneWidget,
      );
      expect(find.textContaining('بانتظار إعادة محاولة المزامنة'), findsOneWidget);
    });

    testWidgets('detections the service held back are told', (t) async {
      final one = {'class_name': 'aphid', 'arabic_name': 'منّ', 'confidence': 0.7};
      await open(t, (o) async => FakeReply(200, {
        'detections': [one], 'detections_omitted': 12, 'sync_status': 'synced',
      }));
      expect(find.textContaining('وكشوف أخرى لم تُعرض لكثرتها: 12'), findsOneWidget);
      expect(PestDetectResult.fromJson({'detections': [one]}).omitted, 0);
    });

    testWidgets('permanent rejection displays manual review and never pending retry', (t) async {
      await open(t, (o) async => const FakeReply(200, {
        'detections': [], 'sync_status': 'rejected',
        'sync_rejection': {'http_status': 409, 'disposition': 'dead_letter'},
      }));
      expect(find.text('رفضت المنصّة مزامنة النتيجة'), findsOneWidget);
      expect(find.textContaining('HTTP 409'), findsOneWidget);
      expect(find.textContaining('ليست في طابور إعادة المحاولة'), findsOneWidget);
      expect(find.textContaining('لن تُعاد المزامنة تلقائيًّا'), findsOneWidget);
      expect(find.textContaining('بانتظار المزامنة'), findsNothing);
      expect(find.textContaining('بانتظار إعادة محاولة'), findsNothing);
      expect(find.text('إعادة المحاولة'), findsNothing);
    });

    testWidgets('"اسأل المستشار" opens the advisor route with the field', (
      t,
    ) async {
      await open(t, (o) async => _detected);
      await t.tap(find.text('اسأل المستشار'));
      await t.pumpAndSettle();
      expect(find.textContaining('route:/advisor:'), findsOneWidget);
      expect(find.textContaining('field_id: f1'), findsOneWidget);
    });

    testWidgets('a picture of one colour asks for another one, not for a resend', (t) async {
      await open(t, (o) async => const FakeReply(422, {
        'detail': {
          'reason': 'image_shows_one_colour',
          'message_ar': 'الصورة بلون واحد — أعد التصوير.',
        },
      }));
      expect(find.text('الصورة بلون واحد — أعد التصوير.'), findsOneWidget);
      expect(find.textContaining('image_shows_one_colour'), findsNothing);
      expect(find.text('إعادة المحاولة'), findsNothing);
      expect(find.text('التقاط صورة'), findsOneWidget);
    });

    testWidgets('a named refusal of the model is not a database outage', (t) async {
      await open(t, (o) async => const FakeReply(503, {
        'detail': {'reason': 'pest_model_output_contract_violation'},
      }));
      expect(find.text('الخدمة غير متاحة حاليّاً.'), findsOneWidget);
      expect(find.textContaining('قاعدة البيانات'), findsNothing);
      expect(find.text('إعادة المحاولة'), findsOneWidget);
    });

    testWidgets('a pest that cannot live on the crop is shown and not proposed', (t) async {
      await open(t, (o) async => const FakeReply(200, {
        'detections': [
          {
            'class_name': 'rust',
            'arabic_name': 'صدأ',
            'confidence': 0.95,
            'severity': 'high',
            'crop_scope': 'out_of_scope',
          },
        ],
        'sync_status': 'synced',
      }));
      expect(find.text('صدأ'), findsOneWidget);
      expect(find.textContaining('لا تصيب محصول الحقل'), findsOneWidget);
      await t.tap(find.text('اسأل المستشار'));
      await t.pumpAndSettle();
      expect(find.textContaining('إلّا آفات لا تصيب المحصول'), findsOneWidget);
      expect(find.textContaining('كشف النموذج «صدأ»'), findsNothing);
    });

    testWidgets('an abstaining model is not "no pest found"', (t) async {
      await open(t, (o) async => const FakeReply(200, {
        'detections': [],
        'abstained': true,
        'sync_status': 'synced',
      }));
      expect(find.textContaining('امتنع النموذج عن التشخيص'), findsOneWidget);
      expect(find.textContaining('لم يكتشف النموذج آفات'), findsNothing);
      await t.tap(find.text('اسأل المستشار'));
      await t.pumpAndSettle();
      expect(find.textContaining('وامتنع النموذج عن التشخيص'), findsOneWidget);
      expect(find.textContaining('لم يكتشف النموذج آفة'), findsNothing);
    });

    testWidgets('503 shows the typed message and the server detail', (t) async {
      await open(
        t,
        (o) async => unavailable('نموذج كشف الآفات غير مُجهَّز على هذه الحافة'),
      );
      expect(find.text('تعذّر تحليل الصورة'), findsOneWidget);
      expect(
        find.textContaining('ردّ الخادم: نموذج كشف الآفات'),
        findsOneWidget,
      );
    });
  });
}
