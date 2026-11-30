/**
 * Fork: a printer's print hours as copied from its own counter
 * (components/PrinterHoursDialog, backend services/printer_hours).
 */
import { parseUTCDate } from './date';

const MAX_HOURS = 1_000_000;

/** Hours Bambuddy has counted since the total was last set, or null while it never was. */
export function hoursSinceSet(total: number, setTotal: number | null | undefined): number | null {
  if (setTotal == null || !Number.isFinite(setTotal)) return null;
  return Math.max(0, total - setTotal);
}

/** Day and month of a server date, as the user's language writes them ("30.11"). */
export function hoursSetDay(value: string | null | undefined, language: string): string | null {
  const date = parseUTCDate(value);
  return date && !Number.isNaN(date.getTime())
    ? date.toLocaleDateString(language, { day: 'numeric', month: 'numeric' })
    : null;
}

/** What was typed, as hours: a comma works as the decimal point; null when it is no usable number. */
export function parseHours(text: string): number | null {
  const trimmed = text.trim().replace(',', '.');
  if (!/^\d+(\.\d+)?$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return Number.isFinite(value) && value <= MAX_HOURS ? value : null;
}
