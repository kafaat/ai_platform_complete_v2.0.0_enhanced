// SAHOOL — App.tsx (انظر VERSION و frontend/package.json لرقم الإصدار القانونيّ)
// ترحيل إلى React Router + قشرة FieldView: التوجيه القائم على الحالة سابقاً
// (page/setPage) صار محوّلاً رقيقاً فوق الراوتر — page يُشتقّ من مسار URL،
// و setPage = navigate(path). هذا يحفظ renderPage() وكلّ الصفحات (٦٦) بلا
// إعادة كتابة، ويُمكّن الروابط العميقة وزرّ الرجوع، مع حفظ كلّ البوّابات
// (canAccess + isPageEnabled) كما هي تماماً.
import { useEffect, Suspense, lazy, useCallback, useRef } from 'react';
import { Routes, Route, Navigate, useLocation, useNavigate } from 'react-router';
import { Loader2, Shield } from 'lucide-react';
import { useAuthStore } from './hooks/useAuth';
import { useFarms } from './hooks/useApi';
import { useTenantConfig } from './hooks/useTenantConfig';
import { useTheme } from './hooks/useTheme';
import { toastStore, wsService } from './services/websocket';
import ToastContainer from './components/ToastContainer';
import { canAccess, canCreateFarm } from './lib/permissions';
import { isPageEnabled } from './lib/featureFlags';
import { ALL_ROUTES, pageForPath, pathForPage } from './lib/routes';
import { RESET_PASSWORD_PATH, authScreenFor, resetTokenFor } from './lib/authScreens';
import AppShell from './components/shell/AppShell';
import { FeatureDisabledState, LoadingState } from './components/StateViews';
import { isRuntimePageEnabled, useFeatureRegistry } from './hooks/useFeatureRegistry';

// ── Error Boundary ──────────────────────────────────────────
import React from 'react';
class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { hasError: boolean; error?: Error }
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false, error: undefined };
  }
  static getDerivedStateFromError(error: Error) { return { hasError: true, error }; }
  componentDidCatch(error: Error, info: React.ErrorInfo) { console.error('SAHOOL Error:', error, info); }
  render() {
    if (this.state.hasError) return (
      <div style={{display:'flex',flexDirection:'column',alignItems:'center',justifyContent:'center',
        height:'100vh',background:'#0f1117',color:'#fff',gap:16}}>
        <div style={{fontSize:48}}>🌿</div>
        <h2>حدث خطأ غير متوقع</h2>
        <p style={{color:'#9ca3af'}}>{this.state.error?.message}</p>
        <button onClick={() => window.location.reload()}
          style={{padding:'8px 16px',background:'#10b981',border:'none',borderRadius:8,color:'#fff',cursor:'pointer'}}>
          إعادة التحميل
        </button>
      </div>
    );
    return this.props.children;
  }
}


