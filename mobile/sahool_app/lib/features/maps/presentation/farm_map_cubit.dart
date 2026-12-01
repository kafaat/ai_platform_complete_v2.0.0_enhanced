// SAHOOL — features/maps/presentation/farm_map_cubit.dart
// حالة شاشة «خريطة حقولي»: حقول المستخدم من مصدر الحقيقة (GET /api/v1/fields عبر
// FieldsApi — قراءة عبر الميزات مسموحة)، والحقل المختار.
// صدق: الفشل يحمل ApiException كما هو؛ حقل بلا هندسة يُعدّ ولا يُرسَم ولا يُخمَّن.
import 'package:flutter/foundation.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:latlong2/latlong.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/features/fields/data/fields_api.dart';

import 'layers/fields_layer.dart';

enum FarmMapStatus { loading, loaded, failed }

@immutable
class FarmMapState {
  const FarmMapState({
    this.status = FarmMapStatus.loading,
    this.fields = const [],
    this.error,
    this.selectedId,
  });

  final FarmMapStatus status;
  final List<MapField> fields;
  final ApiException? error;
  final String? selectedId;

  List<MapField> get drawable => fields.where((f) => f.hasGeometry).toList();
  int get withoutGeometry => fields.length - drawable.length;
  bool get isEmpty => status == FarmMapStatus.loaded && fields.isEmpty;

  MapField? get selected {
    for (final f in fields) {
      if (f.id == selectedId) return f;
    }
    return null;
  }

  FarmMapState copyWith({
    FarmMapStatus? status,
    List<MapField>? fields,
    ApiException? error,
    bool clearError = false,
    String? selectedId,
    bool clearSelection = false,
  }) => FarmMapState(
    status: status ?? this.status,
    fields: fields ?? this.fields,
    error: clearError ? null : (error ?? this.error),
    selectedId: clearSelection ? null : (selectedId ?? this.selectedId),
  );
}

class FarmMapCubit extends Cubit<FarmMapState> {
  FarmMapCubit(this._fields) : super(const FarmMapState());

  final FieldsApi _fields;

  Future<void> load() async {
    emit(state.copyWith(status: FarmMapStatus.loading, clearError: true));
    try {
      final rows = await _fields.listFields();
      if (isClosed) return;
      final fields = [
        for (final r in rows) MapField.fromSummary(r),
      ].where((f) => f.id.isNotEmpty).toList();
      final keep = fields.any((f) => f.id == state.selectedId);
      emit(
        state.copyWith(
          status: FarmMapStatus.loaded,
          fields: fields,
          clearSelection: !keep,
        ),
      );
    } catch (e) {
      if (isClosed) return;
      emit(
        state.copyWith(
          status: FarmMapStatus.failed,
          error: ApiException.from(e),
        ),
      );
    }
  }

  /// نقرة على الخريطة: يختار الحقل تحتها أو يُلغي الاختيار.
  void tapAt(LatLng point) {
    final hit = fieldAt(state.drawable, point);
    emit(
      hit == null
          ? state.copyWith(clearSelection: true)
          : state.copyWith(selectedId: hit.id),
    );
  }

  void select(String? id) => emit(
    id == null
        ? state.copyWith(clearSelection: true)
        : state.copyWith(selectedId: id),
  );
}
