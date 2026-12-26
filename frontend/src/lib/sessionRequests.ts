import { kongApi } from '../services/api';
import { assertInspectionSession, type InspectionScope } from './inspectionSession';

/** A read that counts only while the login that opened the view is still the current one. */
export async function sessionGet<T>(context: InspectionScope, path: string, signal: AbortSignal): Promise<T> {
  assertInspectionSession(context);
  const { data } = await kongApi.get<T>(path, { signal, expectedAuthScope: context.authScope });
  assertInspectionSession(context);
  return data;
}

export async function sessionPost<T>(context: InspectionScope, path: string, body: object): Promise<T> {
  assertInspectionSession(context);
  const { data } = await kongApi.post<T>(path, body, { expectedAuthScope: context.authScope });
  assertInspectionSession(context);
  return data;
}

/** The refusal's name, or undefined when it is not known whether anything was stored. */
export function refusalCode(error: unknown): string | undefined {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === 'string' ? detail : undefined;
}

/** Digits as an Arabic keyboard types them, read as the service reads numbers. */
export const western = (value: string) => value.trim()
  .replace(/[٠-٩]/g, digit => String(digit.charCodeAt(0) - 0x0660)).replace('٫', '.');
