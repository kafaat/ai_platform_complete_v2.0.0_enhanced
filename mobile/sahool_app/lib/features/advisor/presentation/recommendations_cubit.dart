// SAHOOL — features/advisor/presentation/recommendations_cubit.dart
// حالات التوصيات: عمود الحقل الموحَّد، طلب توصية من المحرّك، تفاصيل توصية
// مُخزَّنة، والتغذية الراجعة (قبول/رفض) بمفتاح منع تكرار واحد لكلّ نيّة.
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:sahool_app/core/network/api_exception.dart';
import 'package:sahool_app/core/network/idempotency.dart';
import 'package:sahool_app/core/network/idempotency_conflict.dart';
import 'package:sahool_app/features/advisor/data/advisor_api.dart';
import 'package:sahool_app/features/advisor/data/advisor_models.dart';
import 'package:sahool_app/features/advisor/presentation/widgets/field_picker.dart';

enum LoadPhase { idle, loading, loaded, failed }

// ═══════════════════════════════════════════════════════════════════
// توصيات الحقل
// ═══════════════════════════════════════════════════════════════════

class RecommendationsState {
  const RecommendationsState({
    this.field,
    this.resolvingField = false,
    this.columnPhase = LoadPhase.idle,
    this.column,
    this.columnError,
    this.requesting = false,
    this.engine,
    this.engineError,
  });

  final FieldChoice? field;
  final bool resolvingField;
  final LoadPhase columnPhase;
  final FieldRecommendationSet? column;
  final ApiException? columnError;
  final bool requesting;
  final EngineRecommendation? engine;
  final ApiException? engineError;

  bool get issueConflict {
    final error = engineError;
    return error != null &&
        error.statusCode == 409 &&
        !isCommandInProgress(error);
  }

  RecommendationsState copyWith({
    FieldChoice? Function()? field,
    bool? resolvingField,
    LoadPhase? columnPhase,
    FieldRecommendationSet? Function()? column,
    ApiException? Function()? columnError,
    bool? requesting,
    EngineRecommendation? Function()? engine,
    ApiException? Function()? engineError,
  }) => RecommendationsState(
    field: field != null ? field() : this.field,
    resolvingField: resolvingField ?? this.resolvingField,
    columnPhase: columnPhase ?? this.columnPhase,
    column: column != null ? column() : this.column,
    columnError: columnError != null ? columnError() : this.columnError,
    requesting: requesting ?? this.requesting,
    engine: engine != null ? engine() : this.engine,
    engineError: engineError != null ? engineError() : this.engineError,
  );
}

class RecommendationsCubit extends Cubit<RecommendationsState> {
  RecommendationsCubit(this._api, {FieldLoader? fieldLoader})
    : _fieldLoader = fieldLoader,
      _session = _api.sessionGeneration,
      super(const RecommendationsState());

  final AdvisorApi _api;
  final FieldLoader? _fieldLoader;
  final int _session;

  // A → B → A has three different selections even though the field id repeats.
  // A manual refresh supersedes the column read but not a metadata lookup.
  int _selection = 0;
  int _columnRead = 0;
  int _engineRequest = 0;

  // The key lives only in this active form. There is no offline submission.
  PayloadIdempotencyKey? _issue;

  bool get _current {
    if (isClosed) return false;
    if (_session == _api.sessionGeneration) return true;
    _issue = null;
    if (state.field != null) emit(const RecommendationsState());
    return false;
  }

  @override
  Future<void> close() {
    _issue = null;
    return super.close();
  }

  void _select(FieldChoice field, {bool resolving = false}) {
    _issue = null;
    _selection++;
    _engineRequest++;
    emit(RecommendationsState(field: field, resolvingField: resolving));
  }

  void clearEngine() {
    if (!_current) return;
    _issue = null;
    _engineRequest++;
    if (state.requesting || state.engine != null || state.engineError != null) {
      emit(
        state.copyWith(
          requesting: false,
          engine: () => null,
          engineError: () => null,
        ),
      );
    }
  }

