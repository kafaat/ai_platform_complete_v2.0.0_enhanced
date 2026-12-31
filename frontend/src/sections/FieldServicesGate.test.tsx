import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import FieldServicesGate from './FieldServicesGate';

const query = vi.hoisted(() => vi.fn());
vi.mock('../hooks/useFieldIntegrations', () => ({ useFieldIntegrations: query }));
vi.mock('./FieldServiceTools', () => ({ default: ({ fieldId }: { fieldId: string }) => <div>tools-{fieldId}</div> }));
afterEach(cleanup);

it.each([['A', false], ['B', true], ['A', undefined]])('hides tools for %s flag %s', (field_id, field_services) => {
  query.mockReturnValue({data:{field_id,links:{field_services}}});
  render(<FieldServicesGate fieldId="A" />);
  expect(screen.queryByRole('button')).toBeNull();
});

it('offers recovery after failure and drops tools on settings revocation', async () => {
  const refetch = vi.fn();
  const gate = <FieldServicesGate fieldId="A" />;
  query.mockReturnValue({isError:true,refetch});
  const view = render(gate);
  fireEvent.click(screen.getByRole('button'));
  expect(refetch).toHaveBeenCalledOnce();
  const show = (field_services: boolean) => {
    query.mockReturnValue({data:{field_id:'A', links:{field_services}}});
    view.rerender(<FieldServicesGate fieldId="A" />);
  };
  show(true);
  expect(screen.queryByText('tools-A')).toBeNull();
  fireEvent.click(screen.getByRole('button'));
  await screen.findByText('tools-A');
  show(false);
  expect(screen.queryByText('tools-A')).toBeNull();
  show(true);
  expect(screen.getByRole('button')).toHaveAttribute('aria-expanded', 'false');
  expect(screen.queryByText('tools-A')).toBeNull();
});
