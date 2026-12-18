# Dedicated sahool-platform principals (sahool_platform / sahool_platform_jobs):
# NOLOGIN unless their own passwords are supplied via environment (read via \getenv, never argv).
PLATFORM_DB_PASSWORD="${PLATFORM_DB_PASSWORD:-}"
PLATFORM_JOBS_DB_PASSWORD="${PLATFORM_JOBS_DB_PASSWORD:-}"
export PLATFORM_DB_PASSWORD PLATFORM_JOBS_DB_PASSWORD
# Reject invalid role aliases and secrets before either entry point writes.
if [[ "$APP_ROLE" == "$JOBS_ROLE" || "$APP_ROLE" == "${PGUSER:-}" || "$JOBS_ROLE" == "${PGUSER:-}" ]]; then
  echo "✗ PostgreSQL owner, shared application, and shared jobs roles must be distinct" >&2
  return 2
fi
for platform_role_name in "$APP_ROLE" "$JOBS_ROLE" "${PGUSER:-}" "${ODOO_DB_ROLE:-odoo_app}"; do
  case "$platform_role_name" in
    sahool_platform|sahool_platform_jobs|sahool_r27_call_platform)
      echo "✗ owner and shared roles cannot use a dedicated Platform role name" >&2
      return 2
      ;;
  esac
done

for platform_password_var in PLATFORM_DB_PASSWORD PLATFORM_JOBS_DB_PASSWORD; do
  if [[ -n "${!platform_password_var}" && "${!platform_password_var}" != *[![:space:]]* ]]; then
    echo "✗ $platform_password_var must contain a nonblank secret" >&2
    return 2
  fi
  case "${!platform_password_var}" in
    sahool_platform_pass_change_me|sahool_platform_jobs_pass_change_me)
      echo "✗ $platform_password_var must contain a separately provisioned secret" >&2
      return 2
      ;;
  esac
done

if [[ -n "$PLATFORM_DB_PASSWORD" && "$PLATFORM_DB_PASSWORD" == "$PLATFORM_JOBS_DB_PASSWORD" ]]; then
  echo "✗ Platform application and jobs accounts require distinct secrets" >&2
  return 2
fi

if [ -n "$PLATFORM_DB_PASSWORD" ]; then
  PLATFORM_ROLE_ENABLED=true
else
  PLATFORM_ROLE_ENABLED=false
fi
if [ -n "$PLATFORM_JOBS_DB_PASSWORD" ]; then
  PLATFORM_JOBS_ROLE_ENABLED=true
else
  PLATFORM_JOBS_ROLE_ENABLED=false
fi
