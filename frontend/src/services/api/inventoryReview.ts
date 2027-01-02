import { getAuthScope } from '../../lib/authStorage';
import { kongApi } from './client';

export interface InventoryBatchReview {
  production_date: string | null;
  item_id: string;
  batch_id: string;
  name: string;
  hold_revision: number;
  on_hold: boolean;
  lab_report_count: number;
  lab_release_invalidated: boolean;
  recalled: boolean;
}

export interface InventoryLabEvidence {
  sample_id: string;
  laboratory: string;
  doc_id: string;
  version: number;
  sampled_on: string;
  reported_on: string;
  result: 'pass' | 'fail' | 'inconclusive';
}

export type BatchDecision =
  | { action: 'record_lab'; lab_evidence: InventoryLabEvidence }
  | { action: 'hold' | 'release' | 'recall' };

export async function getBatchReview(batchId: string, expectedAuthScope: string) {
  if (!expectedAuthScope || expectedAuthScope !== getAuthScope()) throw new Error('Inventory session unavailable');
  const { data } = await kongApi.get<InventoryBatchReview[]>('/api/v1/inventory/expiring', {
    params: { batch_id: batchId }, expectedAuthScope,
  });
  // Older servers can ignore batch_id and return the expiry feed.
  const row = Array.isArray(data) && data.length === 1 ? data[0] : null;
  if (getAuthScope() !== expectedAuthScope || !row || row.batch_id !== batchId ||
      typeof row.item_id !== 'string' || !/^[a-zA-Z0-9_-]+$/.test(row.item_id) ||
      typeof row.name !== 'string' || !row.name.trim() ||
      (row.production_date !== null && (typeof row.production_date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(row.production_date))) ||
      !Number.isSafeInteger(row.hold_revision) || row.hold_revision < 0 || !Number.isSafeInteger(row.hold_revision + 1) ||
      !Number.isSafeInteger(row.lab_report_count) || row.lab_report_count < 0 ||
      typeof row.on_hold !== 'boolean' || typeof row.recalled !== 'boolean' ||
      typeof row.lab_release_invalidated !== 'boolean' ||
      (row.on_hold && row.hold_revision === 0) || (row.recalled && !row.on_hold) ||
      (row.lab_release_invalidated && (row.on_hold || row.lab_report_count === 0))) {
    throw new Error('Invalid inventory batch review');
  }
  return row;
}

export async function submitBatchDecision(
  batch: InventoryBatchReview, decision: BatchDecision, reason: string, key: string, expectedAuthScope: string,
) {
  if (!expectedAuthScope || getAuthScope() !== expectedAuthScope || batch.recalled) throw new Error('Review unavailable');
  const { data } = await kongApi.post<{
    item_id: string; batch_id: string; hold_revision: number; on_hold: boolean; recall_alert_id?: string;
  }>(
    `/api/v1/inventory/items/${encodeURIComponent(batch.item_id)}/batches`,
    { ...decision, reason, batch_id: batch.batch_id, expected_revision: batch.hold_revision },
    { headers: { 'Idempotency-Key': key }, expectedAuthScope },
  );
  if (getAuthScope() !== expectedAuthScope || data?.batch_id !== batch.batch_id || data.item_id !== batch.item_id ||
      data.hold_revision !== batch.hold_revision + 1 || data.on_hold !== (decision.action !== 'release') ||
      (decision.action === 'recall'
        ? typeof data.recall_alert_id !== 'string' || !data.recall_alert_id.trim()
        : data.recall_alert_id != null)) {
    throw new Error('Unexpected inventory decision receipt');
  }
  return data;
}
