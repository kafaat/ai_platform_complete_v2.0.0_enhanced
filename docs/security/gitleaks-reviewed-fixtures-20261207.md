# Reviewed historical Gitleaks fixtures — 2026-12-07

The eight additional `generic-api-key` exceptions in `.gitleaks.toml` require
**both** an anchored exact repository path and an anchored exact extracted
expression (`condition = "AND"`, `regexTarget = "match"`). They preserve the
built-in rules and the previously reviewed configuration. No directory, whole
commit, broad test-word, global value, or baseline exception is added.

## Source review

The source lines and their callers were read independently at the revisions
below. Classification describes their use in this repository; it is not an
assertion about whether a copied fixture was ever reused outside the repository.
The Redis source line occurs in two historical commits, and three source lines
also appear in merge diffs. The KG fixture is on a non-main branch included in the
all-refs history scan. A future new expression or path needs its own review.

| Path | Revision | Source line | Reviewed use |
|---|---|---:|---|
| `tests_v9/test_kg_postgres_backend_unit.py` | `5095e1f8` | 22 | Synthetic unit-test SECRET used to assert that DSN/error messages redact credentials; historical commit is not an ancestor of current HEAD. |
| `sahool-brain/decisions/ledger.md` | `e71fcd67` | 5282 | Documentation quoting a prior scanner false-positive on a test URL; no operational credential established. |
| `tests_v9/test_mcp_token_revocation.py` | `9f9b86c2` | 34 | Explicitly named unit-test fixture with FakeStore; no operational credential established. |
| `tests_v9/test_token_revocation_consumers.py` | `2f551db3` | 34 | Explicitly named unit-test fixture with FakeStore; no operational credential established. |
| `tests_v9/test_lexicographic_irrigation_mpc.py` | `ba9a4df4` | 125 | Expected digest of a fixed plan, computed from the test's own inputs; no credential. |
| `tests_v9/test_redis_password_wiring.py` | `df5555b2` | 33 | Same synthetic substitution fixture in two historical commits; used for in-memory YAML/URL wiring checks. |
| `tests_v9/test_redis_password_wiring.py` | `b49c7d61` | 33 | Same synthetic substitution fixture in two historical commits; used for in-memory YAML/URL wiring checks. |
| `services/raster-service/wapor_worldcereal.py` | `3bf5ab16` | 70 | Public access-status metadata string in readiness data; not a credential-bearing field. |
| `frontend/src/components/maphub/weather/weatherLayerDefinitions.ts` | `21970339` | 110 | Public weather-layer data identifier matching the backend identifier. |
| `services/sahool-platform/api/routers/weather.py` | `21970339` | 1747 | Public weather-layer data identifier matching the frontend identifier. |

## Required behavioral measurement

```sh
python scripts/ci/gitleaks_fixture_guard.py
```

The command resolves Gitleaks through `GITLEAKS_BIN` or `PATH` and requires the
pinned version **8.30.1**. `--gitleaks-bin`, `--config`, and `--receipt` are explicit
local overrides. Missing executables, wrong versions, setup errors, malformed
reports, and unexpected scanner return codes produce failure, never a skip.

The guard creates a private temporary Git repository, reconstructs independently
pinned source expressions, and invokes the real scanner. Its expectations are
not derived from the configuration under test. Eight exact reviewed samples must
be ignored and all **56** controls must be detected:

- A different generated value in the same file.
- The reviewed value with a prefix or suffix in the same expression.
- The exact reviewed expression under a prefixed path, suffixed path, or nearby file.
- An unrelated built-in GitHub token rule in each otherwise reviewed file.

The only candidate strings created by the guard are reviewed noncredentials and
generated synthetic canaries; it does not attempt authentication. Reports contain
only paths, line numbers, rules and counts; secret values remain redacted.

## What the regression proves

Before adding the eight exceptions, the guard fails because all eight reviewed
samples are reported. After the change it passes while detecting all 56 controls.
A separate temporary-config mutation changing one new `AND` to `OR` must fail;
it suppresses six negative controls, which the guard identifies. This protects
against weakening the gate merely to produce a green result.

`tests_v9/test_gitleaks_fixture_guard.py` separately covers the CLI's fail-closed
setup/error behavior using substitute executables. Those unit tests are not
reported as real scanner measurements. Real behavior is measured by the command
above in the Secret History Scan job after its pinned action installs Gitleaks.

Full text-history scanning, merge-resolution scanning, and a working-tree scan
including newly added files must also pass before accepting the change. These
measurements do not certify binary-only contents or replace the other CI jobs.
