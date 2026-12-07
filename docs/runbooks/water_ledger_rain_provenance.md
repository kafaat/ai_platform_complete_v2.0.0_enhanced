# Water ledger rain provenance (v304)

The weather service supplies source/model metadata, but the ledger previously reduced each
historical day to a number and labelled every correction `reanalysis`. The archive's
`best_match` selection does not establish a homogeneous ERA5 series.

## Contract

`rain_provenance` is nullable JSONB. New worker writes preserve the owner's `source`, `model`,
`source_kind`, and `source_snapshot_id`, together with `valid_date` and `timezone` under
`schema_version: 1`. Missing fields stay null. Snapshot identity is the rain weather view's
identity, separate from the row's ET0 `weather_snapshot_id`.

| Input declaration | New historical `rain_source` |
|---|---|
| `open-meteo-archive` with explicit `era5`, `era5_land` or `era5_seamless` | `reanalysis` |
| `open-meteo-archive` with `best_match`, another selection or no model | `model_archive` |
| Named source declaring `station_observed` or `field_measured`, without a model | The declared measurement kind |
| Missing or unrecognized identity | Parser marks the source unknown; forecast correction is withheld |

This records the weather owner's declaration; it does not independently certify a gauge.
Today's forecast is still `forecast`, with its declared identity retained. Rebuilding later
balances preserves each later row's existing rain identity. A bare-number compatibility
input has unknown origin and cannot establish reanalysis or measurement. Such inputs do not
replace a forecast row, so the existing forecast-rain uncertainty guard remains active.

Existing `observed` or `reanalysis` labels with NULL provenance remain unverified. The migration
does not backfill, reclassify, or upgrade historical rows. The ledger GET projection exposes
`rain_source` and `rain_provenance` as additive fields; NULL provenance is explicitly unknown.
Manual writes that replace `rain_mm` clear both fields. An irrigation-only or unrelated partial
write preserves them. Historical corrections compare the prior provenance as part of the
existing optimistic write guard, so a concurrent identity change is not overwritten.

## Migration and rollback

Apply `v304_water_ledger_rain_provenance.sql` before the new platform worker/API code. It adds
the nullable JSONB column, checks that populated values are JSON objects, and extends the
existing source CHECK with `model_archive`. Table ownership, tenant keys, grants and RLS are
unchanged. No migration was executed against a deployed database during this repair.

Roll back the platform code before attempting the `.down.sql`. The rollback refuses while
any row contains provenance or `model_archive`, and refuses a role that cannot see past RLS.
It never silently maps an archive blend to reanalysis or drops evidence. Resolve/export
those records under an explicit operational retention decision before retrying. With no
such rows, rollback restores the v285 CHECK and removes the added column; it is repeatable.

## Verification scope

Offline tests exercise the real parser, chain rebuild, daily worker, HTTP client and SQL
parameter construction, including distinct ERA5/best-match identities for identical rain.
Database-boundary recording is not a PostgreSQL execution or live RLS test. The existing
`test_water_ledger_et0_provenance_live_pg.py` CI path additionally covers the migration and
stored JSONB when `TEST_DATABASE_ADMIN_URL` points to the dedicated migrated test database.
