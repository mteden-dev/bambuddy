import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery } from '@tanstack/react-query';
import {
  AlertTriangle,
  ArrowRightLeft,
  Bookmark,
  BookmarkX,
  CalendarClock,
  CheckCircle2,
  Clock,
  Hand,
  Play,
  Layers,
  Lock,
  LockOpen,
  Pencil,
  Pin,
  PinOff,
  Scale,
  Scissors,
  Shuffle,
  Square,
  Trash2,
  User,
  X,
} from 'lucide-react';

import { api } from '../api/client';
import type { PrintQueueItem, Printer, QueueForecastVariant } from '../api/client';
import type { QueueHoldKind } from '../utils/queueTimelinePlan';
import { formatDuration, parseUTCDate } from '../utils/date';
import { queueJobModels, queueJobName, queueJobPrintTime, queueJobThumbnailUrl } from '../utils/queueJobDisplay';
import { Button } from './Button';
import { QueueItemTagChips } from './QueueItemTagChips';
import { OrderLabelChip } from './OrderLabelChip';
import { QueueJobWhy } from './QueueJobWhy';
import { PrinterQueueBlockBanner } from './PrinterQueueBlockBanner';
import { useQueueBlockForItem } from '../hooks/usePrinterQueueBlocks';
import { PlateOrderPicker } from './products/PlateOrderPicker';
import { queueHold } from '../utils/queueHold';
import { translateWaitingReason } from '../utils/serverMessages';
import { withColorSquares } from '../utils/colorSquares';
import { useModalBehavior } from '../hooks/useModalBehavior';

/** Where a job is sent: one printer, or back to any printer of a model. */
export type QueuePinTarget = { printer_id: number } | { target_model: string };

/** A hold as the details show it. */
export interface QueueJobReservation {
  printer: string;
  active: boolean;
  kind: QueueHoldKind;
  byPlanner: boolean;
  /** Where the forecast has the job, when that is another printer. */
  expectedPrinter?: string | null;
}

export interface QueueJobDetailsProps {
  item: PrintQueueItem;
  printers: Printer[];
  /** Where the timeline expects the job, when it is on a lane. */
  expected?: { printerId: number; start: Date; end: Date } | null;
  /** For a job with alternatives: the one the expected printer takes. */
  variant?: QueueForecastVariant | null;
  /** The printer this "Any" job is held for, by whom, and whether that holds now. */
  reservation?: QueueJobReservation | null;
  /** Hand the job back to any printer of its model. */
  onReleaseReservation?: () => void;
  /** Fork: a printer that starts this job once its finished plate is cleared now, when the timeline has it elsewhere. */
  onClear?: { printerId: number; printer: string } | null;
  /** Fork: printers this "Any" job may be held for (no other printer takes it then). */
  holdChoices?: Printer[];
  onHold?: (printerId: number) => void;
  /** A running print's progress (0-100). */
  progress?: number | null;
  /** Why the job is not on the timeline, worded for the user. */
  heldReason?: string | null;
  /** Printers the job may be pinned to (other than the one it is pinned to). */
  pinChoices: Printer[];
  /** Printer to preselect in the pin choice (a lane the job was dropped on). */
  suggestedPrinterId?: number | null;
  canModify: boolean;
  onPin?: (target: QueuePinTarget) => void;
  onEdit?: () => void;
  onCancel?: () => void;
  onStop?: () => void;
  /** Fork: press Start on a job waiting for it (manual start). */
  onStart?: () => void;
  /**
   * Fork (products): a product plate (the planner's, or its file queued by
   * hand). While it waits it moves to any printer, its plate changing with the
   * printer's model (PlateMoveSheet): for the plan's, in place of pinning it.
   */
  onMovePlate?: () => void;
  /** Fork (products): a waiting job the product planner made (it prints for orders). */
  plannerPlate?: boolean;
  /** Fork (products): a waiting or printing job that may print a product plate: which order it is for. */
  orderPicker?: boolean;
  /**
   * Fork (products): split such a plate into smaller plates of its model, each
   * on a printer of that model (PlateSplitSheet).
   */
  onSplitPlate?: () => void;
  onClose: () => void;
  t: (key: string, options?: Record<string, unknown>) => string;
}

