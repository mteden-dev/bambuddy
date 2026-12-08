import { useMutation, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Loader2, RotateCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { api, type PrinterQueueBlock } from '../api/client';
import { useAuth } from '../contexts/AuthContext';
import { useToast } from '../contexts/ToastContext';
import { QUEUE_BLOCKS_KEY, useQueueBlockForItem } from '../hooks/usePrinterQueueBlocks';
import { Button } from './Button';
import { queueBlockAdvice, queueBlockFailure, queueBlockTone, queueBlockWhen as when } from '../utils/queueBlock';

interface PrinterQueueBlockBannerProps {
  block: PrinterQueueBlock;
  /** card: the printer card; compact: its one-line form; details: a queue job's details (names the printer). */
  variant?: 'card' | 'compact' | 'details';
  printerName?: string;
}

/**
 * Fork: the queue cannot send files to this printer (services/queue_blocks):
 * why, since when, when it tries again, and "Retry now". 8.12.2026 a printer
 * whose file service stopped answering held six jobs for hours while its card
 * looked like any finished printer.
 */
export function PrinterQueueBlockBanner({ block, variant = 'card', printerName }: PrinterQueueBlockBannerProps) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { hasPermission } = useAuth();
  const canRetry = hasPermission('printers:control');

  const retry = useMutation({
    mutationFn: () => api.retryQueueBlock(block.printer_id),
    onSuccess: () => {
      showToast(t('printers.queueBlock.retryQueued'));
      queryClient.invalidateQueries({ queryKey: QUEUE_BLOCKS_KEY });
    },
    onError: (error: Error) => showToast(error.message || t('printers.queueBlock.retryFailed'), 'error'),
  });
  // Nothing to bring forward once the retry is due or under way.
  const retryDisabled = retry.isPending || block.retrying || block.retry_at == null;

  const failure = t(`printers.queueBlock.failure.${queueBlockFailure(block.failure)}`);
  const advice = t(`printers.queueBlock.advice.${queueBlockAdvice(block.failure)}`);
  const meta = [
    block.since ? t('printers.queueBlock.since', { time: when(block.since, i18n.language), n: block.refusals }) : null,
    block.retrying || block.retry_at == null
      ? t('printers.queueBlock.tryingNow')
      : t('printers.queueBlock.nextTry', { time: when(block.retry_at, i18n.language) }),
    block.item_ids.length > 0 ? t('printers.queueBlock.waiting', { n: block.item_ids.length }) : null,
  ].filter(Boolean).join(' · ');

  const retryButton = (compact: boolean) => canRetry && (
    <Button
      variant="secondary"
      size="sm"
      onClick={(event) => {
        // The card opens its drilldown on a click.
        event.stopPropagation();
        retry.mutate();
      }}
      disabled={retryDisabled}
      className={compact ? '!px-2 shrink-0' : 'shrink-0'}
      aria-label={t('printers.queueBlock.retryNow')}
      title={t('printers.queueBlock.retryNow')}
      data-testid="printer-queue-block-retry"
    >
      {retry.isPending ? <Loader2 className="w-4 h-4 animate-spin" /> : <RotateCw className="w-4 h-4" />}
      {!compact && t('printers.queueBlock.retryNow')}
    </Button>
  );

  if (variant === 'compact') {
    return (
      <div
        role="status"
        data-testid="printer-queue-block"
        data-needs-action={block.needs_action ? 'true' : 'false'}
        className={`mt-2 flex items-center gap-2 rounded-lg border px-2 py-1 ${queueBlockTone(block)}`}
        title={`${t('printers.queueBlock.title')}. ${failure} ${advice} ${meta}`}
      >
        <AlertTriangle className="w-[var(--pc-i3,0.75rem)] h-[var(--pc-i3,0.75rem)] shrink-0" aria-hidden />
        <span className="min-w-0 flex-1 truncate text-[length:var(--pc-t11,11px)] font-medium">
          {t('printers.queueBlock.compact')} · {failure}
        </span>
        {retryButton(true)}
      </div>
    );
  }

  const firstItemId = block.item_ids[0];
  return (
    <div
      role="status"
      data-testid="printer-queue-block"
      data-needs-action={block.needs_action ? 'true' : 'false'}
      className={`rounded-lg border px-3 py-2.5 text-xs ${variant === 'card' ? 'mb-3' : 'mt-2'} ${queueBlockTone(block)}`}
    >
      <div className="flex items-start gap-2">
        <AlertTriangle className="w-4 h-4 shrink-0 mt-px" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium break-words">
            {variant === 'details' && printerName
              ? t('printers.queueBlock.titleOn', { printer: printerName })
              : t('printers.queueBlock.title')}
          </p>
          <p className="mt-0.5 break-words">{failure} {advice}</p>
          <p className="mt-1 text-bambu-gray break-words" data-testid="printer-queue-block-meta">{meta}</p>
        </div>
      </div>
      {(canRetry || (variant === 'card' && firstItemId != null)) && (
        <div className="mt-2 flex items-center justify-end gap-2">
          {variant === 'card' && firstItemId != null && (
            // The job's details, whose "Why?" has every refusal from the decision trace.
            <Link
              to={`/queue?item=${firstItemId}`}
              onClick={(event) => event.stopPropagation()}
              className="mr-auto text-xs underline underline-offset-2 hover:opacity-80 inline-flex items-center min-h-[44px] md:pointer-fine:min-h-0"
            >
              {t('printers.queueBlock.why')}
            </Link>
          )}
          {retryButton(false)}
        </div>
      )}
    </div>
  );
}

/**
 * Fork: when the printer a queue row waits on tries its upload again, after the
 * row's reason ("… Bambuddy will retry automatically" said nothing of when).
 */
export function QueueBlockRetryHint({ itemId }: { itemId: number }) {
  const { t, i18n } = useTranslation();
  const block = useQueueBlockForItem(itemId);
  if (!block) return null;
  return (
    <span data-testid="queue-block-retry-hint">
      {' · '}
      {block.retrying || block.retry_at == null
        ? t('printers.queueBlock.tryingNow')
        : t('printers.queueBlock.nextTry', { time: when(block.retry_at, i18n.language) })}
    </span>
  );
}
