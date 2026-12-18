#!/usr/bin/env python3
"""Create the disposable workflow's tenant and field through their owner APIs."""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from uuid import UUID, uuid4

from scripts.smoke_e2e import _request

GATEWAY = "https://localhost"


def main() -> None:
    if os.environ.get("SAHOOL_ENV") != "test" or os.environ.get("BASE_URL") != GATEWAY:
        raise SystemExit("field fixture requires the loopback test stack")
    status, owner = _request(
        "POST",
        f"{GATEWAY}/auth/register",
        body={
            "email": f"chaos-{uuid4().hex}@example.test",
            "password": f"Test1-{secrets.token_urlsafe(24)}!",
            "full_name": "Chaos Test Owner",
        },
    )
    token = owner.get("access_token")
    if status != 201 or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", token):
        raise SystemExit(f"field fixture registration failed (HTTP {status})")
    print(f"::add-mask::{token}")
    tenant_id = str(UUID(owner["tenant_id"]))
    status, field = _request(
        "POST",
        f"{GATEWAY}/api/v1/fields",
        token=token,
        body={
            "name": "Chaos Test Field",
            "crop": "wheat",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[44.20, 15.35], [44.21, 15.35], [44.21, 15.36], [44.20, 15.36], [44.20, 15.35]]
                ],
            },
        },
    )
    field_id = field.get("id") or field.get("field_id")
    if (
        status != 201
        or not isinstance(field_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", field_id)
    ):
        raise SystemExit(f"field fixture creation failed (HTTP {status})")
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as stream:
        stream.write(f"SAHOOL_JWT={token}\nTENANT_ID={tenant_id}\nFIELD_ID={field_id}\n")


if __name__ == "__main__":
    main()
