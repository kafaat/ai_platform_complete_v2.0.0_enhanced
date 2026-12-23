# ADR-0052 — Specialty is a separate, server-side attribute; approvals keep separation of duties

- **Status:** Accepted (owner decision 2026-12-23, package F180-N04, option 1 "Specialty as a separate attribute"); implemented on branch `claude/specialty-and-sod-20261223` for the permissions carrier C-F180-06 (with DATA-01 and #1999). Not merged, not deployed.
- **Date:** 2026-12-23
- **Gaps:** `ROLE-DICTIONARY-DOES-NOT-CARRY-SPECIALIST-AUTHORITY-01`; the separation-of-duties part of `DECISION-PROVENANCE-AND-SOD-01` (`sahool-brain/gaps/registry.md`).

## Context

The identity service issues five roles (`owner/admin/expert/farmer/viewer`); the platform
normalises them to `owner/manager/agronomist/worker/viewer` (`api/platform_runtime.py`,
`_ROLE_ALIASES`) and grants permissions by role (`core/authorization.py`, `_ROLE_PERMISSIONS`).
`DECISION_APPROVE` is held by owner, manager and agronomist alike, so any agronomist could sign
off any specialist decision (irrigation, water quality, soil, pesticides), and nothing linked an
identity to a professional field. Separation of duties existed in pieces: decision-service refuses
a creator reviewing their own candidate (`same_actor`, `DECISION_REQUIRE_SEPARATION_OF_DUTIES`,
on in production, with the single-operator exception of 2026-11-09); the advisor and the
guardrails approvals each carry their own self-approval check; the open water-quality (#2003),
manual-irrigation (#2004) and soil-calibration (#2006) changes each need one.

The owner chose (2026-12-23):

- keep the existing roles; add an independently managed, trusted **specialty**;
- enforce separation of duties: who recommends, builds or records an item never approves it, and
  where two approvals are required the approvers differ;
- reuse the existing authentication, authorization and ownership components; no parallel
  framework; one cumulative security qualification for the carrier.

## Decision

1. **Storage — one append-only table owned by sahool-platform, `user_specialty_events` (v317).**
   One row per grant or revoke, keyed by the JWT `sub` (the auth service's `users.id`), exactly as
   `farm_access_grants` (v287, owner decision C) — the platform's existing server-side grant
   pattern. Tenant-isolated under FORCE RLS both ways; INSERT only in an owner context
   (`app.current_role = 'owner'`, which identity roles owner and admin normalise to) with the
   recorded actor equal to the session user; no self-grant (CHECK); UPDATE, DELETE and TRUNCATE
   refused by trigger for every role. The table is its own audit trail (actor, reason, time,
   expiry). Vocabulary: `water_quality`, `soil`, `irrigation`, `pesticides`, `energy`; adding one
   is a migration and an amendment here.
2. **Transport — a server-side lookup, never a client value.** `api/routers/rbac.py`
   `load_specialties(conn, user)` reads the current grants inside `tenant_connection` and sets
   `UserSchema.specialties`. A token claim, header or body is never read. `None` (not loaded,
   or v317 absent) grants nothing.
3. **Helpers, next to `has_permission`.** `core.authorization.has_specialty(user, s)`,
   `require_specialty(user, s)`, `can_manage_specialties(user)` (= `USER_CHANGE_ROLE`, owner only)
   and `require_distinct_approver(recorded_by, approver, *, prior_approvers=())`. The pure rules
   live in `shared/security/specialty_authority.py` so soil-service and decision-service call the
   same ones; decision-service's `same_actor` now delegates there (behaviour unchanged).
   `require_distinct_approver` fails closed on an unknown recorder (`sod_recorder_unknown`).
4. **Management.** `grant_specialty` / `revoke_specialty` (owner only, reason 10–2000 characters,
   timezone-aware expiry, never to oneself). No HTTP route in this change: adding one changes the
   generated route inventories, which the carrier regenerates once.
5. **Decision approval on main.** With `SAHOOL_SPECIALTY_ENFORCE` on (default off), an `approve`
   through `POST /api/v1/decisions/{id}/review` first reads the candidate from decision-service;
   if its type needs a specialty (`specialty_for_decision_type`: irrigation*, water_quality*,
   soil/fertigation/nutrient, pesticide/spray/chemical, energy), the approver must hold it and must
   not be the candidate's creator (403 with a stable code). A specialist sign-off has no
   single-operator exception. Other types are left to the role permission and to
   decision-service's own separation of duties. With the switch off nothing is read and nothing
   changes.

## Alternatives considered

- **Specialty as new roles** (e.g. `water_specialist`): rejected by the owner; it multiplies roles
  and couples level of access with professional field.
- **Specialty as a signed JWT claim from the identity service**: the token issuer is
  `services/auth/main.py`, owned by the open #1999; a claim also cannot be revoked before the
  token expires. A server-side read is revocable at once and keeps the platform's grant pattern.
- **Reuse `scout_specialist_credential_events` (v270)**: owned by scout-ingest-service, keyed by
  the platform `users.id` (not the JWT sub, decision C), limited to plant-protection disciplines
  and to expert/agronomist subjects with licence evidence. It records a professional registry
  check; it stays for scouting and may later feed a specialty grant, but is not the attribute.
- **A specialty column on the platform `users` table**: keyed by the platform id, not the sub,
  and loses the grant history.
- **Platform-side self-approval check on every decision type**: would override decision-service's
  single-operator exception (owner decision 2026-11-09) for low-risk candidates; kept only where a
  specialty is required.

## Consequences

- Before `SAHOOL_SPECIALTY_ENFORCE` is switched on (an owner decision): apply v317, grant the
  specialties, and make every producer of a specialist candidate stamp `created_by` (an unknown
  creator is refused). A single-owner tenant cannot grant itself a specialty.
- Registration the carrier adds (files owned by open PRs, not edited here): `migrations/MANIFEST.txt`
  and `scripts_v9/run_migrations.sql` (v317 after v316), `docs/architecture/db_ownership.yml`
  (owner/writer sahool-platform), the platform shrink-ratchet identity exception
  (`docs/architecture/platform_shrink_ratchet.json`), the regenerated
  `tenant_guc_scope_baseline.json` provenance, and the ADR index `docs/adr/README.md`.
- Open PRs call the helpers where they approve (listed in the carrier hand-off): #2003 second
  water-quality approval, #2004 manual-irrigation approval, #2006 soil-moisture calibration approval.

## Verification

- Unit: `services/sahool-platform/tests/test_specialty_authority.py`.
- Live, PostgreSQL 16, restricted role: `tests_v9/test_specialty_grants_live_pg.py`
  (`SPECIALTY_GRANTS_CERTIFICATION_REQUIRED=1`), CI step "Specialty grants and separation of
  duties (F180-N04, v317, restricted role)".
- Mutants killed: self-approval allowed; specialty from a client header honoured; missing
  specialty treated as granted; a non-owner can grant (in Python and in the v317 policy).
