import { describe, expect, it } from 'vitest';
import {
  bufferFacts,
  coherenceFacts,
  countPositions,
  geometryLabel,
  geometrySummary,
  parseJsonObject,
  replayFacts,
  severityColor,
  splitFacts,
  stageCheckHazards,
  temporalCheckIssues,
  trialConclusion,
  trialFacts,
  validateFacts,
  whatIfFacts,
  whatIfFingerprint,
  whatIfRunWarnings,
  whatIfWeatherFacts,
} from './gisTemporalOps';

describe('parseJsonObject — honest guard, never throws', () => {
  it('empty text is a neutral (non-error) state', () => {
    expect(parseJsonObject('')).toEqual({ obj: null, error: null });
    expect(parseJsonObject('   ')).toEqual({ obj: null, error: null });
  });
  it('parses a valid object', () => {
    expect(parseJsonObject('{"type":"Polygon"}')).toEqual({ obj: { type: 'Polygon' }, error: null });
  });
  it('returns an Arabic error (not a throw) for invalid JSON', () => {
    const out = parseJsonObject('{not json');
    expect(out.obj).toBeNull();
    expect(out.error).toBe('JSON غير صالح — تحقّق من الصيغة.');
  });
  it('rejects non-object JSON (array / scalar) honestly', () => {
    expect(parseJsonObject('[1,2]').error).toBe('المُدخَل ليس كائن JSON (object).');
    expect(parseJsonObject('42').error).toBe('المُدخَل ليس كائن JSON (object).');
    expect(parseJsonObject('null').error).toBe('المُدخَل ليس كائن JSON (object).');
  });
});

describe('countPositions + geometrySummary — pure geometry counting', () => {
  it('counts positions across nesting depths', () => {
    expect(countPositions([1, 2])).toBe(1); // Point position
    expect(countPositions([[0, 0], [1, 1], [2, 2]])).toBe(3); // LineString
    expect(countPositions([[[0, 0], [1, 0], [1, 1], [0, 0]]])).toBe(4); // Polygon ring
  });
  it('summarizes a Polygon (type · vertices · single part)', () => {
    const geom = { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] };
    expect(geometrySummary(geom)).toEqual({ type: 'Polygon', vertices: 4, parts: 1 });
  });
  it('summarizes a GeometryCollection by member geometries', () => {
    const gc = {
      type: 'GeometryCollection',
      geometries: [
        { type: 'Point', coordinates: [0, 0] },
        { type: 'LineString', coordinates: [[0, 0], [1, 1]] },
      ],
    };
    expect(geometrySummary(gc)).toEqual({ type: 'GeometryCollection', vertices: 3, parts: 2 });
  });
  it('returns null for non-geometry input and «—» label', () => {
    expect(geometrySummary(null)).toBeNull();
    expect(geometrySummary({ foo: 1 })).toBeNull();
    expect(geometryLabel(null)).toBe('—');
    expect(geometryLabel({ type: 'Point', coordinates: [1, 2] })).toBe('Point · 1 رأس');
  });
});

describe('severityColor — known severities only', () => {
  it('colors known levels case-insensitively', () => {
    expect(severityColor('high')).toBe('#fdba74');
    expect(severityColor('LOW')).toBe('#86efac');
    expect(severityColor('critical')).toBe('#fca5a5');
  });
  it('is neutral for unknown/missing', () => {
    expect(severityColor('weird')).toBe('#64748b');
    expect(severityColor(null)).toBe('#64748b');
  });
});

