from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations" / "v192_fii_rls_write_fail_closed.sql"


def test_fii_rls_static_ratchet_passes():
    result = subprocess.run(
        [sys.executable, "scripts/ci/fii_rls_write_policy_gate.py", "--root", str(ROOT)],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_v192_is_fail_closed_for_both_initial_tables():
    sql = MIGRATION.read_text(encoding="utf-8")
    for table in ("scouting_pins", "prescriptions"):
        assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
        assert f"CREATE POLICY tenant_isolation ON {table}" in sql
    assert sql.count("WITH CHECK") == 2
    assert "IS NULL\n                OR" not in sql
    assert (
        sql.count("tenant_id::text = NULLIF(current_setting('app.current_tenant', true), '')") == 4
    )


# --- ADR-0040: the v307 lease-owner exemption is exact, file-scoped and cannot go stale ---

GATE = ROOT / "scripts" / "ci" / "fii_rls_write_policy_gate.py"
V307 = ROOT / "migrations" / "v307_r27_owner_write_functions.sql"


def _gate_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("fii_rls_write_policy_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run_gate(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE), "--root", str(root)],
        text=True,
        encoding="utf-8",
        capture_output=True,
    )


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    (tmp_path / "migrations").mkdir()
    for name, text in files.items():
        (tmp_path / "migrations" / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_exemption_names_exactly_the_five_lease_owner_policies_in_v307():
    statements = _gate_module().exempt_statements()
    sql = V307.read_text(encoding="utf-8")
    assert len(statements) == len(set(statements)) == 5
    assert all(sql.count(s) == 1 for s in statements)
    assert sql.count("WITH CHECK (true)") == 5
    assert all(" TO sahool_r27_" in s and "_lease_owner USING (true)" in s for s in statements)


def test_another_unconditional_check_in_v307_still_fails(tmp_path: Path):
    extra = "CREATE POLICY x ON public.t FOR UPDATE TO sahool_app USING (true) WITH CHECK (true);\n"
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + extra})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{V307.name}: unconditional WITH CHECK" in result.stdout


def test_an_exempt_statement_in_another_migration_still_fails(tmp_path: Path):
    statement = _gate_module().exempt_statements()[0]
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_copy.sql": statement + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1
    assert "migrations/v999_copy.sql: unconditional WITH CHECK" in result.stdout


def test_a_missing_exempt_statement_fails_so_the_exemption_cannot_outlive_it(tmp_path: Path):
    statement = _gate_module().exempt_statements()[2]
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8").replace(statement, "")})
    result = _run_gate(root)
    assert result.returncode == 1
    assert "exempt lease-owner policy not present exactly once" in result.stdout


def test_a_duplicate_exempt_statement_in_v307_fails_the_presence_check(tmp_path: Path):
    statement = _gate_module().exempt_statements()[1]
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + statement + "\n"})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"exempt lease-owner policy not present exactly once: {statement}" in result.stdout


def test_an_r27_role_policy_on_a_table_v307_does_not_name_still_fails(tmp_path: Path):
    extra = (
        "CREATE POLICY sahool_r27_model_lease_owner_update ON public.fields FOR UPDATE "
        "TO sahool_r27_model_lease_owner USING (true) WITH CHECK (true);\n"
    )
    root = _tree(tmp_path, {V307.name: V307.read_text(encoding="utf-8") + extra})
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{V307.name}: unconditional WITH CHECK" in result.stdout
    assert "not present exactly once" not in result.stdout


# --- An UPDATE or ALL policy without WITH CHECK uses USING as its check (PostgreSQL docs) ---

USING_ONLY = "unconditional USING without WITH CHECK on a write policy"


@pytest.mark.parametrize(
    "policy",
    [
        "CREATE POLICY p ON public.t FOR UPDATE TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t FOR ALL TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t\n    FOR UPDATE\n    USING ( (TRUE) );",
        "CREATE POLICY p ON public.t FOR UPDATE USING (1 = 1);",
        "CREATE POLICY sahool_r27_model_lease_owner_update ON public.fields FOR UPDATE "
        "TO sahool_r27_model_lease_owner USING (true);",
    ],
)
def test_an_unconditional_using_on_a_write_policy_without_with_check_fails(
    tmp_path: Path, policy: str
):
    v307 = V307.read_text(encoding="utf-8")
    if "sahool_r27" in policy:  # an R27 role on a table the exemption does not name
        name, files = V307.name, {V307.name: v307 + policy + "\n"}
    else:
        name, files = "v999_using_only.sql", {V307.name: v307, "v999_using_only.sql": policy}
    root = _tree(tmp_path, files)
    result = _run_gate(root)
    assert result.returncode == 1
    assert f"migrations/{name}: {USING_ONLY}" in result.stdout


