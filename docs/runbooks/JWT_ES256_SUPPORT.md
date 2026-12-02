# ES256 (EC P-256) JWT support

Optional, explicit, server-configured. Default behaviour is unchanged: RS256 when a key pair is
configured, HS256 only under the existing development / `SAHOOL_ALLOW_HS256_IN_PROD` rules.

## Env names

| Name | Where | Meaning |
|---|---|---|
| `SAHOOL_JWT_ALGORITHM` (new) | Auth, Platform, every shared-token consumer | `RS256` (default when unset) or `ES256`. Any other value, including `HS256`, is rejected. |
| `JWT_PRIVATE_KEY` (existing) | Auth only | PEM PKCS#8 EC P-256 private key when ES256. |
| `JWT_PUBLIC_KEY` (existing) | Auth, Platform, other verifiers | PEM SPKI (`BEGIN PUBLIC KEY`) matching public key. |

No new key variable names; no secret values belong in this repo or in logs.

## Rules enforced

- The algorithm comes only from `SAHOOL_JWT_ALGORITHM`; the token header never selects it
  (PyJWT is called with one pinned algorithm, so `alg=none` and HS256-signed-with-public-PEM tokens fail).
- ES256 requires EC keys on curve P-256; RSA, other curves, malformed or placeholder PEMs are rejected.
- Auth requires a matching private/public pair (mismatch or half-configured pair refuses to boot).
- Explicit `SAHOOL_JWT_ALGORITHM` without a key never falls back to HS256 (Auth and Platform refuse to
  import; shared consumers raise at startup validation).
- With the variable unset, an EC key is rejected as an invalid RSA key (no silent algorithm switch).
- Production guard unchanged: no asymmetric key means refusal unless `SAHOOL_ALLOW_HS256_IN_PROD`.
- MFA enrollment proofs use the same configured algorithm; they keep their own audience and are never
  accepted as access tokens.

## Operational use (no values shown)

1. Generate the pair offline (`openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt`;
   derive the public key with `openssl pkey -pubout`). Keep the private key out of the repo.
2. Set `SAHOOL_JWT_ALGORITHM=ES256` and the same `JWT_PUBLIC_KEY` on **all** verifiers (Auth, Platform,
   rag-retrieval, raster-service, notification agent), and `JWT_PRIVATE_KEY` on Auth only.
3. Roll verifiers and Auth together: tokens signed with the old algorithm are rejected by an ES256 verifier
   (no dual-algorithm window; no JWKS). Existing sessions must re-login.

Tests: `tests_v9/test_es256_jwt_support.py` (real in-memory keys).
