"""Local ASGI only. No credentials, writes, network or actual dispatch."""

import asyncio
import json
import os
import sys
from pathlib import Path


def simulate():
    # Import each service under its deployed module name only in this child process.
    sys.path[:0] = [str(Path.cwd() / "services/supervisor-agent"), str(Path.cwd() / "tests_v9")]
    from tests_v9.conftest import TEST_JWT_SECRET, make_token

    os.environ["JWT_SECRET"] = TEST_JWT_SECRET
    os.environ["SAHOOL_JWT_SECRET"] = TEST_JWT_SECRET
    import httpx
    import main

    from tests_v9.test_end_to_end import TestEndToEndWorkflow
    from tests_v9.test_supervisor_agent import TestSupervisorAgent

    tenant = "132a8fa5-a9ea-4165-b6a2-000000000017"

    class Season:
        async def execute(self, **kw):
            assert kw["context"]["crop"] == "wheat"
            return {
                "type": "crop_simulation",
                "crop": "wheat",
                "yield_kg_ha": 3000.0,
                "total_water_mm": 350.0,
            }

    class Quote:
        async def execute(self, **kw):
            assert kw["tenant_id"] == tenant
            return {"price_yer_kg": 250.0}

    class Image:
        async def execute(self, **kw):
            return {"type": "ok", "ndvi_mean": 0.5}

    async def plan(context, price):
        assert price == 250
        return {
            "status": "costed",
            "source": "synthetic",
            "best": {"price_per_kg": price, "total_cost": 90000.0},
        }

    async def review(*args, **kwargs):
        return {"source": "synthetic", "allowed": True, "requires_human_approval": False}

    async def facts(query, user, tenant_id, domain):
        assert tenant_id == tenant and query.field_id == "synthetic-only"
        return {
            "crop": "wheat",
            "season_id": "simulated",
            "_facts_provenance": {"trusted_path": False},
        }

    async def run():
        out = []
        main.skill_libraries.update(crop_model=Season(), market=Quote(), remote_sensing=Image())
        main._bound_context = facts
        main._plan_economics = plan
        main._validate_via_guardrails = review
        test = TestSupervisorAgent()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app)) as client:
            for case in [
                test.test_optimize_farm,
                test.test_optimize_max_yield,
                test.test_optimize_min_water,
                TestEndToEndWorkflow().test_optimization_workflow,
            ]:
                await case(
                    client,
                    make_token(tenant_id=tenant, scope="market:read satellite:read"),
                    {"field_id": "synthetic-only", "tenant_id": tenant},
                )
                out.append(case.__name__)
        print(json.dumps({"only_simulated_costs_season_price_and_review": True, "passed": out}))

    asyncio.run(run())


if __name__ == "__main__":
    simulate()
