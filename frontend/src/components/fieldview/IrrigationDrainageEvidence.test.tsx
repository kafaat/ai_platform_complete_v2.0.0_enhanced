import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import IrrigationDrainageEvidence from './IrrigationDrainageEvidence';
import { readIrrigationDrainageEvidence } from '../../lib/irrigationDecisionAids';

afterEach(cleanup);
it('renders the exact owner assessment with missing diagnostics rather than implying local approval', () => {
  const owner = { source: 'soil-service', tenant_id: 'tenant-a', field_id: 'pivot-south',
    assessment_id: 'dap-south', assessment_version: 'p3-v1', generated_at: '2026-12-09T00:00:00Z',
    geometry_hash: 'synthetic-south', risk: null, drainage_need: 'monitor', limitations: ['ksat_unknown'] };
  const envelope = { field_id: owner.field_id, drainage_assessment: owner, evidence_ids: ['soil-service:drainage-assessment:dap-south'] };
  const evidence = readIrrigationDrainageEvidence(envelope, owner.tenant_id, owner.field_id);
  expect(evidence).not.toBeNull();
  const { rerender } = render(<IrrigationDrainageEvidence assessment={evidence ?? undefined} />);
  expect(screen.getByText('dap-south')).toBeTruthy();
  expect(screen.getByText('p3-v1')).toBeTruthy();
  expect(screen.getByText(/ksat_unknown/)).toBeTruthy();
  expect(screen.getByText(/مؤشر الغدق: غير معروف/)).toBeTruthy();
  expect(screen.getByText(/ليس اعتمادًا محليًا/)).toBeTruthy();
  rerender(<IrrigationDrainageEvidence assessment={undefined} />);
  expect(screen.queryByText('dap-south')).toBeNull();
  expect(screen.getByText(/لا يوجد مرجع صرف متحقق/)).toBeTruthy();
});
