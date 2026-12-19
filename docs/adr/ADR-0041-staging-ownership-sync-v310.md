# ADR-0041 — v310 brings staging's R33–R45 hand changes into the manifest, and v307's verify accepts R45's five items on R27 roles

- **Status:** Proposed. This changes the merged v307, so it needs the owner's acceptance.
- **Date:** 2026-12-16
- **Scope:** `migrations/v310_staging_ownership_sync.sql` and its `.down.sql`, and the verify blocks
  of `migrations/v307_r27_owner_write_functions.sql`.
- **Origin:** branch `feat/staging-ownership-sync-v310-20261216` (PR #1888).

## Context

Rounds R33 to R45 changed staging's database by hand, so a database built from `main` differs from
staging. The round reports say three rounds applied changes to staging:

- **R34:** two worker logins.
- **R35:** `set_tenant_context` became SECURITY INVOKER, R34's model context functions were
  installed, and one more worker login was added.
- **R45:** device, history and plan roles, their grants, the `device_command_scope` policy and
  routines.

R36 to R44 left staging unchanged.

R45 ran after v307 (#1880) had run on staging. Five of R45's statements touch R27 roles:

- `r39_register_device` and `r39_ingest` are owned by `sahool_r27_owner_devices` and executable
  by `sahool_r39_device_call`.
- `confirm_imagery_tracking` is owned by `sahool_r27_owner_imagery` and executable by
  `sahool_r27_call_platform`.
- `sahool_r39_plan_owner` has EXECUTE on `write_actuator_command_outbox_enqueue` and
  `write_iot_command_dispatch_dispatch`.

The R47 device writer checks the first two exactly: owner `sahool_r27_owner_devices`, SECURITY
DEFINER, `search_path=pg_catalog, pg_temp`, and no PUBLIC EXECUTE. `r39_plan` and
`r39_record_dispatch` need the two grants; without them both raise 42501.

v307 as merged allows exactly 51 routines owned by R27 roles, each with an ACL of
`{owner, caller}`. The test was run locally, not against staging. It built a staging copy from
the archived round SQL and re-ran the manifest's v307. v307 then raised:

> routines: differs write_actuator_command_outbox_enqueue; differs
> write_iot_command_dispatch_dispatch; unexpected confirm_imagery_tracking; unexpected
> r39_ingest; unexpected r39_register_device

The next migrator run on staging would therefore stop at v307. Grants that R45 gave R27 roles on
routines outside R27 are not affected; this includes the `sahool_r27_call_platform` grants on
`record_model_history`, `r39_plan` and `r39_record_dispatch`.

## Decision

1. **v307's verify accepts each of the five items in two states only:** absent, or exactly as R45
   left it. "Exactly" means:
   - the same owner;
   - plpgsql SECURITY DEFINER;
   - the same body, pinned by md5;
   - `search_path=pg_catalog, pg_temp`;
   - no overloads;
   - an ACL of `{owner, caller}`, with grant option off.

   For the two writers, the ACL may also hold one more entry: `sahool_r39_plan_owner` EXECUTE,
   granted by the owner.

   Anything else owned by or granted on an R27 role still raises. v307's install path and its
   other checks are unchanged.
2. **v310 installs all 34 R45 steps verbatim,** including these five. Its verify requires them in
   exactly that form, so a fresh database ends up with the footprint measured on the staging
   copy.
3. **The workers are NOLOGIN, with no password.** v310 creates `sahool_r33_plugin_worker`,
   `sahool_r33_actuator_worker` and `sahool_r34_model_worker` as NOLOGIN roles. It still gives
   them CONNECT and their membership in their R27 caller role. A login and its password are deploy
   concerns, so they are never in the repository. Verify does not read LOGIN, so staging's login
   workers verify unchanged.
4. **v310 is staging-only by default (option b) and does not repair drift.** On a database that
   already carries R34–R45 objects (staging, or a database where v310 was installed), it verifies
   read-only and raises on anything partial or different (including an R35-altered
   `set_tenant_context` without the R34/R45 objects). On a database with v307/R27 and no R34–R45
   traces (production), it **skips and changes nothing** — leaving `set_tenant_context` as
   `SECURITY DEFINER` and creating no roles, routines, policies, or grants. Fresh installation
   requires explicit session opt-in `SET sahool_v310.allow_install = 'on'`, which deploy runners
   never set and only live-PostgreSQL certification tests use. Production will not receive v310
   until a separate explicit owner decision after verifying production compatibility with R35's
   `SECURITY INVOKER` `set_tenant_context`.

## Consequences

- v307's file checksum changes. The staging migrator (`deploy/railway/Dockerfile.migrate` →
  `apply_in_compose.sh`) re-applies the manifest and keeps no checksum ledger, so it is not
  affected. A database migrated with `scripts_v9/migrate.py` that has recorded v307 will refuse
  to continue until the owner accepts the new checksum.

## Owner decision points carried over from staging

- **`sahool_r34_model_context_owner` gets CREATE on schema `public` during install.** v310 runs
  R34's `model/apply.sql` verbatim. Its first statement is
  `GRANT USAGE,CREATE ON SCHEMA public TO sahool_r34_model_context_owner`, so the routines can be
  created while that role is set. Its last statement revokes CREATE. The grant therefore lasts
  only inside v310's transaction, and verify then allows USAGE only. A CREATE that stays raises
  "schema grants: unexpected". v310 copies what staging ran and does not redesign it. Whether the
  owner role may hold CREATE at all, even for that short time, is the owner's decision. If not,
  the routines would have to be created by the migration role and then re-owned, which differs
  from staging.

## Copying or restoring the database under another name

`CREATE DATABASE ... TEMPLATE`, and a restore into a database with another name, do not carry the
database ACL, so the three workers lose CONNECT. The integration tests in CI build their
databases this way.

CONNECT is a per-database item, so v310 treats it as a per-database install step. In install
and in verify mode, v310 grants CONNECT on the current database to the worker identities only
when all of them lack it, which is what a copy or restore leaves. When only some lack it, that is
taken as a deliberate revoke: v310 leaves the ACL as it found it, raises a WARNING naming the
workers, and does not fail. A grant is reported in a NOTICE only once the database ACL shows it;
a grant that took no effect (a runner that may not grant CONNECT) leaves all of them without it,
and verify then raises "CONNECT missing". Verify also raises when a worker holds CONNECT with
grant option. (Owner acceptance criteria of 2026-12-16, follow-up to #1888.)

This is the one exception to "verify changes nothing". Every other kind of drift in a copied
database still raises. `test_a_copied_database_gets_connect_back_and_nothing_else_is_repaired`
pins this behaviour. Roles, logins and passwords are cluster-wide, so a copied database does not affect them.

## Alternatives considered

- **Leave v307 unchanged and keep the five items out of v310.** Rejected: staging would still stop
  at v307, and a database built from `main` would lack the routines that R47 code checks for.
- **Move the three routines to non-R27 owners on staging.** Rejected: R47's device writer checks
  that the owner is `sahool_r27_owner_devices`. This would also change staging by hand again.
- **Create the workers as LOGIN with a password.** Rejected: that puts a secret in the
  repository.
