/**
 * The timeline draws every pending job where GET /queue/forecast expects the
 * scheduler to run it, "Any <model>" jobs included (fork). Dragging a job that
 * has not started changes the queue order: dropped in a gap, it goes before
 * the job on the right. It never pins. A click opens the job's details, where
 * it is pinned to a printer or handed back to any printer of its model.
 *
 * Dispatch order (Shortest-Job-First, #3043) and the placement itself are the
 * server's: see backend/tests/unit/test_queue_forecast.py.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { QueueTimelineView } from '../../components/QueueTimelineView';
import { QueueJobDetails } from '../../components/QueueJobDetails';
import i18n from '../../i18n';
import { ToastProvider } from '../../contexts/ToastContext';
import { api } from '../../api/client';
import type { PrintQueueItem, Printer, QueueForecast, QueueStaffedHoursView } from '../../api/client';

vi.mock('../../api/client', () => ({
  api: {
    getQueueForecast: vi.fn(),
    // The details' tag chips; no job asks for tags here.
    getQueueItemTags: vi.fn().mockResolvedValue([]),
    getPrinterTags: vi.fn().mockResolvedValue([]),
    getLibraryTags: vi.fn().mockResolvedValue([]),
    // The orders the product planner's jobs print for (fork); none unless a test says so.
    getProductOrderTags: vi.fn().mockResolvedValue({ items: {}, printers: {} }),
    getStaffedHours: vi.fn(),
    updateStaffedHours: vi.fn(),
    // Fork (products): where a plate of the plan's may move.
    // Not a product plate unless a test says so.
    getPlateMoveOptions: vi.fn().mockRejectedValue(new Error('The planner did not make this job for an order')),
    movePlate: vi.fn(),
    // Fork (products): how a plate of the plan's may split; a single piece unless a test says so.
    getPlateSplitOptions: vi.fn().mockResolvedValue({
      queue_item_id: 1,
      job_id: 31,
      splittable: false,
      reason: 'one_piece',
      printer_id: 1,
      printer_name: 'P1S-01',
      model: 'P1S',
      filename: null,
      plate_index: null,
      products: [],
      pieces: [],
      duration_s: 3600,
      splits: [],
      printers: [],
      sets: [],
    }),
    splitPlate: vi.fn(),
    // Fork (products): the order a plate prints for; no product plate unless a test says so.
    getPlateOrderOptions: vi.fn().mockRejectedValue(new Error('The planner did not make this job for an order')),
    setPlateOrder: vi.fn(),
    getLibraryFileThumbnailUrl: (id: number) => `/thumb/${id}`,
    getLibraryFilePlateThumbnail: (id: number, plate: number) => `/thumb/${id}/plate/${plate}`,
  },
}));

const HOUR_MS = 3600 * 1000;

const printers = [
  { id: 1, name: 'P1S-01', model: 'P1S', is_active: true },
  { id: 2, name: 'P1S-02', model: 'P1S', is_active: true },
  { id: 3, name: 'H2D-01', model: 'H2D', is_active: true },
  { id: 4, name: 'P1S-03', model: 'P1S', is_active: true },
] as unknown as Printer[];

const job = (id: number, name: string, over: Partial<PrintQueueItem> = {}) =>
  ({
    id,
    printer_id: null,
    target_model: 'P1S',
    status: 'pending',
    position: id,
    archive_name: name,
    print_time_seconds: 3600,
    scheduled_time: null,
    manual_start: false,
    waiting_reason: null,
    created_by_id: 1,
    ...over,
  }) as unknown as PrintQueueItem;

// Printed from the library: its details ask whether it is a product plate that moves or splits (fork).
const pinned = job(1, 'Pinned box', { printer_id: 1, target_model: null, library_file_id: 7 });
const anyJob = job(2, 'Any tray');
const staged = job(3, 'Staged lid', { manual_start: true });
const laterJob = job(4, 'Later cup');
const queueItems = [pinned, anyJob, staged, laterJob];

function iso(offsetHours: number): string {
  return new Date(Date.now() + offsetHours * HOUR_MS).toISOString();
}

function forecast(over: Partial<QueueForecast> = {}): QueueForecast {
  return {
    generated_at: iso(0),
    placements: [
      { item_id: 1, printer_id: 1, start: iso(0), end: iso(1), projected: false },
      { item_id: 2, printer_id: 2, start: iso(0), end: iso(1), projected: true },
      { item_id: 4, printer_id: 2, start: iso(3), end: iso(4), projected: true },
    ],
    off_timeline: [{ item_id: 3, reason: 'manual_start', detail: null }],
    printers: [
      { printer_id: 1, free_at: iso(0), available: true, connected: true, external_print: false, awaiting_plate_clear: false },
      { printer_id: 2, free_at: iso(0), available: true, connected: true, external_print: false, awaiting_plate_clear: false },
      { printer_id: 3, free_at: iso(2), available: true, connected: true, external_print: true, awaiting_plate_clear: false },
      { printer_id: 4, free_at: iso(0), available: true, connected: true, external_print: false, awaiting_plate_clear: false },
    ],
    refusals: {
      '1': { '3': { code: 'model', detail: 'P1S' } },
      '2': { '3': { code: 'model', detail: 'P1S' } },
      '3': { '3': { code: 'model', detail: 'P1S' } },
      '4': { '3': { code: 'model', detail: 'P1S' } },
    },
    ...over,
  };
}

const t = (key: string, options?: Record<string, unknown>) =>
  options ? `${key} ${JSON.stringify(options)}` : key;

function renderTimeline(props: Partial<Parameters<typeof QueueTimelineView>[0]> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <QueueTimelineView
        queueItems={queueItems}
        printers={printers}
        printerStatuses={{}}
        sjfEnabled={false}
        t={t}
        {...props}
      />
    </QueryClientProvider>,
  );
}

/** Like renderTimeline, with the query client and a rerender that keeps it (fork). */
function renderTimelineWithClient(props: Partial<Parameters<typeof QueueTimelineView>[0]> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (over: Partial<Parameters<typeof QueueTimelineView>[0]>) => (
    <QueryClientProvider client={client}>
      <QueueTimelineView queueItems={queueItems} printers={printers} printerStatuses={{}} sjfEnabled={false} t={t} {...over} />
    </QueryClientProvider>
  );
  const view = render(ui(props));
  return { client, rerenderWith: (over: Partial<Parameters<typeof QueueTimelineView>[0]>) => view.rerender(ui(over)) };
}

/** Like renderTimeline, inside the toasts a plate's move sheet speaks through (fork). */
function renderWithToasts(props: Partial<Parameters<typeof QueueTimelineView>[0]>) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <QueueTimelineView queueItems={queueItems} printers={printers} printerStatuses={{}} sjfEnabled={false} t={t} {...props} />
      </ToastProvider>
    </QueryClientProvider>,
  );
}

function lane(printerId: number): HTMLElement {
  return document.querySelector(`[data-lane="${printerId}"]`) as HTMLElement;
}

// Fork: the legend and the hints are folded behind "?" on a window this short.
function openHelp() {
  fireEvent.click(screen.getByTestId('timeline-help-toggle'));
}

function bar(name: string): HTMLElement {
  return screen.getByTitle((title) => title.startsWith(name));
}

describe('QueueTimelineView: what a plate cleared now starts (fork)', () => {
  // P1S-03 stands with a finished plate. Cleared now, before the others, it
  // would take "Later cup", which the lanes have on P1S-02: its lane shows
  // that from now, and the job's details say it, with a way to keep the job
  // where the timeline has it.
  const screenWidth = window.innerWidth;
  const waitingPlate = (over: Partial<QueueForecast> = {}) => {
    const base = forecast();
    return forecast({
      printers: base.printers.map((p) =>
        p.printer_id === 4 ? { ...p, free_at: iso(5), awaiting_plate_clear: true } : p,
      ),
      plate_waits: [{ printer_id: 4, start: iso(-5), end: iso(5), reason: 'waiting' }],
      on_clear: [{ printer_id: 4, item_id: null, variant: null, first_item_id: 4, first_variant: null }],
      ...over,
    });
  };
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1600 });
  });
  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: screenWidth });
  });

  it('draws the job on the lane from now and keeps it on the timeline printer from its details', async () => {
    vi.mocked(api.getQueueForecast).mockResolvedValue(waitingPlate());
    const onHoldItem = vi.fn();
    renderTimeline({ onHoldItem, onPinItem: vi.fn() });

    const ghost = await within(lane(4)).findByTestId('on-clear-4');
    expect(ghost).toHaveTextContent('Later cup');
    expect(ghost).toHaveAttribute('title', 'queue.timeline.onClear.bar {"name":"Later cup"}');
    // Still where the forecast has it, too.
    expect(within(lane(2)).getByTitle((title) => title.startsWith('Later cup'))).toBeInTheDocument();
    openHelp();
    expect(screen.getByTestId('legend-on-clear')).toBeInTheDocument();

    fireEvent.click(ghost);
    const note = await screen.findByTestId('queue-job-on-clear');
    expect(note).toHaveTextContent('queue.timeline.details.onClear {"printer":"P1S-03"}');
    expect(note).toHaveTextContent('queue.timeline.details.onClearElsewhere {"printer":"P1S-02"}');
    fireEvent.click(within(note).getByRole('button', { name: /queue\.timeline\.details\.keepOn/ }));
    expect(onHoldItem).toHaveBeenCalledWith(expect.objectContaining({ id: 4 }), 2);
  });

  it('draws nothing extra when the lane shows that job next anyway', async () => {
    vi.mocked(api.getQueueForecast).mockResolvedValue(
      waitingPlate({ on_clear: [{ printer_id: 2, item_id: 2, variant: null }] }),
    );
    renderTimeline();

    await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
    expect(screen.queryByTestId('on-clear-2')).toBeNull();
    expect(screen.queryByTestId('on-clear-4')).toBeNull();
  });

  it('holds a job with alternatives, which cannot be pinned, for a printer', async () => {
    const cross = job(4, 'Later cup', {
      variants: [
        { library_file_id: 128, filename: 'Later cup.gcode.3mf', target_model: 'P1S', position: 0 },
        { library_file_id: 928, filename: 'H2D.Later cup.gcode.3mf', target_model: 'H2D', position: 1 },
      ],
    } as Partial<PrintQueueItem>);
    vi.mocked(api.getQueueForecast).mockResolvedValue(
      waitingPlate({ reserve_refusals: { '4': { '3': { code: 'tags', detail: null } } } }),
    );
    const onHoldItem = vi.fn();
    renderTimeline({ queueItems: [pinned, anyJob, staged, cross], onHoldItem, onPinItem: vi.fn() });

    fireEvent.click(await within(lane(4)).findByTestId('on-clear-4'));
    const choice = await screen.findByTestId('queue-job-hold-choice');
    const select = within(choice).getByRole('combobox');
    // Defaults to where the timeline has it; a printer that may not hold it is not offered.
    expect(select).toHaveValue('2');
    expect(within(select).queryByRole('option', { name: 'H2D-01' })).toBeNull();
    fireEvent.change(select, { target: { value: '1' } });
    fireEvent.click(within(choice).getByRole('button', { name: /queue\.timeline\.details\.holdButton/ }));
    expect(onHoldItem).toHaveBeenCalledWith(expect.objectContaining({ id: 4 }), 1);
  });
});

