// The equipment API remains the sole writer and the database checks current owner approval.
// This client command is explicit, never execution authorization or a financial posting.
export type InspectionApproval = {
  version: number; digest: string; equipmentId: string; approvalRevision: number;
};
export type InspectionPlanReference = {
  field_id: string; task_id: string; evidence_version: number; digest: string; approval_revision: number;
};
export type InspectionPlanBody = { kind: 'repair'; status: 'planned'; inspection_reference: InspectionPlanReference };

type PlanIO = {
  assertCurrent: () => void;
  readApproval: () => Promise<InspectionApproval | null>;
  create: (body: InspectionPlanBody) => Promise<unknown>;
};

export async function planInspectionMaintenance(
  fieldId: string, taskId: string, approval: InspectionApproval, io: PlanIO,
): Promise<void> {
  io.assertCurrent();
  const validRevision = (n: number) => Number.isSafeInteger(n) && n > 0 && n <= 2147483647;
  if (!fieldId.trim() || fieldId.length > 50 ||
      !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(taskId) ||
      !/^[A-Za-z0-9_-]{1,50}$/.test(approval.equipmentId) ||
      !/^[0-9a-f]{64}$/.test(approval.digest) ||
      !validRevision(approval.version) || !validRevision(approval.approvalRevision)) {
    throw new Error('Invalid inspection plan reference');
  }
  const latest = await io.readApproval();
  io.assertCurrent();
  if (!latest || latest.equipmentId !== approval.equipmentId || latest.version !== approval.version ||
      latest.digest !== approval.digest || latest.approvalRevision !== approval.approvalRevision) {
    throw new Error('Inspection approval changed');
  }
  const reference = {field_id: fieldId, task_id: taskId, evidence_version: approval.version,
    digest: approval.digest, approval_revision: approval.approvalRevision};
  const result = await io.create({kind:'repair', status:'planned', inspection_reference:reference});
  io.assertCurrent();
  // The POST acknowledgment is not the owner readback. The caller must refetch the plan.
  if (!result || typeof result !== 'object') throw new Error('Invalid maintenance acknowledgment');
  const row = result as {maintenance_id?: unknown; inspection_reference?: unknown};
  const actual = row.inspection_reference;
  if (typeof row.maintenance_id !== 'string' || !row.maintenance_id.trim() ||
      !actual || typeof actual !== 'object' || Object.keys(actual).length !== Object.keys(reference).length ||
      !Object.entries(reference).every(([key, value]) => (actual as Record<string, unknown>)[key] === value)) {
    throw new Error('Maintenance acknowledgment reference mismatch');
  }
}
