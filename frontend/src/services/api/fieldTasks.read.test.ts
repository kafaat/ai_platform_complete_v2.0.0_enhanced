import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from './client';
import { getFieldTasks, readTaskPage } from './fieldTasks';

afterEach(() => vi.restoreAllMocks());

it.each([null, {}, { tasks: null }, { tasks: [null] }, { degraded: true, tasks: [] }])(
  'rejects unavailable task lists instead of returning zero for %j', body => {
    expect(() => readTaskPage(body)).toThrow();
  },
);
it('separates a confirmed zero from a truncated count', () => {
  expect(readTaskPage({ tasks: [] })).toMatchObject({ items: [], truncated: false });
  expect(readTaskPage({ items: [], total: 3 })).toMatchObject({ items: [], truncated: true });
});
it('refuses other fields and partial lists in the operations tab', async () => {
  vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ data: { tasks: [{ field_id: 'other', status: 'pending' }] } })
    .mockResolvedValueOnce({ data: { tasks: [], next_cursor: '2' } });
  await expect(getFieldTasks('here')).rejects.toThrow('mismatched');
  await expect(getFieldTasks('here')).rejects.toThrow('Incomplete');
});

it('rejects ambiguous lists and task rows missing their field or status', () => {
  for (const tasks of [[{}], [{ field_id: 'field' }], [{ status: 'pending' }]]) {
    expect(() => readTaskPage({tasks})).toThrow('Invalid task row');
  }
  expect(() => readTaskPage({tasks: [], items: []})).toThrow();
  expect(readTaskPage({tasks: [], has_more: true}).truncated).toBe(true);
  expect(readTaskPage({tasks: [], next_offset: 10}).truncated).toBe(true);
});
