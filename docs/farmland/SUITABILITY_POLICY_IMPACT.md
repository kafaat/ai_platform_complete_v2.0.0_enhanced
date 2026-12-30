# Suitability policy impact — legacy comparison with the Maas–Hoffman reference

**Legacy salinity-only benchmark.** The 146 comparison rows use explicit, ideal climate inputs for reproducibility. Live requests with missing climate have no weighted score. The live platform holds a zero salinity component for review unless a governing limit is exceeded. A PROVISIONAL rating is a screen for comparison only.

<!-- Rendered by scripts/farmland/suitability_policy_impact.py; do not edit by hand. tests_v9/test_crop_suitability_contract.py fails when this file is stale. -->

Gap: `CROP-SUITABILITY-IMPLEMENTATIONS-DIVERGE-01`. Contract: `shared/agronomy/crop_salinity.py`. This page **changes nothing**: every service keeps its declared current policy; the reference policy is documentation until the owner approves a known-impact transition or a local calibration.

## Policies

| policy | result | salinity value it consumes | aggregation | operational |
|---|---|---|---|---|
| `SUITABILITY_SCORE_LIMITING_FACTOR` | suitability_score_0_1 | zero_score_limit (soil_ece) | min(factor scores) — Liebig limiting factor | yes |
| `SUITABILITY_SCORE_WEIGHTED` | suitability_score_0_1 | zero_score_limit (soil_ece) | weighted sum (_WEIGHTS ph .25 / ec .35 / rain .20 / temp .20), capped 0.35 on hard fail | yes |
| `EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN` | expected_relative_yield_pct | yield_decline_curve (soil_ece) | single factor: Yr = 100 - b*(ECe - a) for ECe > a, clamped to [0, 100] | no — reference only |

Declared current policy per service:

- `services/soil-service/soil_science.py` → `SUITABILITY_SCORE_LIMITING_FACTOR`
- `services/sahool-platform/api/crop_suitability.py` → `SUITABILITY_SCORE_WEIGHTED`
- `services/sahool-platform/api/crop_introduction.py` → `SUITABILITY_SCORE_WEIGHTED`

## Why the numbers are not interchangeable

A **zero-score limit** is where a current policy's salinity component reaches 0 (full score up to half of it). A **yield-decline curve** (FAO-56 Table 23 / Maas & Hoffman 1977) gives the soil ECe at which yield *starts* to fall (a) and the loss per dS/m above it (b): `Yr = 100 − b·(ECe − a)`, clamped to [0, 100]. Copying a into a zero-at-limit formula would turn "onset of decline" into "score is zero". The contract therefore compares numbers only within one meaning and one quantity (soil ECe never mixes with irrigation-water ECw).

## Comparison convention

- Inputs are identical for every policy: soil ECe (dS/m) from each crop's breakpoints (0, each zero-score limit and its half, a, ECe at Yr = 50 % and at Yr = 0 %); pH at the midpoint of the crop's optimum range (the same in every source that has the crop); no texture, irrigated, no rainfall input, temperature at the midpoint of the crop's declared range. These synthetic controls reproduce the original full climate points. pH is optimal, so the score differences come from salinity alone.
- `unsuitable` verdicts: soil-service rating `غير ملائم` (score 0); platform rating `غير مناسب` (the 0.35 hard-fail cap). Reference verdict: expected relative yield below 50 % (the FAO-29 Table 4 50 % column). This pairing is a comparison convention for this page, not an approved class mapping.
- `current≠current`: two current policies disagree on `unsuitable`. `<source>≠ref`: that current policy's `unsuitable` verdict differs from the reference's `Yr < 50 %`.
- Crops shown: present in two or more of soil-service, platform crop-suitability, platform crop-introduction and a crop card with a yield-decline curve.

## Summary

- crops compared: 26; input rows: 146
- rows where a current policy and the reference disagree: 49
- rows where two current policies disagree: 2
- divergences between sources with the same meaning: 2 documented, 0 undocumented, 0 stale
- zero-score limits equal to the same crop's yield-decline onset a (probable meaning conflation, see below): 9 (9 documented, 0 undocumented, 0 stale)

## Documented divergences (same meaning, different numbers)