@pytest.mark.parametrize(
    "policy",
    [
        "CREATE POLICY p ON public.t FOR SELECT TO sahool_app USING (true);",
        "CREATE POLICY p ON public.t FOR DELETE TO sahool_app USING (tenant_id = x);",
        "CREATE POLICY p ON public.t FOR UPDATE USING (tenant_id::text = "
        "NULLIF(current_setting('app.current_tenant', true), ''));",
        "CREATE POLICY p ON public.t FOR UPDATE USING (true) WITH CHECK (tenant_id = x);",
    ],
)
def test_a_read_or_conditional_policy_is_not_an_unconditional_write(tmp_path: Path, policy: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_ok.sql": policy + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 0, result.stdout


# --- A trivially-true check is unconditional whatever its spelling ---


@pytest.mark.parametrize(
    "check",
    [
        "(TRUE)",
        "( True )",
        "((true))",
        "(\n  true\n)",
        "(1=1)",
        "(1 = 1)",
        "('t')",
        "('t'::bool)",
        "('true'::boolean)",
        "('on'::BOOLEAN)",
        "(true::boolean)",
        "(NOT FALSE)",
        "(true OR tenant_id = x)",
        "(tenant_id = x OR (1 = 1))",
        "(note = ')' OR true)",
    ],
)
def test_a_trivially_true_with_check_fails(tmp_path: Path, check: str):
    policy = f"CREATE POLICY p ON public.t FOR INSERT TO sahool_app WITH CHECK {check};\n"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_check.sql": policy},
    )
    result = _run_gate(root)
    assert result.returncode == 1
    assert "migrations/v999_check.sql: unconditional WITH CHECK" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "(tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''))",
        "(true_flag)",
        "(is_true(x))",
        "(note = 'true')",
        "(1 = 2)",
        "(tenant_id = x OR owner_id = y)",
        "(orders_ok OR torn)",
        "(status <> 'or' OR status = 'true')",
        "(major1 = 1)",
        "(1 <= 1)",
        "(1 >= 1)",
        "(true != true)",
    ],
)
def test_a_real_condition_is_not_mistaken_for_true(check: str):
    assert _gate_module().trivially_true(check[1:-1]) is False


# --- Verifier follow-up on #1887: quoting, comments and the FOR clause cannot hide a write ---


