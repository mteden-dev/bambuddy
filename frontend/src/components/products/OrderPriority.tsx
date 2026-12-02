import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Flame, Loader2 } from 'lucide-react';
import { api } from '../../api/client';
import type { PlanSideEffects } from '../../api/client';
import { useToast } from '../../contexts/ToastContext';
import { invalidatePlanQueries } from '../../utils/products';
import { usePlanReport, withNote } from './usePlanReport';

/** A Base order (its Base id) or an order entered by hand (its product order id). */
export interface PriorityTarget {
  kind: 'base' | 'manual';
  orderId: number;
}

/**
 * Fork (orders): a priority order's mark, solid rose with a flame so it reads apart from the
 * Allegro "A" (orange) and the "late" badge (tinted red). Its plates are at the front of the
 * print queue, ahead of every other order's whatever its source or date.
 */
export function PriorityBadge({ className = '' }: { className?: string }) {
  const { t } = useTranslation();
  return (
    <span
      className={`inline-flex items-center gap-1 text-xs font-semibold px-1.5 py-0.5 rounded bg-rose-600 text-white shrink-0 ${className}`}
      title={t('baseSync.priority.hint')}
    >
      <Flame aria-hidden="true" className="w-3 h-3 fill-current" />
      {t('baseSync.priority.label')}
    </span>
  );
}

interface PriorityToggleProps {
  target: PriorityTarget;
  priority: boolean;
  /** The order as the queue labels it (a nick, "#1243"): in the toast and for a screen reader. */
  label: string;
  disabled?: boolean;
  /** Says what it does beside it ("to the front of the print queue"): in the plates dialog. */
  withHint?: boolean;
  className?: string;
  onChange?: (priority: boolean) => void;
}

/**
 * Fork (orders): a switch marking an order priority, saved at once (``PUT .../priority``). A
 * waiting Base order keeps the mark for when it is sent; one in production, or an order entered
 * by hand, is planned again with its plates at the front of the print queue. Shows the new state
 * while it saves and goes back if the save fails. 44 px tall on a touch screen.
 */
export function PriorityToggle({
  target,
  priority,
  label,
  disabled = false,
  withHint = false,
  className = '',
  onChange,
}: PriorityToggleProps) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const planNote = usePlanReport();
  const [on, setOn] = useState(priority);
  // The order as listed again (another screen, a later poll).
  useEffect(() => setOn(priority), [priority]);
  const mutation = useMutation({
    // Either answer says what else the plan did (a Base order, or a product's plan).
    mutationFn: (next: boolean): Promise<PlanSideEffects> =>
      target.kind === 'base'
        ? api.setBaseOrderPriority(target.orderId, next)
        : api.setManualOrderPriority(target.orderId, next),
    onMutate: (next) => setOn(next),
    onSuccess: (result, next) => {
      invalidatePlanQueries(queryClient);
      onChange?.(next);
      showToast(
        withNote(t(next ? 'baseSync.priority.toastOn' : 'baseSync.priority.toastOff', { label }), planNote(result)),
        'success',
      );
    },
    onError: (e: Error, next) => {
      setOn(!next);
      showToast(e.message, 'error');
    },
  });
  const busy = mutation.isPending;

  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={t('baseSync.priority.toggleLabel', { label })}
      title={t('baseSync.priority.hint')}
      disabled={disabled || busy}
      onClick={() => mutation.mutate(!on)}
      className={`inline-flex items-center gap-2 rounded-lg border px-3 py-1.5 text-sm font-medium transition-colors min-h-[36px] any-pointer-coarse:min-h-[44px] disabled:opacity-60 disabled:cursor-not-allowed ${
        on
          ? 'border-rose-500 bg-rose-600/15 text-rose-700 dark:text-rose-300'
          : 'border-bambu-dark-tertiary text-bambu-gray-light hover:border-bambu-gray hover:text-white'
      } ${className}`}
    >
      {busy ? (
        <Loader2 aria-hidden="true" className="w-4 h-4 animate-spin shrink-0" />
      ) : (
        <Flame aria-hidden="true" className={`w-4 h-4 shrink-0 ${on ? 'fill-current' : ''}`} />
      )}
      <span className="flex flex-col items-start text-left leading-tight">
        <span>{t('baseSync.priority.label')}</span>
        {withHint && <span className="text-xs font-normal opacity-80">{t('baseSync.priority.hint')}</span>}
      </span>
      {/* The switch's own state, for a glance: a pill that slides. */}
      <span
        aria-hidden="true"
        className={`ml-auto relative inline-flex h-5 w-9 shrink-0 rounded-full transition-colors ${
          on ? 'bg-rose-600' : 'bg-bambu-dark-tertiary'
        }`}
      >
        <span
          className={`absolute top-0.5 h-4 w-4 rounded-full bg-white transition-transform ${
            on ? 'translate-x-4' : 'translate-x-0.5'
          }`}
        />
      </span>
    </button>
  );
}
