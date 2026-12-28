export const farmSelectorLabels: Record<string, string> = {
  soil_moisture: 'رطوبة التربة', absolute: 'الفرق المطلق بين الصورتين',
  drip: 'التنقيط', pivot: 'الري المحوري', flood: 'الغمر', sprinkler: 'الرش', subsurface: 'تحت السطحي',
  irrigation: 'الري', fertigation: 'التسميد مع الري', soil: 'التسميد', pesticides: 'الوقاية', other: 'العمليات العامة',
};

export type FarmCheck = {
  status: string; version: number; unit: string; value: Record<string, number>;
  selector?: string; threshold?: number; difference?: number; measured_pct?: number; delta?: number;
};

export type FarmChecksSnapshot = {
  status: string; field_id?: string; requires_review: boolean; checks?: Record<string, FarmCheck>;
};
