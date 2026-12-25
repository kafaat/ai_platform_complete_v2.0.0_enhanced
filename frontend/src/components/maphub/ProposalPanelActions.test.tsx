// F-U02: a proposal card offers an action only when its handler exists; without one the
// control is absent (not a disabled button) and the card says nothing was saved.
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { FieldBoundaryProposalPanel } from './FieldBoundaryProposalPanel';
import { ProductivityZonesPanel } from './ProductivityZonesPanel';
import { VraPrescriptionPanel } from './VraPrescriptionPanel';

const NOT_SAVED = 'لم يُحفظ المقترح أو يُعتمد';
const proposals = [{ confidence: 0.6, area_ha: 2, method: 'deterministic_bbox_fallback' }];
const zones = [{ zone_id: 'z1', productivity_class: 'high' }];
const prescription = { product_type: 'fertilizer' };

describe('FieldBoundaryProposalPanel actions', () => {
  it('renders no action and reports not-saved when no handler is given', () => {
    render(<FieldBoundaryProposalPanel proposals={proposals} />);
    for (const id of ['field-boundary-accept', 'field-boundary-edit', 'field-boundary-reject']) {
      expect(screen.queryByTestId(id), id).toBeNull();
    }
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.getByRole('status').textContent).toContain(NOT_SAVED);
  });

  it('renders only the action whose handler exists, and calls it on click only', () => {
    const accept = vi.fn();
    render(<FieldBoundaryProposalPanel proposals={proposals} onAccept={accept} />);
    expect(screen.queryByTestId('field-boundary-edit')).toBeNull();
    expect(screen.queryByTestId('field-boundary-reject')).toBeNull();
    expect(accept).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('field-boundary-accept'));
    expect(accept).toHaveBeenCalledTimes(1);
    expect(accept).toHaveBeenCalledWith(proposals[0]);
  });

  it('drops the unavailable-actions notice once every handler exists', () => {
    render(<FieldBoundaryProposalPanel proposals={proposals} onAccept={vi.fn()} onEdit={vi.fn()} onReject={vi.fn()} />);
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getAllByRole('button')).toHaveLength(3);
  });
});

describe('ProductivityZonesPanel actions', () => {
  it('renders no action and reports not-saved when no handler is given', () => {
    render(<ProductivityZonesPanel zones={zones} />);
    for (const id of ['productivity-zones-accept', 'productivity-zones-soil-sampling', 'productivity-zones-reject']) {
      expect(screen.queryByTestId(id), id).toBeNull();
    }
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.getByRole('status').textContent).toContain(NOT_SAVED);
  });

  it('renders only the action whose handler exists, and calls it on click only', () => {
    const plan = vi.fn();
    render(<ProductivityZonesPanel zones={zones} onPlanSoilSampling={plan} />);
    expect(screen.queryByTestId('productivity-zones-accept')).toBeNull();
    expect(screen.queryByTestId('productivity-zones-reject')).toBeNull();
    expect(plan).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('productivity-zones-soil-sampling'));
    expect(plan).toHaveBeenCalledWith(zones);
  });
});

describe('VraPrescriptionPanel actions', () => {
  it('renders no approve / refine / reject and reports not-saved when no handler is given', () => {
    render(<VraPrescriptionPanel prescription={prescription} zones={zones} />);
    for (const id of ['vra-approve', 'vra-refine', 'vra-reject']) {
      expect(screen.queryByTestId(id), id).toBeNull();
    }
    expect(screen.getByRole('status').textContent).toContain(NOT_SAVED);
  });

  it('keeps machine export disabled even when approval is offered', () => {
    const approve = vi.fn();
    render(<VraPrescriptionPanel prescription={prescription} zones={zones} onApprove={approve} />);
    expect(screen.getByTestId('vra-export-disabled')).toBeDisabled();
    expect(approve).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('vra-approve'));
    expect(approve).toHaveBeenCalledWith(prescription, zones);
    expect(screen.queryByTestId('vra-refine')).toBeNull();
    expect(screen.queryByTestId('vra-reject')).toBeNull();
  });
});

describe('VraPrescriptionPanel rate origin', () => {
  const statement = 'المعدل الأساسي 120 kg_ha مأخوذ من الطلب. لم تحسبه نتيجة المختبر ولم تتحقق منه المنصة.';
  const lab = { result_id: 'r1', analyte: 'phosphorus_mg_kg', value: 80, unit: 'mg/kg', method_code: 'olsen', sampled_on: '2026-11-24' };
  const full = {
    product_type: 'fertilizer', product_ref: 'TSP 0-46-0', nutrient: 'P2O5', product_grade_pct: 46,
    base_rate: 120, unit: 'kg_ha',
    base_rate_basis: { source: 'request_base_rate', calculated_from_laboratory: false, statement_ar: statement },
  };

  it('shows the base rate, product, lab value and that the lab did not calculate the rate', () => {
    render(<VraPrescriptionPanel zones={zones} prescription={{ ...full, laboratory_basis: { results: [lab] } }} />);
    expect(screen.getByTestId('vra-base-rate').textContent).toContain('120 kg_ha');
    expect(screen.getByTestId('vra-product').textContent).toContain('TSP 0-46-0 · P2O5 46٪');
    expect(screen.getByTestId('vra-rate-origin').textContent).toContain(statement);
    const shown = screen.getByTestId('vra-lab-result').textContent;
    for (const part of ['الفوسفور 80 mg/kg', 'olsen', '2026-11-24']) expect(shown).toContain(part);
  });

  it('shows a result that speaks against the dose, and leaves out other analytes', () => {
    render(<VraPrescriptionPanel zones={zones} prescription={{ ...full, laboratory_basis: { results: [], not_eligible: [
      { ...lab, reason: 'phosphorus_not_deficient' },
      { result_id: 'r2', analyte: 'clay_pct', reason: 'analyte_not_relevant_to_product' },
    ] } }} />);
    expect(screen.getAllByTestId('vra-lab-result')).toHaveLength(1);
    expect(screen.getByTestId('vra-lab-result').textContent).toContain('الفوسفور غير ناقص');
  });

  it('says that the soil is not acid, and names the zone of each result', () => {
    const ph = { result_id: 'r3', analyte: 'ph', value: 8.5, unit: '1', method_code: 'water', zone_id: 'z-7', reason: 'ph_not_acid' };
    render(<VraPrescriptionPanel zones={zones} prescription={{ ...full, laboratory_basis: { results: [{ ...lab, zone_id: 'z-9' }], not_eligible: [ph] } }} />);
    const [used, against] = screen.getAllByTestId('vra-lab-result').map((el) => el.textContent);
    expect(used).toContain('المنطقة: z-9');
    expect(against).toContain('المنطقة: z-7');
    expect(against).toContain('التربة غير حامضية؛ لا يُضاف الجير');
  });

  it('hides none of the warnings', () => {
    render(<VraPrescriptionPanel zones={zones} prescription={full} warnings={['w1', 'w2', 'w3', 'w4']} />);
    expect(screen.getByTestId('vra-warning-box').textContent).toContain('w4');
    expect(screen.getByTestId('vra-rate-origin').textContent).toContain('لا نتيجة مختبر');
  });
});
