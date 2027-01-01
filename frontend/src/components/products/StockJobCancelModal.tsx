import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Loader2, PackageX, RotateCcw } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { api } from '../../api/client';
import { Card, CardContent } from '../Card';
import { Button } from '../Button';
import { useToast } from '../../contexts/ToastContext';
import { useModalBehavior } from '../../hooks/useModalBehavior';
import { invalidatePlanQueries } from '../../utils/products';

const TOUCH = 'pointer-coarse:min-h-[44px]!';

type Choice = 'again' | 'end';
const CHOICES: { choice: Choice; icon: LucideIcon }[] = [
  { choice: 'again', icon: RotateCcw },
  { choice: 'end', icon: PackageX },
];

interface StockJobCancelModalProps {
  itemId: number;
  /** The print's name, as the queue shows it. */
  name: string;
  stockOrderId: number;
  onClose: () => void;
}

/**
 * Fork: cancelling a waiting print made for a stock order. The order still
 * wants its pieces, so a plain cancel would only bring another plate later:
 * this asks whether just this print goes, or nothing more is printed for it.
 */
export function StockJobCancelModal({ itemId, name, stockOrderId, onClose }: StockJobCancelModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [choice, setChoice] = useState<Choice | null>(null);

  const cancel = useMutation({
    mutationFn: async () => {
      if (choice === 'end') await api.cancelStockOrder(stockOrderId);
      else await api.cancelOrderJob(itemId, { then: 'replan' });
    },
    onSuccess: () => {
      invalidatePlanQueries(queryClient);
      if (choice === 'end') showToast(t('stockOrders.cancelled'), 'success');
      onClose();
    },
    onError: (e: Error) => showToast(e.message, 'error'),
  });

  const overlayRef = useRef<HTMLDivElement>(null);
  const requestClose = useModalBehavior(onClose, overlayRef, cancel.isPending);

  return (
    <div
      ref={overlayRef}
      className="fixed inset-0 z-50 bg-black/50 flex items-end sm:items-center justify-center sm:p-4"
      onClick={requestClose}
    >
      <Card
        tabIndex={-1}
        className="outline-none w-full sm:max-w-md max-h-[90dvh] overflow-y-auto rounded-b-none sm:rounded-b-xl"
        onClick={(e: React.MouseEvent) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="stock-job-cancel-title"
      >
        <CardContent className="p-4 sm:p-6 space-y-4">
          <div>
            <h3 id="stock-job-cancel-title" className="text-lg font-semibold text-white">
              {t('stockOrders.job.title')}
            </h3>
            <p className="text-sm text-bambu-gray break-words">{name}</p>
          </div>
          <div role="radiogroup" aria-labelledby="stock-job-cancel-title" className="space-y-2">
            {CHOICES.map(({ choice: value, icon: Icon }) => {
              const selected = choice === value;
              const tone = value === 'end' ? 'border-red-500/70 bg-red-500/10' : 'border-bambu-green bg-bambu-green/10';
              return (
                <button
                  key={value}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  onClick={() => setChoice(value)}
                  className={`w-full flex items-start gap-3 p-3 text-left min-h-[44px] rounded-lg border ${
                    selected ? tone : 'border-bambu-dark-tertiary'
                  }`}
                >
                  <Icon aria-hidden="true" className="w-5 h-5 mt-0.5 shrink-0 text-bambu-gray" />
                  <span className="min-w-0">
                    <span className="block text-sm font-medium text-white">{t(`stockOrders.job.${value}`)}</span>
                    <span className="block text-xs text-bambu-gray mt-0.5">{t(`stockOrders.job.${value}Hint`)}</span>
                  </span>
                </button>
              );
            })}
          </div>
          <div className="flex gap-3 pt-1">
            <Button variant="secondary" className={`flex-1 ${TOUCH}`} onClick={onClose} disabled={cancel.isPending}>
              {t('products.cancelJob.back')}
            </Button>
            <Button
              variant={choice === 'end' ? 'danger' : 'primary'}
              className={`flex-1 ${TOUCH}`}
              onClick={() => cancel.mutate()}
              disabled={!choice || cancel.isPending}
            >
              {cancel.isPending ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                t(choice ? (choice === 'end' ? 'stockOrders.cancel' : 'queue.confirm.cancelButton') : 'products.cancelJob.choose')
              )}
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