- **date_palm · acceptable_range_zero_at_bounds (soil_ph)**: `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` = 6, 9; `sahool-platform:api.crop_suitability.CROP_TOLERANCES` = 6, 9; `soil-service:soil_science.CROP_PROFILES` = 6.5, 9.
  Reason: pH acceptable lower bound: soil-service 6.5 vs platform (crop-suitability and crop-introduction) 6.0, so pH 6.5 scores 0 in soil-service and inside the tolerable range on the platform (PHASE2 baseline flip). Kept unchanged pending owner decision.
- **sorghum · zero_score_limit (soil_ece)**: `sahool-platform:api.crop_suitability.CROP_TOLERANCES` = 6.5, 0.5; `soil-service:soil_science.CROP_PROFILES` = 8, 0.5.
  Reason: soil-service 8.0 vs platform 6.5 dS/m: both are zero-score limits (score reaches 0 at the value), neither is the FAO-56 Table 23 yield-decline threshold (6.8, slope 16 %/dS/m in sorghum.yaml). Kept unchanged pending the owner's choice of a known-impact transition or a local calibration; impact in docs/farmland/SUITABILITY_POLICY_IMPACT.md.

## Zero-score limits equal to the yield-decline onset: probable meaning conflation

The divergence audit above compares numbers only within one meaning, so it cannot see this case. Each row below is a current **zero-score limit** (the salinity component reaches 0 there) that is numerically identical to the same crop's **yield-decline threshold a** (yield only *starts* to fall there) for the same quantity. It was very likely copied from the threshold into a zero-at-limit formula — the conflation this gap warns about for sorghum's 6.8. At ECe = a the current policy already reports its lowest class (soil-service score 0; platform capped at 0.35) while the reference expects 100 % relative yield. Numbers are unchanged; each entry is pinned with its reason in `DOCUMENTED_MEANING_COINCIDENCES`, and a new or changed coincidence fails `tests_v9/test_crop_suitability_contract.py`.

| crop | zero-score source | limit = a (dS/m) | curve source (reference version) | current output at ECe = a | reference Yr % at a | status |
|---|---|---|---|---|---|---|
| alfalfa | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 2 | `crop_card:alfalfa` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| barley | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 8 | `crop_card:barley` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| cucumber | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | 2.5 | `crop_card:cucumber` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| onion | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 1.2 | `crop_card:onion` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| potato | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 1.7 | `crop_card:potato` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| tomato | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 2.5 | `crop_card:tomato` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| tomato | `soil-service:soil_science.CROP_PROFILES` | 2.5 | `crop_card:tomato` (FAO-56 (Allen et al. 1998) Table 23) | 0.000 غير ملائم | 100.0 | documented |
| wheat | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | 6 | `crop_card:wheat` (FAO-56 (Allen et al. 1998) Table 23) | 0.350 غير مناسب | 100.0 | documented |
| wheat | `soil-service:soil_science.CROP_PROFILES` | 6 | `crop_card:wheat` (FAO-56 (Allen et al. 1998) Table 23) | 0.000 غير ملائم | 100.0 | documented |

Reason (every documented entry): zero-score limit equals this crop's crop-card yield-decline threshold a (Maas-Hoffman onset of decline): probably copied from the threshold into a zero-at-limit formula, so the current salinity component reaches 0 where the reference expects yield to START falling (Yr = 100 %). Number kept unchanged pending the owner's choice of a known-impact transition or a local calibration; impact in docs/farmland/SUITABILITY_POLICY_IMPACT.md.

## Salinity values in the contract (compared crops)

