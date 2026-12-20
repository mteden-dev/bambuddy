import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowRightLeft, ImageOff, Loader2, Printer, Scissors, X } from 'lucide-react';
import { api } from '../../api/client';
import type { BaseOrder, BaseOrderPlate, BaseOrderPlateFilament, OrderTakenFrom } from '../../api/client';
import { Card } from '../Card';
import { Button } from '../Button';
import { useToast } from '../../contexts/ToastContext';
import { useModalBehavior } from '../../hooks/useModalBehavior';
import { useUiSettings } from '../../hooks/useUiSettings';
import { formatDuration } from '../../utils/date';
import type { TimeFormat } from '../../utils/date';
import { orderHeading, orderIdentity, shortWhen as when } from '../../utils/baseOrders';
import { PlateTime } from './PlateTime';
import { PriorityToggle } from './OrderPriority';
import { PlateMoveSheet } from './PlateMoveSheet';
import { PlateSplitSheet } from './PlateSplitSheet';
import { PlateOrderPicker } from './PlateOrderPicker';

const TOUCH = 'pointer-coarse:min-h-[44px]!';
// 16 px on a phone: a smaller select makes iOS zoom in on focus.
const selectClass =
  'w-full sm:w-64 px-2 py-2 pointer-coarse:min-h-[44px] bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white text-base sm:text-sm focus:border-bambu-green focus:outline-none disabled:opacity-60';

/** An order entered by hand: its product order's id, and its label as the queue shows it. */
export interface ManualOrderRef {
  productOrderId: number;
  label: string;
  /** What the dialog's title line says instead of the label ("#23 · Crate ×5"). */
  heading?: string;
  /** Marked priority (its plates at the front of the print queue): the switch under the title. */
  priority?: boolean;
}

interface OrderPlatesModalProps {
  /** A Base order, or an order entered by hand. */
  order: BaseOrder | ManualOrderRef;
  /** May set a preferred printer (queue:create). */
  canAct: boolean;
  /**
   * 'info' (default): the plates of an order in production, closed with Done.
   * 'confirm': right after Print, whose plates print nothing until `onConfirm`; every other
   * way out (Cancel, X, backdrop, Escape, Back) is `onClose`, which cancels the Print.
   */
  mode?: 'info' | 'confirm';
  /** Confirm mode: the Print is confirmed. */
  onConfirm?: () => void;
  /** Confirm mode: the confirmation is under way (nothing closes the dialog meanwhile). */
  confirming?: boolean;
  onClose: () => void;
}

/** "lid_x2" from "lid_x2.gcode.3mf". */
function shortName(filename: string | null): string {
  return (filename ?? '').replace(/(\.gcode)?\.3mf$|\.gcode$/i, '') || '?';
}

function FilamentLine({ filament }: { filament: BaseOrderPlateFilament }) {
  const { t } = useTranslation();
  const label = `${filament.type} ${t('baseSync.plates.grams', { grams: Math.round(filament.grams) })}`;
  return (
    <li className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs">
      <span
        aria-hidden="true"
        className="w-3 h-3 rounded-full border border-white/30 shrink-0"
        style={{ backgroundColor: filament.color || 'transparent' }}
      />
      <span className="text-bambu-gray-light">{label}</span>
      {filament.left != null && (
        <span className="text-bambu-gray">{t('baseSync.plates.left', { grams: Math.round(filament.left) })}</span>
      )}
      {filament.swap && (
        <span className="flex items-center gap-1 text-amber-600 dark:text-amber-300">
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 shrink-0" />
          {filament.swap === 'load'
            ? t('baseSync.plates.swap.load', { filament: filament.type })
            : t('baseSync.plates.swap.change')}
        </span>
      )}
    </li>
  );
}

/** Where and when a plate prints: "printing on X until …", "X · start–end", or no printer yet. */
function plateWhere(
  plate: BaseOrderPlate,
  t: ReturnType<typeof useTranslation>['t'],
  timeFormat: TimeFormat,
): string {
  const nameOf = (id: number | null) =>
    id == null ? '' : (plate.printers.find((p) => p.id === id)?.name ?? (id === plate.printer_id ? plate.printer_name : null) ?? `#${id}`);
  const printer = plate.printer_name ?? nameOf(plate.printer_id);
  return plate.status === 'printing'
    ? t('baseSync.plates.printing', { printer, time: when(plate.end, timeFormat) })
    : plate.start && printer
      ? t('baseSync.plates.planned', {
          printer,
          start: when(plate.start, timeFormat),
          end: when(plate.end, timeFormat),
        })
      : printer || t('baseSync.plates.noPrinter');
}

