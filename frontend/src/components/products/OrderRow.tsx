import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  Hourglass,
  ImageOff,
  Layers,
  Loader2,
  PackageCheck,
  Play,
  RotateCcw,
  ShoppingBag,
} from 'lucide-react';
import { api } from '../../api/client';
import type { BaseOrder, BaseOrderChoice, BaseOrderLine } from '../../api/client';
import { Card } from '../Card';
import { Button } from '../Button';
import { useUiSettings } from '../../hooks/useUiSettings';
import { formatDateOnly, formatDateTime, formatRelativeTime } from '../../utils/date';
import type { TimeFormat } from '../../utils/date';
import {
  heldLines,
  isLate,
  keysNotSent,
  keysToPrint,
  lineStage,
  linesHad,
  missingParts,
  openLines,
  ORDER_GRID,
  orderHeading,
  orderIdentity,
  orderLate,
  productionStatus,
  sendLabel,
  shipKind,
  shortWhen,
  wantedUnits,
} from '../../utils/baseOrders';
import type { LineStage, ProductionStatus } from '../../utils/baseOrders';
import { OrderPartsPanel } from './OrderPartsPanel';
import type { OrderPartsControls } from './OrderPartsPanel';
import { PriorityBadge, PriorityToggle } from './OrderPriority';

const TOUCH = 'any-pointer-coarse:min-h-[44px]!';

interface OrderRowProps {
  order: BaseOrder;
  expanded: boolean;
  onToggle: () => void;
  canAct: boolean;
  /** Show the order's state (in "All" and in search results). */
  showState: boolean;
  /** part id -> name, for "I have: Base 1" on a waiting order. */
  partNames: Map<number, string>;
  busy: boolean;
  /** body: the choices of an open parts panel (unsaved ones too); none prints the saved draft. */
  onPrint: (body?: BaseOrderChoice) => void;
  /** Send these lines alone to print, sliced or not (body: a waiting order's open parts panel). */
  onStartLines: (keys: string[], body?: BaseOrderChoice) => void;
  /** An order sent in part: send the rest of it. */
  onStartRest: () => void;
  onSkip: () => void;
  onRestore: () => void;
  onWithdraw: () => void;
  /** Plan an order in production again, for the pieces it misses (its print left the queue). */
  onRequeue: () => void;
  /** Open the plates the plan prints for an order in production (a preferred printer per plate). */
  onPlates: () => void;
  /** Its Print waits for confirmation: open the plates dialog again to confirm it. */
  onContinuePrint?: () => void;
  /** Its Print waits for confirmation: take it back (the order as it was). */
  onCancelPrint?: () => void;
}

/** Allegro: an orange "A"; a shop: a bag. The account name says which Allegro account. */
function SourceMark({ order }: { order: BaseOrder }) {
  const { t } = useTranslation();
  return order.source_kind === 'allegro' ? (
    <span
      className="w-5 h-5 rounded flex items-center justify-center text-[11px] font-bold text-white shrink-0"
      style={{ backgroundColor: '#FF5A00' }}
      title={order.source_name ?? 'Allegro'}
      aria-label="Allegro"
    >
      A
    </span>
  ) : (
    <span
      className="w-5 h-5 rounded flex items-center justify-center bg-sky-500/20 text-sky-600 dark:text-sky-300 shrink-0"
      title={order.source_name ?? t('baseSync.sourceShop')}
      aria-label={t('baseSync.sourceShop')}
    >
      <ShoppingBag className="w-3.5 h-3.5" />
    </span>
  );
}

