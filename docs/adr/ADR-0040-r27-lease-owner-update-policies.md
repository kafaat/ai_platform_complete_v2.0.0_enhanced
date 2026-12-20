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

## Amendment (2026-12-16, #1887)

The decision above is unchanged. This amendment corrects one statement and
records how the gate changed around it.

**Correction: the lease-owner column grants.** The Context says the lease-owner
roles "hold UPDATE only on the lease columns those routines write". That is
true of three tables only. The exact column grants in
`migrations/v307_r27_owner_write_functions.sql` are:

| Table | Role | UPDATE columns |
|---|---|---|
| `model_promotion_history_runtime` | `sahool_r27_model_lease_owner` | `claim_token, claimed_by, lease_until, status, status_reason` |
| `model_rollback_history_runtime` | `sahool_r27_model_lease_owner` | `claim_token, claimed_by, lease_until, status` |
| `iot_command_dispatch` | `sahool_r27_actuator_lease_owner` | `claim_token, claimed_by, lease_until, status, physical_effect, reason, adapter_receipt, updated_at` |
| `marketplace_plugin_execution_runs` | `sahool_r27_plugin_lease_owner` | `claim_token, claimed_by, lease_until, status` |
| `marketplace_plugin_runtime_events` | `sahool_r27_plugin_lease_owner` | `claim_token, claimed_by, lease_until, status` |

So on `iot_command_dispatch` the unconditional UPDATE policy reaches the
outcome columns `physical_effect`, `reason` and `adapter_receipt` as well as the
lease columns, and `model_promotion_history_runtime` adds `status_reason`. The
routines that write them are still the only path, since no login role is a
member of a lease-owner role, but the exemption covers more than lease state.

**Gate changes.** An independent lab and reviewer found that the gate matched
only the literal `WITH CHECK (true)`. It now also fails:

- an UPDATE or ALL policy (ALL being the default command) whose `USING` is
  trivially true and that has no `WITH CHECK`, because PostgreSQL then uses
  `USING` as the check, and a DELETE policy whose `USING` is trivially true
  (it lets the role delete any row it can see; lab receipt 1887-v1);
- a trivially-true check in any case, whitespace or parenthesisation:
  `true`, a quoted PostgreSQL boolean spelling (`'t'`, `'yes'`, `'on'`, `'1'`,
  any unique prefix, surrounding space ignored), any of these under
  `::bool`/`::boolean` (also `1::boolean`), `NOT` of a trivially-false
  expression (`NOT FALSE`, `NOT 'off'`, `NOT NOT true`), `X = X` where both
  sides are trivially true, trivially false, the same integer or the same
  quoted string, whether quoted with `'`, `E'` or dollars (`1 = 1`,
  `(1)=(1)`, `true = true`, `'a' = 'a'`, `'a' = E'a'`, `$$a$$ = $$a$$`),
  `NULL IS NULL` (also `NULL ISNULL`, `(NULL) IS NULL`, `NULL::int IS NULL`,
  `(NULL::int) IS NULL`), a literal string, integer or boolean `IS NOT NULL`
  or `NOTNULL`, and a top-level `OR` with one such disjunct.

