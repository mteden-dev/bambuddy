/**
 * Fork: the Orders page's tab of products printed for stock, the dialog
 * putting several in one order, and the queue's ways in (the "for stock" chip,
 * cancelling one of its prints).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { StockOrdersView } from '../../components/products/StockOrdersView';
import { StockJobCancelModal } from '../../components/products/StockJobCancelModal';
import { OrderLabelChip } from '../../components/OrderLabelChip';
import type { StockOrder, StockOrderLine } from '../../api/client';

const line = (over: Partial<StockOrderLine>): StockOrderLine => ({
  product_id: 4,
  product_name: 'AB-9x19.100.B',
  has_thumbnail: false,
  thumbnail_version: null,
  quantity: 150,
  units_ready: 37,
  parts: [
    { part_id: 1, name: 'Top', ready: 40, needed: 150 },
    { part_id: 2, name: 'Bottom', ready: 37, needed: 150 },
  ],
  printing: 2,
  waiting: 6,
  blocked: null,
  ...over,
});

const ORDER: StockOrder = {
  id: 3,
  name: 'Winter',
  status: 'open',
  created_at: '2027-01-01T08:00:00Z',
  completed_at: null,
  quantity: 200,
  units_ready: 37,
  lines: [line({}), line({ product_id: 5, product_name: 'AB-223.50.G', quantity: 50, units_ready: 0, parts: [], printing: 0, waiting: 0 })],
  printing_on: ['002', '006 BigBoy'],
};

const product = (id: number, name: string, plates = 1) => ({
  id,
  name,
  parts: [],
  plates: Array.from({ length: plates }, (_, i) => ({ id: i + 1 })),
  skus: [],
  open_orders: 0,
  open_units: 0,
});
const PRODUCTS = [product(4, 'AB-9x19.100.B'), product(5, 'AB-223.50.G'), product(6, 'AB-223.100.G'), product(7, 'AB-bare', 0)];

let sent: { method: string; url: string; body: unknown }[] = [];
let listed: StockOrder[] = [ORDER];

beforeEach(() => {
  sent = [];
  listed = [ORDER];
  window.history.replaceState({}, '', '/orders');
  const record = async (request: Request) => {
    const text = await request.text();
    sent.push({ method: request.method, url: new URL(request.url).pathname, body: text ? JSON.parse(text) : null });
  };
  server.use(
    http.get('/api/v1/stock-orders', ({ request }) =>
      HttpResponse.json(
        new URL(request.url).searchParams.get('state') === 'closed'
          ? [{ ...ORDER, id: 1, name: null, status: 'done', units_ready: 200, printing_on: [] }]
          : listed,
      ),
    ),
    http.get('/api/v1/products/', () => HttpResponse.json(PRODUCTS)),
    http.post('/api/v1/stock-orders', async ({ request }) => {
      await record(request);
      return HttpResponse.json(ORDER);
    }),
    http.put('/api/v1/stock-orders/3', async ({ request }) => {
      await record(request);
      return HttpResponse.json(ORDER);
    }),
    http.post('/api/v1/stock-orders/3/cancel', async ({ request }) => {
      await record(request);
      return HttpResponse.json({ ...ORDER, status: 'cancelled' });
    }),
    http.post('/api/v1/products/queue-items/9/cancel', async ({ request }) => {
      await record(request);
      return HttpResponse.json({ replanned: [], created: 0, kept: 0, stocked: [], withdrawn: [], withdrawn_base_orders: [], short: [] });
    }),
  );
});

describe('StockOrdersView', () => {
  it('says how far the order and each product is', async () => {
    render(<StockOrdersView hasPermission={() => true} />);
    expect(await screen.findByText('Winter')).toBeInTheDocument();
    expect(screen.getByText('37 of 200 printed')).toBeInTheDocument();
    expect(screen.getByText('37/150')).toBeInTheDocument();
    expect(screen.getByText('printing: 2 · in the queue: 6')).toBeInTheDocument();
    expect(screen.getByText('Top 40/150 · Bottom 37/150')).toBeInTheDocument();
    expect(screen.getByText('its turn comes later')).toBeInTheDocument();
    expect(screen.getByText(/002, 006 BigBoy/)).toBeInTheDocument();
  });

  it('says why a product gets no plates', async () => {
    listed = [{ ...ORDER, lines: [line({ blocked: 'failing' }), line({ product_id: 5, blocked: 'no_plates' })] }];
    render(<StockOrdersView hasPermission={() => true} />);
    expect(await screen.findByText(/keep failing/)).toBeInTheDocument();
    expect(screen.getByText(/no sliced plate/)).toBeInTheDocument();
  });

  it('puts several products in one order', async () => {
    const user = userEvent.setup();
    render(<StockOrdersView hasPermission={() => true} />);
    const open = await screen.findByRole('button', { name: 'Print for stock' });
    await waitFor(() => expect(open).toBeEnabled());
    await user.click(open);
    const dialog = await screen.findByRole('dialog');
    const add = within(dialog).getByRole('button', { name: 'Add to stock order' });
    expect(add).toBeDisabled();

    const search = within(dialog).getByRole('searchbox');
    // Every word counts, in any order; one without plates cannot be picked.
    await user.type(search, '100 223');
    expect(within(dialog).queryByRole('button', { name: 'AB-9x19.100.B' })).not.toBeInTheDocument();
    await user.keyboard('{Enter}');
    expect(search).toHaveValue('');
    expect(within(dialog).getByRole('button', { name: /AB-bare/ })).toBeDisabled();
    await user.click(within(dialog).getByRole('button', { name: 'AB-9x19.100.B' }));

    const quantity = within(dialog).getByRole('spinbutton', { name: 'How many of AB-9x19.100.B' });
    await user.clear(quantity);
    await user.type(quantity, '150');
    expect(within(dialog).getByText('160 in total')).toBeInTheDocument();
    await user.type(within(dialog).getByLabelText('Name (optional)'), ' Winter ');
    await user.click(add);

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      method: 'POST',
      url: '/api/v1/stock-orders',
      body: {
        name: 'Winter',
        lines: [
          { product_id: 6, quantity: 10 },
          { product_id: 4, quantity: 150 },
        ],
      },
    });
    expect(await screen.findByText('Stock order added. Plates in the queue: 6')).toBeInTheDocument();
  });

  it('changes and stops an open one', async () => {
    const user = userEvent.setup();
    render(<StockOrdersView hasPermission={() => true} />);
    await user.click(await screen.findByRole('button', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Remove AB-223.50.G' }));
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ method: 'PUT', body: { name: 'Winter', lines: [{ product_id: 4, quantity: 150 }] } });

    await user.click(screen.getByRole('button', { name: 'Stop printing' }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Stop printing' }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1].url).toBe('/api/v1/stock-orders/3/cancel');
  });

  it('only shows them to someone who may not queue prints', async () => {
    const user = userEvent.setup();
    render(<StockOrdersView hasPermission={() => false} />);
    expect(await screen.findByText('Winter')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Print for stock' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Finished' }));
    expect(await screen.findByText('#1')).toBeInTheDocument();
  });
});

describe('a print for stock in the queue', () => {
  it('asks whether only it goes, or its whole stock order', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<StockJobCancelModal itemId={9} name="Box" stockOrderId={3} onClose={onClose} />);
    await user.click(screen.getByRole('radio', { name: /Only this print/ }));
    await user.click(screen.getByRole('button', { name: 'Cancel Print' }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent[0]).toMatchObject({ url: '/api/v1/products/queue-items/9/cancel', body: { then: 'replan' } });

    await user.click(screen.getByRole('radio', { name: /whole stock order/ }));
    await user.click(screen.getByRole('button', { name: 'Stop printing' }));
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1].url).toBe('/api/v1/stock-orders/3/cancel');
  });

  it('is labelled for stock, and its label opens the stock order', async () => {
    server.use(
      http.get('/api/v1/products/order-tags', () =>
        HttpResponse.json({
          items: { '9': { orders: [], for_stock: true, stock_order_id: 3, stock_name: 'Winter' } },
          printers: {},
        }),
      ),
    );
    const user = userEvent.setup();
    render(<OrderLabelChip itemId={9} />);
    const label = await screen.findByRole('button', { name: 'for stock' });
    expect(label).toHaveAttribute('title', expect.stringContaining('Winter'));
    await user.click(label);
    expect(window.location.search).toBe('?stock=3');
  });
});
