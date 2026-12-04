import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowRightLeft, CheckCircle2, Info, Layers, Loader2, Tag, X } from 'lucide-react';
import { api } from '../../api/client';
import type { PlateMoveOptions, PlateMoveTarget } from '../../api/client';
import { Card } from '../Card';
import { Button } from '../Button';
import { useToast } from '../../contexts/ToastContext';
import { useModalBehavior } from '../../hooks/useModalBehavior';
import { formatDuration } from '../../utils/date';

const TOUCH = 'pointer-coarse:min-h-[44px]!';

/** "lid_x2" from "lid_x2.gcode.3mf". */
function shortName(filename: string | null | undefined): string {
  return (filename ?? '').replace(/(\.gcode)?\.3mf$|\.gcode$/i, '') || '?';
}

function piecesText(pieces: { name: string; pieces: number }[]): string {
  return pieces.map((p) => `${p.name} ×${p.pieces}`).join(' · ');
}

/** The tags and printers a target's tag note speaks of, for the translations. */
function tagValues(target: PlateMoveTarget): { tags: string; printers: string } {
  return { tags: (target.tag_names ?? []).join(', '), printers: (target.tag_printers ?? []).join(', ') };
}

/** Why a printer cannot take the plates: the tag note says which tags, when the tags refuse it. */
function refusalText(t: TFunction, target: PlateMoveTarget): string {
  if (target.reason === 'tags' && (target.tag_note === 'missing' || target.tag_note === 'exclusive')) {
    return t(`plateMove.tag.${target.tag_note}`, tagValues(target));
  }
  return t(`plateMove.reason.${target.reason ?? 'no_plate'}`, { model: target.model ?? '?', detail: target.detail ?? '' });
}

interface PlateMoveSheetProps {
  /** The queue job of the plate (a waiting job of the product planner's). */
  queueItemId: number;
  /** A printer to start from (the lane the plate was dropped on). */
  initialPrinterId?: number | null;
  onClose: () => void;
  /** After the move: the queue jobs made on the new printer. */
  onMoved?: (moved: number[]) => void;
}

function TargetRow({
  target,
  selected,
  onSelect,
}: {
  target: PlateMoveTarget;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t } = useTranslation();
  const reason = target.allowed ? null : refusalText(t, target);
  const offPreferred = target.allowed && target.tag_note === 'prefers';
  const plates = target.plates.map((p) => shortName(p.filename)).join(', ');
  return (
    <li>
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        disabled={!target.allowed}
        onClick={onSelect}
        data-testid={`plate-move-target-${target.printer_id}`}
        className={`w-full text-left rounded-lg border px-3 py-2 min-h-[44px] flex items-start gap-3 transition-colors ${
          selected
            ? 'border-bambu-green bg-bambu-green/10'
            : target.allowed
              ? 'border-bambu-dark-tertiary bg-bambu-dark/60 hover:border-bambu-gray'
              : 'border-transparent bg-bambu-dark/30 opacity-60 cursor-not-allowed'
        }`}
      >
        <span
          aria-hidden="true"
          className={`mt-1 w-4 h-4 rounded-full border-2 shrink-0 ${
            selected ? 'border-bambu-green bg-bambu-green' : 'border-bambu-gray'
          }`}
        />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-baseline gap-x-2">
            <span className="text-sm text-white font-medium">{target.name}</span>
            {target.model && <span className="text-xs text-bambu-gray">{target.model}</span>}
            {target.allowed && !target.available && (
              <span className="text-xs text-amber-600 dark:text-amber-300">{t('plateMove.offline')}</span>
            )}
          </span>
          {target.allowed ? (
            <>
              <span className="block text-xs text-bambu-gray-light break-words">
                {target.swap ? t('plateMove.printsAs', { plates }) : t('plateMove.samePlate')}
                {' · '}
                {formatDuration(target.duration_s)}
              </span>
              {offPreferred && (
                <span
                  className="flex items-start gap-1 text-xs text-amber-600 dark:text-amber-300 break-words"
                  data-testid={`plate-move-prefers-${target.printer_id}`}
                >
                  <Tag aria-hidden="true" className="w-3 h-3 mt-0.5 shrink-0" />
                  {t('plateMove.prefers', tagValues(target))}
                </span>
              )}
            </>
          ) : (
            <span className="block text-xs text-bambu-gray break-words">{reason}</span>
          )}
        </span>
      </button>
    </li>
  );
}