const LoginPage           = lazy(() => import('./pages/LoginPage'));
const SignupPage          = lazy(() => import('./pages/SignupPage'));
const AcceptInvitationPage = lazy(() => import('./pages/AcceptInvitationPage'));
const DashboardPage       = lazy(() => import('./sections/DashboardPage'));
const SatellitePage       = lazy(() => import('./sections/SatellitePage'));
const MyFieldsPage        = lazy(() => import('./sections/MyFieldsPage'));
const AnalyticsPage       = lazy(() => import('./sections/AnalyticsPage'));
const AlertSystemPage     = lazy(() => import('./sections/AlertSystemPage'));
const ReportsPage         = lazy(() => import('./sections/ReportsPage'));
const SQLWorkspacePage    = lazy(() => import('./sections/SQLWorkspacePage'));
const ChatbotPage         = lazy(() => import('./sections/ChatbotPage').then(m => ({ default: m.ChatbotPage })));
const HybridIndexPage     = lazy(() => import('./sections/HybridIndexPage').then(m => ({ default: m.HybridIndexPage })));
const SettingsPage        = lazy(() => import('./sections/SettingsPage'));
const TasksPage           = lazy(() => import('./sections/TasksPage'));
const ActivitiesPage      = lazy(() => import('./sections/ActivitiesPage'));
const RecommendationPage  = lazy(() => import('./sections/RecommendationPage'));
const SpatialIndicatorsPage = lazy(() => import('./sections/SpatialIndicatorsPage'));
const IrrigationWaterPage = lazy(() => import('./sections/IrrigationWaterPage'));
const LabSamplingPage = lazy(() => import('./sections/LabSamplingPage'));
const IrrigationPlanPage = lazy(() => import('./sections/IrrigationPlanPage'));
const WaterTwinPage = lazy(() => import('./sections/WaterTwinPage'));
const EtcDualPage = lazy(() => import('./sections/EtcDualPage'));
const CropStatePage = lazy(() => import('./sections/CropStatePage'));
const VarietyCatalogPage = lazy(() => import('./sections/VarietyCatalogPage'));
const ScenarioComparePage = lazy(() => import('./sections/ScenarioComparePage'));
const NlGisPage = lazy(() => import('./sections/NlGisPage'));
const GisToolsPage = lazy(() => import('./sections/GisToolsPage'));
const PortfolioPage = lazy(() => import('./sections/PortfolioPage'));
const PortfolioCommandPage = lazy(() => import('./sections/PortfolioCommandPage'));
const CalibrationPage = lazy(() => import('./sections/CalibrationPage'));
const CalibrationWorkbenchPage = lazy(() => import('./sections/CalibrationWorkbenchPage'));
const LineagePage = lazy(() => import('./sections/LineagePage'));
const EvidenceMapPage = lazy(() => import('./sections/EvidenceMapPage'));
const DeviceTwinPage = lazy(() => import('./sections/DeviceTwinPage'));
const ReplayMapPage = lazy(() => import('./sections/ReplayMapPage'));
const LearningDashboardPage = lazy(() => import('./sections/LearningDashboardPage'));
const DecisionStudioPage = lazy(() => import('./sections/DecisionStudioPage'));
const DecisionConfidencePage = lazy(() => import('./sections/DecisionConfidencePage'));
const ExecutionFeedbackPage = lazy(() => import('./sections/ExecutionFeedbackPage'));
const AgronomicTimelinePage = lazy(() => import('./sections/AgronomicTimelinePage'));
const PestEscalationPage  = lazy(() => import('./sections/PestEscalationPage'));
const FieldIntelligencePage = lazy(() => import('./sections/FieldIntelligencePage'));
const InventoryPage       = lazy(() => import('./sections/InventoryPage'));
const SimpleFarmBookPage  = lazy(() => import('./sections/SimpleFarmBookPage'));
const EquipmentPage       = lazy(() => import('./sections/EquipmentPage'));
const DevicesPage         = lazy(() => import('./sections/DevicesPage'));
const IrrigationOpsPage   = lazy(() => import('./sections/IrrigationOpsPage'));
const IrrigationNetworkPage = lazy(() => import('./sections/IrrigationNetworkPage'));
const IrrigationEngineeringPage = lazy(() => import('./sections/IrrigationEngineeringPage'));
const WeatherAdvicePage   = lazy(() => import('./sections/WeatherAdvicePage'));
const MasterDataPage      = lazy(() => import('./sections/MasterDataPage'));
const DocumentsPage       = lazy(() => import('./sections/DocumentsPage'));
const GovernancePage      = lazy(() => import('./sections/GovernancePage'));
const FarmCreatePage      = lazy(() => import('./sections/FarmCreatePage'));
const FieldAppPreview     = lazy(() => import('./sections/FieldAppPreview'));
const OperationCommand    = lazy(() => import('./sections/OperationCommand'));
// Map Hub الموحّد (المرحلة 1) — السطح الأساسيّ «الحقول والخريطة» طراز FieldView:
// قائمة حقول باحثة + خريطة طبقات/مقارنة/رسم/دبابيس + درج تفاصيل + إنشاء داخل المركز،
// مع وضع تضاريس 3D كسول. يَخلُف FieldManagementPage كافتراضيّ لصفحة fields.
const MapHub              = lazy(() => import('./sections/MapHub'));
const FarmMapOverview     = lazy(() => import('./sections/FarmMapOverview'));
const FieldWorkspaceRouteShell = lazy(() => import('./sections/FieldWorkspaceRouteShell'));
const FieldTasksCabin     = lazy(() => import('./sections/FieldTasksCabin'));
const RecommendationFlow  = lazy(() => import('./sections/RecommendationFlow'));
const HybridMonitor       = lazy(() => import('./sections/HybridMonitor'));
const AnalyzeCabin        = lazy(() => import('./sections/AnalyzeCabin'));
const SetupCabin          = lazy(() => import('./sections/SetupCabin'));
const UnifiedCabin        = lazy(() => import('./sections/UnifiedCabin'));
const FieldRanking        = lazy(() => import('./sections/FieldRanking'));
const ProblemFields       = lazy(() => import('./sections/ProblemFields'));
const EconomicsDashboard  = lazy(() => import('./sections/EconomicsDashboard'));
const YieldAnalysisPage   = lazy(() => import('./sections/YieldAnalysisPage'));
const PhenologyView       = lazy(() => import('./sections/PhenologyView'));
const ScoutingView        = lazy(() => import('./sections/ScoutingView'));
const PrescriptionBuilderPage = lazy(() => import('./sections/PrescriptionBuilderPage'));
const FarmAdvisoryReport  = lazy(() => import('./sections/FarmAdvisoryReport'));
const OperationCenterWallPage = lazy(() => import('./sections/OperationCenterWallPage'));
const AdminRuntimePage = lazy(() => import('./sections/AdminRuntimePage'));
const ManagerConsolePage = lazy(() => import('./sections/ManagerConsolePage'));
const DecisionRuntimePage = lazy(() => import('./sections/DecisionRuntimePage'));
const GisExpertPage = lazy(() => import('./sections/GisExpertPage'));
const ApprovalsConsolePage = lazy(() => import('./sections/ApprovalsConsolePage'));
const AgroZonesPanel = lazy(() => import('./components/agrozones/AgroZonesPanel'));
const YemeniCalendarPanel = lazy(() => import('./components/calendars/YemeniCalendarPanel'));
const ClimateAnalogsPanel = lazy(() => import('./components/climate/ClimateAnalogsPanel'));
const SeasonRecordEntryPage = lazy(() => import('./sections/SeasonRecordEntryPage'));

