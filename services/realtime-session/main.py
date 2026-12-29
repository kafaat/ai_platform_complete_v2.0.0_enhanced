"""Container entrypoint for the standalone realtime session service."""

from realtime_session.session_runtime import app as app

import shared  # noqa: F401  masks the secrets in all that follows
