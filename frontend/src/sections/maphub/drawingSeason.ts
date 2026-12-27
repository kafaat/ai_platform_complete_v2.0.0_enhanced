import { fetchSeasons } from '../../services/api';
import { getAuthScope } from '../../lib/authStorage';
import { selectLifecycleMpcSeason } from '../../lib/energyLifecycleEvidence';

/** Another person holds the session now. One that merely ended leaves the drawing to its owner. */
export function someoneElseSignedIn(owner: string): boolean {
  const now = getAuthScope();
  return now !== null && now !== owner;
}

/** The season a drawing is stored under, asked again at the moment it is saved.
 *
 * The list on screen may still be on its way, or be older than the season that replaced the one it
 * names, and no screen can move a stored drawing to another season. `unsure` is a field whose
 * season could not be told: the drawing is kept without one, and the person must hear so. */
export async function askSeasonOfDrawing(
  fieldId: string, authScope: string,
): Promise<{ id: string | undefined; unsure: boolean }> {
  try {
    const seasons = await fetchSeasons(fieldId, { expectedAuthScope: authScope });
    const id = selectLifecycleMpcSeason(fieldId, seasons, false) ?? undefined;
    return { id, unsure: !id && seasons.some((s) => s.field_id !== fieldId || s.status === 'active') };
  } catch {
    return { id: undefined, unsure: true };
  }
}
