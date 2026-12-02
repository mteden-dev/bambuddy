import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Boxes, Check, Layers, Pencil, Plus, Printer, XCircle } from 'lucide-react';
import { api } from '../../api/client';
import type { ManualOrder, Permission, Product, ProductOrder, ProductPlanResult } from '../../api/client';
import { Card } from '../Card';
import { Button } from '../Button';
import { FocusedConfirmModal } from '../FocusedConfirmModal';
import { useToast } from '../../contexts/ToastContext';
import { useUiSettings } from '../../hooks/useUiSettings';
import { formatDateTime } from '../../utils/date';
import type { TimeFormat } from '../../utils/date';
import { isLate, shortWhen } from '../../utils/baseOrders';
import { invalidatePlanQueries, piecesText, planSummary } from '../../utils/products';
import { OrderPlatesModal } from './OrderPlatesModal';
import type { ManualOrderRef } from './OrderPlatesModal';
import { PriorityBadge, PriorityToggle } from './OrderPriority';
import { ProductOrderModal } from './ProductOrderModal';
import { usePlanReport } from './usePlanReport';

// Bigger tap targets on a touch screen (a phone, an iPad at a printer), whatever its width.
const TOUCH = 'any-pointer-coarse:min-h-[44px]!';
const TOUCH_ICON = 'any-pointer-coarse:min-h-[44px]! any-pointer-coarse:min-w-[44px]!';

type State = 'open' | 'closed';

const chip = (active: boolean) =>
  `text-sm px-3.5 py-1.5 pointer-coarse:py-2.5 rounded-full border transition-colors ${
    active
      ? 'border-bambu-green bg-bambu-green/10 text-bambu-green'
      : 'border-bambu-dark-tertiary text-bambu-gray hover:border-bambu-gray'
  }`;

/** The order a link (?manual=<product order id>) points at, once: a chip in the queue opens it. */
function linkedOrder(): number | null {
  const value = new URLSearchParams(window.location.search).get('manual');
  return value && /^\d+$/.test(value) ? Number(value) : null;
}

/** The fields the order dialog edits, from a listed order. */
function asProductOrder(order: ManualOrder): ProductOrder {
  return {
    id: order.id,
    quantity: order.quantity,
    due_date: order.due_date,
    notes: order.notes,
    status: order.status,
    created_at: order.created_at,
    completed_at: order.completed_at,
    units_ready: order.units_ready,
    parts: order.parts.map((p) => ({ part_id: p.part_id, ready: p.ready, needed: p.needed })),
    estimated_ready_at: order.estimated_ready_at,
    external_source: null,
    external_ref: null,
  };
}

interface ManualOrdersViewProps {
  hasPermission: (p: Permission) => boolean;
}

/**
 * Fork (products): the Orders page's tab of orders entered by hand, of every
 * product, next to the orders from Base. The queue labels their prints "#23"
 * (or by their notes); here each says what it is: the product, how many,
 * what is there of it, when it is expected and the plates printing for it.
 */