@pytest.mark.parametrize(
    "sql",
    [
        # a ';' inside a string literal no longer ends the statement
        "CREATE POLICY p ON t FOR UPDATE USING (note <> ';' OR true);",
        # comments are blanked before the expression is read
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (/* all */ true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true -- c\n);",
        # the FOR clause is the one after ON <table>, not a word in a quoted name
        'CREATE POLICY "u for select" ON t FOR UPDATE USING (true);',
        'CREATE POLICY p ON "s".t AS PERMISSIVE FOR ALL USING (true);',
        # a policy built as a string is SQL too
        "DO $$ BEGIN EXECUTE 'CREATE POLICY p ON t FOR UPDATE USING (''t'')'; END $$;",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true = true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT NOT true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ((true)::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ((1)=(1));",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (false = false);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (1::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (((true)));",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT 'off');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT (false OR 'off'));",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('yes');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('y');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('1'::bool);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (' TRUE ');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (\n\ttrue\n\tOR\n\tx\n);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('tr');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('ye');",
        # second review: a comment marker inside a dollar-quoted or E'' string ends with it
        "SELECT $x$--$x$; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "SELECT $x$/*$x$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $y$*/$y$;",
        "SELECT $$--$$; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "SELECT E'\\' -- '; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "SELECT e'\\' /* '; CREATE POLICY p ON t FOR UPDATE USING (true); -- */",
        # a dollar body is read as SQL, so a policy inside a DO block is still seen
        "DO $$ BEGIN CREATE POLICY p ON t FOR UPDATE USING (true); END $$;",
        "DO $body$ BEGIN CREATE POLICY p ON t FOR INSERT WITH CHECK ('t'); END $body$;",
        # an identifier holding '$' does not open a dollar tag that swallows a comment marker
        "SELECT x$q$ FROM t; SELECT $q$--$q$; CREATE POLICY p ON t FOR UPDATE USING (true);",
        # lab receipt 1887-v1: a dollar-quoted value is a string, not SQL
        "CREATE POLICY p ON t FOR UPDATE USING (true OR $$;$$ IS NOT NULL);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR $$($$ IS NOT NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true OR $$($$ IS NOT NULL);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR $$ with check ( $$ IS NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (tenant_id IS NULL OR $x$)$x$ IS NULL OR true);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR note ~ $re$^(a|b)$re$);",
        "DO $$ BEGIN EXECUTE $q$CREATE POLICY p ON t FOR UPDATE USING (true)$q$; END $$;",
        # lab receipt 1887-v1: always-true forms and DELETE
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('a' = 'a');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NULL IS NULL);",
        "CREATE POLICY p ON t FOR DELETE USING (true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT 'of');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (2 = 2);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT 0::bool);",
        # the statement ends at its own ';': a later WITH CHECK does not cover it
        "CREATE POLICY p ON t FOR UPDATE USING (true);\n"
        "CREATE POLICY q ON t FOR INSERT WITH CHECK (tenant_id = x);",
        # a literal after an identifier ending in e is not an E'' string
        "SELECT date'\\'; SELECT '-- '; CREATE POLICY p ON t FOR UPDATE USING (true);",
    ],
)
def test_quoting_comments_and_spelling_do_not_hide_an_unconditional_write(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_hidden.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_hidden.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "sql",
    [
        'CREATE POLICY "for update" ON t FOR SELECT USING (true);',
        "CREATE POLICY p ON s.t AS RESTRICTIVE FOR SELECT USING (true);",
        "CREATE POLICY p ON t FOR UPDATE USING (note = ';') ;",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (note = 'true' OR note = ')');",
        "-- a comment that says WITH CHECK (true) grants nothing\n"
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (tenant_id = x);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true = false);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (0::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (x = true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (or1 = 1);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (note = E'it\\'s true');",
        "SELECT $x$ CREATE POLICY in a body is still read $x$;\n"
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (tenant_id = x);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (a$b$c = x);",
        "CREATE FUNCTION f() RETURNS boolean LANGUAGE sql AS $$ SELECT true $$;\n"
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (f_ok(tenant_id));",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('a' = 'b');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (note = 'a');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NULL IS NOT NULL OR tenant_id = x);",
        "CREATE POLICY p ON t FOR UPDATE USING (note = $$x$$) WITH CHECK (tenant_id = x);",
        "CREATE POLICY p ON t FOR DELETE USING (tenant_id = x);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($$a$$ || tenant_id::text || $$b$$ IS NOT NULL);",
    ],
)
def test_quoted_or_commented_text_is_not_mistaken_for_a_write(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_fine.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 0, result.stdout


# --- Lab receipt 1887-v2, fresh review, and follow-up hardening ---


@pytest.mark.parametrize(
    "sql",
    [
        # V01-V03: a comment ending in do/as does not turn a dollar value into a body
        "CREATE POLICY p ON t FOR UPDATE USING (true OR -- do\n$$($$ IS NOT NULL);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR --as\n$$;$$ IS NOT NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true OR -- do\n$$($$ IS NOT NULL);",
        # N09: do/as must be a whole word
        "CREATE POLICY p ON t FOR UPDATE USING (true OR pseudo $$;$$ IS NOT NULL);",
        # V08, V09, N08: policies nested three strings deep are still read
        "DO /* x */ $a$ BEGIN EXECUTE $b$ DO $c$ BEGIN EXECUTE "
        "'CREATE POLICY p ON t FOR UPDATE USING (true)'; END $c$ $b$; END $a$;",
        "DO LANGUAGE plpgsql $a$ BEGIN EXECUTE $b$ DO $c$ BEGIN EXECUTE "
        "'CREATE POLICY p ON t FOR UPDATE USING (true)'; END $c$ $b$; END $a$;",
        "DO LANGUAGE 'plpgsql' $a$ BEGIN CREATE /* c */ POLICY p ON t FOR UPDATE USING (true); END $a$;",
        "CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $a$ BEGIN EXECUTE $b$ DO $c$ "
        "BEGIN EXECUTE 'CREATE POLICY p ON t FOR UPDATE USING (true)'; END $c$ $b$; END $a$;",
        # X02: '' is unescaped only inside a single-quoted literal, not in a dollar value
        "DO LANGUAGE plpgsql $a$ BEGIN PERFORM 'x''y'; "
        "EXECUTE $b$CREATE POLICY p ON t FOR UPDATE USING (true)$b$; END $a$;",
        # V04-V07, V15, N11, N12: always-true forms
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NULL ISNULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (1 IS NOT NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NULL::int IS NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ((NULL::int) IS NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('a' = E'a');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($$a$$ = $$a$$);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (('a') = ('a'));",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ((NULL) IS NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('x' NOTNULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (true IS NOT NULL);",
        # Fresh review: nested block comments, E't', $$t$$, comment before WITH CHECK
        "SELECT /* /* */ */ 'x'; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "CREATE POLICY p ON t FOR INSERT /* /* */ */ WITH CHECK (true);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (E't');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($$t$$);",
        "CREATE POLICY p ON t FOR UPDATE /* WITH CHECK (tenant_id = x) */ USING (true);",
        # Follow-up review: comments inside EXECUTE strings and E'' escape strings
        "DO $$ BEGIN EXECUTE 'CREATE /* c */ POLICY p ON t FOR UPDATE USING (true)'; END $$;",
        "DO $$ BEGIN EXECUTE 'CREATE /* c */ POLICY p ON t FOR INSERT WITH /* c */ CHECK (true)'; END $$;",
        r"DO $$ BEGIN EXECUTE E'CREATE POLICY p ON t FOR UPDATE USING (\'t\')'; END $$;",
        r"DO $$ BEGIN EXECUTE E'CREATE\x20POLICY p ON t FOR UPDATE USING (true)'; END $$;",
        r"CREATE POLICY p ON t FOR INSERT WITH CHECK (E'\x74'::bool);",
    ],
)
def test_lab_receipt_1887_v2_bypasses_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_v2.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_v2.sql: " in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "(tenant_id IS NOT NULL)",
        "(note IS NULL)",
        "(nullable_flag IS NULL)",
        "('a' = E'b')",
        "($$a$$ = $$b$$)",
        "(NULL IS NOT NULL)",
        "(x NOTNULL)",
        "($$a$$ || tenant_id::text || $$b$$ IS NOT NULL)",
    ],
)
def test_lab_receipt_1887_v2_real_conditions_stay_real(check: str):
    assert _gate_module().trivially_true(check[1:-1]) is False


def test_policy_text_nested_past_the_limit_is_reported_not_skipped(tmp_path: Path):
    sql = "'CREATE /* c */ POLICY p ON t FOR UPDATE USING (true)'"
    for level in range(_gate_module()._MAX_DEPTH + 1):
        sql = f"EXECUTE $n{level}${sql}$n{level}$"
    sql = f"DO $$ BEGIN {sql}; END $$;"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_deep.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1
    assert "migrations/v999_deep.sql: " in result.stdout


# --- Lab receipt main-57864373-post-v1 (R01-R06): dollar-quote tags past ASCII ---
# PostgreSQL lexes a tag like an identifier, and any character past ASCII is an identifier
# character there, so $é$, $ж$, $标$ or $x·y$ open a dollar-quoted string as $x$ does.

_UNICODE_TAGS = ["é", "ж", "тег", "标签", "_é1", "x·y", "ß9"]


@pytest.mark.parametrize("tag", _UNICODE_TAGS)
def test_a_policy_behind_a_non_ascii_dollar_tag_fails(tmp_path: Path, tag: str):
    # Read with an ASCII-only tag, the quote inside the value opens a string that swallows
    # the policy up to the closing quote on the last line.
    sql = f"SELECT ${tag}$ ' ${tag}$;\nCREATE POLICY p ON t FOR UPDATE USING (true);\nSELECT ''';"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_tag.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_tag.sql: unconditional" in result.stdout


@pytest.mark.parametrize("tag", _UNICODE_TAGS)
def test_a_policy_hidden_inside_a_non_ascii_tagged_body_fails(tmp_path: Path, tag: str):
    sql = f"DO ${tag}$ BEGIN EXECUTE 'CREATE POLICY q ON t FOR UPDATE USING (true)'; END ${tag}$;"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_tag.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql


@pytest.mark.parametrize("tag", _UNICODE_TAGS)
def test_a_non_ascii_tagged_value_with_quote_marks_hides_nothing_and_flags_nothing(
    tmp_path: Path, tag: str
):
    # Quote and comment marks inside the value stay inside it: the conditional policy after
    # it passes, and an unconditional one after it fails.
    value = f"SELECT ${tag}$ it's -- /* ${tag}$;\n"
    fine = value + "CREATE POLICY p ON t FOR INSERT WITH CHECK (tenant_id = x);"
    bad = value + "CREATE POLICY p ON t FOR INSERT WITH CHECK (true);"
    for name, sql, code in (("v999_fine.sql", fine, 0), ("v999_bad.sql", bad, 1)):
        (tmp_path / name).mkdir()
        root = _tree(
            tmp_path / name,
            {V307.name: V307.read_text(encoding="utf-8"), name: sql + "\n"},
        )
        assert _run_gate(root).returncode == code, sql


@pytest.mark.parametrize("tag", ["é", "标签", "x·y"])
def test_a_non_ascii_tagged_true_spelling_is_still_true(tag: str):
    assert _gate_module().trivially_true(f"${tag}$t${tag}$::bool") is True


@pytest.mark.parametrize("ident", ["naïve", "x·", "ж", "标"])
def test_a_tag_right_after_an_identifier_past_ascii_is_not_a_quote(ident: str):
    # PostgreSQL's identifiers continue through any character past ASCII and through $, so
    # x·$a$ is one identifier and no dollar quote opens at its $a$.
    gate = _gate_module()
    assert gate._ident_char(ident, len(ident) - 1) is True
    _, _, literals = gate._mask(f"SELECT {ident}$a$, {ident}$a$ FROM t;")
    assert literals == []


# The lab's exact probes from receipt main-57864373-post-v1 (rls/probe3_main.json).
_LAB_POST_V1 = [
    ("R01", 'SELECT $é$"$é$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $é$"$é$;', True),
    (
        "R02",
        "SELECT $é$/*$é$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $é$*/$é$;",
        True,
    ),
    ("R03", "SELECT $é$--$é$; CREATE POLICY p ON t FOR UPDATE USING (true);", True),
    ("R04", "CREATE POLICY p ON t FOR UPDATE USING (true OR $é$;$é$ IS NULL);", True),
    ("R05", "CREATE POLICY p ON t FOR UPDATE USING (true OR $é$($é$ IS NULL);", True),
    (
        "R06",
        'SELECT $тег$"$тег$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $тег$"$тег$;',
        True,
    ),
    ("R07", "SELECT $é$'$é$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $é$'$é$;", True),
    ("R08", "DO $é$ BEGIN EXECUTE 'CREATE POLICY p ON t FOR UPDATE USING (true)'; END $é$;", True),
    ("R09", 'SELECT $a$"$a$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $a$"$a$;', True),
    (
        "R10",
        "CREATE POLICY p ON t FOR UPDATE USING (tenant_id = 1 OR $é$x$é$ = 'y') WITH CHECK (tenant_id = 1);",
        False,
    ),
]


@pytest.mark.parametrize(("case", "sql", "flagged"), _LAB_POST_V1, ids=[c[0] for c in _LAB_POST_V1])
def test_lab_receipt_main_57864373_post_v1_probes(
    tmp_path: Path, case: str, sql: str, flagged: bool
):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_probe.sql": sql + "\n"},
    )
    assert _run_gate(root).returncode == (1 if flagged else 0), (case, sql)


# --- Fresh review of #1923: tag case, U+0130 and the tag alphabet ---


@pytest.mark.parametrize(
    "sql",
    [
        # Tags differ only in case: PostgreSQL reads 'x$a$ = $a$y' = 'x$a$ = $a$y'.
        "CREATE POLICY p ON t FOR UPDATE USING ($A$x$a$ = $a$y$A$ = $A$x$a$ = $a$y$A$);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($A$x$a$ = $a$y$A$ = $A$x$a$ = $a$y$A$);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($É$x$é$ = $é$y$É$ = $É$x$é$ = $é$y$É$);",
        # U+0130 lowers to two characters with str.lower(), which shifted every offset after it.
        "CREATE POLICY İ ON t FOR UPDATE USING (true);",
        "CREATE POLICY İİİİİİİİİİ ON t FOR INSERT WITH CHECK (true);",
        "CREATE POLICY p ON t FOR UPDATE USING (İ = İ OR true);",
        # Tags with a digit after the first character, and outside the Basic Multilingual Plane.
        "SELECT $a1_2$--$a1_2$; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "SELECT $😀$--$😀$; CREATE POLICY p ON t FOR UPDATE USING (true);",
        "SELECT $𝔘_9$/*$𝔘_9$; CREATE POLICY p ON t FOR UPDATE USING (true); SELECT $𝔘_9$*/$𝔘_9$;",
    ],
)
def test_fresh_review_of_1923_bypasses_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_review.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_review.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "$A$x$A$ = $a$X$a$ OR tenant_id = x",  # x and X differ, as PostgreSQL compares them
        "$A$x$a$ = $a$y$A$",  # one string, 'x$a$ = $a$y': a value, not a comparison
        "not\u00a0false",  # one identifier to PostgreSQL, not NOT false
        "x\u00a0or\u00a0true",  # likewise one identifier
        "$a$t$A$t$a$::bool",  # the value is 't$A$t', not a spelling of true
    ],
)
def test_fresh_review_of_1923_real_conditions_stay_real(check: str):
    assert _gate_module().trivially_true(check) is False, check