| crop | source | meaning | quantity · method | values | reference (version) |
|---|---|---|---|---|---|
| alfalfa | `crop_card:alfalfa:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 10 dS/m | FAO-56 T23; ECOCROP alfalfa (prefers neutral-alkaline) (not stated in source) |
| alfalfa | `crop_card:alfalfa` | yield_decline_curve | soil_ece · saturation_extract_25c | a=2 dS/m, b=7.3 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Alfalfa) (FAO-56 (Allen et al. 1998) Table 23) |
| alfalfa | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=2 dS/m (full score ≤ 1) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| banana | `crop_card:banana:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 4 dS/m | Banana salt sensitivity (indicative); ECOCROP banana (not stated in source) |
| banana | `crop_card:banana` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.3 dS/m, b=9 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Banana salinity literature (sensitive; not in FAO-56 T23 — indicative) (not stated in source) |
| banana | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=1.5 dS/m (full score ≤ 0.75) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| barley | `crop_card:barley:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 16 dS/m | FAO-56 T23 (tolerant); ECOCROP barley (not stated in source) |
| barley | `crop_card:barley` | yield_decline_curve | soil_ece · saturation_extract_25c | a=8 dS/m, b=5 %/(dS/m) | Maas & Hoffman 1977; US Salinity Lab; FAO-56 T23 (FAO-56 (Allen et al. 1998) Table 23) |
| barley | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=8 dS/m (full score ≤ 4) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| citrus | `crop_card:citrus:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | FAO-56 T23; ECOCROP citrus (not stated in source) |
| citrus | `crop_card:citrus` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.7 dS/m, b=16 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Orange) (FAO-56 (Allen et al. 1998) Table 23) |
| citrus | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=3 dS/m (full score ≤ 1.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| coffee | `crop_card:coffee:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 4 dS/m | Coffee salt sensitivity (indicative); ECOCROP coffee (acidic, optimal 5-6) (not stated in source) |
| coffee | `crop_card:coffee` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=10 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Coffee salinity literature (sensitive; not in FAO-56 T23 — indicative) (not stated in source) |
| coffee | `soil-service:soil_science.CROP_PROFILES` | zero_score_limit | soil_ece · unspecified | limit=2 dS/m (full score ≤ 1) | FAO guidance tables (paraphrased in source comments) (not stated in source) |
| cotton | `crop_card:cotton:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 16 dS/m | FAO-56 T23; ECOCROP cotton (not stated in source) |
| cotton | `crop_card:cotton` | yield_decline_curve | soil_ece · saturation_extract_25c | a=7.7 dS/m, b=5.2 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Cotton) (FAO-56 (Allen et al. 1998) Table 23) |
| cotton | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=7 dS/m (full score ≤ 3.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| cowpea | `crop_card:cowpea:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 10 dS/m | FAO-56 T23; ECOCROP cowpea (not stated in source) |
| cowpea | `crop_card:cowpea` | yield_decline_curve | soil_ece · saturation_extract_25c | a=4.9 dS/m, b=12 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Cowpea) (FAO-56 (Allen et al. 1998) Table 23) |
| cowpea | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=4 dS/m (full score ≤ 2) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| cucumber | `crop_card:cucumber:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | FAO-56 T23; ECOCROP cucumber (not stated in source) |
| cucumber | `crop_card:cucumber` | yield_decline_curve | soil_ece · saturation_extract_25c | a=2.5 dS/m, b=13 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Cucumber) (FAO-56 (Allen et al. 1998) Table 23) |
| cucumber | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=2.5 dS/m (full score ≤ 1.25) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| date_palm | `crop_card:date_palm:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 20 dS/m | FAO-56 T23 (salt-tolerant); ECOCROP date palm (not stated in source) |
| date_palm | `crop_card:date_palm` | yield_decline_curve | soil_ece · saturation_extract_25c | a=4 dS/m, b=3.6 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Date palm) (FAO-56 (Allen et al. 1998) Table 23) |
| date_palm | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=12 dS/m (full score ≤ 6) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| date_palm | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=12 dS/m (full score ≤ 6) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| date_palm | `soil-service:soil_science.CROP_PROFILES` | zero_score_limit | soil_ece · unspecified | limit=12 dS/m (full score ≤ 6) | FAO guidance tables (paraphrased in source comments) (not stated in source) |
| eggplant | `crop_card:eggplant:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | Eggplant salt tolerance (indicative); ECOCROP eggplant (not stated in source) |
| eggplant | `crop_card:eggplant` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=7 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Eggplant salinity literature (moderately sensitive; not in FAO-56 T23) (not stated in source) |
| eggplant | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=2.5 dS/m (full score ≤ 1.25) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| fig | `crop_card:fig:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | Fig salt tolerance (indicative); ECOCROP fig (not stated in source) |
| fig | `crop_card:fig` | yield_decline_curve | soil_ece · saturation_extract_25c | a=2.5 dS/m, b=6 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Fig salinity literature (moderately tolerant; not in FAO-56 T23 — indicative) (not stated in source) |
| fig | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=5 dS/m (full score ≤ 2.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| grape | `crop_card:grape:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | FAO-56 T23; ECOCROP grape (not stated in source) |
| grape | `crop_card:grape` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=9.6 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Grape) (FAO-56 (Allen et al. 1998) Table 23) |
| grape | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=3.5 dS/m (full score ≤ 1.75) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| guava | `crop_card:guava:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | Guava salt tolerance (indicative); ECOCROP guava (wide tolerance) (not stated in source) |
| guava | `crop_card:guava` | yield_decline_curve | soil_ece · saturation_extract_25c | a=3 dS/m, b=6 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Guava salinity literature (moderately tolerant; not in FAO-56 T23 — indicative) (not stated in source) |
| guava | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=4 dS/m (full score ≤ 2) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| mango | `crop_card:mango:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 4 dS/m | Mango salt tolerance (indicative); ECOCROP mango (not stated in source) |
| mango | `crop_card:mango` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=8 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Mango salinity literature (moderately sensitive; not in FAO-56 T23 — indicative) (not stated in source) |
| mango | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=3 dS/m (full score ≤ 1.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| okra | `crop_card:okra:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | Okra salt tolerance (indicative); ECOCROP okra (not stated in source) |
| okra | `crop_card:okra` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=12 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Okra salinity literature (moderately sensitive; not in FAO-56 T23) (not stated in source) |
| okra | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=3 dS/m (full score ≤ 1.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| onion | `crop_card:onion:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | FAO-56 T23; ECOCROP onion (not stated in source) |
| onion | `crop_card:onion` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.2 dS/m, b=16 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Onion) (FAO-56 (Allen et al. 1998) Table 23) |
| onion | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=1.2 dS/m (full score ≤ 0.6) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| papaya | `crop_card:papaya:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 3 dS/m | Papaya salt sensitivity (indicative); ECOCROP papaya (not stated in source) |
| papaya | `crop_card:papaya` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1 dS/m, b=10 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Papaya salinity literature (sensitive; not in FAO-56 T23 — indicative) (not stated in source) |
| papaya | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=2 dS/m (full score ≤ 1) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| peanut | `crop_card:peanut:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 7 dS/m | Maas-Hoffman (moderately tolerant); ECOCROP Arachis hypogaea (not stated in source) |
| peanut | `crop_card:peanut` | yield_decline_curve | soil_ece · saturation_extract_25c | a=3.2 dS/m, b=29 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Maas & Hoffman 1977; FAO-29 (Groundnut) (not stated in source) |
| peanut | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=3 dS/m (full score ≤ 1.5) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| pepper | `crop_card:pepper:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | FAO-56 T23; ECOCROP pepper (not stated in source) |
| pepper | `crop_card:pepper` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=14 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Pepper) (FAO-56 (Allen et al. 1998) Table 23) |
| pepper | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=2 dS/m (full score ≤ 1) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| pomegranate | `crop_card:pomegranate:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | Pomegranate salt tolerance (indicative); ECOCROP pomegranate (not stated in source) |
| pomegranate | `crop_card:pomegranate` | yield_decline_curve | soil_ece · saturation_extract_25c | a=3 dS/m, b=5 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Pomegranate salinity literature (moderately tolerant; not in FAO-56 T23 — indicative) (not stated in source) |
| pomegranate | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=6 dS/m (full score ≤ 3) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| potato | `crop_card:potato:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 8 dS/m | FAO-56 T23; ECOCROP potato (optimal 5.5-6.5) (not stated in source) |
| potato | `crop_card:potato` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.7 dS/m, b=12 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Potato) (FAO-56 (Allen et al. 1998) Table 23) |
| potato | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=1.7 dS/m (full score ≤ 0.85) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| sesame | `crop_card:sesame:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 6 dS/m | Sesame salt tolerance (indicative); ECOCROP sesame (not stated in source) |
| sesame | `crop_card:sesame` | yield_decline_curve | soil_ece · saturation_extract_25c | a=1.5 dS/m, b=9 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Sesame salinity literature (sensitive; not in FAO-56 T23 — indicative) (not stated in source) |
| sesame | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=4 dS/m (full score ≤ 2) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| sorghum | `crop_card:sorghum:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 12 dS/m | FAO-56 T23; FAO crop req. (not stated in source) |
| sorghum | `crop_card:sorghum` | yield_decline_curve | soil_ece · saturation_extract_25c | a=6.8 dS/m, b=16 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (FAO-56 (Allen et al. 1998) Table 23) |
| sorghum | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=6.5 dS/m (full score ≤ 3.25) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| sorghum | `soil-service:soil_science.CROP_PROFILES` | zero_score_limit | soil_ece · unspecified | limit=8 dS/m (full score ≤ 4) | FAO guidance tables (paraphrased in source comments) (not stated in source) |
| sunflower | `crop_card:sunflower:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 10 dS/m | Sunflower salt tolerance (indicative); ECOCROP sunflower (not stated in source) |
| sunflower | `crop_card:sunflower` | yield_decline_curve | soil_ece · saturation_extract_25c | a=3 dS/m, b=6 %/(dS/m) — indicative literature value, not FAO-56 Table 23 | Sunflower salinity literature (moderately tolerant; not in FAO-56 T23) (not stated in source) |
| sunflower | `sahool-platform:api.crop_introduction._INTRO_TOLERANCE` | zero_score_limit | soil_ece · unspecified | limit=4 dS/m (full score ≤ 2) | general FAO/literature guidance (flagged in source as needing variety calibration) (not stated in source) |
| tomato | `crop_card:tomato:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 10 dS/m | FAO-56 T23; ECOCROP tomato (not stated in source) |
| tomato | `crop_card:tomato` | yield_decline_curve | soil_ece · saturation_extract_25c | a=2.5 dS/m, b=9.9 %/(dS/m) | FAO-56 Table 23; Maas & Hoffman 1977 (Tomato) (FAO-56 (Allen et al. 1998) Table 23) |
| tomato | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=2.5 dS/m (full score ≤ 1.25) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| tomato | `soil-service:soil_science.CROP_PROFILES` | zero_score_limit | soil_ece · unspecified | limit=2.5 dS/m (full score ≤ 1.25) | FAO guidance tables (paraphrased in source comments) (not stated in source) |
| wheat | `crop_card:wheat:governing` | governing_knockout_limit | soil_ece · saturation_extract_25c | 10 dS/m | FAO-56 T23; ECOCROP wheat (not stated in source) |
| wheat | `crop_card:wheat` | yield_decline_curve | soil_ece · saturation_extract_25c | a=6 dS/m, b=7.1 %/(dS/m) | Maas & Hoffman 1977; FAO-56 T23; NRCS germination note (FAO-56 (Allen et al. 1998) Table 23) |
| wheat | `sahool-platform:api.crop_suitability.CROP_TOLERANCES` | zero_score_limit | soil_ece · unspecified | limit=6 dS/m (full score ≤ 3) | FAO reference ranges (flagged in source as needing Yemeni-variety calibration) (not stated in source) |
| wheat | `soil-service:soil_science.CROP_PROFILES` | zero_score_limit | soil_ece · unspecified | limit=6 dS/m (full score ≤ 3) | FAO guidance tables (paraphrased in source comments) (not stated in source) |

## Outputs on identical inputs

### alfalfa (pH 7)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | 1.000 ممتاز | — | 100.0 |  |
| 1 | — | 1.000 ممتاز | — | 100.0 |  |
| 2 | — | 0.350 غير مناسب | — | 100.0 | platform≠ref |
| 8.849 | — | 0.350 غير مناسب | — | 50.0 | platform≠ref |
| 15.699 | — | 0.350 غير مناسب | — | 0.0 |  |

### banana (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 0.75 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.3 | — | — | 0.743 جيّد | 100.0 |  |
| 1.5 | — | — | 0.350 غير مناسب | 98.2 | intro≠ref |
| 6.856 | — | — | 0.350 غير مناسب | 50.0 |  |
| 12.411 | — | — | 0.350 غير مناسب | 0.0 |  |

### barley (pH 7.25)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | 1.000 ممتاز | — | 100.0 |  |
| 4 | — | 1.000 ممتاز | — | 100.0 |  |
| 8 | — | 0.350 غير مناسب | — | 100.0 | platform≠ref |
| 18 | — | 0.350 غير مناسب | — | 50.0 | platform≠ref |
| 28 | — | 0.350 غير مناسب | — | 0.0 |  |

### citrus (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.7 | — | — | 0.953 ممتاز | 100.0 |  |
| 3 | — | — | 0.350 غير مناسب | 79.2 | intro≠ref |
| 4.825 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 7.95 | — | — | 0.350 غير مناسب | 0.0 |  |

### coffee (pH 6)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | 1.000 ممتاز | — | — | 100.0 |  |
| 1 | 1.000 ممتاز | — | — | 100.0 |  |
| 1.5 | 0.500 متوسّط | — | — | 100.0 |  |
| 2 | 0.000 غير ملائم | — | — | 95.0 | soil≠ref |
| 6.5 | 0.000 غير ملائم | — | — | 50.0 | soil≠ref |
| 11.5 | 0.000 غير ملائم | — | — | 0.0 |  |

### cotton (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 3.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 7 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 7.7 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 17.315 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 26.931 | — | — | 0.350 غير مناسب | 0.0 |  |

### cowpea (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 2 | — | — | 1.000 ممتاز | 100.0 |  |
| 4 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 4.9 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 9.067 | — | — | 0.350 غير مناسب | 50.0 |  |
| 13.233 | — | — | 0.350 غير مناسب | 0.0 |  |

### cucumber (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.25 | — | — | 1.000 ممتاز | 100.0 |  |
| 2.5 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 6.346 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 10.192 | — | — | 0.350 غير مناسب | 0.0 |  |

### date_palm (pH 7.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | 1.000 ممتاز | 1.000 ممتاز | 1.000 ممتاز | 100.0 |  |
| 4 | 1.000 ممتاز | 1.000 ممتاز | 1.000 ممتاز | 100.0 |  |
| 6 | 1.000 ممتاز | 1.000 ممتاز | 1.000 ممتاز | 92.8 |  |
| 12 | 0.000 غير ملائم | 0.350 غير مناسب | 0.350 غير مناسب | 71.2 | soil≠ref, platform≠ref, intro≠ref |
| 17.889 | 0.000 غير ملائم | 0.350 غير مناسب | 0.350 غير مناسب | 50.0 |  |
| 31.778 | 0.000 غير ملائم | 0.350 غير مناسب | 0.350 غير مناسب | 0.0 |  |

### eggplant (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.25 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 0.930 ممتاز | 100.0 |  |
| 2.5 | — | — | 0.350 غير مناسب | 93.0 | intro≠ref |
| 8.643 | — | — | 0.350 غير مناسب | 50.0 |  |
| 15.786 | — | — | 0.350 غير مناسب | 0.0 |  |

### fig (pH 6.9)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 2.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 5 | — | — | 0.350 غير مناسب | 85.0 | intro≠ref |
| 10.833 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 19.167 | — | — | 0.350 غير مناسب | 0.0 |  |

### grape (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.75 | — | — | 1.000 ممتاز | 97.6 |  |
| 3.5 | — | — | 0.350 غير مناسب | 80.8 | intro≠ref |
| 6.708 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 11.917 | — | — | 0.350 غير مناسب | 0.0 |  |

### guava (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 2 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 0.825 جيّد | 100.0 |  |
| 4 | — | — | 0.350 غير مناسب | 94.0 | intro≠ref |
| 11.333 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 19.667 | — | — | 0.350 غير مناسب | 0.0 |  |

### mango (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 0.350 غير مناسب | 88.0 | intro≠ref |
| 7.75 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 14 | — | — | 0.350 غير مناسب | 0.0 |  |

### okra (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 0.350 غير مناسب | 82.0 | intro≠ref |
| 5.667 | — | — | 0.350 غير مناسب | 50.0 |  |
| 9.833 | — | — | 0.350 غير مناسب | 0.0 |  |

### onion (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | 1.000 ممتاز | — | 100.0 |  |
| 0.6 | — | 1.000 ممتاز | — | 100.0 |  |
| 1.2 | — | 0.350 غير مناسب | — | 100.0 | platform≠ref |
| 4.325 | — | 0.350 غير مناسب | — | 50.0 | platform≠ref |
| 7.45 | — | 0.350 غير مناسب | — | 0.0 |  |

### papaya (pH 6.4)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1 | — | — | 1.000 ممتاز | 100.0 |  |
| 2 | — | — | 0.350 غير مناسب | 90.0 | intro≠ref |
| 6 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 11 | — | — | 0.350 غير مناسب | 0.0 |  |

### peanut (pH 6.25)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 3.2 | — | — | 0.350 غير مناسب | 100.0 | intro≠ref |
| 4.924 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 6.648 | — | — | 0.350 غير مناسب | 0.0 |  |

### pepper (pH 6.4)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 0.825 جيّد | 100.0 |  |
| 2 | — | — | 0.350 غير مناسب | 93.0 | intro≠ref |
| 5.071 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 8.643 | — | — | 0.350 غير مناسب | 0.0 |  |

### pomegranate (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 1.000 ممتاز | 100.0 |  |
| 6 | — | — | 0.350 غير مناسب | 85.0 | intro≠ref |
| 13 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 23 | — | — | 0.350 غير مناسب | 0.0 |  |

### potato (pH 5.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | 1.000 ممتاز | — | 100.0 |  |
| 0.85 | — | 1.000 ممتاز | — | 100.0 |  |
| 1.7 | — | 0.350 غير مناسب | — | 100.0 | platform≠ref |
| 5.867 | — | 0.350 غير مناسب | — | 50.0 |  |
| 10.033 | — | 0.350 غير مناسب | — | 0.0 |  |

### sesame (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 1.5 | — | — | 1.000 ممتاز | 100.0 |  |
| 2 | — | — | 1.000 ممتاز | 95.5 |  |
| 4 | — | — | 0.350 غير مناسب | 77.5 | intro≠ref |
| 7.056 | — | — | 0.350 غير مناسب | 50.0 |  |
| 12.611 | — | — | 0.350 غير مناسب | 0.0 |  |

### sorghum (pH 6.5)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 3.25 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 4 | 1.000 ممتاز | 0.919 ممتاز | — | 100.0 |  |
| 6.5 | 0.375 ضعيف | 0.350 غير مناسب | — | 100.0 | current≠current, platform≠ref |
| 6.8 | 0.300 ضعيف | 0.350 غير مناسب | — | 100.0 | current≠current, platform≠ref |
| 8 | 0.000 غير ملائم | 0.350 غير مناسب | — | 80.8 | soil≠ref, platform≠ref |
| 9.925 | 0.000 غير ملائم | 0.350 غير مناسب | — | 50.0 | soil≠ref, platform≠ref |
| 13.05 | 0.000 غير ملائم | 0.350 غير مناسب | — | 0.0 |  |

### sunflower (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | — | — | 1.000 ممتاز | 100.0 |  |
| 2 | — | — | 1.000 ممتاز | 100.0 |  |
| 3 | — | — | 0.825 جيّد | 100.0 |  |
| 4 | — | — | 0.350 غير مناسب | 94.0 | intro≠ref |
| 11.333 | — | — | 0.350 غير مناسب | 50.0 | intro≠ref |
| 19.667 | — | — | 0.350 غير مناسب | 0.0 |  |

### tomato (pH 6.4)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 1.25 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 2.5 | 0.000 غير ملائم | 0.350 غير مناسب | — | 100.0 | soil≠ref, platform≠ref |
| 7.551 | 0.000 غير ملائم | 0.350 غير مناسب | — | 50.0 |  |
| 12.601 | 0.000 غير ملائم | 0.350 غير مناسب | — | 0.0 |  |

### wheat (pH 6.75)

| ECe (dS/m) | soil-service · LIMITING_FACTOR | platform crop-suitability · WEIGHTED | platform crop-introduction · WEIGHTED | reference Yr % | flips |
|---|---|---|---|---|---|
| 0 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 3 | 1.000 ممتاز | 1.000 ممتاز | — | 100.0 |  |
| 6 | 0.000 غير ملائم | 0.350 غير مناسب | — | 100.0 | soil≠ref, platform≠ref |
| 13.042 | 0.000 غير ملائم | 0.350 غير مناسب | — | 50.0 | soil≠ref, platform≠ref |
| 20.085 | 0.000 غير ملائم | 0.350 غير مناسب | — | 0.0 |  |
