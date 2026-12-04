import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Clock, Loader2, Scissors, X } from 'lucide-react';
import { api } from '../../api/client';
import type { PlateSplitOptions, PlateSplitWay } from '../../api/client';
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

/**
 * The matched parts of the plate (a lid and its base) that end up on printers
 * without the rest of their set: the names, or none when every printer gets
 * whole sets. Only sets the plate prints two parts or more of: splitting lids
 * alone over printers breaks nothing.
 */
function splitSets(
  options: PlateSplitOptions,
  way: PlateSplitWay,
  printers: number[],
): string[] {
  const names = new Map(options.pieces.map((p) => [p.part_id, p.name]));
  const broken: string[] = [];
  for (const set of options.sets) {
    const parts = set.parts.filter((p) => options.pieces.some((piece) => piece.part_id === p.part_id));
    if (parts.length < 2) continue;
    const byPrinter = new Map<number, Map<number, number>>();
    way.plates.forEach((plate, index) => {
      for (const piece of plate.pieces) {
        if (!parts.some((p) => p.part_id === piece.part_id)) continue;
        const counts = byPrinter.get(printers[index]) ?? new Map<number, number>();
        counts.set(piece.part_id, (counts.get(piece.part_id) ?? 0) + piece.pieces);
        byPrinter.set(printers[index], counts);
      }
    });
    const whole = [...byPrinter.values()].every((counts) => {
      const units = parts.map((p) => (counts.get(p.part_id) ?? 0) / p.per_unit);
      return units.every((u) => u === units[0]);
    });
    if (!whole) broken.push(parts.map((p) => names.get(p.part_id) ?? `#${p.part_id}`).join(' + '));
  }
  return broken;
}

interface PlateSplitSheetProps {
  /** The queue job of the plate (a waiting job of the product planner's). */
  queueItemId: number;
  onClose: () => void;
  /** After the split: the queue jobs made. */
  onSplit?: (split: number[]) => void;
}

function WayRow({
  way,
  selected,
  onSelect,
  index,
}: {
  way: PlateSplitWay;
  selected: boolean;
  onSelect: () => void;
  index: number;
}) {
  const { t } = useTranslation();
  return (
    <li>
      <button
        type="button"
        role="radio"
        aria-checked={selected}
        onClick={onSelect}
        data-testid={`plate-split-way-${index}`}
        className={`w-full text-left rounded-lg border px-3 py-2 min-h-[44px] flex items-start gap-3 transition-colors ${
          selected
            ? 'border-bambu-green bg-bambu-green/10'
            : 'border-bambu-dark-tertiary bg-bambu-dark/60 hover:border-bambu-gray'
        }`}
      >
        <span
          aria-hidden="true"
          className={`mt-1 w-4 h-4 rounded-full border-2 shrink-0 ${
            selected ? 'border-bambu-green bg-bambu-green' : 'border-bambu-gray'
          }`}
        />
        <span className="min-w-0 flex-1">
          <span className="block text-sm text-white font-medium">
            {t('plateSplit.way', { count: way.plates.length, time: formatDuration(way.duration_s) })}
          </span>
          <span className="block text-xs text-bambu-gray-light break-words">
            {way.plates.map((p) => `${shortName(p.filename)} (${piecesText(p.pieces)})`).join(' + ')}
          </span>
          {way.surplus.length > 0 && (
            <span className="mt-0.5 flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300">
              <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
              {t('plateMove.surplus', { pieces: piecesText(way.surplus) })}
            </span>
          )}
        </span>
      </button>
    </li>
  );
}

/**
 * Fork (products): split a waiting plate of the plan's into smaller plates of
 * its model (POST /products/queue-items/{id}/split). Lists the ways the
 * family's plates print the same pieces on two plates or more (nothing extra
 * first, then the fewest plates), and for the one picked a printer per plate:
 * the plate's own by default, any other of the same model its tags and the
 * model guard let it go on. Warns when matched parts (a lid and its base)
 * would print on different printers, or a printer is not connected. The plan
 * keeps the new plates as they are (split by hand). Opened from a plate's
 * details on the timeline and from an order's plates.
 */
