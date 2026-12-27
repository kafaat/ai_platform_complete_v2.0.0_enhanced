# ADR-0062 — A field's surface salinity comes from its surface, and a critical reading is heard from any depth

- **Status:** Accepted by the owner on 2026-12-26 (the rule). Acceptance allows no merge, no
  deployment, and no automatic irrigation or leaching.
- **Date:** 2026-12-26
- **Scope:** `services/sahool-platform/core/salinity_policy.py` (the rule) and its readers: the stored
  field state, field intelligence and its alerts, dual ETc, the root-zone profile, irrigation advice,
  recommendations, diagnosis, the season page; soil-service's profile; the actuator's sensor rules.
- **Not in it:** root policies per crop, sample locations, salt movement, checks after leaching
  (phase 2), and anything predictive (phase 3).

## Context

The stored state took the newest ECe of the field whatever its depth: a low reading of 30–60 cm hid a
critical surface, and the other way round. Field intelligence took the shallowest layer and dropped a
critical subsoil when the surface was low. The two therefore disagreed about the same samples. A
sample with no recorded depth was published to soil-service as 0–30 cm. Irrigation advice said that
the field had no laboratory EC even when it had one.

## Decision

1. **The surface speaks for the surface.** It is the newest accepted laboratory ECe of a layer that
   starts at 0 and ends at 30 cm or less. Two samples of that day that disagree: the higher one.
2. **A critical ECe (8 dS/m or more) is heard from any depth and place of the field.** It stands until
   its own place and whole depth are measured again, lower. A mixed sample that spans more than that
   depth answers only when it is too low to hide a critical part. A critical reading of unknown depth
   may be of the surface or of the layer under it: it stands until 0–30 and 30–60 cm are each
   measured again by the same rule. Its age alone never answers it.
3. **What was not measured is said**: `missing`, `old`, `unknown_depth`, `other_extract`,
   `unverified`, `conflicting`. A deeper layer never stands in for the surface, and no depth is
   invented: the platform refuses to publish a laboratory sample without one, and soil-service refuses
   a laboratory EC pushed to it without one (`laboratory_ec_depth_required`). The legacy table
   recorded no depths, so its ECe is evidence of an unknown layer.
4. **Each reading has its own age**, from its sampling day: 365 days or more is old. An old critical
   reading asks a person to sample again; it is never counted as today's value.
5. **One rule for every reader**, so the stored state, field intelligence and the alerts agree.
6. **Root-zone ECe is another value**: the measured depths weighted over the crop's roots, or unknown.
7. **Nothing opens a valve from salinity alone.** Advice under a standing critical ECe changes no
   amount and waits for an expert; a person who asks for irrigation is told and decides. A sensor rule
   on salinity may close a valve and never open one. The actuator knows such a sensor by its name,
   which the installer writes freely: a name it does not recognise is not held back.
8. **An automatic opening reads the laboratory again.** A sample may be accepted after the advice was
   authorized: a standing critical ECe refuses the reservation (`SOIL_SALINITY_REVIEW_REQUIRED`) and
   the opening itself (`soil_salinity_review_required`). A close asks nothing. A result accepted
   after that last check and before the water flows is not seen. The actuator must know the reason:
   one it does not know is no answer to it, so it pauses the tenant's openings and writes no receipt.
9. **A reading its laboratory is unsure of is told and not used**: below a confidence of 0.8, or with
   none, it is `unverified`, in the profile that field intelligence reads. A critical one of any
   depth still asks for a person (`doubted`), and it answers for no other reading. A corrected result
   of the same sample does not withdraw it; a later sample does. The check before an automatic
   opening reads the platform's own laboratory tables, which hold no confidence: an unsure critical
   reading pushed straight to soil-service asks for a person and does not stop that opening.
10. **A limit of ECe is compared with ECe only.** An EC typed or sent without its method, or of a
    diluted extract, reads lower than ECe: above the limit it warns as before, below it nothing is
    known, and the answer says so (`shared/agronomy/crop_salinity.py`). It lifts no zone's score,
    classes no zone alone, adds no confidence and excludes no salinity risk. A figure that is no
    number is refused. The reverse error, a reading above ECe, is possible for pore water,
    whose EC can exceed ECe: it then warns too early, never too late.
11. **No sentence orders leaching or gypsum from a salinity figure.** Each one names what must be
    checked first: drainage, water table and sodium. Critical salinity of the surface asks for a
    person, so it is not executable even where direct execution is switched on, and the persisted
    salinity state proposes leaching only with the soil's class known and the sodium safe. Irrigation
    advice for a draining field still counts a leaching depth in its gross figure, as FAO-29 has it;
    it names the checks beside the figure, and a person approves the advice.

## Alternatives

- *The highest reading of any depth is the field's class.* One number, but the subsoil then rules
  the surface index and the farmer cannot tell which layer to treat.
- *The newest reading of the field.* This was the fault.
- *Assume 0–30 cm when the depth is missing.* It invents the fact the decision rests on.

## Consequences

- A field whose only ECe is in the legacy table loses its class and asks for the depth; a critical
  one still asks for a person.
- The actuator goes out before or with the platform, or a refused opening holds up the tenant's
  other openings for up to 45 seconds.
- Soil-service goes out before or with the platform. Profiles composed before it list only the
  selected reading of a layer: rebuild each field's profile once, then recompute stored states. The
  laboratory's evidence is not changed by either.
- The surface limit of 30 cm is the owner's working value; an agronomist may narrow it in one place
  (`SURFACE_BOTTOM_CM`).
- The rule sees places only where the sampling plan recorded a zone. Two samples without one are one
  place. Zones are compared by name, not by the zone plan they belong to: after a plan is replaced, a
  zone of the same name counts as the same place.
- Every figure that reads the surface class must read the standing critical ECe beside it. Narrowing
  the class to the surface had raised the sustainability index of a field with a critical subsoil to
  "excellent"; that index, the guard's context and the soil agent now read both.
