import { useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Boxes, Loader2, Package, Plus, X } from 'lucide-react';
import { api } from '../../api/client';
import type { Product, StockOrder } from '../../api/client';
import { Card, CardContent } from '../Card';
import { Button } from '../Button';
import { NumberInput } from '../NumberInput';
import { invalidatePlanQueries } from '../../utils/products';
import { useModalBehavior } from '../../hooks/useModalBehavior';
import { useDiscardGuard } from './useDiscardGuard';

// 16 px on a phone: a smaller field makes iOS zoom in on focus.
const inputClass =
  'px-3 py-2 any-pointer-coarse:min-h-[44px] bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white placeholder-bambu-gray text-base sm:text-sm focus:border-bambu-green focus:outline-none';
const TOUCH = 'any-pointer-coarse:min-h-[44px]!';
const DEFAULT_QUANTITY = 10;

interface Line {
  productId: number;
  name: string;
  quantity: number;
}

interface StockOrderModalProps {
  products: Product[];
  /** The open stock order to change; none for a new one. */
  order?: StockOrder | null;
  onClose: () => void;
  onSaved: (order: StockOrder) => void;
}

/** Whether every word typed is in the name: "9x19 100" finds "AB-9x19.100.B". */
function matches(name: string, typed: string): boolean {
  const lower = name.toLowerCase();
  return typed
    .toLowerCase()
    .split(/\s+/)
    .every((word) => lower.includes(word));
}