describe('fact extractors — server values as-is, missing skipped', () => {
  it('validateFacts surfaces reason + repaired summary', () => {
    const facts = validateFacts({ is_valid: false, reason: 'Self-intersection', repaired: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] } });
    expect(facts).toEqual([
      { label: 'السبب', value: 'Self-intersection' },
      { label: 'المُصلَّحة', value: 'Polygon · 4 رأس' },
    ]);
  });
  it('bufferFacts + splitFacts read server-computed distance/part_count', () => {
    expect(bufferFacts({ distance_m: 5, result: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] } }))
      .toEqual([{ label: 'المسافة (م)', value: '5.0' }, { label: 'النتيجة', value: 'Polygon · 4 رأس' }]);
    expect(splitFacts({ part_count: 2, result: { type: 'GeometryCollection', geometries: [] } }))
      .toEqual([{ label: 'عدد الأجزاء', value: '2' }, { label: 'المجموعة', value: 'GeometryCollection · 0 رأس' }]);
  });
  it('temporalCheckIssues + stageCheckHazards default to empty arrays', () => {
    expect(temporalCheckIssues(undefined)).toEqual([]);
    expect(temporalCheckIssues({ valid: false, issues: [{ severity: 'high', code: 'STALE', message_ar: 'قديم' }] }))
      .toHaveLength(1);
    expect(stageCheckHazards({ supported: true })).toEqual([]);
  });
  it('coherenceFacts reads the unified temporal context', () => {
    expect(coherenceFacts({ context: { day_of_year: 120, days_since_planting: 40 } }))
      .toEqual([{ label: 'اليوم/السنة', value: '120' }, { label: 'أيّام منذ الزراعة', value: '40' }]);
  });
  it('whatIfFacts only when server says available', () => {
    expect(whatIfFacts({ available: false, note_ar: 'x' })).toEqual([]);
    const f = whatIfFacts({ available: true, baseline_yield_t_ha: 3, action_yield_t_ha: 4, water_saved_mm: 12.3 });
    expect(f).toHaveLength(3);
    expect(f[2]).toEqual({ label: 'توفير الماء (مم)', value: '12.3' });
  });
  it('replayFacts + trialFacts skip missing fields and honor disabled', () => {
    expect(replayFacts({ lifecycle_stage: 'GROWING', total_events: 7 }))
      .toEqual([{ label: 'الطور', value: 'GROWING' }, { label: 'إجماليّ الأحداث', value: '7' }]);
    expect(trialFacts({ disabled: true })).toEqual([]);
    const tf = trialFacts({ n_blocks: 4, p_value: 0.012, is_significant: true });
    expect(tf[0]).toEqual({ label: 'الكتل', value: '4' });
    expect(tf.find((x) => x.label === 'p')?.value).toBe('0.01200');
  });
  it('does not present zero-variance results as ordinary significant evidence', () => {
    expect(trialConclusion({ statistic_status: 'zero_variance_difference', t_statistic: null, is_significant: true }))
      .toEqual({ label: 'فروق متطابقة — راجع القياسات', isSignificant: false });
    expect(trialConclusion({ statistic_status: 'zero_variance_equal', is_significant: false }).label)
      .toBe('فروق متطابقة — راجع القياسات');
    expect(trialConclusion({ statistic_status: 'ok', is_significant: true }).isSignificant).toBe(true);
    expect(trialConclusion({ is_significant: false }).isSignificant).toBe(false);
  });
});


describe('trial review contract', () => {
  it('omits undefined relative change while preserving the absolute difference', () => {
    const facts = trialFacts({ percent_change: null, percent_change_status: 'zero_control', mean_difference: 11.5 });
    expect(facts.some((fact) => fact.label === 'التغيّر ٪')).toBe(false);
    expect(facts.some((fact) => fact.label === 'الفرق')).toBe(true);
  });
  it('blocks ordinary significance for explicit invalid inference regardless of the boolean', () => {
    expect(trialConclusion({ statistic_status: 'ok', inferential_valid: false, is_significant: true }).isSignificant).toBe(false);
    expect(trialConclusion({ requires_review: true, is_significant: true }).isSignificant).toBe(false);
  });
});

describe('what-if context and run warnings (UI-01/UI-02)', () => {
  const base = { field_id: 'A', lat: 15, lon: 45, crop: 'قمح', soil_type: 'loam', planting_date: '2026-01-01', scenario: 'reduce_irrigation' };
  it('fingerprint changes with the field and the scenario, not with key order', () => {
    const fp = whatIfFingerprint(base);
    expect(whatIfFingerprint({ ...base, field_id: 'B' })).not.toBe(fp);
    expect(whatIfFingerprint({ ...base, scenario: 'no_irrigation' })).not.toBe(fp);
    const { scenario, ...rest } = base;
    expect(whatIfFingerprint({ scenario, ...rest })).toBe(fp);
  });
  it('run warnings come from note_ar on success, split as the server joined them', () => {
    expect(whatIfRunWarnings({ available: true, note_ar: 'أ · ب' })).toEqual(['أ', 'ب']);
    expect(whatIfRunWarnings({ available: true, note_ar: null })).toEqual([]);
    expect(whatIfRunWarnings({ available: false, note_ar: 'x' })).toEqual([]);
  });
  it('weather facts read the server labels and skip what is absent', () => {
    expect(whatIfWeatherFacts({ available: false, data_source: 'x' })).toEqual([]);
    expect(whatIfWeatherFacts({
      available: true,
      data_source: 'Open-Meteo',
      weather_provenance: { source: 'observed+gap_filled', gap_filled_days: 2, provider: 'open-meteo', source_kind: 'archive' },
    })).toEqual([
      { label: 'مصدر الطقس', value: 'Open-Meteo' },
      { label: 'مزوّد الطقس', value: 'open-meteo' },
      { label: 'نوع المصدر', value: 'archive' },
      { label: 'نَسَب الطقس', value: 'observed+gap_filled' },
      { label: 'أيّام مُستكمَلة', value: '2' },
    ]);
  });
});
