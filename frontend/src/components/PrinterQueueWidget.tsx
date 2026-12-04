import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, CheckCircle2, Clock, Calendar, ChevronRight, Hand, Shuffle } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { api } from '../api/client';
import { formatRelativeTime } from '../utils/date';
import { filterCompatibleQueueItems, queueAlternativeFor } from '../utils/printer';
import { queueItemDisplayName } from '../utils/queueItemName';
import { filamentToLoad, queueHold } from '../utils/queueHold';
import { QueueStartButton } from './QueueStartButton';
import { withColorSquares } from '../utils/colorSquares';
import { queueJobModels } from '../utils/queueJobDisplay';
import { nextQueueItemFor, onClearFor, timelinePlacementOf } from '../utils/queueOnClear';
import { barName } from '../utils/queueJobDisplay';
import { useSharedQueueForecast } from '../hooks/useSharedQueueForecast';

interface PrinterQueueWidgetProps {
  printerId: number;
  printerModel?: string | null;
  loadedFilamentTypes?: Set<string>;
  loadedFilaments?: Set<string>;  // "TYPE:rrggbb" pairs for filament override color matching
  loadedVariants?: Set<string>;  // "TYPE:rrggbb:idx" triples for PLA sub-variant matching (#2650)
  variant?: 'card' | 'panelExtension';
}