/**
 * Fork (products): what this order took of what other orders had (it would miss its ship-by date
 * without it, or it is a priority order), and the plates printing for those orders now instead, so
 * the dialog shows everything a Print changes, not only this order's plates.
 */
function TakenSection({ taken, timeFormat }: { taken: OrderTakenFrom[]; timeFormat: TimeFormat }) {
  const { t } = useTranslation();
  return (
    <section
      aria-labelledby="order-taken-title"
      className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 space-y-3"
      data-testid="order-taken"
    >
      <div className="space-y-1">
        <h4
          id="order-taken-title"
          className="flex items-center gap-1.5 text-sm font-medium text-amber-600 dark:text-amber-300"
        >
          <ArrowRightLeft aria-hidden="true" className="w-4 h-4 shrink-0" />
          {t('baseSync.plates.taken.title')}
        </h4>
        <p className="text-xs text-bambu-gray-light">{t('baseSync.plates.taken.hint')}</p>
      </div>
      <ul className="space-y-3">
        {taken.map((entry) => (
          <li key={entry.product_order_id} className="space-y-1" title={entry.title}>
            <div className="text-sm text-white break-words">
              {t('baseSync.plates.taken.from', {
                order: entry.label,
                parts: entry.parts.map((p) => `${p.name} ×${p.pieces}`).join(', '),
              })}
            </div>
            {entry.plates.length > 0 ? (
              <>
                <div className="text-xs text-bambu-gray">{t('baseSync.plates.taken.plates', { order: entry.label })}</div>
                <ul className="space-y-1">
                  {entry.plates.map((plate) => (
                    <li key={plate.job_id} className="flex items-start gap-1.5 text-xs text-bambu-gray-light">
                      <Printer aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                      <span className="min-w-0 break-words">
                        <span className="text-white">{shortName(plate.filename)}</span> ·{' '}
                        {plateWhere(plate, t, timeFormat)}
                      </span>
                    </li>
                  ))}
                </ul>
              </>
            ) : (
              <div className="text-xs text-bambu-gray">{t('baseSync.plates.taken.none', { order: entry.label })}</div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

interface PlateCardProps {
  plate: BaseOrderPlate;
  orderLabel: string;
  canAct: boolean;
  /** A preference is being saved (for this plate: show it). */
  saving: boolean;
  savingThis: boolean;
  timeFormat: TimeFormat;
  onPrefer: (printerId: number | null) => void;
  /** Fork: move the plate to any printer (its plate follows the printer's model). */
  onMove: () => void;
  /** Fork: split the plate into smaller plates of its model. */
  onSplit: () => void;
}

function PlateCard({ plate, orderLabel, canAct, saving, savingThis, timeFormat, onPrefer, onMove, onSplit }: PlateCardProps) {
  const { t } = useTranslation();
  const name = shortName(plate.filename) + (plate.plate_index ? ` · ${t('baseSync.plates.plate', { n: plate.plate_index })}` : '');
  const nameOf = (id: number | null) =>
    id == null ? '' : (plate.printers.find((p) => p.id === id)?.name ?? (id === plate.printer_id ? plate.printer_name : null) ?? `#${id}`);
  const printer = plate.printer_name ?? nameOf(plate.printer_id);
  const where = plateWhere(plate, t, timeFormat);
  const others = plate.orders.filter((label) => label !== orderLabel);
  const overruled =
    plate.preferred_printer_id != null && plate.overruled
      ? t(`baseSync.plates.overruled.${plate.overruled}`, {
          printer,
          preferred: nameOf(plate.preferred_printer_id),
          time: formatDuration(plate.overruled_by_s),
        })
      : null;
  const selectId = `plate-pref-${plate.job_id}`;

  return (
    <li className="rounded-lg bg-bambu-dark/60 p-3">
      <div className="flex items-start gap-3">
        {plate.has_thumbnail && plate.library_file_id != null ? (
          <img
            src={api.getLibraryFileThumbnailUrl(plate.library_file_id)}
            alt=""
            loading="lazy"
            className="w-14 h-14 rounded-lg object-cover bg-bambu-dark shrink-0"
          />
        ) : (
          <div className="w-14 h-14 rounded-lg bg-bambu-dark flex items-center justify-center shrink-0">
            <ImageOff className="w-5 h-5 text-bambu-gray" />
          </div>
        )}
        <div className="min-w-0 flex-1 space-y-1">
          <div className="text-sm text-white font-medium break-words">{name}</div>
          <div className="text-xs text-bambu-gray-light break-words">
            {plate.product_name} · {plate.pieces.map((p) => `${p.name} ×${p.pieces}`).join(' · ')}
          </div>
          <div className="flex items-center gap-1.5 text-xs text-bambu-gray-light">
            <Printer aria-hidden="true" className="w-3.5 h-3.5 shrink-0" />
            <span className="break-words">{where}</span>
          </div>
          <PlateTime plate={plate} />
          {plate.filament.length > 0 && (
            <ul className="space-y-0.5">
              {plate.filament.map((filament, index) => (
                <FilamentLine key={`${filament.type}-${filament.color}-${index}`} filament={filament} />
              ))}
            </ul>
          )}
          {others.length > 0 && (
            <div className="text-xs text-bambu-gray">{t('baseSync.plates.alsoFor', { orders: others.join(', ') })}</div>
          )}
        </div>
      </div>

      {overruled && (
        <p role="status" className="mt-2 flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300">
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {overruled}
        </p>
      )}

      {plate.editable && canAct ? (
        <div className="mt-3 flex flex-col gap-1 sm:flex-row sm:items-center sm:gap-3">
          <label htmlFor={selectId} className="text-xs text-bambu-gray sm:w-40 shrink-0">
            {t('baseSync.plates.preferred')}
          </label>
          <div className="flex items-center gap-2 min-w-0">
            <select
              id={selectId}
              className={selectClass}
              value={plate.preferred_printer_id ?? ''}
              disabled={saving}
              aria-label={t('baseSync.plates.preferLabel', { name })}
              onChange={(e) => onPrefer(e.target.value ? Number(e.target.value) : null)}
            >
              <option value="">{t('baseSync.plates.auto')}</option>
              {plate.printers.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.available ? p.name : t('baseSync.plates.unavailable', { name: p.name })}
                </option>
              ))}
            </select>
            {savingThis && <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin text-bambu-gray shrink-0" />}
          </div>
        </div>
      ) : (
        (plate.by_hand || plate.moved || plate.split) && (
          <p className="mt-2 text-xs text-bambu-gray">
            {t(plate.by_hand ? 'baseSync.plates.byHand' : plate.moved ? 'baseSync.plates.moved' : 'plateSplit.kept')}
          </p>
        )
      )}
      {plate.editable && canAct && plate.pinned && (
        <p className="mt-1 text-xs text-bambu-gray">{t('baseSync.plates.pinned')}</p>
      )}
      {/* Fork: the order the plate prints for (another order of the product, or shared out as usual). */}
      {canAct && plate.queue_item_id != null && (
        <PlateOrderPicker queueItemId={plate.queue_item_id} canModify={!saving} plateName={name} className="mt-3" />
      )}
      {/* Fork: a waiting plate (the plan's, or queued by hand) moves to any printer, also one of another model. */}
      {canAct && plate.status === 'planned' && plate.queue_item_id != null && (
        <div className="mt-2 flex flex-col gap-2 sm:flex-row">
          <Button
            size="sm"
            variant="secondary"
            className={`${TOUCH} w-full sm:w-auto`}
            onClick={onMove}
            disabled={saving}
            data-testid={`plate-move-${plate.job_id}`}
          >
            <ArrowRightLeft aria-hidden="true" className="w-4 h-4" />
            {t('plateMove.open')}
          </Button>
          {/* Fork: a plate printing more than one piece splits into smaller plates of its model. */}
          {plate.pieces.reduce((sum, p) => sum + p.pieces, 0) > 1 && (
            <Button
              size="sm"
              variant="secondary"
              className={`${TOUCH} w-full sm:w-auto`}
              onClick={onSplit}
              disabled={saving}
              data-testid={`plate-split-${plate.job_id}`}
            >
              <Scissors aria-hidden="true" className="w-4 h-4" />
              {t('plateSplit.open')}
            </Button>
          )}
        </div>
      )}
    </li>
  );
}

/**
 * Fork (Base sync): the plates the plan prints for an order, opened after
 * sending it or from its row. Per plate: where and when it prints, the
 * filament it takes and what is left on the spool after it, and a preferred
 * printer ("Automatic" by default). A preference is a nudge the plan weighs
 * now and at every later replan; another printer still takes the plate when
 * it is done clearly sooner or has the filament the preferred one lacks.
 *
 * Right after Print it is the confirmation (`mode="confirm"`): the plates are
 * planned but print nothing until "Confirm print"; closing it any other way
 * cancels the Print (services/print_confirm.py).
 */
export function OrderPlatesModal({
  order,
  canAct,
  mode = 'info',
  onConfirm,
  confirming = false,
  onClose,
}: OrderPlatesModalProps) {
  const confirm = mode === 'confirm';
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const manualId = 'productOrderId' in order ? order.productOrderId : null;
  const baseId = 'order_id' in order ? order.order_id : null;
  const plates = useQuery({
    queryKey: manualId != null ? ['products', 'manual-orders', 'plates', manualId] : ['base-sync', 'plates', baseId],
    queryFn: () => (manualId != null ? api.getManualOrderPlates(manualId) : api.getBaseOrderPlates(baseId as number)),
    refetchInterval: 60_000,
  });
  // Fork: what the order took of what other orders had, and what prints for them now.
  const taken = useQuery({
    queryKey: manualId != null ? ['products', 'manual-orders', 'taken', manualId] : ['base-sync', 'taken', baseId],
    queryFn: () => (manualId != null ? api.getManualOrderTaken(manualId) : api.getBaseOrderTaken(baseId as number)),
    refetchInterval: 60_000,
  });
  // Fork: the plate being moved to another printer, or split into smaller plates (its queue job).
  const [moving, setMoving] = useState<number | null>(null);
  const [splitting, setSplitting] = useState<number | null>(null);
  const prefer = useMutation({
    mutationFn: ({ jobId, printerId }: { jobId: number; printerId: number | null }) =>
      api.setProductJobPreference(jobId, printerId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['base-sync'] });
      queryClient.invalidateQueries({ queryKey: ['products'] });
      queryClient.invalidateQueries({ queryKey: ['product'] });
      queryClient.invalidateQueries({ queryKey: ['queue'] });
      showToast(t('baseSync.plates.saved'), 'success');
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  // A sheet on a phone: Back closes it. Waiting for a confirmation, Back anywhere cancels the
  // Print rather than leave the page with it pending, and nothing closes it while it confirms.
  const overlayRef = useRef<HTMLDivElement>(null);
  const requestClose = useModalBehavior(onClose, overlayRef, {
    backCloses: confirm ? true : 'narrow',
    busy: confirm && confirming,
  });

  return (
    <div
      ref={overlayRef}
      className="fixed inset-0 z-50 bg-black/50 flex items-end sm:items-center justify-center sm:p-4"
      onClick={requestClose}
    >
      <Card
        tabIndex={-1}
        className="outline-none w-full sm:max-w-2xl max-h-[92dvh] flex flex-col rounded-b-none sm:rounded-b-xl"
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="order-plates-title"
      >
        <div className="flex items-start gap-3 p-4 border-b border-bambu-dark-tertiary">
          <div className="min-w-0 flex-1">
            <h3 id="order-plates-title" className="text-lg font-semibold text-white">
              {t('baseSync.plates.title')}
            </h3>
            <p className="text-sm text-bambu-gray truncate">
              {'heading' in order && order.heading
                ? order.heading
                : 'buyer_login' in order
                  ? [orderHeading(order), ...orderIdentity(order)].join(' · ')
                  : order.label}
            </p>
            {/* Fork: "this one first", chosen as the order goes to print; saved (and replanned) at once. */}
            {canAct && (
              <PriorityToggle
                className="mt-2 w-full sm:w-auto"
                withHint
                target={manualId != null ? { kind: 'manual', orderId: manualId } : { kind: 'base', orderId: baseId as number }}
                priority={!!order.priority}
                label={order.label}
              />
            )}
          </div>
          <button
            type="button"
            onClick={requestClose}
            disabled={confirm && confirming}
            aria-label={t('baseSync.plates.close')}
            className="p-2 -m-2 text-bambu-gray hover:text-white pointer-coarse:min-h-[44px] pointer-coarse:min-w-[44px] flex items-center justify-center"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-4 overflow-y-auto space-y-3 flex-1 min-h-0">
          {canAct && <p className="text-xs text-bambu-gray">{t('baseSync.plates.hint')}</p>}
          {plates.isLoading ? (
            <div className="space-y-2" aria-hidden="true">
              {[0, 1].map((i) => (
                <div key={i} className="h-24 rounded-lg bg-bambu-dark-tertiary/60 animate-pulse" />
              ))}
            </div>
          ) : plates.isError ? (
            <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-red-500 dark:text-red-400">
              {t('baseSync.plates.loadFailed')}
              <Button size="sm" variant="secondary" className={TOUCH} onClick={() => plates.refetch()}>
                {t('products.qc.retry')}
              </Button>
            </div>
          ) : !plates.data?.length ? (
            <p className="text-sm text-bambu-gray py-6 text-center">
              {t(confirm ? 'baseSync.confirmPrint.noPlates' : 'baseSync.plates.empty')}
            </p>
          ) : (
            <ul className="space-y-2">
              {plates.data.map((plate) => (
                <PlateCard
                  key={plate.job_id}
                  plate={plate}
                  orderLabel={order.label}
                  canAct={canAct}
                  saving={prefer.isPending}
                  savingThis={prefer.isPending && prefer.variables?.jobId === plate.job_id}
                  timeFormat={timeFormat}
                  onPrefer={(printerId) => prefer.mutate({ jobId: plate.job_id, printerId })}
                  onMove={() => setMoving(plate.queue_item_id)}
                  onSplit={() => setSplitting(plate.queue_item_id)}
                />
              ))}
            </ul>
          )}
          {!!taken.data?.length && <TakenSection taken={taken.data} timeFormat={timeFormat} />}
        </div>

        {/* A sheet on a touch phone: a fixed bottom padding keeps the button off the home-indicator
            zone (env(safe-area-inset-bottom) is 0 without viewport-fit=cover). */}
        {confirm ? (
          <div className="p-4 border-t border-bambu-dark-tertiary space-y-3 max-sm:any-pointer-coarse:pb-8">
            <p className="text-xs text-bambu-gray">{t('baseSync.confirmPrint.hint')}</p>
            <div className="flex gap-2 sm:justify-end">
              <Button
                variant="secondary"
                className={`${TOUCH} flex-1 sm:flex-none`}
                onClick={requestClose}
                disabled={confirming}
              >
                {t('common.cancel')}
              </Button>
              <Button
                className={`${TOUCH} flex-1 sm:flex-none`}
                onClick={onConfirm}
                // Not while the plates load or a preferred printer is being saved (it replans).
                disabled={confirming || plates.isLoading || prefer.isPending}
              >
                {confirming && <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin" />}
                {t('baseSync.confirmPrint.confirm')}
              </Button>
            </div>
          </div>
        ) : (
          <div className="p-4 border-t border-bambu-dark-tertiary flex justify-end max-sm:any-pointer-coarse:pb-8">
            <Button className={`${TOUCH} w-full sm:w-auto`} onClick={onClose}>
              {t('baseSync.plates.done')}
            </Button>
          </div>
        )}
      </Card>
      {moving != null && (
        <div onClick={(e) => e.stopPropagation()}>
          <PlateMoveSheet queueItemId={moving} onClose={() => setMoving(null)} />
        </div>
      )}
      {splitting != null && (
        <div onClick={(e) => e.stopPropagation()}>
          <PlateSplitSheet queueItemId={splitting} onClose={() => setSplitting(null)} />
        </div>
      )}
    </div>
  );
}
