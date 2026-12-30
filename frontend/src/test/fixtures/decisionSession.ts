import { useAuthStore } from '../../hooks/useAuth';
import { STORAGE_KEYS } from '../../lib/authStorage';

// Mirror the persisted session used by the HTTP client and the active React identity.
export function session(role: string, tenant = 'A', id = 17, token: string | null = 'test-token') {
  const user = { role, id, tenant_id: tenant, email: `user${id}@example.invalid` };
  if (token) sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
  else sessionStorage.removeItem(STORAGE_KEYS.accessToken);
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: tenant, isAuthenticated: !!token, token, isDemoMode: false });
}

export function resetSession() {
  useAuthStore.setState(useAuthStore.getInitialState());
  for (const key of Object.values(STORAGE_KEYS)) sessionStorage.removeItem(key);
}
