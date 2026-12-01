# Agronomic reference ownership (OP-15)

Decision date: 2026-12-01; source baseline `3523fe89595a62f9752f5d899a0efcd81b9ab554`.
No numerical formula, confidence ceiling, irrigation policy or crop assumption
changes in this classification patch. These non-equivalent evaluators are retained
explicitly rather than silently replacing a current policy.

| Evaluator | Disposition | Product boundary |
|---|---|---|
| `core.engines.suitability` | Offline gate/scoring reference | Mounted crop suitability calls `api.crop_suitability.rank_crops`; reference prose about WOFOST/season/market gates is not an implemented simulation |
| `core.engines.fuzzy` | Numerical dependency of the offline suitability reference | Kept with its evaluator and pure curve checks |
| `core.engines.planting_window` | Offline planting-window evaluator | No product weather/crop caller; future activation requires an approved qualified forecast source |
| `core.engines.supplemental_irrigation` | Offline rain-fed supplemental-water evaluator | Does not replace the canonical water/deficit-irrigation owners |
| `core.crop_inference` | Offline ranking of supplied scores | Does not call `evaluate_suitability`; correcting its old prose does not move weights into the product |

The data inventory no longer marks the reference `suitability.py` entry as an
active WOFOST simulator, or names `supplemental_irrigation.py` as part of the active
FAO56 owner. This is a correction to those specific entries, not a finding about
every model in the repository. No call is added just to improve reachability.

## Registry versus execution

Importing `core.agri_tools` invokes `discover()`, which registers five tools.
Registration does not invoke each tool's `compute`, and a barrel export does not
prove a product caller. The isolated registry witness is separate from route tests.

| Tool ID | Decision |
|---|---|
| `fertilizer_requirement` | Keep: `api/routers/nutrients.py` and `api/farm_economics.py` call its `compute` directly |
| `pivot_coverage` | Keep as a registered library calculator; no product `run_tool` consumer is established |
| `irrigation_volume` | Keep as a registered library calculator; no product `run_tool` consumer is established |
| `polygon_area` | Keep as a registered library calculator; no product `run_tool` consumer is established |
| `vegetation_index_explorer` | Keep the compatibility ID; return unavailable and require a validated Raster product, with no local band-math result |

The public library lookup/dispatch functions are retained with truthful scope.
The live fertilizer consumer tests and existing crop-suitability numeric snapshots
remain acceptance for their own owners. Discovery by itself closes neither product
integration nor agricultural validity. Open PR #1708's crop and nutrient policies
remain separate; no unmerged formula change is copied into this patch.
