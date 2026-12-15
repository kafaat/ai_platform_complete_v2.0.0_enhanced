# Backend inventory — retired snapshot

The independent backend snapshot has been retired. The current service list,
domains, route counts and risk labels are in the [canonical service registry](../../SERVICE_REGISTRY.md)
and [canonical JSON inventory](../../service_inventory.generated.json).

Generate or verify those artifacts with the single authoritative generator:

```sh
python scripts/ci/generate_service_inventory.py --write-registry
python scripts/ci/generate_service_inventory.py --check
```

`tools/backend_inventory.py` remains a compatibility command and delegates all
arguments to that generator. It does not recreate a second inventory under
`docs/backend/`. The JSON at this former location is an explicit retirement
pointer, not a service array. Consumers must read the canonical JSON, whose route
count field is `routes`.
