/**
 * Fork (Base sync): orders read from Base, their parts, SKU mapping and the connection settings.
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { BaseOrdersView } from '../../components/products/BaseOrdersView';
import type { BaseOrder, BaseSyncSettings, BaseWithdrawPreview } from '../../api/client';

const SETTINGS: BaseSyncSettings = {
  enabled: true,
  status_ids: [100001],
  cancel_status_id: 100002,
  sources: [],
  poll_minutes: 5,
  auto_accept: false,
  manual_start: false,
  handling_days: 0,
  since: null,
  token_set: true,
  last_run_at: null,
  last_ok_at: '2026-11-24T10:00:00Z',
  last_error: null,
};

function at(daysFromToday: number, hour: number): string {
  const date = new Date();
  date.setDate(date.getDate() + daysFromToday);
  date.setHours(hour, 30, 0, 0);
  return date.toISOString();
}

const LINE = {
  sku: 'SKU-BOX-100-B',
  name: 'Box 9mm 100 Black',
  quantity: 2,
  attributes: 'Black',
  mapping: 'product' as const,
  product_id: 4,
  product_name: '9mm 100 Black',
  units: 1,
  has_thumbnail: true,
  thumbnail_version: 'v1',
  key: 'sku-box-100-b',
  have: 0,
};

const ORDER: BaseOrder = {
  order_id: 5001,
  number: 'f2c0a1d4-uuid',
  label: 'nick_5001',
  buyer_login: 'nick_5001',
  source: 'allegro',
  source_kind: 'allegro',
  source_name: 'Allegro Shop A',
  date_confirmed: '2026-11-24T09:00:00Z',
  ship_by: at(1, 23),
  state: 'new',
  in_status: true,
  lines: [
    LINE,
    {
      sku: 'SKU-STICKER-W',
      name: 'Stickers white',
      quantity: 1,
      attributes: '',
      mapping: 'unmapped',
      product_id: null,
      product_name: null,
      units: 1,
      has_thumbnail: false,
      thumbnail_version: null,
      key: 'sku-sticker-w',
      have: 0,
    },
  ],
  product_orders: [],
  ready: false,
  held: {},
  on_hand: {},
  draft: null,
  progress: [],
};

const SHOP_ORDER: BaseOrder = {
  ...ORDER,
  order_id: 5002,
  number: '1243',
  label: '#1243',
  buyer_login: null,
  source: 'shop',
  source_kind: 'shop',
  source_name: 'Sklep',
  ship_by: null,
  lines: [LINE],
};

const PRODUCT = {
  id: 4,
  name: '9mm 100 Black',
  notes: null,
  parts: [
    { id: 41, name: 'Lid', quantity: 1, matched: true, finish_minutes: 0 },
    { id: 42, name: 'Base', quantity: 1, matched: true, finish_minutes: 60 },
  ],
  plates: [],
  skus: [],
  stock: [{ part_id: 42, printer_id: 1, printer_name: 'P1S', pieces: 1 }],
  orders: [],
  jobs: [],
  unplanned: [],
};

let settings: BaseSyncSettings;
let orders: BaseOrder[];
let listUrls: string[];
let accepted: { id: number; body: unknown }[];
let drafts: { id: number; body: unknown }[];
let acceptReply: BaseOrder;
let resets: number[];
let skipped: number[];
let skipBodies: unknown[];
let previews: { return_done: boolean }[];
let preview: BaseWithdrawPreview;
const NO_CHANGE: BaseWithdrawPreview = { removed: [], added: [], printing: [], to_stock: [], done: [] };
let mapped: { sku: string; body: unknown }[];
let saved: unknown[];
// Print waits for its confirmation: what was confirmed and what was cancelled.
let confirms: number[];
let cancels: number[];

beforeEach(() => {
  try {
    localStorage.clear();
  } catch {
    // no storage in this environment
  }
  settings = { ...SETTINGS };
  orders = [ORDER];
  listUrls = [];
  accepted = [];
  drafts = [];
  acceptReply = { ...ORDER, state: 'accepted' };
  resets = [];
  skipped = [];
  skipBodies = [];
  previews = [];
  preview = NO_CHANGE;
  mapped = [];
  saved = [];
  confirms = [];
  cancels = [];
  server.use(
    http.post('/api/v1/base-sync/orders/:id/confirm', ({ params }) => {
      confirms.push(Number(params.id));
      return HttpResponse.json({ ...ORDER, state: 'accepted' });
    }),
    http.post('/api/v1/base-sync/orders/:id/cancel-print', ({ params }) => {
      cancels.push(Number(params.id));
      return HttpResponse.json(ORDER);
    }),
    http.get('/api/v1/base-sync/orders/:id/plates', () => HttpResponse.json([])),
    http.get('/api/v1/base-sync/settings', () => HttpResponse.json(settings)),
    http.put('/api/v1/base-sync/settings', async ({ request }) => {
      saved.push(await request.json());
      return HttpResponse.json(settings);
    }),
    http.post('/api/v1/base-sync/test', () =>
      HttpResponse.json({
        statuses: [
          { id: 100001, name: 'Przyjęte do realizacji', color: null },
          { id: 100011, name: 'DZIŚ', color: '#ff0000' },
          { id: 100012, name: 'Jutro', color: null },
          { id: 100002, name: 'Anulowane', color: null },
        ],
        sources: [{ key: 'allegro:1111', name: 'Allegro Shop A' }],
      }),
    ),
    http.get('/api/v1/base-sync/orders/counts', () =>
      HttpResponse.json({ new: { allegro: 1, shop: 1 }, accepted: { allegro: 0, shop: 0 } }),
    ),
    http.get('/api/v1/base-sync/orders', ({ request }) => {
      listUrls.push(request.url);
      const source = new URL(request.url).searchParams.get('source');
      return HttpResponse.json(source ? orders.filter((o) => o.source_kind === source) : orders);
    }),
    http.get('/api/v1/base-sync/skus', () =>
      HttpResponse.json({ mapped: [], unmapped: [{ sku: 'SKU-STICKER-W', name: 'Stickers white', orders: 1 }] }),
    ),
    http.get('/api/v1/products/', () => HttpResponse.json([{ ...PRODUCT, plates: [], skus: [] }])),
    http.get('/api/v1/products/:id', () => HttpResponse.json(PRODUCT)),
    http.post('/api/v1/base-sync/orders/:id/accept', async ({ params, request }) => {
      const text = await request.text();
      accepted.push({ id: Number(params.id), body: text ? JSON.parse(text) : null });
      return HttpResponse.json(acceptReply);
    }),
    http.post('/api/v1/base-sync/orders/:id/draft', async ({ params, request }) => {
      drafts.push({ id: Number(params.id), body: await request.json() });
      return HttpResponse.json(ORDER);
    }),
    http.post('/api/v1/base-sync/orders/:id/reset', ({ params }) => {
      resets.push(Number(params.id));
      return HttpResponse.json(ORDER);
    }),
    http.post('/api/v1/base-sync/orders/:id/skip', async ({ params, request }) => {
      skipped.push(Number(params.id));
      const text = await request.text();
      skipBodies.push(text ? JSON.parse(text) : null);
      return HttpResponse.json({ ...ORDER, state: 'skipped' });
    }),
    http.post('/api/v1/base-sync/orders/:id/skip/preview', async ({ request }) => {
      const body = (await request.json()) as { return_done: boolean };
      previews.push(body);
      return HttpResponse.json(preview);
    }),
    http.put('/api/v1/base-sync/skus/:sku', async ({ params, request }) => {
      mapped.push({ sku: String(params.sku), body: await request.json() });
      return HttpResponse.json({ sku: params.sku, product_id: null, product_name: null, units: 1 });
    }),
  );
});

const allowAll = () => true;

describe('BaseOrdersView', () => {
  it('asks to connect Base when it is not set up', async () => {
    settings = { ...SETTINGS, token_set: false, status_ids: [], enabled: false };
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByRole('button', { name: 'Connect Base' })).toBeInTheDocument();
  });

  it('shows an order by the buyer\'s nick with its lines, and prints it once Print is confirmed', async () => {
    acceptReply = { ...ORDER, awaiting_confirm: true };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('nick_5001')).toBeInTheDocument();
    // The long Allegro number is gone; the Base id is there.
    expect(screen.queryByText(/f2c0a1d4/)).not.toBeInTheDocument();
    expect(screen.getAllByText('Base 5001').length).toBeGreaterThan(0);
    expect(screen.getAllByText('9mm 100 Black').length).toBeGreaterThan(0);
    expect(screen.getAllByText('no product').length).toBeGreaterThan(0);
    expect(screen.getByText('tomorrow')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Print' }));
    await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { hold: true } }]));
    // Nothing prints yet: the plates the plan chose, with Confirm and Cancel, and no Undo.
    const dialog = await screen.findByRole('dialog', { name: 'Planned plates' });
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
    expect(confirms).toEqual([]);
    await user.click(within(dialog).getByRole('button', { name: 'Confirm print' }));
    await waitFor(() => expect(confirms).toEqual([5001]));
    expect(await screen.findByText('Confirmed – the order goes to production.')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: 'Planned plates' })).not.toBeInTheDocument();
    expect(cancels).toEqual([]);
    expect(resets).toEqual([]);
  });

  it('heads an order with the buyer\'s name, their login and the number under it, and finds it by the name', async () => {
    orders = [
      { ...ORDER, buyer_name: 'Jan Kowalski' },
      { ...SHOP_ORDER, buyer_name: 'Anna Nowak' },
    ];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    const allegro = (await screen.findByText('Jan Kowalski')).closest('[id^="order-"]') as HTMLElement;
    // Allegro: the nick under the name (its long number is no use to anyone); the shop: its number.
    expect(within(allegro).getByTestId('order-identity')).toHaveTextContent(/^nick_5001$/);
    const shop = screen.getByText('Anna Nowak').closest('[id^="order-"]') as HTMLElement;
    expect(within(shop).getByTestId('order-identity')).toHaveTextContent(/^#1243$/);
    expect(screen.queryByText(/f2c0a1d4/)).not.toBeInTheDocument();

    await user.type(await screen.findByRole('searchbox'), 'nowak');
    await waitFor(() => expect(screen.queryByText('Jan Kowalski')).not.toBeInTheDocument());
    expect(screen.getByText('Anna Nowak')).toBeInTheDocument();
  });

  it('an order with no name yet is headed by its nick or number, with nothing under it twice', async () => {
    orders = [ORDER, SHOP_ORDER];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('nick_5001')).toBeInTheDocument();
    expect(screen.getByText('#1243')).toBeInTheDocument();
    expect(screen.queryByTestId('order-identity')).not.toBeInTheDocument();
  });

  it('printing an order opens the plates the plan chose, Cancel takes it back, and in production it stays on the list', async () => {
    const opened: number[] = [];
    server.use(
      http.get('/api/v1/base-sync/orders/:id/plates', ({ params }) => {
        opened.push(Number(params.id));
        return HttpResponse.json([]);
      }),
    );
    acceptReply = { ...ORDER, awaiting_confirm: true };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    const print = await screen.findByRole('button', { name: 'Print' });
    // The server lists it in production from now on, on the same list.
    orders = [{ ...ORDER, state: 'accepted' }];
    await user.click(print);
    const dialog = await screen.findByRole('dialog', { name: 'Planned plates' });
    await waitFor(() => expect(opened).toEqual([5001]));
    // No plate could be planned: said, and it can still be confirmed.
    expect(within(dialog).getByText(/No plate can be planned now/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog', { name: 'Planned plates' })).not.toBeInTheDocument();
    await waitFor(() => expect(cancels).toEqual([5001]));
    expect(confirms).toEqual([]);
    expect(await screen.findByText('Print cancelled – the order waits as before.')).toBeInTheDocument();

    // In production (as the server lists it here) there is no tab to change: the row turns
    // "in production" where it is, and its plates only inform: Done, nothing to confirm or cancel.
    expect(await screen.findByText('In production')).toBeInTheDocument();
    expect(document.getElementById('order-5001')).toHaveAttribute('data-production', 'inProduction');
    expect(screen.getByRole('button', { name: /^To do/ })).toHaveAttribute('aria-pressed', 'true');
    expect(listUrls.every((u) => new URL(u).searchParams.get('state') === 'open')).toBe(true);
    await user.click(await screen.findByRole('button', { name: 'Plates' }));
    const info = await screen.findByRole('dialog', { name: 'Planned plates' });
    expect(within(info).getByRole('button', { name: 'Done' })).toBeInTheDocument();
    expect(within(info).queryByRole('button', { name: 'Confirm print' })).not.toBeInTheDocument();
    await user.click(within(info).getByRole('button', { name: 'Done' }));
    expect(cancels).toEqual([5001]);
  });

  it('lists waiting orders and the ones in production together, these in their own colour with where they print', async () => {
    orders = [
      ORDER,
      {
        ...ORDER,
        order_id: 5003,
        label: 'nick_printing',
        buyer_login: 'nick_printing',
        state: 'accepted',
        ship_by: at(0, 23),
        stages: [
          { product_id: 4, stage: 'printing', printer_name: 'H2S', until: at(0, 22), starts_at: null, plates_printing: 1, plates_planned: 0 },
        ],
      },
      {
        ...SHOP_ORDER,
        state: 'accepted',
        stages: [
          { product_id: 4, stage: 'planned', printer_name: 'P1S', until: null, starts_at: at(1, 8), plates_printing: 0, plates_planned: 1 },
        ],
      },
    ];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('nick_printing')).toBeInTheDocument();
    await waitFor(() => expect(listUrls.some((u) => u.includes('state=open'))).toBe(true));
    // In the order of making, whatever their state: today, tomorrow, then the shop.
    const texts = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent);
    expect(texts.filter((text) => text?.includes(' · '))).toEqual(['Today · 1', 'Tomorrow · 1', 'Shop · oldest first · 1']);

    const printing = document.getElementById('order-5003')!;
    const planned = document.getElementById('order-5002')!;
    const waiting = document.getElementById('order-5001')!;
    expect(printing).toHaveAttribute('data-production', 'printing');
    expect(within(printing).getByText('Printing on H2S')).toBeInTheDocument();
    expect(printing.className).toContain('bg-sky-500/[0.08]!');
    expect(planned).toHaveAttribute('data-production', 'planned');
    expect(within(planned).getByText('Planned')).toBeInTheDocument();
    // A waiting order keeps the plain card and its Print; one in production its Plates.
    expect(waiting).not.toHaveAttribute('data-production');
    expect(waiting.className).not.toContain('bg-sky-500');
    expect(within(waiting).getByRole('button', { name: 'Print' })).toBeInTheDocument();
    expect(within(printing).getByRole('button', { name: 'Plates' })).toBeInTheDocument();
    expect(within(printing).queryByRole('button', { name: 'Print' })).not.toBeInTheDocument();

    // In "All" the badge says where it prints, not just "in production"; a waiting one says it waits.
    await user.click(screen.getByRole('button', { name: 'All' }));
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Today · 1' })).not.toBeInTheDocument());
    expect(within(document.getElementById('order-5003')!).getByText('Printing on H2S')).toBeInTheDocument();
    expect(within(document.getElementById('order-5003')!).queryByText('in production')).not.toBeInTheDocument();
    expect(within(document.getElementById('order-5001')!).getByText('waiting')).toBeInTheDocument();
  });

  it('counts waiting and in production orders on one chip, and per source', async () => {
    server.use(
      http.get('/api/v1/base-sync/orders/counts', () =>
        HttpResponse.json({
          open: { allegro: 4, shop: 2 },
          new: { allegro: 3, shop: 1 },
          accepted: { allegro: 1, shop: 1 },
          ready: { allegro: 5, shop: 0 },
        }),
      ),
    );
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByRole('button', { name: 'To do 6' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Allegro 4' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Shop 2' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Waiting|^In production/ })).not.toBeInTheDocument();
  });

  it.each(['new', 'accepted'])('a remembered "%s" tab opens the one list', async (former) => {
    localStorage.setItem('baseOrders.filter', former);
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('nick_5001')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^To do/ })).toHaveAttribute('aria-pressed', 'true');
    expect(listUrls.map((u) => new URL(u).searchParams.get('state'))).toEqual(['open']);
  });

  it('an empty list says nothing waits or prints, and offers a read from Base', async () => {
    orders = [];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(
      await screen.findByText('Nothing waits or is in production. New orders turn up after a read from Base.'),
    ).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Read now' }).length).toBeGreaterThan(0);
  });

  it('a ready order has no plates to open', async () => {
    orders = [{ ...ORDER, state: 'accepted', ready: true }];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('nick_5001')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Plates' })).not.toBeInTheDocument();
  });

  it('lists Allegro by ship-by date, then the shop, under section headers', async () => {
    orders = [{ ...ORDER, order_id: 5003, label: 'nick_today', buyer_login: 'nick_today', ship_by: at(0, 23) }, ORDER, SHOP_ORDER];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('#1243')).toBeInTheDocument();
    const headers = screen.getAllByRole('heading', { level: 3 });
    const texts = headers.map((h) => h.textContent);
    const today = texts.indexOf('Today · 1');
    const tomorrow = texts.indexOf('Tomorrow · 1');
    const shop = texts.indexOf('Shop · oldest first · 1');
    expect(today).toBeGreaterThan(-1);
    expect(tomorrow).toBeGreaterThan(today);
    expect(shop).toBeGreaterThan(tomorrow);
  });

  it('filters by source and searches', async () => {
    orders = [ORDER, SHOP_ORDER];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('#1243')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /^Shop/ }));
    await waitFor(() => expect(listUrls.some((u) => u.includes('source=shop'))).toBe(true));
    await waitFor(() => expect(screen.queryByText('nick_5001')).not.toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: 'All sources' }));
    await user.type(await screen.findByRole('searchbox'), 'nick_50');
    await waitFor(() => expect(screen.queryByText('#1243')).not.toBeInTheDocument());
    expect(screen.getByText('nick_5001')).toBeInTheDocument();
  });

  it('a waiting order keeps "I have the base" as a draft until it is printed', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const base = await screen.findByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
    // What is there is the opposite of printing: its picked 0 is not the green "print" fill.
    expect(within(base).getByRole('radio', { name: '0' })).not.toHaveClass('bg-bambu-green');
    expect(screen.getByText('9mm 100 Black: 2 to print')).toBeInTheDocument();
    expect(screen.getByText('Base: 2 to print')).toBeInTheDocument();
    // Nothing is taken from stock by itself: no shelf here, nothing offered.
    expect(screen.queryByText(/on the shelf/)).not.toBeInTheDocument();
    expect(screen.queryByText(/in stock/)).not.toBeInTheDocument();
    await user.click(within(base).getByRole('radio', { name: '1' }));
    expect(within(base).getByRole('radio', { name: '1' })).toHaveClass('bg-sky-600');
    // Each part says what is left to print.
    expect(screen.getByText('Base: 1 to print')).toBeInTheDocument();
    expect(screen.getByText('Lid: 2 to print')).toBeInTheDocument();
    // Saved by itself, without sending anything to print.
    await waitFor(() =>
      expect(drafts).toEqual([
        { id: 5001, body: { products: [{ product_id: 4, units: 2, have: [{ part_id: 42, pieces: 1 }] }] } },
      ]),
    );
    expect(accepted).toEqual([]);
    expect(await screen.findByText('Saved')).toBeInTheDocument();
  });

  it('"I have the whole product" counts what is there, and the parts go away', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const whole = await screen.findByRole('radiogroup', { name: 'Finished 9mm 100 Black on hand' });
    // Nothing is there yet: both are printed.
    expect(within(whole).getByRole('radio', { name: '0' })).toBeChecked();
    await user.click(within(whole).getByRole('radio', { name: '1' }));
    // One is there: the parts are for the one that is left.
    expect(screen.getByText('9mm 100 Black: 1 to print')).toBeInTheDocument();
    expect(screen.getByText('Lid: 1 to print')).toBeInTheDocument();
    await user.click(within(whole).getByRole('radio', { name: '2' }));
    expect(screen.getByText('You have the finished product – nothing to print.')).toBeInTheDocument();
    expect(screen.queryByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' })).not.toBeInTheDocument();
    await waitFor(() =>
      expect(drafts).toEqual([{ id: 5001, body: { products: [{ product_id: 4, units: 0, have: [] }] } }]),
    );
    // "Clear choices" prints everything again.
    await user.click(screen.getByRole('button', { name: 'Clear choices' }));
    expect(screen.getByText('Lid: 2 to print')).toBeInTheDocument();
    await waitFor(() => expect(drafts).toHaveLength(2));
    expect(drafts[1].body).toEqual({ products: [{ product_id: 4, units: 2, have: [] }] });
  });

  it('every part there says nothing is printed', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const base = await screen.findByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
    const lid = screen.getByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
    await user.click(within(base).getByRole('radio', { name: '2' }));
    await user.click(within(lid).getByRole('radio', { name: '2' }));
    expect(screen.getByText('You have every part – nothing to print.')).toBeInTheDocument();
  });

  it('a full set of parts counts as a finished product, and taking it back prints the parts again', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const whole = await screen.findByRole('radiogroup', { name: 'Finished 9mm 100 Black on hand' });
    const base = screen.getByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
    const lid = screen.getByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
    await user.click(within(base).getByRole('radio', { name: '1' }));
    // One part alone is no product.
    expect(within(whole).getByRole('radio', { name: '0' })).toBeChecked();
    await user.click(within(lid).getByRole('radio', { name: '1' }));
    expect(within(whole).getByRole('radio', { name: '1' })).toBeChecked();
    expect(screen.getByText('9mm 100 Black: 1 to print')).toBeInTheDocument();
    await user.click(within(base).getByRole('radio', { name: '2' }));
    await user.click(within(lid).getByRole('radio', { name: '2' }));
    expect(within(whole).getByRole('radio', { name: '2' })).toBeChecked();
    expect(screen.getByText('9mm 100 Black: 0 to print')).toBeInTheDocument();
    // Down to one: a set of parts goes back to printing.
    await user.click(within(whole).getByRole('radio', { name: '1' }));
    expect(screen.getByText('Base: 1 to print')).toBeInTheDocument();
    expect(screen.getByText('Lid: 1 to print')).toBeInTheDocument();
    await waitFor(() =>
      expect(drafts.at(-1)?.body).toEqual({
        products: [
          {
            product_id: 4,
            units: 2,
            have: [
              { part_id: 41, pieces: 1 },
              { part_id: 42, pieces: 1 },
            ],
          },
        ],
      }),
    );
  });

  it('a big order steps the count and takes "all" in one tap', async () => {
    orders = [{ ...ORDER, lines: [{ ...LINE, quantity: 10 }] }];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const base = await screen.findByRole('group', { name: 'Base of 9mm 100 Black on hand' });
    await user.click(within(base.parentElement as HTMLElement).getByRole('button', { name: 'all' }));
    expect(screen.getByText('Base: 0 to print')).toBeInTheDocument();
    await waitFor(() =>
      expect(drafts).toEqual([
        { id: 5001, body: { products: [{ product_id: 4, units: 10, have: [{ part_id: 42, pieces: 10 }] }] } },
      ]),
    );
  });

  it('a draft shows on the row and "Print the rest" sends it', async () => {
    orders = [{ ...ORDER, draft: { held: {}, on_hand: { '42': 1 }, nothing_to_print: false } }];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('Have: Base 1')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Print the rest' }));
    await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { hold: true } }]));
  });

  it('a draft that leaves nothing to print marks the order ready instead', async () => {
    orders = [{ ...ORDER, draft: { held: { '7': 1 }, on_hand: {}, nothing_to_print: true } }];
    acceptReply = { ...ORDER, state: 'accepted', ready: true };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await screen.findByText('nick_5001');
    expect(screen.queryByRole('button', { name: 'Print the rest' })).not.toBeInTheDocument();
    // The row says so before anything is opened.
    expect(screen.getByText('Have everything – nothing to print')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Mark as ready' }));
    await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { hold: true } }]));
    // Nothing to print, nothing to confirm: no dialog.
    expect(await screen.findByText('The order is ready.')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: 'Planned plates' })).not.toBeInTheDocument();
  });

  it('an order whose Print waits for confirmation says so, and Continue or Cancel finishes it', async () => {
    orders = [{ ...ORDER, awaiting_confirm: true, confirm_by: at(0, 23) }];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('Awaiting print confirmation')).toBeInTheDocument();
    // Nothing else is done to it meanwhile.
    expect(screen.queryByRole('button', { name: 'Print' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Skip' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Continue' }));
    const dialog = await screen.findByRole('dialog', { name: 'Planned plates' });
    // Escape cancels the Print, as the backdrop and the X do.
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: 'Planned plates' })).not.toBeInTheDocument();
    await waitFor(() => expect(cancels).toEqual([5001]));
    expect(dialog).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Cancel print' }));
    await waitFor(() => expect(cancels).toEqual([5001, 5001]));
    expect(confirms).toEqual([]);
  });

  it('ready orders have their own tab, apart from production', async () => {
    orders = [{ ...ORDER, state: 'accepted', ready: true, held: { '4': 2 } }];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: /^Ready/ }));
    await waitFor(() => expect(listUrls.some((u) => u.includes('state=ready'))).toBe(true));
    // Ready, not "to pack"; a product had in full is not a warning.
    expect(await screen.findByText('Ready', { selector: 'span' })).toBeInTheDocument();
    expect(screen.getByText('have it ready')).toBeInTheDocument();
    expect(screen.queryByText(/to pack/)).not.toBeInTheDocument();
  });

  it('orders packed in Base come after the ready ones, as packed, with nothing to do on them', async () => {
    orders = [
      { ...ORDER, state: 'accepted', ready: true, held: { '4': 2 } },
      { ...SHOP_ORDER, state: 'accepted', ready: true, in_status: false, packed: true },
      { ...ORDER, order_id: 5003, label: 'nick_5003', buyer_login: 'nick_5003', state: 'new', in_status: false, packed: true },
    ];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: /^Ready/ }));
    const header = await screen.findByRole('heading', { name: /^Packed · 2/ });
    // The ready one first, without a header; the packed ones under theirs.
    const list = header.closest('section')!;
    expect(within(list).getByText('#1243')).toBeInTheDocument();
    expect(within(list).getByText('nick_5003')).toBeInTheDocument();
    expect(within(list).queryByText('nick_5001')).not.toBeInTheDocument();
    expect(within(list).getAllByText('Packed', { selector: 'span' })).toHaveLength(2);
    // Nothing to send or skip on a packed order.
    expect(within(list).queryByRole('button', { name: /Print|Skip|Parts/ })).not.toBeInTheDocument();
    expect(screen.getByText('nick_5001')).toBeInTheDocument();
  });

  it('an order in production shows its parts and a change applies with Apply', async () => {
    orders = [
      {
        ...ORDER,
        state: 'accepted',
        progress: [
          {
            product_id: 4,
            product_order_id: 9,
            status: 'open',
            units: 2,
            units_ready: 0,
            estimated_ready_at: null,
            parts: [
              { part_id: 41, name: 'Lid', ready: 0, needed: 2, on_hand: 0 },
              { part_id: 42, name: 'Base', ready: 2, needed: 2, on_hand: 0 },
            ],
          },
        ],
      },
    ];
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText(/Lid 0\/2/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Parts' }));
    const lid = await screen.findByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
    await user.click(within(lid).getByRole('radio', { name: '1' }));
    // Each change replans: nothing is sent until Apply.
    await new Promise((resolve) => setTimeout(resolve, 600));
    expect(accepted).toEqual([]);
    // The bases there count as had too; the lid is what changed.
    expect(within(screen.getByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' })).getByRole('radio', { name: '2' })).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() =>
      expect(accepted).toEqual([
        {
          id: 5001,
          body: {
            products: [
              {
                product_id: 4,
                units: 2,
                have: [
                  { part_id: 41, pieces: 1 },
                  { part_id: 42, pieces: 2 },
                ],
                had: [{ part_id: 42, pieces: 2 }],
              },
            ],
          },
        },
      ]),
    );
    // Taking it out of production asks first.
    await user.click(screen.getByRole('button', { name: 'Withdraw from production' }));
    expect(await screen.findByText('Withdraw order nick_5001?')).toBeInTheDocument();
    const buttons = screen.getAllByRole('button', { name: 'Withdraw from production' });
    await user.click(buttons[buttons.length - 1]);
    await waitFor(() => expect(skipped).toEqual([5001]));
  });

  it('an order whose print left the queue says so and is sent again', async () => {
    const progress = {
      product_id: 4,
      product_order_id: 9,
      status: 'open',
      units: 1,
      units_ready: 0,
      estimated_ready_at: null,
      parts: [
        { part_id: 41, name: 'Lid', ready: 0, needed: 1, on_hand: 0, missing: 1 },
        { part_id: 42, name: 'Base', ready: 0, needed: 1, on_hand: 0, missing: 0 },
      ],
    };
    orders = [{ ...ORDER, state: 'accepted', progress: [progress] }];
    const requeued: number[] = [];
    server.use(
      http.post('/api/v1/base-sync/orders/:id/requeue', ({ params }) => {
        requeued.push(Number(params.id));
        const parts = progress.parts.map((part) => ({ ...part, missing: 0 }));
        return HttpResponse.json({ ...orders[0], progress: [{ ...progress, parts }] });
      }),
    );
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('Not in the queue: Lid ×1')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Send again' }));
    await waitFor(() => expect(requeued).toEqual([5001]));
    expect(await screen.findByText('Its prints are back in the queue.')).toBeInTheDocument();
  });

  it('an order with every print in the queue offers no Send again', async () => {
    orders = [
      {
        ...ORDER,
        state: 'accepted',
        progress: [
          {
            product_id: 4,
            product_order_id: 9,
            status: 'open',
            units: 1,
            units_ready: 0,
            estimated_ready_at: null,
            parts: [{ part_id: 41, name: 'Lid', ready: 0, needed: 1, on_hand: 0, missing: 0 }],
          },
        ],
      },
    ];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText(/Lid 0\/1/)).toBeInTheDocument();
    expect(screen.queryByText(/Not in the queue/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Send again' })).not.toBeInTheDocument();
  });

  it('withdrawing says first what leaves the queue and what goes to stock, then can be undone', async () => {
    orders = [{ ...ORDER, state: 'accepted' }];
    preview = {
      removed: [
        {
          queue_item_id: 31,
          filename: 'lid_x2.gcode.3mf',
          printer_name: 'P1S-A',
          pieces: [{ part_id: 41, name: 'Lid', pieces: 2 }],
        },
      ],
      added: [
        {
          queue_item_id: 40,
          filename: 'lid_x1.gcode.3mf',
          printer_name: 'P1S-A',
          pieces: [{ part_id: 41, name: 'Lid', pieces: 1 }],
        },
      ],
      printing: [
        {
          queue_item_id: 30,
          filename: 'base_x2.gcode.3mf',
          printer_name: 'P1S-B',
          pieces: [{ part_id: 42, name: 'Base', pieces: 2 }],
        },
      ],
      to_stock: [{ part_id: 42, name: 'Base', pieces: 1 }],
      done: [],
    };
    const accepts = accepted;
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    await user.click(screen.getByRole('button', { name: 'Withdraw from production' }));
    const dialog = await screen.findByRole('dialog', { name: 'Withdraw order nick_5001?' });
    expect(await within(dialog).findByText('lid_x2')).toBeInTheDocument();
    expect(within(dialog).getByText('Leave the queue')).toBeInTheDocument();
    expect(within(dialog).getByText('lid_x1')).toBeInTheDocument();
    expect(within(dialog).getByText('base_x2')).toBeInTheDocument();
    expect(within(dialog).getByText('Into stock, for no order: Base ×1')).toBeInTheDocument();
    expect(within(dialog).queryByRole('checkbox')).toBeNull();
    await user.click(within(dialog).getByRole('button', { name: 'Withdraw from production' }));
    await waitFor(() => expect(skipped).toEqual([5001]));
    expect(skipBodies).toEqual([{ return_done: false }]);
    // Undo sends it again as it was.
    await user.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(accepts).toEqual([{ id: 5001, body: null }]));
    expect(await screen.findByText('The order is back in production.')).toBeInTheDocument();
  });

  it('withdrawing a ready order asks whether its boxes go back to stock', async () => {
    orders = [{ ...ORDER, state: 'accepted', ready: true }];
    preview = {
      ...NO_CHANGE,
      to_stock: [{ part_id: 41, name: 'Lid', pieces: 2 }],
      done: [{ product_id: 4, name: '9mm 100 Black', units: 2 }],
    };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    await user.click(screen.getByRole('button', { name: 'Withdraw from production' }));
    const dialog = await screen.findByRole('dialog', { name: 'Withdraw order nick_5001?' });
    const box = await within(dialog).findByRole('checkbox', { name: /Put what is done for it back in stock: 2× 9mm 100 Black/ });
    expect(box).toBeChecked();
    expect(previews).toEqual([{ return_done: true }]);
    // Unticked: asked again without (the boxes then stay with it), and withdrawn without.
    preview = { ...preview, to_stock: [] };
    await user.click(box);
    await waitFor(() => expect(previews).toEqual([{ return_done: true }, { return_done: false }]));
    await waitFor(() => expect(within(dialog).queryByText(/Into stock/)).toBeNull());
    expect(within(dialog).getByRole('checkbox')).not.toBeChecked();
    await user.click(within(dialog).getByRole('button', { name: 'Withdraw from production' }));
    await waitFor(() => expect(skipBodies).toEqual([{ return_done: false }]));
  });

  it('a failed load says so and can try again', async () => {
    server.use(http.get('/api/v1/base-sync/orders', () => HttpResponse.json({ detail: 'boom' }, { status: 500 })));
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('Could not load the orders.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('maps an unmapped SKU to a product or marks it not printed', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    const select = await screen.findByLabelText('Product for SKU-STICKER-W');
    await waitFor(() => expect(within(select).getAllByRole('option')).toHaveLength(2));
    await user.selectOptions(select, '4');
    await user.click(screen.getByRole('button', { name: 'Map' }));
    await user.click(screen.getByRole('button', { name: 'Not printed' }));
    await waitFor(() =>
      expect(mapped).toEqual([
        { sku: 'SKU-STICKER-W', body: { product_id: 4, units: 1 } },
        { sku: 'SKU-STICKER-W', body: { product_id: null, units: 1 } },
      ]),
    );
  });

  it('holds a line with no product in the parts like a product, and Apply makes the order ready', async () => {
    const handmade = { ...ORDER.lines[1], sku: 'SKU-HANDMADE', key: 'sku-handmade', name: 'Handmade insert' };
    orders = [{ ...ORDER, state: 'accepted', lines: [handmade] }];
    acceptReply = { ...orders[0], lines: [{ ...handmade, have: 1 }], ready: true };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    // In production, the line keeps the order from ready until all of it is had.
    expect(await screen.findByText('Waiting for "I have" in Parts: 1× Handmade insert')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Parts' }));
    const whole = await screen.findByRole('radiogroup', { name: 'Finished Handmade insert on hand' });
    // Bambuddy prints none of it.
    expect(screen.getByText('Handmade insert: Bambuddy prints none')).toBeInTheDocument();
    await user.click(within(whole).getByRole('radio', { name: '1' }));
    expect(screen.getByText('You have the finished product – nothing to print.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { lines: [{ key: 'sku-handmade', have: 1 }] } }]));
    expect(await screen.findByText('The order is ready.')).toBeInTheDocument();
  });

  it('a waiting order keeps a line with no product in its draft, next to the products', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    const stickers = await screen.findByRole('radiogroup', { name: 'Finished Stickers white on hand' });
    await user.click(within(stickers).getByRole('radio', { name: '1' }));
    await waitFor(() => expect(drafts).toEqual([{ id: 5001, body: { lines: [{ key: 'sku-sticker-w', have: 1 }] } }]));
    expect(accepted).toEqual([]);
  });

  it('sends a waiting order whose draft has every line as ready, not to print', async () => {
    orders = [
      {
        ...ORDER,
        lines: [ORDER.lines[1]],
        draft: { held: {}, on_hand: {}, lines: { 'sku-sticker-w': 1 }, nothing_to_print: true },
      },
    ];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('Have everything – nothing to print')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Mark as ready' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Print' })).not.toBeInTheDocument();
  });

  it('saves the connection settings with the chosen statuses', async () => {
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Base settings' }));
    expect(await screen.findByRole('checkbox', { name: 'Przyjęte do realizacji' })).toBeChecked();
    await user.click(screen.getByRole('checkbox', { name: 'DZIŚ' }));
    await user.click(screen.getByRole('checkbox', { name: 'Jutro' }));
    await user.click(screen.getByLabelText(/Send new orders to production at once/));
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({
      status_ids: [100001, 100011, 100012],
      cancel_status_id: 100002,
      auto_accept: true,
      enabled: true,
    });
    expect(saved[0]).not.toHaveProperty('api_token');
    // No date stored and none entered: every order Base returns.
    expect(saved[0]).toMatchObject({ clear_since: true });
  });

  it('leaves out a status that is unticked', async () => {
    settings = { ...SETTINGS, status_ids: [100001, 100011] };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Base settings' }));
    await user.click(await screen.findByRole('checkbox', { name: 'Przyjęte do realizacji' }));
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({ status_ids: [100011] });
  });

  it('starts a new setup from now on', async () => {
    settings = { ...SETTINGS, status_ids: [], cancel_status_id: null, enabled: false };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Base settings' }));
    await user.click(await screen.findByRole('checkbox', { name: 'Przyjęte do realizacji' }));
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(saved).toHaveLength(1));
    const body = saved[0] as { since?: string; clear_since?: boolean };
    expect(body.clear_since).toBeUndefined();
    expect(Math.abs(Date.now() - new Date(body.since ?? 0).getTime())).toBeLessThan(120_000);
  });

  // Fork (UI fixes): what the parts panel saves, when, and what Print sends.
  describe('saving the parts', () => {
    const IN_PRODUCTION = {
      product_id: 4,
      product_order_id: 9,
      status: 'open',
      units: 2,
      units_ready: 0,
      estimated_ready_at: null,
      parts: [
        { part_id: 41, name: 'Lid', ready: 0, needed: 2, on_hand: 0, missing: 0 },
        { part_id: 42, name: 'Base', ready: 0, needed: 2, on_hand: 0, missing: 0 },
      ],
    };

    it('sends one draft save at a time, and only the latest choice after it', async () => {
      let release: () => void = () => {};
      let open = 0;
      let most = 0;
      server.use(
        http.post('/api/v1/base-sync/orders/:id/draft', async ({ params, request }) => {
          drafts.push({ id: Number(params.id), body: await request.json() });
          open += 1;
          most = Math.max(most, open);
          if (drafts.length === 1) await new Promise<void>((resolve) => (release = resolve));
          open -= 1;
          return HttpResponse.json(ORDER);
        }),
      );
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const base = await screen.findByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
      await user.click(within(base).getByRole('radio', { name: '1' }));
      await waitFor(() => expect(drafts).toHaveLength(1));
      // While the first save is under way: two more changes.
      const lid = screen.getByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      await user.click(within(lid).getByRole('radio', { name: '1' }));
      await user.click(within(lid).getByRole('radio', { name: '2' }));
      await new Promise((resolve) => setTimeout(resolve, 600));
      expect(drafts).toHaveLength(1);
      release();
      await waitFor(() => expect(drafts).toHaveLength(2));
      expect(drafts[1].body).toEqual({
        products: [
          {
            product_id: 4,
            units: 2,
            have: [
              { part_id: 41, pieces: 2 },
              { part_id: 42, pieces: 1 },
            ],
          },
        ],
      });
      expect(most).toBe(1);
    });

    it('Print right after a change sends that change, not the old draft', async () => {
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const base = await screen.findByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
      await user.click(within(base).getByRole('radio', { name: '2' }));
      // Before the draft is saved: the row's own Print.
      await user.click(screen.getAllByRole('button', { name: 'Print' })[0]);
      await waitFor(() =>
        expect(accepted).toEqual([
          {
            id: 5001,
            body: {
              products: [{ product_id: 4, units: 2, have: [{ part_id: 42, pieces: 2 }] }],
              // Every card goes with it, a line with nothing had too (it is what is on screen).
              lines: [{ key: 'sku-sticker-w', have: 0 }],
              hold: true,
            },
          },
        ]),
      );
      expect(drafts).toEqual([]);
    });

    it('Undo after Apply goes back through the API, even with the panel closed', async () => {
      orders = [{ ...ORDER, state: 'accepted', progress: [IN_PRODUCTION] }];
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const lid = await screen.findByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      await user.click(within(lid).getByRole('radio', { name: '1' }));
      await user.click(screen.getByRole('button', { name: 'Apply' }));
      await waitFor(() => expect(accepted).toHaveLength(1));
      const undo = await screen.findByRole('button', { name: 'Undo' });
      // Closed before Undo: it still sends the choice from before.
      await user.click(screen.getByRole('button', { name: 'Parts' }));
      await user.click(undo);
      await waitFor(() => expect(accepted).toHaveLength(2));
      expect(accepted[0]).toEqual({
        id: 5001,
        body: { products: [{ product_id: 4, units: 2, have: [{ part_id: 41, pieces: 1 }], had: [] }] },
      });
      // Only the difference goes back: what printed meanwhile is not given up.
      expect(accepted[1]).toEqual({
        id: 5001,
        body: { products: [{ product_id: 4, units: 2, have: [], had: [{ part_id: 41, pieces: 1 }] }] },
      });
    });

    it('one Apply under all the products sends every change at once and goes until the next change', async () => {
      const HOLDER = {
        ...PRODUCT,
        id: 6,
        name: 'Holder 9x19',
        parts: [{ id: 61, name: 'Tray', quantity: 1, matched: true, finish_minutes: 0 }],
        stock: [],
      };
      server.use(
        http.get('/api/v1/products/:id', ({ params }) => HttpResponse.json(Number(params.id) === 6 ? HOLDER : PRODUCT)),
      );
      orders = [
        {
          ...ORDER,
          state: 'accepted',
          lines: [
            LINE,
            {
              ...LINE,
              sku: 'SKU-HOLDER',
              key: 'sku-holder',
              name: 'Holder',
              quantity: 1,
              product_id: 6,
              product_name: 'Holder 9x19',
            },
          ],
          progress: [IN_PRODUCTION],
        },
      ];
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const box = await screen.findByRole('radiogroup', { name: 'Finished 9mm 100 Black on hand' });
      const holder = await screen.findByRole('radiogroup', { name: 'Finished Holder 9x19 on hand' });
      await user.click(within(box).getByRole('radio', { name: '1' }));
      await user.click(within(holder).getByRole('radio', { name: '1' }));
      expect(screen.getAllByRole('button', { name: 'Apply' })).toHaveLength(1);

      await user.click(screen.getByRole('button', { name: 'Apply' }));
      await waitFor(() => expect(accepted).toHaveLength(1));
      expect(accepted[0]).toEqual({
        id: 5001,
        body: {
          products: [
            { product_id: 4, units: 1, have: [], had: [] },
            { product_id: 6, units: 0, have: [], had: [] },
          ],
        },
      });
      // Done at once, though the list still holds the old order: nothing to press again.
      expect(await screen.findByText('Applied')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();

      // Changed again in the same panel: Apply comes back.
      await user.click(within(holder).getByRole('radio', { name: '0' }));
      expect(screen.getByRole('button', { name: 'Apply' })).toBeInTheDocument();
      expect(screen.queryByText('Applied')).not.toBeInTheDocument();
      // ...and goes when it is back to what was applied.
      await user.click(within(holder).getByRole('radio', { name: '1' }));
      expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();

      // One Undo takes back both products in one call.
      await user.click(screen.getByRole('button', { name: 'Undo' }));
      await waitFor(() => expect(accepted).toHaveLength(2));
      expect(accepted[1]).toEqual({
        id: 5001,
        body: {
          products: [
            { product_id: 4, units: 2, have: [], had: [] },
            { product_id: 6, units: 1, have: [], had: [] },
          ],
        },
      });
      expect(within(box).getByRole('radio', { name: '0' })).toBeChecked();
      expect(within(holder).getByRole('radio', { name: '0' })).toBeChecked();
      expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();
    });

    it('in production all that counts is "I have", and it can go down to nothing', async () => {
      // A base printed for it (or taken from stock before) and a lid marked: both count, both can be lowered.
      const counted = {
        ...IN_PRODUCTION,
        parts: [
          { ...IN_PRODUCTION.parts[0], ready: 1, on_hand: 1 },
          { ...IN_PRODUCTION.parts[1], ready: 2 },
        ],
      };
      orders = [{ ...ORDER, state: 'accepted', on_hand: { '41': 1 }, progress: [counted] }];
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const base = await screen.findByRole('radiogroup', { name: 'Base of 9mm 100 Black on hand' });
      const lid = screen.getByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      expect(within(base).getByRole('radio', { name: '2' })).toBeChecked();
      expect(within(lid).getByRole('radio', { name: '1' })).toBeChecked();
      expect(screen.getByText('Base: 0 to print')).toBeInTheDocument();
      await user.click(within(base).getByRole('radio', { name: '0' }));
      expect(screen.getByText('Base: 2 to print')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Apply' }));
      await waitFor(() => expect(accepted).toHaveLength(1));
      expect(accepted[0]).toEqual({
        id: 5001,
        body: {
          products: [
            {
              product_id: 4,
              units: 2,
              have: [{ part_id: 41, pieces: 1 }],
              had: [
                { part_id: 41, pieces: 1 },
                { part_id: 42, pieces: 2 },
              ],
            },
          ],
        },
      });
    });

    it('parts printed for it show as the finished product, and taking it back and marking it again changes nothing', async () => {
      const printed = {
        ...IN_PRODUCTION,
        parts: IN_PRODUCTION.parts.map((part) => ({ ...part, ready: 2 })),
      };
      orders = [{ ...ORDER, state: 'accepted', progress: [printed] }];
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const whole = await screen.findByRole('radiogroup', { name: 'Finished 9mm 100 Black on hand' });
      expect(within(whole).getByRole('radio', { name: '2' })).toBeChecked();
      expect(screen.getByText('9mm 100 Black: 0 to print')).toBeInTheDocument();
      await user.click(within(whole).getByRole('radio', { name: '0' }));
      expect(screen.getByText('Lid: 2 to print')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Apply' })).toBeInTheDocument();
      // Back up: the printed parts again, not finished products from elsewhere.
      await user.click(within(whole).getByRole('radio', { name: '2' }));
      expect(screen.getByText('Lid: 0 to print')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();
    });

    it('offers pieces on the shelf and takes them only when asked', async () => {
      orders = [{ ...ORDER, state: 'accepted', shelf: { '41': 3 }, progress: [IN_PRODUCTION] }];
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const lid = await screen.findByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      // On the shelf, not counted: two lids still to print, nothing to apply.
      expect(within(lid).getByRole('radio', { name: '0' })).toBeChecked();
      expect(screen.getByText('Lid: 2 to print')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();
      const use = screen.getByRole('button', { name: 'Use 2 from the shelf for Lid' });
      expect(use).toHaveTextContent('3 on the shelf');
      await user.click(use);
      expect(within(lid).getByRole('radio', { name: '2' })).toBeChecked();
      expect(screen.getByText('Lid: 0 to print')).toBeInTheDocument();
      // Nothing left to print of the lid: nothing offered any more.
      expect(screen.queryByRole('button', { name: /from the shelf/ })).not.toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Apply' }));
      await waitFor(() => expect(accepted).toHaveLength(1));
      expect(accepted[0]).toEqual({
        id: 5001,
        body: { products: [{ product_id: 4, units: 2, have: [{ part_id: 41, pieces: 2 }], had: [] }] },
      });
    });

    it('a failed Apply keeps the change and its Apply', async () => {
      orders = [{ ...ORDER, state: 'accepted', progress: [IN_PRODUCTION] }];
      server.use(
        http.post('/api/v1/base-sync/orders/:id/accept', () =>
          HttpResponse.json({ detail: 'The order is packed in Base' }, { status: 409 }),
        ),
      );
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      const lid = await screen.findByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      await user.click(within(lid).getByRole('radio', { name: '1' }));
      await user.click(screen.getByRole('button', { name: 'Apply' }));
      expect(await screen.findByText(/packed in Base/)).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled();
      expect(within(lid).getByRole('radio', { name: '1' })).toBeChecked();
      expect(screen.queryByText('Applied')).not.toBeInTheDocument();
    });

    it('follows a change in Base under an untouched panel, and asks under a changed one', async () => {
      orders = [{ ...ORDER, state: 'accepted', progress: [IN_PRODUCTION] }];
      server.use(
        http.post('/api/v1/base-sync/sync', () =>
          HttpResponse.json({ seen: 1, new: 0, updated: 1, cancelled: 0, replanned: [], unmapped: 0 }),
        ),
      );
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      await user.click(await screen.findByRole('button', { name: 'Parts' }));
      expect(await screen.findByText('9mm 100 Black: 2 to print')).toBeInTheDocument();

      // Untouched: three ordered now, three to print (no phantom "on the shelf").
      orders = [{ ...orders[0], lines: [{ ...LINE, quantity: 3 }, ORDER.lines[1]] }];
      await user.click(screen.getByRole('button', { name: 'Read now' }));
      expect(await screen.findByText('9mm 100 Black: 3 to print')).toBeInTheDocument();
      const whole = screen.getByRole('radiogroup', { name: 'Finished 9mm 100 Black on hand' });
      expect(within(whole).getByRole('radio', { name: '0' })).toBeChecked();

      // Changed and not applied: Base changes again, the panel says so and reloads on request.
      const lid = screen.getByRole('radiogroup', { name: 'Lid of 9mm 100 Black on hand' });
      await user.click(within(lid).getByRole('radio', { name: '1' }));
      orders = [{ ...orders[0], lines: [{ ...LINE, quantity: 4 }, ORDER.lines[1]] }];
      await user.click(screen.getByRole('button', { name: 'Read now' }));
      expect(await screen.findByText('The order changed meanwhile, in Base or as it printed.')).toBeInTheDocument();
      expect(screen.getByText('9mm 100 Black: 3 to print')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Reload' }));
      expect(screen.getByText('9mm 100 Black: 4 to print')).toBeInTheDocument();
      expect(screen.queryByText('The order changed meanwhile, in Base or as it printed.')).not.toBeInTheDocument();
      expect(accepted).toEqual([]);
    });
  });

  it('keeps an order busy until its own answer comes, whatever another order does', async () => {
    const other = { ...ORDER, order_id: 5003, label: 'nick_5003', buyer_login: 'nick_5003' };
    orders = [ORDER, other];
    let release: () => void = () => {};
    server.use(
      http.post('/api/v1/base-sync/orders/:id/accept', async ({ params }) => {
        accepted.push({ id: Number(params.id), body: null });
        await new Promise<void>((resolve) => (release = resolve));
        return HttpResponse.json({ ...ORDER, state: 'accepted', ready: true });
      }),
    );
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await screen.findByText('nick_5003');
    const rowOf = (id: number) => document.getElementById(`order-${id}`) as HTMLElement;
    await user.click(within(rowOf(5001)).getByRole('button', { name: 'Print' }));
    await waitFor(() => expect(within(rowOf(5001)).getByRole('button', { name: 'Print' })).toBeDisabled());
    // The other order is skipped meanwhile: the first one stays busy.
    await user.click(within(rowOf(5003)).getByRole('button', { name: 'Skip' }));
    await waitFor(() => expect(skipped).toEqual([5003]));
    expect(within(rowOf(5001)).getByRole('button', { name: 'Print' })).toBeDisabled();
    release();
    await waitFor(() => expect(within(rowOf(5001)).getByRole('button', { name: 'Print' })).not.toBeDisabled());
  });

  it('withdrawing waits for the preview before it can be confirmed', async () => {
    orders = [{ ...ORDER, state: 'accepted', ready: true }];
    let release: () => void = () => {};
    server.use(
      http.post('/api/v1/base-sync/orders/:id/skip/preview', async () => {
        await new Promise<void>((resolve) => (release = resolve));
        return HttpResponse.json({ ...NO_CHANGE, done: [{ product_id: 4, name: '9mm 100 Black', units: 2 }] });
      }),
    );
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    await user.click(screen.getByRole('button', { name: 'Withdraw from production' }));
    const dialog = await screen.findByRole('dialog', { name: 'Withdraw order nick_5001?' });
    const buttons = within(dialog).getAllByRole('button');
    expect(buttons[buttons.length - 1]).toBeDisabled();
    release();
    const box = await within(dialog).findByRole('checkbox');
    expect(box).toBeChecked();
    await user.click(within(dialog).getByRole('button', { name: 'Withdraw from production' }));
    await waitFor(() => expect(skipBodies).toEqual([{ return_done: true }]));
  });

  it('a failed preview withdraws without one, keeping the default choice', async () => {
    orders = [{ ...ORDER, state: 'accepted', ready: true }];
    server.use(
      http.post('/api/v1/base-sync/orders/:id/skip/preview', () => HttpResponse.json({ detail: 'x' }, { status: 500 })),
    );
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Parts' }));
    await user.click(screen.getByRole('button', { name: 'Withdraw from production' }));
    const dialog = await screen.findByRole('dialog', { name: 'Withdraw order nick_5001?' });
    await user.click(await within(dialog).findByRole('button', { name: 'Withdraw without a preview' }));
    await waitFor(() => expect(skipBodies).toEqual([{ return_done: true }]));
  });

  it('marks an order expected after its ship-by date and counts it in its section', async () => {
    orders = [
      {
        ...ORDER,
        state: 'accepted',
        ship_by: at(0, 23),
        progress: [
          {
            product_id: 4,
            product_order_id: 9,
            status: 'open',
            units: 2,
            units_ready: 0,
            estimated_ready_at: at(1, 10),
            parts: [{ part_id: 41, name: 'Lid', ready: 0, needed: 2, on_hand: 0, missing: 0 }],
          },
        ],
      },
    ];
    localStorage.setItem('baseOrders.filter', 'accepted');
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByRole('heading', { name: 'Today · 1 · 1 late' })).toBeInTheDocument();
    expect(screen.getAllByText('late').length).toBeGreaterThan(0);
  });

  it('says why an order in production has no estimate', async () => {
    orders = [
      {
        ...ORDER,
        state: 'accepted',
        progress: [
          {
            product_id: 4,
            product_order_id: 9,
            status: 'open',
            units: 2,
            units_ready: 0,
            estimated_ready_at: null,
            no_estimate_reason: 'no_printer',
            parts: [{ part_id: 41, name: 'Lid', ready: 0, needed: 2, on_hand: 0, missing: 0 }],
          },
        ],
      },
    ];
    render(<BaseOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('no estimate: no printer can take its plates now')).toBeInTheDocument();
  });

  describe('sending an order line by line', () => {
    const NEW_LINE = {
      ...LINE,
      sku: 'SKU-NEW',
      name: 'New box',
      quantity: 1,
      product_id: 5,
      product_name: 'New box',
      has_thumbnail: false,
      key: 'sku-new',
      sliced: false,
    };
    // The box prints, the new one is not sent yet: the order waits with the others.
    const PARTIAL: BaseOrder = {
      ...ORDER,
      state: 'accepted',
      partial: true,
      lines: [{ ...LINE, started: true, sliced: true }, { ...NEW_LINE, started: false }],
      product_orders: [{ id: 9, product_id: 4, quantity: 2, status: 'open' }],
      progress: [
        {
          product_id: 4,
          product_order_id: 9,
          status: 'open',
          units: 2,
          units_ready: 0,
          estimated_ready_at: at(1, 10),
          parts: [{ part_id: 41, name: 'Lid', ready: 0, needed: 2, on_hand: 0, missing: 0 }],
        },
      ],
      stages: [
        {
          product_id: 4,
          stage: 'printing',
          printer_name: 'P1S-A',
          until: at(0, 23),
          starts_at: null,
          plates_printing: 1,
          plates_planned: 1,
        },
      ],
    };
    let stops: { id: number; body: unknown }[];

    beforeEach(() => {
      stops = [];
      server.use(
        http.post('/api/v1/base-sync/orders/:id/stop', async ({ params, request }) => {
          stops.push({ id: Number(params.id), body: await request.json() });
          return HttpResponse.json(PARTIAL);
        }),
      );
    });

    it('sends one line of a waiting order alone, sliced or not, once its Print is confirmed', async () => {
      orders = [{ ...ORDER, lines: [{ ...LINE, sliced: true }, NEW_LINE] }];
      acceptReply = { ...orders[0], awaiting_confirm: true };
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      // Not sliced yet: said on its line, and it can be sent all the same.
      expect(await screen.findByText('not sliced')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Print only New box' }));
      await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { start: ['sku-new'], hold: true } }]));
      const dialog = await screen.findByRole('dialog', { name: 'Planned plates' });
      await user.click(within(dialog).getByRole('button', { name: 'Confirm print' }));
      await waitFor(() => expect(confirms).toEqual([5001]));
      expect(resets).toEqual([]);
    });

    it('a single line to print has no button of its own', async () => {
      orders = [{ ...ORDER, lines: [LINE] }];
      render(<BaseOrdersView hasPermission={allowAll} />);
      expect(await screen.findByRole('button', { name: 'Print' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /^Print only/ })).not.toBeInTheDocument();
    });

    it('an order sent in part says where each product stands and sends the rest', async () => {
      orders = [PARTIAL];
      acceptReply = { ...PARTIAL, awaiting_confirm: true };
      const user = userEvent.setup();
      render(<BaseOrdersView hasPermission={allowAll} />);
      expect(await screen.findByText('in production 1 of 2')).toBeInTheDocument();
      // The same colour as one sent whole, and its badge says where it prints.
      expect(document.getElementById('order-5001')).toHaveAttribute('data-production', 'printing');
      expect(screen.getByText('Printing on P1S-A')).toBeInTheDocument();
      expect(screen.getByText(/printing on P1S-A/)).toBeInTheDocument();
      expect(screen.getByText(/ready around/)).toBeInTheDocument();
      expect(screen.getByText('not sent to print')).toBeInTheDocument();
      // The line sent prints: no button of its own; the other has one, and the rest goes in one tap.
      expect(screen.queryByRole('button', { name: 'Print only 9mm 100 Black' })).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Print only New box' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Print' })).not.toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Print the remaining' }));
      await waitFor(() => expect(accepted).toEqual([{ id: 5001, body: { start_rest: true, hold: true } }]));
      // Cancelled, only this Print is taken back: the line sent before goes on printing.
      const dialog = await screen.findByRole('dialog', { name: 'Planned plates' });
      await user.click(within(dialog).getByRole('button', { name: 'Close' }));
      await waitFor(() => expect(cancels).toEqual([5001]));
      expect(stops).toEqual([]);
      expect(resets).toEqual([]);
    });

    it('a planned, printed or not yet sliced product says so on its line', async () => {
      orders = [
        {
          ...PARTIAL,
          partial: false,
          lines: [
            { ...LINE, started: true, sliced: true },
            { ...NEW_LINE, started: true },
            { ...NEW_LINE, sku: 'SKU-C', key: 'sku-c', product_id: 6, product_name: 'Crate', started: true, sliced: true },
          ],
          stages: [
            { product_id: 4, stage: 'planned', printer_name: 'H2S', until: null, starts_at: at(0, 23), plates_printing: 0, plates_planned: 2 },
            { product_id: 5, stage: 'unsliced', printer_name: null, until: null, starts_at: null, plates_printing: 0, plates_planned: 0 },
            { product_id: 6, stage: 'done', printer_name: null, until: null, starts_at: null, plates_printing: 0, plates_planned: 0 },
          ],
        },
      ];
      localStorage.setItem('baseOrders.filter', 'accepted');
      render(<BaseOrdersView hasPermission={allowAll} />);
      expect(await screen.findByText(/planned on H2S/)).toBeInTheDocument();
      expect(screen.getByText('not sliced – prints once it has plates')).toBeInTheDocument();
      expect(screen.getByText('printed')).toBeInTheDocument();
      expect(screen.queryByText(/in production \d of/)).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /^Print only/ })).not.toBeInTheDocument();
    });
  });

  it('names the other products a sent order replanned', async () => {
    acceptReply = { ...ORDER, state: 'accepted', ready: true, also_replanned: [{ product_id: 7, name: 'Clip', created: 1, replaced: 1 }] };
    const user = userEvent.setup();
    render(<BaseOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'Print' }));
    expect(await screen.findByText('The order is ready. Also replanned: Clip.')).toBeInTheDocument();
  });
});