  /// يفتح الشاشة بحقل معروف المعرّف: يستكمل الاسم/المحصول/المزرعة من قائمة
  /// الحقول (إن تعذّرت يبقى المعرّف وحده — لا اسم مُخترَع).
  Future<void> openWithFieldId(String fieldId) async {
    if (!_current) return;
    _select(
      FieldChoice(id: fieldId, name: fieldId),
      resolving: _fieldLoader != null,
    );
    final selection = _selection;
    final loadColumn = load();
    final loader = _fieldLoader;
    if (loader != null) {
      try {
        final match = (await loader())
            .map(FieldChoice.fromJson)
            .whereType<FieldChoice>()
            .where((f) => f.id == fieldId)
            .firstOrNull;
        if (_current && selection == _selection && match != null) {
          emit(state.copyWith(field: () => match));
        }
      } catch (_) {
        // الاسم تجميليّ؛ فشل القائمة لا يمنع التوصيات.
      }
      if (_current && selection == _selection) {
        emit(state.copyWith(resolvingField: false));
      }
    }
    await loadColumn;
  }

  Future<void> selectField(FieldChoice field) async {
    if (!_current) return;
    _select(field);
    await load();
  }

  Future<void> load() async {
    final field = state.field;
    if (!_current || field == null) return;
    final read = ++_columnRead;
    final reviewConflict = state.issueConflict;
    emit(
      state.copyWith(columnPhase: LoadPhase.loading, columnError: () => null),
    );
    try {
      final json = await _api.getFieldRecommendations(field.id);
      final set = FieldRecommendationSet.fromJson(json, field.id);
      if (!_current || read != _columnRead) return;
      final previous = state.column;
      if (reviewConflict ||
          previous?.seasonId != set.seasonId ||
          previous?.snapshotId != set.snapshotId) {
        clearEngine();
      }
      emit(state.copyWith(columnPhase: LoadPhase.loaded, column: () => set));
    } catch (e) {
      if (!_current || read != _columnRead) return;
      final error = ApiException.from(e);
      final transient = error.isConnectivity || (error.statusCode ?? 0) >= 500;
      if (!transient) clearEngine();
      emit(
        state.copyWith(
          columnPhase: LoadPhase.failed,
          // Keep a pending retry bound to its previous season through a
          // temporary outage. The failed phase hides the previous column.
          column: () => transient && _issue != null ? state.column : null,
          columnError: () => error,
        ),
      );
    }
  }

  /// تبقى المحاولة اليدوية مرتبطة بطلبها حتى يكتمل أو يغيّر المستخدم السياق.
  Future<void> requestEngine({
    required String crop,
    String? growthStage,
  }) async {
    final field = state.field;
    if (!_current ||
        field == null ||
        state.requesting ||
        state.issueConflict ||
        state.resolvingField) {
      return;
    }
    final request = ++_engineRequest;
    final key = (_issue ??= PayloadIdempotencyKey()).forPayload([
      _session,
      field.id,
      field.farmId,
      state.column?.seasonId,
      state.column?.snapshotId,
      crop,
      growthStage ?? '',
    ]);
    emit(
      state.copyWith(
        requesting: true,
        engine: () => null,
        engineError: () => null,
      ),
    );
    try {
      final json = await _api.requestRecommendationForField(
        idempotencyKey: key,
        fieldId: field.id,
        crop: crop,
        farmId: field.farmId ?? '',
        growthStage: growthStage,
      );
      if (!_current || request != _engineRequest) return;
      final rec = EngineRecommendation.fromJson(json);
      final seasonId = state.column?.seasonId;
      if (rec.seasonId != null &&
          seasonId != null &&
          rec.seasonId != seasonId) {
        throw const FormatException('تغيّر موسم الحقل. حدّث التوصيات.');
      }
      if (rec.fieldId != null && rec.fieldId != field.id) {
        throw const FormatException('لا تخصّ التوصية الحقل المختار.');
      }
      _issue = null;
      emit(state.copyWith(requesting: false, engine: () => rec));
    } catch (e) {
      if (!_current || request != _engineRequest) return;
      emit(
        state.copyWith(
          requesting: false,
          engineError: () => ApiException.from(e),
        ),
      );
    }
  }
}

