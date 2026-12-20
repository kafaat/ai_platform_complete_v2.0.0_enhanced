"""Reproduce the historic manifest against one read-only owner snapshot."""

import json
from contextlib import nullcontext

import p4_store
from p5_certification import build_learning_manifest

from shared.contracts.soil.p5 import LearningDatasetManifest


class DatasetUnavailable(ValueError):
    pass


class _Snapshot:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return nullcontext(self.conn)


async def load_training_dataset(pool, *, tenant_id, dataset_id, field_owner):
    rows = []
    try:
        async with (
            pool.acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            saved = await conn.fetchrow(
                """SELECT name, version, eligible_for_training, payload
                   FROM soil_learning_datasets
                   WHERE tenant_id=$1 AND dataset_id=$2 AND field_id='dataset'""",
                tenant_id,
                dataset_id,
            )
            if saved is None:
                return None
            raw = saved["payload"]
            payload = json.loads(raw) if isinstance(raw, str) else raw
            m = LearningDatasetManifest.model_validate(payload)
            if (
                m.tenant_id != tenant_id
                or m.dataset_id != dataset_id
                or m.name != saved["name"]
                or m.version != saved["version"]
                or saved["eligible_for_training"] is not True
                or m.created_at.utcoffset() is None
            ):
                raise DatasetUnavailable()
            for key in [*m.source_learning_ids, *m.excluded_learning_rows]:
                row = await p4_store.get_learning_attribution(
                    _Snapshot(conn), tenant_id=tenant_id, learning_id=key
                )
                if not row or row["tenant_id"] != tenant_id or row["learning_id"] != key:
                    raise DatasetUnavailable()
                rows.append(row)
            replay = build_learning_manifest(
                tenant_id=tenant_id,
                name=m.name,
                version=m.version,
                learning_rows=rows,
                feature_schema_version=m.feature_schema_version,
                target_schema_version=m.target_schema_version,
            )
            replay.dataset_id, replay.created_at = dataset_id, m.created_at
            if not replay.eligible_for_training or json.dumps(
                replay.model_dump(mode="json"), sort_keys=True, allow_nan=False
            ) != json.dumps(payload, sort_keys=True, allow_nan=False):
                raise DatasetUnavailable()
        for field in sorted({r["field_id"] for r in rows}):
            if await field_owner(field) != tenant_id:
                raise DatasetUnavailable()
        return payload, [r for r in rows if r["learning_id"] in set(m.source_learning_ids)]
    except (KeyError, TypeError, ValueError) as exc:
        raise DatasetUnavailable() from exc
