/**
 * Fork (products): assigning a plate in the queue to an open order by hand
 * (PlateOrderPicker, PUT /products/queue-items/{id}/order).
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PlateOrderPicker } from '../../components/products/PlateOrderPicker';
import type { PlateOrderOptions } from '../../api/client';

const OPTIONS: PlateOrderOptions = {
  queue_item_id: 42,
  job_id: 7,
  assignable: true,
  reason: null,
  for_order_id: null,
  by_hand: false,
  counted: true,
  orders: [
    { product_order_id: 10, label: 'nick_a', title: 'Base 1', product: 'Box .223', quantity: 2, due: null, priority: true },
    { product_order_id: 20, label: '#1243', title: 'Base 2', product: 'Box .223', quantity: 1, due: null, priority: false },
  ],
  serving: [{ product_order_id: 10, label: 'nick_a' }],
};

let options: PlateOrderOptions | null;
let puts: unknown[];

beforeEach(() => {
  options = OPTIONS;
  puts = [];
  server.use(
    http.get('/api/v1/products/queue-items/:id/order-options', () =>
      options ? HttpResponse.json(options) : HttpResponse.json({ detail: 'The planner did not make this job for an order' }, { status: 404 }),
    ),
    http.put('/api/v1/products/queue-items/:id/order', async ({ request }) => {
      puts.push(await request.json());
      return HttpResponse.json({ created: 0, kept: 0, replaced: 0, planned_jobs: 1 });
    }),
  );
});

describe('PlateOrderPicker', () => {
  it('shows what the plate prints for and assigns it to another order', async () => {
    const user = userEvent.setup();
    render(<PlateOrderPicker queueItemId={42} canModify plateName="lid_x2" />);
    expect(await screen.findByTestId('plate-order-serving')).toHaveTextContent('Prints for: nick_a');
    const select = screen.getByRole('combobox', { name: 'Order for lid_x2' });
    expect(select).toHaveValue('');
    expect(screen.getByRole('option', { name: 'nick_a · priority' })).toBeInTheDocument();

    await user.selectOptions(select, '20');
    await waitFor(() => expect(puts).toEqual([{ order_id: 20 }]));
    expect(await screen.findByText('Assigned to #1243 – the plan is recalculated.')).toBeInTheDocument();
  });

  it('takes a plate off its order, back to automatic', async () => {
    options = { ...OPTIONS, for_order_id: 20 };
    const user = userEvent.setup();
    render(<PlateOrderPicker queueItemId={42} canModify />);
    await user.selectOptions(await screen.findByTestId('plate-order-select'), '');
    await waitFor(() => expect(puts).toEqual([{ order_id: null }]));
    expect(await screen.findByText('Back to automatic – the plan is recalculated.')).toBeInTheDocument();
  });

  it('says a plate queued by hand counts once assigned', async () => {
    options = { ...OPTIONS, by_hand: true, counted: false, serving: [] };
    render(<PlateOrderPicker queueItemId={42} canModify />);
    expect(await screen.findByText('Queued by hand: once assigned to an order its pieces count.')).toBeInTheDocument();
    expect(screen.queryByTestId('plate-order-serving')).not.toBeInTheDocument();
  });

  it('shows nothing for a queue job of no product plate, and cannot change without the right', async () => {
    options = null;
    const { container, unmount } = render(<PlateOrderPicker queueItemId={42} canModify />);
    await waitFor(() => expect(container.querySelector('[data-testid="plate-order"]')).toBeNull());
    unmount();

    options = OPTIONS;
    render(<PlateOrderPicker queueItemId={42} canModify={false} />);
    expect(await screen.findByTestId('plate-order-select')).toBeDisabled();
  });
});
