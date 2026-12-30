import FieldWorkspacePriorityPanel from '../FieldWorkspacePriorityPanel';

export function PriorityQueuePanel({ fieldId }: { fieldId?: string | null }) {
  if (!fieldId) return null;
  return (
    <aside data-testid="maphub-priority-queue-panel" data-sahool-region="operational-priority-queue" className="mb-3">
      <FieldWorkspacePriorityPanel fieldId={fieldId} />
    </aside>
  );
}
