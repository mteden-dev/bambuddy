/**
 * Fork (products): moving a waiting plate of the plan's to any printer, its
 * plate following the printer's model (PlateMoveSheet, POST /products/queue-items/{id}/move).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PlateMoveSheet } from '../../components/products/PlateMoveSheet';
import type { PlateMoveOptions, PlateMoveTarget } from '../../api/client';

const TOP = { part_id: 1, name: 'Top', pieces: 1 };

function target(over: Partial<PlateMoveTarget> & Pick<PlateMoveTarget, 'printer_id' | 'name'>): PlateMoveTarget {
  return {
    model: 'P1S',
    available: true,
    allowed: true,
    reason: null,
    detail: null,
    plates: [
      {
        plate_id: 1,
        library_file_id: 181,
        filename: 'box_top.gcode.3mf',
        plate_index: null,
        product_name: 'Box .223',
        pieces: [TOP],
        duration_s: 7017,
      },
    ],
    duration_s: 7017,
    surplus: [],
    split: false,
    swap: true,
    pairs: 'here',
    ...over,
  };
}

const OPTIONS: PlateMoveOptions = {
  queue_item_id: 42,
  job_id: 7,
  movable: true,
  reason: null,
  printer_id: 6,
  printer_name: '006 BigBoy',
  products: ['Box .223'],
  pieces: [TOP],
  jobs: [{ queue_item_id: 42, filename: 'H2S.box_top.gcode.3mf', plate_index: null, pieces: [TOP] }],
  targets: [
    target({ printer_id: 1, name: '003' }),
    target({ printer_id: 2, name: '005', pairs: 'elsewhere', available: false }),
    target({ printer_id: 3, name: '002', allowed: false, reason: 'tags', plates: [], duration_s: 0, swap: false, pairs: null }),
    target({ printer_id: 6, name: '006 BigBoy', model: 'H2S', allowed: false, reason: 'current', plates: [], swap: false }),
    target({ printer_id: 7, name: 'A1', model: 'A1', allowed: false, reason: 'no_plate', plates: [], swap: false }),
  ],
};

let options: PlateMoveOptions;
let moves: { itemId: number; body: unknown }[];

beforeEach(() => {
  options = OPTIONS;
  moves = [];
  server.use(
    http.get('/api/v1/products/queue-items/:id/move-options', () => HttpResponse.json(options)),
    http.post('/api/v1/products/queue-items/:id/move', async ({ params, request }) => {
      moves.push({ itemId: Number(params.id), body: await request.json() });
      return HttpResponse.json({ moved: [900], removed: [42], created: 0, kept: 0, replaced: 0, planned_jobs: 1 });
    }),
  );
});

describe('PlateMoveSheet', () => {
  it('lists every printer with the plate it would print there, or why it cannot take it', async () => {
    render(<PlateMoveSheet queueItemId={42} onClose={() => {}} />);
    expect(await screen.findByText('Now on 006 BigBoy')).toBeInTheDocument();
    expect(screen.getByTestId('plate-move-target-1')).toHaveTextContent('Prints as box_top');
    expect(screen.getByTestId('plate-move-target-1')).not.toBeDisabled();
    expect(screen.getByTestId('plate-move-target-3')).toHaveTextContent('Its printer tags keep these plates off it');
    expect(screen.getByTestId('plate-move-target-3')).toBeDisabled();
    expect(screen.getByTestId('plate-move-target-6')).toHaveTextContent('It is here now');
    expect(screen.getByTestId('plate-move-target-7')).toHaveTextContent('No A1 plate prints these parts');
    // Nothing picked yet: nothing to confirm.
    expect(screen.getByTestId('plate-move-confirm')).toBeDisabled();
  });

  it('starts on the printer the plate was dropped on and moves it there', async () => {
    const onMoved = vi.fn();
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(<PlateMoveSheet queueItemId={42} initialPrinterId={1} onMoved={onMoved} onClose={onClose} />);
    const confirm = await screen.findByRole('button', { name: 'Move to 003' });
    expect(screen.getByText('Makes a set with the parts on 003')).toBeInTheDocument();
    expect(screen.getByText('On the P1S it prints:')).toBeInTheDocument();

    await user.click(confirm);
    await waitFor(() => expect(moves).toEqual([{ itemId: 42, body: { printer_id: 1 } }]));
    expect(onMoved).toHaveBeenCalledWith([900]);
    expect(onClose).toHaveBeenCalled();
    expect(await screen.findByText('Moved to 003 – the plan is recalculated.')).toBeInTheDocument();
  });

  it('warns when the move splits the plate, prints extra pieces or breaks a matched set', async () => {
    options = {
      ...OPTIONS,
      targets: [
        target({
          printer_id: 1,
          name: '003',
          split: true,
          plates: [OPTIONS.targets[0].plates[0], { ...OPTIONS.targets[0].plates[0], plate_id: 2, filename: 'tray.gcode.3mf' }],
          surplus: [{ part_id: 3, name: 'Tray', pieces: 1 }],
        }),
        target({ printer_id: 2, name: '005', pairs: 'elsewhere', available: false }),
      ],
    };
    const user = userEvent.setup();
    render(<PlateMoveSheet queueItemId={42} onClose={() => {}} />);
    await user.click(await screen.findByTestId('plate-move-target-1'));
    expect(screen.getByText('Splits into 2 plates instead of 1: the parts print separately')).toBeInTheDocument();
    expect(screen.getByText('Also prints Tray ×1 nobody asked for (goes to stock)')).toBeInTheDocument();

    await user.click(screen.getByTestId('plate-move-target-2'));
    expect(
      screen.getByText('No other half on 005: it pairs with a part from another printer, whose walls may differ'),
    ).toBeInTheDocument();
    expect(screen.getByText('005 is not connected now: the plate waits for it')).toBeInTheDocument();
  });

  it('names the rest of the set moving with it', async () => {
    options = {
      ...OPTIONS,
      jobs: [
        ...OPTIONS.jobs,
        { queue_item_id: 675, filename: 'H2S.Bottom.gcode.3mf', plate_index: null, pieces: [{ part_id: 2, name: 'Bottom', pieces: 1 }] },
      ],
    };
    render(<PlateMoveSheet queueItemId={42} onClose={() => {}} />);
    expect(await screen.findByTestId('plate-move-together')).toHaveTextContent('H2S.Bottom (Bottom ×1)');
  });

  it('says why a plate cannot move', async () => {
    options = { ...OPTIONS, movable: false, reason: 'being_sent', targets: [] };
    render(<PlateMoveSheet queueItemId={42} onClose={() => {}} />);
    expect(await screen.findByText('The plate is being sent to a printer.')).toBeInTheDocument();
    expect(screen.getByTestId('plate-move-confirm')).toBeDisabled();
  });
});
