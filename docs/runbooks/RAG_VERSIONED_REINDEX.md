# Versioned RAG shadow index and optional query profile

The default collection, unprefixed query encoding, and dense/sparse weights 0.7/0.3
remain unchanged. Creating a shadow index does not change an alias, collection
consumer, seed quarantine, or serving authority. Do not point a live consumer to a
candidate merely because preparation succeeded.

`services/qdrant-seed/reindex.py` accepts an explicit JSON specification containing
`source_collection`, a new `sahool_rag_reindex_*` target, immutable `revision`,
`model` (for example `nomic-embed-text:latest`), exact live `model_digest`, and the
reviewed complete `expected_source_payload_digest`. `max_points` is bounded.
Use `--inspect --spec <file> --output <new-private-file>` to obtain the complete
read-only source inventory, then pin that digest in the reviewed specification.
Use `--prepare-shadow` with another new output path to prepare and verify the
candidate. The command refuses existing outputs and targets. Partial failures
remain unserved and must be inspected; never reuse their names.

Operator-only variables (not forwarded by the default Compose stack):

| Variable | Purpose |
| --- | --- |
| `RAG_REINDEX_QDRANT_URL` | Explicit Qdrant origin for the operator command |
| `RAG_REINDEX_QDRANT_API_KEY` | Optional private operator credential; do not commit it |
| `RAG_REINDEX_OLLAMA_URL` | Explicit Ollama origin for the pinned model |
| `RAG_REINDEX_PROFILE_MANIFEST` | Optional mounted serving receipt path; empty keeps legacy defaults |

## Optional deployment wiring

The base Compose stack and Helm defaults do not select a profile. After the
candidate's required admission, an operator can provide the **existing, actual
receipt** through the optional wiring below. A mount and a successful template
render are not admission evidence. Neither path creates a receipt, changes an
alias, modifies the convergence record, promotes seed content, or changes any
other service's collection or encoder.

For Compose, provide these three inputs in a private operator environment:

| Variable | Required value |
| --- | --- |
| `RAG_PROFILE_MANIFEST_FILE` | Absolute path to the admitted receipt file already present on the Docker host |
| `RAG_PROFILE_COLLECTION` | Exact concrete `target_collection` from that receipt |
| `RAG_PROFILE_EMBEDDING_MODEL` | Nomic model/tag whose live digest matches the receipt |

Review the resolved configuration without starting services:

```bash
docker compose -f docker-compose.v9.yml -f docker-compose.rag-profile.yml config --quiet
```

The overlay requires all three inputs. Its bind mount is read-only and refuses
to create a missing host path. An invalid or mismatched receipt is still rejected
by the runtime's existing `RetrievalProfile` validation; Compose cannot validate
its contents against live Qdrant or Ollama merely by rendering configuration.
Use the isolated `RAG_PROFILE_*` inputs; do not repoint the shared
`QDRANT_COLLECTION` environment variable or pass this profile to `local-ai-rag`.
That legacy reader deliberately refuses the new encoding profile.

For Helm, create or select one operator-managed ConfigMap **or** Secret in the
release namespace through the approved environment provisioning process. Keep
the receipt outside chart values and source control. Configure
`ragRetrievalProfile` in a private override file:

| Setting | Meaning |
| --- | --- |
| `enabled` | Boolean `true` only for the admitted candidate configuration |
| `existingConfigMap` / `existingSecret` | Exactly one existing resource name; leave the other empty |
| `key` | Data key holding the receipt; defaults to `manifest.json` |
| `collection` | Exact `sahool_rag_reindex_*` collection from the receipt |
| `embeddingModel` | Explicit `nomic-embed-text` model/tag; runtime verifies its digest |

Render the intended environment with that private override before any rollout:

```bash
helm template sahool helm/sahool -f helm/sahool/values-staging.yaml -f /path/to/private-rag-profile-values.yaml
```

The chart rejects missing, malformed, or conflicting profile settings and
duplicate definitions of its three controlled environment variables in the
workload's `env`/`secretEnv`. It mounts the chosen resource read-only at
`/etc/sahool/rag-profile/manifest.json` in `sahool-rag-retrieval` only. Kubernetes
refuses a missing resource or data key; Helm rendering does not prove either
exists. Pin the external resource immutably and review any replacement as a new
configuration. The runtime checks receipt shape and live model, payload, and
vector identity; this wiring does not bypass those checks.

