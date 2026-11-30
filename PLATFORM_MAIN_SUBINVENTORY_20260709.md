# sahool-platform/api/main.py Sub-Inventory

## Summary

- File: `services/sahool-platform/api/main.py`
- Total lines: `1569`
- Import lines: `184`
- Top-level symbols: `19`
- Direct route decorators: `0`
- Status: `route_free_with_embedded_business_logic`

## Category totals

| Category | Classification | Symbols | LOC |
|---|---|---:|---:|
| `idempotency_outbox_events` | `embedded_business_logic` | 4 | 265 |
| `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 7 | 113 |
| `db_tenant_rls_bootstrap` | `bootstrap_runtime` | 2 | 46 |
| `middleware_and_rate_limit` | `middleware_runtime` | 1 | 41 |
| `auth_jwt_permissions` | `security_runtime` | 2 | 20 |
| `parsers_mappers_serializers` | `compatibility_runtime` | 1 | 13 |
| `workflow_compatibility` | `compatibility_runtime` | 1 | 11 |
| `shutdown_hooks` | `bootstrap_runtime` | 1 | 5 |

## Business-logic note

- Embedded business logic still present in platform main: `265` LOC.
- This does not reopen P1 because direct routes remain zero, but it makes P3 a real runtime extraction, not a cosmetic cleanup.
- Uncategorized/residual line estimate after imports and categorized symbols: `871` LOC. This must be reviewed before any P3 extraction plan is finalized.

## Largest top-level symbols

| Symbol | Category | Classification | LOC | Lines |
|---|---|---|---:|---|
| `_start_scheduler` | `idempotency_outbox_events` | `embedded_business_logic` | 196 | 282-477 |
| `_start_outbox_worker` | `idempotency_outbox_events` | `embedded_business_logic` | 47 | 490-536 |
| `rate_limit_middleware` | `middleware_and_rate_limit` | `middleware_runtime` | 41 | 704-744 |
| `_init_db_pool` | `db_tenant_rls_bootstrap` | `bootstrap_runtime` | 40 | 230-269 |
| `_PlatformMainModule` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 26 | 136-161 |
| `_lifespan` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 23 | 169-191 |
| `_build_rate_redis` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 21 | 657-677 |
| `_stop_outbox_worker` | `idempotency_outbox_events` | `embedded_business_logic` | 18 | 539-556 |
| `_rate_check_redis` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 18 | 683-700 |
| `_centroid_from_bbox` | `parsers_mappers_serializers` | `compatibility_runtime` | 13 | 871-883 |
| `_warn_weak_dev_jwt_secret` | `auth_jwt_permissions` | `security_runtime` | 12 | 205-216 |
| `_start_denial_store` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 11 | 565-575 |
| `_rebuild_pydantic_models` | `workflow_compatibility` | `compatibility_runtime` | 11 | 1531-1541 |
| `_rate_client_key` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 10 | 639-648 |
| `_assert_db_role_rls_safe` | `auth_jwt_permissions` | `security_runtime` | 8 | 272-279 |
| `_close_db_pool` | `db_tenant_rls_bootstrap` | `bootstrap_runtime` | 6 | 585-590 |
| `_stop_denial_store` | `shutdown_hooks` | `bootstrap_runtime` | 5 | 578-582 |
| `_stop_scheduler` | `idempotency_outbox_events` | `embedded_business_logic` | 4 | 559-562 |
| `_prune_rate_buckets` | `misc_bootstrap_compatibility` | `bootstrap_compatibility` | 4 | 651-654 |

## Recommendations

- Extract remaining bootstrap/runtime helpers into api/platform_bootstrap_runtime.py and api/platform_auth_runtime.py.
- Category idempotency_outbox_events exceeds 140 LOC; extract a dedicated runtime module.

## Decision

The platform main file is route-free after P1, but it still embeds event/outbox and field-alert business runtime. Treat further extraction as P3 business-runtime extraction, not as bootstrap cleanup, and do not begin it until the production certification blockers are closed.