/** Fork: several products to print for stock, and how many of each; they print in this order. */
export function StockOrderModal({ products, order, onClose, onSaved }: StockOrderModalProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [name, setName] = useState(order?.name ?? '');
  const [lines, setLines] = useState<Line[]>(
    () =>
      order?.lines.map((l) => ({ productId: l.product_id, name: l.product_name, quantity: l.quantity })) ?? [],
  );
  const [typed, setTyped] = useState('');
  const [error, setError] = useState<string | null>(null);

  const mutation = useMutation({
    mutationFn: () => {
      const data = {
        name: name.trim() || null,
        lines: lines.map((l) => ({ product_id: l.productId, quantity: l.quantity })),
      };
      return order ? api.updateStockOrder(order.id, data) : api.createStockOrder(data);
    },
    onSuccess: (saved) => {
      invalidatePlanQueries(queryClient);
      onSaved(saved);
      onClose();
    },
    onError: (e: Error) => setError(e.message),
  });
  // Planning takes seconds: the dialog stays until it answers, so nothing is sent twice unseen.
  const pending = mutation.isPending;

  const state = JSON.stringify([name, lines]);
  const [baseline] = useState(state);
  const { requestClose, confirm } = useDiscardGuard(state !== baseline, onClose);
  const overlayRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  useModalBehavior(requestClose, overlayRef, { busy: pending, backCloses: 'narrow' });

  const chosen = new Set(lines.map((l) => l.productId));
  const offered = products.filter((p) => !chosen.has(p.id) && matches(p.name, typed.trim()));
  const total = lines.reduce((sum, l) => sum + l.quantity, 0);

  return (
    <div
      ref={overlayRef}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/60 sm:p-4"
    >
      <Card
        tabIndex={-1}
        className="outline-none w-full sm:max-w-lg max-h-[92dvh] flex flex-col rounded-b-none sm:rounded-b-xl"
      >
        <CardContent className="p-0 flex flex-col min-h-0">
          <div className="flex items-center justify-between p-4 border-b border-bambu-dark-tertiary">
            <div className="flex items-center gap-2 min-w-0">
              <Package className="w-5 h-5 text-bambu-green shrink-0" />
              <h2 id={titleId} className="text-lg font-semibold text-white truncate">
                {t(order ? 'stockOrders.form.editTitle' : 'stockOrders.newOrder')}
              </h2>
            </div>
            <button
              type="button"
              onClick={requestClose}
              disabled={pending}
              className="p-2 -m-2 any-pointer-coarse:min-h-[44px] any-pointer-coarse:min-w-[44px] flex items-center justify-center text-bambu-gray hover:text-white disabled:opacity-40"
              aria-label={t('common.close')}
            >
              <X className="w-5 h-5" />
            </button>
          </div>
          <form
            className="flex flex-col min-h-0"
            onSubmit={(e) => {
              e.preventDefault();
              if (!lines.length || pending) return;
              setError(null);
              mutation.mutate();
            }}
          >
            <div className="p-4 space-y-4 overflow-y-auto min-h-0">
              <div>
                <h3 className="text-sm text-bambu-gray mb-1.5">{t('stockOrders.form.products')}</h3>
                {lines.length === 0 ? (
                  <p className="text-sm text-bambu-gray">{t('stockOrders.form.empty')}</p>
                ) : (
                  <ul className="space-y-1.5">
                    {lines.map((line) => (
                      <li key={line.productId} className="flex items-center gap-2">
                        <span className="min-w-0 flex-1 text-sm text-white break-words">{line.name}</span>
                        <NumberInput
                          min={1}
                          max={10000}
                          fallback={1}
                          inputMode="numeric"
                          aria-label={t('stockOrders.form.quantityOf', { name: line.name })}
                          className={`${inputClass} w-20 text-right tabular-nums shrink-0`}
                          value={line.quantity}
                          onFocus={(e) => e.target.select()}
                          onChange={(quantity) =>
                            setLines((all) => all.map((l) => (l.productId === line.productId ? { ...l, quantity } : l)))
                          }
                        />
                        <button
                          type="button"
                          onClick={() => setLines((all) => all.filter((l) => l.productId !== line.productId))}
                          className="p-2 any-pointer-coarse:min-h-[44px] any-pointer-coarse:min-w-[44px] flex items-center justify-center text-bambu-gray hover:text-white shrink-0"
                          aria-label={t('stockOrders.form.remove', { name: line.name })}
                        >
                          <X className="w-4 h-4" />
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div>
                <input
                  type="search"
                  className={`${inputClass} w-full`}
                  value={typed}
                  onChange={(e) => setTyped(e.target.value)}
                  // Enter adds the first match, so several go in without leaving the keyboard.
                  onKeyDown={(e) => {
                    if (e.key !== 'Enter') return;
                    e.preventDefault();
                    const first = offered.find((p) => p.plates.length);
                    if (typed.trim() && first) {
                      setLines((all) => [...all, { productId: first.id, name: first.name, quantity: DEFAULT_QUANTITY }]);
                      setTyped('');
                    }
                  }}
                  placeholder={t('stockOrders.form.search')}
                  aria-label={t('stockOrders.form.search')}
                />
                <ul className="mt-1.5 max-h-56 overflow-y-auto rounded-lg border border-bambu-dark-tertiary divide-y divide-bambu-dark-tertiary">
                  {offered.length === 0 && (
                    <li className="px-3 py-3 text-sm text-bambu-gray">{t('stockOrders.form.noMatch')}</li>
                  )}
                  {offered.map((product) => (
                    <li key={product.id}>
                      <button
                        type="button"
                        disabled={!product.plates.length}
                        onClick={() =>
                          setLines((all) => [
                            ...all,
                            { productId: product.id, name: product.name, quantity: DEFAULT_QUANTITY },
                          ])
                        }
                        className="w-full flex items-center gap-3 px-3 py-1.5 min-h-[44px] text-left text-sm text-white hover:bg-bambu-dark-tertiary disabled:opacity-50 disabled:hover:bg-transparent"
                      >
                        <span className="w-8 h-8 rounded bg-bambu-dark overflow-hidden flex items-center justify-center shrink-0">
                          {product.has_thumbnail ? (
                            <img
                              src={api.getProductThumbnailUrl(product.id, product.thumbnail_version)}
                              alt=""
                              loading="lazy"
                              className="w-full h-full object-cover"
                            />
                          ) : (
                            <Boxes className="w-4 h-4 text-bambu-gray" />
                          )}
                        </span>
                        <span className="min-w-0 flex-1 break-words">
                          {product.name}
                          {!product.plates.length && (
                            <span className="text-bambu-gray"> {t('products.order.noPlates')}</span>
                          )}
                        </span>
                        <Plus className="w-4 h-4 text-bambu-green shrink-0" />
                      </button>
                    </li>
                  ))}
                </ul>
              </div>

              <label className="block">
                <span className="block text-sm text-bambu-gray mb-1">{t('stockOrders.form.name')}</span>
                <input
                  className={`${inputClass} w-full`}
                  maxLength={255}
                  value={name}
                  placeholder={t('stockOrders.form.namePlaceholder')}
                  onChange={(e) => setName(e.target.value)}
                />
              </label>
              <p className="text-xs text-bambu-gray">{t('stockOrders.form.hint')}</p>
            </div>

            <div className="p-4 border-t border-bambu-dark-tertiary space-y-2 max-sm:any-pointer-coarse:pb-8">
              {error && (
                <p role="alert" className="text-sm text-red-500 dark:text-red-400">
                  {error}
                </p>
              )}
              {pending && (
                <p role="status" className="text-sm text-bambu-gray">
                  {t('stockOrders.form.planning')}
                </p>
              )}
              <div className="flex items-center justify-between gap-3">
                <span className="text-sm text-white font-medium tabular-nums">
                  {t('stockOrders.form.total', { n: total })}
                </span>
                <Button type="submit" className={TOUCH} disabled={pending || !lines.length}>
                  {pending && <Loader2 className="w-4 h-4 animate-spin" />}
                  {t(order ? 'common.save' : 'stockOrders.form.add')}
                </Button>
              </div>
            </div>
          </form>
        </CardContent>
      </Card>
      {confirm}
    </div>
  );
}
