import { act, renderHook } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useFieldContextStore } from './useFieldContext';
import { useSelectedField } from './useSelectedField';

const options = ['a', 'b', 'c'].map(id => ({ id, name: id }));
vi.mock('./useFieldOptions', () => ({
  useFieldOptions: () => ({ options, isLoading: false, isError: false }),
}));

const open = (routeFieldId?: string) => renderHook(
  (props: { routeFieldId?: string }) => useSelectedField(props), { initialProps: { routeFieldId } });

beforeEach(() => { act(() => useFieldContextStore.getState().clearSelectedField()); });

it('opens the linked field, then lets the user leave it', () => {
  const { result } = open('b');
  expect(result.current.fieldId).toBe('b');
  act(() => result.current.setFieldId('c'));
  expect(result.current.fieldId).toBe('c');
  expect(useFieldContextStore.getState().selectedFieldId).toBe('c');
  act(() => result.current.setFieldId('b'));
  expect(result.current.fieldId).toBe('b');
});

it('follows a link to another field after a choice', () => {
  const { result, rerender } = open('b');
  act(() => result.current.setFieldId('c'));
  rerender({ routeFieldId: 'a' });
  expect(result.current.fieldId).toBe('a');
  act(() => result.current.setFieldId('c'));
  rerender({ routeFieldId: 'b' });
  expect(result.current.fieldId).toBe('b');
});

it('keeps the stored choice where there is no link', () => {
  const { result } = open();
  act(() => result.current.setFieldId('c'));
  expect(result.current.fieldId).toBe('c');
  expect(open().result.current.fieldId).toBe('c');
});
