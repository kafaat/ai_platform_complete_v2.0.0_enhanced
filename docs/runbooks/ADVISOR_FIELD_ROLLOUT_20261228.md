# Advisor field evidence qualification

Written for the draft 2220 and corrected with its independent review of 28 December 2026.
Use this alongside [the live acceptance procedure](ADVISOR_REPAIR_ACCEPTANCE_20261208.md).
Keep production acceptance on HOLD until the owner receipts and external checks below are available.

## Separate operator decisions

* Leave FIELD_BOOTSTRAP_ENABLED, FIELD_IMAGERY_RECOVERY_ENABLED,
  ADVISOR_WEATHER_HISTORY_ENABLED and ADVISOR_FIELD_EVIDENCE_ENABLED false. FIELD_BOOTSTRAP_TENANTS is an explicit UUID
  partition. Verify the partition, weather rights, recovery worker, quota and historical
  scan heartbeat before activating a tenant. An empty partition authorizes nobody.
* ADV-01 through ADV-04 reuse the field creation journal, processing jobs, CDSE admission
  and v209 daily records. The window ends yesterday. The 12-month preset remains manual.
  Never infer current quota from the absence of a recent refusal. Compare the signed
  geometry revision, sample coverage and owner receipts before calling the field ready.
  With the archive enabled, the advisor reads completed days from the field's ledger.
  Missing dates remain missing until a background refresh succeeds.
* What an operator sees while a field is being prepared:
  * The imagery window is 24 months counted from the field's own creation day. The scan
    searches the same 24 periods that coverage is judged on, one scene each.
  * A month without a usable scene stays a named gap. Nothing fills or waives it. The
    step asks less and less often, and after seven days ends as history_gaps_remain with
    the missing periods in its receipt. The field is then not marked ready. Its daily
    imagery, weather and advice are not affected.
  * An owner that answers 429, 502, 503 or 504, and a field without a soil profile yet,
    are waits (owner_busy). A wait honours Retry-After and spends no failure budget. It
    is bounded by the same seven days, or by 2048 questions if the waits are short.
  * A platform restart in the middle of the daily weather pass loses the rest of that
    day's pass. The next one asks for the missing days again.
  * Changing the boundary ends the preparation of the old one as superseded. No new
    preparation starts by itself.
  * A local model outside the catalogue is refused by name (local_model_outside_catalog
    in /healthz/ai-provider), also when only LOCAL_LLM_MODEL is set. Before deployment,
    check that LOCAL_LLM_MODEL is in AI_MODELS or in the built-in list. Compose always
    passes LOCAL_LLM_MODEL (llama3.2:3b when it is not set). An installation that sets
    only AI_MODELS, for example to qwen3:14b, ran on that model until now and is refused
    after this change until LOCAL_LLM_MODEL names it too.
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
* ADV-08 and ADV-09 keep summaries per request. With ADVISOR_FIELD_EVIDENCE_ENABLED
  true, a logged, undated field chat may return
  annotations.field_evidence. Its evidence_id identifies that view only: it moves with
  the age of the data, so it is not part of the stored advice or its fingerprint.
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
