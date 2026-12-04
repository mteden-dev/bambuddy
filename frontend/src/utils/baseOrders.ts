import type {
  BaseOrder,
  BaseOrderLine,
  BaseOrderProgress,
  BaseOrderStage,
  ProductJobOrders,
  ProductOrderTag,
} from '../api/client';
import { formatDateTime, formatTimeOnly, parseUTCDate } from './date';
import type { TimeFormat } from './date';

/** line key -> units had: applied once the order is in production, its draft's while it waits. */
export function linesHad(order: BaseOrder): Map<string, number> {
  const had = new Map<string, number>();
  if (order.state === 'accepted') {
    for (const line of order.lines) if (line.have > 0) had.set(line.key, line.have);
  } else {
    for (const [key, n] of Object.entries(order.draft?.lines ?? {})) if (n > 0) had.set(key, n);
  }
  return had;
}

/** An order's lines less the units had, as the server counts them (lines with the same key in turn). */
function linesToMake(order: BaseOrder): BaseOrderLine[] {
  const left = linesHad(order);
  const result: BaseOrderLine[] = [];
  for (const line of order.lines) {
    const taken = Math.min(line.quantity, left.get(line.key) ?? 0);
    if (taken) left.set(line.key, (left.get(line.key) ?? 0) - taken);
    if (line.quantity - taken > 0) result.push({ ...line, quantity: line.quantity - taken });
  }
  return result;
}

/** Products an order's mapped lines want: product id -> units. */
export function wantedUnits(order: BaseOrder): Map<number, number> {
  const wanted = new Map<number, number>();
  for (const line of linesToMake(order)) {
    if (line.mapping === 'product' && line.product_id != null) {
      wanted.set(line.product_id, (wanted.get(line.product_id) ?? 0) + line.quantity * line.units);
    }
  }
  return wanted;
}

/** Lines no product is mapped to (not even "not printed"), less what is had: they keep an order from ready. */
export function openLines(order: BaseOrder): BaseOrderLine[] {
  return linesToMake(order).filter((line) => line.mapping === 'unmapped');
}

/** A line held in the order's parts like a product: no product is mapped to it yet (or some of it is had). */
export interface HeldLine {
  key: string;
  name: string;
  sku: string;
  /** Units the order's lines with this key want. */
  quantity: number;
  /** No product is mapped to it (else it is one mapped later, some of it had before). */
  unmapped: boolean;
}

/** The lines the parts panel holds next to the products, one per key. */
export function heldLines(order: BaseOrder): HeldLine[] {
  const had = linesHad(order);
  const byKey = new Map<string, HeldLine>();
  for (const line of order.lines) {
    if (line.mapping !== 'unmapped' && !had.get(line.key)) continue;
    const found = byKey.get(line.key);
    if (found) found.quantity += line.quantity;
    else
      byKey.set(line.key, {
        key: line.key,
        name: line.name,
        sku: line.sku,
        quantity: line.quantity,
        unmapped: line.mapping === 'unmapped',
      });
  }
  return [...byKey.values()];
}

/** The held-back products as the order has them now: applied once in production, the draft's while it waits. */
function heldNow(order: BaseOrder): Record<string, number> {
  return order.state === 'accepted' ? order.held : (order.draft?.held ?? {});
}

/**
 * The line keys something must still be printed for, sent or not, one per key in the order of
 * the lines: not a SKU nobody prints, not all of it had, not a product held back in full.
 */
export function keysToPrint(order: BaseOrder): string[] {
  const wanted = wantedUnits(order);
  const held = heldNow(order);
  const keys: string[] = [];
  for (const line of linesToMake(order)) {
    if (line.mapping === 'not_printed' || keys.includes(line.key)) continue;
    if (line.mapping === 'product' && line.product_id != null) {
      if ((held[String(line.product_id)] ?? 0) >= (wanted.get(line.product_id) ?? 0)) continue;
    }
    keys.push(line.key);
  }
  return keys;
}

/** Of an order sent in part, the line keys still waiting for their own Print. */
export function keysNotSent(order: BaseOrder): string[] {
  if (order.state !== 'accepted') return [];
  // A line without the flag (an answer from before it was sent) is one of an order sent whole.
  const sent = new Set(order.lines.filter((line) => line.started !== false).map((line) => line.key));
  return keysToPrint(order).filter((key) => !sent.has(key));
}

