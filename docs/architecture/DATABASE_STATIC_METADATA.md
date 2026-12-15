# Database static metadata contract

`scripts/ci/database_contract_graph.py` produces schema version 2 of
[`database_contract_graph.json`](../../database-audit/generated/database_contract_graph.json).
It reads repository files without starting PostgreSQL. `runtime_verified` and
`production_certified` remain `false`.

## Census and ordered projection

The file census still lists every root `migrations/*.sql` file and reports files
outside `migrations/MANIFEST.txt`. The state projection uses only present,
non-down files in MANIFEST order. Unlisted SQL and rollback files do not become
additional forward migrations. Their named declarations remain in the census
and policy history with `in_manifest_projection: false`.

| Field | Meaning in schema version 2 |
|---|---|
| `created_in`, `manifest_position` | First literal CREATE TABLE declaration, with MANIFEST entries examined before the unlisted census. Repeated CREATE IF NOT EXISTS declarations do not overwrite that origin. |
| `has_tenant_id_at_creation` | Whether the first explicit column list declares `tenant_id`; a word in a default string or constraint reference does not create that column. `null` means the column list was not resolved. |
| `has_tenant_id` | Creation plus literal ALTER TABLE ADD/DROP COLUMN effects in MANIFEST order. `null` means no supported forward creation established the column state. |
| `tenant_column_history` | CREATE and tenant ADD/DROP evidence, with file, line, action and projection membership. |
| `rls_enabled`, `rls_forced` | Last literal ENABLE/DISABLE and FORCE/NO FORCE declarations in the ordered projection. Absence of such a declaration is `false`, not proof of the live setting. |
| `policy_count` | Historical CREATE POLICY count retained for existing readers. |
| `surviving_policy_count` | Distinct `(table, policy name)` pairs surviving literal CREATE/DROP POLICY declarations in MANIFEST order. |
| `policy_declaration_count` | Number of recognized CREATE POLICY declarations in the full file census, including replacements and unlisted SQL. It is not the number of surviving policies. |
| `write_policy_with_check` | Whether a surviving literal policy declaration contains WITH CHECK. A dropped or replaced declaration no longer supplies this evidence. |
| `policies` | Historical CREATE POLICY declarations retained for existing readers. |
| `surviving_policies` | Surviving named declarations with their latest source and line. |
| `policy_declarations`, `policy_history` | Original CREATE declarations and ordered CREATE/DROP events retained for traceability. |

An earlier generator treated tenant columns as creation-only and policies as a
sum of historical CREATE statements. That omitted ALTER additions on `audit_log`
(v87) and `review_decisions` (v183), and counted replaced policies more than once.
The separate fields preserve both origin evidence and the bounded current
projection. No guard threshold or permitted-writer contract is relaxed by this
change.

## Limits that require live reconciliation

`projection.complete_schema_replay` is always `false`. Literal statements inside
DO bodies are declarations; branch conditions, exceptions and transaction
success are not evaluated. EXECUTE strings and function bodies are not applied
as schema effects. `procedural_sources` and `dynamic_sql_sources` expose files
requiring further review. Dynamic loops can create policies absent from this
literal projection, so `policy_count` must not be used as a certified live count.

The supported effects are named CREATE TABLE, tenant ADD/DROP COLUMN, RLS toggles,
and CREATE/DROP POLICY. This bounded scanner does not model table/policy renames,
DROP TABLE, ALTER POLICY, dynamic identifiers, CREATE TABLE AS inheritance, or
separate schema namespaces. Its existing name normalization targets the
repository's lowercase unqualified/public/core names. Reader/writer references
are lexical evidence, not proof of reachable writes, runtime authorization or
exclusive data ownership.

A live acceptance receipt must identify the target database and applied migration
set, then reconcile actual columns, RLS flags and `pg_policies` with this source
projection. No such receipt is produced by this generator or its offline tests.

## Historical v183 diagnostics

[`diagnostic_errata.json`](../../database-audit/diagnostic_errata.json) binds the
two misleading v182 exception labels to the exact v183 file, SHA-256 and source
lines. The migration was renumbered from the v182 P0 fix. Historical SQL bytes
remain unchanged under the recorded maintenance decision. This corrects the
attribution used in documentation and log review; the emitted exception strings
still say v182. DB-NAME-05 therefore retains that explicit runtime residual.
