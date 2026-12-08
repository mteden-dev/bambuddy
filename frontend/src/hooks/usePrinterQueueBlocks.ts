import { useQuery } from '@tanstack/react-query';
import { api, type PrinterQueueBlock } from '../api/client';

/**
 * The query key every reader of GET /queue-blocks shares (fork). Under 'queue',
 * so whatever refreshes the queue refreshes the blocks too.
 */
export const QUEUE_BLOCKS_KEY = ['queue', 'blocks'] as const;

/**
 * Fork: printers the queue cannot send files to (services/queue_blocks), one
 * request for every card, the summary bar and the queue. A failure (an older
 * server, no right to read printers) leaves it undefined and nothing shows.
 */
export function usePrinterQueueBlocks(): PrinterQueueBlock[] | undefined {
  const { data } = useQuery({
    queryKey: QUEUE_BLOCKS_KEY,
    queryFn: () => api.getQueueBlocks(),
    refetchInterval: 30_000,
    staleTime: 15_000,
    retry: false,
  });
  return data;
}

/** Fork: the block on one printer, if the queue cannot send to it. */
export function useQueueBlockFor(printerId: number): PrinterQueueBlock | undefined {
  return usePrinterQueueBlocks()?.find((block) => block.printer_id === printerId);
}

/** Fork: the block holding up one queue job, if any. */
export function useQueueBlockForItem(itemId: number): PrinterQueueBlock | undefined {
  return usePrinterQueueBlocks()?.find((block) => block.item_ids.includes(itemId));
}
