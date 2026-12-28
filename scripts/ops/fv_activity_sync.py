"""Read-only FieldView v4 activity index for authorised wheat seasons.

Use a protected operator-owned binding registry, never a request body. Only
single-field, contained activities are indexed. Contents, OAuth credentials and
unrelated fields never enter the database. A local index is NOT a measurement,
an entitlement service, or authorisation to update SAHOOL.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from scripts.ops.fieldview_import_preview import _hash

LAYERS = ("asPlanted", "asApplied", "asHarvested")
ROOT = "https://platform.climate.com/v4/layers/"


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)
    tenant_id: str = Field(min_length=1)
    advisor_id: str = Field(min_length=1)
    farm_id: str = Field(min_length=1)
    field_id: str = Field(min_length=1)
    season_id: str = Field(min_length=1)
    crop: Literal["wheat"]
    owner: UUID
    external_field: str = Field(min_length=1)
    start: AwareDatetime
    end: AwareDatetime
    expires: AwareDatetime
    revoked: bool = Field(strict=True)
    boundary_revision: str = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self):
        if self.end <= self.start:
            raise ValueError("empty season")
        return self

    def check(self, tenant, advisor):
        if (
            (self.tenant_id, self.advisor_id) != (tenant, advisor)
            or self.revoked
            or self.expires <= datetime.now(UTC)
        ):
            raise PermissionError("missing or expired grant")
        return _hash(self.model_dump(mode="json"))


class Activity(BaseModel):
    id: UUID
    startTime: AwareDatetime
    endTime: AwareDatetime
    updatedAt: AwareDatetime
    length: int = Field(strict=True, ge=0)
    fieldIds: list[str]


def _pages(client, grant, layer, token, identity):
    seen = set()
    params = {
        "resourceOwnerId": str(grant.owner),
        "occurredAfter": grant.start.isoformat(),
        "occurredBefore": grant.end.isoformat(),
    }
    for _ in range(1000):
        grant.check(*identity)
        headers = {"X-Next-Token": token} if token else {}
        res = client.get(ROOT + layer, params=params, headers=headers, follow_redirects=False)
        if res.status_code == 304:
            if seen or not token:
                raise ValueError("unconfirmed page")
            return token
        if res.status_code not in (200, 206):
            raise RuntimeError(f"FieldView {layer} HTTP {res.status_code}")
        records = res.json()["results"]
        if not isinstance(records, list):
            raise ValueError("expected results array")
        for record in records:
            item = Activity.model_validate(record)
            if item.startTime > item.endTime:
                raise ValueError("reversed activity interval")
            yield item
        nxt = res.headers.get("X-Next-Token")
        if res.status_code == 200:
            return nxt
        if not nxt or nxt == token or nxt in seen:
            raise ValueError("invalid pagination")
        seen.add(nxt)
        token = nxt
    raise ValueError("pagination limit exceeded")


def sync(db, client, grant, *, tenant, advisor):
    """Use a single transaction for three cursors and their receipts. Retry from last commit."""
    key = grant.check(tenant, advisor)
    db.execute(
        "CREATE TABLE IF NOT EXISTS fv_cursor(scope TEXT, layer TEXT, token TEXT, PRIMARY KEY(scope,layer))"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS fv_activity(scope TEXT,layer TEXT,activity TEXT,
                    revision TEXT,digest TEXT,summary TEXT, PRIMARY KEY(scope,layer,activity))""")
    if db.in_transaction:
        raise ValueError("dedicated connection required")
    counts = {"indexed": 0, "ignored": 0, "repeated": 0}
    db.execute("BEGIN IMMEDIATE")
    try:
        for layer in LAYERS:
            cur = db.execute(
                "SELECT token FROM fv_cursor WHERE scope=? AND layer=?", (key, layer)
            ).fetchone()
            stream = _pages(client, grant, layer, cur[0] if cur else None, (tenant, advisor))
            while True:
                try:
                    item = next(stream)
                except StopIteration as stop:
                    db.execute(
                        "INSERT OR REPLACE INTO fv_cursor VALUES (?,?,?)", (key, layer, stop.value)
                    )
                    break
                visible = (
                    item.fieldIds == [grant.external_field]
                    and grant.start <= item.startTime <= item.endTime < grant.end
                )
                value = item.model_dump(mode="json") if visible else None
                digest = _hash([key, layer, value])
                ident = (key, layer, str(item.id))
                previous = db.execute(
                    "SELECT revision,digest FROM fv_activity WHERE scope=? AND layer=? AND activity=?",
                    ident,
                ).fetchone()
                if not visible and not previous:
                    counts["ignored"] += 1
                    continue
                if previous:
                    prior = datetime.fromisoformat(previous[0])
                    if prior > item.updatedAt or (
                        prior == item.updatedAt and digest != previous[1]
                    ):
                        raise ValueError("conflicting activity revision")
                    if prior == item.updatedAt and previous[1] == digest:
                        counts["repeated"] += 1
                        continue
                db.execute(
                    "INSERT OR REPLACE INTO fv_activity VALUES (?,?,?,?,?,?)",
                    (
                        *ident,
                        item.updatedAt.isoformat(),
                        digest,
                        json.dumps(value) if visible else None,
                    ),
                )
                counts["indexed"] += 1
        grant.check(tenant, advisor)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {"scope": key, "status": "INDEXED_METADATA_ONLY", **counts}


def portfolio(db, bindings, *, tenant, advisor):
    """Present current, explicitly granted scopes only. Re-read grants before each invocation."""
    rows = []
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fv_activity'"
    ).fetchone():
        return rows
    for grant in bindings:
        try:
            key = grant.check(tenant, advisor)
        except PermissionError:
            continue
        activities = db.execute(
            "SELECT layer,activity,revision,digest FROM fv_activity WHERE scope=? AND summary IS NOT NULL ORDER BY layer,activity",
            (key,),
        ).fetchall()
        rows.append(
            {
                "farm": grant.farm_id,
                "field": grant.field_id,
                "season": grant.season_id,
                "layer_counts": {layer: sum(a[0] == layer for a in activities) for layer in LAYERS},
                "revision": _hash([key, activities]),
                "measurement_verified": False,
            }
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("sync", "portfolio"))
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True)
    args = parser.parse_args()
    identity = {
        "tenant": os.environ["SAHOOL_TENANT_ID"],
        "advisor": os.environ["SAHOOL_ADVISOR_ID"],
    }

    def load():
        return [
            Binding.model_validate(v) for v in json.loads(args.registry.read_text(encoding="utf-8"))
        ]

    os.umask(0o077)
    with closing(sqlite3.connect(args.index)) as db:
        receipts = []
        if args.action == "sync":
            grants = load()
            for grant in grants:
                grant.check(**identity)
            with httpx.Client(
                headers={
                    "Accept": "application/octet-stream,application/json",
                    "X-Api-Key": os.environ["FIELDVIEW_API_KEY"],
                    "Authorization": "Bearer " + os.environ["FIELDVIEW_ACCESS_TOKEN"],
                },
                timeout=30,
            ) as client:
                for grant in grants:
                    receipts.append(sync(db, client, grant, **identity))
        print(
            json.dumps(
                {"receipts": receipts, "portfolio": portfolio(db, load(), **identity)},
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