/**
 * Where one line stands, said on the first line of its key (and of its product):
 * - `off`: not sent to print yet (a waiting order's line, or one of an order sent in part);
 * - `noProduct`: sent, but no product is mapped to it yet (it prints once its SKU is);
 * - `stage`: sent, its product as the plan has it (printing, planned, printed, not sliced, waiting).
 * Null when there is nothing to say (not printed, had or held back, packed, ready).
 */
export type LineStage =
  | { kind: 'off'; sliced: boolean | null }
  | { kind: 'noProduct' }
  | { kind: 'stage'; stage: BaseOrderStage; progress: BaseOrderProgress | undefined };

export function lineStage(order: BaseOrder, line: BaseOrderLine, index: number): LineStage | null {
  if (order.packed || order.ready || (order.state !== 'new' && order.state !== 'accepted')) return null;
  if (order.lines.findIndex((other) => other.key === line.key) !== index) return null;
  if (!keysToPrint(order).includes(line.key)) return null;
  if (order.state === 'new' || line.started === false) return { kind: 'off', sliced: line.sliced ?? null };
  if (line.mapping !== 'product' || line.product_id == null) return { kind: 'noProduct' };
  if (order.lines.findIndex((other) => other.product_id === line.product_id) !== index) return null;
  const stage = order.stages?.find((entry) => entry.product_id === line.product_id);
  if (!stage) return null;
  return { kind: 'stage', stage, progress: order.progress.find((entry) => entry.product_id === line.product_id) };
}

/**
 * Where an order in production stands, for the badge on its row (it is listed with the waiting
 * ones, in its own colour): printing now (on which printers), planned, or just in production
 * (printed in part, not sliced, nothing in the queue: its lines say which).
 */
export type ProductionStatus = { kind: 'printing'; printers: string[] } | { kind: 'planned' } | { kind: 'inProduction' };

/** An order sent to print, whole or in part, and neither ready nor packed; null for any other. */
export function productionStatus(order: BaseOrder): ProductionStatus | null {
  if (order.state !== 'accepted' || order.ready || order.packed) return null;
  const stages = order.stages ?? [];
  const printing = stages.filter((stage) => stage.stage === 'printing');
  if (printing.length) {
    const printers = printing.map((stage) => stage.printer_name).filter((name): name is string => !!name);
    return { kind: 'printing', printers: [...new Set(printers)] };
  }
  if (stages.some((stage) => stage.stage === 'planned')) return { kind: 'planned' };
  return { kind: 'inProduction' };
}

/** What sending a waiting order does: print it all, print what the shelf leaves, or nothing to print. */
export function sendLabel(order: BaseOrder): string {
  if (order.draft?.nothing_to_print) return 'baseSync.markReady';
  return order.draft ? 'baseSync.printRest' : 'baseSync.print';
}

/** Whole local days from today to a date (negative: past); null without one. */
export function daysUntil(iso: string | null | undefined, now: Date = new Date()): number | null {
  const date = parseUTCDate(iso ?? null);
  if (!date) return null;
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  const day = new Date(date);
  day.setHours(0, 0, 0, 0);
  return Math.round((day.getTime() - today.getTime()) / 86_400_000);
}

/** How urgent a ship-by date is. */
export type ShipKind = 'late' | 'today' | 'tomorrow' | 'dayAfter' | 'later';

export function shipKind(iso: string | null | undefined, now: Date = new Date()): ShipKind | null {
  const date = parseUTCDate(iso ?? null);
  if (!date) return null;
  if (date.getTime() < now.getTime()) return 'late';
  const days = daysUntil(iso, now) ?? 0;
  return days <= 0 ? 'today' : days === 1 ? 'tomorrow' : days === 2 ? 'dayAfter' : 'later';
}

/**
 * The section an order is listed under: the order it is to be made in. Orders marked priority
 * come first, whatever their source or ship-by date (waiting and in production alike); inside
 * it they keep the server's order of making (ship-by, then the oldest).
 */
export type OrderSection = 'priority' | 'today' | 'tomorrow' | 'dayAfter' | 'later' | 'allegroNoDate' | 'shop';

