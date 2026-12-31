"""Run both ASGI services using a temporary PostgreSQL cluster and synthetic market rows."""

import asyncio
import json
import logging
import os
import secrets
import sys
import time
import uuid
from pathlib import Path

import asyncpg
import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def simulate():
    # Import each service under its deployed module name only in this child process.
    sys.path[:0] = [str(Path.cwd() / "services" / x) for x in ("supervisor-agent", "mcp_servers")]
    import shared

    shared.__path__ = [str(Path.cwd() / "shared"), str(Path.cwd() / "services/mcp_servers/shared")]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    os.environ["JWT_PUBLIC_KEY"] = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    port = int(os.environ["LOCAL_SIM_PORT"])
    reader_pw = secrets.token_hex(22)
    os.environ["DATABASE_URL"] = f"postgresql://market_reader:{reader_pw}@127.0.0.1:{port}/mvp_sim"
    import main
    import market_server as market

    logging.disable(logging.INFO)
    tenants = [str(uuid.uuid4()) for _ in range(2)]

    def headers(i, scope="market:read"):
        now = int(time.time())
        access = jwt.encode(
            {
                "sub": str(i + 1),
                "tenant_id": tenants[i],
                "scope": scope,
                "iss": "sahool-auth",
                "aud": "sahool",
                "iat": now,
                "exp": now + 600,
                "jti": str(uuid.uuid4()),
                "role": "farmer",
            },
            key,
            algorithm="RS256",
        )
        return {"Authorization": "Bearer " + access}

    async def run():
        db = await asyncpg.connect(
            user="postgres",
            database="mvp_sim",
            host="127.0.0.1",
            port=port,
            password=os.environ.pop("LOCAL_SIM_PASSWORD"),
        )
        await db.execute("CREATE TABLE fields(field_id varchar(50) PRIMARY KEY)")
        statement = await db.fetchval(
            "SELECT format('CREATE ROLE market_reader LOGIN PASSWORD %L NOBYPASSRLS NOSUPERUSER', $1::text)",
            reader_pw,
        )
        await db.execute(statement)
        await db.execute(Path("migrations/v229_market_mcp_schema.sql").read_text(encoding="utf-8"))
        await db.execute("GRANT SELECT ON market_price_history TO market_reader")
        rows = [
            (t, market, price, offset)
            for n, t in enumerate(tenants)
            for market, price, offset in [
                ("aden", 10 + 100 * n, 0),
                ("aden", 8 + 100 * n, 1),
                ("aden", 99, 1 + 40),
                ("sanaa", 51, 0),
                ("aden", 75, -1),
            ]
        ]
        await db.executemany(
            "INSERT INTO market_price_history(tenant_id,category,market_location,price_usd,recorded_date) VALUES ($1,'wheat',$2,$3,CURRENT_DATE-$4::int)",
            rows,
        )
        db_version = db.get_server_version().major
        await db.close()
        auth = [headers(i) for i in range(2)]
        async with (
            market.lifespan(market.app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=market.app), base_url="http://market"
            ) as upstream,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://supervisor"
            ) as api,
        ):
            main.mcp_client._clients["market"] = upstream

            async def ask(i, history, headers=None):
                resp = await api.post(
                    "/v1/agent/query",
                    headers=headers if headers is not None else auth[i],
                    json={
                        "query": "ما سعر القمح الشهر القادم؟" if history else "كم سعر القمح؟",
                        "tenant_id": tenants[1 - i],
                        "user_id": "x",
                        "context": {"crop": "wheat", "market": "aden"},
                    },
                )
                assert resp.status_code == 200, resp.status_code
                return resp.json()

            async def trial(n):
                i = n % 2
                history = n % 4 < 2
                body = await ask(i, history)
                data = body["structured_data"]
                assert data and data.get("market") == "aden", str((data or {}).get("reason"))
                assert data["currency"] == "USD" and data["unit"] is None
                assert not data["forecast_available"] and "price_yer_kg" not in data
                if history:
                    assert (
                        data["current_price_usd"] == 10 + i * 100 and data["observation_count"] == 2
                    )
                    assert [x["price_usd"] for x in data["trend_data"]] == [
                        10 + i * 100,
                        8 + i * 100,
                    ]
                else:
                    assert data["price_usd"] == 9 + i * 100 and data["sample_count"] == 2
                url = "/v1/agent/journal/" + body["invocation_ids"][0]
                trace = await api.get(url, headers=auth[i])
                assert trace.status_code == 200 and len(trace.json()["entries"]) == 2
                assert (await api.get(url, headers=auth[1 - i])).status_code == 404

            for _ in range(4):
                await asyncio.gather(*(trial(n) for n in range(12)))
            denied = await ask(0, False, headers(0, "fields:read"))
            assert not denied["sources"] and denied["structured_data"]["status"] == "degraded"
            assert not main.mcp_client.token
        print(
            json.dumps(
                dict(
                    source="synthetic",
                    transport="ASGI",
                    provider="market-mcp",
                    postgresql=db_version,
                    migration="v229",
                    tenants=2,
                    concurrency=12,
                    queries=48,
                    history_checks=24,
                    mean_checks=24,
                    tenant_replay_denials=48,
                    unauthorized_scope_withheld=True,
                    signing="RS256",
                    status="passed",
                )
            )
        )

    asyncio.run(run())


if __name__ == "__main__":
    simulate()