function Consequences({ options, target }: { options: PlateMoveOptions; target: PlateMoveTarget }) {
  const { t } = useTranslation();
  const warn = 'flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300';
  const ok = 'flex items-start gap-1.5 text-xs text-bambu-gray-light';
  return (
    <div className="space-y-1.5" data-testid="plate-move-consequences">
      {target.swap && (
        <div className={ok}>
          <Layers aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          <span className="break-words">
            {t('plateMove.newPlates', { model: target.model ?? '?' })}
            <ul className="mt-0.5 space-y-0.5">
              {target.plates.map((plate, index) => (
                <li key={`${plate.plate_id}-${index}`} className="text-white">
                  {shortName(plate.filename)}
                  <span className="text-bambu-gray">
                    {' · '}
                    {piecesText(plate.pieces)} · {formatDuration(plate.duration_s)}
                  </span>
                </li>
              ))}
            </ul>
          </span>
        </div>
      )}
      {target.split && (
        <p role="status" className={warn}>
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {t('plateMove.split', { count: target.plates.length, from: options.jobs.length })}
        </p>
      )}
      {target.surplus.length > 0 && (
        <p role="status" className={warn}>
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {t('plateMove.surplus', { pieces: piecesText(target.surplus) })}
        </p>
      )}
      {target.pairs === 'elsewhere' && (
        <p role="status" className={warn}>
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {t('plateMove.pairsElsewhere', { printer: target.name })}
        </p>
      )}
      {target.tag_note === 'prefers' && (
        <p className={ok} data-testid="plate-move-prefers-kept">
          <Tag aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          <span className="break-words">{t('plateMove.prefersKept', tagValues(target))}</span>
        </p>
      )}
      {target.pairs === 'here' && (
        <p className={ok}>
          <CheckCircle2 aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0 text-bambu-green" />
          {t('plateMove.pairsHere', { printer: target.name })}
        </p>
      )}
      {!target.available && (
        <p role="status" className={warn}>
          <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {t('plateMove.offlineWaits', { printer: target.name })}
        </p>
      )}
    </div>
  );
}

/**
 * Fork (products): move a waiting plate of the plan's to any printer, of any
 * model (POST /products/queue-items/{id}/move). Each printer says which of
 * its model's plates would print the same pieces there, or why it cannot;
 * the one picked says what the move changes: other plates (another model),
 * more plates than now, pieces nobody asked for, and whether matched parts
 * still make a set there. The waiting plates of the same set move along.
 * Opened from a plate's details on the timeline, by dropping a plate on
 * another printer's lane, and from an order's plates.
 */