Before any of this is read, SQL comments are blanked and the contents of string
literals and quoted identifiers are masked. So a `;` inside a literal does not
end the statement, a comment does not hide `true`, and a word such as `for
select` inside a quoted policy name is not taken for the command, which is read
from the clause after `ON <table>`. A policy built inside a string literal
(`EXECUTE '...'`, `format('...')`) is analysed as SQL as well. A dollar-quoted
string right after `DO`, `DO LANGUAGE <name>` or `AS`, judged on the text with
comments blanked, is a body and is read as SQL in its own scope; any
other dollar-quoted string is a value, masked like a quoted literal (so a `;`, `(`
or `)` inside one cannot end the statement or the clause) and re-read as SQL on
its own, like `EXECUTE '...'`, verbatim (`''` is read as `'` only inside a
single-quoted literal, and `E'...'` escape sequences are decoded inside
`E'...'` literals). Policy text nested in strings is read up to eight levels
deep; deeper policy text is reported as a failure rather than skipped (lab
receipt 1887-v2, after the merge of #1887). A policy whose head cannot be parsed counts as a
write policy, so a policy on a `U&"..."` table name is reported even when it is a
SELECT policy.

The normaliser is conservative, not a SQL parser. It does not catch: `AND` of
trivially-true terms, `CAST(... AS boolean)`, `IS TRUE`/`IS NOT FALSE`,
comparisons other than `=` (including `IN`, such as `1 IN (1)`), functions or subqueries that always return true,
schema-qualified, quoted or chained casts (`'t'::pg_catalog.bool`,
`'t'::"bool"`, `'2'::int::boolean`), typed literals (`bool 't'`), signed
integers (`- 1 = -1`, `+1 = 1`), decimals (`1.0 = 1.0`), Unicode-escaped
string literals (`U&'t'`; their escapes are not decoded, also inside `EXECUTE` text), casted or negated nullability predicates
(`1::int IS NOT NULL`, `NOT (NULL IS NOT NULL)`), dynamic SQL assembled
with `||` or passed as a `format` `%s` argument, a column or function compared
with itself (`current_user = current_user`), and `ALTER POLICY ... USING
(true)` (the command is not in the statement). Block comments nest as in
PostgreSQL. A quoted boolean spelling may use `'`, `E'` or dollar quotes
(`E't'`, `$$t$$`). A dollar-quote tag is read as PostgreSQL lexes an identifier:
a letter, `_` or any character past ASCII, then those or digits, so `$é$`, `$тег$`
and `$x·y$` open a dollar-quoted string as `$x$` does; and an identifier continues
through any character past ASCII and through `$`, so `x·$a$` opens none (lab
receipt main-57864373-post-v1, R01-R06: before this, a quote, comment marker, `;`
or `(` inside such a value hid a policy from the gate). Tags keep their case, as in PostgreSQL
(`$A$` does not close `$a$`): expressions are masked as written and keywords matched without
case, and only ASCII letters are lowered, so offsets never shift (`İ` lowers to two characters
with Python's `str.lower`). Whitespace is PostgreSQL's (ASCII space, tab, newline, carriage
return, form feed); a quoted boolean spelling is trimmed as PostgreSQL's boolean input trims
it, which also takes vertical tab (lab receipt 1923-v1, V01-V05). SQL structure (`CREATE POLICY`, the policy head, `USING`, `WITH CHECK`,
`IS [NOT] NULL`, casts) is matched with ASCII-only `\s`, `\w` and `\b`, so a no-break space or
any other character past ASCII is part of an identifier: it cannot carry a fake `FOR` clause in a
policy or table name, or a fake `WITH CHECK` in a function name (two fresh reviews of #1923).
`DO` and `AS` open a body only as words of their own: not at the end of an identifier that
runs through a character past ASCII (`x€as $$...$$`) or of a qualified name (`public.as`), which
PostgreSQL reads as a typed literal.
Two literals compared with `=` are read as PostgreSQL reads them (lab receipt 1923-v2):
quoted pieces separated by whitespace holding a newline are one literal (`'a'<newline>'b'`),
`N''` is bpchar and its comparison ignores trailing spaces, and a value under an explicit
`COLLATE` (one or more) is still a literal, as is one cast to `text`, `varchar` or `bpchar`
(lab receipt 1923-v3). Casts apply innermost first and the outermost type is the one
compared: `bpchar` cast to `text` or `varchar` drops its trailing spaces
(`'a'::bpchar::text = 'a '` is false); `bpchar` against `text` compares as text
(`'b '::bpchar = 'b '::text` is false); `bpchar` against `varchar`, `bpchar` or an
untyped literal compares as `bpchar`, without trailing spaces (`'a'::bpchar = 'a '::varchar`
is true). This was checked against PostgreSQL 16 on every pair of eight literal forms under
cast chains of up to two casts (63,504 comparisons), with no contradiction (hospital review of
#1923 found the earlier reading treating any `bpchar` in a chain as the compared type). A newline is `\n` or `\r`, as in PostgreSQL's scanner: it continues a literal and ends a
`--` comment, including in SQL unpacked from an `E''` string (lab receipt 1923-v4). Other
casts (`::name`, a bounded `varchar(n)`, which truncates: `'ab'::varchar(1) = 'a'` is true, `CAST(... AS text)`) and functions of literals
are not read and stay unknown.
Octal and hex escapes in `E''` are bytes of the UTF-8 text (`E'\xC3\xA9' = 'é'` is true).
Accepted loss (hospital review of #1923): the gate before this change misread SQL
text in several ways, and through those misreadings it flagged some always-true
policies by luck. This change reads the text as PostgreSQL does, so a policy that
was caught only through a misreading, and whose truth comes from a term the gate
does not read, is no longer caught. The rule is general; the misreadings found by
review so far are examples, not a complete list:

- two different literals were equal when boolin gives them the same boolean
  (`'t' = 'true'`, `'f' = 'no'`, `'t' = 't '`, `E't' = 'yes'`, `$$t$$ = 'on'`);
- the text was lowercased with `str.lower()` before reading, so literals differing
  only in case compared equal (`'A' = 'a'`, `'É' = 'é'`), `E''` escapes changed
  meaning (`E'\X74'`, which PostgreSQL reads as `X74`, became the hex escape for
  `t`; `E'\N'`, `E'\T'`, `E'\R'` became control characters), and a character whose
  lowercase is longer (`İ`) shifted the clause sliced out of the statement;
- `E''` hex and octal escapes were decoded one code point per byte (Latin-1), not
  as UTF-8 bytes (`E'\xdf\xbf'` compared equal to `'ß¿'`);
- a `--` comment ending at a bare CR ran on to the next LF (CRLF files are
  unaffected).

Examples now missed, all true on PostgreSQL 16: `1 < 2 OR 't' = 'true'`,
`'A' = 'a' OR 1 < 2`, `E'\X74' = 't' OR 1 < 2`, `E'\xdf\xbf' = 'ß¿' OR 1 < 2`,
`('t' = 'yes') = ('f' = 'no' OR 2 < 1)`, `(true --c<CR> AND 1 < 2<LF>)`, and
`CREATE POLICY p ON İ FOR INSERT WITH CHECK ((true OR 1<2) AND 1<2)`. The unread
terms include, among others, `<` and `>`, `IN`, `current_user = current_user`,
numeric forms such as `1.0 = 1.0` and `- 1 = -1`, typed casts such as
`'t'::pg_catalog.bool` or `varchar(1)`, `b IS NULL OR b IS NOT NULL` and `U&''`; the
gate does not evaluate these, and that list is not complete either. What is not
accepted is a policy the gate misses for any other reason: a case where the gate
now misreads text it read correctly before.

Equal values make the comparison true; a difference under `COLLATE`, or in a comparison
resolved as `bpchar`, is treated as unknown, not false, since a collation may be
nondeterministic.

Known false positives, all of which block a migration rather than let one
through: a string that mentions a policy is read as SQL (`COMMENT ON POLICY ...
IS '... WITH CHECK (true)'`, `RAISE NOTICE`); and a `RESTRICTIVE` policy is
judged like a permissive one. Two string literals compare as text, as PostgreSQL
compares them (`'t' = 'true'` is false, so `NOT 't' = 'true'` is true); they were
once read as booleans, which made that `NOT` look false (third review of #1923). A comment marker inside a dollar-quoted or `E'...'` string ends
with the string (second review of #1887). A comment that merely mentions `WITH CHECK (true)` no
longer fails the gate. The exemption itself is
unchanged: the same five statements, only in v307, each exactly once. Two tests
now pin what the lab's surviving mutants showed was unpinned: a duplicate of an
exempt statement fails the presence check, and an R27 role's unconditional
UPDATE policy on a table the exemption does not name fails.

Applied to every migration in the repository, the tightened rules find nothing
new in the gate's scope (after v191, plus v192 and v194). Outside that scope,
`v113_phase_runtime_workers_jobs.sql` (five `FOR ALL TO sahool_jobs` policies)
and `v121_marketplace_ecosystem.sql` (two global-catalogue policies) carry
literal `WITH CHECK (true)`, as before; the gate does not scan them.