After an approved rollout, acceptance still needs the exact deployed SHA/image,
the actual mounted file and collection identity, the existing independent
parity/corpus receipts, and successful authenticated readiness through the real
gateway. `rag-retrieval /readyz` may return HTTP 200 for a legacy index while
reporting `embedding_contract_parity=false`; the advisor rejects that state.
Neither liveness nor a render-only test closes F03's live acceptance.

The Nomic candidate requires `retrieval_profile: "nomic-ar-seed-v1"`,
`document_prefix: "search_document: "`, and model digest
`0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f`.
The completed receipt contains `query_prefix: "search_query: "`, Cosine/768,
dense/sparse weights 0.1/0.9, and full payload/vector fingerprints. The serving
adapter requires the mounted receipt, exact concrete `QDRANT_COLLECTION`, and
matching live `EMBEDDING_MODEL` digest. Untagged `nomic-embed-text` resolves to
`:latest`, whose digest is still checked. Missing/malformed/stale receipts,
vector-only drift, changed payloads, model or distance mismatches fail closed.
Shadow collections cannot silently fall back to a legacy encoder. Versioned
serving rejects incremental ingestion; prepare a new complete revision instead.

An admitted candidate must be write-frozen operationally: give serving credentials
read-only access, stop all other writers, and retain the prior consumer
configuration for rollback. Runtime audits detect drift but are not transactional
locks over external Qdrant writers. They read the complete bounded inventory;
this optional profile is not a high-throughput performance certification.
Any consumer switch needs the existing convergence admission and paired
query/document rollout; this change performs none.

The measured 0.1/0.9 choice was selected using 12 Arabic queries. The other 12
queries had already been inspected during prefix diagnosis, so their subsequent
metrics are **development validation, not an unseen holdout**. The corpus consists
of 64 repository passages with agent-authored relevance judgments, not expert
agronomic validation. It cannot authorize promotion of quarantined seed content.
Full model, corpus, scope, and ranking receipts are in
`certification/evidence/chatgpt_closure_nine_20261016/rag/`.

## Code ownership and packaging

`services/rag-retrieval/retrieval_profile.py` owns the optional serving admission
contract. `services/rag-retrieval/reindex_manifest.py` owns candidate preparation
and its receipt. Both live beside the canonical service transport and are copied
explicitly into its Docker image. The explicit `qdrant-seed/reindex.py` operator
command imports this owner directory relative to its own file, so invocation does
not depend on the shell working directory. Run it from a complete repository
checkout with its Python dependencies; the existing bootstrap seed image does
not contain this operator command. The default `qdrant-seed` bootstrap
image and command are unchanged. No reverse import from platform core, platform
module-budget increase, shared-service rollout or new retrieval authority is added.

Earlier runtime-provenance receipts retain their original source paths and hashes.
`module-owner-relocation.json` records their successor paths; historical evidence
is not relabeled as measurement of the relocated source.


## معرّفات المراجع المراجَعة

يستخدم مفتاح المرجع معرّف المحصول الموحّد مع المستأجر والحقل والموضع المراجَع.
أعد تحميل مجموعة المراجع المعتمدة كاملةً في فهرس الإصدار الجديد قبل تبديل المؤشر.
يضمن هذا خروج مفاتيح المرادفات القديمة من نطاق البحث بعد التبديل. يبقى فهرس
الإصدار السابق متاحًا لمسار الاستعادة الموثّق أعلاه.

## Isolated Chaos workflow

A manually dispatched run requires `RUN_LIVE_RUNTIME_TESTS=true`, the test-only
Compose password inputs, and a digest-pinned `sahool-chaos-rag-fixture` artifact
from an independently reviewed lab run in this repository. Supply that run ID
and the SHA-256 of `fixture.json` in the workflow inputs. The fixture contains
only test data. Its manifest has `scope: "isolated_chaos_test"` and a `sha256`
object with exactly the digests of `legacy.snapshot`, `profile.snapshot`, and
`profile.json`. The latter is the actual admitted reindex manifest. The model
and collection must match the test snapshots. The legacy fixture needs
test-only global reference documents for the five parity queries, because the
workflow creates a fresh owner and tenant through Auth.

The workflow restores snapshots only into the empty Qdrant instance of its
disposable Compose project. It measures legacy parity against
`sahool_agri_kb` first, then adds the profile overlay and verifies the separate
profile-bound collection through retrieval readiness. The isolated parity
artifact records the test run and does not qualify a production cutover.
