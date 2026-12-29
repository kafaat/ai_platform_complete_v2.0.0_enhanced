"""Field Workspace completion contract (UI-34).

ثابت توثيقي/اختباري يحدد القراءات التي أصبحت مملوكة للـ backend بعد إغلاق
UI-31..UI-35. لا يُستخدم لتوليد بيانات تشغيلية.
"""

from .field_workspace_route_contract import (
    FIELD_WORKSPACE_FIELDS_ROUTER_BUDGET,
    FIELD_WORKSPACE_ROUTE_OWNERSHIP,
)

FIELD_WORKSPACE_COMPLETION_CONTRACT = {
    "context": ["field_id", "season_id"],
    "backend_owned_reads": [
        route
        for route in FIELD_WORKSPACE_ROUTE_OWNERSHIP
        if route.startswith("GET ") and "{field_id}" in route
    ],
    "fields_router_allowed_workspace_routes": list(
        FIELD_WORKSPACE_FIELDS_ROUTER_BUDGET["allowed_workspace_routes"]
    ),
    "no_frontend_fabrication": [
        "timeline-events",
        "recommendations",
        "reports",
        "irrigation-plans",
        "imagery-dates",
    ],
}
