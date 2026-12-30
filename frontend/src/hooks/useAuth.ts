import { clearOfflineQuoteDraft } from '../lib/offlineQuoteDraft';
// ═══════════════════════════════════════════════════════════════
// SAHOOL v8.0 — useAuth.ts (Zustand + persist)
// ═══════════════════════════════════════════════════════════════
import { create } from 'zustand';
import { createJSONStorage, persist } from 'zustand/middleware';
import { login as apiLogin, register as apiRegister, acceptInvitation as apiAcceptInvitation, getCurrentUser as apiGetCurrentUser, logout as apiLogout } from '../services/api';

interface AuthUser {
  id?: number;
  email: string;
  full_name?: string;
  role: string;
  tenant_id?: string;
}

interface AuthState {
  token: string | null;
  tenantId: string | null;
  user: AuthUser | null;
  isAuthenticated: boolean;
  isDemoMode: boolean;
  // Actions
  login: (email: string, password: string, mfaCode?: string) => Promise<void>;
  signup: (data: { full_name: string; email: string; password: string }) => Promise<void>;
  acceptInvite: (data: { token: string; password: string; full_name: string }) => Promise<void>;
  loginDemo: () => void;
  // يمسح الحالة المحلّيّة فوراً ثمّ يُبطل الجلسة خادميّاً (أفضل-جهد، لا يرمي).
  logout: () => Promise<void>;
  setTenant: (id: string) => void;
  // يُعيد قراءة المستخدم الحاليّ من الخادم (GET /api/v1/me) — يُحدّث الدور بعد
  // تغييره إداريّاً (يكمّل «أعضاء الفريق والأدوار»: الخادم يُبطل الجلسة، وهذا
  // يجلب الدور الجديد فوراً بلا خروج/دخول). لا يُغيّر شيئاً في وضع التجريب.
  refreshUser: () => Promise<void>;
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set, get) => ({
      token: null,
      tenantId: null,
      user: null,
      isAuthenticated: false,
      isDemoMode: false,

      login: async (email: string, password: string, mfaCode?: string) => {
        // mfaCode اختياريّ — يُمرَّر فقط للحسابات المُفعّل لها MFA. الخادم يرفض
        // بـ401 + X-MFA-Required إن لزم رمز ولم يُرسَل (يلتقطه LoginPage).
        const data = await apiLogin({ email, password, ...(mfaCode ? { mfa_code: mfaCode } : {}) });
        const token    = data.access_token;
        // Fail-closed (forensic F-01): never fabricate a 'default' tenant from a malformed
        // auth response — reject the login so the app cannot enter a bogus tenant context.
        const tenantId = data.user?.tenant_id || data.tenant_id;
        if (!token || !tenantId) throw new Error('auth response missing token or tenant identity');
        const user: AuthUser = {
          id: data.user?.id,
          email: data.user?.email || email,
          full_name: data.user?.full_name,
          // Missing claims must not become a tenant worker or viewer.
          role: data.user?.role || data.role || '',
          // احمل tenant_id على user (كما signup/acceptInvite) — كان غيابه يجعل
          // hooks تقرأ user?.tenant_id فتحصل على 'default' بعد تسجيل دخول سليم (F5-02).
          tenant_id: tenantId,
        };
        // التوكن في sessionStorage فقط (لا localStorage) — يقرؤه الـ interceptor.
        sessionStorage.setItem('sahool_access_token', token);
        sessionStorage.setItem('sahool_tenant_id', tenantId);
        sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ token, tenantId, user, isAuthenticated: true, isDemoMode: false });
      },

      signup: async (data: { full_name: string; email: string; password: string }) => {
        // تسجيل حقيقيّ → توكن مباشر (دخول تلقائيّ). الدور دائماً farmer خادم-جانبيّاً.
        const res = await apiRegister(data);
        const token    = res.access_token;
        const tenantId = res.user?.tenant_id || res.tenant_id;
        if (!token || !tenantId) throw new Error('registration response missing token or tenant identity');
        const user: AuthUser = {
          id: res.user?.id,
          email: res.user?.email || data.email,
          full_name: res.user?.full_name || data.full_name,
          role: res.user?.role || res.role || '',
          tenant_id: tenantId,
        };
        sessionStorage.setItem('sahool_access_token', token);
        sessionStorage.setItem('sahool_tenant_id', tenantId);
        sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ token, tenantId, user, isAuthenticated: true, isDemoMode: false });
      },

      acceptInvite: async (data: { token: string; password: string; full_name: string }) => {
        // قبول دعوة → توكن مباشر (دخول تلقائيّ). الدور والمستأجِر من صفّ الدعوة
        // خادم-جانبيّاً (لا يختارهما العميل) — العضو ينضمّ لمستأجِر الداعي بدوره المدعوّ.
        const res = await apiAcceptInvitation(data);
        const token    = res.access_token;
        const tenantId = res.user?.tenant_id || res.tenant_id;
        if (!token || !tenantId) throw new Error('invitation response missing token or tenant identity');
        const user: AuthUser = {
          id: res.user?.id,
          email: res.user?.email || '',
          full_name: res.user?.full_name || data.full_name,
          role: res.user?.role || res.role || '',
          tenant_id: tenantId,
        };
        sessionStorage.setItem('sahool_access_token', token);
        sessionStorage.setItem('sahool_tenant_id', tenantId);
        sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ token, tenantId, user, isAuthenticated: true, isDemoMode: false });
      },

      loginDemo: () => {
        // Fail-closed (forensic P0): the demo session must be unreachable in production builds.
        if (import.meta.env.PROD) {
          throw new Error('demo login is disabled in production');
        }
        const token    = 'demo_token_not_real';
        const tenantId = 'demo_tenant';
        // أمان: وضع التجريب يستخدم farmer لا admin (منع صلاحيات زائفة)
        const user: AuthUser = { email: 'demo@sahool.ye', full_name: 'مستخدم تجريبي', role: 'farmer' };
        sessionStorage.setItem('sahool_access_token', token);
        sessionStorage.setItem('sahool_tenant_id', tenantId);
        sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ token, tenantId, user, isAuthenticated: true, isDemoMode: true });
      },

      logout: () => {
        clearOfflineQuoteDraft();
        // S7 — كان الخروج محلّيّاً فقط ⇒ التوكن وكوكي البلاطات صالحان حتى انتهائهما (60 د).
        // نلتقط التوكن ثمّ نمسح الحالة فوراً (لا ينتظر المستخدم الشبكة)، ثمّ نُبلغ الخادم
        // (/auth/logout: إبطال jti + مسح الكوكي). فشلُه أو مهلتُه لا يُبقيان جلسة محلّيّة.
        const { token, isDemoMode } = get();
        const serverToken = token ?? sessionStorage.getItem('sahool_access_token');
        sessionStorage.removeItem('sahool_access_token');
        sessionStorage.removeItem('sahool_tenant_id');
        sessionStorage.removeItem('sahool_user');
        set({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false });
        // وضع التجريب: توكن وهميّ لا خادم له.
        if (!serverToken || isDemoMode) return Promise.resolve();
        // أفضل-جهد: الحالة المحلّيّة مُسِحت أصلاً؛ لا يرمي أبداً (المستدعون لا ينتظرونه).
        return apiLogout(serverToken).then(
          () => undefined,
          () => undefined,
        );
      },

      setTenant: (id: string) => {
        clearOfflineQuoteDraft();
        sessionStorage.setItem('sahool_tenant_id', id);
        // زامِن user.tenant_id مع المصدر القانونيّ (tenantId) كي لا تقرأ أيّ hook
        // (user?.tenant_id) مستأجِراً قديماً بعد التبديل — مصدر واحد متّسق (F5-02/F5-05).
        const u = get().user;
        const user = u ? { ...u, tenant_id: id } : u;
        if (user) sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ tenantId: id, user });
      },

      refreshUser: async () => {
        // وضع التجريب لا خادم له — لا نلمس الحالة (تفادي مسح مستخدم تجريبيّ).
        const session = get();
        if (session.isDemoMode || !session.token) return;
        const revision = authSessionRevision;
        // Capture fallback fields from the request's owner, never the account
        // that happens to be signed in when the response arrives.
        const prev = session.user ? { ...session.user } : null;
        const me = await apiGetCurrentUser();
        // No asynchronous boundary may separate this check from either storage
        // write. Logout, a new login, or an owner/tenant switch revokes the reply.
        if (revision !== authSessionRevision) return;
        const tenantId = me.tenant_id ?? session.tenantId;
        const user: AuthUser = {
          id: me.user_id ?? prev?.id,
          email: me.email ?? prev?.email ?? '',
          full_name: me.full_name ?? prev?.full_name,
          role: me.role ?? prev?.role ?? '',
          tenant_id: me.tenant_id ?? prev?.tenant_id ?? tenantId ?? undefined,
        };
        if (tenantId) sessionStorage.setItem('sahool_tenant_id', tenantId);
        sessionStorage.setItem('sahool_user', JSON.stringify(user));
        set({ user, tenantId });
      },
    }),
    {
      name: 'sahool-auth',
      // FIX (مراجعة #241): التوكن يُكتَب في sessionStorage (جلسة لكلّ تبويب)، لكنّ
      // persist الافتراضيّ يحفظ الحالة في localStorage — فيُعاد ترطيب
      // isAuthenticated=true في تبويب جديد بينما sessionStorage فارغ (لا توكن)،
      // فيظهر المستخدم مُصادَقاً بلا توكن حتى أوّل 401. توحيد التخزين على
      // sessionStorage يجعل عمر حالة المصادقة مطابقاً لعمر التوكن (نفس التبويب)،
      // ويُلغي أيضاً قلق #236 من تسريب التوكن لـlocalStorage (الكلّ session-scoped).
      storage: createJSONStorage(() => sessionStorage),
      // استثناء الـ actions من الحفظ
      partialize: (s) => ({
        token:           s.token,
        tenantId:        s.tenantId,
        user:            s.user,
        isAuthenticated: s.isAuthenticated,
        isDemoMode:      s.isDemoMode,
      }),
      // ضمان تطابق token/isAuthenticated مع المفتاح القانونيّ (#236): التوكن مصدر
      // الحقيقة في sessionStorage['sahool_access_token']؛ نُعيد المزامنة عند الترطيب.
      onRehydrateStorage: () => (state) => {
        if (!state) return;
        const t = sessionStorage.getItem('sahool_access_token');
        state.token = t;
        state.isAuthenticated = !!t;
      },
    }
  )
);

