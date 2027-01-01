import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Boxes, Check, Package, Pencil, Plus, Printer, XCircle } from 'lucide-react';
import { api } from '../../api/client';
import type { Permission, StockOrder, StockOrderLine } from '../../api/client';
import { Card } from '../Card';
import { Button } from '../Button';
import { FocusedConfirmModal } from '../FocusedConfirmModal';
import { useToast } from '../../contexts/ToastContext';
import { useUiSettings } from '../../hooks/useUiSettings';
import { formatDateTime } from '../../utils/date';
import type { TimeFormat } from '../../utils/date';
import { invalidatePlanQueries } from '../../utils/products';
import { StockOrderModal } from './StockOrderModal';

// Bigger tap targets on a touch screen, whatever its width.
const TOUCH = 'any-pointer-coarse:min-h-[44px]!';
const TOUCH_ICON = 'any-pointer-coarse:min-h-[44px]! any-pointer-coarse:min-w-[44px]!';

const chip = (active: boolean) =>
  `text-sm px-3.5 py-1.5 pointer-coarse:py-2.5 rounded-full border transition-colors ${
    active
      ? 'border-bambu-green bg-bambu-green/10 text-bambu-green'
      : 'border-bambu-dark-tertiary text-bambu-gray hover:border-bambu-gray'
  }`;

/** The stock order a link (?stock=<id>) points at, once: a print's "for stock" chip opens it. */
function linkedOrder(): number | null {
  const value = new URLSearchParams(window.location.search).get('stock');
  return value && /^\d+$/.test(value) ? Number(value) : null;
}

const waitingPlates = (order: StockOrder) => order.lines.reduce((sum, line) => sum + line.waiting, 0);

interface StockOrdersViewProps {
  hasPermission: (p: Permission) => boolean;
}

/**
 * Fork: the Orders page's tab of products printed for stock. They print
 * behind every order, a few plates at a time (services/stock_orders.py), and
 * go on the shelf; here each stock order says how far it is, product by product.
 */