export const SECTION_ORDER: OrderSection[] = [
  'priority',
  'today',
  'tomorrow',
  'dayAfter',
  'later',
  'allegroNoDate',
  'shop',
];

export function sectionOf(order: BaseOrder, now: Date = new Date()): OrderSection {
  if (order.priority) return 'priority';
  if (order.source_kind !== 'allegro') return 'shop';
  const kind = shipKind(order.ship_by, now);
  if (kind === null) return 'allegroNoDate';
  return kind === 'late' ? 'today' : kind;
}

/** What an order is called on the list: the buyer's name, else what its prints are labelled with. */
export function orderHeading(order: BaseOrder): string {
  return order.buyer_name?.trim() || order.label;
}

/**
 * The buyer's login and the order's number, shown under its name; the one the heading already is
 * left out. An Allegro number (a 36-character id nobody reads) is not one of them.
 */
export function orderIdentity(order: BaseOrder): string[] {
  const heading = orderHeading(order);
  const number = order.number && order.number.length <= 12 ? `#${order.number}` : null;
  return [order.buyer_login, number].filter((part): part is string => !!part && part !== heading);
}

/** Whether an order matches a search: its buyer's name, label, nick, numbers, SKUs or product names. */
export function matchesSearch(order: BaseOrder, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const fields = [
    order.buyer_name ?? '',
    order.label,
    order.buyer_login ?? '',
    order.number ?? '',
    String(order.order_id),
    ...order.lines.flatMap((line) => [line.sku, line.name, line.product_name ?? '']),
  ];
  return fields.some((field) => field.toLowerCase().includes(q));
}

/** A job's orders, the most urgent first: a priority one, then by ship-by date, else due date. */
export function urgentFirst(entry: ProductJobOrders | undefined): ProductOrderTag[] {
  const when = (tag: ProductOrderTag) => parseUTCDate(tag.ship_by ?? tag.due)?.getTime() ?? Number.POSITIVE_INFINITY;
  return [...(entry?.orders ?? [])].sort((a, b) => Number(!!b.priority) - Number(!!a.priority) || when(a) - when(b));
}

/** Pieces an order in production misses: neither there nor coming from the queue (its print left it). */
export function missingParts(order: BaseOrder): { name: string; pieces: number }[] {
  if (order.state !== 'accepted' || order.ready) return [];
  return order.progress.flatMap((product) =>
    product.parts.filter((part) => (part.missing ?? 0) > 0).map((part) => ({ name: part.name, pieces: part.missing })),
  );
}

/**
 * The orders table's columns: on from xl (a MacBook), below it (every iPad) a
 * card. The actions column has a fixed width in the rows and in the heading
 * row alike, so headings line up with the cells. A literal for Tailwind.
 */
export const ORDER_GRID = 'xl:grid-cols-[104px_200px_minmax(0,1fr)_230px_240px]';

/** A time today as "14:10", another day with its weekday ("Thu 08:10"). */
export function shortWhen(value: string | null | undefined, timeFormat: TimeFormat, now: Date = new Date()): string {
  const date = parseUTCDate(value);
  if (!date) return '';
  if (date.toDateString() === now.toDateString()) return formatTimeOnly(date, timeFormat);
  return formatDateTime(value ?? null, timeFormat, { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

/** An estimate after its deadline (ship-by or due date). */
export function isLate(estimate: string | null | undefined, deadline: string | null | undefined): boolean {
  const ready = parseUTCDate(estimate);
  const due = parseUTCDate(deadline);
  return !!ready && !!due && ready.getTime() > due.getTime();
}

/** An order in production expected after its ship-by date (any of its products). */
export function orderLate(order: BaseOrder): boolean {
  if (order.state !== 'accepted' || order.ready || order.packed) return false;
  return order.progress.some((p) => isLate(p.estimated_ready_at, order.ship_by));
}

/** "jan_k", "jan_k +1", or the stock label for a plate printed for no order; null for none. */
export function jobOrdersText(entry: ProductJobOrders | undefined, stockLabel: string): string | null {
  if (!entry) return null;
  const orders = urgentFirst(entry);
  if (!orders.length) return entry.for_stock ? stockLabel : null;
  return orders.length > 1 ? `${orders[0].label} +${orders.length - 1}` : orders[0].label;
}