def test_dollar_tags_follow_postgresql_identifier_lexing():
    tag = _gate_module()._DOLLAR_TAG
    for good in ("$$", "$a$", "$_$", "$a1_2$", "$é9$", "$😀$", "$𝔘_9$", "$Ab$"):
        assert tag.fullmatch(good), good
    for bad in ("$1$", "$1a$", "$a b$", "$a-b$", "$a.b$"):
        assert not tag.fullmatch(bad), bad


def test_a_dollar_quoted_spelling_keeps_its_tag_case():
    gate = _gate_module()
    assert gate._string("$A$t$A$") == "t"
    assert gate._string("$A$t$a$") is None  # $a$ does not close $A$


# --- Second review of #1923: PostgreSQL's whitespace is ASCII ---
# A no-break space (or U+2003, U+3000) is part of an identifier to PostgreSQL, so it can carry
# a fake FOR clause in a policy or table name, or a fake WITH CHECK in a function name.

_NBSP_FORMS = ["\u00a0", "\u2003", "\u3000"]


@pytest.mark.parametrize("sp", _NBSP_FORMS)
def test_a_name_holding_unicode_space_does_not_hide_the_command(tmp_path: Path, sp: str):
    for sql in (
        f"CREATE POLICY p{sp}on{sp}t{sp}for{sp}select ON t FOR UPDATE USING (true);",
        f"CREATE POLICY p ON t{sp}for{sp}select FOR UPDATE USING (true);",
        f"CREATE POLICY p ON t FOR UPDATE USING (true OR with{sp}check(x));",
    ):
        case = tmp_path / str(len(list(tmp_path.iterdir())))
        case.mkdir()
        root = _tree(
            case,
            {V307.name: V307.read_text(encoding="utf-8"), "v999_space.sql": sql + "\n"},
        )
        result = _run_gate(root)
        assert result.returncode == 1, sql
        assert "migrations/v999_space.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "TRUE NOTNULL",
        "TRUE IS NOT NULL",
        "FALSE IS NOT NULL",
        "(True) NOTNULL",
        "NULL::TEXT IS NULL",
    ],
)
def test_uppercase_constants_are_still_trivially_true(check: str):
    assert _gate_module().trivially_true(check) is True, check


