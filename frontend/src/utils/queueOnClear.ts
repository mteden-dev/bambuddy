import type { QueueForecast, QueueForecastOnClear } from '../api/client';
import { parseUTCDate } from './date';

/**
 * What a printer card, the timeline and a job's details say a printer standing
 * with a finished plate starts once the plate is cleared (fork).
 *
 * The timeline's lanes go by when each plate is expected to be cleared, so an
 * "Any" job can sit on another printer's lane while this printer, its plate
 * cleared first, takes it: the scheduler gives a freed printer the first job in
 * the queue order that may run on it. GET /queue/forecast answers that per
 * printer in `on_clear`, and every surface goes by that one answer.
 */

/** The job `printerId` starts once its plate is cleared now, as the forecast has it. */
export function onClearFor(
  forecast: Pick<QueueForecast, 'on_clear'> | null | undefined,
  printerId: number,
): QueueForecastOnClear | null {
  return forecast?.on_clear?.find((c) => c.printer_id === printerId) ?? null;
}

/** The printers that start job `itemId` once their plate is cleared now. */
export function onClearPrintersOf(
  forecast: Pick<QueueForecast, 'on_clear'> | null | undefined,
  itemId: number,
): number[] {
  return (forecast?.on_clear ?? []).filter((c) => c.item_id === itemId).map((c) => c.printer_id);
}

/**
 * The job a printer card shows as next: the one the printer starts once its
 * plate is cleared now, when the forecast names one the card lists; else the
 * first the card lists (queue order, already filtered to what fits it).
 */
export function nextQueueItemFor<T extends { id: number }>(
  items: T[] | undefined,
  forecast: Pick<QueueForecast, 'on_clear'> | null | undefined,
  printerId: number,
): T | undefined {
  if (!items?.length) return undefined;
  const onClear = onClearFor(forecast, printerId);
  return (onClear && items.find((item) => item.id === onClear.item_id)) || items[0];
}

/** Where the timeline has a pending job: the printer and start of its placement, or null when off the lanes. */
export function timelinePlacementOf(
  forecast: Pick<QueueForecast, 'placements'> | null | undefined,
  itemId: number,
): { printerId: number; start: Date } | null {
  const placement = forecast?.placements.find((p) => p.item_id === itemId);
  const start = placement ? parseUTCDate(placement.start) : null;
  return placement && start ? { printerId: placement.printer_id, start } : null;
}
