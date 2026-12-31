import { useEffect, useRef, useState } from 'react';
import { ENDPOINTS } from '../config/endpoints';
import { useAuthStore } from '../hooks/useAuth';
import { getAccessToken, getAuthScope } from '../lib/authStorage';
import { knownTenantRole } from '../lib/permissions';
import { authApi, kongApi } from '../services/api/client';

type State = 'idle' | 'checking' | 'verified' | 'identity' | 'channel';
const labels: Record<State, string> = {
  idle: 'تحقق من توافق هوية الحساب مع المنصة ومن إمكانية فتح قناة إشعارات المزرعة.',
  checking: 'جارٍ التحقق من الهوية والاتصال…',
  verified: 'تطابقت الهوية والدور والمستأجر. أكّدت قناة الإشعارات الاشتراك وأجابت عن نبضة الاتصال.',
  identity: 'تعذّر تأكيد تطابق الحساب والدور. حدّث الجلسة أو سجّل الدخول مجددًا.',
  channel: 'تطابقت الهوية وتعذّر التحقق من قناة الإشعارات. راجع الاتصال أو إعدادات البوابة.',
};

export function checkSubscription(tenant: string, signal: AbortSignal, current: () => boolean) {
  return new Promise<void>((resolve, reject) => {
    const target = new URL(ENDPOINTS.kong || '/', window.location.href);
    const secure = target.protocol === 'https:';
    if (
      (!secure && !['localhost', '127.0.0.1', '[::1]'].includes(target.hostname)) ||
      signal.aborted ||
      !current() ||
      target.username ||
      target.password ||
      target.search ||
      target.hash
    ) {
      reject(new Error('channel unavailable'));
      return;
    }
    target.protocol = secure ? 'wss:' : 'ws:';
    target.pathname = target.pathname.replace(/\/$/, '') + '/api/v1/notifications/ws';
    const socket = new WebSocket(target.href);
    let stage: 'open' | 'auth' | 'subscription' | 'ping' = 'open';
    const finish = (ok: boolean) => {
      window.clearTimeout(timer);
      signal.removeEventListener('abort', abort);
      socket.onopen = socket.onclose = socket.onerror = socket.onmessage = null;
      socket.close();
      if (ok) resolve();
      else reject(new Error('subscription not verified'));
    };
    const abort = () => finish(false);
    const timer = window.setTimeout(abort, 8000);
    signal.addEventListener('abort', abort, { once: true });
    socket.onerror = socket.onclose = abort;
    socket.onopen = () => {
      const token = getAccessToken();
      if (!token || !current()) return abort();
      stage = 'auth';
      socket.send(JSON.stringify({ type: 'auth', token }));
    };
    socket.onmessage = (event) => {
      if (!current()) return abort();
      try {
        const frame = JSON.parse(event.data);
        if (stage === 'auth' && frame.type === 'auth_ok') {
          stage = 'subscription';
        } else if (
          stage === 'subscription' &&
          frame.type === 'subscribed' &&
          frame.tenant_id === tenant &&
          frame.channel === 'sahool.notifications.' + tenant
        ) {
          stage = 'ping';
          socket.send(JSON.stringify({ type: 'ping' }));
        } else if (stage === 'ping' && frame.type === 'pong') finish(true);
        else abort();
      } catch {
        abort();
      }
    };
  });
}

export default function SessionHealth() {
  const { user, tenantId, isAuthenticated, isDemoMode, token } = useAuthStore();
  const [state, setState] = useState<State>('idle');
  const active = useRef<AbortController | null>(null);
  useEffect(() => {
    setState('idle');
    return () => {
      active.current?.abort();
      active.current = null;
    };
  }, [token, tenantId, user?.id, user?.email, user?.role]);
  const verify = async () => {
    const expectedAuthScope = getAuthScope();
    if (!expectedAuthScope || !token || !tenantId || active.current || !user || isDemoMode) return;
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    const current = () =>
      !signal.aborted && token === getAccessToken() && expectedAuthScope === getAuthScope();
    const options = { expectedAuthScope, signal, timeout: 8000 };
    setState('checking');
    let failure: State = 'identity';
    try {
      const [auth, platform] = await Promise.all([
        authApi.get('/auth/me', options),
        kongApi.get('/api/v1/auth/me', options),
      ]);
      if (!current()) return;
      const identity = auth.data;
      const profile = platform.data?.user;
      if (
        !identity?.sub ||
        !profile?.user_id ||
        identity.tenant_id !== tenantId ||
        profile.tenant_id !== tenantId ||
        String(profile.user_id) !== String(identity.sub) ||
        (user.id != null
          ? String(user.id) !== String(identity.sub)
          : !user.email || identity.email !== user.email) ||
        !knownTenantRole(identity.role) ||
        !profile.role ||
        identity.role !== user.role ||
        knownTenantRole(identity.role) !== knownTenantRole(profile.role)
      ) {
        throw new Error('identity mismatch');
      }
      failure = 'channel';
      await checkSubscription(tenantId, signal, current);
      if (current()) setState('verified');
    } catch {
      if (current()) setState(failure);
    } finally {
      if (active.current === controller) {
        active.current = null;
        if (!current()) setState('idle');
      }
    }
  };
  return (
    <div className="grid gap-3 p-4 text-sm">
      <p role="status" aria-live="polite">
        {labels[state]}
      </p>
      <button
        type="button"
        className="rounded-lg border px-3 py-2 disabled:opacity-50"
        disabled={state === 'checking' || !isAuthenticated || isDemoMode || !tenantId || !token || !user}
        onClick={() => void verify()}
      >
        {state === 'checking' ? 'جارٍ الفحص…' : 'التحقق من الجلسة وقناة الإشعارات'}
      </button>
      <p className="text-xs">يُغلق الاتصال بعد الفحص. لا يرسل هذا الإجراء أي إشعار.</p>
    </div>
  );
}