export function ManualOrdersView({ hasPermission }: ManualOrdersViewProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const planNote = usePlanReport();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const canEdit = hasPermission('queue:create' as Permission);
  const [linked] = useState(linkedOrder);
  const [state, setState] = useState<State>('open');
  // A new order (no product yet: chosen in the dialog), or a listed one to change.
  const [ordering, setOrdering] = useState<{ product: Product | null; order?: ProductOrder } | null>(null);
  const [cancelling, setCancelling] = useState<ManualOrder | null>(null);
  const [platesFor, setPlatesFor] = useState<ManualOrderRef | null>(null);

  const ordersQuery = useQuery({
    queryKey: ['products', 'manual-orders', state],
    queryFn: () => api.getManualOrders(state),
    refetchInterval: 30_000,
  });
  const { data: products } = useQuery({ queryKey: ['products'], queryFn: api.getProducts });

  // The linked order: scrolled to once it is listed.
  useEffect(() => {
    if (linked == null || !ordersQuery.data) return;
    document.getElementById(`manual-order-${linked}`)?.scrollIntoView?.({ block: 'center' });
  }, [linked, ordersQuery.data]);

  const reportPlan = (result: ProductPlanResult) => {
    const { key, values } = planSummary(result);
    const parts = [t(key, values)];
    if (result.finish_at) parts.push(t('products.toast.finishAt', { when: formatDateTime(result.finish_at, timeFormat) }));
    const note = planNote(result);
    if (note) parts.push(note);
    showToast(parts.join(' '), 'success');
    if (result.short.length) {
      showToast(t('products.toast.short', { parts: piecesText(result.product, result.short) }), 'error');
    }
  };

  const cancelMutation = useMutation({
    mutationFn: (orderId: number) => api.cancelProductOrder(orderId),
    onSuccess: (result) => {
      setCancelling(null);
      invalidatePlanQueries(queryClient);
      reportPlan(result);
    },
    onError: (e: Error) => {
      setCancelling(null);
      showToast(e.message, 'error');
    },
  });

  const edit = (order: ManualOrder) => {
    const product = products?.find((p) => p.id === order.product_id);
    if (product) setOrdering({ product, order: asProductOrder(order) });
  };

  const orders = ordersQuery.data ?? [];

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2 mb-3">
        <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('orders.tabs.manual')}>
          {(['open', 'closed'] as const).map((value) => (
            <button
              key={value}
              type="button"
              aria-pressed={state === value}
              onClick={() => setState(value)}
              className={chip(state === value)}
            >
              {t(`manualOrders.filter.${value}`)}
              {value === 'open' && state === 'open' && orders.length > 0 && (
                <span className="ml-1.5 text-xs opacity-80">{orders.length}</span>
              )}
            </button>
          ))}
        </div>
        {canEdit && (
          <Button size="sm" className={`ml-auto ${TOUCH}`} onClick={() => setOrdering({ product: null })}>
            <Plus className="w-4 h-4" />
            {t('manualOrders.newOrder')}
          </Button>
        )}
      </div>
      <p className="text-xs text-bambu-gray mb-4">{t('manualOrders.hint')}</p>

      {ordersQuery.isLoading ? (
        <div className="space-y-2" aria-hidden="true">
          {[0, 1, 2].map((i) => (
            <div key={i} className="h-24 rounded-xl bg-bambu-dark-tertiary/60 animate-pulse" />
          ))}
        </div>
      ) : ordersQuery.isError ? (
        <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-red-500 dark:text-red-400">
          {t('manualOrders.loadFailed')}
          <Button size="sm" variant="secondary" className={TOUCH} onClick={() => ordersQuery.refetch()}>
            {t('products.qc.retry')}
          </Button>
        </div>
      ) : !orders.length ? (
        <Card className="p-10 text-center border-dashed">
          <Boxes className="w-12 h-12 text-bambu-gray mx-auto mb-3 opacity-50" />
          <p className="text-bambu-gray max-w-md mx-auto">
            {t(state === 'open' ? 'manualOrders.emptyOpen' : 'manualOrders.emptyClosed')}
          </p>
        </Card>
      ) : (
        <div className="space-y-2">
          {orders.map((order) => (
            <ManualOrderRow
              key={order.id}
              order={order}
              highlighted={order.id === linked}
              canEdit={canEdit}
              timeFormat={timeFormat}
              onEdit={() => edit(order)}
              onCancel={() => setCancelling(order)}
              onPlates={() =>
                setPlatesFor({
                  productOrderId: order.id,
                  label: order.label,
                  heading: `#${order.id} · ${order.product_name} ×${order.quantity}`,
                  priority: !!order.priority,
                })
              }
            />
          ))}
        </div>
      )}

      {ordering && (
        <ProductOrderModal
          product={ordering.product}
          products={products ?? []}
          order={ordering.order}
          onClose={() => setOrdering(null)}
          onPlanned={reportPlan}
        />
      )}
      {cancelling && (
        <FocusedConfirmModal
          title={t('products.cancelOrderTitle')}
          message={t('products.cancelOrderMessage', { quantity: cancelling.quantity })}
          confirmText={t('products.cancelOrder')}
          variant="warning"
          isLoading={cancelMutation.isPending}
          onConfirm={() => cancelMutation.mutate(cancelling.id)}
          onCancel={() => setCancelling(null)}
        />
      )}
      {platesFor && <OrderPlatesModal order={platesFor} canAct={canEdit} onClose={() => setPlatesFor(null)} />}
    </div>
  );
}

interface ManualOrderRowProps {
  order: ManualOrder;
  highlighted: boolean;
  canEdit: boolean;
  timeFormat: TimeFormat;
  onEdit: () => void;
  onCancel: () => void;
  onPlates: () => void;
}