/** When it ships (Allegro) or how old it is (a shop): what puts it where it is in the list. */
function WhenCell({ order }: { order: BaseOrder }) {
  const { t } = useTranslation();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  if (order.source_kind !== 'allegro' || !order.ship_by) {
    return (
      <span className="text-xs text-bambu-gray-light" title={formatDateTime(order.date_confirmed, timeFormat)}>
        {order.date_confirmed ? formatRelativeTime(order.date_confirmed, timeFormat, t) : '–'}
      </span>
    );
  }
  const kind = shipKind(order.ship_by);
  const date = formatDateOnly(order.ship_by, { weekday: 'short', day: 'numeric', month: 'short' });
  const done = order.ready || order.state === 'cancelled' || !!order.packed;
  const style: Record<string, string> = {
    late: 'bg-red-500/20 text-red-600 dark:text-red-300',
    today: 'bg-amber-500/20 text-amber-700 dark:text-amber-300',
    tomorrow: 'bg-yellow-500/15 text-yellow-700 dark:text-yellow-200',
    dayAfter: 'bg-bambu-dark-tertiary text-bambu-gray-light',
  };
  return (
    <span className="flex flex-col items-start gap-0.5">
      {kind && kind !== 'later' && !done ? (
        <span className={`text-xs font-medium px-1.5 py-0.5 rounded whitespace-nowrap ${style[kind]}`}>
          {t(`baseSync.ship.${kind}`)}
        </span>
      ) : (
        <span className="text-xs text-bambu-gray-light whitespace-nowrap">{date}</span>
      )}
      {kind && kind !== 'later' && !done && (
        <span className="hidden xl:block text-[11px] text-bambu-gray whitespace-nowrap">{date}</span>
      )}
    </span>
  );
}

function LineThumb({ line, had }: { line: BaseOrderLine; had: boolean }) {
  const [broken, setBroken] = useState(false);
  const size = 'w-12 h-12 xl:w-10 xl:h-10';
  if (line.mapping === 'product' && line.product_id != null && line.has_thumbnail && !broken) {
    return (
      <img
        src={api.getProductThumbnailUrl(line.product_id, line.thumbnail_version)}
        alt=""
        loading="lazy"
        onError={() => setBroken(true)}
        className={`${size} rounded-lg object-cover bg-bambu-dark shrink-0`}
      />
    );
  }
  return (
    <div
      className={`${size} rounded-lg bg-bambu-dark flex items-center justify-center shrink-0 ${
        line.mapping === 'unmapped' && !had ? 'ring-1 ring-amber-500/60' : ''
      }`}
    >
      <ImageOff className="w-4 h-4 text-bambu-gray" />
    </div>
  );
}

/**
 * An order in production, next to its nick: printing now on which printer (a pulsing dot),
 * planned, or in production. Its row has the same colour, apart from the waiting ones.
 */
function ProductionBadge({ status }: { status: ProductionStatus }) {
  const { t } = useTranslation();
  const label =
    status.kind === 'printing'
      ? status.printers.length
        ? t('baseSync.status.printingOn', { printer: status.printers.join(', ') })
        : t('baseSync.status.printing')
      : t(`baseSync.status.${status.kind}`);
  return (
    <span
      className={`inline-flex items-center gap-1.5 text-xs font-medium px-1.5 py-0.5 rounded shrink-0 text-sky-700 dark:text-sky-300 ${
        status.kind === 'printing' ? 'bg-sky-500/25' : 'bg-sky-500/15'
      }`}
    >
      {status.kind === 'printing' && (
        <span aria-hidden="true" className="w-2 h-2 rounded-full bg-sky-500 animate-pulse" />
      )}
      {label}
    </span>
  );
}

/** A time as "until 14:30" / "from Thu 08:10" next to a stage. */
function StageTime({ label, value }: { label: string; value: string | null }) {
  const { t } = useTranslation();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  if (!value) return null;
  return <span> · {t(label, { time: shortWhen(value, timeFormat) })}</span>;
}

/**
 * Where a line stands, under it: not sent yet (an order sent in part), not sliced, or its
 * product as the plan has it: printing where and until when, planned where and from when,
 * printed, with when all of it is expected.
 */