// Revoke pending work and query caches on a session/owner/scope transition,
// including A -> B -> A and logout/login with the same account/token.
// The bearer itself never becomes part of a React Query key.
let authSessionRevision = 0;
useAuthStore.subscribe((state, previous) => {
  if (state.token !== previous.token ||
      state.isAuthenticated !== previous.isAuthenticated ||
      state.isDemoMode !== previous.isDemoMode ||
      state.tenantId !== previous.tenantId ||
      state.user?.id !== previous.user?.id ||
      state.user?.email !== previous.user?.email) {
    authSessionRevision += 1;
  }
});

// ── Helper hooks ──────────────────────────────────────────────
// Fail-closed (forensic FE-07): لا نُلفّق مستأجِراً 'default' عند غياب الهويّة.
// حين لا يوجد مستأجِر مُصادَق (خروج/جلسة مشوّهة) نُعيد null — لا سلسلة 'default' —
// فيعامله المستهلكون كـ«غير جاهز / يجب المصادقة» بدل القراءة/الكتابة على مستأجِر
// وهميّ. المسار المُصادَق سليم: login/signup/acceptInvite يضبطون tenantId من الخادم.
export const useTenantId = (): string | null =>
  useAuthStore(s => s.tenantId);

// Fail-closed (forensic FE-07، مراجعة 22bd27e): مفتاح مستأجِر «صنميّ» غير قابل للتصادم
// يُستعمَل بديلاً عن تلفيق مستأجِر الافتراض في مفاتيح كاش React Query حين تغيب هويّة
// المستأجِر (تحميل/غير مُصادَق). '__unauthenticated__' لا يساوي أيّ مستأجِر حقيقيّ (بما
// فيه مستأجِر الافتراض الحقيقيّ)، فلا يشترك حالٌ غير مُصادَق كاشَ مستأجِرٍ فعليّ (عزل الكاش
// محفوظ، وعزل التبديل مضمون أصلاً عبر queryClient.clear في main.tsx). الطلب بهذا المفتاح
// يرفضه الخادم (لا توكن صالح) — لا تسريب.
export const UNAUTH_TENANT_KEY = '__unauthenticated__';

export const useCurrentUser = () =>
  useAuthStore(s => s.user);

export const useAuthRole = () =>
  useAuthStore(s => s.user?.role || 'viewer');

/** Session identity for query keys and view state that must follow the current account. */
export function useAuthQueryIdentity() {
  const tenant = useTenantId();
  const account = useAuthStore(s => s.user?.id ?? s.user?.email ?? null);
  const role = useAuthStore(s => s.user?.role ?? null);
  return [tenant, account, role] as const;
}

/** Active session identity for requests whose cached result cannot survive a new login. */
export function useAuthSessionQueryIdentity() {
  const identity = useAuthQueryIdentity();
  const ready = useAuthStore(s => Boolean(s.isAuthenticated && s.token && !s.isDemoMode));
  const revision = useAuthStore(() => authSessionRevision);
  return ready && identity[0] && identity[1] != null ? [...identity, revision] as const : null;
}
