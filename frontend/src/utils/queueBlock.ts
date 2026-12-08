import type { PrinterQueueBlock } from '../api/client';

/**
 * Fork: helpers for a printer the queue cannot send files to (services/queue_blocks),
 * shared by its banner, the printer card's ring and the queue rows.
 */

const FAILURES = new Set(['timeout', 'storage', 'auth', 'sessions', 'handshake', 'cooloff', 'network']);

/** The i18n leaf under printers.queueBlock.failure for a refusal. */
export function queueBlockFailure(failure: string | null): string {
  return failure != null && FAILURES.has(failure) ? failure : 'other';
}

/** What the user can do about each refusal (the scheduler's own advice). */
export function queueBlockAdvice(failure: string | null): 'restart' | 'storage' | 'auth' | 'wait' {
  if (failure === 'storage') return 'storage';
  if (failure === 'auth') return 'auth';
  if (failure === 'handshake' || failure === 'cooloff') return 'wait';
  return 'restart';
}

/** A time today as a clock, another day with its date. */
export function queueBlockWhen(iso: string, language: string): string {
  const date = new Date(iso);
  const today = date.toDateString() === new Date().toDateString();
  return today
    ? date.toLocaleTimeString(language, { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleString(language, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

/** The block's red (needs someone) or amber (clears by itself so far) tone. */
export function queueBlockTone(block: Pick<PrinterQueueBlock, 'needs_action'>): string {
  return block.needs_action
    ? 'bg-red-500/10 border-red-400/60 text-red-700 dark:text-red-300'
    : 'bg-amber-500/10 border-amber-400/60 text-amber-800 dark:text-amber-300';
}

/**
 * The frame a printer card wears while the queue cannot send to it. An outline
 * and the border's colour, not a ring: the card's own shadow (card-shadow) sets
 * box-shadow after Tailwind's ring and hid it.
 */
export function queueBlockRing(block: Pick<PrinterQueueBlock, 'needs_action'>): string {
  return block.needs_action
    ? 'outline-2 outline-red-500/80 !border-red-500/60'
    : 'outline-2 outline-amber-400/80 !border-amber-400/60';
}
