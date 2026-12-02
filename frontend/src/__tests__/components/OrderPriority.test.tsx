/**
 * Fork (orders): priority orders. A switch marks an order priority (its plates go to the front
 * of the print queue): on a Base order's row, in the plates dialog that opens when it is sent
 * to print, on an order entered by hand and when one is created. Priority orders are listed first.
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { OrderLabelChip } from '../../components/OrderLabelChip';
import { ManualOrdersView } from '../../components/products/ManualOrdersView';
import { OrderPlatesModal } from '../../components/products/OrderPlatesModal';
import { OrderRow } from '../../components/products/OrderRow';
import { SECTION_ORDER, sectionOf, urgentFirst } from '../../utils/baseOrders';
import type { BaseOrder, ManualOrder, ProductOrderTag } from '../../api/client';

const ORDER = {
  order_id: 5002,
  number: '1002',
  label: '#1002',
  buyer_login: null,
  source: 'shop',
  source_kind: 'shop',
  source_name: 'Shop',
  date_confirmed: '2026-11-30T08:00:00Z',
  ship_by: null,
  state: 'new',
  in_status: true,
  lines: [
    {
      sku: 'SKU-TAG',
      name: 'Tag',
      quantity: 1,
      attributes: '',
      mapping: 'product',
      product_id: 4,
      product_name: 'Tag',
      units: 1,
      has_thumbnail: false,
      thumbnail_version: null,
      key: 'SKU-TAG',
      have: 0,
    },
  ],
  product_orders: [],
  ready: false,
  held: {},
  on_hand: {},
  draft: null,
  progress: [],
  priority: false,
} as BaseOrder;

const MANUAL: ManualOrder = {
  id: 23,
  label: '#23',
  product_id: 4,
  product_name: '9mm box',
  has_thumbnail: false,
  thumbnail_version: null,
  quantity: 5,
  due_date: null,
  notes: null,
  status: 'open',
  created_at: '2026-11-28T08:00:00Z',
  completed_at: null,
  units_ready: 0,
  parts: [],
  estimated_ready_at: null,
  no_estimate_reason: null,
  plates: 0,
  printing_on: [],
  priority: true,
};

const PLAN = {
  product: { id: 4, name: '9mm box', parts: [], plates: [{ id: 1 }], skus: [], orders: [], jobs: [], stock: [], unplanned: [] },
  planned_jobs: 1,
  created: 0,
  kept: 1,
  replaced: 0,
  ready_at: {},
  finish_at: null,
  short: [],
  extra: [],
  skipped_plates: [],
};

let puts: { url: string; body: unknown }[];
let posted: unknown[];
let failPut: boolean;

beforeEach(() => {
  puts = [];
  posted = [];
  failPut = false;
  window.history.replaceState({}, '', '/orders');
  server.use(
    http.put('/api/v1/base-sync/orders/:id/priority', async ({ params, request }) => {
      const body = (await request.json()) as { priority: boolean };
      puts.push({ url: `/base-sync/orders/${params.id}/priority`, body });
      if (failPut) return HttpResponse.json({ detail: 'The order was cancelled in Base' }, { status: 409 });
      return HttpResponse.json({ ...ORDER, priority: body.priority });
    }),
    http.put('/api/v1/products/orders/:id/priority', async ({ params, request }) => {
      puts.push({ url: `/products/orders/${params.id}/priority`, body: await request.json() });
      return HttpResponse.json(PLAN);
    }),
    http.get('/api/v1/base-sync/orders/:id/plates', () => HttpResponse.json([])),
    http.get('/api/v1/products/orders/:id/plates', () => HttpResponse.json([])),
    http.get('/api/v1/products/orders', () => HttpResponse.json([MANUAL])),
    http.get('/api/v1/products/', () => HttpResponse.json([PLAN.product])),
    http.post('/api/v1/products/:id/orders', async ({ request }) => {
      posted.push(await request.json());
      return HttpResponse.json(PLAN);
    }),
  );
});

const noop = () => {};

/** The "Priority" badges: the word outside a switch. */
const badges = () => screen.queryAllByText('Priority').filter((el) => !el.closest('[role="switch"]'));

function renderRow(order: BaseOrder) {
  return render(
    <OrderRow
      order={order}
      expanded={false}
      onToggle={noop}
      canAct
      showState={false}
      partNames={new Map()}
      busy={false}
      onPrint={noop}
      onStartLines={noop}
      onStartRest={noop}
      onSkip={noop}
      onRestore={noop}
      onWithdraw={noop}
      onRequeue={noop}
      onPlates={noop}
    />,
  );
}