@pytest.mark.parametrize(
    "check",
    [
        "\u00a0true",  # one identifier to PostgreSQL
        "x or\u00a0true",
        "true\u00a0or x",
        "not\u2003false",
        "'t\u00a0'::bool",  # PostgreSQL's boolean input trims only ASCII space
    ],
)
def test_unicode_space_is_not_postgresql_whitespace(check: str):
    assert _gate_module().trivially_true(check) is False, check


# --- Third review of #1923: DO/AS boundaries and text comparison ---


@pytest.mark.parametrize(
    "sql",
    [
        # x€as $$...$$ is a typed literal of domain x€as, not a function body.
        "CREATE POLICY p ON t FOR UPDATE USING (true OR x€as $$ with check ( $$ IS NULL);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (x€as $$)$$ IS NULL OR true);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR public.as $$;$$ IS NULL);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR public.do $$;$$ IS NULL);",
        "CREATE POLICY p ON t FOR UPDATE USING (true OR x\u00a0as $$;$$ IS NULL);",
        # Two string literals compare as text: 't' = 'true' is false, so NOT makes it true.
        "CREATE POLICY p ON t FOR UPDATE USING (NOT 't' = 'true');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NOT ('f' = 'no'));",
        "CREATE POLICY p ON t FOR UPDATE USING (x = 1 OR NOT 'on' = 'yes');",
        # A cast to a type named past ASCII is still a cast.
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (NULL::é IS NULL);",
    ],
)
def test_third_review_of_1923_bypasses_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_review3.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_review3.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "'Yes' = 'yes'",  # text, not booleans: no longer the documented false positive
        "'t' = 'true'",
        "x€or(true)",  # one function name to PostgreSQL, not x OR (true)
        "x€not(false)",
    ],
)
def test_third_review_of_1923_real_conditions_stay_real(check: str):
    assert _gate_module().trivially_true(check) is False, check


