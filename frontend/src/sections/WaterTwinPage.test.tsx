import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ simulate: vi.fn() }));
vi.mock('../services/api', async original => ({
  ...(await original<typeof import('../services/api')>()),
  simulateFieldWaterTwin: api.simulate,
}));
vi.mock('../hooks/useSelectedField', async () => {
  const { useState } = await import('react');
  return { useSelectedField: () => {
    const [fieldId, setFieldId] = useState('f1');
    return { options: [{ id: 'f1', name: 'f1' }, { id: 'f2', name: 'f2' }], isLoading: false, fieldId, setFieldId };
  } };
});

import WaterTwinPage from './WaterTwinPage';

const answer = {
  field_id: 'f1', scenario_type: 'scale', summary_ar: 'نتيجة الطلب الأول', comparisons: [],
  baseline: { states: [] }, scenario: { states: [] }, taw_mm: 15, raw_mm: 7, taw_source: 'dynamic_zr',
  taw_notes: ['ملاحظة السيناريو'],
  seed: { initial_depletion_mm: 15, initial_depletion_source: 'request', daily_etc_mm: 1, daily_etc_source: 'request', ledger_rows_used: 0 },
};
const derived = () => fireEvent.click(screen.getByRole('checkbox'));
const soil = (value: string) => fireEvent.change(screen.getByLabelText('قوام التربة للسيناريو'), { target: { value } });
const run = () => fireEvent.click(screen.getByRole('button', { name: /حاكِ/ }));

describe('a water twin answer belongs to the scenario it was asked for', () => {
  beforeEach(() => { api.simulate.mockReset().mockResolvedValue(answer); });
  afterEach(cleanup);

  it.each([
    ['another texture', () => soil('clay')],
    ['typed TAW', derived],
    ['another field', () => fireEvent.change(screen.getByLabelText('الحقل'), { target: { value: 'f2' } })],
  ])('goes with %s, and with a late answer too', async (_name, change) => {
    render(<MemoryRouter><WaterTwinPage /></MemoryRouter>);
    derived();
    soil('loam');
    run();
    expect(await screen.findByText('نتيجة الطلب الأول')).toBeInTheDocument();
    expect(screen.getByText('ملاحظة السيناريو')).toBeInTheDocument();

    let arrive: (value: typeof answer) => void = () => undefined;
    api.simulate.mockReturnValue(new Promise(resolve => { arrive = resolve; }));
    run();
    change();
    expect(screen.queryByText('نتيجة الطلب الأول')).not.toBeInTheDocument();
    await act(async () => { arrive({ ...answer, summary_ar: 'جواب متأخر' }); });
    expect(screen.queryByText('جواب متأخر')).not.toBeInTheDocument();
  });

  it('does not carry the texture of one field to another', async () => {
    render(<MemoryRouter><WaterTwinPage /></MemoryRouter>);
    derived();
    soil('loam');
    fireEvent.change(screen.getByLabelText('الحقل'), { target: { value: 'f2' } });
    expect(screen.getByLabelText('قوام التربة للسيناريو')).toHaveValue('');
    run();
    expect(await screen.findByRole('alert')).toHaveTextContent('اختر قوام التربة');
    expect(api.simulate).not.toHaveBeenCalled();
  });
});
