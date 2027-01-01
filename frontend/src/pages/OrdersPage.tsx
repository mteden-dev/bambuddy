import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useQuery } from '@tanstack/react-query';
import { ClipboardCheck, Hand, Package, ShoppingBag, ShoppingCart } from 'lucide-react';
import { api } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { BaseOrdersView } from '../components/products/BaseOrdersView';
import { ManualOrdersView } from '../components/products/ManualOrdersView';
import { ProductQcView } from '../components/products/ProductQc';
import { StockOrdersView } from '../components/products/StockOrdersView';
import { useProductsReplanned } from '../components/products/useProductsReplanned';

type Tab = 'base' | 'manual' | 'stock' | 'qc';
const TABS: Tab[] = ['base', 'manual', 'stock', 'qc'];
const TAB_KEY = 'orders.activeTab';

function initialTab(): Tab {
  const search = new URLSearchParams(window.location.search);
  // A link to one order (?order=<Base id>) opens the orders.
  if (search.get('order')) return 'base';
  // A queue chip of an order entered by hand (?manual=<product order id>) opens those.
  if (search.get('manual')) return 'manual';
  // One of a print for stock (?stock=<stock order id>) opens the stock orders.
  if (search.get('stock')) return 'stock';
  const url = search.get('tab');
  if (TABS.includes(url as Tab)) return url as Tab;
  try {
    const stored = localStorage.getItem(TAB_KEY);
    return TABS.includes(stored as Tab) ? (stored as Tab) : 'base';
  } catch {
    return 'base';
  }
}

/**
 * Fork (Base sync): orders on their own page, next to Products in the
 * sidebar: orders from Base (base.com) in the first tab, orders entered by
 * hand (from products) in the second, products printed for stock in the third,
 * finished prints of products to check in the last. See components/products.
 */
export function OrdersPage() {
  const { t } = useTranslation();
  const { hasPermission } = useAuth();
  // A plan made elsewhere (another tab, the queue, a Base read) shows here too.
  useProductsReplanned();
  const [tab, setTab] = useState<Tab>(initialTab);
  const { data: toCheck } = useQuery({
    queryKey: ['products', 'qc'],
    queryFn: () => api.getProductsToCheck(),
    refetchInterval: 60_000,
  });

  const choose = (next: Tab) => {
    setTab(next);
    try {
      localStorage.setItem(TAB_KEY, next);
    } catch {
      // a private window: the tab is just not remembered
    }
  };

  return (
    <div className="p-4 md:p-8">
      <div className="mb-6">
        <h1 className="text-2xl font-bold text-white flex items-center gap-3">
          <ShoppingCart className="w-7 h-7 text-bambu-green" />
          {t('orders.title')}
        </h1>
        <p className="text-bambu-gray mt-1">{t('orders.subtitle')}</p>
      </div>
      <div className="flex gap-1 border-b border-bambu-dark-tertiary mb-6 overflow-x-auto" role="tablist">
        {([
          { id: 'base' as const, label: t('orders.tabs.base'), icon: ShoppingBag },
          { id: 'manual' as const, label: t('orders.tabs.manual'), icon: Hand },
          { id: 'stock' as const, label: t('orders.tabs.stock'), icon: Package },
          { id: 'qc' as const, label: t('orders.tabs.qc'), icon: ClipboardCheck, count: toCheck?.length ?? 0 },
        ] as { id: Tab; label: string; icon: typeof ShoppingBag; count?: number }[]).map(({ id, label, icon: Icon, count }) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            onClick={() => choose(id)}
            className={`px-4 max-sm:px-2 py-2.5 text-sm flex items-center gap-2 max-sm:gap-1.5 border-b-2 -mb-px transition-colors whitespace-nowrap pointer-coarse:min-h-[44px] ${
              tab === id ? 'text-white border-bambu-green font-medium' : 'text-bambu-gray border-transparent hover:text-white'
            }`}
          >
            {/* Four tabs: on a phone the names alone, so the last one and its count stay in sight. */}
            <Icon className="w-4 h-4 max-sm:hidden" />
            {label}
            {!!count && (
              <span className="text-xs px-1.5 rounded-full bg-amber-500/20 text-amber-600 dark:text-amber-300">
                {count}
              </span>
            )}
          </button>
        ))}
      </div>
      {tab === 'base' && <BaseOrdersView hasPermission={hasPermission} />}
      {tab === 'manual' && <ManualOrdersView hasPermission={hasPermission} />}
      {tab === 'stock' && <StockOrdersView hasPermission={hasPermission} />}
      {tab === 'qc' && <ProductQcView hasPermission={hasPermission} />}
    </div>
  );
}