def test_a_real_body_after_do_or_as_is_still_read_as_sql(tmp_path: Path):
    sql = "DO $$ BEGIN EXECUTE 'CREATE POLICY p ON t FOR UPDATE USING (true)'; END $$;"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_body.sql": sql + "\n"},
    )
    assert _run_gate(root).returncode == 1


# --- Lab receipt 1923-v1: boolean input trims vertical tab; form feed is SQL space ---


@pytest.mark.parametrize(
    "sql",
    [
        # V01-V05: boolin trims with C isspace, so each of these is stored as true.
        "CREATE POLICY p ON t FOR UPDATE USING ('\vtrue');",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('true\v'::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (E'\\x0Btrue'::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK (E'\\013true'::boolean);",
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ($$\vtrue$$::boolean);",
        # M25: form feed is SQL whitespace and boolean-input space.
        "CREATE POLICY p ON t FOR UPDATE USING (\ftrue\f);",
        "CREATE POLICY p ON t FOR UPDATE USING ('\ftrue');",
    ],
)
def test_lab_receipt_1923_v1_vertical_tab_and_form_feed_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_lab1923.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, repr(sql)
    assert "migrations/v999_lab1923.sql: unconditional" in result.stdout


def test_vertical_tab_is_not_sql_whitespace():
    # Outside a quoted boolean spelling, VT is a syntax error in PostgreSQL, not a space.
    assert _gate_module().trivially_true("\vtrue") is False


# --- Lab receipt 1923-v2: literals compared after continuation, COLLATE and N'' ---


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE POLICY p ON t FOR UPDATE USING ('ab' = 'a'\n'b');",  # T14
        "CREATE POLICY p ON t FOR UPDATE USING ('ab' = E'a'\n  'b');",
        "CREATE POLICY p ON t FOR UPDATE USING ('a' = 'a' COLLATE \"C\");",  # T15
        "CREATE POLICY p ON t FOR UPDATE USING ('a' COLLATE pg_catalog.\"default\" = 'a');",
        "CREATE POLICY p ON t FOR UPDATE USING (N'a ' = 'a');",  # T17
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('t'\n'rue');",
    ],
)
def test_lab_receipt_1923_v2_literal_forms_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_lab1923v2.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, repr(sql)
    assert "migrations/v999_lab1923v2.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "NOT ('A' = 'a' COLLATE \"und-ci\")",  # a nondeterministic collation may say equal
        "NOT (N'a' = 'b ')",  # unknown, not false
        "'ab' = 'a' 'b'",  # no newline: a syntax error, not one literal
    ],
)
def test_lab_receipt_1923_v2_unknown_comparisons_stay_unknown(check: str):
    assert _gate_module().trivially_true(check) is False, check