describe('priority orders in the list', () => {
  it('come first, before the Allegro sections, waiting or in production', () => {
    expect(SECTION_ORDER[0]).toBe('priority');
    const today = new Date().toISOString();
    expect(sectionOf({ ...ORDER, priority: true })).toBe('priority');
    expect(sectionOf({ ...ORDER, source_kind: 'allegro', ship_by: today, state: 'accepted', priority: true })).toBe(
      'priority',
    );
    expect(sectionOf(ORDER)).toBe('shop');
  });

  it("put a job's priority order first among the orders it prints for", () => {
    const tag = (id: number, extra: Partial<ProductOrderTag>): ProductOrderTag => ({
      product_order_id: id,
      label: `#${id}`,
      title: '',
      base_order_id: null,
      source_kind: null,
      ship_by: null,
      due: null,
      ...extra,
    });
    const orders = [tag(1, { ship_by: new Date().toISOString() }), tag(2, { priority: true })];
    expect(urgentFirst({ orders, for_stock: false }).map((t) => t.product_order_id)).toEqual([2, 1]);
  });
});

describe('the priority switch on a Base order', () => {
  it('marks a waiting order priority from its row', async () => {
    const user = userEvent.setup();
    renderRow(ORDER);
    const toggle = screen.getByRole('switch', { name: 'Priority for order #1002' });
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    // No badge until it is priority.
    expect(badges()).toHaveLength(0);
    await user.click(toggle);
    await waitFor(() => expect(puts).toEqual([{ url: '/base-sync/orders/5002/priority', body: { priority: true } }]));
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(await screen.findByText(/goes to the front of the print queue/)).toBeInTheDocument();
  });

  it('shows the badge on a priority order and takes it off', async () => {
    const user = userEvent.setup();
    renderRow({ ...ORDER, state: 'accepted', priority: true });
    expect(badges()).toHaveLength(1);
    const toggle = screen.getByRole('switch', { name: 'Priority for order #1002' });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    await user.click(toggle);
    await waitFor(() => expect(puts[0]?.body).toEqual({ priority: false }));
    expect(toggle).toHaveAttribute('aria-checked', 'false');
  });

  it('goes back when the save fails', async () => {
    const user = userEvent.setup();
    failPut = true;
    renderRow(ORDER);
    const toggle = screen.getByRole('switch', { name: 'Priority for order #1002' });
    await user.click(toggle);
    await waitFor(() => expect(puts).toHaveLength(1));
    await waitFor(() => expect(toggle).toHaveAttribute('aria-checked', 'false'));
  });

  it('is at the top of the plates dialog that opens when the order is sent to print', async () => {
    const user = userEvent.setup();
    render(<OrderPlatesModal order={{ ...ORDER, state: 'accepted' }} canAct onClose={noop} />);
    const dialog = await screen.findByRole('dialog');
    const toggle = within(dialog).getByRole('switch', { name: 'Priority for order #1002' });
    expect(within(toggle).getByText('to the front of the print queue')).toBeInTheDocument();
    await user.click(toggle);
    await waitFor(() => expect(puts).toEqual([{ url: '/base-sync/orders/5002/priority', body: { priority: true } }]));
    expect(toggle).toHaveAttribute('aria-checked', 'true');
  });

  it('is not offered without the permission', async () => {
    render(<OrderPlatesModal order={{ ...ORDER, state: 'accepted' }} canAct={false} onClose={noop} />);
    await screen.findByRole('dialog');
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
  });
});

describe('the order a queued print is for', () => {
  it('leads with a priority order, marked with a flame', async () => {
    const tag = (extra: Partial<ProductOrderTag>): ProductOrderTag => ({
      product_order_id: 1,
      label: 'nick_a',
      title: 'Base 52054001 · Allegro Shop A',
      base_order_id: 52054001,
      source_kind: 'allegro',
      ship_by: '2099-01-02T22:59:59Z',
      due: null,
      ...extra,
    });
    server.use(
      http.get('/api/v1/products/order-tags', () =>
        HttpResponse.json({
          items: {
            '10': {
              orders: [tag({}), tag({ product_order_id: 2, label: '#1244', source_kind: 'shop', ship_by: null, priority: true })],
              for_stock: false,
            },
          },
          printers: {},
        }),
      ),
    );
    render(<OrderLabelChip itemId={10} />);
    const chip = await screen.findByRole('button', { name: 'Priority #1244 +1' });
    expect(within(chip).getByRole('img', { name: 'Priority' })).toBeInTheDocument();
  });
});

describe('the priority switch on an order entered by hand', () => {
  it('shows the badge and takes priority off', async () => {
    const user = userEvent.setup();
    render(<ManualOrdersView hasPermission={() => true} />);
    const toggle = await screen.findByRole('switch', { name: 'Priority for order #23' });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(badges()).toHaveLength(1);
    await user.click(toggle);
    await waitFor(() => expect(puts).toEqual([{ url: '/products/orders/23/priority', body: { priority: false } }]));
  });

  it('can be priority from the start', async () => {
    const user = userEvent.setup();
    render(<ManualOrdersView hasPermission={() => true} />);
    await user.click(await screen.findByRole('button', { name: 'New order' }));
    const dialog = await screen.findByRole('dialog');
    await user.selectOptions(within(dialog).getByRole('combobox'), '4');
    await user.click(within(dialog).getByRole('checkbox', { name: /Priority/ }));
    await user.click(within(dialog).getByRole('button', { name: 'Add and plan' }));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject({ quantity: 1, priority: true });
  });
});
