import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

// Guard the actual MapHub composition, not just the separately tested selector.
const source = readFileSync(join(process.cwd(), 'src/sections/MapHub.tsx'), 'utf8');
const compact = (value: string) => value.replace(/\s+/g, '');
const selection = compact(source.match(/const lifecycleMpcSeasonId\s*=\s*[^;]+;/)?.[0] ?? '');
const card = compact(source.match(/<PumpingCostScenarioCard\b[\s\S]*?\/>/)?.[0] ?? '');

describe('MapHub persisted MPC season composition (MH1–MH5)', () => {
  it('uses the owner-scoped selector, not the farm-book fallback (MH1)', () => {
    expect(selection).toContain('=selectLifecycleMpcSeason(fieldId,seasonsQ.data,');
  });
  it('fails closed on an owner query error (MH2)', () => {
    expect(selection).toContain(',seasonsQ.isError||');
  });
  it('fails closed on placeholder owner data (MH3)', () => {
    expect(selection).toContain('||seasonsQ.isPlaceholderData);');
  });
  it('invalidates card state on owner, field or confirmed season change (MH4)', () => {
    expect(card).toContain('key={JSON.stringify([drawingOwnerScope,selected.id,lifecycleMpcSeasonId,selected.area])}');
  });
  it('passes the confirmed season and existing owner context to the real card (MH5)', () => {
    expect(card).toContain('authScope={drawingOwnerScope}');
    expect(card).toContain('fieldId={selected.id}');
    expect(card).toContain('activeSeasonId={lifecycleMpcSeasonId}');
  });
});