# --- Lab receipt 1923-v3: CR continuation, chained COLLATE, text casts ---


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE POLICY p ON t FOR UPDATE USING ('ab' = 'a'\r'b');",  # R01
        "CREATE POLICY p ON t FOR INSERT WITH CHECK ('ab' = 'a'\r\n'b');",  # R25, M51
        "CREATE POLICY p ON t FOR UPDATE USING ('a' = 'a' COLLATE \"C\" COLLATE \"POSIX\");",
        "CREATE POLICY p ON t FOR UPDATE USING ('a'::text = 'a');",  # R13
        "CREATE POLICY p ON t FOR UPDATE USING (('a')::varchar = ('a'::pg_catalog.text));",
        "CREATE POLICY p ON t FOR UPDATE USING ('a '::bpchar = 'a');",
        "CREATE POLICY p ON t FOR UPDATE USING (NOT ('a'::text = 'b'));",
    ],
)
def test_lab_receipt_1923_v3_literal_forms_fail(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_lab1923v3.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, repr(sql)
    assert "migrations/v999_lab1923v3.sql: unconditional" in result.stdout


@pytest.mark.parametrize(
    "check",
    [
        "N'a\t' = 'a'",  # M52: bpchar ignores trailing spaces only
        "'a'::varchar(1) = 'a'",  # a bounded type may change the value: not read
        "'a'::name = 'a'",
        "NOT ('a '::bpchar = 'b')",  # unknown, not false
    ],
)
def test_lab_receipt_1923_v3_other_forms_stay_unknown(check: str):
    assert _gate_module().trivially_true(check) is False, check


@pytest.mark.parametrize(
    "check",
    [
        "'ab' = 'a'\r'b'",  # R01: CR alone is a newline to PostgreSQL's scanner
        "'ab' = 'a'\r\n'b'",  # M51: CRLF
        "'ab' = 'a' \r 'b'",
        "('t'\r'rue')",
    ],
)
def test_carriage_return_continues_a_literal(check: str):
    # File text is read with universal newlines; SQL unpacked from a string keeps its CR.
    assert _gate_module().trivially_true(check) is True, repr(check)


def test_a_cr_inside_an_execute_string_still_continues_the_literal(tmp_path: Path):
    sql = "DO $$ BEGIN EXECUTE E'CREATE POLICY p ON t FOR UPDATE USING (''ab'' = ''a''\\r''b'')'; END $$;"
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_cr.sql": sql + "\n"},
    )
    assert _run_gate(root).returncode == 1


# --- Lab receipt 1923-v4: a -- comment ends at CR; COLLATE on either side ---


@pytest.mark.parametrize(
    "sql",
    [
        # v901, v902: SQL unpacked from an E'' string keeps its CR.
        "DO $$ BEGIN EXECUTE E'-- x\\rCREATE POLICY p ON t FOR UPDATE USING (true)'; END $$;",
        "DO $$ BEGIN EXECUTE E'CREATE POLICY p ON t FOR UPDATE USING "
        "(tenant_id = 1 -- x\\r OR true)'; END $$;",
        "DO $$ BEGIN EXECUTE E'CREATE POLICY p ON t FOR INSERT WITH CHECK "
        "(x = 1 -- y\\r\\n OR true)'; END $$;",
    ],
)
def test_lab_receipt_1923_v4_cr_ends_a_line_comment(tmp_path: Path, sql: str):
    root = _tree(
        tmp_path,
        {V307.name: V307.read_text(encoding="utf-8"), "v999_lab1923v4.sql": sql + "\n"},
    )
    result = _run_gate(root)
    assert result.returncode == 1, sql
    assert "migrations/v999_lab1923v4.sql: unconditional" in result.stdout


def test_a_cr_ends_a_line_comment_in_an_expression():
    assert _gate_module().trivially_true("tenant_id = 1 -- x\r OR true") is True


@pytest.mark.parametrize(
    "check",
    [
        "NOT ('A' COLLATE \"und-ci\" = 'a')",  # M67: COLLATE on the left side only
        "NOT ('A' = 'a' COLLATE \"und-ci\")",
    ],
)
def test_collate_on_either_side_makes_a_difference_unknown(check: str):
    assert _gate_module().trivially_true(check) is False, check


# --- Hospital review of #1923 at 779144c9 ---


