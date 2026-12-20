/**
 * Fork (Base sync): the plates dialog right after Print is its confirmation. Only "Confirm print"
 * confirms; Cancel, the X, the backdrop and Escape all cancel the Print.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { OrderPlatesModal } from '../../components/products/OrderPlatesModal';
import type { BaseOrder, BaseOrderPlate } from '../../api/client';
import { resetBackClaims } from '../../utils/modalStack';

const ORDER = {
  order_id: 5001,
  number: null,
  label: 'nick_5001',
  buyer_login: 'nick_5001',
  source: 'allegro',
  source_kind: 'allegro',
  source_name: 'Allegro Shop A',
  date_confirmed: null,
  ship_by: null,
  state: 'new',
  in_status: true,
  lines: [],
  product_orders: [],
  ready: false,
  held: {},
  on_hand: {},
  draft: null,
  progress: [],
  awaiting_confirm: true,
} as BaseOrder;

const PLATE: BaseOrderPlate = {
  job_id: 11,
  queue_item_id: 101,
  product_id: 4,
  product_name: '9mm 100 Black',
  library_file_id: 7,
  filename: 'lid_x2.gcode.3mf',
  plate_index: null,
  has_thumbnail: false,
  pieces: [{ part_id: 41, name: 'Lid', pieces: 2 }],
  status: 'planned',
  pinned: false,
  by_hand: false,
  moved: false,
  printer_id: 1,
  printer_name: 'P1S-A',
  start: new Date(Date.now() + 3600_000).toISOString(),
  end: new Date(Date.now() + 3 * 3600_000).toISOString(),
  preferred_printer_id: null,
  overruled: null,
  overruled_by_s: 0,
  swap: null,
  filament: [],
  printers: [
    { id: 1, name: 'P1S-A', available: true },
    { id: 2, name: 'P1S-B', available: true },
  ],
  editable: true,
  orders: ['nick_5001'],
};

let plates: BaseOrderPlate[];

beforeEach(() => {
  plates = [PLATE];
  server.use(http.get('/api/v1/base-sync/orders/:id/plates', () => HttpResponse.json(plates)));
});

function setup(confirming = false) {
  const onConfirm = vi.fn();
  const onClose = vi.fn();
  const view = render(
    <OrderPlatesModal mode="confirm" order={ORDER} canAct confirming={confirming} onConfirm={onConfirm} onClose={onClose} />,
  );
  return { onConfirm, onClose, ...view };
}

describe('OrderPlatesModal in confirm mode', () => {
  it('shows the plates with Cancel and Confirm print instead of Done; Confirm confirms', async () => {
    const user = userEvent.setup();
    const { onConfirm, onClose } = setup();
    expect(await screen.findByText('lid_x2')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Done' })).not.toBeInTheDocument();
    expect(screen.getByText('Nothing prints until you confirm. Cancel leaves the order as it was.')).toBeInTheDocument();
    // A preferred printer can be chosen before confirming.
    expect(screen.getByRole('combobox', { name: 'Preferred printer for lid_x2' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Confirm print' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('Cancel, the X, the backdrop and Escape cancel, never confirm', async () => {
    const user = userEvent.setup();
    const { onConfirm, onClose } = setup();
    await screen.findByText('lid_x2');

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalledTimes(2);
    // The backdrop: the overlay around the dialog, not the dialog itself.
    const dialog = screen.getByRole('dialog', { name: 'Planned plates' });
    fireEvent.click(dialog);
    expect(onClose).toHaveBeenCalledTimes(2);
    fireEvent.click(dialog.parentElement as HTMLElement);
    expect(onClose).toHaveBeenCalledTimes(3);
    await user.keyboard('{Escape}');
    expect(onClose).toHaveBeenCalledTimes(4);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it('the Back gesture cancels too, on any screen', async () => {
    resetBackClaims();
    // jsdom traverses history asynchronously; wait for the popstate to land.
    const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    try {
      const { onConfirm, onClose } = setup();
      await screen.findByText('lid_x2');
      await settle();
      await act(async () => window.history.back());
      await settle();
      expect(onClose).toHaveBeenCalledTimes(1);
      expect(onConfirm).not.toHaveBeenCalled();
    } finally {
      resetBackClaims();
    }
  });

  it('while it confirms nothing closes it and Confirm is busy', async () => {
    const user = userEvent.setup();
    const { onConfirm, onClose } = setup(true);
    await screen.findByText('lid_x2');
    expect(screen.getByRole('button', { name: 'Confirm print' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    await user.keyboard('{Escape}');
    fireEvent.click(screen.getByRole('dialog', { name: 'Planned plates' }).parentElement as HTMLElement);
    expect(onClose).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it('says when no plate can be planned, and still lets the Print be confirmed', async () => {
    plates = [];
    const user = userEvent.setup();
    const { onConfirm } = setup();
    expect(await screen.findByText(/No plate can be planned now/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Confirm print' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('says what the Print takes of other orders and what prints for them instead', async () => {
    const shopPlate: BaseOrderPlate = {
      ...PLATE,
      job_id: 21,
      queue_item_id: 201,
      filename: 'bottom.gcode.3mf',
      editable: false,
      orders: ['#1001'],
    };
    server.use(
      http.get('/api/v1/base-sync/orders/:id/taken', () =>
        HttpResponse.json([
          {
            product_order_id: 77,
            label: '#1001',
            title: 'Base 9001 · Shop',
            parts: [
              { part_id: 41, name: 'Top', pieces: 1 },
              { part_id: 42, name: 'Bottom', pieces: 1 },
              { part_id: 43, name: 'Tray', pieces: 2 },
            ],
            plates: [shopPlate],
          },
        ]),
      ),
    );
    setup();
    const section = await screen.findByTestId('order-taken');
    expect(section).toHaveTextContent('Takes parts other orders had');
    expect(section).toHaveTextContent('From #1001: Top ×1, Bottom ×1, Tray ×2');
    expect(section).toHaveTextContent('Printing for #1001 now:');
    expect(section).toHaveTextContent('bottom');
    // The order's own plates are still listed above it.
    expect(screen.getByText('lid_x2')).toBeInTheDocument();
  });

  it('shows nothing about other orders when the Print takes nothing of theirs', async () => {
    server.use(http.get('/api/v1/base-sync/orders/:id/taken', () => HttpResponse.json([])));
    setup();
    await screen.findByText('lid_x2');
    expect(screen.queryByTestId('order-taken')).not.toBeInTheDocument();
  });
});
