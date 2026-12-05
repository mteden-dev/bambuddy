import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import type { MutableRefObject, ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Archive, Check, ImageOff, Info, Loader2, PackageCheck } from 'lucide-react';
import { api } from '../../api/client';
import type { BaseOrder, BaseOrderAcceptProduct, BaseOrderChoice, ProductDetail } from '../../api/client';
import { Button } from '../Button';
import { PieceStepper } from './PieceStepper';
import { useToast } from '../../contexts/ToastContext';
import { useUndoToast } from '../../hooks/useUndoToast';
import { heldLines, linesHad, sendLabel, wantedUnits } from '../../utils/baseOrders';
import type { HeldLine } from '../../utils/baseOrders';
import { invalidatePlanQueries } from '../../utils/products';

const TOUCH = 'any-pointer-coarse:min-h-[44px]!';
// A draft's change is saved this long after the last tap.
const SAVE_AFTER_MS = 400;
// What the operator already has: the opposite of printing, so never green.
const HAVE_TEXT = 'text-sky-700 dark:text-sky-300';
// Mirrors PieceStepper: above this a count is a − n + stepper, not segments.
const SEGMENTS_UP_TO = 4;

interface Choice {
  units: number;
  have: Record<number, number>;
}

/** What the row's Print asks of an open panel: the choices on screen, unsaved ones too. */
export interface OrderPartsControls {
  /** Stops a pending save, waits for one under way and gives every product's and line's choice (null: not all known). */
  flush: () => Promise<BaseOrderChoice | null>;
}

/**
 * One card of the panel, a product (`p:<id>`, a Choice) or a line no product is
 * mapped to yet (`l:<key>`, the units had): both are kept the same way.
 */
interface Handle<C> {
  flush(): Promise<C | null>;
  /** An order in production: the change on screen not applied yet, and the applied choice it replaces. */
  pending(): { choice: C; before: C } | null;
  /** The server holds this choice now (applied, or undone to it); `show` puts it on screen too. */
  settle(c: C, show: boolean): void;
}

interface Change {
  id: string;
  choice: unknown;
  before: unknown;
}

function pieceList(have: Record<number, number>): { part_id: number; pieces: number }[] {
  return Object.entries(have)
    .filter(([, pieces]) => pieces > 0)
    .map(([partId, pieces]) => ({ part_id: Number(partId), pieces }));
}

/** `had`: what was on screen before (an order in production): only the difference is applied. */
function toBody(productId: number, c: Choice, had?: Choice): BaseOrderAcceptProduct {
  return {
    product_id: productId,
    units: c.units,
    have: pieceList(c.have),
    ...(had ? { had: pieceList(had.have) } : {}),
  };
}

const productId = (id: number) => `p:${id}`;
const lineId = (key: string) => `l:${key}`;

/**
 * The cards' choices as one accept/draft body (what has no card is left out). `from`: an order in
 * production, the choices they replace, so pieces printed meanwhile are not given up.
 */
function bodyOf(choices: [string, unknown][], from?: Map<string, unknown>): BaseOrderChoice {
  const products: BaseOrderAcceptProduct[] = [];
  const lines: { key: string; have: number }[] = [];
  for (const [id, c] of choices) {
    if (id.startsWith('p:')) {
      products.push(toBody(Number(id.slice(2)), c as Choice, from?.get(id) as Choice | undefined));
    } else lines.push({ key: id.slice(2), have: c as number });
  }
  return { ...(products.length ? { products } : {}), ...(lines.length ? { lines } : {}) };
}

function toggled(current: Set<string>, id: string, on: boolean): Set<string> {
  if (current.has(id) === on) return current;
  const next = new Set(current);
  if (on) next.add(id);
  else next.delete(id);
  return next;
}

interface OrderPartsPanelProps {
  order: BaseOrder;
  canAct: boolean;
  /** Send the order to production (a waiting one): the choices on screen are printed. */
  onPrint: () => void;
  printing: boolean;
  /** Take an accepted order out of production (asks first). */
  onWithdraw: () => void;
  /** Filled by the panel: the row's own Print sends what is on screen too. */
  controls?: MutableRefObject<OrderPartsControls | null>;
  /** A choice is being saved (Print waits for it). */
  onSavingChange?: (saving: boolean) => void;
}

function asNumbers(record: Record<string, number> | undefined | null): Record<number, number> {
  return Object.fromEntries(Object.entries(record ?? {}).map(([k, v]) => [Number(k), v]));
}

