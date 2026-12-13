import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api';
import TasksPage from './TasksPage';

afterEach(() => vi.restoreAllMocks());

const ALL = Array.from({ length: 120 }, (_, i) => ({
  task_id: `task-${String(i + 1).padStart(3, '0')}`,
  field_id: 'field-one',
  task_type: 'scouting',
  // The only in_progress task is the last row: beyond the first two pages.
  status: i === 119 ? 'in_progress' : 'pending',
}));

function serve() {
  return vi.spyOn(kongApi, 'get').mockImplementation(async (_path, config) => {
    const params = (config as { params: Record<string, string | number> }).params;
    const limit = Number(params.limit);
    const offset = Number(params.offset);
    const matching = params.status ? ALL.filter(t => t.status === params.status) : ALL;
    const next = offset + limit < matching.length ? String(offset + limit) : null;
    return {
      data: {
        tasks: matching.slice(offset, offset + limit),
        total: matching.length,
        limit,
        next_cursor: next,
        status_counts: { pending: 119, in_progress: 1 },
      },
    };
  });
}

function visit() {
  useAuthStore.setState({ tenantId: 'paging-test', user: { role: 'owner', email: 'owner@example.test' } });
  const get = serve();
  render(<QueryClientProvider client={new QueryClient()}><TasksPage /></QueryClientProvider>);
  return get;
}

it('requests one bounded page and shows whole-list counts, not page counts', async () => {
  const get = visit();
  await screen.findByText('task-001');
  expect(get).toHaveBeenCalledTimes(1);
  expect(get.mock.calls[0][1]).toMatchObject({ params: { limit: 50, offset: 0 } });
  expect(screen.queryByText('task-051')).not.toBeInTheDocument();
  expect(screen.getByTestId('tasks-page-progress')).toHaveTextContent('معروض 50 من 120 مهمة');
  // 120 comes from status_counts; only 50 rows are loaded.
  expect(screen.getByText('الكل', { selector: 'button' })).toHaveTextContent('120');
});

it('fetches the next page only when asked', async () => {
  const get = visit();
  await screen.findByText('task-001');
  fireEvent.click(screen.getByText('تحميل المزيد', { selector: 'button' }));
  await screen.findByText('task-051');
  expect(get).toHaveBeenCalledTimes(2);
  expect(get.mock.calls[1][1]).toMatchObject({ params: { limit: 50, offset: 50 } });
  expect(screen.queryByText('task-101')).not.toBeInTheDocument();
});

it('a status filter is sent to the server and reaches a task beyond the first page', async () => {
  const get = visit();
  await screen.findByText('task-001');
  expect(screen.queryByText('task-120')).not.toBeInTheDocument();
  // The in_progress filter is the only status button whose whole-list badge is exactly 1.
  const inProgress = screen.getByText('1', { selector: 'button span' }).closest('button');
  expect(inProgress).toBeDefined();
  fireEvent.click(inProgress!);
  await screen.findByText('task-120');
  await waitFor(() => expect(get.mock.calls[get.mock.calls.length - 1][1]).toMatchObject({
    params: { limit: 50, offset: 0, status: 'in_progress' },
  }));
  expect(screen.queryByText('تحميل المزيد', { selector: 'button' })).not.toBeInTheDocument();
});

it('starting a task under the pending filter does not skip a task on the next page', async () => {
  // Review R-P02: the start was applied locally only, so the server list shrank by one while
  // the next offset stayed 50 and the task now sitting at offset 49 was never shown.
  useAuthStore.setState({ tenantId: 'paging-start', user: { role: 'owner', email: 'owner@example.test' } });
  const rows = ALL.map(t => ({ ...t }));
  vi.spyOn(kongApi, 'get').mockImplementation(async (_path, config) => {
    const params = (config as { params: Record<string, string | number> }).params;
    const limit = Number(params.limit);
    const offset = Number(params.offset);
    const matching = params.status ? rows.filter(t => t.status === params.status) : rows;
    const count = (status: string) => rows.filter(t => t.status === status).length;
    return {
      data: {
        tasks: matching.slice(offset, offset + limit),
        total: matching.length,
        limit,
        next_cursor: offset + limit < matching.length ? String(offset + limit) : null,
        status_counts: { pending: count('pending'), in_progress: count('in_progress') },
      },
    };
  });
  vi.spyOn(kongApi, 'patch').mockImplementation(async (path, body) => {
    const row = rows.find(t => path.endsWith(`/${t.task_id}`));
    row!.status = (body as { status: string }).status;
    return { data: row };
  });
  render(<QueryClientProvider client={new QueryClient()}><TasksPage /></QueryClientProvider>);
  await screen.findByText('task-001');
  const pending = screen.getByText('119', { selector: 'button span' }).closest('button');
  fireEvent.click(pending!);
  await waitFor(() => expect(screen.getByTestId('tasks-page-progress')).toHaveTextContent('من 119'));

  fireEvent.click(screen.getAllByText('بدء', { selector: 'button' })[0]);
  await waitFor(() => expect(screen.getByTestId('tasks-page-progress')).toHaveTextContent('من 118'));
  expect(screen.queryByText('task-001')).not.toBeInTheDocument();

  fireEvent.click(screen.getByText('تحميل المزيد', { selector: 'button' }));
  await waitFor(() => expect(screen.getByTestId('tasks-page-progress')).toHaveTextContent('معروض 100 من 118'));
  fireEvent.click(screen.getByText('تحميل المزيد', { selector: 'button' }));
  await waitFor(() => expect(screen.queryByTestId('tasks-page-progress')).not.toBeInTheDocument());
  const stillPending = rows.filter(t => t.status === 'pending').map(t => t.task_id);
  const visibleIds = screen.getAllByText(/^task-\d{3}$/, { selector: 'code' }).map(id => id.textContent);
  expect(stillPending).toHaveLength(118);
  expect(visibleIds).toEqual(stillPending);
  expect(screen.queryByText('تحميل المزيد', { selector: 'button' })).not.toBeInTheDocument();
}, 30_000);
