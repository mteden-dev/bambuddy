/**
 * Tests for the PrinterQueueWidget component.
 *
 * This is a compact widget that shows "Next in queue" with the first pending
 * item's name and a "+N" badge if there are more items. Returns null when empty.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { screen, waitFor } from '@testing-library/react';
import { render } from '../utils';
import { PrinterQueueWidget } from '../../components/PrinterQueueWidget';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const mockQueueItems = [
  {
    id: 1,
    printer_id: 1,
    archive_id: 1,
    position: 1,
    status: 'pending',
    archive_name: 'First Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 3600,
    scheduled_time: null,
  },
  {
    id: 2,
    printer_id: 1,
    archive_id: 2,
    position: 2,
    status: 'pending',
    archive_name: 'Second Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 7200,
    scheduled_time: null,
  },
];

describe('PrinterQueueWidget', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/queue/', ({ request }) => {
        const url = new URL(request.url);
        const printerId = url.searchParams.get('printer_id');
        if (printerId === '1') {
          return HttpResponse.json(mockQueueItems);
        }
        return HttpResponse.json([]);
      })
    );
  });

  describe('rendering', () => {
    it('shows next in queue label', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Next in queue')).toBeInTheDocument();
      });
    });

    it('shows first pending item name', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });
    });

    it('shows additional items badge when multiple pending', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        // Shows "+1" badge since there are 2 items
        expect(screen.getByText('+1')).toBeInTheDocument();
      });
    });

    it('shows Waiting for unscheduled items', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Waiting')).toBeInTheDocument();
      });
    });
  });

  describe('empty state', () => {
    it('renders nothing when no pending items', async () => {
      const { container } = render(<PrinterQueueWidget printerId={999} />);

      // Wait for query to resolve
      await waitFor(() => {
        // Widget returns null when empty, so container should have no visible widget
        expect(container.querySelector('a[href="/queue"]')).not.toBeInTheDocument();
      });
    });
  });

  describe('single item', () => {
    it('does not show badge when only one item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([mockQueueItems[0]]);
        })
      );

      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });

      // Should not have a "+N" badge
      expect(screen.queryByText(/^\+\d+$/)).not.toBeInTheDocument();
    });
  });

  describe('link behavior', () => {
    it("links to the next job's details on the queue page (fork)", async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        const link = screen.getByRole('link');
        expect(link).toHaveAttribute('href', '/queue?item=1');
      });
    });
  });

  describe('a job with alternatives (#3815)', () => {
    const job = {
      id: 7,
      printer_id: null,
      target_model: 'H3C',
      position: 1,
      status: 'pending',
      archive_name: 'Bracket',
      scheduled_time: null,
      required_filament_types: null,
      filament_overrides: null,
      variants: [
        { library_file_id: 1, filename: 'b_h3c.3mf', target_model: 'H3C', position: 0, clears_plate: false },
        { library_file_id: 2, filename: 'b_h2d.3mf', target_model: 'H2D', position: 1, clears_plate: false },
      ],
    };

    beforeEach(() => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([job])));
    });

    it('marks it as an alternative on a printer of the second model', async () => {
      render(<PrinterQueueWidget printerId={2} printerModel="H2D" />);
      expect(await screen.findByText('Alternative')).toBeInTheDocument();
      expect(screen.getByTitle(/First choice is H3C/)).toBeInTheDocument();
    });

    it('does not mark it on a printer of the first model', async () => {
      render(<PrinterQueueWidget printerId={1} printerModel="H3C" />);
      expect(await screen.findByText('Next in queue')).toBeInTheDocument();
      expect(screen.queryByText('Alternative')).not.toBeInTheDocument();
    });
  });
});

describe('PrinterQueueWidget: what a printer standing with a plate starts (fork)', () => {
  // The farm's case: 004 (printer 5, P1S) and BigBoy (6, H2S) stand with a
  // finished plate. An "Any P1S" job with an H2S alternative comes first in
  // the queue. Cleared together, 004 takes it (its P1S file goes first) and
  // the timeline keeps it first on 004's lane; BigBoy takes its own job, but
  // cleared before 004, it would take the "Any" job instead.
  const anyJob = {
    id: 396,
    printer_id: null,
    target_model: 'P1S',
    position: 21,
    status: 'pending',
    archive_name: null,
    library_file_name: null,
    variants: [
      { library_file_id: 128, filename: 'Box bottom.gcode.3mf', target_model: 'P1S', position: 0 },
      { library_file_id: 928, filename: 'H2S.Box bottom.gcode.3mf', target_model: 'H2S', position: 1 },
    ],
    print_time_seconds: null,
    scheduled_time: null,
  };
  const pinned = { ...mockQueueItems[0], id: 399, printer_id: 5, position: 23, archive_name: 'Pinned lid' };
  const bigBoys = { ...mockQueueItems[0], id: 401, printer_id: 6, position: 25, archive_name: 'Big tray' };
  const start = '2026-11-30T16:54:00Z';
  const forecast = {
    generated_at: '2026-11-30T10:13:00Z',
    placements: [
      { item_id: 396, printer_id: 5, start, end: '2026-11-30T20:00:00Z', projected: true },
      { item_id: 399, printer_id: 5, start: '2026-11-30T20:00:00Z', end: '2026-11-30T23:00:00Z', projected: false },
      { item_id: 401, printer_id: 6, start: '2026-11-30T12:29:00Z', end: '2026-11-30T17:00:00Z', projected: false },
    ],
    off_timeline: [],
    printers: [],
    refusals: {},
    on_clear: [
      { printer_id: 5, item_id: 396, variant: null, first_item_id: null, first_variant: null },
      {
        printer_id: 6,
        item_id: 401,
        variant: null,
        first_item_id: 396,
        first_variant: { library_file_id: 928, target_model: 'H2S', name: 'H2S.Box bottom.gcode.3mf', plate_id: null, has_thumbnail: false, print_time_seconds: 12000 },
      },
    ],
  };

  function serve(items: unknown[]) {
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json(items)),
      http.get('/api/v1/queue/forecast', () => HttpResponse.json(forecast)),
      http.get('/api/v1/printers/', () =>
        HttpResponse.json([
          { id: 5, name: '004', model: 'P1S' },
          { id: 6, name: '006 BigBoy', model: 'H2S' },
        ]),
      ),
    );
  }
  const clock = (iso: string) => new Date(iso).toLocaleTimeString('en', { hour: '2-digit', minute: '2-digit' });

  it('shows the "Any" job the timeline keeps first on its lane, with its models', async () => {
    serve([anyJob, pinned]);
    render(<PrinterQueueWidget printerId={5} />);

    expect(await screen.findByText('Box bottom.gcode.3mf')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('printer-queue-widget-where')).toHaveTextContent(
        `Any P1S / H2S · timeline: here at ${clock(start)}`,
      ),
    );
    expect(screen.queryByTestId('printer-queue-widget-first')).not.toBeInTheDocument();
    expect(screen.getByRole('link')).toHaveAttribute('href', '/queue?item=396');
  });

  it("shows its own job, and what it takes from the other printer if cleared first", async () => {
    serve([anyJob, bigBoys]);
    render(<PrinterQueueWidget printerId={6} />);

    expect(await screen.findByText('Big tray')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('printer-queue-widget-first')).toHaveTextContent(
        'Cleared before 004, it takes H2S.Box bottom.',
      ),
    );
    expect(screen.queryByTestId('printer-queue-widget-where')).not.toBeInTheDocument();
    expect(screen.getByRole('link')).toHaveAttribute('href', '/queue?item=401');
  });
});

describe('PrinterQueueWidget: a next job waiting for Start (fork)', () => {
  const held = { ...mockQueueItems[0], manual_start: true, filament_short: true, waiting_reason: null, created_by_id: null };
  let starts: string[];

  beforeEach(() => {
    starts = [];
    server.use(
      http.get('/api/v1/queue/', () => HttpResponse.json([held, mockQueueItems[1]])),
      http.post('/api/v1/queue/:id/start', ({ request, params }) => {
        const url = new URL(request.url);
        starts.push(`${params.id}${url.search}`);
        if (!url.searchParams.get('skip_filament_check')) {
          return HttpResponse.json(
            {
              detail: {
                code: 'insufficient_filament',
                message: 'short',
                deficit: [{ slot_id: 2, required_grams: 120, remaining_grams: 40 }],
              },
            },
            { status: 409 },
          );
        }
        return HttpResponse.json({ ...held, manual_start: false });
      }),
    );
  });

  it('says why it will not start and starts it after asking about the short spool', async () => {
    const user = userEvent.setup();
    render(<PrinterQueueWidget printerId={1} />);
    expect(await screen.findByText('Next in queue waits for Start')).toBeInTheDocument();
    expect(screen.getByText('Insufficient filament for the assigned spool')).toBeInTheDocument();
    expect(screen.getByTestId('printer-queue-widget')).toHaveAttribute('data-hold', 'problem');
    await user.click(screen.getByRole('button', { name: 'Start' }));
    expect(await screen.findByText(/Slot 2: needs 120 g, 40 g remaining/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Print Anyway' }));
    await waitFor(() => expect(starts).toEqual(['1', '1?skip_filament_check=true']));
  });
});

describe('PrinterQueueWidget: the spool the next job still needs (fork)', () => {
  it('says which filament to load while the printer prints, without a Start button', async () => {
    const next = { ...mockQueueItems[0], manual_start: false, waiting_reason: 'Busy: X1 Carbon | Needs PETG #408002' };
    server.use(http.get('/api/v1/queue/', () => HttpResponse.json([next, mockQueueItems[1]])));
    render(<PrinterQueueWidget printerId={1} />);
    const line = await screen.findByTestId('printer-queue-widget-to-load');
    expect(line).toHaveTextContent('Needs PETG');
    expect(line).toHaveTextContent('#408002');
    expect(screen.getByText('Next in queue')).toBeInTheDocument();
    expect(screen.getByTestId('printer-queue-widget')).toHaveAttribute('data-filament', 'missing');
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
  });

  it('says the spool loaded for the next job is too light, while the plate waits', async () => {
    const next = {
      ...mockQueueItems[0],
      manual_start: false,
      waiting_reason: 'Waiting for plate confirmation: X1 Carbon | Short of filament: PETG #408002 (112 g needed, 83 g left)',
    };
    server.use(http.get('/api/v1/queue/', () => HttpResponse.json([next, mockQueueItems[1]])));
    render(<PrinterQueueWidget printerId={1} />);
    const line = await screen.findByTestId('printer-queue-widget-to-load');
    expect(line).toHaveTextContent('Short of filament: PETG');
    expect(line).toHaveTextContent('112 g needed, 83 g left');
    expect(screen.getByTestId('printer-queue-widget')).toHaveAttribute('data-filament', 'missing');
    expect(screen.queryByRole('button', { name: 'Start' })).not.toBeInTheDocument();
  });

  it('says a held job whose spool is loaded waits for Start, not that something is missing', async () => {
    const held = {
      ...mockQueueItems[0],
      manual_start: true,
      filament_short: false,
      waiting_reason: 'Filament loaded — press Start',
      created_by_id: null,
    };
    server.use(http.get('/api/v1/queue/', () => HttpResponse.json([held])));
    render(<PrinterQueueWidget printerId={1} />);
    expect(await screen.findByText('Filament loaded — press Start')).toBeInTheDocument();
    expect(screen.getByTestId('printer-queue-widget')).toHaveAttribute('data-hold', 'staged');
    expect(screen.getByRole('button', { name: 'Start' })).toBeInTheDocument();
  });
});