export function PlateSplitSheet({ queueItemId, onClose, onSplit }: PlateSplitSheetProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const options = useQuery({
    queryKey: ['products', 'plate-split', queueItemId],
    queryFn: () => api.getPlateSplitOptions(queueItemId),
    staleTime: 0,
    retry: false,
  });
  const data = options.data;
  const [picked, setPicked] = useState(0);
  // Printer per plate of the way picked; unset: the plate's default (its first).
  const [chosen, setChosen] = useState<Record<number, number>>({});
  const way = data?.splittable ? (data.splits[picked] ?? null) : null;
  const printers = way ? way.plates.map((plate, index) => chosen[index] ?? plate.printers[0]) : [];
  const printerName = (id: number) => data?.printers.find((p) => p.id === id)?.name ?? `#${id}`;
  const offline = [...new Set(printers)].filter((id) => data?.printers.find((p) => p.id === id)?.available === false);
  const broken = data && way ? splitSets(data, way, printers) : [];

  const split = useMutation({
    mutationFn: () =>
      api.splitPlate(
        queueItemId,
        (way?.plates ?? []).map((plate, index) => ({ plate_id: plate.plate_id, printer_id: printers[index] })),
      ),
    onSuccess: (result) => {
      for (const key of [['queue'], ['products'], ['product'], ['base-sync']]) {
        queryClient.invalidateQueries({ queryKey: key });
      }
      showToast(t('plateSplit.done', { count: result.split.length }), 'success');
      onSplit?.(result.split);
      onClose();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  const overlayRef = useRef<HTMLDivElement>(null);
  const requestClose = useModalBehavior(onClose, overlayRef, { backCloses: 'narrow', busy: split.isPending });
  const selectClass =
    'min-w-0 w-full sm:w-auto rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 py-1.5 text-sm text-white min-h-[36px] pointer-coarse:min-h-[44px]';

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
        aria-labelledby="plate-split-title"
        data-testid="plate-split-sheet"
      >
        <div className="flex items-start gap-3 p-4 border-b border-bambu-dark-tertiary">
          <Scissors aria-hidden="true" className="w-5 h-5 mt-0.5 text-bambu-green shrink-0" />
          <div className="min-w-0 flex-1">
            <h3 id="plate-split-title" className="text-lg font-semibold text-white">
              {t('plateSplit.title')}
            </h3>
            {data && (
              <>
                <p className="text-sm text-bambu-gray-light break-words">
                  {shortName(data.filename)} · {piecesText(data.pieces)}
                </p>
                {data.printer_name && (
                  <p className="text-xs text-bambu-gray">
                    {t('plateSplit.now', {
                      printer: data.printer_name,
                      time: data.duration_s ? formatDuration(data.duration_s) : '–',
                    })}
                  </p>
                )}
              </>
            )}
          </div>
          <button
            type="button"
            onClick={requestClose}
            disabled={split.isPending}
            aria-label={t('common.close')}
            className="p-2 -m-2 text-bambu-gray hover:text-white pointer-coarse:min-h-[44px] pointer-coarse:min-w-[44px] flex items-center justify-center"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="p-4 overflow-y-auto space-y-3 flex-1 min-h-0">
          {options.isLoading ? (
            <div className="space-y-2" aria-hidden="true">
              {[0, 1].map((i) => (
                <div key={i} className="h-14 rounded-lg bg-bambu-dark-tertiary/60 animate-pulse" />
              ))}
            </div>
          ) : options.isError || !data ? (
            <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-red-500 dark:text-red-400">
              {options.error instanceof Error && options.error.message ? options.error.message : t('plateSplit.loadFailed')}
              <Button size="sm" variant="secondary" className={TOUCH} onClick={() => options.refetch()}>
                {t('products.qc.retry')}
              </Button>
            </div>
          ) : !data.splittable ? (
            <p role="status" className="text-sm text-bambu-gray">
              {t(`plateSplit.notSplittable.${data.reason ?? 'not_planned'}`, { model: data.model ?? '' })}
            </p>
          ) : (
            <>
              {data.products.length > 1 && (
                <p className="text-xs text-bambu-gray-light">
                  {t('plateMove.shared', { products: data.products.join(', ') })}
                </p>
              )}
              <div className="text-xs font-medium text-bambu-gray">{t('plateSplit.ways')}</div>
              <ul role="radiogroup" aria-label={t('plateSplit.ways')} className="space-y-1.5">
                {data.splits.map((candidate, index) => (
                  <WayRow
                    key={index}
                    index={index}
                    way={candidate}
                    selected={index === picked}
                    onSelect={() => {
                      setPicked(index);
                      setChosen({});
                    }}
                  />
                ))}
              </ul>

              {way && (
                <div className="space-y-2" data-testid="plate-split-where">
                  <div className="text-xs font-medium text-bambu-gray">{t('plateSplit.where')}</div>
                  <ul className="space-y-2">
                    {way.plates.map((plate, index) => {
                      const name = shortName(plate.filename);
                      return (
                        <li
                          key={`${plate.plate_id}-${index}`}
                          className="rounded-lg bg-bambu-dark/60 px-3 py-2 flex flex-col gap-1.5 sm:flex-row sm:items-center sm:gap-3"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="text-sm text-white break-words">{name}</div>
                            <div className="text-xs text-bambu-gray-light break-words">
                              {piecesText(plate.pieces)} · {formatDuration(plate.duration_s)}
                            </div>
                          </div>
                          {plate.printers.length > 1 ? (
                            <select
                              className={selectClass}
                              value={printers[index]}
                              disabled={split.isPending}
                              aria-label={t('plateSplit.printerFor', { plate: name })}
                              data-testid={`plate-split-printer-${index}`}
                              onChange={(e) => setChosen({ ...chosen, [index]: Number(e.target.value) })}
                            >
                              {plate.printers.map((id) => {
                                const printer = data.printers.find((p) => p.id === id);
                                return (
                                  <option key={id} value={id}>
                                    {printerName(id)}
                                    {printer && !printer.available ? ` (${t('plateMove.offline')})` : ''}
                                  </option>
                                );
                              })}
                            </select>
                          ) : (
                            <span className="text-sm text-bambu-gray-light">{printerName(printers[index])}</span>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                  <p className="flex items-start gap-1.5 text-xs text-bambu-gray-light">
                    <Clock aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                    {t('plateSplit.total', {
                      time: formatDuration(way.duration_s),
                      now: data.duration_s ? formatDuration(data.duration_s) : '–',
                    })}
                  </p>
                  {broken.map((parts) => (
                    <p
                      key={parts}
                      role="status"
                      className="flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300"
                      data-testid="plate-split-pairs"
                    >
                      <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                      {t('plateSplit.pairsSplit', { parts })}
                    </p>
                  ))}
                  {offline.map((id) => (
                    <p key={id} role="status" className="flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300">
                      <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
                      {t('plateMove.offlineWaits', { printer: printerName(id) })}
                    </p>
                  ))}
                </div>
              )}
              <p className="text-[11px] text-bambu-gray/80">{t('plateSplit.help')}</p>
            </>
          )}
        </div>

        <div className="p-4 border-t border-bambu-dark-tertiary flex gap-2 sm:justify-end max-sm:any-pointer-coarse:pb-8">
          <Button variant="secondary" className={`${TOUCH} flex-1 sm:flex-none`} onClick={requestClose} disabled={split.isPending}>
            {t('common.cancel')}
          </Button>
          <Button
            className={`${TOUCH} flex-1 sm:flex-none`}
            disabled={!way || split.isPending}
            onClick={() => way && split.mutate()}
            data-testid="plate-split-confirm"
          >
            {split.isPending && <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin" />}
            {way ? t('plateSplit.split', { count: way.plates.length }) : t('plateSplit.pick')}
          </Button>
        </div>
      </Card>
    </div>
  );
}
