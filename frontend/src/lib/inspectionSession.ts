import { useAuthStore, type useAuthSessionQueryIdentity } from '../hooks/useAuth';
import { getAuthScope } from './authStorage';

export type InspectionSession = NonNullable<ReturnType<typeof useAuthSessionQueryIdentity>>;
export type InspectionScope = { session: InspectionSession; scope: string; authScope: string; token: string };

/** Whether the account, tenant, role and login that opened this view are still the current ones. */
export function inspectionSessionMatches({ session, scope, authScope, token }: InspectionScope): boolean {
  const state = useAuthStore.getState();
  return state.isAuthenticated && !state.isDemoMode && state.token === token &&
    state.tenantId === scope && (state.user?.id ?? state.user?.email ?? null) === session[1] &&
    (state.user?.role ?? null) === session[2] && getAuthScope() === authScope;
}

export function assertInspectionSession(context: InspectionScope) {
  if (!inspectionSessionMatches(context)) throw new Error('Inspection session changed');
}

/** The scope of the login that is open now, or null when nobody is signed in for real. */
export function inspectionScope(
  session: ReturnType<typeof useAuthSessionQueryIdentity>, token: string | null | undefined,
): InspectionScope | null {
  const scope = session?.[0];
  const authScope = getAuthScope();
  if (!session || !scope || !session[2] || !token || !authScope ||
      authScope !== JSON.stringify([scope, String(session[1])])) return null;
  return { session, scope, authScope, token };
}