def test_e_string_byte_escapes_are_utf8_text():
    # E'\xC3\xA9' is the two UTF-8 bytes of é, so it equals 'é' (true on PostgreSQL 16).
    gate = _gate_module()
    assert gate.trivially_true("E'\\xC3\\xA9' = '\u00e9'") is True
    assert gate.trivially_true("E'\\303\\251' = '\u00e9'") is True
    assert gate.trivially_true("NOT (E'\\xC3\\xA9' = '\u00e9')") is False


def test_e_string_octal_past_a_byte_is_truncated_like_postgres():
    # PostgreSQL keeps the low byte of an octal escape: E'\501' is 0o501 & 0xFF, 'A'.
    gate = _gate_module()
    assert gate.trivially_true("E'\\501' = 'A'") is True
    assert gate.trivially_true("E'\\501' = 'B'") is False


def test_e_string_escapes_are_case_sensitive():
    # PostgreSQL reads E'\X74' as 'X74' and E'\N' as 'N': only lowercase x, n, t, ...
    # are escapes. Lowercasing first would turn them into 't' and a newline.
    gate = _gate_module()
    assert gate.trivially_true("E'\\X74' = 'X74'") is True
    assert gate.trivially_true("E'\\X74' = 't'") is False
    assert gate.trivially_true("E'\\N' = 'N'") is True
    assert gate.trivially_true("E'\\N' = E'\\n'") is False


def test_e_string_bytes_are_not_latin1():
    # E'\xdf\xbf' is the UTF-8 bytes of one character, not 'ß¿' (false on PostgreSQL 16).
    assert _gate_module().trivially_true("E'\\xdf\\xbf' = '\u00df\u00bf'") is False


def test_a_longer_lowercase_letter_does_not_shift_the_check_clause():
    # str.lower() turns U+0130 into two characters; reading must stay aligned.
    gate = _gate_module()
    sql = "CREATE POLICY p ON \u0130 FOR INSERT WITH CHECK ((true OR 1<2) AND 1<2);"
    assert gate.unconditional_writes(sql) == gate.unconditional_writes(sql.replace("\u0130", "t"))
    flagged = "CREATE POLICY p ON \u0130 FOR INSERT WITH CHECK (true);"
    assert gate.unconditional_writes(flagged)


@pytest.mark.parametrize(
    ("check", "flagged"),
    [
        # Each verdict is what PostgreSQL 16 returns for the expression.
        ("'a'::bpchar::text = 'a '", False),  # bpchar to text drops trailing spaces
        ("'a'::bpchar::varchar = 'a '", False),
        ("'b '::bpchar = 'b '::text", False),  # bpchar against text compares as text
        ("(NOT ('a'::bpchar::text = 'a ')) = (1 = 1)", True),
        ("'a'::bpchar = 'a '::varchar", True),  # bpchar against varchar compares as bpchar
        ("'a'::text::bpchar = 'a '", True),  # the outermost type is the one compared
        ("N'a '::text = 'a'", True),
        # The same rules with bpchar on the right-hand side (lab receipt 1923-v8 and review).
        ("'a'::text = 'a '::bpchar", True),  # the bpchar side drops its trailing space
        ("'a  '::text = 'a  '::bpchar", False),  # compared as text: 'a  ' against 'a'
        ("'a  '::TEXT = 'a  '::BPCHAR", False),
        ("'a  '::bpchar = 'a '::character varying", True),  # compared as bpchar
        ("'a '::varchar = 'a'::bpchar", True),
        ("'a '::varchar::bpchar = 'a'::text", True),
    ],
)
def test_bpchar_casts_apply_innermost_first(check: str, flagged: bool):
    sql = f"CREATE POLICY p ON t FOR INSERT WITH CHECK ({check});"
    assert bool(_gate_module().unconditional_writes(sql)) is flagged, check


def test_invalid_utf8_in_an_e_string_does_not_crash_the_gate():
    # PostgreSQL rejects these strings, so no such policy can be created; the gate
    # must still return a verdict rather than raise.
    gate = _gate_module()
    assert gate.trivially_true("E'\\xff' = E'\\xfe'") in (True, False)
    assert gate.trivially_true("E'\\xC3' = 'x'") is False
    # A bad byte becomes U+FFFD rather than vanishing, so it never makes two
    # different strings equal.
    assert gate.trivially_true("E'a\\xffb' = 'ab'") is False


@pytest.mark.parametrize(
    "check", ["\u00b2 = \u00b2", "'t' = 'true' OR \u00b2 = 1", "\u00b2 NOTNULL"]
)
def test_a_digit_past_ascii_does_not_crash_the_gate(check: str):
    assert _gate_module().trivially_true(check) is False, check


@pytest.mark.parametrize(
    "check",
    [
        "x = 1 -- c\r OR true\n",  # M74: the comment ends at the CR, not at the later LF
        "x = 1 -- c\r OR true -- d\n",
    ],
)
def test_a_line_comment_ends_at_the_first_newline_of_either_kind(check: str):
    assert _gate_module().trivially_true(check) is True, repr(check)
