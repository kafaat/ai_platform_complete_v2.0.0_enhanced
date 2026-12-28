# Advisor field evidence qualification

The baseline is 2941b6fce plus the CDSE configuration correction 4830b0e8c.
Use this alongside [the live acceptance procedure](ADVISOR_REPAIR_ACCEPTANCE_20261208.md).
Keep production acceptance on HOLD until the owner receipts and external checks below are available.

## Separate operator decisions

* Leave FIELD_BOOTSTRAP_ENABLED, FIELD_IMAGERY_RECOVERY_ENABLED and
  ADVISOR_WEATHER_HISTORY_ENABLED false. FIELD_BOOTSTRAP_TENANTS is an explicit UUID
  partition. Verify the partition, weather rights, recovery worker, quota and historical
  scan heartbeat before activating a tenant. An empty partition authorizes nobody.
* ADV-01 through ADV-04 reuse the field creation journal, processing jobs, CDSE admission
  and v209 daily records. The window ends yesterday. The 12-month preset remains manual.
  Never infer current quota from the absence of a recent refusal. Compare the signed
  geometry revision, sample coverage and owner receipts before calling the field ready.
  With the archive enabled, the advisor reads completed days from the field's ledger.
  Missing dates remain missing until a background refresh succeeds.
* For ADV-05 and ADV-10, run python scripts/staging/advisor_lab_inputs.py check and
  python scripts/runtime/advisor_retrieval_quality.py --help. Use the same reviewed
  excerpts and scope for the paired observations, judgments and transport report.
  Do not admit quarantined or flagged claims. The specialist reviews the original
  publication, licensing, crop, jurisdiction, exact text, revision and expiry.
* ADV-06 and ADV-07 keep embedding provisioning independent. The optional
  docker-compose.advisor-local.yml overlay on docker-compose.v9.yml uses LOCAL_LLM_MODEL
  and a reviewed OLLAMA_REQUIRED_GENERATION_DIGEST. Its generation job validates
  the digest and probes the local model. It does not turn on AI_GENERATION_ENABLED.
  Verify the /healthz/ai-provider snapshot before rollout. The chart accepts explicit
  environment overrides. Render it to check the settings in the deployment target.
* ADV-08 and ADV-09 keep summaries per request. A logged, undated field chat may return
  annotations.field_evidence. Reconcile its evidence_id against the stored advice.
  The view contains paths, digests and recorded operation counts. Field-wide outcome
  history does not prove that a particular intervention caused a result. There is no
  global KG or vector write of tenant data.
* ADV-11 and ADV-12 require the deployed revision, immutable images, a granted real
  field and season, a measured date, a matching approved reference, gateway responses
  from web and mobile, and owner audit read-back. Repeat with foreign access, missing
  evidence, changed geometry and an unconfirmed receipt. Record local tests and live
  acceptance separately. A green process probe cannot close these gates.

## Rollback

Disable new scheduling and archive reads before withdrawing a partition. Reconcile
already accepted owner jobs and outstanding leases first. Keep receipts, tenant
isolation and owner journals intact. Do not replay historical requests as new ones.