export function StockOrdersView({ hasPermission }: StockOrdersViewProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { data: ui } = useUiSettings();
  const timeFormat: TimeFormat = ui?.time_format || 'system';
  const canEdit = hasPermission('queue:create' as Permission);
  const [linked] = useState(linkedOrder);
  const [state, setState] = useState<'open' | 'closed'>('open');
  // A new one (null order), or a listed one to change.
  const [editing, setEditing] = useState<{ order: StockOrder | null } | null>(null);
  const [cancelling, setCancelling] = useState<StockOrder | null>(null);

  const ordersQuery = useQuery({
    queryKey: ['products', 'stock-orders', state],
    queryFn: () => api.getStockOrders(state),
    refetchInterval: 30_000,
  });
  const { data: products } = useQuery({ queryKey: ['products'], queryFn: api.getProducts });

  useEffect(() => {
    if (linked == null || !ordersQuery.data) return;
    document.getElementById(`stock-order-${linked}`)?.scrollIntoView?.({ block: 'center' });
  }, [linked, ordersQuery.data]);

  const cancelMutation = useMutation({
    mutationFn: (orderId: number) => api.cancelStockOrder(orderId),
    onSuccess: () => {
      invalidatePlanQueries(queryClient);
      showToast(t('stockOrders.cancelled'), 'success');
    },
    onError: (e: Error) => showToast(e.message, 'error'),
    onSettled: () => setCancelling(null),
  });

  const orders = ordersQuery.data ?? [];

  return (
    <div>
      <div className="flex flex-wrap items-center gap-2 mb-3">
        <div className="flex flex-wrap gap-1.5" role="group" aria-label={t('orders.tabs.stock')}>
          {(['open', 'closed'] as const).map((value) => (
            <button
              key={value}
              type="button"
              aria-pressed={state === value}
              onClick={() => setState(value)}
              className={chip(state === value)}
            >
              {t(`stockOrders.filter.${value}`)}
            </button>
          ))}
        </div>
        {canEdit && (
          <Button
            size="sm"
            className={`ml-auto ${TOUCH}`}
            onClick={() => setEditing({ order: null })}
            disabled={!products}
          >
            <Plus className="w-4 h-4" />
            {t('stockOrders.newOrder')}
          </Button>
        )}
      </div>
      <p className="text-xs text-bambu-gray mb-4">{t('stockOrders.hint')}</p>

      {ordersQuery.isLoading ? (
        <div className="space-y-2" aria-hidden="true">
          {[0, 1].map((i) => (
            <div key={i} className="h-28 rounded-xl bg-bambu-dark-tertiary/60 animate-pulse" />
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
          <Package className="w-12 h-12 text-bambu-gray mx-auto mb-3 opacity-50" />
          <p className="text-bambu-gray max-w-md mx-auto">
            {t(state === 'open' ? 'stockOrders.emptyOpen' : 'stockOrders.emptyClosed')}
          </p>
        </Card>
      ) : (
        <div className="space-y-3">
          {orders.map((order) => (
            <StockOrderCard
              key={order.id}
              order={order}
              highlighted={order.id === linked}
              canEdit={canEdit}
              timeFormat={timeFormat}
              onEdit={() => setEditing({ order })}
              onCancel={() => setCancelling(order)}
            />
          ))}
        </div>
      )}

      {editing && (
        <StockOrderModal
          products={products ?? []}
          order={editing.order}
          onClose={() => setEditing(null)}
          onSaved={(saved) => {
            setState('open');
            showToast(
              t(editing.order ? 'stockOrders.saved' : 'stockOrders.created', { n: waitingPlates(saved) }),
              'success',
            );
          }}
        />
      )}
      {cancelling && (
        <FocusedConfirmModal
          title={t('stockOrders.cancelTitle')}
          message={t('stockOrders.cancelMessage')}
          confirmText={t('stockOrders.cancel')}
          variant="warning"
          isLoading={cancelMutation.isPending}
          onConfirm={() => cancelMutation.mutate(cancelling.id)}
          onCancel={() => setCancelling(null)}
        />
      )}
    </div>
  );
}

interface StockOrderCardProps {
  order: StockOrder;
  highlighted: boolean;
  canEdit: boolean;
  timeFormat: TimeFormat;
  onEdit: () => void;
  onCancel: () => void;
}

function Bar({ ready, of, label }: { ready: number; of: number; label: string }) {
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuenow={ready}
      aria-valuemin={0}
      aria-valuemax={of}
      className="h-1.5 rounded-full bg-bambu-dark-tertiary overflow-hidden"
    >
      <div className="h-full bg-bambu-green" style={{ width: `${of ? Math.min(100, (ready / of) * 100) : 0}%` }} />
    </div>
  );
}

function StockOrderCard({ order, highlighted, canEdit, timeFormat, onEdit, onCancel }: StockOrderCardProps) {
  const { t } = useTranslation();
  const open = order.status === 'open';
  const title = order.name || `#${order.id}`;

  return (
    <Card
      id={`stock-order-${order.id}`}
      className={`p-3 ${open ? '' : 'opacity-70'} ${highlighted ? 'outline-2 outline-bambu-green' : ''}`}
    >
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="text-white font-semibold break-words min-w-0">{title}</span>
            {!open && (
              <span className="text-xs px-1.5 py-0.5 rounded bg-bambu-dark-tertiary text-bambu-gray-light">
                {t(`products.orderStatus.${order.status}`)}
              </span>
            )}
          </div>
          <div className="mt-0.5 text-sm text-bambu-gray-light tabular-nums">
            {t('stockOrders.progress', { ready: order.units_ready, quantity: order.quantity })}
          </div>
        </div>
        {open && canEdit && (
          <div className="flex gap-1 shrink-0">
            <Button variant="ghost" size="sm" className={TOUCH_ICON} onClick={onEdit} aria-label={t('common.edit')}>
              <Pencil className="w-4 h-4" />
            </Button>
            <Button
              variant="ghost"
              size="sm"
              className={TOUCH_ICON}
              onClick={onCancel}
              aria-label={t('stockOrders.cancel')}
            >
              <XCircle className="w-4 h-4" />
            </Button>
          </div>
        )}
      </div>
      <div className="mt-2">
        <Bar ready={order.units_ready} of={order.quantity} label={title} />
      </div>
      <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-bambu-gray">
        {order.printing_on.length > 0 && (
          <span className="inline-flex items-center gap-1 text-bambu-green">
            <Printer className="w-3.5 h-3.5" />
            {t('manualOrders.printingOn', { printers: order.printing_on.join(', ') })}
          </span>
        )}
        {(order.completed_at || order.created_at) && (
          <span>
            {open
              ? t('manualOrders.created', { when: formatDateTime(order.created_at, timeFormat) })
              : formatDateTime(order.completed_at ?? order.created_at, timeFormat)}
          </span>
        )}
      </div>
      <ul className="mt-3 border-t border-bambu-dark-tertiary divide-y divide-bambu-dark-tertiary">
        {order.lines.map((line) => (
          <StockLineRow key={line.product_id} line={line} open={open} />
        ))}
      </ul>
    </Card>
  );
}

function StockLineRow({ line, open }: { line: StockOrderLine; open: boolean }) {
  const { t } = useTranslation();
  const done = line.units_ready >= line.quantity;
  const started = line.parts.some((part) => part.ready > 0);
  const now = [
    line.printing > 0 ? t('stockOrders.printing', { n: line.printing }) : null,
    line.waiting > 0 ? t('stockOrders.waiting', { n: line.waiting }) : null,
  ].filter(Boolean);

  return (
    <li className="py-2 last:pb-0 flex items-start gap-2.5">
      <span className="w-9 h-9 rounded bg-bambu-dark overflow-hidden flex items-center justify-center shrink-0">
        {line.has_thumbnail ? (
          <img
            src={api.getProductThumbnailUrl(line.product_id, line.thumbnail_version)}
            alt=""
            loading="lazy"
            className="w-full h-full object-cover"
          />
        ) : (
          <Boxes className="w-4 h-4 text-bambu-gray" />
        )}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline gap-2">
          <span className="min-w-0 flex-1 text-sm text-white break-words">{line.product_name}</span>
          <span className={`text-sm tabular-nums shrink-0 ${done ? 'text-bambu-green' : 'text-white'}`}>
            {done && <Check className="inline w-3.5 h-3.5 mr-1" />}
            {line.units_ready}/{line.quantity}
          </span>
        </div>
        {open && !done && (
          <div className="text-xs text-bambu-gray leading-relaxed">
            {line.blocked ? (
              <span className="text-amber-600 dark:text-amber-300">
                {t(line.blocked === 'failing' ? 'stockOrders.failing' : 'stockOrders.noPlates')}
              </span>
            ) : (
              <span>{now.length ? now.join(' · ') : t('stockOrders.later')}</span>
            )}
            {/* A box of several parts: what is printed of each, before whole boxes add up. */}
            {started && line.parts.length > 1 && (
              <span className="block">{line.parts.map((p) => `${p.name} ${p.ready}/${p.needed}`).join(' · ')}</span>
            )}
          </div>
        )}
      </div>
    </li>
  );
}