// ═══════════════════════════════════════════════════════════════════
// تفاصيل توصية مُخزَّنة
// ═══════════════════════════════════════════════════════════════════

class RecommendationDetailState {
  const RecommendationDetailState({
    this.phase = LoadPhase.loading,
    this.recommendation,
    this.raw = const {},
    this.error,
  });

  final LoadPhase phase;
  final EngineRecommendation? recommendation;
  final Map<String, dynamic> raw;
  final ApiException? error;
}

class RecommendationDetailCubit extends Cubit<RecommendationDetailState> {
  RecommendationDetailCubit(this._api, this.recId)
    : super(const RecommendationDetailState());

  final AdvisorApi _api;
  final String recId;

  Future<void> load() async {
    emit(const RecommendationDetailState());
    try {
      final json = await _api.getRecommendation(recId);
      final rec = EngineRecommendation.fromJson(json, storedId: recId);
      if (isClosed) return;
      emit(
        RecommendationDetailState(
          phase: LoadPhase.loaded,
          recommendation: rec,
          raw: json,
        ),
      );
    } catch (e) {
      if (isClosed) return;
      emit(
        RecommendationDetailState(
          phase: LoadPhase.failed,
          error: ApiException.from(e),
        ),
      );
    }
  }
}

// ═══════════════════════════════════════════════════════════════════
// التغذية الراجعة (قبول/رفض)
// ═══════════════════════════════════════════════════════════════════

enum FeedbackPhase { idle, submitting, recorded, failed }

class OutcomeFeedbackState {
  const OutcomeFeedbackState({this.phase = FeedbackPhase.idle, this.error});
  final FeedbackPhase phase;
  final ApiException? error;
}

/// نيّة تغذية واحدة = مفتاح واحد يُولَّد عند فتح الورقة ويُعاد في كلّ محاولة،
/// فلا يُسجَّل القبول/الرفض مرّتين إن ضاعت استجابة الخادم.
class OutcomeFeedbackCubit extends Cubit<OutcomeFeedbackState> {
  OutcomeFeedbackCubit(
    this._api, {
    required this.accepted,
    required this.crop,
    required this.fieldId,
    this.farmId,
    this.seasonId,
    this.recommendationId,
    this.predictedYieldTHa,
    IdempotencyKey? idempotencyKey,
  }) : idempotencyKey = idempotencyKey ?? IdempotencyKey.generate(),
       super(const OutcomeFeedbackState());

  final AdvisorApi _api;
  final bool accepted;
  final String crop;
  final String fieldId;
  final String? farmId;
  final String? seasonId;
  final String? recommendationId;
  final double? predictedYieldTHa;
  final IdempotencyKey idempotencyKey;

  Future<void> submit() async {
    if (state.phase == FeedbackPhase.submitting ||
        state.phase == FeedbackPhase.recorded) {
      return;
    }
    emit(const OutcomeFeedbackState(phase: FeedbackPhase.submitting));
    try {
      await _api.recordRecommendationOutcome(
        crop: crop,
        fieldId: fieldId,
        farmId: farmId,
        seasonId: seasonId,
        recommendationId: recommendationId,
        predictedYieldTHa: predictedYieldTHa,
        accepted: accepted,
        idempotencyKey: idempotencyKey,
      );
      if (isClosed) return;
      emit(const OutcomeFeedbackState(phase: FeedbackPhase.recorded));
    } catch (e) {
      if (isClosed) return;
      emit(
        OutcomeFeedbackState(
          phase: FeedbackPhase.failed,
          error: ApiException.from(e),
        ),
      );
    }
  }
}
