# Field-cost export: receipt and recovery contract

This contract covers `sync_field_costs_to_odoo` in
[`services/odoo-bridge/erp_runtime.py`](../../services/odoo-bridge/erp_runtime.py), for both
ERPNext and Odoo. It does not create the externally provisioned `field_cost_ledger`
schema or certify the deployed database role, account mappings or ERP connection.

## Before a provider call

A short database transaction locks a pending cost with `FOR UPDATE SKIP LOCKED`, changes
its `odoo_sync_status` to the existing non-retryable `failed` value, and inserts a
`field_cost_attempt` in `odoo_sync_log` with status `reconciliation_required`. The provider
call starts only after this transaction commits. The log stores a stable operation ID
derived from provider, tenant and ledger identity, a unique attempt ID and the digest of
the cost payload. These are local reconciliation identifiers, not a provider idempotency
key. Neither adapter currently promises provider-side deduplication.

Here `failed` means **held until the outcome is known**, including a request in flight or
a worker lost before it actually sent anything. It must not be interpreted as proof that
the provider rejected the write. A subsequent run reports
`FieldCostReconciliationRequired` while any such held costs remain. It does not silently
report all exports complete.

## Completing an attempt

Only a nonempty provider receipt permits `synced`: the ERPNext Journal Entry name or the
Odoo analytic-line record ID. The cost status, receipt and successful attempt result
commit in one local transaction. A successful HTTP status without a receipt, transport
failure, cancellation or process loss leaves the durable hold. If the receipt transaction
rolls back after remote acceptance, the hold still exists and prevents automatic replay.

Missing provider account configuration raises `NotImplementedError` **before the send**.
Only this pre-send contract permits the bridge to mark the attempt `not_sent`, restore
`pending` and retry after configuration is corrected. A disabled provider never marks a
cost exported. A plain `True` response is not a receipt.

## Reconciling an uncertain outcome

An authorized operator must inspect the selected provider and the matching attempt before
changing local state. Stop the relevant exporter while resolving an in-flight attempt.
Use the ledger identity, operation ID, amount/date and provider records to establish what
actually happened; a timeout or absence of a local receipt alone is not evidence that no
entry exists.

- If a matching provider entry exists, record its real receipt and resolve the attempt and
  cost together. Do not send the cost again.
- Only after establishing that no external entry was created may the attempt be resolved
  as not sent and the cost returned to pending together.
- If the result cannot be established, retain `reconciliation_required` and the hold.

There is no automatic provider lookup or authorized reconciliation endpoint in this change.
Manual resolution needs the deployment's controlled operational procedure; this document
does not grant database or financial-write authorization. Resetting the cost to `pending`
without resolving its outstanding intent is deliberately insufficient: the next run
restores the hold before making any provider call. Changing the selected provider also
does not clear an outstanding attempt.

## Evidence boundary

[`tests_v9/test_erp_sync_recovery.py`](../../tests_v9/test_erp_sync_recovery.py) separates
committed local state from pending transaction changes and from a persistent external ERP
fake. It covers worker/response/commit loss after acceptance, failure before intent commit,
restart, overlapping runs and missing receipts. These tests make no financial writes and
do not establish live PostgreSQL/RLS, ERP acceptance or provider-side exactly-once behavior.