function ManualOrderRow({ order, highlighted, canEdit, timeFormat, onEdit, onCancel, onPlates }: ManualOrderRowProps) {
  const { t } = useTranslation();
  const open = order.status === 'open';
  const late = open && isLate(order.estimated_ready_at, order.due_date);
  // The notes are the label in the queue when there are any: shown in full under the name.
  const notes = order.notes?.trim();

  return (
    <Card
      id={`manual-order-${order.id}`}
      className={`p-3 ${open ? '' : 'opacity-70'} ${highlighted ? 'outline-2 outline-bambu-green' : ''}`}
    >
      <div className="flex items-start gap-3">
        <span className="w-12 h-12 rounded-lg bg-bambu-dark overflow-hidden flex items-center justify-center shrink-0">
          {order.has_thumbnail ? (
            <img
              src={api.getProductThumbnailUrl(order.product_id, order.thumbnail_version)}
              alt=""
              loading="lazy"
              className="w-full h-full object-cover"
            />
          ) : (
            <Boxes className="w-5 h-5 text-bambu-gray" />
          )}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            {/* The number the queue shows (#23): what the user looks for here. */}
            <span className="text-white font-semibold tabular-nums">#{order.id}</span>
            <span className="text-white font-medium min-w-0 break-words">
              {order.product_name} <span className="text-bambu-gray-light font-normal">×{order.quantity}</span>
            </span>
            {open && order.priority && <PriorityBadge />}
            {late && (
              <span className="text-xs font-medium px-1.5 py-0.5 rounded bg-red-500/20 text-red-600 dark:text-red-300">
                {t('products.late')}
              </span>
            )}
            {!open && (
              <span className="text-xs px-1.5 py-0.5 rounded bg-bambu-dark-tertiary text-bambu-gray-light">
                {t(`products.orderStatus.${order.status}`)}
              </span>
            )}
          </div>
          {notes && <p className="text-xs text-bambu-gray-light mt-0.5 break-words">{notes}</p>}

          {open && (
            <div className="mt-1.5 text-xs text-bambu-gray-light leading-relaxed">
              <span className={order.units_ready >= order.quantity ? 'text-bambu-green' : 'text-white'}>
                {t('products.orderLine', { quantity: order.quantity, ready: order.units_ready })}
              </span>
              {order.parts.map((part) => (
                <span key={part.part_id} className={part.ready >= part.needed ? 'text-bambu-green' : undefined}>
                  <span className="text-bambu-gray"> · </span>
                  {part.name} {part.ready}/{part.needed}
                  {part.ready >= part.needed && <Check className="inline w-3 h-3 ml-0.5" />}
                </span>
              ))}
            </div>
          )}

          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-bambu-gray">
            {order.due_date && <span>{t('products.due', { when: formatDateTime(order.due_date, timeFormat) })}</span>}
            {open &&
              (order.estimated_ready_at ? (
                <span>{t('products.eta', { when: shortWhen(order.estimated_ready_at, timeFormat) })}</span>
              ) : (
                <span>
                  {t(order.no_estimate_reason ? `products.noEtaReason.${order.no_estimate_reason}` : 'products.noEta')}
                </span>
              ))}
            {order.printing_on.length > 0 && (
              <span className="inline-flex items-center gap-1 text-bambu-green">
                <Printer className="w-3.5 h-3.5" />
                {t('manualOrders.printingOn', { printers: order.printing_on.join(', ') })}
              </span>
            )}
            {!open && (order.completed_at || order.created_at) && (
              <span>{formatDateTime(order.completed_at ?? order.created_at, timeFormat)}</span>
            )}
            {open && order.created_at && (
              <span>{t('manualOrders.created', { when: formatDateTime(order.created_at, timeFormat) })}</span>
            )}
          </div>
        </div>
      </div>

      {open && (order.plates > 0 || canEdit) && (
        <div className="flex flex-wrap justify-end gap-1 mt-2">
          {canEdit && (
            <PriorityToggle
              className="mr-auto"
              target={{ kind: 'manual', orderId: order.id }}
              priority={!!order.priority}
              label={`#${order.id}`}
            />
          )}
          {order.plates > 0 && (
            <Button size="sm" variant="secondary" className={TOUCH} onClick={onPlates}>
              <Layers className="w-4 h-4" />
              {t('baseSync.plates.button')}
              <span className="text-xs opacity-80">{order.plates}</span>
            </Button>
          )}
          {canEdit && (
            <>
              <Button variant="ghost" size="sm" className={TOUCH_ICON} onClick={onEdit} aria-label={t('common.edit')}>
                <Pencil className="w-4 h-4" />
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className={TOUCH_ICON}
                onClick={onCancel}
                aria-label={t('products.cancelOrder')}
              >
                <XCircle className="w-4 h-4" />
              </Button>
            </>
          )}
        </div>
      )}
    </Card>
  );
}