export type PageId =
  | 'dashboard' | 'hybrid-index' | 'satellite' | 'fields' | 'farm-map' | 'field-workspace'
  | 'analytics' | 'alerts' | 'reports' | 'chatbot'
  | 'tasks' | 'settings' | 'recommendations' | 'spatial-indicators'
  | 'lab-sampling' | 'irrigation' | 'irrigation-plan' | 'water-twin' | 'etc-dual' | 'crop-state' | 'scenario-compare' | 'nl-gis' | 'portfolio' | 'portfolio-command' | 'calibration' | 'calibration-workbench' | 'lineage' | 'evidence-map' | 'replay-map' | 'learning-dashboard' | 'decision-studio' | 'decision-confidence' | 'decision-runtime' | 'execution-feedback' | 'agronomic-timeline' | 'pest-escalation' | 'field-intelligence'
  | 'inventory' | 'farm-book' | 'equipment' | 'devices' | 'device-twin' | 'irrigation-ops' | 'irrigation-network' | 'irrigation-engineering'
  | 'activities' | 'master-data' | 'documents' | 'governance' | 'admin-runtime' | 'approvals-console' | 'manager-console'
  | 'weather-advice' | 'field-app' | 'command' | 'map-center' | 'tasks-cabin' | 'rec-flow' | 'hybrid-monitor' | 'analyze-cabin' | 'setup-cabin' | 'unified-cabin' | 'field-ranking' | 'problem-fields' | 'economics' | 'yield-analysis' | 'phenology' | 'scouting' | 'prescriptions' | 'advisory-report'
  | 'operations-wall' | 'sql-workspace' | 'gis-tools' | 'gis-expert' | 'season-record-entry'
  | 'agro-zones' | 'yemeni-calendars' | 'climate-analogs' | 'varieties';

// ملاحظة ترحيل: FEATURE_FLAGS و isPageEnabled انتقلا إلى `lib/featureFlags.ts`،
// وبنية القائمة (المجموعات) انتقلت إلى سجلّ المسارات `lib/routes.ts` (بنية معلومات
// جديدة بأقسام). القشرة (NavRail/ContextBar/MobileTabBar) تُشتقّ منهما، و App هنا
// يبقى محوّلاً للتوجيه فوق الراوتر مع حفظ renderPage وكلّ البوّابات.

function Loader() {
  return (
    <ErrorBoundary>
    <div className="flex items-center justify-center h-64">
      <Loader2 className="w-8 h-8 text-emerald-500 animate-spin" />
    </div>
  </ErrorBoundary>
  );
}