export function PlateMoveSheet({ queueItemId, initialPrinterId = null, onClose, onMoved }: PlateMoveSheetProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const options = useQuery({
    queryKey: ['products', 'plate-move', queueItemId],
    queryFn: () => api.getPlateMoveOptions(queueItemId),
    staleTime: 0,
    retry: false,
  });
  const [picked, setPicked] = useState<number | null>(initialPrinterId);
  const target = options.data?.targets.find((p) => p.printer_id === picked && p.allowed) ?? null;
  const move = useMutation({
    mutationFn: (printerId: number) => api.movePlate(queueItemId, printerId),
    onSuccess: (result, printerId) => {
      for (const key of [['queue'], ['products'], ['product'], ['base-sync']]) {
        queryClient.invalidateQueries({ queryKey: key });
      }
      const name = options.data?.targets.find((p) => p.printer_id === printerId)?.name ?? `#${printerId}`;
      showToast(t('plateMove.moved', { printer: name }), 'success');
      onMoved?.(result.moved);
      onClose();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  const overlayRef = useRef<HTMLDivElement>(null);
  const requestClose = useModalBehavior(onClose, overlayRef, { backCloses: 'narrow', busy: move.isPending });
  const data = options.data;
  const together = data ? data.jobs.slice(1) : [];
  // A required tag keeps the plates off printers: say once which printer would have to give it priority.
  const tagHint = data?.targets.find((p) => !p.allowed && p.tag_note === 'missing' && (p.tag_printers ?? []).length > 0);

  return (
    <div
      ref={overlayRef}
      className="fixed inset-0 z-[60] bg-black/50 flex items-end sm:items-center justify-center sm:p-4"
      onClick={requestClose}
    >
      <Card
        tabIndex={-1}
        className="outline-none w-full sm:max-w-lg max-h-[92dvh] flex flex-col rounded-b-none sm:rounded-b-xl"
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="plate-move-title"
        data-testid="plate-move-sheet"
      >
        <div className="flex items-start gap-3 p-4 border-b border-bambu-dark-tertiary">
          <ArrowRightLeft aria-hidden="true" className="w-5 h-5 mt-0.5 text-bambu-green shrink-0" />
          <div className="min-w-0 flex-1">
            <h3 id="plate-move-title" className="text-lg font-semibold text-white">
              {t('plateMove.title')}
            </h3>
            {data && (
              <>
                <p className="text-sm text-bambu-gray-light break-words">
                  {shortName(data.jobs[0]?.filename)} · {piecesText(data.jobs[0]?.pieces ?? [])}
                </p>
                {data.printer_name && (
                  <p className="text-xs text-bambu-gray">{t('plateMove.now', { printer: data.printer_name })}</p>
                )}
              </>
            )}
          </div>
          <button
            type="button"
            onClick={requestClose}
            disabled={move.isPending}
            aria-label={t('common.close')}
            className="p-2 -m-2 text-bambu-gray hover:text-white pointer-coarse:min-h-[44px] pointer-coarse:min-w-[44px] flex items-center justify-center"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-4 overflow-y-auto space-y-3 flex-1 min-h-0">
          {options.isLoading ? (
            <div className="space-y-2" aria-hidden="true">
              {[0, 1, 2].map((i) => (
                <div key={i} className="h-12 rounded-lg bg-bambu-dark-tertiary/60 animate-pulse" />
              ))}
            </div>
          ) : options.isError || !data ? (
            <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-red-500 dark:text-red-400">
              {options.error instanceof Error && options.error.message ? options.error.message : t('plateMove.loadFailed')}
              <Button size="sm" variant="secondary" className={TOUCH} onClick={() => options.refetch()}>
                {t('products.qc.retry')}
              </Button>
            </div>
          ) : !data.movable ? (
            <p role="status" className="text-sm text-bambu-gray">
              {t(`plateMove.notMovable.${data.reason ?? 'not_planned'}`)}
            </p>
          ) : (
            <>
              {together.length > 0 && (
                <p className="text-xs text-bambu-gray-light" data-testid="plate-move-together">
                  {t('plateMove.together', {
                    plates: together.map((job) => `${shortName(job.filename)} (${piecesText(job.pieces)})`).join(', '),
                  })}
                </p>
              )}
              {data.products.length > 1 && (
                <p className="text-xs text-bambu-gray-light">
                  {t('plateMove.shared', { products: data.products.join(', ') })}
                </p>
              )}
              <ul role="radiogroup" aria-label={t('plateMove.targets')} className="space-y-1.5">
                {data.targets.map((p) => (
                  <TargetRow
                    key={p.printer_id}
                    target={p}
                    selected={p.printer_id === picked}
                    onSelect={() => setPicked(p.printer_id)}
                  />
                ))}
              </ul>
              {target && <Consequences options={data} target={target} />}
              {tagHint && (
                <p className="flex items-start gap-1.5 text-xs text-bambu-gray-light" data-testid="plate-move-tag-hint">
                  <Info aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                  <span className="break-words">
                    {t('plateMove.tag.missingHint', { ...tagValues(tagHint), option: t('printerTags.priority') })}
                  </span>
                </p>
              )}
              <p className="text-[11px] text-bambu-gray/80">{t('plateMove.help')}</p>
            </>
          )}
        </div>

        <div className="p-4 border-t border-bambu-dark-tertiary flex gap-2 sm:justify-end max-sm:any-pointer-coarse:pb-8">
          <Button variant="secondary" className={`${TOUCH} flex-1 sm:flex-none`} onClick={requestClose} disabled={move.isPending}>
            {t('common.cancel')}
          </Button>
          <Button
            className={`${TOUCH} flex-1 sm:flex-none`}
            disabled={!target || move.isPending || !data?.movable}
            onClick={() => target && move.mutate(target.printer_id)}
            data-testid="plate-move-confirm"
          >
            {move.isPending && <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin" />}
            {target ? t('plateMove.move', { printer: target.name }) : t('plateMove.pick')}
          </Button>
        </div>
      </Card>
    </div>
  );
}
