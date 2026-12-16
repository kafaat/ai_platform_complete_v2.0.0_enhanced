# ADR-0040 — The five R27 lease-owner UPDATE policies are exempt from the unconditional-WITH-CHECK gate

- **Status:** Accepted (owner decision, 16 December 2026).
- **Date:** 2026-12-16
- **Scope:** `scripts/ci/fii_rls_write_policy_gate.py` and `migrations/v307_r27_owner_write_functions.sql` only.
- **Origin:** [#1880](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/pull/1880) (v307 installs the R27 owner-write, lock and lease routines).

## Context

`fii_rls_write_policy_gate.py` rejects any migration after v191 that contains
`WITH CHECK (true)`. The rule exists because a tenant write policy with an
unconditional check lets a write land in any tenant.

v307 carries into the repository the R27 install that staging already runs
(`install27.sql`, applied by hand, plus the R31 imagery change). R27 creates five
UPDATE policies of the form

    CREATE POLICY sahool_r27_<x>_lease_owner_update ON public.<table>
      FOR UPDATE TO sahool_r27_<x>_lease_owner USING (true) WITH CHECK (true);

on `model_promotion_history_runtime`, `model_rollback_history_runtime`,
`iot_command_dispatch`, `marketplace_plugin_execution_runs` and
`marketplace_plugin_runtime_events`. Each is scoped `TO` a NOLOGIN lease-owner
role. Those roles own the SECURITY DEFINER lease routines (claim, renew,
complete) that background workers call. The routines claim queued work across
tenants, so there is no single tenant that a policy condition could name, and
the roles hold UPDATE only on the lease columns those routines write. No login
role is a member of a lease-owner role, and v307 raises if one is.

v307's verify mode compares the database with exactly this text and refuses
any drift. A different policy in the repository would therefore make the first
v307 deploy on staging fail. It would also change staging's security behaviour
without a separate review.

## Decision

The gate exempts these five exact statements, only in
`migrations/v307_r27_owner_write_functions.sql`. Each must be present exactly
once.

- Any other `WITH CHECK (true)` in v307 still fails the gate.
- One of these statements in any other migration still fails the gate.
- If v307 stops containing one of them, the gate fails, so the exemption cannot
  outlive the policy it names.

`tests/security/test_fii_rls_write_policy_gate.py` pins all three properties.
Three weakened versions of the gate each fail those tests: the exemption applied
to every file, the presence check dropped, and every `WITH CHECK (true)` in v307
removed.

## Alternatives considered

- **Conditional policies.** These would have to name a tenant, or a predicate on
  lease state. A cross-tenant worker has no tenant to name. A lease-state
  predicate would duplicate what the definer routines already enforce. Either
  would change staging's live policies, which v307 would then have to rewrite in
  place.
- **Rewording the SQL so the regular expression does not match.** Rejected: it
  hides the policy from the gate instead of recording the decision.
- **Leaving #1880 as a draft until R27 is redesigned.** Rejected by the owner.
  The R28 to R34 consumer patches all depend on these routines reaching main.

## Consequences

The exemption is narrow and visible: one file, five statements, each named in
the gate and in this ADR. Any later change to R27 policies needs a new decision.
