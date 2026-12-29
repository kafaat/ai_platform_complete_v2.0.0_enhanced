import { asApiError } from '../services/api';

/** لماذا رُفض الطلب حين تكون قيمة NDVI المكتوبة خارج ما يمكن أن يكون، وإلّا لا شيء. */
export function ndviRefusal(error: unknown): string | undefined {
  const detail: unknown = asApiError(error)?.response?.data?.detail;
  return Array.isArray(detail) && detail.some(item => item?.loc?.includes('ndvi'))
    ? 'قيمة NDVI تكون بين 1- و1. اكتبها كسرًا، مثل 0.75.'
    : undefined;
}