export function PrinterQueueWidget({ printerId, printerModel, loadedFilamentTypes, loadedFilaments, loadedVariants, variant = 'card' }: PrinterQueueWidgetProps) {
  const { t, i18n } = useTranslation();
  const { data: queue } = useQuery({
    queryKey: ['queue', printerId, 'pending', printerModel],
    // The printer's model is resolved on the server, as GET /queue/ does when
    // no target_model is given; the key keeps it so a model change refetches.
    queryFn: () => api.getPrinterQueue(printerId, 'pending'),
    refetchInterval: 30000,
  });
  // Fork: where the timeline has the next job, and what this printer starts
  // once its plate is cleared now (one request shared by every card).
  const forecast = useSharedQueueForecast((queue?.length ?? 0) > 0);
  const { data: printers } = useQuery({ queryKey: ['printers'], queryFn: () => api.getPrinters(), staleTime: 60_000 });

  // Filter queue to items this printer can actually print (filament type + color check)
  const compatibleQueue = queue
    ? filterCompatibleQueueItems(queue, loadedFilamentTypes, loadedFilaments, loadedVariants, printerModel)
    : undefined;
  const totalPending = compatibleQueue?.length || 0;

  if (totalPending === 0) {
    return null;
  }

  // Fork: the job the forecast keeps first on this printer's lane (what it
  // starts once the waiting plates are cleared), so the card, the timeline and
  // the job's details agree.
  const nextItem = nextQueueItemFor(compatibleQueue, forecast, printerId);
  // A job with alternatives whose first choice is another model (#3815): this
  // printer takes it only if that model's printers are all busy.
  const alternative = nextItem ? queueAlternativeFor(nextItem, printerModel) : undefined;
  const firstChoice = nextItem?.variants?.[0]?.target_model;
  const isAlternative = alternative != null && alternative.position !== nextItem?.variants?.[0]?.position;
  // Cleared before the printer the timeline keeps it for, this one takes
  // another printer's job instead: say which, and for which printer it is kept.
  const entry = onClearFor(forecast, printerId);
  const firstId = entry?.first_item_id ?? null;
  const firstItem = firstId != null ? queue?.find((item) => item.id === firstId) : undefined;
  const firstName = firstId != null
    ? barName(entry?.first_variant?.name ?? (firstItem ? queueItemDisplayName(firstItem) : `#${firstId}`))
    : null;
  const keptFor = firstId != null
    ? forecast?.on_clear?.find((c) => c.item_id === firstId)?.printer_id
      ?? timelinePlacementOf(forecast, firstId)?.printerId
      ?? null
    : null;
  // An "Any" job is no job of this printer's: say so, and where the timeline has it.
  const anyModel = nextItem != null && nextItem.printer_id == null;
  const placement = anyModel && nextItem ? timelinePlacementOf(forecast, nextItem.id) : null;
  const elsewhere = placement != null && placement.printerId !== printerId;
  const printerName = (id: number) => printers?.find((p) => p.id === id)?.name ?? `#${id}`;
  const clock = (date: Date) => date.toLocaleTimeString(i18n.language, { hour: '2-digit', minute: '2-digit' });
  const where = anyModel && nextItem
    ? [
        `${t('queue.filter.any')} ${queueJobModels(nextItem).join(' / ')}`,
        forecast
          ? placement
            ? elsewhere
              ? t('queue.nextCard.timelineOn', { printer: printerName(placement.printerId), time: clock(placement.start) })
              : t('queue.nextCard.timelineHere', { time: clock(placement.start) })
            : t('queue.nextCard.offTimeline')
          : null,
      ].filter(Boolean).join(' · ')
    : null;
  // Fork: a next job waiting for Start (the spool is short, a filament is not
  // loaded, or it was staged) never starts by itself, plate cleared or not:
  // say why, and offer Start here.
  const hold = nextItem ? queueHold(nextItem, t) : null;
  // Fork: a next job that starts by itself but whose spool is not loaded yet
  // (the scheduler says so while the printer prints or waits for its plate).
  const toLoad = nextItem && !hold ? filamentToLoad(nextItem, t) : null;
  const toned = hold != null || toLoad != null;

  // Passive next-in-queue preview. Plate-clear acknowledgment is handled by the
  // card-level "Mark plate as cleared" button (PrintersPage.tsx). Having a
  // second button in this widget caused the two controls to overlap whenever
  // the plate-clear gate was up with auto-dispatch items queued — both POSTed
  // to the same /clear-plate endpoint, so the widget button was pure noise.
  const tone = hold?.problem || toLoad
    ? 'border border-red-400/60 bg-red-500/10'
    : hold
      ? 'border border-purple-400/40 bg-purple-500/10'
      : '';
  const containerClassName = variant === 'panelExtension'
    ? toned
      ? `mt-2 rounded-lg p-2 ${tone}`
      : 'mt-2 border-t border-bambu-dark-tertiary pt-2 pl-1'
    : toned
      ? `mb-3 p-3 rounded-lg ${tone}`
      : 'mb-3 p-3 bg-bambu-dark rounded-lg hover:bg-bambu-dark-tertiary transition-colors';

  return (
    <div
      className={containerClassName}
      data-testid="printer-queue-widget"
      data-hold={hold ? (hold.problem ? 'problem' : 'staged') : undefined}
      data-filament={toLoad ? 'missing' : undefined}
    >
      {/* Fork: opens this job's details on the timeline, where it is cancelled, held or moved. */}
      <Link
        to={nextItem ? `/queue?item=${nextItem.id}` : '/queue'}
        className="flex items-center justify-between gap-3 hover:opacity-90 transition-opacity"
      >
        <div className="flex items-center gap-3 min-w-0 flex-1">
          {hold?.problem || toLoad ? (
            <AlertTriangle className="w-5 h-5 text-red-600 dark:text-red-400 flex-shrink-0" />
          ) : hold?.ready ? (
            <CheckCircle2 className="w-5 h-5 text-bambu-green flex-shrink-0" />
          ) : hold ? (
            <Hand className="w-5 h-5 text-purple-600 dark:text-purple-400 flex-shrink-0" />
          ) : (
            <Calendar className="w-5 h-5 text-yellow-600 dark:text-yellow-400 flex-shrink-0" />
          )}
          <div className="min-w-0 flex-1">
            <p className="text-xs text-bambu-gray">
              {hold ? t('queue.hold.nextWaits') : t('queue.nextInQueue')}
              {isAlternative && (
                <span
                  className="ml-1.5 px-1.5 py-0.5 rounded bg-bambu-dark-tertiary text-bambu-gray-light"
                  title={t('queue.alternativeHint', { model: firstChoice })}
                >
                  {t('queue.alternative')}
                </span>
              )}
            </p>
            <p className="text-sm text-white truncate">
              {nextItem ? queueItemDisplayName(nextItem) : ''}
            </p>
            {where && (
              <p
                className={`text-xs mt-0.5 flex items-start gap-1 min-w-0 ${elsewhere ? 'text-amber-700 dark:text-amber-300' : 'text-blue-700 dark:text-blue-400'}`}
                data-testid="printer-queue-widget-where"
              >
                <Shuffle className="w-3 h-3 shrink-0 mt-px" aria-hidden />
                {/* Wraps on a narrow card: where the timeline has it is the point. */}
                <span className="break-words min-w-0">{where}</span>
              </p>
            )}
            {firstName && keptFor != null && (
              <p
                className="text-xs mt-0.5 flex items-start gap-1 text-amber-700 dark:text-amber-300"
                data-testid="printer-queue-widget-first"
              >
                <AlertTriangle className="w-3 h-3 shrink-0 mt-px" aria-hidden />
                <span className="break-words min-w-0">
                  {t('queue.nextCard.firstTakes', { printer: printerName(keptFor), name: firstName })}
                </span>
              </p>
            )}
            {toLoad && (
              <p className="text-xs mt-0.5 text-red-600 dark:text-red-300" data-testid="printer-queue-widget-to-load">
                {withColorSquares(toLoad)}
              </p>
            )}
            {hold && (
              <p
                className={`text-xs mt-0.5 ${
                  hold.problem
                    ? 'text-red-600 dark:text-red-300'
                    : hold.ready
                      ? 'text-green-700 dark:text-bambu-green'
                      : 'text-purple-700 dark:text-purple-300'
                }`}
                data-testid="printer-queue-widget-hold"
              >
                {withColorSquares(hold.text)}
              </p>
            )}
          </div>
        </div>
        <div className="flex items-center gap-2 flex-shrink-0">
          {!hold && (
            // Fork: on a phone the line saying where the timeline has the job needs the room.
            <span className={`text-xs text-bambu-gray items-center gap-1 ${where && !nextItem?.scheduled_time ? 'hidden sm:flex' : 'flex'}`}>
              <Clock className="w-3 h-3" />
              {nextItem?.scheduled_time ? formatRelativeTime(nextItem.scheduled_time, 'system', t) : t('time.waiting')}
            </span>
          )}
          {totalPending > 1 && (
            <span className="text-xs px-1.5 py-0.5 bg-yellow-100 dark:bg-yellow-400/20 text-yellow-700 dark:text-yellow-400 rounded">
              +{totalPending - 1}
            </span>
          )}
          <ChevronRight className="w-4 h-4 text-bambu-gray" />
        </div>
      </Link>
      {hold && nextItem && (
        <div className="mt-2 flex items-center justify-end gap-2">
          {/* Fork: the filament it was held for is in; its line already says to press Start. */}
          <span className="text-[11px] text-bambu-gray mr-auto">{hold.ready ? '' : t('queue.hold.wontStart')}</span>
          <QueueStartButton item={nextItem} />
        </div>
      )}
    </div>
  );
}
