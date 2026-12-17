# Dedicated sahool-platform principals (sahool_platform / sahool_platform_jobs):
# NOLOGIN unless their own passwords are supplied via environment (read via \getenv, never argv).
PLATFORM_DB_PASSWORD="${PLATFORM_DB_PASSWORD:-}"
PLATFORM_JOBS_DB_PASSWORD="${PLATFORM_JOBS_DB_PASSWORD:-}"
export PLATFORM_DB_PASSWORD PLATFORM_JOBS_DB_PASSWORD
# Reject published template values before either entry point writes to PostgreSQL.
for platform_password_var in PLATFORM_DB_PASSWORD PLATFORM_JOBS_DB_PASSWORD; do
  case "${!platform_password_var}" in
    sahool_platform_pass_change_me|sahool_platform_jobs_pass_change_me)
      echo "✗ $platform_password_var must contain a separately provisioned secret" >&2
      return 2
      ;;
  esac
done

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
