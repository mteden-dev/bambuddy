/**
 * Fork: the dashboard shows which printer the queue cannot send files to: the
 * card wears a ring and a banner, the summary bar counts it, and tapping the
 * count lists just those printers (services/queue_blocks).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { screen, waitFor, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';

const printer = (id: number, name: string, model: string) => ({
  id,
  name,
  ip_address: `192.0.2.${id}`,
  serial_number: `01P00A00000000${id}`,
  access_code: '12345678',
  model,
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
});

const status = {
  connected: true,
  state: 'FINISH',
  awaiting_plate_clear: false,
  progress: 100,
  layer_num: 0,
  total_layers: 0,
  temperatures: { nozzle: 25, bed: 25, chamber: 25 },
  remaining_time: 0,
  filename: null,
  wifi_signal: -47,
  vt_tray: [],
  ams: [],
};

const blocked = {
  printer_id: 6,
  kind: 'upload_refused',
  failure: 'timeout',
  refusals: 6,
  since: new Date(Date.now() - 3 * 3600_000).toISOString(),
  retry_at: new Date(Date.now() + 40 * 60_000).toISOString(),
  retrying: false,
  needs_action: true,
  item_ids: [919],
};

function serve(blocks: unknown[]) {
  server.use(
    http.get('/api/v1/printers/', () =>
      HttpResponse.json([printer(6, '006 BigBoy', 'H2S'), printer(4, '001', 'P1S')]),
    ),
    http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)),
    http.get('/api/v1/queue-blocks', () => HttpResponse.json(blocks)),
  );
}

// The shared setup's localStorage stores nothing; the filter is remembered there.
const store = new Map<string, string>();

describe('a printer the queue cannot send to', () => {
  beforeEach(() => {
    store.clear();
    vi.mocked(localStorage.getItem).mockImplementation((key: string) => store.get(key) ?? null);
    vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
      store.set(key, String(value));
    });
  });
  afterEach(() => {
    store.clear();
    vi.mocked(localStorage.getItem).mockReset();
    vi.mocked(localStorage.setItem).mockReset();
  });

  it('wears a red frame and a banner on its card, and only on its card', async () => {
    serve([blocked]);
    render(<PrintersPage />);

    const banner = await screen.findByTestId('printer-queue-block');
    expect(banner).toHaveTextContent('Its file service is not answering.');
    const card = banner.closest('#printer-card-6');
    expect(card).not.toBeNull();
    expect(card).toHaveAttribute('data-queue-block', 'action');
    expect(card?.className).toContain('outline-red-500/80');
    expect(document.querySelector('#printer-card-4')).not.toHaveAttribute('data-queue-block');
    expect(screen.getAllByTestId('printer-queue-block')).toHaveLength(1);
  });

  it('is counted in the summary bar, and tapping the count lists just it', async () => {
    serve([blocked]);
    render(<PrintersPage />);

    const count = await screen.findByTestId('summary-queue-blocked');
    expect(count).toHaveTextContent('1 blocked queue');
    expect(count).toHaveAttribute('title', '006 BigBoy');
    await waitFor(() => expect(document.querySelector('#printer-card-4')).not.toBeNull());

    fireEvent.click(count);

    await waitFor(() => expect(document.querySelector('#printer-card-4')).toBeNull());
    expect(document.querySelector('#printer-card-6')).not.toBeNull();
    expect(localStorage.getItem('printerStatusFilter')).toBe('queue_blocked');
  });

  it('a remembered filter lets go once nothing is blocked', async () => {
    localStorage.setItem('printerStatusFilter', 'queue_blocked');
    serve([]);
    render(<PrintersPage />);

    await waitFor(() => expect(localStorage.getItem('printerStatusFilter')).toBe('all'));
    await waitFor(() => expect(document.querySelector('#printer-card-4')).not.toBeNull());
    expect(screen.queryByTestId('summary-queue-blocked')).not.toBeInTheDocument();
  });
});
