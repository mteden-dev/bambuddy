import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Check, ChevronDown, ChevronRight, CircleHelp, Minus, X } from 'lucide-react';

import { api, type DecisionCandidate, type Printer, type QueueDecision } from '../api/client';
import { parseUTCDate } from '../utils/date';
import { translateServerError, translateWaitingReason } from '../utils/serverMessages';

type T = (key: string, options?: Record<string, unknown>) => string;

const KEY = 'serverMessages.decisions';
// Outcomes whose server line is worth showing (an error, a refusal), not just the code.
const SAY_WHY = new Set(['failed', 'refused', 'requeued', 'blocked', 'unmapped']);

/** A label from the trace's own vocabulary, or the raw code when it has none (a newer server). */
function label(t: T, group: string, code: string | null | undefined): string {
  if (!code) return '';
  const base = code.startsWith('watchdog_') ? 'watchdog' : code;
  return t(`${KEY}.${group}.${base.replace(/\./g, '_')}`, { defaultValue: code.replace(/_/g, ' ') });
}

function time(value: string, language: string): string {
  const date = parseUTCDate(value);
  return date ? date.toLocaleString(language, { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : value;
}

function list(value: unknown): string {
  return Array.isArray(value) ? value.join(', ') : String(value);
}

/** The few details worth a line on a phone, in the user's words. */
function details(
  t: T,
  c: DecisionCandidate,
  printerName: (id: number) => string,
  language: string,
  byHours: boolean,
): string[] {
  const d = c.detail ?? {};
  const out: string[] = [];
  // The hours an "Any model" job orders printers by: copied from the printer on a day, or Bambuddy's own count.
  if (byHours && typeof d.hours === 'number') {
    const set = typeof d.hours_set_at === 'string' ? parseUTCDate(d.hours_set_at) : null;
    out.push(
      set
        ? t(`${KEY}.details.hoursSet`, {
            hours: Math.round(d.hours),
            date: set.toLocaleDateString(language, { day: 'numeric', month: 'numeric' }),
          })
        : t(`${KEY}.details.hoursCounted`, { hours: Math.round(d.hours) }),
    );
  }
  if (typeof d.remaining_min === 'number') out.push(t(`${KEY}.details.remaining`, { min: d.remaining_min }));
  if (typeof d.by_item === 'number') out.push(t(`${KEY}.details.byItem`, { id: d.by_item }));
  if (d.missing != null) out.push(t(`${KEY}.details.missing`, { list: list(d.missing) }));
  if (typeof d.need_g === 'number' && typeof d.have_g === 'number') {
    out.push(t(`${KEY}.details.grams`, { need: Math.round(d.need_g), have: Math.round(d.have_g) }));
  }
  if (d.tray != null) out.push(t(`${KEY}.details.tray`, { tray: String(d.tray) }));
  if (typeof d.wanted === 'string' && d.wanted) out.push(t(`${KEY}.details.wanted`, { wanted: d.wanted }));
  if (typeof d.start === 'string' && typeof d.end === 'string') {
    out.push(t(`${KEY}.details.times`, { start: d.start.slice(5), end: d.end.slice(11) }));
  }
  if (typeof d.preferred === 'number' && d.preferred !== c.id) {
    out.push(t(`${KEY}.details.preferred`, { printer: printerName(d.preferred) }));
  }
  if (typeof d.sooner_by_min === 'number') out.push(t(`${KEY}.details.soonerBy`, { min: d.sooner_by_min }));
  // Fork: the planner's spool swaps, and the printers it passed over rather than load a spool.
  if (d.spool === 'load') out.push(t(`${KEY}.details.spoolLoad`));
  if (d.spool === 'change') out.push(t(`${KEY}.details.spoolChange`));
  if (Array.isArray(d.no_load_on) && d.no_load_on.length > 0) {
    const names = d.no_load_on.map((id) => (typeof id === 'number' ? printerName(id) : String(id)));
    out.push(t(`${KEY}.details.noLoadOn`, { printers: names.join(', ') }));
  }
  if (typeof d.recent_starts === 'number' && typeof d.interval_min === 'number') {
    out.push(t(`${KEY}.details.recentStarts`, { min: d.interval_min, count: d.recent_starts }));
  }
  return out;
}

function VerdictIcon({ verdict }: { verdict: string }) {
  if (verdict === 'chosen' || verdict === 'mapped' || verdict === 'enough' || verdict === 'planned') {
    return <Check className="w-3.5 h-3.5 text-bambu-green shrink-0 mt-0.5" aria-hidden />;
  }
  if (verdict === 'rejected' || verdict === 'unmapped' || verdict === 'short') {
    return <X className="w-3.5 h-3.5 text-red-400 shrink-0 mt-0.5" aria-hidden />;
  }
  return <Minus className="w-3.5 h-3.5 text-bambu-gray shrink-0 mt-0.5" aria-hidden />;
}

function Decision({ d, printers, t, language }: { d: QueueDecision; printers: Printer[]; t: T; language: string }) {
  const printerName = (id: number) => printers.find((p) => p.id === id)?.name ?? `#${id}`;
  // Printer hours only say something where the printer order went by them.
  const order = d.facts?.model_dispatch_order;
  const byHours = order !== 'least_recently_used' && order !== 'priority';
  const nameOf = (c: DecisionCandidate) => (c.id != null && !c.name.includes('→') ? printerName(c.id) : c.name);
  // The server's own line only where it says more than the code: why a job waits, or what went wrong.
  const summary =
    (d.kind === 'queue.select'
      ? translateWaitingReason(d.summary, t)
      : SAY_WHY.has(d.outcome) && d.summary && translateServerError(d.summary)) || '';
  return (
    <li className="py-2 border-b border-bambu-dark-tertiary last:border-0" data-testid="queue-job-why-entry">
      <div className="flex flex-wrap items-baseline gap-x-2 text-xs">
        <span className="text-bambu-gray">{time(d.first_seen_at, language)}</span>
        <span className="text-white font-medium">{label(t, 'kinds', d.kind)}</span>
        <span className="text-white">· {label(t, 'outcomes', d.outcome)}</span>
        {d.code && <span className="text-bambu-gray">({label(t, 'codes', d.code)})</span>}
      </div>
      {d.repeat_count > 1 && (
        <div className="text-[11px] text-bambu-gray">
          {t(`${KEY}.repeated`, { count: d.repeat_count, until: time(d.last_seen_at, language) })}
        </div>
      )}
      {summary && <div className="text-xs text-bambu-gray break-words mt-0.5">{summary}</div>}
      {d.candidates.length > 0 && (
        <ul className="mt-1 space-y-0.5">
          {d.candidates.map((c, i) => {
            const extra = details(t, c, printerName, language, byHours);
            return (
              <li key={i} className="flex items-start gap-1.5 text-xs min-w-0">
                <VerdictIcon verdict={c.verdict} />
                <span className="min-w-0 break-words">
                  <span className="text-white">{nameOf(c)}</span>
                  <span className="text-bambu-gray">
                    {' — '}
                    {label(t, 'verdicts', c.verdict)}: {label(t, 'codes', c.code)}
                    {extra.length > 0 && `, ${extra.join(', ')}`}
                  </span>
                </span>
              </li>
            );
          })}
        </ul>
      )}
    </li>
  );
}

/**
 * Fork: "Why?" in a queued job's details: what the queue (and the product
 * planner) decided about it, newest first, with every printer it weighed and
 * why each was or was not taken (GET /decisions, services/decision_trace).
 * Closed until asked for, so opening the details costs nothing.
 */
export function QueueJobWhy({ itemId, printers, t }: { itemId: number; printers: Printer[]; t: T }) {
  const [open, setOpen] = useState(false);
  const { i18n } = useTranslation();
  const { data, isLoading, error } = useQuery({
    queryKey: ['queueDecisions', itemId],
    queryFn: () => api.getQueueDecisions(itemId),
    enabled: open,
    refetchInterval: open ? 30_000 : false,
  });
  const decisions = [...(data?.decisions ?? [])].reverse();
  // Read off the error rather than `instanceof ApiError`: a test's stand-in client may not have the class.
  const status = (error as { status?: number } | null)?.status;
  const forbidden = status === 403 || status === 401;

  return (
    <div className="mx-4 sm:mx-5 mb-4" data-testid="queue-job-why">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="inline-flex items-center gap-1.5 text-sm text-bambu-gray hover:text-white any-pointer-coarse:min-h-[44px]"
      >
        {open ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
        <CircleHelp className="w-4 h-4" />
        {t(`${KEY}.why`)}
      </button>
      {open && (
        <div className="mt-1 rounded-lg border border-bambu-dark-tertiary bg-bambu-dark/40 px-3 py-1">
          <div className="text-[11px] uppercase tracking-wide text-bambu-gray pt-1">{t(`${KEY}.title`)}</div>
          {isLoading ? (
            <p className="text-xs text-bambu-gray py-2">{t(`${KEY}.loading`)}</p>
          ) : forbidden ? (
            <p className="text-xs text-bambu-gray py-2">{t(`${KEY}.noPermission`)}</p>
          ) : error ? (
            <p className="text-xs text-red-400 py-2">{t(`${KEY}.error`)}</p>
          ) : decisions.length === 0 ? (
            <p className="text-xs text-bambu-gray py-2">{t(`${KEY}.empty`)}</p>
          ) : (
            <ul>
              {decisions.map((d) => (
                <Decision key={d.id} d={d} printers={printers} t={t} language={i18n.language} />
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
