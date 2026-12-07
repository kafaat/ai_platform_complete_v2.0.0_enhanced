import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import HarvestTraceabilityCard from './HarvestTraceabilityCard';
import type { HarvestLotSummary, LotTraceability } from '../../lib/fieldHarvestTraceability';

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

const lot = (id = 'lot-a', field = 'field-a'): HarvestLotSummary => ({
  harvest_lot_id: id, field_id: field, crop: 'wheat', status: 'stored',
});
const detail = (id = 'lot-a', field = 'field-a'): LotTraceability => ({
  harvest_lot: lot(id, field),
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