function StageText({ order, stage }: { order: BaseOrder; stage: LineStage }) {
  const { t } = useTranslation();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const chip = 'inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium';
  if (stage.kind === 'off') {
    // A waiting order's lines are all not sent: only "not sliced" is worth saying there.
    if (order.state !== 'accepted' && stage.sliced !== false) return null;
    return (
      <div className="flex flex-wrap items-center gap-1.5 text-xs mt-1">
        {order.state === 'accepted' && (
          <span className={`${chip} bg-bambu-dark-tertiary text-bambu-gray-light`}>{t('baseSync.lineStage.off')}</span>
        )}
        {stage.sliced === false && (
          <span className={`${chip} bg-amber-500/15 text-amber-600 dark:text-amber-300`} title={t('baseSync.unslicedHint')}>
            {t('baseSync.unsliced')}
          </span>
        )}
      </div>
    );
  }
  if (stage.kind === 'noProduct') {
    return <div className="text-xs mt-1 text-amber-600 dark:text-amber-300">{t('baseSync.lineStage.noProduct')}</div>;
  }
  const { stage: s, progress } = stage;
  const eta = s.stage !== 'done' ? progress?.estimated_ready_at : null;
  const reason = s.stage !== 'done' && !eta ? progress?.no_estimate_reason : null;
  return (
    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs mt-1">
      {s.stage === 'printing' && (
        <span className={`${chip} bg-sky-500/15 text-sky-700 dark:text-sky-300`}>
          <span aria-hidden="true" className="w-1.5 h-1.5 rounded-full bg-sky-500 animate-pulse" />
          {s.printer_name ? t('baseSync.lineStage.printingOn', { printer: s.printer_name }) : t('baseSync.lineStage.printing')}
          <StageTime label="baseSync.lineStage.until" value={s.until} />
        </span>
      )}
      {s.stage === 'planned' && (
        <span className={`${chip} bg-bambu-dark-tertiary text-bambu-gray-light`}>
          {s.printer_name ? t('baseSync.lineStage.plannedOn', { printer: s.printer_name }) : t('baseSync.lineStage.planned')}
          <StageTime label="baseSync.lineStage.from" value={s.starts_at} />
        </span>
      )}
      {s.stage === 'done' && (
        <span className={`${chip} bg-bambu-green/15 text-bambu-green`}>
          <Check aria-hidden="true" className="w-3 h-3" />
          {t('baseSync.lineStage.done')}
        </span>
      )}
      {s.stage === 'unsliced' && (
        <span className={`${chip} bg-amber-500/15 text-amber-600 dark:text-amber-300`}>{t('baseSync.lineStage.unsliced')}</span>
      )}
      {s.stage === 'waiting' && !reason && (
        <span className={`${chip} bg-bambu-dark-tertiary text-bambu-gray-light`}>{t('baseSync.lineStage.waiting')}</span>
      )}
      {eta && (
        <span className="text-bambu-gray">
          {t('baseSync.readyAround', { time: shortWhen(eta, timeFormat) })}
          {isLate(eta, order.ship_by) && (
            <span className="ml-1.5 px-1.5 py-0.5 rounded font-medium bg-red-500/20 text-red-600 dark:text-red-300">
              {t('products.late')}
            </span>
          )}
        </span>
      )}
      {reason && <span className="text-bambu-gray">{t(`products.noEtaReason.${reason}`)}</span>}
    </div>
  );
}

