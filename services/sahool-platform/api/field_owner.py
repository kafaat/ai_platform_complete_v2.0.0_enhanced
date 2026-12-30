"""In-process commands shipped from field-management-service.

Use the caller's transaction and RLS role throughout. Splitting field mutation,
revision, event and idempotency receipt across network calls would lose atomicity.
"""

from importlib import import_module

_owner = import_module("services.field-management-service.field_commands")
fields = _owner.fields
boundaries = _owner.boundaries
editing = _owner.editing
lifecycle = _owner.lifecycle
measurements = _owner.measurements
projection = _owner.projection