describe('QueueTimelineView', () => {
  // A wide desktop: the zoom opens on 24 hours (fork: it follows the track's width).
  const screenWidth = window.innerWidth;
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getQueueForecast).mockResolvedValue(forecast());
    // No job prints for orders unless a test says so (a planner's plate moves instead of pinning: fork).
    vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: {}, printers: {} });
    // Not a product plate unless a test says so (fork).
    vi.mocked(api.getPlateMoveOptions).mockRejectedValue(new Error('The planner did not make this job for an order'));
    // A plate of the plan prints one piece unless a test says so: nothing to split (fork).
    vi.mocked(api.getPlateSplitOptions).mockResolvedValue({
      queue_item_id: 1,
      job_id: 31,
      splittable: false,
      reason: 'one_piece',
      printer_id: 1,
      printer_name: 'P1S-01',
      model: 'P1S',
      filename: null,
      plate_index: null,
      products: [],
      pieces: [],
      duration_s: 3600,
      splits: [],
      printers: [],
      sets: [],
    });
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1600 });
  });
  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: screenWidth });
  });

  it('draws an "Any" job on the printer the forecast gives it, dashed, and a pinned job solid', async () => {
    renderTimeline();

    const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
    expect(anyBar).toHaveAttribute('data-kind', 'projected');
    expect(anyBar.className).toContain('border-dashed');
    expect(anyBar).toHaveTextContent('queue.filter.any P1S');

    const pinnedBar = within(lane(1)).getByTitle((title) => title.startsWith('Pinned box'));
    expect(pinnedBar).toHaveAttribute('data-kind', 'pinned');
    expect(pinnedBar.className).not.toContain('border-dashed');
  });

  it('names the orders a job prints for, without empty brackets for a hand order (fork)', async () => {
    const tag = (label: string, title: string) => ({
      product_order_id: 9,
      label,
      title,
      base_order_id: null,
      source_kind: null,
      ship_by: null,
      due: null,
    });
    vi.mocked(api.getProductOrderTags).mockResolvedValue({
      items: { '1': { orders: [tag('#1', ''), tag('nick_b', 'Shop B')], for_stock: false } },
      printers: {},
    } as unknown as Awaited<ReturnType<typeof api.getProductOrderTags>>);
    renderTimeline();

    await waitFor(() =>
      expect(bar('Pinned box').getAttribute('title')).toContain(
        'products.orderLabel.forTooltip {"list":"#1, nick_b (Shop B)"}',
      ),
    );
  });

  it('marks a job held by a short spool and starts it from its details (fork)', async () => {
    const held = job(5, 'Short spool box', { printer_id: 1, target_model: null, manual_start: true, filament_short: true });
    const base = forecast();
    vi.mocked(api.getQueueForecast).mockResolvedValue(
      forecast({
        placements: [...base.placements, { item_id: 5, printer_id: 1, start: iso(2), end: iso(3), projected: false }],
      }),
    );
    const onStartItem = vi.fn();
    renderTimeline({ queueItems: [...queueItems, held], onStartItem });
    const tile = await within(lane(1)).findByTitle((title) => title.startsWith('Short spool box'));
    expect(tile).toHaveAttribute('data-hold', 'problem');
    expect(tile.getAttribute('title')).toContain('queue.filamentShort.rowBadge');
    expect(tile.className).toContain('border-red-400');
    fireEvent.click(tile);
    const details = await screen.findByTestId('queue-job-details');
    expect(within(details).getByTestId('queue-job-hold')).toHaveTextContent('queue.filamentShort.rowBadge');
    fireEvent.click(within(details).getByRole('button', { name: /queue\.hold\.start/ }));
    expect(onStartItem).toHaveBeenCalledWith(expect.objectContaining({ id: 5 }));
  });

  describe('bar size (fork)', () => {
    const tallness = window.innerHeight;
    afterEach(() => {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: tallness });
    });

    it('fills the room below the lanes and shows when a job runs on a tall bar', async () => {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
      renderTimeline();
      const pinned = await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      expect(parseInt(pinned.style.height, 10)).toBeGreaterThan(40);
      expect(parseInt(lane(1).style.height, 10)).toBe(parseInt(pinned.style.height, 10) + 16);
      expect(pinned.querySelector('[data-bar-line="timing"]')?.textContent).toMatch(/\d.*–.*\d/);
    });

    it('keeps a picture to a share of the bar and shows the name without the file extension', async () => {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
      const withPicture = {
        ...pinned,
        archive_name: 'Lid x3.gcode.3mf',
        library_file_id: 9,
        library_file_thumbnail: 'yes',
      } as unknown as PrintQueueItem;
      renderTimeline({ queueItems: [withPicture, anyJob, staged, laterJob] });
      const lid = await within(lane(1)).findByTitle((title) => title.startsWith('Lid x3.gcode.3mf'));
      expect(lid).toHaveTextContent('Lid x3');
      expect(lid).not.toHaveTextContent('.gcode.3mf');
      // The picture is held to a share of the bar's width, so the text keeps its room.
      expect(lid.querySelector('img')?.getAttribute('style')).toMatch(/min\(\d+px, 24cqw\)/);
    });

    it('opens on 12 hours on an iPad across when no zoom was chosen', async () => {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1180 });
      renderTimeline();
      expect(await screen.findByText('12 h')).toBeInTheDocument();
    });

    it('picks the zoom from the measured track, at least 50 px an hour', async () => {
      const width = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(700);
      try {
        renderTimeline();
        // 700 px: 12 hours give 58 px an hour, 24 would give 29.
        expect(await screen.findByText('12 h')).toBeInTheDocument();
        expect(localStorage.setItem).not.toHaveBeenCalledWith('queueTimelineZoomHours', expect.anything());
      } finally {
        width.mockRestore();
      }
    });

    it('gives the hours and the print time a line each on a tall bar (fork)', async () => {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 900 });
      renderTimeline();
      const pinned = await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      expect(parseInt(pinned.style.height, 10)).toBeGreaterThanOrEqual(108);
      expect(pinned.querySelector('[data-bar-line="timing"]')?.textContent).not.toContain('·');
      expect(pinned.querySelector('[data-bar-line="length"]')?.textContent).toBe('1h 0m');
    });

    it('keeps the two-line bar when the screen has no room for more', async () => {
      Object.defineProperty(window, 'innerHeight', { configurable: true, value: 120 });
      renderTimeline();
      const pinned = await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      expect(pinned.style.height).toBe('40px');
      expect(pinned.querySelector('[data-bar-line="timing"]')).toBeNull();
    });
  });

  it('lists jobs the forecast leaves off the lanes with the reason', async () => {
    renderTimeline();

    const chip = await screen.findByTitle((title) => title.startsWith('Staged lid'));
    expect(chip).toHaveTextContent('queue.timeline.offTimeline.manualStart');
    expect(screen.getByText(/queue\.timeline\.offTimeline\.title/)).toHaveTextContent('"count":1');
  });

  it('shows a job with alternatives as the version its printer takes', async () => {
    const box = job(5, '', {
      archive_name: null,
      target_model: 'P1S',
      print_time_seconds: 3600,
      variants: [
        { library_file_id: 50, filename: 'box_p1s.3mf', target_model: 'P1S', position: 0 },
        { library_file_id: 51, filename: 'box_h2d.3mf', target_model: 'H2D', position: 1 },
      ],
    });
    vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
      placements: [{
        item_id: 5, printer_id: 3, start: iso(2), end: iso(4), projected: true,
        variant: {
          library_file_id: 51, target_model: 'H2D', name: 'Box (H2D)', plate_id: null,
          has_thumbnail: true, print_time_seconds: 7200,
        },
      }],
      off_timeline: [],
    }));
    renderTimeline({ queueItems: [box] });

    const tile = await within(lane(3)).findByTitle((title) => title.startsWith('Box (H2D)'));
    // Its printer's model, not the first alternative's; that file's time and thumbnail.
    expect(tile).toHaveTextContent('queue.filter.any H2D');
    expect(tile).toHaveTextContent('2h');
    expect(tile.querySelector('img')).toHaveAttribute('src', '/thumb/51');
    expect(tile.getAttribute('title')).toContain('queue.filter.any P1S / H2D');

    fireEvent.click(tile);
    const details = screen.getByTestId('queue-job-details');
    expect(within(details).getByRole('heading')).toHaveTextContent('Box (H2D)');
    expect(within(details).getByText('queue.timeline.details.expectedVersion {"printer":"H2D-01","model":"H2D"}'))
      .toBeInTheDocument();
  });

  it('names a job with alternatives off the lanes after its first file', async () => {
    const box = job(5, '', {
      archive_name: null,
      variants: [
        { library_file_id: 51, filename: 'box_h2d.3mf', target_model: 'H2D', position: 1 },
        { library_file_id: 50, filename: 'box_p1s.3mf', target_model: 'P1S', position: 0 },
      ],
    });
    vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
      placements: [],
      off_timeline: [{ item_id: 5, reason: 'manual_start', detail: null }],
    }));
    renderTimeline({ queueItems: [box] });

    expect(await screen.findByTitle((title) => title.startsWith('box_p1s.3mf'))).toBeInTheDocument();
  });

  describe('zoom', () => {
    const widthOf = (el: HTMLElement) => parseFloat(el.style.width.replace(/^max\([^,]+,\s*/, ''));

    it('zooms with the buttons, and the bars grow with it', async () => {
      renderTimeline();
      const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('24 h');
      const wide = widthOf(anyBar);

      fireEvent.click(screen.getByRole('button', { name: 'queue.timeline.window.zoomIn' }));

      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('12 h');
      expect(widthOf(bar('Any tray'))).toBeCloseTo(wide * 2, 1);
      expect(localStorage.setItem).toHaveBeenLastCalledWith('queueTimelineZoomHours', '12');

      fireEvent.click(screen.getByRole('button', { name: 'queue.timeline.window.zoomOut' }));
      fireEvent.click(screen.getByRole('button', { name: 'queue.timeline.window.zoomOut' }));
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('48 h');
    });

    it('zooms on a trackpad pinch (ctrl + wheel), and a plain wheel only scrolls', async () => {
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      const chart = lane(2).closest('.overflow-x-auto') as HTMLElement;

      fireEvent.wheel(chart, { deltaY: -100 });
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('24 h');

      fireEvent.wheel(chart, { deltaY: -100, ctrlKey: true });
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('12 h');
      fireEvent.wheel(chart, { deltaY: 100, ctrlKey: true });
      fireEvent.wheel(chart, { deltaY: 100, ctrlKey: true });
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('48 h');
    });

    it('remembers the zoom', async () => {
      // The test setup stubs localStorage.
      vi.mocked(localStorage.getItem).mockImplementation((key) => (key === 'queueTimelineZoomHours' ? '8' : null));
      try {
        renderTimeline();
        await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

        expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('8 h');
      } finally {
        vi.mocked(localStorage.getItem).mockReset();
      }
    });
  });

  describe('staffed hours', () => {
    const HOUR = 3600 * 1000;
    // Nobody there from half an hour from now until six hours from now.
    const staffed = (waits = true) => ({
      enabled: true,
      windows: [{ start: iso(-2), end: iso(0.5) }, { start: iso(6), end: iso(18) }],
      clear_minutes: 5,
      waits_for_plate: waits,
    });
    const leftOf = (el: HTMLElement) => parseFloat(el.style.left);
    const pctOf = (ms: number) => ((ms - Math.floor(Date.now() / HOUR) * HOUR) / (24 * HOUR)) * 100;

    it('shades the hours nobody is there and shows a plate waiting to be cleared', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        staffed: staffed(),
        plate_waits: [{ printer_id: 2, start: iso(1), end: iso(3) }],
      }));
      renderTimeline();

      const wait = await within(lane(2)).findByTestId('plate-wait-2');
      expect(wait.getAttribute('title')).toContain('queue.timeline.plateWait');
      expect(screen.getAllByTestId('unstaffed').length).toBeGreaterThan(0);
      openHelp();
      expect(screen.getByText('queue.timeline.legend.unstaffed')).toBeInTheDocument();
      // In the legend, and on the waiting stretch with until when.
      expect(screen.getByText('queue.timeline.legend.plateWait')).toBeInTheDocument();
      expect(wait).toHaveTextContent(/queue\.timeline\.legend\.plateWait · \d{2}:\d{2}/);
    });

    it('lays out a plan with the night in mind', async () => {
      const shifts = staffed();
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: shifts }));
      const rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
        const el = this as HTMLElement;
        const laneEl = el.closest('[data-lane]') as HTMLElement | null;
        const index = (laneEl ? Number(laneEl.dataset.lane) : 2) - 1;
        const isLane = el.hasAttribute('data-lane');
        const top = index * 56 + (isLane ? 0 : 8);
        const height = isLane ? 56 : 40;
        const width = isLane ? 800 : 100;
        const left = el.hasAttribute('data-bar-item') ? (parseFloat(el.style.left) / 100) * 800 : 0;
        return { x: left, y: top, top, left, right: left + width, bottom: top + height, width, height, toJSON: () => ({}) } as DOMRect;
      });
      try {
        renderTimeline({ onApplyPlan: vi.fn() });
        const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));

        // Later cup goes first on printer 2 and ends an hour from now, when
        // nobody is there: Any tray starts once the plate is cleared at six.
        const fromX = later.getBoundingClientRect().left + 10;
        fireEvent.mouseDown(later, { button: 0, clientX: fromX, clientY: 76 });
        act(() => {
          fireEvent.mouseMove(document, { clientX: fromX + 10, clientY: 76 });
        });
        act(() => {
          fireEvent.mouseMove(document, { clientX: 0, clientY: 76 });
        });
        act(() => {
          fireEvent.mouseUp(document);
        });

        const opens = Date.parse(shifts.windows[1].start);
        expect(leftOf(bar('Any tray'))).toBeCloseTo(pctOf(opens + 5 * 60_000), 1);
        expect(within(lane(2)).getAllByTestId('plate-wait-2').length).toBeGreaterThan(0);
      } finally {
        rectSpy.mockRestore();
        await new Promise((resolve) => setTimeout(resolve, 60));
      }
    });

    it('edits the staffed hours', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: staffed() }));
      const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
      vi.mocked(api.getStaffedHours).mockResolvedValue({ enabled: false, timezone: 'UTC', days: week, clear_minutes: 0 } as QueueStaffedHoursView);
      vi.mocked(api.updateStaffedHours).mockImplementation(async (hours) => hours);
      renderTimeline({ canEditStaffedHours: true });

      fireEvent.click(await screen.findByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
      const dialog = await screen.findByTestId('staffed-hours-dialog');
      fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));
      fireEvent.click(await within(dialog).findByRole('checkbox', { name: 'queue.timeline.staffed.enabled' }));
      fireEvent.click(within(within(dialog).getByTestId('staffed-day-6')).getByRole('checkbox'));
      fireEvent.change(within(dialog).getByRole('spinbutton'), { target: { value: '5' } });
      await act(async () => {
        fireEvent.click(within(dialog).getByRole('button', { name: 'common.save' }));
      });

      expect(api.updateStaffedHours).toHaveBeenCalledWith({
        enabled: true,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
        days: [...week.slice(0, 6), null],
        clear_minutes: 5,
        // Learning is on unless turned off.
        learn: true,
        marks: [],
      });
      expect(screen.queryByTestId('staffed-hours-dialog')).toBeNull();
    });

    it('asks before dropping changes, and keeps Save in view (fork)', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: staffed() }));
      const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
      vi.mocked(api.getStaffedHours).mockResolvedValue({ enabled: false, timezone: 'UTC', days: week, clear_minutes: 0, learn: true });
      renderTimeline({ canEditStaffedHours: true });

      fireEvent.click(await screen.findByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
      let dialog = await screen.findByTestId('staffed-hours-dialog');
      fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));
      expect(within(dialog).getByTestId('staffed-hours-body').contains(within(dialog).getByTestId('staffed-hours-footer'))).toBe(false);

      // Nothing changed: Cancel closes at once.
      fireEvent.click(within(dialog).getByRole('button', { name: 'common.cancel' }));
      expect(screen.queryByTestId('staffed-hours-dialog')).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
      dialog = await screen.findByTestId('staffed-hours-dialog');
      fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));
      fireEvent.click(within(dialog).getByRole('checkbox', { name: 'queue.timeline.staffed.enabled' }));

      fireEvent.click(within(dialog).getByRole('button', { name: 'common.cancel' }));
      expect(within(dialog).getByTestId('staffed-discard-ask')).toHaveTextContent('queue.timeline.staffed.discardAsk');
      fireEvent.click(within(dialog).getByRole('button', { name: 'queue.timeline.staffed.keepEditing' }));
      expect(within(dialog).queryByTestId('staffed-discard-ask')).toBeNull();

      // A tap beside the sheet asks too.
      fireEvent.click(dialog.parentElement!);
      expect(screen.getByTestId('staffed-hours-dialog')).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole('button', { name: 'queue.timeline.staffed.discard' }));
      expect(screen.queryByTestId('staffed-hours-dialog')).toBeNull();
      expect(api.updateStaffedHours).not.toHaveBeenCalled();
    });

    it('says a heat map hour\'s usual wait on a tap (fork)', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: staffed() }));
      const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
      vi.mocked(api.getStaffedHours).mockResolvedValue({
        enabled: true, timezone: 'UTC', days: week, clear_minutes: 5, learn: true,
        learned: { samples: 40, needed: 20, typical_minutes: Array.from({ length: 168 }, (_, i) => i) },
      });
      renderTimeline();

      fireEvent.click(await screen.findByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
      const dialog = await screen.findByTestId('staffed-hours-dialog');
      fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));
      expect(within(dialog).getByTestId('staffed-heat-info')).toHaveTextContent('queue.timeline.staffed.heatmapTap');

      fireEvent.click(within(dialog).getAllByTestId('staffed-heat-cell')[25]);
      expect(within(dialog).getByTestId('staffed-heat-info')).toHaveTextContent('queue.timeline.staffed.heatmapCell');
      expect(within(dialog).getByTestId('staffed-heat-info')).toHaveTextContent('"hour":"01:00"');
    });

    it('is read-only without the right, and says when it changes nothing', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: staffed(false) }));
      const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
      vi.mocked(api.getStaffedHours).mockResolvedValue({ enabled: true, timezone: 'Europe/Warsaw', days: week, clear_minutes: 5, learn: true });
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
      const dialog = await screen.findByTestId('staffed-hours-dialog');

      expect(await within(dialog).findByTestId('staffed-no-plate-clear')).toBeInTheDocument();
      // Nothing to paint with on the calendar, nothing to change in the week.
      expect(within(dialog).getByTestId('staffed-calendar')).toBeInTheDocument();
      expect(within(dialog).queryByTestId('staffed-brush-away')).toBeNull();
      fireEvent.click(within(dialog).getByTestId('staffed-tab-week'));
      expect(within(dialog).getByRole('checkbox', { name: 'queue.timeline.staffed.enabled' })).toBeDisabled();
      expect(within(dialog).queryByRole('button', { name: 'common.save' })).toBeNull();
    });

    describe('marked for given dates', () => {
      const typicalStart = () => new Date(Math.floor(Date.now() / HOUR) * HOUR).toISOString();

      it('shows the marked stretches on the lanes, the axis and the legend', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
          staffed: {
            enabled: false,
            windows: [{ start: iso(-24), end: iso(-1) }, { start: iso(3), end: iso(24 * 14) }],
            marks: [
              { start: iso(-1), end: iso(3), kind: 'away' },
              { start: iso(8), end: iso(10), kind: 'here' },
            ],
            clear_minutes: 5,
            waits_for_plate: true,
          },
          plate_waits: [{ printer_id: 2, start: iso(1), end: iso(3.1), reason: 'absent' }],
        }));
        renderTimeline();

        const wait = await within(lane(2)).findByTestId('plate-wait-2');
        expect(wait).toHaveTextContent('queue.timeline.plateAbsent');
        expect(wait.getAttribute('title')).toContain('queue.timeline.plateWaitAbsent');
        expect(screen.getAllByTestId('marked-away')).toHaveLength(1);
        expect(screen.getAllByTestId('axis-mark').map((m) => m.dataset.kind)).toEqual(['away', 'here']);
        openHelp();
        expect(screen.getByTestId('legend-absent')).toBeInTheDocument();
        expect(screen.getByTestId('legend-here')).toBeInTheDocument();
        // The weekly hours are not used.
        expect(screen.queryByText('queue.timeline.legend.unstaffed')).toBeNull();

        // Nobody is there now, as marked: says until when, and opens the calendar.
        fireEvent.click(screen.getByTestId('timeline-marked-away'));
        expect(await screen.findByTestId('staffed-hours-dialog')).toBeInTheDocument();
      });

      it('lays out a plan going by a marked absence, not by the usual wait', async () => {
        // Plates usually wait ten hours; nobody is there, as marked, until six hours from now.
        const back = iso(6);
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
          staffed: {
            enabled: false,
            windows: [{ start: iso(-24), end: iso(0.5) }, { start: back, end: iso(24 * 14) }],
            marks: [{ start: iso(0.5), end: back, kind: 'away' }],
            clear_minutes: 5,
            waits_for_plate: true,
            learn: true,
            learned_samples: 40,
            typical: { start: typicalStart(), minutes: Array(168).fill(600) },
          },
        }));
        const rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
          const el = this as HTMLElement;
          const laneEl = el.closest('[data-lane]') as HTMLElement | null;
          const index = (laneEl ? Number(laneEl.dataset.lane) : 2) - 1;
          const isLane = el.hasAttribute('data-lane');
          const top = index * 56 + (isLane ? 0 : 8);
          const height = isLane ? 56 : 40;
          const width = isLane ? 800 : 100;
          const left = el.hasAttribute('data-bar-item') ? (parseFloat(el.style.left) / 100) * 800 : 0;
          return { x: left, y: top, top, left, right: left + width, bottom: top + height, width, height, toJSON: () => ({}) } as DOMRect;
        });
        try {
          renderTimeline({ onApplyPlan: vi.fn() });
          const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));

          // Later cup goes first on printer 2 and ends an hour from now, in
          // the marked absence: Any tray starts once someone is back at six.
          const fromX = later.getBoundingClientRect().left + 10;
          fireEvent.mouseDown(later, { button: 0, clientX: fromX, clientY: 76 });
          act(() => {
            fireEvent.mouseMove(document, { clientX: fromX + 10, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseMove(document, { clientX: 0, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseUp(document);
          });

          expect(leftOf(bar('Any tray'))).toBeCloseTo(pctOf(Date.parse(back) + 5 * 60_000), 1);
          const wait = within(lane(2)).getAllByTestId('plate-wait-2')[0];
          expect(wait).toHaveAttribute('data-reason', 'absent');
        } finally {
          rectSpy.mockRestore();
          await new Promise((resolve) => setTimeout(resolve, 60));
        }
      });
    });

    describe('waiting for a manual start', () => {
      // Nobody is expected to press Start for five hours.
      const rule = {
        enabled: false,
        windows: [],
        clear_minutes: 0,
        waits_for_plate: false,
        someone_there_at: iso(5),
        someone_there_reason: 'unstaffed' as const,
      };
      const onLane2 = (start: number) => forecast({
        staffed: rule,
        placements: [
          { item_id: 1, printer_id: 1, start: iso(0), end: iso(1), projected: false },
          { item_id: 2, printer_id: 2, start: iso(0), end: iso(1), projected: true },
          { item_id: 4, printer_id: 2, start: iso(3), end: iso(4), projected: true },
          { item_id: 3, printer_id: 2, start: iso(start), end: iso(start + 1), projected: true },
        ],
        off_timeline: [],
      });

      it('goes on its lane, marked as waiting for someone to press Start', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(onLane2(5));
        const items = [pinned, anyJob, { ...staged, waiting_reason: 'Load PETG' }, laterJob];
        renderTimeline({ queueItems: items });

        const staging = await within(lane(2)).findByTitle((title) => title.startsWith('Staged lid'));
        expect(staging).toHaveAttribute('data-manual', 'true');
        // Fork: what holds it (a filament to load) is a problem, said on the bar.
        expect(staging).toHaveAttribute('data-hold', 'problem');
        expect(staging).toHaveTextContent('Load PETG');
        expect(staging.getAttribute('title')).toContain('Load PETG — queue.hold.wontStart');
        openHelp();
        expect(screen.getByTestId('legend-manual')).toHaveTextContent('queue.timeline.legend.manual');
        expect(screen.queryByText(/queue\.timeline\.offTimeline\.title/)).not.toBeInTheDocument();
        // A job that starts by itself carries no such mark.
        expect(within(lane(2)).getByTitle((title) => title.startsWith('Any tray'))).not.toHaveAttribute('data-manual');
      });

      it('stays after the time someone is expected in a plan', async () => {
        // Drawn later than that by the forecast, so the plan's own replay shows.
        vi.mocked(api.getQueueForecast).mockResolvedValue(onLane2(7));
        const rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
          const el = this as HTMLElement;
          const laneEl = el.closest('[data-lane]') as HTMLElement | null;
          const index = (laneEl ? Number(laneEl.dataset.lane) : 2) - 1;
          const isLane = el.hasAttribute('data-lane');
          const top = index * 56 + (isLane ? 0 : 8);
          const height = isLane ? 56 : 40;
          const width = isLane ? 800 : 100;
          const left = el.hasAttribute('data-bar-item') ? (parseFloat(el.style.left) / 100) * 800 : 0;
          return { x: left, y: top, top, left, right: left + width, bottom: top + height, width, height, toJSON: () => ({}) } as DOMRect;
        });
        try {
          renderTimeline({ onApplyPlan: vi.fn() });
          const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));

          // Later cup goes first on printer 2: it and Any tray are done in two
          // hours, and the staged lid waits for someone at five.
          const fromX = later.getBoundingClientRect().left + 10;
          fireEvent.mouseDown(later, { button: 0, clientX: fromX, clientY: 76 });
          act(() => {
            fireEvent.mouseMove(document, { clientX: fromX + 10, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseMove(document, { clientX: 0, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseUp(document);
          });

          expect(leftOf(bar('Any tray'))).toBeCloseTo(pctOf(Date.now() + HOUR), 0);
          expect(leftOf(bar('Staged lid'))).toBeCloseTo(pctOf(Date.parse(rule.someone_there_at)), 1);
        } finally {
          rectSpy.mockRestore();
          await new Promise((resolve) => setTimeout(resolve, 60));
        }
      });
    });

    describe('learned from how long plates wait', () => {
      const learnedRule = (over: Record<string, unknown> = {}) => ({
        enabled: false,
        windows: [],
        clear_minutes: 5,
        waits_for_plate: true,
        learn: true,
        learned_samples: 40,
        typical: { start: new Date(Math.floor(Date.now() / HOUR) * HOUR).toISOString(), minutes: Array(168).fill(120) },
        away_until: null,
        present_until: null,
        ...over,
      });

      it('says why a plate waits, and when nobody seems to be there', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
          staffed: learnedRule({ away_until: iso(2) }),
          plate_waits: [
            { printer_id: 1, start: iso(-1.5), end: iso(2), reason: 'away' },
            { printer_id: 2, start: iso(1), end: iso(3), reason: 'typical' },
          ],
        }));
        renderTimeline();

        const typical = await within(lane(2)).findByTestId('plate-wait-2');
        expect(typical).toHaveAttribute('data-reason', 'typical');
        expect(typical.getAttribute('title')).toContain('queue.timeline.plateWaitTypical');
        const away = within(lane(1)).getByTestId('plate-wait-1');
        expect(away).toHaveAttribute('data-reason', 'away');
        expect(away.getAttribute('title')).toContain('queue.timeline.plateWaitAway ');
        expect(away).toHaveTextContent('queue.timeline.plateAway');
        expect(screen.getByTestId('timeline-away')).toHaveTextContent('queue.timeline.away');
      });

      it('lays out a plan with the usual wait, and with nobody there', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: learnedRule() }));
        const rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
          const el = this as HTMLElement;
          const laneEl = el.closest('[data-lane]') as HTMLElement | null;
          const index = (laneEl ? Number(laneEl.dataset.lane) : 2) - 1;
          const isLane = el.hasAttribute('data-lane');
          const top = index * 56 + (isLane ? 0 : 8);
          const height = isLane ? 56 : 40;
          const width = isLane ? 800 : 100;
          const left = el.hasAttribute('data-bar-item') ? (parseFloat(el.style.left) / 100) * 800 : 0;
          return { x: left, y: top, top, left, right: left + width, bottom: top + height, width, height, toJSON: () => ({}) } as DOMRect;
        });
        try {
          renderTimeline({ onApplyPlan: vi.fn() });
          const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));

          // Later cup goes first on printer 2 and ends an hour from now;
          // plates usually wait two hours then, so Any tray starts at three.
          const fromX = later.getBoundingClientRect().left + 10;
          fireEvent.mouseDown(later, { button: 0, clientX: fromX, clientY: 76 });
          act(() => {
            fireEvent.mouseMove(document, { clientX: fromX + 10, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseMove(document, { clientX: 0, clientY: 76 });
          });
          act(() => {
            fireEvent.mouseUp(document);
          });

          expect(leftOf(bar('Any tray'))).toBeCloseTo(pctOf(Date.now() + 3 * HOUR), 0);
          const wait = within(lane(2)).getAllByTestId('plate-wait-2')[0];
          expect(wait).toHaveAttribute('data-reason', 'typical');
        } finally {
          rectSpy.mockRestore();
          await new Promise((resolve) => setTimeout(resolve, 60));
        }
      });

      it('shows what it learned and turns learning off', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: learnedRule({ away_until: iso(2) }) }));
        const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
        vi.mocked(api.getStaffedHours).mockResolvedValue({
          enabled: false,
          timezone: 'Europe/Warsaw',
          days: week,
          clear_minutes: 5,
          learn: true,
          learned: { samples: 40, needed: 10, typical_minutes: Array.from({ length: 168 }, (_, i) => (i % 24 < 7 ? 480 : 20)) },
        });
        vi.mocked(api.updateStaffedHours).mockImplementation(async (hours) => hours);
        renderTimeline({ canEditStaffedHours: true });

        fireEvent.click(await screen.findByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
        const dialog = await screen.findByTestId('staffed-hours-dialog');
        fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));
        const heatmap = await within(dialog).findByTestId('staffed-heatmap');
        expect(heatmap.querySelectorAll('[title]').length).toBe(168);
        expect(within(dialog).getByTestId('staffed-now')).toHaveTextContent('queue.timeline.staffed.nowAway');

        fireEvent.click(within(dialog).getByRole('checkbox', { name: /queue\.timeline\.staffed\.learn/ }));
        expect(within(dialog).queryByTestId('staffed-heatmap')).toBeNull();
        await act(async () => {
          fireEvent.click(within(dialog).getByRole('button', { name: 'common.save' }));
        });

        expect(api.updateStaffedHours).toHaveBeenCalledWith(expect.objectContaining({ learn: false }));
      });

      it('says when there is too little to learn from yet', async () => {
        vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ staffed: learnedRule({ typical: null }) }));
        const week = Array.from({ length: 7 }, () => ({ start: '07:00', end: '22:00' }));
        vi.mocked(api.getStaffedHours).mockResolvedValue({
          enabled: false,
          timezone: 'Europe/Warsaw',
          days: week,
          clear_minutes: 5,
          learn: true,
          learned: { samples: 3, needed: 10, typical_minutes: null },
        });
        renderTimeline();

        fireEvent.click(await screen.findByRole('button', { name: /queue\.timeline\.staffed\.button/ }));
        const dialog = await screen.findByTestId('staffed-hours-dialog');
        fireEvent.click(await within(dialog).findByTestId('staffed-tab-week'));

        expect(await within(dialog).findByTestId('staffed-too-few')).toHaveTextContent('"count":3');
      });
    });
  });

  it('shows a print the printer runs outside the queue', async () => {
    renderTimeline();

    expect(await within(lane(3)).findByText('queue.timeline.externalPrint')).toBeInTheDocument();
  });

  describe('dragging', () => {
    // jsdom lays nothing out, so dnd-kit would see every element at 0,0.
    // Each lane is an 800px row 56px tall; a bar is 100px wide at its own
    // left (a share of the 800px), on its lane's row. The drag overlay starts
    // where the dragged bar was, as a browser lays it out.
    let rectSpy: ReturnType<typeof vi.spyOn>;
    let dragFromLane = 1;
    beforeEach(() => {
      rectSpy = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
        const el = this as HTMLElement;
        const laneEl = el.closest('[data-lane]') as HTMLElement | null;
        const index = (laneEl ? Number(laneEl.dataset.lane) : dragFromLane) - 1;
        const isLane = el.hasAttribute('data-lane');
        const top = index * 56 + (isLane ? 0 : 8);
        const height = isLane ? 56 : 40;
        const width = isLane ? 800 : 100;
        const left = el.hasAttribute('data-bar-item') ? (parseFloat(el.style.left) / 100) * 800 : 0;
        return { x: left, y: top, top, left, right: left + width, bottom: top + height, width, height, toJSON: () => ({}) } as DOMRect;
      });
    });
    afterEach(async () => {
      rectSpy.mockRestore();
      // Let dnd-kit's guard against a click right after a drop run out before the next test.
      await new Promise((resolve) => setTimeout(resolve, 60));
    });

    function drag(el: HTMLElement, toLane: number, fromLane: number, toX = 20) {
      dragFromLane = fromLane;
      const fromX = el.getBoundingClientRect().left + 10;
      fireEvent.mouseDown(el, { button: 0, clientX: fromX, clientY: (fromLane - 1) * 56 + 20 });
      act(() => {
        fireEvent.mouseMove(document, { clientX: fromX + 10, clientY: (fromLane - 1) * 56 + 20 });
      });
      act(() => {
        fireEvent.mouseMove(document, { clientX: toX, clientY: (toLane - 1) * 56 + 20 });
      });
    }

    function drop() {
      act(() => {
        fireEvent.mouseUp(document);
      });
    }

    // dnd-kit swallows clicks for a moment after a drop (so the drop is no click).
    async function afterDrop() {
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 60));
      });
    }

    const applied = { reserved: [], moved_elsewhere: [] };
    const leftOf = (el: HTMLElement) => parseFloat(el.style.left);

    it('lays a job into the gap in a plan, and saves nothing until it is applied', async () => {
      const onApplyPlan = vi.fn().mockResolvedValue(applied);
      const onPinItem = vi.fn();
      renderTimeline({ onApplyPlan, onPinItem });
      const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));

      drag(later, 2, 2, 0);
      expect(screen.getByTestId('drop-marker-2')).toBeInTheDocument();
      drop();

      expect(onApplyPlan).not.toHaveBeenCalled();
      expect(onPinItem).not.toHaveBeenCalled();
      expect(screen.getByTestId('timeline-plan-bar')).toHaveTextContent('queue.timeline.plan.unsaved {"count":1}');
      // First on its lane now, held for that printer once applied; the job it passed moves along.
      const moved = bar('Later cup');
      expect(moved).toHaveAttribute('data-moved', 'true');
      expect(moved).toHaveAttribute('data-kind', 'reserved');
      expect(leftOf(moved)).toBeLessThan(leftOf(bar('Any tray')));
      expect(bar('Pinned box')).toHaveAttribute('data-kind', 'pinned');

      await afterDrop();
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.apply/ }));
      });

      // Only the lane the user changed (fork): the server keeps the others' places.
      expect(onApplyPlan).toHaveBeenCalledWith({
        lanes: [{ printer_id: 2, item_ids: [4, 2] }],
        reserve: [4],
      });
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
    });

    it('moves an "Any" job onto another printer, and nothing else moves', async () => {
      const onApplyPlan = vi.fn().mockResolvedValue(applied);
      renderTimeline({ onApplyPlan });
      const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      const laterBefore = leftOf(bar('Later cup'));

      drag(anyBar, 4, 2);
      drop();

      expect(within(lane(4)).getByTitle((title) => title.startsWith('Any tray'))).toBeInTheDocument();
      expect(within(lane(2)).queryByTitle((title) => title.startsWith('Any tray'))).toBeNull();
      // Lane 2's next job moves up into the freed time; lane 1 stays as it was.
      expect(leftOf(bar('Later cup'))).toBeLessThan(laterBefore);
      await afterDrop();
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.apply/ }));
      });
      expect(onApplyPlan).toHaveBeenCalledWith(expect.objectContaining({
        lanes: expect.arrayContaining([{ printer_id: 4, item_ids: [2] }, { printer_id: 2, item_ids: [4] }]),
        reserve: [2],
      }));
    });

    it('undoes a move and drops the plan', async () => {
      renderTimeline({ onApplyPlan: vi.fn().mockResolvedValue(applied) });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      drag(bar('Any tray'), 4, 2);
      drop();
      drag(bar('Later cup'), 4, 2, 600);
      drop();
      expect(screen.getByTestId('timeline-plan-bar')).toHaveTextContent('{"count":2}');

      await afterDrop();
      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.undo/ }));
      expect(screen.getByTestId('timeline-plan-bar')).toHaveTextContent('{"count":1}');
      expect(within(lane(2)).getByTitle((title) => title.startsWith('Later cup'))).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.discard/ }));
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
      expect(within(lane(2)).getByTitle((title) => title.startsWith('Any tray'))).toBeInTheDocument();
    });

    it('keeps the plan when it could not be applied', async () => {
      const onApplyPlan = vi.fn().mockRejectedValue(new Error('nope'));
      renderTimeline({ onApplyPlan });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      drag(bar('Any tray'), 4, 2);
      drop();

      await afterDrop();
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.apply/ }));
      });

      expect(screen.getByTestId('timeline-plan-bar')).toBeInTheDocument();
    });

    it('marks printers an "Any" job may not wait for and refuses the drop there', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        reserve_refusals: { '2': { '3': { code: 'model', detail: 'P1S' }, '4': { code: 'offline', detail: null } } },
      }));
      const onApplyPlan = vi.fn().mockResolvedValue(applied);
      renderTimeline({ onApplyPlan });
      const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      drag(anyBar, 3, 2);
      expect(screen.getByTestId('lane-refusal-3')).toHaveTextContent('queue.timeline.refusal.model {"model":"P1S"}');
      expect(screen.getByTestId('lane-refusal-4')).toHaveTextContent('queue.timeline.refusal.offline');
      expect(screen.queryByTestId('lane-refusal-1')).toBeNull();
      drop();

      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
      expect(screen.queryByTestId('lane-refusal-3')).toBeNull();
    });

    it('keeps a pinned job on its own lane', async () => {
      renderTimeline({ onApplyPlan: vi.fn() });
      const pinnedBar = await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));

      drag(pinnedBar, 2, 1);
      expect(screen.getByTestId('lane-refusal-2')).toHaveTextContent('queue.timeline.drop.pinnedElsewhere {"printer":"P1S-01"}');
      drop();

      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
    });

    // Fork (products): a plate of the plan's moves where the plan may not put it.
    const moveOptions = (over: Record<string, unknown> = {}) => ({
      queue_item_id: 1,
      job_id: 31,
      movable: true,
      reason: null,
      printer_id: 1,
      printer_name: 'P1S-01',
      products: ['Box'],
      pieces: [{ part_id: 1, name: 'Top', pieces: 1 }],
      jobs: [{ queue_item_id: 1, filename: 'Pinned box.gcode.3mf', plate_index: null, pieces: [{ part_id: 1, name: 'Top', pieces: 1 }] }],
      targets: [
        { printer_id: 1, name: 'P1S-01', model: 'P1S', available: true, allowed: false, reason: 'current', detail: null, plates: [], duration_s: 0, surplus: [], split: false, swap: false, pairs: null },
        { printer_id: 2, name: 'P1S-02', model: 'P1S', available: true, allowed: true, reason: null, detail: null, plates: [{ plate_id: 5, library_file_id: 5, filename: 'Pinned box.gcode.3mf', plate_index: null, product_name: 'Box', pieces: [{ part_id: 1, name: 'Top', pieces: 1 }], duration_s: 3600 }], duration_s: 3600, surplus: [], split: false, swap: false, pairs: 'elsewhere' },
        { printer_id: 3, name: 'H2D-01', model: 'H2D', available: true, allowed: false, reason: 'no_plate', detail: null, plates: [], duration_s: 0, surplus: [], split: false, swap: false, pairs: null },
        { printer_id: 4, name: 'P1S-03', model: 'P1S', available: true, allowed: true, reason: null, detail: null, plates: [{ plate_id: 5, library_file_id: 5, filename: 'Pinned box.gcode.3mf', plate_index: null, product_name: 'Box', pieces: [{ part_id: 1, name: 'Top', pieces: 1 }], duration_s: 3600 }], duration_s: 3600, surplus: [], split: false, swap: false, pairs: 'elsewhere' },
      ],
      ...over,
    });

    it('moves a plate of the plan dropped on another printer, after the sheet says what changes (fork)', async () => {
      vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: { 1: { orders: [], for_stock: true } }, printers: {} } as never);
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue(moveOptions() as never);
      renderWithToasts({ onApplyPlan: vi.fn(), onPinItem: vi.fn() });
      const pinnedBar = await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      await waitFor(() => expect(api.getProductOrderTags).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      drag(pinnedBar, 2, 1);
      // Where a pinned job could not go, a plate of the plan's moves.
      expect(screen.getByTestId('lane-move-2')).toHaveTextContent('plateMove.dropHere');
      await waitFor(() => expect(api.getPlateMoveOptions).toHaveBeenCalledWith(1));
      // No plate of its model prints the pieces: that lane still refuses it.
      await waitFor(() => expect(screen.getByTestId('lane-refusal-3')).toHaveTextContent('plateMove.reason.no_plate'));
      drop();

      expect(await screen.findByTestId('plate-move-sheet')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Move to P1S-02' })).toBeEnabled();
      // Nothing laid out in the plan.
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
    });

    it('opens the job when a held tap started a drag that hardly moved (fork)', async () => {
      renderTimeline({ onApplyPlan: vi.fn() });
      const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      dragFromLane = 2;
      const fromX = anyBar.getBoundingClientRect().left + 10;
      fireEvent.mouseDown(anyBar, { button: 0, clientX: fromX, clientY: 76 });
      act(() => {
        fireEvent.mouseMove(document, { clientX: fromX + 7, clientY: 76 });
      });
      drop();

      expect(screen.getByTestId('queue-job-details')).toBeInTheDocument();
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
    });

    it('marks a job moved in the plan apart from a hold: an outline and its own icon (fork)', async () => {
      renderTimeline({ onApplyPlan: vi.fn().mockResolvedValue(applied) });
      const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));
      drag(later, 2, 2, 0);
      drop();

      const moved = bar('Later cup');
      expect(moved.className).toContain('outline-dashed');
      expect(moved.className).not.toContain('ring-amber');
      // Held once applied (the lock) and moved (its own icon), both shown.
      expect(moved.querySelector('[data-icon="firm"]')).not.toBeNull();
      expect(moved.querySelector('[data-icon="moved"]')).not.toBeNull();
    });

    it('says a plan is out of date when the queue changed under it, and lays the moves again (fork)', async () => {
      const onApplyPlan = vi.fn().mockResolvedValue(applied);
      const view = renderTimelineWithClient({ onApplyPlan });
      const later = await within(lane(2)).findByTitle((title) => title.startsWith('Later cup'));
      drag(later, 2, 2, 0);
      drop();
      await afterDrop();

      // A job arrives meanwhile; the forecast puts it on printer 4.
      const arrived = job(6, 'New mug');
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        placements: [
          ...forecast().placements,
          { item_id: 6, printer_id: 4, start: iso(0), end: iso(1), projected: true },
        ],
      }));
      view.rerenderWith({ onApplyPlan, queueItems: [...queueItems, arrived] });

      await waitFor(() => expect(screen.getByTestId('timeline-plan-bar')).toHaveAttribute('data-stale', 'true'));
      expect(screen.getByTestId('timeline-plan-bar')).toHaveTextContent('queue.timeline.plan.stale');
      expect(screen.queryByRole('button', { name: /queue\.timeline\.plan\.apply/ })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.refresh/ }));
      expect(screen.getByTestId('timeline-plan-bar')).not.toHaveAttribute('data-stale');
      expect(bar('Later cup')).toHaveAttribute('data-moved', 'true');
      expect(leftOf(bar('Later cup'))).toBeLessThan(leftOf(bar('Any tray')));

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.apply/ }));
      });
      // Only the lane the user changed; the job that arrived keeps its place.
      expect(onApplyPlan).toHaveBeenCalledWith({ lanes: [{ printer_id: 2, item_ids: [4, 2] }], reserve: [4] });
    });

    it('discards an out-of-date plan', async () => {
      const view = renderTimelineWithClient({ onApplyPlan: vi.fn() });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      drag(bar('Any tray'), 4, 2);
      drop();
      await afterDrop();

      // The job after it on its lane left the queue.
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({ placements: forecast().placements.slice(0, 2) }));
      view.rerenderWith({ onApplyPlan: vi.fn(), queueItems: [pinned, anyJob, staged] });
      await waitFor(() => expect(screen.getByTestId('timeline-plan-bar')).toHaveAttribute('data-stale', 'true'));

      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.plan\.discard/ }));
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
    });

    it('does not drag jobs the user may not change, or while the order is not manual', async () => {
      const { unmount } = renderTimeline({ onApplyPlan: vi.fn(), canModifyItem: () => false });
      const anyBar = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      drag(anyBar, 1, 2);
      drop();
      expect(screen.queryByTestId('lane-refusal-3')).toBeNull();
      unmount();

      renderTimeline({ onApplyPlan: vi.fn(), canReorder: false });
      const again = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      drag(again, 1, 2);
      drop();
      expect(screen.queryByTestId('lane-refusal-3')).toBeNull();
      expect(screen.queryByTestId('timeline-plan-bar')).toBeNull();
      openHelp();
      expect(screen.getByText('queue.timeline.legend.sjfHint')).toBeInTheDocument();
    });
  });

  describe('details', () => {
    it('a click opens the job, and pinning is chosen there', async () => {
      const onPinItem = vi.fn();
      renderTimeline({ onApplyPlan: vi.fn(), onPinItem });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      fireEvent.click(bar('Any tray'));

      const details = screen.getByTestId('queue-job-details');
      expect(within(details).getByText('Any tray')).toBeInTheDocument();
      expect(within(details).getByText('queue.timeline.details.expected {"printer":"P1S-02"}')).toBeInTheDocument();
      // The H2D cannot print a P1S file; the printer it is expected on comes first.
      const select = within(details).getByRole('combobox');
      expect(select).toHaveValue('2');
      expect(within(select).queryByText('H2D-01')).toBeNull();
      fireEvent.change(select, { target: { value: '1' } });
      fireEvent.click(within(details).getByRole('button', { name: /queue\.timeline\.details\.pinButton/ }));

      expect(onPinItem).toHaveBeenCalledWith(expect.objectContaining({ id: 2 }), { printer_id: 1 });
      expect(screen.queryByTestId('queue-job-details')).toBeNull();
    });

    it('hands a pinned job back to any printer of its model', async () => {
      const onPinItem = vi.fn();
      renderWithToasts({ onPinItem });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));

      fireEvent.click(bar('Pinned box'));
      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.details\.unpin/ }));

      expect(onPinItem).toHaveBeenCalledWith(expect.objectContaining({ id: 1 }), { target_model: 'P1S' });
    });

    it('moves a plate of the plan from its details instead of pinning it (fork)', async () => {
      vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: { 1: { orders: [], for_stock: true } }, printers: {} } as never);
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        movable: true,
        reason: null,
        printer_id: 1,
        printer_name: 'P1S-01',
        products: ['Box'],
        pieces: [],
        jobs: [{ queue_item_id: 1, filename: 'Pinned box.gcode.3mf', plate_index: null, pieces: [] }],
        targets: [],
      });
      renderWithToasts({ onPinItem: vi.fn() });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      await waitFor(() => expect(api.getProductOrderTags).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      fireEvent.click(bar('Pinned box'));
      const open = await screen.findByRole('button', { name: /plateMove\.open/ });
      expect(screen.queryByRole('button', { name: /queue\.timeline\.details\.unpin/ })).toBeNull();
      fireEvent.click(open);
      expect(await screen.findByTestId('plate-move-sheet')).toBeInTheDocument();
    });

    it('splits a plate of the plan printing several pieces from its details (fork)', async () => {
      vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: { 1: { orders: [], for_stock: true } }, printers: {} } as never);
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        movable: true,
        reason: null,
        printer_id: 1,
        printer_name: 'P1S-01',
        products: ['Box'],
        pieces: [],
        jobs: [],
        targets: [],
      });
      const lid = { part_id: 1, name: 'Lid', pieces: 1 };
      const splittable = {
        queue_item_id: 1,
        job_id: 31,
        splittable: true,
        reason: null,
        printer_id: 1,
        printer_name: 'P1S-01',
        model: 'P1S',
        filename: 'lid_x2.gcode.3mf',
        plate_index: null,
        products: ['Box'],
        pieces: [{ ...lid, pieces: 2 }],
        duration_s: 7200,
        splits: [
          {
            plates: [1, 2].map(() => ({
              plate_id: 5,
              library_file_id: 9,
              filename: 'lid.gcode.3mf',
              plate_index: null,
              product_name: 'Box',
              pieces: [lid],
              duration_s: 4000,
              printers: [1, 2],
            })),
            duration_s: 8000,
            surplus: [],
          },
        ],
        printers: [
          { id: 1, name: 'P1S-01', available: true },
          { id: 2, name: 'P1S-02', available: true },
        ],
        sets: [],
      };
      vi.mocked(api.getPlateSplitOptions).mockResolvedValue(splittable as never);
      renderWithToasts({ onPinItem: vi.fn() });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      await waitFor(() => expect(api.getProductOrderTags).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      fireEvent.click(bar('Pinned box'));
      const open = await screen.findByRole('button', { name: /plateSplit\.open/ });
      expect(screen.getByTestId('queue-job-split-plate')).toHaveTextContent('plateSplit.detailsHelp');
      fireEvent.click(open);
      expect(await screen.findByTestId('plate-split-sheet')).toBeInTheDocument();
    });

    it('says a plate of the plan has no smaller plates to split into (fork)', async () => {
      vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: { 1: { orders: [], for_stock: true } }, printers: {} } as never);
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        movable: true,
        reason: null,
        printer_id: 1,
        printer_name: 'P1S-01',
        products: ['Box'],
        pieces: [],
        jobs: [],
        targets: [],
      });
      vi.mocked(api.getPlateSplitOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        splittable: false,
        reason: 'no_smaller',
        printer_id: 1,
        printer_name: 'P1S-01',
        model: 'P1S',
        filename: 'set.gcode.3mf',
        plate_index: null,
        products: ['Box'],
        pieces: [],
        duration_s: 7200,
        splits: [],
        printers: [],
        sets: [],
      });
      renderWithToasts({ onPinItem: vi.fn() });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      await waitFor(() => expect(api.getProductOrderTags).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      fireEvent.click(bar('Pinned box'));
      expect(await screen.findByTestId('queue-job-split-plate')).toHaveTextContent('plateSplit.notSplittable.no_smaller');
      expect(screen.queryByRole('button', { name: /plateSplit\.open/ })).toBeNull();
    });

    it('moves or splits a product plate queued by hand, and still pins it (fork)', async () => {
      // Not the plan's: no order of it on the timeline; its file is a product plate.
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        movable: true,
        reason: null,
        by_hand: true,
        printer_id: 1,
        printer_name: 'P1S-01',
        products: ['Box'],
        pieces: [],
        jobs: [],
        targets: [],
      });
      vi.mocked(api.getPlateSplitOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        splittable: true,
        reason: null,
        printer_id: 1,
        printer_name: 'P1S-01',
        model: 'P1S',
        filename: 'lid_x2.gcode.3mf',
        plate_index: null,
        products: ['Box'],
        pieces: [{ part_id: 1, name: 'Lid', pieces: 2 }],
        duration_s: 7200,
        splits: [],
        printers: [],
        sets: [],
      });
      renderWithToasts({ onPinItem: vi.fn() });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));

      fireEvent.click(bar('Pinned box'));
      expect(await screen.findByRole('button', { name: /plateMove\.open/ })).toBeInTheDocument();
      expect(await screen.findByRole('button', { name: /plateSplit\.open/ })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /queue\.timeline\.details\.unpin/ })).toBeInTheDocument();
      expect(api.getPlateMoveOptions).toHaveBeenCalledWith(1);
    });

    it('keeps pinning for a plate of the plan that cannot move (queued by hand) (fork)', async () => {
      vi.mocked(api.getProductOrderTags).mockResolvedValue({ items: { 1: { orders: [], for_stock: true } }, printers: {} } as never);
      vi.mocked(api.getPlateMoveOptions).mockResolvedValue({
        queue_item_id: 1,
        job_id: 31,
        movable: false,
        reason: 'not_planned',
        printer_id: 1,
        printer_name: 'P1S-01',
        products: ['Box'],
        pieces: [],
        jobs: [],
        targets: [],
      });
      renderWithToasts({ onPinItem: vi.fn() });
      await within(lane(1)).findByTitle((title) => title.startsWith('Pinned box'));
      await waitFor(() => expect(api.getProductOrderTags).toHaveBeenCalled());
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });

      fireEvent.click(bar('Pinned box'));
      expect(await screen.findByRole('button', { name: /queue\.timeline\.details\.unpin/ })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /plateMove\.open/ })).toBeNull();
    });

    it('edits and removes from the details, and stays read-only without the right', async () => {
      const onEditItem = vi.fn();
      const onCancelItem = vi.fn();
      const { unmount } = renderTimeline({ onEditItem, onCancelItem, onPinItem: vi.fn() });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      fireEvent.click(bar('Any tray'));
      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.details\.edit/ }));
      expect(onEditItem).toHaveBeenCalledWith(expect.objectContaining({ id: 2 }));

      fireEvent.click(bar('Any tray'));
      fireEvent.click(screen.getByRole('button', { name: /queue\.timeline\.details\.cancel/ }));
      expect(onCancelItem).toHaveBeenCalledWith(expect.objectContaining({ id: 2 }));
      unmount();

      renderTimeline({ onEditItem, onCancelItem, onPinItem: vi.fn(), canModifyItem: () => false });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      fireEvent.click(bar('Any tray'));
      expect(screen.getByRole('button', { name: /queue\.timeline\.details\.pinButton/ })).toBeDisabled();
      expect(screen.getByRole('button', { name: /queue\.timeline\.details\.cancel/ })).toBeDisabled();
    });

    it('shows a job the plan reserved, and releases it from its details', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        placements: [
          { item_id: 1, printer_id: 1, start: iso(0), end: iso(1), projected: false },
          { item_id: 2, printer_id: 2, start: iso(0), end: iso(1), projected: true, reserved: true },
          { item_id: 4, printer_id: 2, start: iso(3), end: iso(4), projected: true },
        ],
        reservations: { '2': { printer_id: 2, active: true } },
      }));
      const onReleaseReservation = vi.fn();
      renderTimeline({ onReleaseReservation, onPinItem: vi.fn() });
      const tile = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      expect(tile).toHaveAttribute('data-kind', 'reserved');

      fireEvent.click(tile);
      const reservation = screen.getByTestId('queue-job-reservation');
      expect(reservation).toHaveTextContent('queue.timeline.details.reserved {"printer":"P1S-02"}');
      expect(reservation).toHaveTextContent('queue.timeline.details.reservedHelp');
      fireEvent.click(within(reservation).getByRole('button', { name: /queue\.timeline\.details\.release/ }));

      expect(onReleaseReservation).toHaveBeenCalledWith(expect.objectContaining({ id: 2 }));
    });

    it('closes with Escape', async () => {
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      fireEvent.click(bar('Any tray'));
      expect(screen.getByTestId('queue-job-details')).toBeInTheDocument();

      fireEvent.keyDown(window, { key: 'Escape' });
      expect(screen.queryByTestId('queue-job-details')).toBeNull();
    });
  });

  describe('holds (fork)', () => {
    it('tells the planner\'s soft hold from one that gave way, on the tile, in the legend and in the details', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        placements: [
          { item_id: 1, printer_id: 1, start: iso(0), end: iso(1), projected: false },
          { item_id: 2, printer_id: 2, start: iso(0), end: iso(1), projected: true },
          { item_id: 4, printer_id: 4, start: iso(3), end: iso(4), projected: true },
        ],
        reservations: {
          '2': { printer_id: 2, active: true, source: 'plan', soft: true, placed: true },
          '4': { printer_id: 2, active: true, source: 'plan', soft: true, placed: false },
        },
      }));
      renderTimeline({ onReleaseReservation: vi.fn(), onPinItem: vi.fn() });

      const soft = await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      expect(soft).toHaveAttribute('data-reservation', 'soft');
      expect(soft).toHaveAttribute('data-kind', 'planner');
      expect(soft.className).toContain('border-dashed');
      expect(soft.querySelector('[data-icon="soft"]')).not.toBeNull();
      expect(soft.querySelector('[data-icon="firm"]')).toBeNull();

      const gave = within(lane(4)).getByTitle((title) => title.startsWith('Later cup'));
      expect(gave).toHaveAttribute('data-reservation', 'gaveWay');
      expect(gave).toHaveAttribute('data-kind', 'projected');
      expect(gave.querySelector('[data-icon="gaveWay"]')).not.toBeNull();

      openHelp();
      expect(screen.getByTestId('legend-hold-firm')).toHaveTextContent('queue.timeline.legend.reserved');
      expect(screen.getByTestId('legend-hold-soft')).toHaveTextContent('queue.timeline.hold.legendSoft');
      expect(screen.getByTestId('legend-hold-gave-way')).toHaveTextContent('queue.timeline.hold.legendGaveWay');

      fireEvent.click(soft);
      let hold = screen.getByTestId('queue-job-reservation');
      expect(hold).toHaveAttribute('data-hold', 'soft');
      expect(hold).toHaveTextContent('queue.timeline.hold.soft {"printer":"P1S-02"}');
      expect(hold).toHaveTextContent('queue.timeline.hold.softHelp {"printer":"P1S-02"}');
      expect(hold).not.toHaveTextContent('queue.timeline.details.reservedHelp');
      fireEvent.keyDown(window, { key: 'Escape' });

      fireEvent.click(gave);
      hold = screen.getByTestId('queue-job-reservation');
      expect(hold).toHaveAttribute('data-hold', 'gaveWay');
      // Says the planner's printer and why it is forecast on another: no "waits for".
      expect(hold).toHaveTextContent('queue.timeline.hold.gaveWay {"printer":"P1S-02","expected":"P1S-03"}');
      expect(hold).toHaveTextContent('queue.timeline.hold.gaveWayHelp {"printer":"P1S-02"}');
      expect(hold).not.toHaveTextContent('queue.timeline.details.reservedHelp');
      expect(within(hold).getByRole('button', { name: /queue\.timeline\.details\.release/ })).toBeInTheDocument();
    });

    it('keeps the lock beside the mark of a job held by a problem', async () => {
      const held = job(5, 'Held cup', { manual_start: true, waiting_reason: 'Load PETG' });
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        placements: [{ item_id: 5, printer_id: 2, start: iso(0), end: iso(1), projected: true, reserved: true }],
        off_timeline: [],
        reservations: { '5': { printer_id: 2, active: true } },
      }));
      renderTimeline({ queueItems: [held] });

      const tile = await within(lane(2)).findByTitle((title) => title.startsWith('Held cup'));
      expect(tile.querySelector('[data-icon="problem"]')).not.toBeNull();
      expect(tile.querySelector('[data-icon="firm"]')).not.toBeNull();
    });

    it('says who made a firm hold', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        reservations: { '2': { printer_id: 2, active: true, source: 'plan', soft: false } },
      }));
      renderTimeline({ onReleaseReservation: vi.fn() });
      fireEvent.click(await within(lane(2)).findByTitle((title) => title.startsWith('Any tray')));

      const hold = screen.getByTestId('queue-job-reservation');
      expect(hold).toHaveAttribute('data-hold', 'firm');
      expect(hold).toHaveTextContent('queue.timeline.hold.firmPlanner {"printer":"P1S-02"}');
      expect(hold).toHaveTextContent('queue.timeline.details.reservedHelp');
    });
  });

  describe('the forecast\'s state (fork)', () => {
    it('says the forecast is being worked out before it first comes', () => {
      vi.mocked(api.getQueueForecast).mockReturnValue(new Promise(() => {}));
      renderTimeline();
      expect(screen.getByTestId('timeline-forecast-loading')).toHaveTextContent('queue.timeline.forecastLoading');
    });

    it('keeps the last forecast and says so when a refresh fails', async () => {
      const view = renderTimelineWithClient();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));

      vi.mocked(api.getQueueForecast).mockRejectedValue(new Error('down'));
      await act(async () => {
        await view.client.refetchQueries({ queryKey: ['queue', 'forecast'] });
      });

      expect(await screen.findByTestId('timeline-forecast-stale')).toHaveTextContent('queue.timeline.forecastStale');
      expect(within(lane(2)).getByTitle((title) => title.startsWith('Any tray'))).toBeInTheDocument();
    });
  });

  describe('touch, trackpad and language (fork)', () => {
    it('explains a plate wait, a mark and nobody being there on a tap', async () => {
      vi.mocked(api.getQueueForecast).mockResolvedValue(forecast({
        plate_waits: [{ printer_id: 2, start: iso(1), end: iso(3) }],
        staffed: {
          enabled: false,
          windows: [],
          marks: [{ start: iso(4), end: iso(6), kind: 'away' }],
          clear_minutes: 5,
          waits_for_plate: true,
          away_until: iso(5),
        },
      }));
      renderTimeline();

      fireEvent.click(await within(lane(2)).findByTestId('plate-wait-2'));
      expect(screen.getByTestId('timeline-info')).toHaveTextContent('queue.timeline.plateWait');

      fireEvent.pointerDown(document.body);
      fireEvent.click(screen.getByTestId('axis-mark'));
      expect(screen.getByTestId('timeline-info')).toHaveTextContent('queue.timeline.markAway');

      fireEvent.pointerDown(document.body);
      expect(screen.queryByTestId('timeline-info')).toBeNull();
      fireEvent.click(screen.getByTestId('timeline-away'));
      expect(screen.getByTestId('timeline-info')).toHaveTextContent('queue.timeline.awayHelp');
    });

    it('zooms on Safari\'s trackpad pinch (gesture events) instead of the page', async () => {
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      const chart = lane(2).closest('.overflow-x-auto') as HTMLElement;
      const gesture = (type: string, scale: number) => {
        const e = new Event(type, { cancelable: true });
        Object.assign(e, { scale, clientX: 300 });
        act(() => {
          chart.dispatchEvent(e);
        });
        return e;
      };

      expect(gesture('gesturestart', 1).defaultPrevented).toBe(true);
      expect(gesture('gesturechange', 1.5).defaultPrevented).toBe(true);
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('12 h');
      gesture('gesturechange', 1);
      expect(screen.getByTestId('timeline-zoom')).toHaveTextContent('24 h');
      gesture('gestureend', 1);
    });

    it('moves the window on a sideways swipe, never leaving it to the browser', async () => {
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      const chart = lane(2).closest('.overflow-x-auto') as HTMLElement;
      expect(chart.className).toContain('overscroll-x-contain');
      const before = screen.getByTestId('timeline-range').textContent;

      const notCancelled = fireEvent.wheel(chart, { deltaX: 200, deltaY: 0 });

      expect(notCancelled).toBe(false);
      expect(screen.getByTestId('timeline-range').textContent).not.toBe(before);
      expect(screen.getByRole('button', { name: 'queue.timeline.window.now' })).toBeInTheDocument();
    });

    it('folds the legend behind "?" and remembers it', async () => {
      renderTimeline();
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      expect(screen.queryByTestId('timeline-legend')).toBeNull();

      fireEvent.click(screen.getByTestId('timeline-help-toggle'));

      expect(screen.getByTestId('timeline-legend')).toBeInTheDocument();
      expect(screen.getByTestId('timeline-help-toggle')).toHaveAttribute('aria-expanded', 'true');
      expect(localStorage.setItem).toHaveBeenCalledWith('queueTimelineHelpOpen', '1');
    });

    it('writes times in the app\'s language, not the device\'s', async () => {
      const times = vi.spyOn(Date.prototype, 'toLocaleTimeString');
      await act(async () => {
        await i18n.changeLanguage('pl');
      });
      try {
        renderTimeline({ onApplyPlan: vi.fn() });
        await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
        expect(times).toHaveBeenCalled();
        expect(times.mock.calls.filter(([language]) => language !== 'pl')).toEqual([]);
        // dnd-kit's screen-reader words are the app's too.
        expect(screen.getByText('queue.timeline.a11y.instructions')).toBeInTheDocument();
      } finally {
        times.mockRestore();
        await act(async () => {
          await i18n.changeLanguage('en');
        });
      }
    });
  });

  describe('a link to one job (fork)', () => {
    it('opens the job\'s details once, and opens nothing for a job that is gone', async () => {
      const done = vi.fn();
      const { unmount } = renderTimeline({ focusItemId: 4, onFocusItemDone: done });
      expect(await screen.findByTestId('queue-job-details')).toHaveTextContent('Later cup');
      expect(done).toHaveBeenCalled();
      unmount();

      const gone = vi.fn();
      renderTimeline({ focusItemId: 99, onFocusItemDone: gone });
      await within(lane(2)).findByTitle((title) => title.startsWith('Any tray'));
      expect(screen.queryByTestId('queue-job-details')).toBeNull();
      expect(gone).toHaveBeenCalled();
    });
  });

  describe('job details (fork)', () => {
    const p = (id: number) => printers.find((printer) => printer.id === id)!;
    function renderDetails(props: Partial<Parameters<typeof QueueJobDetails>[0]> = {}) {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const base = {
        item: anyJob,
        printers,
        expected: { printerId: 2, start: new Date(), end: new Date() },
        pinChoices: [p(1), p(2), p(4)],
        canModify: true,
        onPin: vi.fn(),
        onClose: vi.fn(),
        t,
      };
      const ui = (over: Partial<Parameters<typeof QueueJobDetails>[0]>) => (
        <QueryClientProvider client={client}>
          <QueueJobDetails {...base} {...props} {...over} />
        </QueryClientProvider>
      );
      const view = render(ui({}));
      return { rerenderWith: (over: Partial<Parameters<typeof QueueJobDetails>[0]>) => view.rerender(ui(over)) };
    }

    it('keeps the printer picked while the forecast refreshes', () => {
      const view = renderDetails();
      const select = screen.getByRole('combobox');
      expect(select).toHaveValue('2');

      fireEvent.change(select, { target: { value: '4' } });
      // The next forecast expects the job on printer 1.
      view.rerenderWith({ expected: { printerId: 1, start: new Date(), end: new Date() } });
      expect(screen.getByRole('combobox')).toHaveValue('4');

      // The printer picked can no longer take it: back to the default.
      view.rerenderWith({ expected: { printerId: 1, start: new Date(), end: new Date() }, pinChoices: [p(1), p(2)] });
      expect(screen.getByRole('combobox')).toHaveValue('1');
    });

    it('keeps its actions in view below a scrolling body', () => {
      renderDetails();
      const body = screen.getByTestId('queue-job-details-body');
      const footer = screen.getByTestId('queue-job-details-footer');
      expect(body.className).toContain('overflow-y-auto');
      expect(body.contains(footer)).toBe(false);
      expect(screen.getByRole('button', { name: 'common.close' }).className).toContain('any-pointer-coarse:min-h-[44px]');
    });
  });
});
