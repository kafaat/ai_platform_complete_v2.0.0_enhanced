from pathlib import Path


def uncommented_lines(path: str) -> list[str]:
    return [
        line
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


def test_v9_platform_database_url_not_blank_default():
    text = "\n".join(uncommented_lines("docker-compose.v9.yml"))
    assert "DATABASE_URL: ${DATABASE_URL:-}" not in text
    assert "sahool_app:${APP_DB_PASSWORD" in text
    assert "JOBS_DATABASE_URL: ${JOBS_DATABASE_URL:-}" not in text
    assert "sahool_jobs:${JOBS_DB_PASSWORD" in text


def test_platform_database_url_has_local_default():
    """كان يُقاس على docker-compose.fixed.yml — نُقل إلى docs/history/compose/ بقرار مالك
    (COMPOSE-ALTERNATES-UNGUARDED-AND-NAME-INCOMPATIBLE-01، 2026-10-17). الخاصّيّةُ نفسُها
    على خدمة المنصّة في v9: افتراضٌ محلّيّ بدورٍ مقيّد، لا `${DATABASE_URL}` عارٍ."""
    import yaml

    compose = yaml.safe_load(Path("docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = compose["services"]["sahool-platform"]["environment"]
    url = str(env["DATABASE_URL"])
    jobs_url = str(env["JOBS_DATABASE_URL"])
    assert url != "${DATABASE_URL}", "DATABASE_URL عارٍ بلا افتراضٍ محلّيّ في خدمة المنصّة"
    assert url.startswith(
        "${PLATFORM_DATABASE_URL:-postgresql://sahool_platform:${PLATFORM_DB_PASSWORD"
    ), url
    assert jobs_url.startswith(
        "${PLATFORM_JOBS_DATABASE_URL:-postgresql://sahool_platform_jobs:${PLATFORM_JOBS_DB_PASSWORD"
    ), jobs_url
    migrate_env = compose["services"]["sahool-migrate"]["environment"]
    assert (
        migrate_env["PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES"]
        == "${PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES:-0}"
    )
    assert (
        migrate_env["PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK"]
        == "${PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK:-0}"
    )
    helper = Path("migrations/helpers/provision_platform_roles.psql").read_text(encoding="utf-8")
    assert "\nBEGIN;\n" in helper and "\nCOMMIT;\n" in helper
