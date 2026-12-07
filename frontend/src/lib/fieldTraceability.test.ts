import { describe, expect, it } from 'vitest';
import { buildTraceabilityReport, traceabilityToMarkdown, seasonPrescriptionCount, seasonCompletedOperations } from './fieldTraceability';

describe('buildTraceabilityReport', () => {
  it('has no data for an empty field (honest)', () => {
    const r = buildTraceabilityReport({ fieldName: 'حقل' });
    expect(r.hasData).toBe(false);
    expect(r.facts).toEqual([]);
    expect(traceabilityToMarkdown(r)).toContain('لا سجلّ');
  });

  it('consolidates field + season + water + prescriptions + ops from real values', () => {
    const r = buildTraceabilityReport({
      fieldName: 'حقل الشمال',
      crop: 'قمح',
      areaHa: 12.4,
      season: { crops: ['قمح'], cultivar: 'صنف محلّيّ', sowing_date: '2026-03-01', plowing_date: '2026-02-15', irrigation_type: 'تنقيط', status: 'active' },
      completedOps: [{ label: 'ريّ', date: '2026-04-10' }, { label: 'تسميد', date: '2026-05-02' }],
      irrigationMm: 180,
      prescriptionCount: 2,
    });
    expect(r.hasData).toBe(true);
    expect(r.title).toContain('حقل الشمال');
    const labels = r.facts.map((f) => f.label);
    expect(labels).toContain('المحصول');
    expect(labels).toContain('البذار');
    expect(labels).toContain('الماء المُطبَّق');
    expect(labels).toContain('وصفات التطبيق المتغيّر');
    expect(r.operations).toHaveLength(2);

    const md = traceabilityToMarkdown(r);
    expect(md).toContain('# سجلّ حقل الشمال');
    expect(md).toContain('- **المحصول:** قمح');
    expect(md).toContain('2026-04-10 — ريّ');
  });

  it('omits missing/zero values instead of fabricating them', () => {
    const r = buildTraceabilityReport({ fieldName: 'حقل', crop: 'ذرة', areaHa: 0, irrigationMm: 0, prescriptionCount: 0 });
    const labels = r.facts.map((f) => f.label);
    expect(labels).toContain('المحصول');
    expect(labels).not.toContain('المساحة'); // area 0 omitted
    expect(labels).not.toContain('الماء المُطبَّق'); // 0 mm omitted
    expect(labels).not.toContain('وصفات التطبيق المتغيّر'); // 0 omitted
  });
});

describe('seasonPrescriptionCount — owner evidence for two synthetic pivots', () => {
  const cases = [
  [
    "two seasons plus legacy",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 4,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        },
        {
          "prescription_id": "rx-b",
          "field_id": "pivot-a",
          "season_id": "wheat-2025",
          "season_resolution_status": "resolved"
        },
        {
          "prescription_id": "rx-c",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "unresolved"
        },
        {
          "prescription_id": "rx-d",
          "field_id": "pivot-a",
          "season_id": null,
          "season_resolution_status": "resolved"
        }
      ]
    },
    1
  ],
  [
    "other pivot response",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-b",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "other pivot season",
    "pivot-a",
    {
      "field_id": "pivot-b",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "missing season",
    "pivot-a",
    null,
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "unavailable owner",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 0,
      "prescriptions": [],
      "note_ar": "DATABASE_URL disabled"
    },
    null
  ],
  [
    "missing response",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    null,
    null
  ],
  [
    "foreign row",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 2,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        },
        {
          "prescription_id": "rx-b",
          "field_id": "pivot-b",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "duplicate identity",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 2,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        },
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "partial response",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 3,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "unresolved only",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "unresolved"
        }
      ]
    },
    0
  ],
  [
    "explicit empty",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 0,
      "prescriptions": []
    },
    0
  ],
  [
    "one resolved",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    1
  ],
  [
    "missing field",
    null,
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": "resolved"
        }
      ]
    },
    null
  ],
  [
    "missing resolution",
    "pivot-a",
    {
      "field_id": "pivot-a",
      "season_id": "wheat-2026"
    },
    {
      "field_id": "pivot-a",
      "total": 1,
      "prescriptions": [
        {
          "prescription_id": "rx-a",
          "field_id": "pivot-a",
          "season_id": "wheat-2026",
          "season_resolution_status": null
        }
      ]
    },
    0
  ]
] as const;
  for (const [name, fieldId, season, response, expected] of cases) {
    it(name, () => {
      expect(seasonPrescriptionCount(fieldId, season, response)).toBe(expected);
    });
  }
});


describe('seasonCompletedOperations', () => {
  it("actual date, not scheduled", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([{"label":"fertilization","date":"2026-11-25"}]);
  });
  it("other season", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2025","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("unbound", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":null,"activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("planned", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"planned","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("missing completion", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":null}], '2026-12-06')).toEqual([]);
  });
  it("future", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-12-07"}], '2026-12-06')).toEqual([]);
  });
  it("invalid calendar", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-02-30"}], '2026-12-06')).toEqual([]);
  });
  it("foreign field", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"},{"activity_id":"b","field_id":"pivot-b","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("duplicate ID", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"},{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("foreign season object", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-b","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([]);
  });
  it("missing response", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, null, '2026-12-06')).toEqual([]);
  });
  it("mixed valid and history", () => {
    expect(seasonCompletedOperations('pivot-a', {"field_id":"pivot-a","season_id":"wheat-2026"}, [{"activity_id":"a","field_id":"pivot-a","season_id":"wheat-2026","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"},{"activity_id":"b","field_id":"pivot-a","season_id":"wheat-2025","activity_type":"fertilization","status":"done","performed_on":"2026-11-25"}], '2026-12-06')).toEqual([{"label":"fertilization","date":"2026-11-25"}]);
  });
});

describe('traceability crop — season owner evidence rather than current field metadata', () => {
  const cases: Array<[string, Parameters<typeof buildTraceabilityReport>[0], string | undefined]> = [
    ['historical wheat vs current maize', { fieldName: 'pivot-a', areaHa: 50, crop: 'ذرة', season: { crops: ['قمح'], status: 'closed' } }, 'قمح'],
    ['planned maize vs current wheat', { fieldName: 'pivot-b', areaHa: 50, crop: 'قمح', season: { crops: ['ذرة'], status: 'planned' } }, 'ذرة'],
    ['missing season crops', { crop: 'قمح', season: { status: 'closed' } }, undefined],
    ['empty season crops', { crop: 'قمح', season: { crops: [] } }, undefined],
    ['multiple season crops', { crop: 'ذرة', season: { crops: ['قمح', 'شعير'] } }, 'قمح، شعير'],
    ['blank crop evidence', { crop: 'ذرة', season: { crops: ['  ', 'قمح'] } }, 'قمح'],
    ['field-only report', { crop: 'ذرة', season: null }, 'ذرة'],
    ['no crop evidence', {}, undefined],
    ['same crop', { crop: 'قمح', season: { crops: ['قمح'] } }, 'قمح'],
  ];
  for (const [name, input, expected] of cases) {
    it(name, () => {
      const report = buildTraceabilityReport(input);
      expect(report.facts.find((f) => f.label === 'المحصول')?.value).toBe(expected);
      const markdown = traceabilityToMarkdown(report);
      if (expected === undefined) expect(markdown).not.toContain('**المحصول:**');
      else expect(markdown).toContain(`**المحصول:** ${expected}`);
    });
  }
});