// ملاحظة ترحيل: مكوّنا Sidebar/TopBar السابقان حلّ محلّهما القشرة الجديدة
// (components/shell/*): NavRail + ContextBar + MobileTabBar، مُشتقّة من lib/routes.ts.


export default function App() {
  const { isAuthenticated, user, isDemoMode, logout, token } = useAuthStore();
  // سجلّ الميزات الحيّ من الخلفيّة (fail-open حتى التحميل) — يُغذّي حارس الصفحات المتقدّمة.
  const featureRegistry = useFeatureRegistry();
  // السمة (فاتح/داكن) على مستوى الجذر — تُطبَّق على <html> وتُحفظ في localStorage.
  const { theme, setTheme } = useTheme();
  // بوّابة التأهيل: بعد المصادقة نفحص وجود مزرعة. مُعطَّلة قبل المصادقة وفي الوضع
  // التجريبيّ (لا تُطلق الطلب، فالاستعلام لا يعمل إلا حين isAuthenticated && !isDemoMode).
  const farms = useFarms(isAuthenticated && !isDemoMode);
  // تكوين المستأجِر (#206) — أفضل-جهد. null ⇒ تبقى الواجهة على الافتراضيّات تماماً.
  const tenantConfig = useTenantConfig();
  const branding = tenantConfig.data?.branding ?? null;
  // اللون الأساسيّ للمستأجِر كمتغيّر CSS تراكُبيّ (--tenant-primary). نضبطه فقط حين
  // يوفّره التكوين، ونُزيله عند غيابه كي يعود السلوك الافتراضيّ (لا تلوين عالق).
  useEffect(() => {
    const root = document.documentElement;
    const color = branding?.primary_color;
    if (color) root.style.setProperty('--tenant-primary', color);
    else root.style.removeProperty('--tenant-primary');
  }, [branding?.primary_color]);
  // ── محوّل التوجيه (Router Adapter) ──────────────────────────────
  // page يُشتقّ من مسار URL الحاليّ (مصدر الحقيقة)؛ المسار المجهول/القديم يقع
  // على 'dashboard' (تُعيد <Routes> توجيهه لـ«/»). setPage يصبح navigate(path)
  // — فتُبقي الصفحات (التي تستدعي setPage) عاملةً بلا تعديل، مع روابط عميقة ورجوع.
  const location = useLocation();
  const navigate = useNavigate();
  const page: PageId = pageForPath(location.pathname) ?? 'dashboard';
  const setPage = useCallback((p: PageId) => { navigate(pathForPage(p)); }, [navigate]);
  // المسارات العامة تُشتقّ من عنوان المتصفح بدلاً من حالة مؤقتة تُفقد بالتحديث.
  // /reset-password?token= (بريد إعادة التعيين وبريد إعداد مالك المستأجِر) يفتح خطوة
  // كلمة المرور الجديدة؛ ?token= على أيّ مسار آخر يبقى دعوة (lib/authScreens).
  const authScreen = authScreenFor(location.pathname, location.search);
  const resetToken = resetTokenFor(location.pathname, location.search);
  // The reset step opened in a signed-in tab keeps its identity if the session ends while it is
  // on screen (the reset itself revokes sessions, so a background /auth/ call can answer 401).
  // Without a shared key, logout swapped in a fresh LoginPage keyed by the token-less path,
  // replacing «تم تغيير كلمة المرور بنجاح» (or a half-typed password) with the request form.
  const onResetPath = location.pathname.replace(/\/+$/, '') === RESET_PASSWORD_PATH;
  const resetStepKey = useRef<string | null>(null);
  if (!onResetPath) resetStepKey.current = null;
  const goToLogin = () => navigate('/login');
  // Browser history state preserves a non-secret typed address without putting it in a URL.
  const recoveryEmail = typeof location.state?.email === 'string' ? location.state.email : '';

  // Connect WebSocket after login — بهويّة المستخدم الفعليّة (لا الثابت 1 الذي كان
  // يسرّب إشعارات المستخدم 1 للجميع). بلا id: لا نتّصل (الخادم يجب أن يتحقّق بالتوكن).
  useEffect(() => {
    if (isAuthenticated && user?.id) {
      wsService.connect(user.id);
      wsService.requestNotificationPermission();
    } else {
      wsService.disconnect();
    }
    return () => wsService.disconnect();
  }, [isAuthenticated, user?.id, token]);

  // R10: تفريغ طابور الرسوم المحفوظة دون اتّصال — عند البدء، وعند تجدّد الجلسة (تغيّر
  // token يُعيد التشغيل)، وعند `online`، ودوريّاً بـbackoff. استيراد كسول لا يمسّ الحزمة الأولى.
  useEffect(() => {
    if (!isAuthenticated || isDemoMode || !token) return undefined;
    let stop: (() => void) | null = null;
    let cancelled = false;
    void import('./components/maphub/drawing/drawingFeatureApi').then((m) => {
      if (cancelled) return;
      stop = m.startOfflineDrawingAutoSync({
        onAuthRequired: (s) => toastStore.add('warning', 'سجّل الدخول لمزامنة الرسوم',
          `${s.pending + s.authRequired} رسمة محفوظة محلياً بانتظار الرفع — لم تُفقَد.`),
      });
    }).catch(() => { /* تعذّر تحميل الوحدة: يبقى الطابور محفوظاً للمرّة القادمة */ });
    return () => { cancelled = true; stop?.(); };
  }, [isAuthenticated, isDemoMode, token]);

  // (إغلاق درج الموبايل عند تغيّر المسار انتقل إلى AppShell.)

  // خروج فعليّ عند انتهاء الجلسة (Phase 2): api.ts يُطلق 'sahool:auth:unauthorized'
  // عند 401 أو عند اكتشاف توكن منتهٍ محلياً. نُحوّل ذلك إلى logout فترجع الواجهة
  // لشاشة الدخول (سابقاً كان الحدث بلا مستمع فيبقى التطبيق عالقاً بلا توكن). وضع
  // التجريب مُستثنى: لا نُخرج المستخدم التجريبيّ على 401 خلفيّ (توكنه وهميّ أصلاً).
  useEffect(() => {
    const onUnauthorized = () => { if (!isDemoMode) logout(); };
    window.addEventListener('sahool:auth:unauthorized', onUnauthorized);
    return () => window.removeEventListener('sahool:auth:unauthorized', onUnauthorized);
  }, [isDemoMode, logout]);

  // A reset link opened in a tab that still holds a session: show the new-password
  // step anyway. Without this, the signed-in router's catch-all sent the link to /
  // and the password could not be changed. The session ends only after the reset
  // succeeds, when the user goes back to sign in with the new password.
  if (isAuthenticated && authScreen === 'reset-password') {
    resetStepKey.current = 'reset-password-with-session';
    return (
      <>
        <Suspense fallback={<Loader />}>
          <LoginPage
            key={resetStepKey.current}
            initialView="reset-confirm"
            initialToken={resetToken}
            onLogin={() => { void logout(); navigate('/login'); }}
          />
        </Suspense>
        <ToastContainer />
      </>
    );
  }

  if (!isAuthenticated) {
    return (
      <>
        <Suspense fallback={<Loader />}>
          {authScreen === 'accept-invitation'
            ? <AcceptInvitationPage onLogin={goToLogin} />
            : authScreen === 'signup'
              ? <SignupPage onLogin={goToLogin} />
              : <LoginPage
                  key={resetStepKey.current ?? authScreen}
                  initialView={resetStepKey.current || authScreen === 'reset-password'
                    ? 'reset-confirm'
                    : authScreen === 'forgot-password' ? 'reset-request' : 'login'}
                  initialToken={resetToken}
                  initialEmail={recoveryEmail}
                  onLogin={goToLogin}
                  onSignup={() => navigate('/signup')}
                  onForgotPassword={(email) => navigate('/forgot-password', { state: { email } })}
                />}
        </Suspense>
        <ToastContainer />
      </>
    );
  }

  // بوّابة التأهيل الإجباريّة: مستخدم مُصادَق لكن بلا مزرعة لا يبلغ اللوحة حتى ينشئ
  // واحدة. الوضع التجريبيّ يتجاوزها (الاستعلام مُعطَّل ⇒ يبقى pending ⇒ نتخطّاه صراحةً).
  // أثناء جلب القائمة نُظهر تحميلاً. عند الخطأ (503/انقطاع) لا نحبس المستخدم — نمرّره
  // للّوحة (الصفحات نفسها تعرض حالات خطأ صادقة)، فلا نقفل التطبيق على عطل قاعدة عابر.
  // البوّابة لمن يملك farm:create (owner) فقط — غير المالك لا يُحبَس في إنشاء
  // مزرعة لا يستطيع إكمالها (403)؛ يمرّ مباشرةً للوحة (صفحاته تعرض حالاتها).
  if (!isDemoMode && canCreateFarm(user?.role)) {
    if (farms.isLoading) {
      return (
        <ErrorBoundary>
          <div className="flex items-center justify-center h-screen" style={{ background: '#0f1117' }}>
            <LoadingState message="جارٍ تحضير مزرعتك…" />
          </div>
          <ToastContainer />
        </ErrorBoundary>
      );
    }
    if (farms.isSuccess && (farms.data?.length ?? 0) === 0) {
      return (
        <ErrorBoundary>
          <div className="min-h-screen overflow-y-auto p-4 md:p-8" style={{ background: '#0f1117' }}>
            <Suspense fallback={<Loader />}>
              {/* عند النجاح يُبطَل كاش المزارع ⇒ farms.data يمتلئ ⇒ تتجاوز البوّابة تلقائيّاً */}
              <FarmCreatePage onCreated={() => farms.refetch()} />
            </Suspense>
          </div>
          <ToastContainer />
        </ErrorBoundary>
      );
    }
  }

  // بوّابة موحّدة لأيّ صفحة مستهدَفة: RBAC (canAccess) ثمّ علم الميزة (بناء + وقت‌تشغيل).
  // مُستخرَجة كي تشترك فيها renderPage والمساراتُ الديناميكيّة (workspace) فلا يلتفّ أيّ
  // مسار حول الحارس (F-UI-01: كان /fields/:id/workspace و/field/:id/workspace يعرضان
  // الورشة مباشرةً متجاوزَين canAccess وعلم الميزة).
  const guardPage = (targetPage: PageId, node: React.ReactNode): React.ReactNode => {
    // حارس RBAC: صفحة لا يحقّ للدور فتحها (عبر زر/رابط/مسار عميق) تُمنَع صراحةً.
    if (!canAccess(user?.role, targetPage)) {
      return (
        <div className="flex flex-col items-center justify-center h-64 text-center" dir="rtl">
          <Shield className="w-10 h-10 text-amber-500 mb-3" />
          <h2 className="text-lg font-bold text-slate-100">لا تملك صلاحيّة هذه الصفحة</h2>
          <p className="text-sm text-slate-400 mt-1">دورك الحاليّ لا يسمح بالوصول إلى هذا القسم.</p>
          <button onClick={() => setPage('dashboard')}
            className="mt-4 px-4 py-2 rounded-lg text-sm text-emerald-400 border border-emerald-900 hover:bg-emerald-950">
            العودة للوحة المعلومات
          </button>
        </div>
      );
    }
    // حارس الميزة: صفحة محجوبة خلف علم مُطفأ (لا خلفيّة جاهزة) ⇒ لافتة صريحة بدل
    // شاشة مكسورة. تبقى في اتّحاد PageId والمُصيِّر؛ تُعاد بالتفعيل (VITE_ENABLE_*).
    if (!isPageEnabled(targetPage) || !isRuntimePageEnabled(targetPage, featureRegistry)) {
      return (
        <div className="max-w-3xl mx-auto py-8" dir="rtl">
          <FeatureDisabledState page={targetPage} />
          <button onClick={() => setPage('dashboard')}
            className="mt-4 px-4 py-2 rounded-lg text-sm text-emerald-400 border border-emerald-900 hover:bg-emerald-950">
            العودة للوحة المعلومات
          </button>
        </div>
      );
    }
    return node;
  };

  const renderPage = () => {
    const content = ((): React.ReactNode => {
    switch(page) {
      case 'dashboard':    return <DashboardPage setPage={setPage} />;
      case 'command':      return <OperationCommand />;
      // مركز الخرائط: السطح الموحّد الجديد (Map Hub). FieldMapCenter السابق يبقى
      // مُستورَداً ومتاحاً (يُحتفَظ به مرجعاً) لكنّ الـMap Hub يَخلُفه افتراضيّاً.
      case 'map-center':   return <MapHub />;
      case 'farm-map':     return <FarmMapOverview />;
      case 'season-record-entry': return <SeasonRecordEntryPage />;
      case 'field-workspace': return <FieldWorkspaceRouteShell />;
      case 'tasks-cabin':  return <FieldTasksCabin />;
      case 'rec-flow':     return <RecommendationFlow />;
      case 'hybrid-monitor': return <HybridMonitor />;
      case 'analyze-cabin': return <AnalyzeCabin />;
      case 'setup-cabin': return <SetupCabin />;
      case 'unified-cabin': return <UnifiedCabin />;
      case 'field-ranking': return <FieldRanking />;
      case 'problem-fields': return <ProblemFields />;
      case 'economics':    return <EconomicsDashboard />;
      case 'yield-analysis': return <YieldAnalysisPage />;
      case 'phenology':    return <PhenologyView />;
      case 'scouting':     return <ScoutingView />;
      case 'prescriptions': return <PrescriptionBuilderPage />;
      case 'advisory-report': return <FarmAdvisoryReport />;
      case 'operations-wall': return <OperationCenterWallPage />;
      case 'field-app':    return <FieldAppPreview />;
      case 'hybrid-index': return <HybridIndexPage />;
      case 'satellite':    return <SatellitePage />;
      // «الحقول والخريطة»: المرحلة 1 تجعل Map Hub الموحّد السطح الأساسيّ.
      // FieldManagementPage السابق باقٍ في الشجرة لكنّه غير مُستورَد هنا، فلا يصل إليه مسار.
      // الـMap Hub يَخلُفه (يشمل إنشاء/استيراد الحقل داخله)، وتشغيل محاكاة الموسم الذي كان
      // فيه صار في HybridIndexPage عبر SeasonSimulationDialog.
      case 'fields':       return <MyFieldsPage />;
      case 'recommendations': return <RecommendationPage />;
      case 'lab-sampling': return <LabSamplingPage />;
      case 'irrigation':   return <IrrigationWaterPage />;
      case 'irrigation-plan': return <IrrigationPlanPage />;
      case 'water-twin': return <WaterTwinPage />;
      case 'etc-dual': return <EtcDualPage />;
      case 'crop-state': return <CropStatePage />;
      case 'varieties': return <VarietyCatalogPage />;
      case 'scenario-compare': return <ScenarioComparePage />;
      case 'nl-gis': return <NlGisPage />;
      case 'sql-workspace': return <SQLWorkspacePage />;
      case 'gis-tools': return <GisToolsPage />;
      case 'portfolio': return <PortfolioPage />;
      case 'portfolio-command': return <PortfolioCommandPage />;
      case 'calibration': return <CalibrationPage />;
      case 'calibration-workbench': return <CalibrationWorkbenchPage />;
      case 'lineage': return <LineagePage />;
      case 'evidence-map': return <EvidenceMapPage />;
      case 'replay-map': return <ReplayMapPage />;
      case 'learning-dashboard': return <LearningDashboardPage />;
      case 'decision-studio': return <DecisionStudioPage />;
      case 'decision-confidence': return <DecisionConfidencePage />;
      case 'execution-feedback': return <ExecutionFeedbackPage />;
      case 'agronomic-timeline': return <AgronomicTimelinePage />;
      case 'pest-escalation': return <PestEscalationPage />;
      case 'field-intelligence': return <FieldIntelligencePage />;
      case 'spatial-indicators': return <SpatialIndicatorsPage />;
      case 'inventory':    return <InventoryPage />;
      case 'farm-book':    return <SimpleFarmBookPage />;
      case 'equipment':    return <EquipmentPage />;
      case 'devices':      return <DevicesPage />;
      case 'device-twin':  return <DeviceTwinPage />;
      case 'irrigation-ops': return <IrrigationOpsPage />;
      case 'irrigation-network': return <IrrigationNetworkPage />;
      case 'irrigation-engineering': return <IrrigationEngineeringPage />;
      case 'weather-advice': return <WeatherAdvicePage />;
      case 'agro-zones':   return <AgroZonesPanel />;
      case 'yemeni-calendars': return <YemeniCalendarPanel />;
      case 'climate-analogs': return <ClimateAnalogsPanel />;
      case 'master-data':  return <MasterDataPage />;
      case 'documents':    return <DocumentsPage />;
      case 'governance':   return <GovernancePage />;
      case 'admin-runtime': return <AdminRuntimePage />;
      case 'approvals-console': return <ApprovalsConsolePage />;
      case 'manager-console': return <ManagerConsolePage />;
      case 'decision-runtime': return <DecisionRuntimePage />;
      case 'gis-expert': return <GisExpertPage />;
      case 'tasks':        return <TasksPage />;
      case 'activities':   return <ActivitiesPage />;
      case 'analytics':    return <AnalyticsPage />;
      case 'alerts':       return <AlertSystemPage />;
      case 'reports':      return <ReportsPage />;
      case 'chatbot':      return <ChatbotPage />;
      case 'settings':     return <SettingsPage />;
      default:             return <DashboardPage setPage={setPage} />;
    }
    })();
    return guardPage(page, content);
  };

  // محتوى الصفحة الحاليّة (نفس renderPage السابق) ملفوفاً بـSuspense — هدف عرض
  // واحد لكلّ مسار مُسجَّل (page مُشتقّ من URL، فالمحتوى يتبع المسار تلقائيّاً).
  const pageContent = <Suspense fallback={<Loader />}>{renderPage()}</Suspense>;

  return (
    <ErrorBoundary>
    <>
      <AppShell
        theme={theme} setTheme={setTheme}
        tenantName={branding?.name_ar ?? null} tenantLogo={branding?.logo_url ?? null}
      >
        {/* جدول المسارات: كلّ مسار مُسجَّل يعرض نفس محتوى renderPage (المُصيِّر القديم
            سليم بالكامل). المسار المجهول/القديم ⇒ إعادة توجيه إلى «/». بوّابات RBAC
            وعلم الميزة تبقى داخل renderPage تماماً كما كانت (لا تغيير في السياسة). */}
        <Routes>
          {ALL_ROUTES.map((r) => (
            <Route key={r.id} path={r.path} element={pageContent} />
          ))}
          {/* المساران الديناميكيّان للورشة يمرّان الآن عبر guardPage('field-workspace')
              (RBAC + علم الميزة) بدل عرض الورشة مباشرةً — إغلاق التفافة F-UI-01. */}
          <Route path="/fields/:fieldId/workspace"
            element={<Suspense fallback={<Loader />}>{guardPage('field-workspace', <FieldWorkspaceRouteShell />)}</Suspense>} />
          <Route path="/field/:fieldId/workspace"
            element={<Suspense fallback={<Loader />}>{guardPage('field-workspace', <FieldWorkspaceRouteShell />)}</Suspense>} />
          <Route path="/health/timeline" element={pageContent} />
          <Route path="/health/temporal-indicators" element={pageContent} />
          <Route path="/health/indicators/timeline" element={pageContent} />
          <Route path="/health/spatial-indicators" element={pageContent} />
          <Route path="/health/indicators/spatial" element={pageContent} />
          <Route path="/health/growth-stages" element={pageContent} />
          <Route path="/health/growth" element={pageContent} />
          <Route path="/health/prescription-builder" element={pageContent} />
          <Route path="/health/soil-water-sampling" element={pageContent} />
          <Route path="/health/soil-water" element={pageContent} />
          <Route path="/irrigation/water-analysis" element={pageContent} />
          <Route path="/irrigation/predicted-plan" element={pageContent} />
          <Route path="/analysis/advanced" element={pageContent} />
          <Route path="/analysis/roi" element={pageContent} />

          <Route path="/health/indicator-timeline" element={pageContent} />
          <Route path="/health/phenology-stages" element={pageContent} />
          <Route path="/crop/growth-stages" element={pageContent} />
          <Route path="/crop/phenology" element={pageContent} />
          <Route path="/health/prescription" element={pageContent} />
          <Route path="/health/prescriptions-builder" element={pageContent} />
          <Route path="/irrigation/water" element={pageContent} />
          <Route path="/irrigation/water-quality" element={pageContent} />
          <Route path="/irrigation/water-twin" element={pageContent} />
          <Route path="/irrigation/twin" element={pageContent} />
          <Route path="/irrigation/etc-dual" element={pageContent} />
          <Route path="/irrigation/fao56" element={pageContent} />
          <Route path="/analysis/yield-analysis" element={pageContent} />
          <Route path="/analysis/field-rankings" element={pageContent} />
          <Route path="/analysis/problems" element={pageContent} />
          <Route path="/analysis/economics-roi" element={pageContent} />
          <Route path="/ops/iot" element={pageContent} />
          <Route path="/ops/iot-devices" element={pageContent} />
          <Route path="/ops/operational-irrigation" element={pageContent} />
          <Route path="/ops/irrigation-network" element={pageContent} />
          <Route path="/admin/manager" element={pageContent} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </AppShell>
      {/* Toast overlay — يظهر فوق كل شيء */}
      <ToastContainer />
    </>
    </ErrorBoundary>
  );
}
