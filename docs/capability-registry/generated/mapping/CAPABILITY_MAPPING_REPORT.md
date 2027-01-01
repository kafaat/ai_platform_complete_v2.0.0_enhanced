# Capability Mapping — Raw Scanner Candidates (NOT authoritative)

> Raw static repository scan only. `mapped` here means the scanner found specific
> implementation-dimension evidence (backend/routes/db/events/web/mobile/tests) — an honest
> LOWER BOUND. The AUTHORITATIVE mapped/unmapped state is the management matrix
> (`docs/capability-registry/generated/management/coverage_dashboard.json`), which also
> credits registry-declared on-disk evidence this scanner cannot attribute. `governance` and
> `other_evidence` are reported but never promote a capability. This report does not assert
> runtime verification or production certification.

- Capabilities: **81**
- Mapped: **81**
- Unmapped: **0**
- Multi-dimensional mappings: **52**
- Files scanned: **9112**
- Ambiguous artifacts queued: **362**
- Unmapped artifacts queued: **4326**

## Capability coverage

| ID | Domain | Backend | Routes | DB | Events | Web | Mobile | Tests | Dimensions |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| DEC-001 | decision | 2 | 0 | 0 | 3 | 0 | 0 | 4 | 3 |
| DEC-002 | decision | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| DEC-003 | decision | 4 | 13 | 0 | 0 | 0 | 0 | 3 | 3 |
| DEC-004 | decision | 12 | 21 | 27 | 14 | 1 | 0 | 16 | 6 |
| DEC-005 | decision | 10 | 16 | 12 | 21 | 2 | 0 | 8 | 6 |
| DEC-006 | decision | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| DEC-007 | decision | 4 | 8 | 4 | 5 | 1 | 0 | 5 | 6 |
| DEC-008 | decision | 0 | 1 | 2 | 1 | 0 | 0 | 1 | 4 |
| DEC-009 | decision | 0 | 0 | 2 | 0 | 0 | 0 | 0 | 1 |
| DEC-010 | decision | 6 | 95 | 60 | 14 | 0 | 0 | 10 | 5 |
| FM-001 | farm_management | 17 | 2 | 50 | 14 | 1 | 0 | 50 | 6 |
| FM-002 | farm_management | 55 | 63 | 100 | 83 | 37 | 36 | 100 | 7 |
| FM-003 | farm_management | 18 | 57 | 5 | 64 | 3 | 2 | 21 | 7 |
| FM-004 | farm_management | 37 | 87 | 86 | 54 | 26 | 21 | 85 | 7 |
| FM-005 | farm_management | 16 | 6 | 0 | 18 | 6 | 1 | 10 | 6 |
| FM-006 | farm_management | 1 | 0 | 0 | 2 | 3 | 0 | 2 | 4 |
| FM-007 | farm_management | 10 | 19 | 21 | 9 | 1 | 4 | 10 | 7 |
| FM-008 | farm_management | 12 | 32 | 5 | 7 | 0 | 0 | 10 | 5 |
| GIS-001 | gis | 0 | 0 | 1 | 0 | 1 | 0 | 1 | 3 |
| GIS-002 | gis | 2 | 4 | 0 | 0 | 4 | 0 | 2 | 4 |
| GIS-003 | gis | 38 | 100 | 11 | 59 | 22 | 5 | 52 | 7 |
| GIS-004 | gis | 1 | 0 | 1 | 0 | 0 | 0 | 1 | 3 |
| INT-001 | farm_management | 0 | 3 | 0 | 0 | 0 | 0 | 2 | 2 |
| INT-002 | farm_management | 10 | 19 | 9 | 100 | 0 | 0 | 29 | 5 |
| INT-003 | irrigation | 1 | 0 | 0 | 0 | 0 | 0 | 2 | 2 |
| INT-004 | precision | 5 | 9 | 8 | 11 | 0 | 0 | 3 | 5 |
| IRR-001 | irrigation | 0 | 0 | 14 | 0 | 0 | 0 | 2 | 2 |
| IRR-002 | irrigation | 5 | 16 | 14 | 11 | 0 | 0 | 9 | 5 |
| IRR-003 | irrigation | 1 | 0 | 4 | 2 | 0 | 0 | 4 | 4 |
| IRR-004 | irrigation | 3 | 1 | 0 | 0 | 0 | 0 | 2 | 3 |
| IRR-005 | irrigation | 2 | 2 | 0 | 12 | 0 | 0 | 9 | 4 |
| IRR-006 | irrigation | 0 | 0 | 0 | 4 | 0 | 0 | 5 | 2 |
| IRR-007 | irrigation | 0 | 0 | 1 | 0 | 0 | 0 | 1 | 2 |
| IRR-008 | irrigation | 5 | 1 | 2 | 15 | 0 | 0 | 6 | 5 |
| IRR-009 | irrigation | 10 | 1 | 7 | 4 | 4 | 0 | 16 | 6 |
| IRR-010 | irrigation | 3 | 0 | 0 | 1 | 0 | 0 | 2 | 3 |
| OPS-001 | operations | 0 | 0 | 24 | 12 | 0 | 1 | 5 | 4 |
| OPS-002 | operations | 5 | 9 | 6 | 10 | 1 | 0 | 11 | 6 |
| OPS-003 | operations | 21 | 62 | 63 | 20 | 8 | 18 | 30 | 7 |
| OPS-004 | operations | 3 | 12 | 14 | 10 | 0 | 21 | 29 | 6 |
| OPS-005 | operations | 2 | 2 | 9 | 14 | 1 | 13 | 12 | 7 |
| OPS-006 | operations | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| OPS-007 | operations | 2 | 4 | 29 | 2 | 7 | 1 | 5 | 7 |
| OPS-008 | operations | 1 | 7 | 0 | 0 | 0 | 0 | 0 | 2 |
| PA-001 | precision | 9 | 35 | 8 | 4 | 2 | 0 | 14 | 6 |
| PA-002 | precision | 2 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| PA-003 | precision | 4 | 4 | 14 | 1 | 0 | 0 | 5 | 5 |
| PA-004 | precision | 1 | 0 | 42 | 2 | 0 | 0 | 3 | 4 |
| PA-005 | precision | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| SAT-001 | satellite | 51 | 100 | 21 | 44 | 6 | 0 | 77 | 6 |
| SAT-002 | satellite | 0 | 1 | 0 | 1 | 1 | 0 | 4 | 4 |
| SAT-003 | satellite | 69 | 50 | 7 | 100 | 45 | 5 | 100 | 7 |
| SAT-004 | satellite | 10 | 4 | 5 | 10 | 3 | 0 | 12 | 6 |
| SAT-005 | satellite | 7 | 6 | 0 | 1 | 0 | 0 | 17 | 4 |
| SAT-006 | satellite | 1 | 0 | 0 | 1 | 0 | 0 | 3 | 3 |
| SAT-007 | satellite | 1 | 1 | 0 | 0 | 0 | 0 | 3 | 3 |
| SAT-008 | satellite | 3 | 1 | 7 | 4 | 0 | 0 | 7 | 5 |
| SAT-009 | satellite | 11 | 52 | 0 | 22 | 3 | 1 | 33 | 6 |
| SEC-001 | security | 19 | 20 | 100 | 82 | 0 | 0 | 100 | 5 |
| SEC-002 | security | 4 | 5 | 0 | 18 | 0 | 0 | 9 | 4 |
| SEC-003 | security | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| SEC-004 | security | 7 | 9 | 22 | 20 | 5 | 5 | 17 | 7 |
| SEC-005 | security | 0 | 0 | 8 | 0 | 0 | 0 | 3 | 2 |
| SEC-006 | security | 3 | 90 | 0 | 3 | 0 | 0 | 13 | 4 |
| SEC-007 | security | 3 | 76 | 15 | 32 | 0 | 0 | 11 | 5 |
| SEC-008 | security | 0 | 0 | 6 | 3 | 0 | 0 | 11 | 3 |
| SOIL-001 | soil | 11 | 16 | 14 | 21 | 0 | 0 | 5 | 5 |
| SOIL-002 | soil | 13 | 32 | 14 | 25 | 5 | 1 | 12 | 7 |
| SOIL-003 | soil | 4 | 3 | 15 | 0 | 2 | 1 | 3 | 6 |
| SOIL-004 | soil | 3 | 6 | 7 | 1 | 0 | 0 | 0 | 4 |
| SOIL-005 | soil | 8 | 0 | 0 | 9 | 0 | 0 | 5 | 3 |
| WX-001 | weather | 0 | 0 | 0 | 0 | 0 | 0 | 1 | 1 |
| WX-002 | weather | 18 | 21 | 8 | 51 | 8 | 1 | 33 | 7 |
| WX-003 | weather | 2 | 5 | 6 | 0 | 0 | 0 | 2 | 4 |
| WX-004 | weather | 3 | 0 | 23 | 1 | 0 | 0 | 10 | 4 |
| WX-005 | weather | 3 | 0 | 0 | 1 | 0 | 0 | 3 | 3 |
| WX-006 | weather | 6 | 1 | 0 | 1 | 0 | 0 | 11 | 4 |
| WX-007 | weather | 1 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |
| WX-008 | weather | 5 | 12 | 0 | 6 | 0 | 1 | 5 | 5 |
| WX-009 | weather | 1 | 29 | 0 | 1 | 2 | 0 | 2 | 5 |
| WX-010 | weather | 2 | 0 | 0 | 6 | 0 | 0 | 3 | 3 |
