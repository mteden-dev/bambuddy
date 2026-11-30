import type { QueueForecast, QueueForecastOnClear, QueueForecastVariant } from '../api/client';
import { parseUTCDate } from './date';

/**
 * What a printer card, the timeline and a job's details say a printer standing
 * with a finished plate starts once the plate is cleared (fork).
 *
 * GET /queue/forecast answers it per printer in `on_clear`: `item_id` is what
 * the printer starts once the waiting plates are cleared together, which the
 * forecast keeps first on the printer's lane and the card shows next;
 * `first_item_id` is what it starts instead when its plate alone is cleared
 * first, where that differs (a job the lanes have on another printer with a
 * plate waiting). Every surface goes by these answers.
 */

type OnClearForecast = Pick<QueueForecast, 'on_clear'> | null | undefined;

/** The on-clear answer for `printerId`, or null when it stands with no plate or takes nothing. */
export function onClearFor(forecast: OnClearForecast, printerId: number): QueueForecastOnClear | null {
  return forecast?.on_clear?.find((c) => c.printer_id === printerId) ?? null;
}

/** What `printerId` starts if its plate alone is cleared now: the job and its file. */
export function takesIfClearedNow(
  forecast: OnClearForecast,
  printerId: number,
): { itemId: number; variant: QueueForecastVariant | null } | null {
  const entry = onClearFor(forecast, printerId);
  if (!entry) return null;
  if (entry.first_item_id != null) return { itemId: entry.first_item_id, variant: entry.first_variant ?? null };
  return entry.item_id != null ? { itemId: entry.item_id, variant: entry.variant ?? null } : null;
}

/** The printers that start job `itemId` once their plate is cleared: together, or alone first. */
export function onClearPrintersOf(forecast: OnClearForecast, itemId: number): number[] {
  return (forecast?.on_clear ?? [])
    .filter((c) => c.item_id === itemId || c.first_item_id === itemId)
    .map((c) => c.printer_id);
}

/**
 * The job a printer card shows as next: the one the forecast keeps first on
 * its lane (what it starts once the waiting plates are cleared), when the card
 * lists it; else the first it lists that is not kept for another printer.
 */
export function nextQueueItemFor<T extends { id: number }>(
  items: T[] | undefined,
  forecast: OnClearForecast,
  printerId: number,
): T | undefined {
  if (!items?.length) return undefined;
  const entry = onClearFor(forecast, printerId);
  const own = entry?.item_id != null ? items.find((item) => item.id === entry.item_id) : undefined;
  if (own) return own;
  const keptElsewhere = new Set(
    (forecast?.on_clear ?? []).filter((c) => c.printer_id !== printerId && c.item_id != null).map((c) => c.item_id),
  );
  return items.find((item) => !keptElsewhere.has(item.id)) ?? items[0];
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
