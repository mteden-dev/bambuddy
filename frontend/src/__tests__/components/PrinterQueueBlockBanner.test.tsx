/**
 * Fork: a printer the queue cannot send files to says why, since when, when it
 * tries again, and offers "Retry now" (services/queue_blocks).
 */
import { describe, it, expect } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import type { PrinterQueueBlock } from '../../api/client';
import { PrinterQueueBlockBanner, QueueBlockRetryHint } from '../../components/PrinterQueueBlockBanner';

const inMinutes = (minutes: number) => new Date(Date.now() + minutes * 60_000).toISOString();

const block = (extra: Partial<PrinterQueueBlock> = {}): PrinterQueueBlock => ({
  printer_id: 6,
  kind: 'upload_refused',
  failure: 'timeout',
  refusals: 6,
  since: inMinutes(-200),
  retry_at: inMinutes(40),
  retrying: false,
  needs_action: true,
  item_ids: [919, 928, 931],
  ...extra,
});

describe('PrinterQueueBlockBanner', () => {
  it('says the file service is not answering, what to do and when it tries again', () => {
    render(<PrinterQueueBlockBanner block={block()} />);

    const banner = screen.getByTestId('printer-queue-block');
    expect(banner).toHaveAttribute('data-needs-action', 'true');
    expect(banner).toHaveTextContent('The queue cannot send files to this printer');
    expect(banner).toHaveTextContent('Its file service is not answering.');
    expect(banner).toHaveTextContent('Restarting the printer usually helps');
    const meta = screen.getByTestId('printer-queue-block-meta').textContent ?? '';
    expect(meta).toMatch(/attempts: 6/);
    expect(meta).toMatch(/Next try /);
    expect(meta).toMatch(/Jobs waiting: 3/);
    // The first job's details, where "Why?" lists every refusal.
    expect(screen.getByRole('link', { name: 'Why?' })).toHaveAttribute('href', '/queue?item=919');
  });

  it('gives each refusal its own advice', () => {
    render(<PrinterQueueBlockBanner block={block({ failure: 'storage' })} />);
    expect(screen.getByTestId('printer-queue-block')).toHaveTextContent(
      'It refused to store the file. Check its SD card or USB drive.',
    );
  });

  it('is amber while it may still clear by itself', () => {
    render(<PrinterQueueBlockBanner block={block({ needs_action: false, failure: 'handshake' })} />);
    const banner = screen.getByTestId('printer-queue-block');
    expect(banner).toHaveAttribute('data-needs-action', 'false');
    expect(banner).toHaveTextContent('This usually clears by itself.');
  });

  it('retries now and says when', async () => {
    let asked: string | null = null;
    server.use(
      http.post('/api/v1/queue-blocks/:id/retry', ({ params }) => {
        asked = String(params.id);
        return HttpResponse.json({ printer_id: 6, backoff_ended: true });
      }),
    );
    render(<PrinterQueueBlockBanner block={block()} />);

    fireEvent.click(screen.getByTestId('printer-queue-block-retry'));

    await waitFor(() => expect(asked).toBe('6'));
    expect(await screen.findByText('Bambuddy will try again within 30 s')).toBeInTheDocument();
  });

  it('has nothing to bring forward once the retry is under way', () => {
    render(<PrinterQueueBlockBanner block={block({ retry_at: null, retrying: true })} />);
    expect(screen.getByTestId('printer-queue-block-retry')).toBeDisabled();
    expect(screen.getByTestId('printer-queue-block-meta')).toHaveTextContent('Trying again now…');
  });

  it('names the printer in a job’s details and leaves out the link to them', () => {
    render(<PrinterQueueBlockBanner block={block()} variant="details" printerName="006 BigBoy" />);
    expect(screen.getByTestId('printer-queue-block')).toHaveTextContent('The queue cannot send files to 006 BigBoy');
    expect(screen.queryByRole('link', { name: 'Why?' })).not.toBeInTheDocument();
  });

  it('fits one line on a compact card', () => {
    render(<PrinterQueueBlockBanner block={block()} variant="compact" />);
    expect(screen.getByTestId('printer-queue-block')).toHaveTextContent('Queue blocked · Its file service is not answering.');
    expect(screen.getByRole('button', { name: 'Retry now' })).toBeInTheDocument();
  });
});

describe('QueueBlockRetryHint', () => {
  it('tells a queue row when its printer tries again', async () => {
    server.use(http.get('/api/v1/queue-blocks', () => HttpResponse.json([block()])));
    render(<QueueBlockRetryHint itemId={928} />);
    expect(await screen.findByTestId('queue-block-retry-hint')).toHaveTextContent(/· Next try /);
  });

  it('says nothing for a job no block holds', async () => {
    server.use(http.get('/api/v1/queue-blocks', () => HttpResponse.json([block()])));
    render(<QueueBlockRetryHint itemId={1} />);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId('queue-block-retry-hint')).not.toBeInTheDocument();
  });
});
