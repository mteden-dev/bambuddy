/**
 * Fork (products): the Orders page's tab of orders entered by hand.
 *
 * Each says what the queue's "#23" is: the product, how many, what is there
 * of it, when it is expected and the plates printing for it; a new order
 * chooses its product in the dialog.
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { ManualOrdersView } from '../../components/products/ManualOrdersView';
import type { ManualOrder } from '../../api/client';

const ORDER: ManualOrder = {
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
  units_ready: 2,
  parts: [
    { part_id: 1, name: 'Lid', ready: 2, needed: 5, on_hand: 0, missing: 0 },
    { part_id: 2, name: 'Base', ready: 5, needed: 5, on_hand: 0, missing: 0 },
  ],
  estimated_ready_at: '2099-01-01T10:00:00Z',
  no_estimate_reason: null,
  plates: 2,
  printing_on: ['H2S'],
};

const PRODUCTS = [
  { id: 4, name: '9mm box', parts: [], plates: [{ id: 1 }], skus: [], open_orders: 1, open_units: 5 },
  { id: 5, name: 'Empty box', parts: [], plates: [], skus: [], open_orders: 0, open_units: 0 },
];

let posted: { url: string; body: unknown }[] = [];

beforeEach(() => {
  posted = [];
  window.history.replaceState({}, '', '/orders');
  server.use(
    http.get('/api/v1/products/orders', ({ request }) => {
      const state = new URL(request.url).searchParams.get('state');
      return HttpResponse.json(
        state === 'closed'
          ? [{ ...ORDER, id: 19, label: 'For the fair', notes: 'For the fair', status: 'cancelled', plates: 0, printing_on: [], completed_at: '2026-11-27T08:00:00Z' }]
          : [ORDER],
      );
    }),
    http.get('/api/v1/products/', () => HttpResponse.json(PRODUCTS)),
    http.get('/api/v1/products/orders/23/plates', () => HttpResponse.json([])),
    http.post('/api/v1/products/:id/orders', async ({ request, params }) => {
      posted.push({ url: `/products/${params.id}/orders`, body: await request.json() });
      return HttpResponse.json({
        product: { ...PRODUCTS[0], orders: [], jobs: [], stock: [], unplanned: [] },
        planned_jobs: 1, created: 1, kept: 0, replaced: 0,
        ready_at: {}, finish_at: null, short: [], extra: [], skipped_plates: [],
      });
    }),
  );
});

const allowAll = () => true;

describe('ManualOrdersView', () => {
  it('says what an order is: its number, product, progress, estimate and where it prints', async () => {
    render(<ManualOrdersView hasPermission={allowAll} />);
    expect(await screen.findByText('#23')).toBeInTheDocument();
    expect(screen.getByText('9mm box')).toBeInTheDocument();
    expect(screen.getByText('×5')).toBeInTheDocument();
    expect(screen.getByText('5 pcs · 2 ready')).toBeInTheDocument();
    expect(screen.getByText(/Lid 2\/5/)).toBeInTheDocument();
    expect(screen.getByText(/Base 5\/5/)).toBeInTheDocument();
    expect(screen.getByText('printing on H2S')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Plates/ })).toHaveTextContent('2');
  });

  it('lists the done and cancelled ones apart', async () => {
    const user = userEvent.setup();
    render(<ManualOrdersView hasPermission={allowAll} />);
    await screen.findByText('#23');
    await user.click(screen.getByRole('button', { name: 'Done and cancelled' }));
    expect(await screen.findByText('#19')).toBeInTheDocument();
    expect(screen.getByText('For the fair')).toBeInTheDocument();
    expect(screen.getByText('Cancelled')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Plates/ })).not.toBeInTheDocument();
  });

  it('opens the plates printing for an order', async () => {
    const user = userEvent.setup();
    render(<ManualOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: /Plates/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('#23 · 9mm box ×5')).toBeInTheDocument();
  });

  it('orders a product chosen in the dialog; one without plates cannot be chosen', async () => {
    const user = userEvent.setup();
    render(<ManualOrdersView hasPermission={allowAll} />);
    await user.click(await screen.findByRole('button', { name: 'New order' }));
    const dialog = await screen.findByRole('dialog');
    const submit = within(dialog).getByRole('button', { name: 'Add and plan' });
    expect(submit).toBeDisabled();
    const select = within(dialog).getByRole('combobox');
    expect(within(select).getByRole('option', { name: 'Empty box (no plates)' })).toBeDisabled();
    await user.selectOptions(select, '4');
    await user.click(submit);
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject({ url: '/products/4/orders', body: { quantity: 1 } });
  });

  it('marks the order a queue chip links to', async () => {
    window.history.replaceState({}, '', '/orders?manual=23');
    render(<ManualOrdersView hasPermission={allowAll} />);
    await screen.findByText('#23');
    expect(document.getElementById('manual-order-23')?.className).toContain('outline-2');
  });

  it('shows no buttons that change orders without the permission', async () => {
    render(<ManualOrdersView hasPermission={() => false} />);
    await screen.findByText('#23');
    expect(screen.queryByRole('button', { name: 'New order' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
  });
});