function formatTime(date: Date, language: string): string {
  return date.toLocaleString(language, { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

function swatches(item: PrintQueueItem): { type: string; color: string }[] {
  if (item.filament_overrides?.length) return item.filament_overrides.map((o) => ({ type: o.type, color: o.color }));
  if (item.filament_color) {
    const types = (item.filament_type ?? '').split(',');
    return item.filament_color.split(',').map((color, i) => ({ type: types[i]?.trim() ?? types[0] ?? '', color: color.trim() }));
  }
  return (item.required_filament_types ?? []).map((type) => ({ type, color: '' }));
}

function Row({ icon, label, children }: { icon: React.ReactNode; label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-start gap-2 min-w-0">
      <span className="mt-0.5 text-bambu-gray shrink-0">{icon}</span>
      <div className="min-w-0">
        <div className="text-[11px] uppercase tracking-wide text-bambu-gray">{label}</div>
        <div className="text-sm text-white break-words">{children}</div>
      </div>
    </div>
  );
}

/**
 * A queued job at a glance, opened from the timeline (fork): a large
 * thumbnail, the name, where and when it is expected to run, print time,
 * weight and filament. Pinning to a printer is chosen here, on purpose:
 * dragging on the timeline only changes the order.
 */
export function QueueJobDetails({
  item,
  printers,
  expected,
  variant,
  reservation,
  onReleaseReservation,
  onClear,
  holdChoices = [],
  onHold,
  progress,
  heldReason,
  pinChoices,
  suggestedPrinterId,
  canModify,
  onPin,
  onEdit,
  onCancel,
  onStop,
  onStart,
  onMovePlate,
  plannerPlate = false,
  orderPicker = false,
  onSplitPlate,
  onClose,
  t,
}: QueueJobDetailsProps) {
  const pinned = item.printer_id != null;
  const isPrinting = item.status === 'printing';
  const hasAlternatives = (item.variants?.length ?? 0) > 0;
  const nameOf = (id: number | null | undefined) =>
    id == null ? '' : printers.find((p) => p.id === id)?.name ?? `#${id}`;
  const pinnedPrinter = pinned ? printers.find((p) => p.id === item.printer_id) : undefined;
  const unpinModel = pinnedPrinter?.model ?? null;

  // Fork: dates in the app's language, not the device's.
  const { i18n } = useTranslation();
  const language = i18n.language;
  const defaultChoice =
    (suggestedPrinterId != null && pinChoices.some((p) => p.id === suggestedPrinterId) && suggestedPrinterId) ||
    (expected && pinChoices.some((p) => p.id === expected.printerId) && expected.printerId) ||
    pinChoices[0]?.id ||
    null;
  // The default follows the forecast only until the user picks a printer: a
  // refresh every 30 s must not undo a choice being made.
  const [picked, setPicked] = useState<number | null>(null);
  const choice = picked != null && pinChoices.some((p) => p.id === picked) ? picked : defaultChoice;
  // Fork: holding a job with alternatives, which cannot be pinned. Defaults to
  // where the timeline has it, so "keep it there" is one tap.
  const defaultHold =
    (expected && holdChoices.some((p) => p.id === expected.printerId) && expected.printerId) ||
    holdChoices[0]?.id ||
    null;
  const [holdPicked, setHoldPicked] = useState<number | null>(null);
  const holdChoice = holdPicked != null && holdChoices.some((p) => p.id === holdPicked) ? holdPicked : defaultHold;
  const keepOnExpected =
    onClear && onHold && expected && expected.printerId !== onClear.printerId
    && holdChoices.some((p) => p.id === expected.printerId)
      ? expected.printerId
      : null;

  // Fork (products): a waiting plate of the plan's moves (with its set) instead of being pinned.
  const moveOptions = useQuery({
    queryKey: ['products', 'plate-move', item.id],
    queryFn: () => api.getPlateMoveOptions(item.id),
    enabled: onMovePlate != null && !isPrinting,
    staleTime: 15_000,
    retry: false,
  });
  const movable = onMovePlate != null && !isPrinting && moveOptions.data?.movable === true;
  // The plan's plate moves instead of being pinned; one queued by hand can be pinned or freed too.
  // Pinning waits for the answer only for a plate of the plan's (no flash of both).
  const pinShown =
    !(movable && moveOptions.data?.by_hand !== true) && !(moveOptions.isLoading && plannerPlate);
  // Fork (products): a plate printing more than one piece splits into smaller plates.
  const splitOptions = useQuery({
    queryKey: ['products', 'plate-split', item.id],
    queryFn: () => api.getPlateSplitOptions(item.id),
    enabled: onSplitPlate != null && !isPrinting,
    staleTime: 15_000,
    retry: false,
  });
  const splitReason = splitOptions.data?.reason ?? null;
  const splittable = onSplitPlate != null && !isPrinting && splitOptions.data?.splittable === true;
  // No smaller plates for it: say so, so the user knows what the product lacks.
  const noSmaller = onSplitPlate != null && !isPrinting && splitReason === 'no_smaller';

  const dialogRef = useRef<HTMLDivElement>(null);
  // A sheet on a phone: Back closes it.
  useModalBehavior(onClose, dialogRef, { backCloses: 'narrow' });

  const name = queueJobName(item, variant);
  const thumbnail = queueJobThumbnailUrl(item, variant);
  const printTime = queueJobPrintTime(item, variant);
  const plate = variant ? variant.plate_id : item.plate_id;
  const scheduled = parseUTCDate(item.scheduled_time);
  const added = parseUTCDate(item.created_at);
  const filaments = swatches(item);
  const where = pinned
    ? t('queue.timeline.details.pinned', { printer: nameOf(item.printer_id) })
    : hasAlternatives
      ? `${t('queue.filter.any')} ${queueJobModels(item).join(' / ')}`
      : item.target_model
        ? `${t('queue.filter.any')} ${item.target_model}${item.target_location ? ` @ ${item.target_location}` : ''}`
        : t('queue.filter.unassigned');
  // Fork: a job waiting for Start never starts by itself; say why, loudly when a problem holds it.
  const hold = isPrinting ? null : queueHold(item, t);
  // Fork: the printer it waits on cannot take files: why, when it tries again, "Retry now".
  const queueBlock = useQueueBlockForItem(item.id);
  const status = isPrinting
    ? progress != null
      ? t('queue.timeline.details.printingProgress', { progress: Math.round(progress) })
      : t('queue.timeline.legend.printing')
    : heldReason || translateWaitingReason(item.waiting_reason, t) || t('queue.timeline.details.pending');

  return (
    <div
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/60 p-0 sm:p-4"
      onClick={onClose}
      role="presentation"
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={t('queue.timeline.details.title')}
        data-testid="queue-job-details"
        className="outline-none w-full sm:max-w-xl max-h-[90vh] flex flex-col bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-t-2xl sm:rounded-2xl shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Fork: the body scrolls, the actions below stay in view. */}
        <div className="flex-1 min-h-0 overflow-y-auto" data-testid="queue-job-details-body">
        <div className="flex gap-4 p-4 sm:p-5 border-b border-bambu-dark-tertiary">
          <div className="w-28 h-28 sm:w-36 sm:h-36 shrink-0 rounded-xl bg-bambu-dark overflow-hidden flex items-center justify-center">
            {thumbnail ? (
              <img src={thumbnail} alt="" className="w-full h-full object-cover" />
            ) : (
              <Layers className="w-10 h-10 text-bambu-gray/40" />
            )}
          </div>
          <div className="min-w-0 flex-1">
            <div className="flex items-start justify-between gap-2">
              <h2 className="text-lg sm:text-xl font-semibold text-white break-words">{name}</h2>
              <button
                type="button"
                onClick={onClose}
                className="p-1 -mr-1 -mt-1 shrink-0 inline-flex items-center justify-center rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary any-pointer-coarse:min-w-[44px] any-pointer-coarse:min-h-[44px]"
                aria-label={t('common.close')}
              >
                <X className="w-5 h-5" />
              </button>
            </div>
            <div
              className={`mt-1 inline-flex items-center gap-1.5 text-sm ${pinned ? 'text-bambu-green' : 'text-blue-600 dark:text-blue-400'}`}
            >
              {pinned ? <Pin className="w-3.5 h-3.5" /> : <Shuffle className="w-3.5 h-3.5" />}
              <span className="break-words">{where}</span>
            </div>
            {!pinned && expected && (
              <div className="text-xs text-bambu-gray mt-0.5">
                {variant
                  ? t('queue.timeline.details.expectedVersion', {
                      printer: nameOf(expected.printerId),
                      model: variant.target_model,
                    })
                  : t('queue.timeline.details.expected', { printer: nameOf(expected.printerId) })}
              </div>
            )}
            {hold ? (
              <div
                role="status"
                data-testid="queue-job-hold"
                className={`mt-2 rounded-lg px-2.5 py-2 text-xs flex items-start gap-2 ${
                  hold.problem
                    ? 'bg-red-500/10 border border-red-400/60 text-red-700 dark:text-red-300'
                    : hold.ready
                      ? 'bg-bambu-green/10 border border-bambu-green/50 text-green-700 dark:text-bambu-green'
                      : 'bg-purple-500/10 border border-purple-400/40 text-purple-700 dark:text-purple-300'
                }`}
              >
                {hold.problem ? (
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-px" aria-hidden />
                ) : hold.ready ? (
                  <CheckCircle2 className="w-4 h-4 shrink-0 mt-px" aria-hidden />
                ) : (
                  <Hand className="w-4 h-4 shrink-0 mt-px" aria-hidden />
                )}
                <span className="break-words">
                  <span className="font-medium">{withColorSquares(hold.text)}</span>
                  {!hold.ready && <span className="block text-bambu-gray">{t('queue.hold.wontStart')}</span>}
                  {/* Fork: why it sits where it does on the timeline (was a bar's hover only). */}
                  {!hold.problem && <span className="block text-bambu-gray">{t('queue.timeline.manualStartHelp')}</span>}
                </span>
              </div>
            ) : (
              <div className="mt-2 text-xs text-bambu-gray break-words">{withColorSquares(status)}</div>
            )}
            {queueBlock && !isPrinting && (
              <PrinterQueueBlockBanner block={queueBlock} variant="details" printerName={nameOf(queueBlock.printer_id)} />
            )}
            {isPrinting && progress != null && (
              <div className="mt-2 h-1.5 rounded-full bg-bambu-dark overflow-hidden">
                <div className="h-full bg-blue-400" style={{ width: `${progress}%` }} />
              </div>
            )}
            <div className="mt-2">
              <QueueItemTagChips item={item} />
            </div>
            {/* Fork: the orders a product job prints for; each a full-height row to tap on a touch screen. */}
            <div className="mt-2 any-pointer-coarse:[&_li_button]:min-h-[44px]" data-testid="queue-job-orders">
              <OrderLabelChip itemId={item.id} variant="list" />
            </div>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-x-4 gap-y-3 p-4 sm:p-5">
          {expected && (
            <Row icon={<CalendarClock className="w-4 h-4" />} label={t('queue.timeline.details.when')}>
              {formatTime(expected.start, language)} → {formatTime(expected.end, language)}
            </Row>
          )}
          {printTime ? (
            <Row icon={<Clock className="w-4 h-4" />} label={t('queue.timeline.details.printTime')}>
              {formatDuration(printTime)}
            </Row>
          ) : null}
          {item.filament_used_grams ? (
            <Row icon={<Scale className="w-4 h-4" />} label={t('queue.timeline.details.weight')}>
              {Math.round(item.filament_used_grams)} g
            </Row>
          ) : null}
          {filaments.length > 0 && (
            <Row icon={<Layers className="w-4 h-4" />} label={t('queue.timeline.details.filament')}>
              <span className="flex flex-wrap items-center gap-1.5">
                {filaments.map((f, i) => (
                  <span key={i} className="inline-flex items-center gap-1">
                    {f.color && (
                      <span
                        className="w-3.5 h-3.5 rounded-full border border-white/20"
                        style={{ backgroundColor: f.color.startsWith('#') ? f.color : `#${f.color}` }}
                      />
                    )}
                    <span className="text-xs">{f.type}</span>
                  </span>
                ))}
              </span>
            </Row>
          )}
          {plate != null && (
            <Row icon={<Layers className="w-4 h-4" />} label={t('queue.timeline.details.plate')}>
              {plate}
            </Row>
          )}
          {item.batch_name && (
            <Row icon={<Layers className="w-4 h-4" />} label={t('queue.timeline.details.batch')}>
              {item.batch_name}
            </Row>
          )}
          {scheduled && (
            <Row icon={<CalendarClock className="w-4 h-4" />} label={t('queue.timeline.details.scheduled')}>
              {formatTime(scheduled, language)}
            </Row>
          )}
          {(item.created_by_username || added) && (
            <Row icon={<User className="w-4 h-4" />} label={t('queue.timeline.details.added')}>
              {[item.created_by_username, added ? formatTime(added, language) : null].filter(Boolean).join(' · ')}
            </Row>
          )}
        </div>

        {/* Fork: a printer whose plate, cleared now, starts this job, though the
            timeline has it elsewhere: said up front, with a way to keep it there. */}
        {!isPrinting && onClear && (
          <div
            className="mx-4 sm:mx-5 mb-4 flex flex-wrap items-center gap-3 rounded-lg px-3 py-2 border border-dashed border-amber-400/70 bg-amber-500/10"
            data-testid="queue-job-on-clear"
          >
            <AlertTriangle className="w-4 h-4 shrink-0 text-amber-500 dark:text-amber-300" aria-hidden />
            {/* On a phone the button goes below the words rather than squeezing them. */}
            <div className="min-w-[12rem] flex-1">
              <div className="text-sm text-white">{t('queue.timeline.details.onClear', { printer: onClear.printer })}</div>
              <div className="text-xs text-bambu-gray">
                {expected
                  ? t('queue.timeline.details.onClearElsewhere', { printer: nameOf(expected.printerId) })
                  : t('queue.timeline.details.onClearHow')}
              </div>
            </div>
            {keepOnExpected != null && onHold && (
              <Button
                variant="secondary"
                size="sm"
                onClick={() => onHold(keepOnExpected)}
                disabled={!canModify}
                title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
              >
                <Lock className="w-4 h-4" />
                {t('queue.timeline.details.keepOn', { printer: nameOf(keepOnExpected) })}
              </Button>
            )}
          </div>
        )}

        {/* Held for a printer (fork): firm (waits for it), the planner's soft
            choice, or a soft choice that gave way to another printer. Each
            with its own icon and words, never the colour alone. */}
        {!isPrinting && reservation && (() => {
          const { kind } = reservation;
          const printer = reservation.printer;
          const Icon = kind === 'firm' ? Lock : kind === 'soft' ? Bookmark : BookmarkX;
          const title = kind === 'firm'
            ? t(reservation.byPlanner ? 'queue.timeline.hold.firmPlanner' : 'queue.timeline.details.reserved', { printer })
            : kind === 'soft'
              ? t('queue.timeline.hold.soft', { printer })
              : t('queue.timeline.hold.gaveWay', {
                  printer,
                  expected: reservation.expectedPrinter ?? t('queue.timeline.hold.anotherPrinter'),
                });
          const help = kind === 'firm'
            ? reservation.active
              ? t('queue.timeline.details.reservedHelp')
              : t('queue.timeline.details.reservedInactive')
            : kind === 'soft'
              ? t('queue.timeline.hold.softHelp', { printer })
              : t('queue.timeline.hold.gaveWayHelp', { printer });
          return (
            <div
              className={`mx-4 sm:mx-5 mb-4 flex flex-wrap items-center gap-3 rounded-lg px-3 py-2 ${
                kind === 'firm'
                  ? 'border border-amber-400/40 bg-amber-500/10'
                  : kind === 'soft'
                    ? 'border border-dashed border-amber-400/50 bg-amber-500/5'
                    : 'border border-dashed border-bambu-gray/50 bg-bambu-dark/40'
              }`}
              data-testid="queue-job-reservation"
              data-hold={kind}
            >
              <Icon className={`w-4 h-4 shrink-0 ${kind === 'gaveWay' ? 'text-bambu-gray' : 'text-amber-300'}`} aria-hidden />
              <div className="min-w-0 flex-1">
                <div className="text-sm text-white">{title}</div>
                <div className="text-xs text-bambu-gray">{help}</div>
              </div>
              {onReleaseReservation && (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={onReleaseReservation}
                  disabled={!canModify}
                  title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
                >
                  <LockOpen className="w-4 h-4" />
                  {t('queue.timeline.details.release')}
                </Button>
              )}
            </div>
          );
        })()}

        {/* Fork: why the queue (and the product planner) did what it did with this job. */}
        <QueueJobWhy itemId={item.id} printers={printers} t={t} />

        {/* Fork (products): a plate of the plan's moves to any printer, its plate following the model. */}
        {movable && onMovePlate && (
          <div className="px-4 sm:px-5 pb-4 space-y-2" data-testid="queue-job-move-plate">
            <div className="text-xs font-medium text-bambu-gray">{t('plateMove.detailsTitle')}</div>
            <Button
              onClick={onMovePlate}
              disabled={!canModify}
              title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
              className="w-full sm:w-auto any-pointer-coarse:min-h-[44px]"
            >
              <ArrowRightLeft className="w-4 h-4" />
              {t('plateMove.open')}
            </Button>
            <p className="text-[11px] text-bambu-gray/80">{t('plateMove.detailsHelp')}</p>
          </div>
        )}

        {/* Fork (products): the order a product plate prints for, picked by hand or shared out as usual. */}
        {orderPicker && (
          <PlateOrderPicker queueItemId={item.id} canModify={canModify} plateName={name} className="px-4 sm:px-5 pb-4" />
        )}

        {/* Fork (products): a plate of the plan's printing several pieces splits into smaller plates. */}
        {(splittable || noSmaller) && onSplitPlate && (
          <div className="px-4 sm:px-5 pb-4 space-y-2" data-testid="queue-job-split-plate">
            <div className="text-xs font-medium text-bambu-gray">{t('plateSplit.title')}</div>
            {splittable ? (
              <>
                <Button
                  variant="secondary"
                  onClick={onSplitPlate}
                  disabled={!canModify}
                  title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
                  className="w-full sm:w-auto any-pointer-coarse:min-h-[44px]"
                >
                  <Scissors className="w-4 h-4" />
                  {t('plateSplit.open')}
                </Button>
                <p className="text-[11px] text-bambu-gray/80">{t('plateSplit.detailsHelp')}</p>
              </>
            ) : (
              <p className="text-xs text-bambu-gray">
                {t('plateSplit.notSplittable.no_smaller', { model: splitOptions.data?.model ?? '' })}
              </p>
            )}
          </div>
        )}

        {/* Pinning: the one place a job is tied to (or freed from) a printer. */}
        {!isPrinting && onPin && pinShown && (
          <div className="px-4 sm:px-5 pb-4 space-y-2" data-testid="queue-job-pin">
            {hasAlternatives ? (
              <>
                <p className="text-xs text-bambu-gray">{t('queue.timeline.details.alternatives')}</p>
                {/* Fork: such a job cannot be pinned; holding it for a printer keeps it there. */}
                {!pinned && onHold && holdChoices.length > 0 && reservation?.kind !== 'firm' && (
                  <div className="space-y-2" data-testid="queue-job-hold-choice">
                    <div className="text-xs font-medium text-bambu-gray">{t('queue.timeline.details.holdTo')}</div>
                    <div className="flex gap-2">
                      <select
                        value={holdChoice ?? ''}
                        onChange={(e) => setHoldPicked(Number(e.target.value))}
                        disabled={!canModify}
                        aria-label={t('queue.timeline.details.holdTo')}
                        className="flex-1 min-w-0 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:border-bambu-green focus:outline-none"
                      >
                        {holdChoices.map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                      </select>
                      <Button
                        onClick={() => holdChoice != null && onHold(holdChoice)}
                        disabled={!canModify || holdChoice == null}
                        title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
                      >
                        <Lock className="w-4 h-4" />
                        {t('queue.timeline.details.holdButton')}
                      </Button>
                    </div>
                    <p className="text-[11px] text-bambu-gray/80">{t('queue.timeline.details.holdHelp')}</p>
                  </div>
                )}
              </>
            ) : (
              <>
                <div className="text-xs font-medium text-bambu-gray">
                  {pinned ? t('queue.timeline.details.moveTo') : t('queue.timeline.details.pinTo')}
                </div>
                {pinChoices.length > 0 ? (
                  <div className="flex gap-2">
                    <select
                      value={choice ?? ''}
                      onChange={(e) => setPicked(Number(e.target.value))}
                      disabled={!canModify}
                      aria-label={pinned ? t('queue.timeline.details.moveTo') : t('queue.timeline.details.pinTo')}
                      className="flex-1 min-w-0 px-3 py-2 bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-sm focus:border-bambu-green focus:outline-none"
                    >
                      {pinChoices.map((p) => (
                        <option key={p.id} value={p.id}>
                          {p.name}
                        </option>
                      ))}
                    </select>
                    <Button
                      onClick={() => choice != null && onPin({ printer_id: choice })}
                      disabled={!canModify || choice == null}
                      title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
                    >
                      <Pin className="w-4 h-4" />
                      {pinned ? t('queue.timeline.details.moveButton') : t('queue.timeline.details.pinButton')}
                    </Button>
                  </div>
                ) : (
                  <p className="text-xs text-bambu-gray">{t('queue.timeline.details.noPinChoices')}</p>
                )}
                {pinned && unpinModel && (
                  <Button
                    variant="secondary"
                    onClick={() => onPin({ target_model: unpinModel })}
                    disabled={!canModify}
                    title={!canModify ? t('queue.timeline.details.noPermission') : undefined}
                  >
                    <PinOff className="w-4 h-4" />
                    {t('queue.timeline.details.unpin', { model: unpinModel })}
                  </Button>
                )}
                <p className="text-[11px] text-bambu-gray/80">{t('queue.timeline.details.pinHelp')}</p>
              </>
            )}
          </div>
        )}

        </div>

        <div className="shrink-0 flex flex-wrap justify-end gap-2 px-4 sm:px-5 py-3 border-t border-bambu-dark-tertiary" data-testid="queue-job-details-footer">
          {isPrinting
            ? onStop && (
                <Button variant="danger" onClick={onStop} disabled={!canModify}>
                  <Square className="w-4 h-4" />
                  {t('queue.timeline.details.stop')}
                </Button>
              )
            : onCancel && (
                <Button variant="danger" onClick={onCancel} disabled={!canModify}>
                  <Trash2 className="w-4 h-4" />
                  {t('queue.timeline.details.cancel')}
                </Button>
              )}
          {!isPrinting && onEdit && (
            <Button variant="secondary" onClick={onEdit} disabled={!canModify}>
              <Pencil className="w-4 h-4" />
              {t('queue.timeline.details.edit')}
            </Button>
          )}
          {hold && onStart && (
            <Button onClick={onStart} disabled={!canModify}>
              <Play className="w-4 h-4" />
              {t('queue.hold.start')}
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