function Line({
  order,
  line,
  index,
  canStart,
  busy,
  onStart,
}: {
  order: BaseOrder;
  line: BaseOrderLine;
  index: number;
  /** Lines can be sent one by one here (more than one to print, and allowed). */
  canStart: boolean;
  busy: boolean;
  onStart: (key: string) => void;
}) {
  const { t } = useTranslation();
  const stage = lineStage(order, line, index);
  const held = line.product_id != null ? (order.held?.[String(line.product_id)] ?? 0) : 0;
  const total = line.product_id != null ? (wantedUnits(order).get(line.product_id) ?? 0) : 0;
  // Held back per product: said once, on its first line.
  const firstOfProduct = order.lines.findIndex((other) => other.product_id === line.product_id) === index;
  // A line no product is mapped to is held like one, in the parts (lines with the same key together).
  const lineTotal = order.lines.filter((other) => other.key === line.key).reduce((sum, other) => sum + other.quantity, 0);
  const firstOfKey = order.lines.findIndex((other) => other.key === line.key) === index;
  const allHad = (linesHad(order).get(line.key) ?? 0) >= lineTotal;
  const name = line.mapping === 'product' ? (line.product_name ?? line.name) : line.name;
  return (
    <li className="flex items-center gap-2.5 min-h-[56px] xl:min-h-[44px]">
      <LineThumb line={line} had={allHad} />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="text-white text-base font-semibold">{line.quantity}×</span>
          <span className="text-white text-sm truncate" title={line.name}>
            {line.mapping === 'product' ? line.product_name : line.name}
          </span>
          {line.units > 1 && (
            <span className="text-xs text-bambu-gray">{t('baseSync.inSet', { n: line.units })}</span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-2 text-xs">
          <span className="text-bambu-gray">{line.sku}</span>
          {line.mapping === 'unmapped' && (
            <span
              className={`px-1.5 rounded ${
                allHad ? 'bg-bambu-dark-tertiary text-bambu-gray' : 'bg-amber-500/15 text-amber-600 dark:text-amber-300'
              }`}
            >
              {t('baseSync.mapping.unmapped')}
            </span>
          )}
          {line.mapping === 'not_printed' && (
            <span className="px-1.5 rounded bg-bambu-dark-tertiary text-bambu-gray">{t('baseSync.mapping.not_printed')}</span>
          )}
          {held > 0 && firstOfProduct && (
            // All of it on hand is nothing to warn about; printing only some is.
            <span className={held >= total ? 'text-sky-700 dark:text-sky-300' : 'text-amber-600 dark:text-amber-300'}>
              {held >= total ? t('baseSync.heldAll') : t('baseSync.heldBack', { print: total - held, total })}
            </span>
          )}
          {line.have > 0 && firstOfKey && (
            // Some of it only: the rest is still to be made by hand.
            <span className={line.have >= lineTotal ? 'text-sky-700 dark:text-sky-300' : 'text-amber-600 dark:text-amber-300'}>
              {line.have >= lineTotal ? t('baseSync.heldAll') : t('baseSync.heldSome', { n: line.have, total: lineTotal })}
            </span>
          )}
        </div>
        {stage && <StageText order={order} stage={stage} />}
      </div>
      {canStart && stage?.kind === 'off' && (
        <Button
          size="sm"
          variant="secondary"
          className={`${TOUCH} shrink-0`}
          onClick={() => onStart(line.key)}
          disabled={busy}
          aria-label={t('baseSync.printLineLabel', { name })}
          title={t('baseSync.printLineLabel', { name })}
        >
          <Play aria-hidden="true" className="w-3.5 h-3.5" />
          {t('baseSync.printLine')}
        </Button>
      )}
    </li>
  );
}

/** In production: each product's parts there of the ones needed; waiting with a draft: what is on hand. */
function ProgressCell({ order, partNames }: { order: BaseOrder; partNames: Map<number, string> }) {
  const { t } = useTranslation();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const missing = missingParts(order);
  // In production, lines no product is mapped to keep it from ready until all of them is had
  // (one not sent yet, of an order sent in part, says so on its line instead).
  const notSent = new Set(order.lines.filter((line) => line.started === false).map((line) => line.key));
  const open = order.state === 'accepted' ? openLines(order).filter((line) => !notSent.has(line.key)) : [];
  const openHint = open.length > 0 && (
    <div role="status" className="flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300">
      <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
      <span>{t('baseSync.openLines', { list: open.map((line) => `${line.quantity}× ${line.name}`).join(', ') })}</span>
    </div>
  );
  if (order.packed) {
    return (
      <span
        className="inline-flex items-center gap-1 text-xs font-medium px-2 py-1 rounded bg-bambu-dark-tertiary text-bambu-gray-light"
        title={t('baseSync.packedHint')}
      >
        <PackageCheck className="w-3.5 h-3.5" />
        {t('baseSync.packed')}
      </span>
    );
  }
  if (order.ready) {
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium px-2 py-1 rounded bg-bambu-green/15 text-bambu-green">
        <PackageCheck className="w-3.5 h-3.5" />
        {t('baseSync.readyBadge')}
      </span>
    );
  }
  if (order.state === 'accepted' && order.progress.length) {
    // Each product's estimate is said under its line when it has a stage there.
    const staged = new Set((order.stages ?? []).map((stage) => stage.product_id));
    const productName = (id: number) => {
      const line = order.lines.find((l) => l.product_id === id);
      return line?.product_name ?? line?.name ?? `#${id}`;
    };
    return (
      <div className="space-y-1">
        {order.progress.map((product) => (
          <div key={product.product_order_id} className="text-xs text-bambu-gray-light leading-relaxed">
            {order.progress.length > 1 && <span className="text-white">{productName(product.product_id)}: </span>}
            {product.parts.map((part, i) => (
              <span key={part.part_id} className={part.ready >= part.needed ? 'text-bambu-green' : undefined}>
                {i > 0 && <span className="text-bambu-gray"> · </span>}
                {part.name} {part.ready}/{part.needed}
                {part.ready >= part.needed && <Check className="inline w-3 h-3 ml-0.5" />}
                {part.on_hand > 0 && (
                  <span className="text-bambu-gray"> {t('baseSync.fromShelfCount', { n: part.on_hand })}</span>
                )}
              </span>
            ))}
            {staged.has(product.product_id) ? null : product.estimated_ready_at ? (
              <span className="text-bambu-gray">
                {' · '}
                {t('baseSync.readyAround', { time: shortWhen(product.estimated_ready_at, timeFormat) })}
                {isLate(product.estimated_ready_at, order.ship_by) && (
                  <span className="ml-1.5 px-1.5 py-0.5 rounded font-medium bg-red-500/20 text-red-600 dark:text-red-300">
                    {t('products.late')}
                  </span>
                )}
              </span>
            ) : (
              product.no_estimate_reason &&
              product.units_ready < product.units && (
                <span className="block text-bambu-gray">{t(`products.noEtaReason.${product.no_estimate_reason}`)}</span>
              )
            )}
          </div>
        ))}
        {missing.length > 0 && (
          <div role="status" className="flex items-start gap-1.5 text-xs text-amber-600 dark:text-amber-300">
            <AlertTriangle aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
            <span>
              {t('baseSync.missing', { parts: missing.map((m) => `${m.name} ×${m.pieces}`).join(', ') })}
            </span>
          </div>
        )}
        {openHint}
      </div>
    );
  }
  if (openHint) return openHint;
  if (order.draft?.nothing_to_print) {
    return (
      <span className="inline-flex items-center gap-1 text-xs text-sky-700 dark:text-sky-300">
        <PackageCheck className="w-3.5 h-3.5 shrink-0" />
        {t('baseSync.haveAll')}
      </span>
    );
  }
  if (order.draft) {
    // Whole products first ("1× Box"), then loose parts ("Base 1").
    const productName = (id: number) => {
      const line = order.lines.find((l) => l.product_id === id);
      return line?.product_name ?? line?.name ?? `#${id}`;
    };
    const have = [
      ...Object.entries(order.draft.held)
        .filter(([, n]) => n > 0)
        .map(([productId, n]) => `${n}× ${productName(Number(productId))}`),
      ...Object.entries(order.draft.on_hand).map(
        ([partId, n]) => `${partNames.get(Number(partId)) ?? `#${partId}`} ${n}`,
      ),
      ...Object.entries(order.draft.lines ?? {})
        .filter(([, n]) => n > 0)
        .map(([key, n]) => `${n}× ${order.lines.find((l) => l.key === key)?.name ?? key}`),
    ];
    if (have.length) {
      return <span className="text-xs text-sky-700 dark:text-sky-300">{t('baseSync.haveDraft', { list: have.join(', ') })}</span>;
    }
  }
  return null;
}

/**
 * Fork (Base sync): one order in the list. On a Mac a table row (when, order,
 * lines, progress, actions); on an iPad a card in three bands. A tap on the
 * row opens its parts underneath.
 */
export function OrderRow(props: OrderRowProps) {
  const {
    order,
    expanded,
    onToggle,
    canAct,
    showState,
    partNames,
    busy,
    onPrint,
    onStartLines,
    onStartRest,
    onSkip,
    onRestore,
    onWithdraw,
    onRequeue,
    onPlates,
    onContinuePrint,
    onCancelPrint,
  } = props;
  const { t } = useTranslation();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const [allLines, setAllLines] = useState(false);
  // An open parts panel: Print sends its choices, and waits while one is being saved.
  const parts = useRef<OrderPartsControls | null>(null);
  const [partsSaving, setPartsSaving] = useState(false);
  const print = async () => {
    const body = expanded && parts.current ? await parts.current.flush() : null;
    onPrint(body ?? undefined);
  };
  // One line alone: a waiting order sends the choices on screen with it, as Print does.
  const startLine = async (key: string) => {
    const body = order.state === 'new' && expanded && parts.current ? await parts.current.flush() : null;
    onStartLines([key], body ?? undefined);
  };
  const hasProducts = order.lines.some((line) => line.mapping === 'product');
  // The parts open for products, and for lines no product is mapped to yet (held the same way).
  const hasParts = hasProducts || heldLines(order).length > 0;
  const waiting = order.state === 'new' || order.state === 'skipped';
  // Packed in Base: done, listed with the ready ones; nothing to do on it any more.
  const packedState = !!order.packed && (order.state === 'new' || order.state === 'accepted');
  // Its Print waits for confirmation: nothing else is done to it until it is confirmed or cancelled.
  const awaitingConfirm = !!order.awaiting_confirm;
  const act = canAct && !order.packed && !awaitingConfirm;
  const missing = missingParts(order).length > 0;
  // Sent in part: some lines print, the rest waits for its Print (the order stays with the waiting ones).
  const toPrint = keysToPrint(order);
  const partial = !!order.partial;
  const sentCount = partial ? toPrint.length - keysNotSent(order).length : 0;
  // In production (sent whole or in part): listed with the waiting ones, in its own colour and with its badge.
  const production = productionStatus(order);
  // Sent in part and nothing printing or planned: "in production 1 of 3" says it all.
  const productionBadge = !!production && !(partial && production.kind === 'inProduction');
  // A line on its own: only where there is more than one to print.
  const canStartLines = act && toPrint.length > 1 && (order.state === 'new' || partial);
  // Three lines; the rest behind "+N" (all of them once the row is open).
  const shownLines = allLines || expanded ? order.lines : order.lines.slice(0, 3);
  const hiddenLines = order.lines.length - shownLines.length;
  const identity = orderIdentity(order);
  // Priority, late, in production, sent in part, waiting for confirmation, state.
  const badges = (
    <>
      {/* Fork: marked priority, its plates at the front of the print queue. */}
      {order.priority && <PriorityBadge />}
      {orderLate(order) && (
        <span className="text-xs font-medium px-1.5 py-0.5 rounded bg-red-500/20 text-red-600 dark:text-red-300 shrink-0">
          {t('products.late')}
        </span>
      )}
      {production && productionBadge && <ProductionBadge status={production} />}
      {partial && (
        <span className="inline-flex items-center gap-1 text-xs font-medium px-1.5 py-0.5 rounded bg-sky-500/15 text-sky-700 dark:text-sky-300 shrink-0">
          {t('baseSync.partialBadge', { sent: sentCount, total: toPrint.length })}
        </span>
      )}
      {awaitingConfirm && (
        <span
          className="inline-flex items-center gap-1 text-xs font-medium px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-700 dark:text-amber-300 shrink-0"
          title={
            order.confirm_by
              ? t('baseSync.confirmPrint.awaitingHint', { time: shortWhen(order.confirm_by, timeFormat) })
              : undefined
          }
        >
          <Hourglass aria-hidden="true" className="w-3 h-3" />
          {t('baseSync.confirmPrint.awaiting')}
        </span>
      )}
      {showState && !production && (
        <span className="text-xs px-1.5 py-0.5 rounded bg-bambu-dark-tertiary text-bambu-gray-light shrink-0">
          {t(
            packedState
              ? 'baseSync.state.packed'
              : order.ready
                ? 'baseSync.state.ready'
                : `baseSync.state.${order.state}`,
          )}
        </span>
      )}
    </>
  );

  return (
    <Card
      id={`order-${order.order_id}`}
      data-production={production ? production.kind : undefined}
      className={`${order.packed ? 'opacity-60' : ''} ${expanded ? 'ring-1 ring-bambu-green/40' : ''} ${
        production
          ? // A sky band on the left (its padding less by as much, so the columns stay in line) and a sky tint.
            'py-3 pr-3 pl-[9px] border-sky-500/60! border-l-4! border-l-sky-500! bg-sky-500/[0.08]!'
          : 'p-3'
      }`}
    >
      <div
        className={`grid gap-3 ${ORDER_GRID} xl:items-start cursor-pointer`}
        onClick={(e) => {
          if ((e.target as HTMLElement).closest('button, a, input, select')) return;
          if (hasParts && !awaitingConfirm) onToggle();
        }}
      >
        <div className="flex items-center gap-2.5 xl:contents">
          <div className="xl:pt-0.5">
            <WhenCell order={order} />
          </div>
          <div className="min-w-0 flex-1">
            {/* The buyer's name on its own line, their login and the order's number under it, the badges
                beside those; an order with no name yet keeps its nick or number with the badges beside it. */}
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0">
              <SourceMark order={order} />
              <span
                className={`text-white font-semibold text-base truncate ${identity.length > 0 ? 'min-w-0 flex-1' : ''}`}
                title={`Base ${order.order_id}${order.number ? ` · #${order.number}` : ''}`}
              >
                {orderHeading(order)}
              </span>
              {identity.length === 0 && badges}
            </div>
            {identity.length > 0 && (
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 min-w-0 mt-0.5">
                <span data-testid="order-identity" className="text-sm text-bambu-gray-light truncate max-w-full">
                  {identity.join(' · ')}
                </span>
                {badges}
              </div>
            )}
            <div className="text-xs text-bambu-gray truncate mt-0.5">
              {[order.source_name, order.date_confirmed ? formatDateTime(order.date_confirmed, timeFormat) : null]
                .filter(Boolean)
                .join(' · ')}
              <span className="hidden xl:inline"> · Base {order.order_id}</span>
            </div>
          </div>
          <span className="xl:hidden ml-auto text-xs text-bambu-gray shrink-0">Base {order.order_id}</span>
        </div>

        <div className="min-w-0">
          <ul className="space-y-1">
            {shownLines.map((line, index) => (
              <Line
                key={`${line.sku}-${index}`}
                order={order}
                line={line}
                index={index}
                canStart={canStartLines}
                busy={busy || partsSaving}
                onStart={startLine}
              />
            ))}
          </ul>
          {hiddenLines > 0 && (
            <button
              type="button"
              className="text-xs text-bambu-green hover:underline py-2 any-pointer-coarse:min-h-[44px]"
              onClick={() => setAllLines(true)}
            >
              {t('baseSync.moreLines', { n: hiddenLines })}
            </button>
          )}
        </div>

        <div className="min-w-0 xl:pt-1">
          <ProgressCell order={order} partNames={partNames} />
        </div>

        {canAct && awaitingConfirm && (
          <div className="flex flex-wrap justify-end gap-2">
            <Button size="sm" variant="ghost" className={TOUCH} onClick={onCancelPrint} disabled={busy}>
              {t('baseSync.confirmPrint.cancelPrint')}
            </Button>
            <Button size="sm" className={TOUCH} onClick={onContinuePrint} disabled={busy}>
              {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
              {t('baseSync.confirmPrint.continue')}
            </Button>
          </div>
        )}
        {act && (
          <div className="flex flex-wrap justify-end gap-2">
            {/* Fork: waiting (kept for when it is sent) or in production (replans at once). */}
            {(order.state === 'new' || order.state === 'accepted') && !order.ready && (
              <PriorityToggle
                target={{ kind: 'base', orderId: order.order_id }}
                priority={!!order.priority}
                label={order.label}
                disabled={busy}
              />
            )}
            {order.state === 'new' && (
              <Button size="sm" variant="ghost" className={TOUCH} onClick={onSkip} disabled={busy}>
                {t('baseSync.skip')}
              </Button>
            )}
            {order.state === 'skipped' && (
              <Button size="sm" variant="ghost" className={TOUCH} onClick={onRestore} disabled={busy}>
                {t('baseSync.restore')}
              </Button>
            )}
            {hasParts && (waiting || order.state === 'accepted') && (
              <Button
                size="sm"
                variant="secondary"
                className={TOUCH}
                aria-expanded={expanded}
                onClick={onToggle}
              >
                {t('baseSync.partsButton')}
                <ChevronDown className={`w-4 h-4 transition-transform ${expanded ? 'rotate-180' : ''}`} />
              </Button>
            )}
            {hasProducts && order.state === 'accepted' && !order.ready && (
              <Button size="sm" variant="secondary" className={TOUCH} onClick={onPlates}>
                <Layers className="w-4 h-4" />
                {t('baseSync.plates.button')}
              </Button>
            )}
            {missing && (
              <Button size="sm" className={TOUCH} onClick={onRequeue} disabled={busy}>
                {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <RotateCcw className="w-4 h-4" />}
                {t('baseSync.requeue')}
              </Button>
            )}
            {partial && (
              <Button size="sm" className={TOUCH} onClick={onStartRest} disabled={busy}>
                {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4" />}
                {t('baseSync.printRemaining')}
              </Button>
            )}
            {waiting && (
              <Button size="sm" className={TOUCH} onClick={print} disabled={busy || partsSaving}>
                {busy || partsSaving ? (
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
      {expanded && hasParts && !awaitingConfirm && (
        <OrderPartsPanel
          order={order}
          canAct={act}
          onPrint={print}
          printing={busy}
          onWithdraw={onWithdraw}
          controls={parts}
          onSavingChange={setPartsSaving}
        />

      )}
    </Card>
  );
}
