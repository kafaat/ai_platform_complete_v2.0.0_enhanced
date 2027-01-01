# Decision Lineage Knowledge Graph

> Static repository evidence only. This report does not prove runtime execution or production operation.

## Summary

- Stages: **10**
- Stages with repository evidence: **10**
- Static-supported relations: **9 / 9**
- Complete static chain: **yes**
- Runtime verified: **no**
- Production certified: **no**

## Stage coverage

| Order | Stage | Primary owner | Evidence files |
|---:|---|---|---:|
| 1 | `evidence` | `sahool-platform` | 1189 |
| 2 | `candidate` | `sahool-platform` | 746 |
| 3 | `decision` | `sahool-platform` | 282 |
| 4 | `review` | `sahool-platform` | 651 |
| 5 | `plan` | `decision-service` | 87 |
| 6 | `authorization` | `sahool-platform` | 390 |
| 7 | `request` | `decision-service` | 84 |
| 8 | `receipt` | `decision-service` | 90 |
| 9 | `outcome` | `sahool-platform` | 90 |
| 10 | `learning` | `sahool-platform` | 594 |

## Remaining static gaps

No missing stage or unsupported adjacent relation was found by the static scanner.

## Certification boundary

A complete static chain means only that repository artifacts exist for each stage. Runtime verification requires correlated live identifiers, persisted records, telemetry, and execution receipts from a running stack.
