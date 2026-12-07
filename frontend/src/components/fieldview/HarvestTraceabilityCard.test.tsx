import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import HarvestTraceabilityCard from './HarvestTraceabilityCard';
import type { HarvestLotSummary, InputLedger, LotTraceability } from '../../lib/fieldHarvestTraceability';

const mocks = vi.hoisted(() => ({
  identity: vi.fn(),
  lots: vi.fn(),
  ledger: vi.fn(),
  trace: vi.fn(),
}));
vi.mock('../../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: mocks.identity }));
vi.mock('../../hooks/useApi', () => ({
  useHarvestLots: mocks.lots,
  useFieldInputTraceability: mocks.ledger,
  useLotTraceability: mocks.trace,
}));

const lot = (id = 'lot-a', field = 'field-a', season: string | null = 's1'): HarvestLotSummary => ({
  harvest_lot_id: id, field_id: field, season_id: season, crop: 'wheat', status: 'stored',
});
const detail = (id = 'lot-a', field = 'field-a', season: string | null = 's1'): LotTraceability => ({
  harvest_lot: lot(id, field, season),
  origin: { field_id: field },
  custody_chain: [],
  chain: { complete: true, started_at_harvest: true, reached_market: true, event_count: 2 },
});
const session = ['tenant-a', 17, 'owner', 1];
beforeEach(() => {
  vi.resetAllMocks();
  mocks.identity.mockReturnValue(session);
  mocks.lots.mockReturnValue({ data: [lot()] });
  mocks.ledger.mockReturnValue({});
  mocks.trace.mockReturnValue({ data: detail() });
});
afterEach(cleanup);

function select() {
  fireEvent.click(screen.getByRole('button', { name: /wheat/ }));
  expect(mocks.trace).toHaveBeenLastCalledWith('lot-a');
  expect(screen.getByText('كاملة: من الحصاد إلى السوق')).toBeTruthy();
}

it('does not request or show the previous lot when the field changes', () => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  select();
  mocks.lots.mockReturnValue({ data: [lot('lot-b', 'field-b')] });
  view.rerender(<HarvestTraceabilityCard fieldId="field-b" seasonId="s1" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
  expect(screen.queryByText('كاملة: من الحصاد إلى السوق')).toBeNull();
  mocks.lots.mockReturnValue({ data: [lot()] });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
});

it.each([
  ['tenant', ['tenant-b', 17, 'owner', 1]],
  ['account', ['tenant-a', 18, 'owner', 1]],
  ['login', ['tenant-a', 17, 'owner', 2]],
])('clears selection on %s change even when lot IDs collide', (_name, identity) => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  select();
  mocks.identity.mockReturnValue(identity);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
  expect(screen.queryByText('كاملة: من الحصاد إلى السوق')).toBeNull();
});

it('clears selection on season change and disable/re-enable', () => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  select();
  mocks.lots.mockReturnValue({ data: [lot("lot-a", "field-a", "s2")] });
  mocks.trace.mockReturnValue({ data: detail("lot-a", "field-a", "s2") });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s2" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
  select();
  const calls = mocks.trace.mock.calls.length;
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s2" enabled={false} />);
  expect(mocks.trace).toHaveBeenCalledTimes(calls);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s2" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
});

it('withholds custody after logout and does not restore selection on login', () => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" />);
  select();
  const calls = mocks.trace.mock.calls.length;
  mocks.identity.mockReturnValue(null);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(mocks.trace).toHaveBeenCalledTimes(calls);
  expect(screen.queryByTestId('harvest-traceability')).toBeNull();
  mocks.identity.mockReturnValue(session);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
});

it.each([
  { data: [] },
  { data: [lot('lot-a', 'field-b')] },
  { data: [lot()], isError: true },
  { data: [lot()], isPlaceholderData: true },
])('withholds custody when the current lot list is not authoritative: %j', result => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" />);
  select();
  mocks.lots.mockReturnValue(result);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(mocks.trace).toHaveBeenLastCalledWith(null);
  expect(screen.queryByText('كاملة: من الحصاد إلى السوق')).toBeNull();
});

it.each([
  { data: detail('lot-b') },
  { data: detail('lot-a', 'field-b') },
  { data: detail(), isError: true },
  { data: detail(), isPlaceholderData: true },
])('does not display stale or mismatched custody detail: %j', result => {
  const view = render(<HarvestTraceabilityCard fieldId="field-a" />);
  select();
  mocks.trace.mockReturnValue(result);
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(screen.queryByText('كاملة: من الحصاد إلى السوق')).toBeNull();
});

