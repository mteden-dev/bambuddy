import type { PrintQueueItem } from '../api/client';
import { translateWaitingReason } from './serverMessages';

type T = (key: string, options?: Record<string, unknown>) => string;

/** Why a waiting job will not start by itself: it waits for someone to press Start. */
export interface QueueHold {
  /** Held by a problem the scheduler found (the spool is short, a filament is not loaded), not staged on purpose. */
  problem: boolean;
  text: string;
}

/**
 * Fork: the reason a filament hold reads once its spool is loaded on a printer
 * that could start the job now (print_scheduler ``_FILAMENT_LOADED_REASON``).
 * Nothing is missing any more: the job waits for Start only.
 */
const FILAMENT_LOADED = 'Filament loaded — press Start';

/**
 * Fork: a pending job with manual start never starts by itself. The scheduler
 * turns it on when the assigned spool is too short (``filament_short``) or the
 * printer has no slot with a filament the file needs (a ``waiting_reason``);
 * otherwise it was staged on purpose. Null for a job that will start.
 */
export function queueHold(
  item: Pick<PrintQueueItem, 'status' | 'manual_start' | 'filament_short' | 'waiting_reason'>,
  t: T,
): QueueHold | null {
  if (item.status !== 'pending' || !item.manual_start) return null;
  if (item.filament_short) return { problem: true, text: t('queue.filamentShort.rowBadge') };
  if (item.waiting_reason === FILAMENT_LOADED) {
    return { problem: false, text: translateWaitingReason(item.waiting_reason, t) };
  }
  if (item.waiting_reason) return { problem: true, text: translateWaitingReason(item.waiting_reason, t) };
  return { problem: false, text: t('queue.hold.staged') };
}

/**
 * Fork: the filament a job that will start by itself still needs loaded, in
 * the user's language, or null. The scheduler adds it to the reason of the job
 * next in line on a printer that is printing or waiting for its plate: a spool
 * not loaded ("Busy: 003 | Needs PETG #408002") or one too light for the plate
 * ("… | Short of filament: PETG #408002 (112 g needed, 83 g left)"), so the
 * spool goes in before its turn.
 */
export function filamentToLoad(
  item: Pick<PrintQueueItem, 'status' | 'manual_start' | 'waiting_reason'>,
  t: T,
): string | null {
  if (item.status !== 'pending' || item.manual_start || !item.waiting_reason) return null;
  const clause = item.waiting_reason
    .split(' | ')
    .map((part) => part.trim())
    .find((part) => part.startsWith('Needs ') || part.startsWith('Short of filament: '));
  return clause ? translateWaitingReason(clause, t) : null;
}
