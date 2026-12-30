"""حارس M4 — مُدقِّق الـmigrations يفحص ``ON CONFLICT`` **عبر الملفّات** (لا إيجابيّة كاذبة).

v18 يستخدم ``ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL`` في دالّة، والفهرس الجزئيّ
المطابق ``ux_events_dedup ON events(dedup_key) WHERE dedup_key IS NOT NULL`` مُعرَّف في v11.
الفحص القديم (نفس-الملفّ) كان يُصدِر تحذيراً كاذباً؛ الآن يفحص عبر كلّ الـmigrations.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
MIG = ROOT / "migrations"


def _load_validator():
    spec = importlib.util.spec_from_file_location("sahool_migval", MIG / "validate_migrations.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _corpus(v) -> str:
    manifest = [
        re.sub(r"#.*", "", line).strip()
        for line in (MIG / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
    ]
    return "\n".join(
        v.strip_comments((MIG / f).read_text(encoding="utf-8"))
        for f in manifest
        if f and (MIG / f).exists()
    )


def test_v11_defines_partial_unique_index_for_dedup_key():
    sql = (MIG / "v11_events_bus.sql").read_text(encoding="utf-8")
    assert "CREATE UNIQUE INDEX" in sql and "ux_events_dedup" in sql
    assert "ON events(dedup_key)" in sql and "WHERE dedup_key IS NOT NULL" in sql


def test_v18_on_conflict_not_flagged_with_cross_file_scope():
    v = _load_validator()
    issues = v.check_file(str(MIG / "v18_entity_ids_text.sql"), all_code=_corpus(v))
    on_conflict_issues = [i for i in issues if "ON CONFLICT" in i]
    assert on_conflict_issues == [], (
        f"v18 ON CONFLICT flagged despite v11 index: {on_conflict_issues}"
    )


def test_same_file_scope_still_flags_when_index_missing():
    # توافق رجعيّ: بلا corpus (نفس الملفّ) وقيد مفقود ⇒ يبقى التحذير قائماً.
    v = _load_validator()
    tmp = MIG / "_nonexistent_probe.sql"  # لا نكتب ملفّاً؛ نستدعي check_file على v18 بلا corpus.
    issues = v.check_file(str(MIG / "v18_entity_ids_text.sql"))  # all_code=None ⇒ نفس الملفّ
    assert any("ON CONFLICT" in i for i in issues), (
        "same-file scope must still warn (backward compat)"
    )
    assert not tmp.exists()


def test_tagged_install_and_lifecycle_migrations_have_no_syntax_false_positives():
    v = _load_validator()
    corpus = _corpus(v)
    for name in (
        "v293_aquifer_budget_authority.sql",
        "v294_denial_read_index_and_season_ledger_guard.sql",
        "v310_staging_ownership_sync.sql",
        "v345_erp_owner_commands.sql",
        "v347_field_lifecycle_season_identity.sql",
    ):
        assert v.check_file(str(MIG / name), all_code=corpus) == [], name
    # Avoid a vacuous pass if all dollar-quoted SQL has been stripped.
    for name, count in (
        ("v310_staging_ownership_sync.sql", 4),
        ("v345_erp_owner_commands.sql", 4),
    ):
        assert sum("ON CONFLICT" in issue for issue in v.check_file(str(MIG / name))) == count


def _check(tmp_path, sql):
    path = tmp_path / "migration.sql"
    path.write_text(sql, encoding="utf-8")
    return _load_validator().check_file(str(path))


def test_comments_and_literals_do_not_create_sql(tmp_path):
    sql = r"""
        SELECT '[)', 'it''s -- (' AS note, E'escaped\' /*', "col)--", $text$'($text$;
        /* /* nested */ $unclosed$ '-- */
        DO $outer$
        BEGIN
            -- $tag$ ( '
            RAISE NOTICE 'ON CONFLICT (fake) CREATE INDEX ix ON t (NOW());';
            PERFORM position('emit_event_with_threads(' in 'fn');
        END;
        $outer$;
    """
    assert _check(tmp_path, sql) == []


@pytest.mark.parametrize(
    ("sql", "warning"),
    [
        ("SELECT 'unclosed", "اقتباس فرديّة"),
        ("SELECT /* unterminated", "تعليق"),
        ("DO $Tag$ BEGIN END $tag$;", "$Tag$"),
        ("DO /* SQL */ $$ BEGIN PERFORM (1; END; $$;", "أقواس"),
        ("DO $do$ BEGIN RAISE NOTICE 'oops; END; $do$;", "اقتباس فرديّة"),
        ("DO $$ BEGIN EXECUTE 'CREATE INDEX idx ON t (now());'; END; $$;", "non-IMMUTABLE"),
        (
            "DO $outer$ BEGIN EXECUTE $ddl$CREATE FUNCTION f() RETURNS VOID AS $body$ "
            "BEGIN INSERT INTO t VALUES (1) ON CONFLICT (k) DO NOTHING; END; "
            "$body$ LANGUAGE plpgsql;$ddl$; END;$outer$;",
            "ON CONFLICT (k)",
        ),
    ],
)
def test_real_errors_are_preserved(tmp_path, sql, warning):
    assert any(warning in issue for issue in _check(tmp_path, sql))


@pytest.mark.parametrize("key", ["TEXT UNIQUE NOT NULL", "NUMERIC(10,2) PRIMARY KEY"])
def test_inline_keys_match_only_the_declared_table_and_column(tmp_path, key):
    sql = f"""
        CREATE TABLE public.apps (app_key {key}, other TEXT);
        CREATE TABLE installs (app_key TEXT, tenant TEXT, UNIQUE (tenant, app_key));
        INSERT INTO apps VALUES (1) ON CONFLICT (app_key) DO NOTHING;
        INSERT INTO installs VALUES (1) ON CONFLICT (app_key, tenant) DO NOTHING;
        INSERT INTO apps VALUES (1) ON CONFLICT (other) DO NOTHING;
        INSERT INTO installs VALUES (1) ON CONFLICT (app_key) DO NOTHING;
        -- CREATE UNIQUE INDEX fake ON apps(other);
        SELECT 'CREATE UNIQUE INDEX fake ON installs (app_key);';
    """
    issues = _check(tmp_path, sql)
    assert len(issues) == 2
    assert "ON CONFLICT (other)" in issues[0]
    assert "ON CONFLICT (app_key)" in issues[1]