/**
 * Fork (Base sync): an order's parts, opened under its row. Per product the
 * operator marks what is there already (whole products, loose parts), and per
 * line no product is mapped to yet (made by hand, not sliced yet) how many
 * they have; what is left to print is only read. On a waiting order this is
 * saved by itself as a draft (nothing goes to stock or the queue until it is
 * sent); on one in production each change replans, so it waits for the one
 * "Apply" under all the cards, which sends every change at once, with "Undo".
 *
 * Bambuddy takes nothing off a product's shelf by itself: pieces lying there
 * are offered ("on the shelf: 2 · use") and count once marked. In production
 * "I have" is everything that counts for the order, what was printed for it
 * too, so all of it can be lowered (to the shelf, printed again) or raised.
 */
export function OrderPartsPanel({
  order,
  canAct,
  onPrint,
  printing,
  onWithdraw,
  controls,
  onSavingChange,
}: OrderPartsPanelProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const undoToast = useUndoToast();
  const [showInfo, setShowInfo] = useState(false);
  const [savingIds, setSavingIds] = useState<Set<string>>(() => new Set());
  const [unappliedIds, setUnappliedIds] = useState<Set<string>>(() => new Set());
  const [applying, setApplying] = useState(false);
  // The last Apply went through and nothing changed since.
  const [applied, setApplied] = useState(false);
  const handles = useRef(new Map<string, Handle<unknown>>());
  const accepted = order.state === 'accepted';
  const waiting = order.state === 'new' || order.state === 'skipped';
  const wanted = wantedUnits(order);
  const productIds = [...wanted.keys()];
  const lines = heldLines(order);
  const had = linesHad(order);
  const ids = [...productIds.map(productId), ...lines.map((line) => lineId(line.key))];
  const nameOf = new Map(
    order.lines.filter((l) => l.product_id != null).map((l) => [l.product_id as number, l]),
  );
  const saving = savingIds.size > 0;
  const unapplied = accepted && unappliedIds.size > 0;
  const orderId = order.order_id;

  const register = useCallback((id: string, handle: Handle<unknown> | null) => {
    if (handle) handles.current.set(id, handle);
    else handles.current.delete(id);
  }, []);
  const onSaving = useCallback((id: string, busy: boolean) => {
    setSavingIds((current) => toggled(current, id, busy));
  }, []);
  const onUnapplied = useCallback((id: string, on: boolean) => {
    setUnappliedIds((current) => toggled(current, id, on));
  }, []);

  useEffect(() => {
    if (unapplied) setApplied(false);
  }, [unapplied]);

  // Undo goes through the API: it works when the row has left the list or the panel is closed.
  const undo = (changes: Change[]) => {
    for (const c of changes) handles.current.get(c.id)?.settle(c.before, true);
    setApplied(false);
    api
      .acceptBaseOrder(
        orderId,
        bodyOf(
          changes.map((c) => [c.id, c.before]),
          new Map(changes.map((c) => [c.id, c.choice])),
        ),
      )
      .then(() => invalidatePlanQueries(queryClient))
      .catch((e: Error) => showToast(e.message, 'error'));
  };

  /** Every card's change in one go: one replan, one Undo. */
  const apply = async () => {
    const changes: Change[] = ids.flatMap((id) => {
      const p = handles.current.get(id)?.pending();
      return p ? [{ id, ...p }] : [];
    });
    if (changes.length === 0) return;
    setApplying(true);
    try {
      const sent = await api.acceptBaseOrder(
        orderId,
        bodyOf(
          changes.map((c) => [c.id, c.choice]),
          new Map(changes.map((c) => [c.id, c.before])),
        ),
      );
      // What is on screen counts from here at once, not from when the list is read again.
      for (const c of changes) handles.current.get(c.id)?.settle(c.choice, false);
      setApplied(true);
      invalidatePlanQueries(queryClient);
      undoToast(t(sent.ready && !order.ready ? 'baseSync.toast.ready' : 'baseSync.parts.changed'), () => undo(changes));
    } catch (e) {
      showToast((e as Error).message, 'error');
    } finally {
      setApplying(false);
    }
  };

  const idsKey = JSON.stringify(ids);
  useEffect(() => {
    if (!controls) return;
    controls.current = {
      flush: async () => {
        const all = JSON.parse(idsKey) as string[];
        const choices = await Promise.all(all.map((id) => handles.current.get(id)?.flush() ?? Promise.resolve(null)));
        return choices.every((c) => c != null) ? bodyOf(all.map((id, i) => [id, choices[i]])) : null;
      },
    };
    return () => {
      controls.current = null;
    };
  }, [controls, idsKey]);

  useEffect(() => {
    onSavingChange?.(saving);
  }, [saving, onSavingChange]);
  // Closed while saving: the row's Print does not wait for a panel that is gone.
  useEffect(() => () => onSavingChange?.(false), [onSavingChange]);

  return (
    <div className="mt-3 border-t border-bambu-dark-tertiary pt-3 space-y-3" onClick={(e) => e.stopPropagation()}>
      <div className="flex items-start gap-1 text-xs text-bambu-gray">
        <span className="flex-1 py-1">{t(waiting ? 'baseSync.parts.hintWaiting' : 'baseSync.partsHintAccepted')}</span>
        <button
          type="button"
          onClick={() => setShowInfo((v) => !v)}
          aria-expanded={showInfo}
          aria-label={t('baseSync.acceptModal.more')}
          className="p-2 -m-1.5 any-pointer-coarse:min-h-[44px] any-pointer-coarse:min-w-[44px] flex items-center justify-center text-bambu-gray hover:text-white"
        >
          <Info className="w-4 h-4" />
        </button>
      </div>
      {showInfo && <p className="text-xs text-bambu-gray-light">{t('baseSync.parts.info')}</p>}
      <div className="grid gap-3 xl:grid-cols-2 items-start">
        {productIds.map((id) => (
          <ProductParts
            key={productId(id)}
            order={order}
            productId={id}
            name={nameOf.get(id)?.product_name ?? nameOf.get(id)?.name ?? `#${id}`}
            thumbnail={
              nameOf.get(id)?.has_thumbnail
                ? api.getProductThumbnailUrl(id, nameOf.get(id)?.thumbnail_version ?? null)
                : null
            }
            wanted={wanted.get(id) ?? 0}
            canAct={canAct && (waiting || accepted)}
            register={register}
            onSaving={onSaving}
            onUnapplied={onUnapplied}
          />
        ))}
        {lines.map((line) => (
          <LineParts
            key={lineId(line.key)}
            order={order}
            line={line}
            had={had.get(line.key) ?? 0}
            canAct={canAct && (waiting || accepted)}
            register={register}
            onSaving={onSaving}
            onUnapplied={onUnapplied}
          />
        ))}
      </div>
      {waiting && order.draft?.nothing_to_print && (
        <p role="status" className={`flex items-start gap-2 text-sm ${HAVE_TEXT}`}>
          <PackageCheck aria-hidden="true" className="w-4 h-4 mt-0.5 shrink-0" />
          {t('baseSync.parts.orderNothing')}
        </p>
      )}
      {canAct && (
        <div
          className={`flex flex-wrap items-center justify-end gap-2 ${
            // A change waiting: the bar stays in sight while the products scroll (clear of the bug disc on wide screens).
            unapplied
              ? 'sticky bottom-0 z-10 -mx-3 px-3 py-2 border-t border-bambu-dark-tertiary bg-bambu-dark-secondary min-[1144px]:pr-16'
              : ''
          }`}
        >
          {accepted && (
            <Button variant="ghost" className={`${TOUCH} text-red-500 mr-auto`} onClick={onWithdraw}>
              {t('baseSync.withdraw')}
            </Button>
          )}
          {accepted && applied && !unapplied && (
            <span role="status" className="flex items-center gap-1 text-sm text-bambu-gray-light">
              <Check aria-hidden="true" className="w-4 h-4 text-bambu-green" />
              {t('baseSync.partsApplied')}
            </span>
          )}
          {unapplied && (
            <Button className={TOUCH} disabled={applying} onClick={apply}>
              {applying && <Loader2 className="w-4 h-4 animate-spin" />}
              {t('baseSync.partsApply')}
            </Button>
          )}
          {waiting && (
            <Button className={TOUCH} onClick={onPrint} disabled={printing || saving}>
              {printing || saving ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                order.draft?.nothing_to_print && <PackageCheck className="w-4 h-4" />
              )}
              {t(sendLabel(order))}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

interface CardProps {
  register: (id: string, handle: Handle<unknown> | null) => void;
  onSaving: (id: string, saving: boolean) => void;
  /** An order in production: this card has a change not applied yet. */
  onUnapplied: (id: string, unapplied: boolean) => void;
}

/**
 * A card's choice kept with the server: on a waiting order saved by itself as
 * the draft (a moment after the last tap, one save at a time); on one in
 * production held until the panel's Apply. A change from elsewhere shows at
 * once unless one here is not saved yet: then it says so instead.
 */
function useSyncedChoice<C>({
  id,
  server,
  keyOf,
  save,
  accepted,
  register,
  onSaving,
  onUnapplied,
}: CardProps & {
  id: string;
  /** The choice the server holds (null: not known yet). */
  server: C | null;
  /** Comparable form of a choice. */
  keyOf: (c: C | null) => string | null;
  /** Saves a waiting order's draft with this choice. */
  save: (c: C) => Promise<unknown>;
  accepted: boolean;
}) {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [choice, setChoice] = useState<C | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  // The order changed in Base under a choice not saved yet.
  const [stale, setStale] = useState(false);
  // A new baseline (applied from the panel) shows at once.
  const [, rerender] = useReducer((n: number) => n + 1, 0);

  const choiceRef = useRef<C | null>(null);
  choiceRef.current = choice;
  // The server's choice the one on screen started from, and the drafts sent since (their echo is ours).
  const baseline = useRef<C | null>(null);
  const sent = useRef(new Set<string>());
  // A waiting order's draft: one save at a time, a change made meanwhile waits here, only the latest.
  const inFlight = useRef<Promise<void> | null>(null);
  const queued = useRef<C | null>(null);
  const timer = useRef<number | null>(null);
  const latest = useRef({ accepted, save });
  latest.current = { accepted, save };

  const serverKey = keyOf(server);

  const start = (c: C) => {
    sent.current.add(keyOf(c) as string);
    setSaving(true);
    inFlight.current = latest.current
      .save(c)
      .then(() => {
        setSaved(true);
        invalidatePlanQueries(queryClient);
      })
      .catch((e: Error) => {
        sent.current.delete(keyOf(c) as string);
        showToast(e.message, 'error');
      })
      .finally(() => {
        inFlight.current = null;
        const next = queued.current;
        queued.current = null;
        if (next != null && !latest.current.accepted) start(next);
        else setSaving(false);
      });
  };
  // Sent to production meanwhile: the change waits for Apply instead.
  const enqueue = (c: C) => {
    if (latest.current.accepted) return;
    if (inFlight.current) queued.current = c;
    else start(c);
  };
  const cancelTimer = () => {
    if (timer.current != null) window.clearTimeout(timer.current);
    timer.current = null;
  };

  // Follows the server: a fresh choice when it changed and nothing here is unsaved;
  // a note instead of overwriting what the operator is changing.
  useEffect(() => {
    if (server == null) return;
    const mine = keyOf(choiceRef.current);
    if (baseline.current === null) {
      baseline.current = server;
      setChoice(server);
      return;
    }
    if (serverKey === keyOf(baseline.current)) return;
    if (sent.current.has(serverKey as string) || serverKey === mine) {
      // Our own save came back.
      baseline.current = server;
      setStale(false);
      return;
    }
    const unsaved =
      mine !== keyOf(baseline.current) || timer.current != null || queued.current != null || inFlight.current != null;
    if (!unsaved) {
      baseline.current = server;
      sent.current.clear();
      setChoice(server);
      return;
    }
    setStale(true);
    // Only the server's answer matters here; `server` is rebuilt every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverKey]);

  const reload = () => {
    if (server == null) return;
    cancelTimer();
    queued.current = null;
    baseline.current = server;
    sent.current.clear();
    setChoice(server);
    setStale(false);
  };

  useEffect(() => {
    onSaving(id, saving);
  }, [id, saving, onSaving]);

  useEffect(() => {
    const handle: Handle<C> = {
      flush: async () => {
        // Print sends the choice itself: a draft save not yet sent is dropped, one under way is waited for.
        cancelTimer();
        queued.current = null;
        while (inFlight.current) await inFlight.current;
        const c = choiceRef.current;
        if (c == null) return null;
        sent.current.add(keyOf(c) as string);
        return c;
      },
      pending: () => {
        const c = choiceRef.current;
        const before = baseline.current;
        if (!latest.current.accepted || c == null || before == null || keyOf(c) === keyOf(before)) return null;
        return { choice: c, before };
      },
      settle: (c, show) => {
        baseline.current = c;
        if (show) {
          cancelTimer();
          setChoice(c);
        }
        setStale(false);
        rerender();
      },
    };
    register(id, handle as Handle<unknown>);
    return () => register(id, null);
    // keyOf is a module function; the handle reads everything else through refs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, register]);

  useEffect(() => () => cancelTimer(), []);

  const change = (next: C) => {
    setChoice(next);
    setSaved(false);
    if (accepted) return; // applied with "Apply": each change replans
    cancelTimer();
    timer.current = window.setTimeout(() => {
      timer.current = null;
      enqueue(next);
    }, SAVE_AFTER_MS);
  };

  // An order in production: a change not applied yet (the panel's one Apply sends it).
  const unapplied = accepted && choice != null && keyOf(choice) !== keyOf(baseline.current);
  useEffect(() => {
    onUnapplied(id, unapplied);
  }, [id, unapplied, onUnapplied]);
  useEffect(() => () => onUnapplied(id, false), [id, onUnapplied]);

  // A draft's "Saved" means nothing once the order is in production.
  return { choice, change, saving, saved: saved && !accepted, stale, reload };
}

interface ProductPartsProps extends CardProps {
  order: BaseOrder;
  productId: number;
  name: string;
  thumbnail: string | null;
  wanted: number;
  canAct: boolean;
}

/**
 * The choice the server holds for one product: the draft of a waiting order; on one in production
 * all that counts for it, the pieces marked as had or, more, its parts there (printed for it).
 */
function serverChoice(order: BaseOrder, productId: number, wanted: number, product: ProductDetail): Choice {
  const waiting = order.state !== 'accepted';
  const held = waiting ? asNumbers(order.draft?.held) : asNumbers(order.held);
  const onHand = waiting ? asNumbers(order.draft?.on_hand) : asNumbers(order.on_hand);
  const progress = waiting ? undefined : order.progress.find((p) => p.product_id === productId);
  const units = Math.max(0, wanted - (held[productId] ?? 0));
  const have: Record<number, number> = {};
  for (const part of product.parts) {
    const there = progress?.parts.find((p) => p.part_id === part.id)?.ready ?? 0;
    const n = Math.max(onHand[part.id] ?? 0, Math.min(there, units * part.quantity));
    if (n > 0) have[part.id] = n;
  }
  return { units, have };
}

/** Comparable form of a choice: no zero counts, parts in order. */
function keyOf(c: Choice | null): string | null {
  if (!c) return null;
  const have = Object.entries(c.have)
    .filter(([, n]) => n > 0)
    .map(([k, n]) => [Number(k), n])
    .sort((a, b) => a[0] - b[0]);
  return JSON.stringify([c.units, have]);
}

function countKey(n: number | null): string | null {
  return n == null ? null : String(n);
}

function ProductParts({
  order,
  productId,
  name,
  thumbnail,
  wanted,
  canAct,
  register,
  onSaving,
  onUnapplied,
}: ProductPartsProps) {
  const { t } = useTranslation();
  const accepted = order.state === 'accepted';
  const orderId = order.order_id;
  const { data: product, isLoading, isError, refetch } = useQuery({
    queryKey: ['product', productId],
    queryFn: () => api.getProduct(productId),
  });
  const server = product ? serverChoice(order, productId, wanted, product) : null;
  const { choice, change, saving, saved, stale, reload } = useSyncedChoice<Choice>({
    id: `p:${productId}`,
    server,
    keyOf,
    save: (c) => api.saveBaseOrderDraft(orderId, { products: [toBody(productId, c)] }),
    accepted,
    register,
    onSaving,
    onUnapplied,
  });
  // Pieces of a part on the product's shelf: offered, never counted until marked.
  const onShelf = (partId: number) => order.shelf?.[String(partId)] ?? 0;
  const printingOn = (partId: number) =>
    (product?.jobs ?? []).find((j) => j.status === 'printing' && j.pieces.some((p) => p.part_id === partId))
      ?.printer_name;

  const held = choice ? wanted - choice.units : 0;
  const rows = (product?.parts ?? []).map((part) => {
    const needed = (choice?.units ?? 0) * part.quantity;
    const have = Math.min(choice?.have[part.id] ?? 0, needed);
    return { part, needed, have, toPrint: needed - have };
  });
  const nothingLeft = choice != null && (choice.units === 0 || (rows.length > 0 && rows.every((r) => r.toPrint === 0)));
  const touched = choice != null && (held > 0 || Object.values(choice.have).some((n) => n > 0));
  // A full set of every part marked is a finished product too: "Whole product" counts it.
  const fromParts =
    choice != null && choice.units > 0 && rows.length > 0
      ? Math.min(...rows.map(({ part, have }) => Math.floor(have / Math.max(1, part.quantity))))
      : 0;
  const wholeThere = held + fromParts;
  const wholeToPrint = (choice?.units ?? 0) - fromParts;

  const setHeld = (n: number, have: Record<number, number> | undefined = choice?.have) => {
    if (!choice || !have) return;
    const units = wanted - n;
    // Fewer to make: loose pieces cannot exceed what those need.
    change({
      units,
      have: Object.fromEntries(
        Object.entries(have).map(([partId, pieces]) => {
          const part = product?.parts.find((p) => p.id === Number(partId));
          return [partId, part ? Math.min(pieces, units * part.quantity) : pieces];
        }),
      ),
    });
  };

  // "Whole product" set to n. Fewer takes the finished ones marked first, then a full set of
  // parts each, so they print again. More brings back first the sets of parts the server counts
  // (printed for the order, marked before), so down and up again changes nothing; the rest are
  // finished ones taken out of printing.
  const setWhole = (n: number) => {
    if (!choice || n === wholeThere) return;
    if (n > wholeThere) {
      const back = rows.map(({ part, needed, have }) => ({
        part,
        pieces: Math.max(have, Math.min(server?.have[part.id] ?? 0, needed)),
      }));
      const sets = Math.min(
        n - held,
        back.length > 0 ? Math.min(...back.map(({ part, pieces }) => Math.floor(pieces / Math.max(1, part.quantity)))) : 0,
      );
      if (sets <= fromParts) {
        setHeld(held + n - wholeThere);
        return;
      }
      const have = Object.fromEntries(
        rows.map(({ part, have: had }) => [part.id, Math.max(had, sets * part.quantity)]),
      );
      if (held + sets >= n) change({ ...choice, have });
      else setHeld(n - sets, have);
      return;
    }
    const fromHeld = Math.min(wholeThere - n, held);
    const sets = wholeThere - n - fromHeld;
    change({
      units: choice.units + fromHeld,
      have: Object.fromEntries(rows.map(({ part, have }) => [part.id, Math.max(0, have - sets * part.quantity)])),
    });
  };

  return (
    <div className="rounded-lg bg-bambu-dark/60 p-3">
      <div className="flex items-center gap-3">
        {thumbnail ? (
          <img src={thumbnail} alt="" loading="lazy" className="w-12 h-12 rounded-lg object-cover bg-bambu-dark shrink-0" />
        ) : (
          <div className="w-12 h-12 rounded-lg bg-bambu-dark flex items-center justify-center shrink-0">
            <ImageOff className="w-5 h-5 text-bambu-gray" />
          </div>
        )}
        <span className="text-white font-medium flex-1 min-w-0 break-words">{name}</span>
      </div>
      {isLoading && (
        <div className="mt-3 space-y-2" aria-hidden="true">
          {[0, 1, 2].map((i) => (
            <div key={i} className="h-11 rounded bg-bambu-dark-tertiary/60 animate-pulse" />
          ))}
        </div>
      )}
      {isError && (
        <div role="alert" className="mt-3 flex items-center gap-2 text-sm text-red-400">
          {t('baseSync.acceptModal.loadFailed')}
          <Button size="sm" variant="secondary" className={TOUCH} onClick={() => refetch()}>
            {t('products.qc.retry')}
          </Button>
        </div>
      )}
      {stale && <StaleNote onReload={reload} />}
      {product && choice && (
        <div className="mt-3">
          <ColumnHeads />
          <PartsRow
            label={t('baseSync.parts.whole')}
            meta={t('baseSync.parts.ordered', { n: wanted })}
            strong
            toPrint={t('baseSync.parts.units', { n: wholeToPrint })}
            toPrintLabel={t('baseSync.parts.productToPrint', { name, n: wholeToPrint })}
            printing={wholeToPrint > 0}
          >
            <PieceStepper
              label={t('baseSync.parts.wholeLabel', { name })}
              max={wanted}
              value={wholeThere}
              tone="shelf"
              disabled={!canAct}
              onChange={setWhole}
            />
            {canAct && wanted > SEGMENTS_UP_TO && (
              <AllButton disabled={wholeThere >= wanted} onClick={() => setWhole(wanted)} />
            )}
          </PartsRow>
          {choice.units > 0 && (
            <>
              <p className="border-t border-bambu-dark-tertiary pt-2 pb-1 text-xs text-bambu-gray">
                {t('baseSync.parts.partsCaption', { n: choice.units })}
              </p>
              {rows.map(({ part, needed, have, toPrint }) => {
                const busy = accepted ? printingOn(part.id) : undefined;
                const shelf = onShelf(part.id);
                const setHave = (pieces: number) => change({ ...choice, have: { ...choice.have, [part.id]: pieces } });
                return (
                  <PartsRow
                    key={part.id}
                    label={part.name}
                    meta={t('baseSync.parts.needed', { needed })}
                    suggestion={
                      shelf > 0 && toPrint > 0 ? (
                        <ShelfButton
                          pieces={shelf}
                          label={t('baseSync.parts.useShelfLabel', { n: Math.min(shelf, toPrint), part: part.name })}
                          disabled={!canAct}
                          onClick={() => setHave(Math.min(needed, have + shelf))}
                        />
                      ) : null
                    }
                    warning={busy && have > 0 ? t('baseSync.parts.alreadyPrinting', { part: part.name, printer: busy }) : null}
                    toPrint={String(toPrint)}
                    toPrintLabel={t('baseSync.parts.partToPrint', { part: part.name, n: toPrint })}
                    printing={toPrint > 0}
                  >
                    <PieceStepper
                      label={t('baseSync.acceptModal.haveLabel', { part: part.name, name })}
                      max={needed}
                      value={have}
                      tone="shelf"
                      disabled={!canAct}
                      onChange={setHave}
                    />
                    {canAct && needed > SEGMENTS_UP_TO && <AllButton disabled={have >= needed} onClick={() => setHave(needed)} />}
                  </PartsRow>
                );
              })}
            </>
          )}
          {nothingLeft && (
            <HaveNote>{t(choice.units === 0 ? 'baseSync.parts.haveWhole' : 'baseSync.parts.haveAllParts')}</HaveNote>
          )}
          <SaveBar
            saving={saving}
            saved={saved}
            // In production "I have" holds what was printed too: clearing it all at once would print it again.
            onClear={canAct && touched && !accepted ? () => change({ units: wanted, have: {} }) : null}
          />
        </div>
      )}
    </div>
  );
}

interface LinePartsProps extends CardProps {
  order: BaseOrder;
  line: HeldLine;
  /** Units the server holds as had (the draft of a waiting order, what an accepted one applies). */
  had: number;
  canAct: boolean;
}

/**
 * A line no product is mapped to yet (made by hand, not sliced yet), held like
 * a product: Bambuddy prints nothing for it, and the order is ready once all of
 * it is had.
 */
function LineParts({ order, line, had, canAct, register, onSaving, onUnapplied }: LinePartsProps) {
  const { t } = useTranslation();
  const orderId = order.order_id;
  const { choice, change, saving, saved, stale, reload } = useSyncedChoice<number>({
    id: `l:${line.key}`,
    server: had,
    keyOf: countKey,
    save: (have) => api.saveBaseOrderDraft(orderId, { lines: [{ key: line.key, have }] }),
    accepted: order.state === 'accepted',
    register,
    onSaving,
    onUnapplied,
  });
  const have = Math.min(choice ?? 0, line.quantity);

  return (
    <div className="rounded-lg bg-bambu-dark/60 p-3">
      <div className="flex items-center gap-3">
        <div className="w-12 h-12 rounded-lg bg-bambu-dark flex items-center justify-center shrink-0">
          <ImageOff className="w-5 h-5 text-bambu-gray" />
        </div>
        <div className="flex-1 min-w-0">
          <span className="block text-white font-medium break-words">{line.name}</span>
          <span className="flex flex-wrap items-center gap-x-2 text-xs">
            {line.sku && <span className="text-bambu-gray">{line.sku}</span>}
            {line.unmapped && (
              <span className="px-1.5 rounded bg-amber-500/15 text-amber-600 dark:text-amber-300">
                {t('baseSync.mapping.unmapped')}
              </span>
            )}
          </span>
        </div>
      </div>
      {stale && <StaleNote onReload={reload} />}
      <div className="mt-3">
        <ColumnHeads />
        <PartsRow
          label={t('baseSync.parts.whole')}
          meta={t('baseSync.parts.ordered', { n: line.quantity })}
          strong
          toPrint="–"
          toPrintLabel={t('baseSync.parts.notPrinted', { name: line.name })}
          printing={false}
        >
          <PieceStepper
            label={t('baseSync.parts.wholeLabel', { name: line.name })}
            max={line.quantity}
            value={have}
            tone="shelf"
            disabled={!canAct}
            onChange={change}
          />
          {canAct && line.quantity > SEGMENTS_UP_TO && (
            <AllButton disabled={have >= line.quantity} onClick={() => change(line.quantity)} />
          )}
        </PartsRow>
        {have >= line.quantity ? (
          <HaveNote>{t('baseSync.parts.haveWhole')}</HaveNote>
        ) : (
          line.unmapped && <p className="mt-1 text-xs text-amber-600 dark:text-amber-300">{t('baseSync.parts.lineHint')}</p>
        )}
        <SaveBar saving={saving} saved={saved} onClear={canAct && have > 0 ? () => change(0) : null} />
      </div>
    </div>
  );
}

/** The order changed in Base under a choice not saved yet. */
function StaleNote({ onReload }: { onReload: () => void }) {
  const { t } = useTranslation();
  return (
    <div role="alert" className="mt-3 flex flex-wrap items-center gap-2 rounded-md bg-amber-500/10 px-3 py-2 text-sm text-amber-600 dark:text-amber-300">
      <AlertTriangle aria-hidden="true" className="w-4 h-4 shrink-0" />
      <span className="flex-1 min-w-0">{t('baseSync.partsBaseChanged')}</span>
      <Button size="sm" variant="secondary" className={TOUCH} onClick={onReload}>
        {t('baseSync.partsReload')}
      </Button>
    </div>
  );
}

/** Column heads on wide screens; on a phone each row carries its own labels. */
function ColumnHeads() {
  const { t } = useTranslation();
  return (
    <div className={`hidden sm:grid ${ROW_GRID} pb-1 text-[11px] font-semibold uppercase tracking-wide`}>
      <span />
      <span className={HAVE_TEXT}>{t('baseSync.parts.colHave')}</span>
      <span className="text-right text-bambu-green">{t('baseSync.parts.colPrint')}</span>
    </div>
  );
}

/** Nothing of a card is printed: what is had covers it. */
function HaveNote({ children }: { children: ReactNode }) {
  return (
    <p role="status" className={`mt-1 flex items-start gap-2 rounded-md bg-sky-500/10 px-3 py-2 text-sm ${HAVE_TEXT}`}>
      <PackageCheck aria-hidden="true" className="w-4 h-4 mt-0.5 shrink-0" />
      {children}
    </p>
  );
}

/** A card's save state ("Saved" on a waiting order) and "Clear" once something is marked. */
function SaveBar({ saving, saved, onClear }: { saving: boolean; saved: boolean; onClear: (() => void) | null }) {
  const { t } = useTranslation();
  if (!saving && !saved && !onClear) return null;
  return (
    <div className="mt-1 flex flex-wrap items-center justify-end gap-2 text-xs">
      {saving ? (
        <Loader2 className="w-3.5 h-3.5 animate-spin text-bambu-gray" />
      ) : (
        saved && (
          <span className="flex items-center gap-1 text-bambu-gray-light">
            <Check className="w-3.5 h-3.5" />
            {t('baseSync.parts.saved')}
          </span>
        )
      )}
      {onClear && (
        <button
          type="button"
          className="text-bambu-gray hover:text-white underline px-1 py-2 any-pointer-coarse:min-h-[44px]"
          onClick={onClear}
        >
          {t('baseSync.parts.clear')}
        </button>
      )}
    </div>
  );
}

// label | what I have (stepper) | what is left to print
const ROW_GRID = 'grid-cols-[minmax(0,1fr)_auto] sm:grid-cols-[minmax(0,1fr)_15rem_6rem] gap-x-3';

interface PartsRowProps {
  label: string;
  meta: ReactNode;
  /** Under the label: pieces on the shelf, offered to mark as had. */
  suggestion?: ReactNode;
  warning?: string | null;
  /** The whole-product row stands out from the part rows. */
  strong?: boolean;
  toPrint: string;
  /** Read out instead of the bare number. */
  toPrintLabel: string;
  printing: boolean;
  /** The "have" control. */
  children: ReactNode;
}

/**
 * One line of the table: on a phone the name and "to print" share the first
 * line and the control sits under them; wider, all three are side by side.
 */
function PartsRow({
  label,
  meta,
  suggestion,
  warning,
  strong,
  toPrint,
  toPrintLabel,
  printing,
  children,
}: PartsRowProps) {
  const { t } = useTranslation();
  return (
    <div className={`grid ${ROW_GRID} gap-y-1.5 items-center border-t border-bambu-dark-tertiary py-2`}>
      <div className="min-w-0 col-start-1 row-start-1">
        <span className={`text-sm text-white break-words ${strong ? 'font-semibold' : ''}`}>{label}</span>{' '}
        <span className="text-xs text-bambu-gray">{meta}</span>
        {suggestion && <div className="mt-1">{suggestion}</div>}
        {warning && <span className="block text-xs text-amber-600 dark:text-amber-300">{warning}</span>}
      </div>
      <div className="col-span-2 row-start-2 sm:col-span-1 sm:col-start-2 sm:row-start-1 flex items-center gap-2">
        <span className={`sm:hidden text-xs ${HAVE_TEXT}`}>{t('baseSync.parts.colHave')}</span>
        {children}
      </div>
      <div className="col-start-2 row-start-1 sm:col-start-3 text-right whitespace-nowrap">
        <span aria-hidden="true">
          <span className="sm:hidden text-xs text-bambu-gray">{t('baseSync.parts.colPrintInline')} </span>
          <span className={`text-base tabular-nums ${printing ? 'text-bambu-green font-semibold' : 'text-bambu-gray'}`}>
            {toPrint}
          </span>
        </span>
        <span className="sr-only">{toPrintLabel}</span>
      </div>
    </div>
  );
}

/** Pieces of the part on the product's shelf: one tap marks them as had for this order. */
function ShelfButton({
  pieces,
  label,
  disabled,
  onClick,
}: {
  pieces: number;
  label: string;
  disabled: boolean;
  onClick: () => void;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      aria-label={label}
      title={label}
      className={`inline-flex items-center gap-1.5 rounded-md bg-sky-500/10 px-2 min-h-8 any-pointer-coarse:min-h-[44px] text-xs ${HAVE_TEXT} hover:bg-sky-500/20 disabled:opacity-50`}
    >
      <Archive aria-hidden="true" className="w-3.5 h-3.5 shrink-0" />
      <span>{t('baseSync.parts.onShelf', { n: pieces })}</span>
      {!disabled && <span className="font-semibold underline">{t('baseSync.parts.useShelf')}</span>}
    </button>
  );
}

/** "I have all of them": one tap where the count is a − n + stepper. */
function AllButton({ disabled, onClick }: { disabled: boolean; onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className={`px-2 min-h-9 any-pointer-coarse:min-h-[44px] text-xs underline ${HAVE_TEXT} disabled:opacity-40 disabled:no-underline`}
    >
      {t('baseSync.parts.all')}
    </button>
  );
}
