import { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Info, Loader2 } from 'lucide-react';
import { api } from '../../api/client';
import type { PlateOrderChoice } from '../../api/client';
import { useToast } from '../../contexts/ToastContext';
import { parseUTCDate } from '../../utils/date';

interface PlateOrderPickerProps {
  /** The queue job of a product plate (the plan's, or its file queued by hand). */
  queueItemId: number;
  /** The user may change queue jobs. */
  canModify: boolean;
  /** The plate's name, for the picker's label. */
  plateName?: string;
  className?: string;
}

function choiceText(
  choice: PlateOrderChoice,
  severalProducts: boolean,
  language: string,
  t: (key: string, options?: Record<string, unknown>) => string,
): string {
  const parts = [choice.label];
  if (severalProducts) parts.push(choice.product);
  const due = parseUTCDate(choice.due);
  if (due) {
    parts.push(
      t('plateOrder.due', {
        date: due.toLocaleString(language, { weekday: 'short', day: 'numeric', month: 'numeric' }),
      }),
    );
  }
  if (choice.priority) parts.push(t('plateOrder.priority'));
  return parts.join(' · ');
}

/**
 * Fork (products): which open order a plate in the queue prints for. By
 * default its pieces are shared out as usual (the stock first, then the
 * plates in the order they print, the orders by priority and due date); an
 * order picked here gets them first, also once printed, and the rest goes on
 * to the others (PUT /products/queue-items/{id}/order). A plate queued by hand
 * that does not count counts once assigned. Renders nothing for a queue job
 * that prints no product plate, or one that finished.
 */
export function PlateOrderPicker({ queueItemId, canModify, plateName, className = '' }: PlateOrderPickerProps) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const selectId = useId();
  const options = useQuery({
    queryKey: ['products', 'plate-order', queueItemId],
    queryFn: () => api.getPlateOrderOptions(queueItemId),
    staleTime: 15_000,
    retry: false,
  });
  const assign = useMutation({
    mutationFn: (orderId: number | null) => api.setPlateOrder(queueItemId, orderId),
    onSuccess: (_, orderId) => {
      for (const key of [['queue'], ['products'], ['product'], ['base-sync']]) {
        queryClient.invalidateQueries({ queryKey: key });
      }
      const label = options.data?.orders.find((o) => o.product_order_id === orderId)?.label;
      showToast(orderId != null ? t('plateOrder.saved', { order: label ?? `#${orderId}` }) : t('plateOrder.cleared'), 'success');
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  const data = options.data;
  if (!data || !data.assignable) return null;
  const severalProducts = new Set(data.orders.map((o) => o.product)).size > 1;
  const serving = data.serving.map((o) => o.label).join(', ');

  return (
    <div className={`space-y-1.5 ${className}`} data-testid="plate-order">
      <label htmlFor={selectId} className="block text-xs font-medium text-bambu-gray">
        {t('plateOrder.title')}
      </label>
      {data.orders.length === 0 && data.for_order_id == null ? (
        <p className="text-xs text-bambu-gray">{t('plateOrder.none')}</p>
      ) : (
        <div className="flex items-center gap-2 min-w-0">
          <select
            id={selectId}
            className="min-w-0 w-full sm:w-auto rounded-lg border border-bambu-dark-tertiary bg-bambu-dark px-2 py-1.5 text-sm text-white min-h-[36px] pointer-coarse:min-h-[44px]"
            value={data.for_order_id ?? ''}
            disabled={!canModify || assign.isPending}
            aria-label={plateName ? t('plateOrder.label', { plate: plateName }) : undefined}
            data-testid="plate-order-select"
            onChange={(e) => assign.mutate(e.target.value ? Number(e.target.value) : null)}
          >
            <option value="">{t('plateOrder.auto')}</option>
            {data.orders.map((choice) => (
              <option key={choice.product_order_id} value={choice.product_order_id} title={choice.title}>
                {choiceText(choice, severalProducts, i18n.language, t)}
              </option>
            ))}
          </select>
          {assign.isPending && <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin text-bambu-gray shrink-0" />}
        </div>
      )}
      {data.for_order_id == null && (data.counted || !data.by_hand) && (
        <p className="text-xs text-bambu-gray-light break-words" data-testid="plate-order-serving">
          {serving ? t('plateOrder.current', { orders: serving }) : t('plateOrder.stock')}
        </p>
      )}
      {data.by_hand && !data.counted && (
        <p className="flex items-start gap-1.5 text-xs text-bambu-gray-light">
          <Info aria-hidden="true" className="w-3.5 h-3.5 mt-0.5 shrink-0" />
          {t('plateOrder.handHint')}
        </p>
      )}
      <p className="text-[11px] text-bambu-gray/80">{t('plateOrder.help')}</p>
    </div>
  );
}