const inputLedger = (field = 'field-a', season: string | null = 's1'): InputLedger => ({
  field_id: field, season_id: season, state: 'partial',
  by_input_type: { fertilizer: { count: 1, cost: 7500, n_with_cost: 1 } },
  total_cost: 7500, cost_coverage: 1, currency: 'YER',
});

it.each([
  { data: inputLedger('field-b') },
  { data: inputLedger('field-a', 's2') },
  { data: inputLedger('field-a', null) },
  { data: inputLedger(), isError: true },
  { data: inputLedger(), isPlaceholderData: true },
])('withholds costs from an invalid owner ledger: %j', result => {
  mocks.ledger.mockReturnValue(result);
  render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.queryByText('كلفة المدخلات:')).toBeNull();
  expect(screen.getByText('دليل دفتر المدخلات غير متاح للنطاق الحالي.')).toBeTruthy();
});

it('renders only the current owner ledger when the season changes', () => {
  mocks.ledger.mockReturnValue({ data: inputLedger() });
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.getByText('كلفة المدخلات:')).toBeTruthy();
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s2" />);
  expect(screen.queryByText('كلفة المدخلات:')).toBeNull();
  mocks.ledger.mockReturnValue({ data: inputLedger('field-a', 's2') });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s2" />);
  expect(screen.getByText('كلفة المدخلات:')).toBeTruthy();
});

it.each([
  { data: { ...inputLedger('field-a', 's2'), state: 'no_inputs', reason_ar: 'empty marker' } },
  { data: { ...inputLedger(), state: 'no_inputs', reason_ar: 'empty marker' }, isError: true },
  { data: { ...inputLedger(), state: 'no_inputs', reason_ar: 'empty marker' }, isPlaceholderData: true },
])('does not present invalid empty evidence as authoritative: %j', result => {
  mocks.ledger.mockReturnValue(result);
  render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.queryByText('empty marker')).toBeNull();
  expect(screen.getByText('دليل دفتر المدخلات غير متاح للنطاق الحالي.')).toBeTruthy();
});

it('shows authoritative empty evidence and field-wide ledger only in their requested scope', () => {
  mocks.ledger.mockReturnValue({ data: { ...inputLedger(), state: 'no_inputs', reason_ar: 'empty marker' } });
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.getByText('empty marker')).toBeTruthy();
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(screen.queryByText('empty marker')).toBeNull();
  mocks.ledger.mockReturnValue({ data: inputLedger('field-a', null) });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(screen.getByText('كلفة المدخلات:')).toBeTruthy();
});

it('requests the selected season at the owner and refuses mixed or unscoped lots', () => {
  mocks.lots.mockReturnValue({ data: [lot(), lot('other', 'field-a', 's2')] });
  const view = render(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(mocks.lots).toHaveBeenLastCalledWith('field-a', true, 's1');
  expect(screen.queryByRole('button', { name: /wheat/ })).toBeNull();
  expect(screen.getByText('دليل دفعات الحصاد غير متاح للنطاق الحالي.')).toBeTruthy();
  mocks.lots.mockReturnValue({ data: [lot('unbound', 'field-a', null)] });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.queryByRole('button', { name: /wheat/ })).toBeNull();
  mocks.lots.mockReturnValue({ data: [lot()] });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  select();
  mocks.trace.mockReturnValue({ data: detail('lot-a', 'field-a', 's2') });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" seasonId="s1" />);
  expect(screen.queryByText('كاملة: من الحصاد إلى السوق')).toBeNull();
});

it('distinguishes an unavailable owner response from an authoritative empty page', () => {
  mocks.lots.mockReturnValue({ isError: true });
  const view = render(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(screen.getByText('دليل دفعات الحصاد غير متاح للنطاق الحالي.')).toBeTruthy();
  expect(screen.queryByText('لا دفعات حصاد مسجّلة للنطاق الحالي.')).toBeNull();
  mocks.lots.mockReturnValue({ data: [] });
  view.rerender(<HarvestTraceabilityCard fieldId="field-a" />);
  expect(screen.getByText('لا دفعات حصاد مسجّلة للنطاق الحالي.')).toBeTruthy();
});
