// Mirrors the backend cap: ReservationCreate.dynamic_requests has max_length=50.
export const MAX_DYNAMIC_REQUESTS = 50;

export interface DynamicEntry {
  templateId: string;
  count: number;
}

/** A typed count as a whole number the backend takes, from 1 to `MAX_DYNAMIC_REQUESTS`. */
export function clampCount(raw: number): number {
  if (Number.isNaN(raw) || raw < 1) return 1;
  if (raw > MAX_DYNAMIC_REQUESTS) return MAX_DYNAMIC_REQUESTS;
  return Math.floor(raw);
}
