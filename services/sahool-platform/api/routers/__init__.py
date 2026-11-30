"""``api.routers`` — one ``APIRouter`` per module, registered by ``api.router_registry``.

Importing any router module first (a worker, a script or a test doing
``from api.routers import x`` before ``api.main``) used to run ``api.main`` *from inside* that
router's half-executed import: ``register_routers`` then met the partially initialised module,
found no ``router`` attribute yet and skipped it silently — 139 routers' routes were missing from
the app — and three modules (decision_record, field_completeness, service_proxy) failed outright
on a router-to-router import of a name not yet defined. Loading ``api.main`` here, before any
router module body runs, makes every import order register the same, complete route table.
When ``api.main`` is the first import this is a no-op (it is already in ``sys.modules``).
"""

import api.main  # noqa: F401  (must precede every router module; see the docstring)
