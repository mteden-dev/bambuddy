/**
 * Fork (products): splitting a waiting plate of the plan's into smaller plates of
 * its model, each on a printer of that model (PlateSplitSheet, POST /products/queue-items/{id}/split).
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PlateSplitSheet } from '../../components/products/PlateSplitSheet';
import type { PlateSplitOptions, PlateSplitPlate } from '../../api/client';

const TOP = { part_id: 1, name: 'Top', pieces: 1 };
const BOTTOM = { part_id: 2, name: 'Bottom', pieces: 1 };
const TRAY = { part_id: 3, name: 'Tray', pieces: 1 };

function plate(id: number, filename: string, pieces: PlateSplitPlate['pieces'], seconds: number): PlateSplitPlate {
  return {
    plate_id: id,
    library_file_id: 100 + id,
    filename,
    plate_index: null,
    product_name: 'Box .223',
    pieces,
    duration_s: seconds,
    printers: [6, 8],
  };
}

const OPTIONS: PlateSplitOptions = {
  queue_item_id: 42,
  job_id: 7,
  splittable: true,
  reason: null,
  printer_id: 6,
  printer_name: '006 BigBoy',
  model: 'H2S',
  filename: 'H2S.whole.gcode.3mf',
  plate_index: null,
  products: ['Box .223'],
  pieces: [TOP, BOTTOM, TRAY],
  duration_s: 5 * 3600,
  splits: [
    {
      plates: [plate(2, 'H2S.set.gcode.3mf', [TOP, BOTTOM], 12600), plate(5, 'H2S.tray.gcode.3mf', [TRAY], 2880)],
      duration_s: 15480,
      surplus: [],
    },
    {
      plates: [
        plate(3, 'H2S.lid.gcode.3mf', [TOP], 5760),
        plate(4, 'H2S.base.gcode.3mf', [BOTTOM], 5760),
        plate(5, 'H2S.tray.gcode.3mf', [TRAY], 2880),
      ],
      duration_s: 14400,
      surplus: [],
    },
  ],
  printers: [
    { id: 6, name: '006 BigBoy', available: true },
    { id: 8, name: '008 H2S', available: false },
  ],
  sets: [{ product: 'Box .223', parts: [{ part_id: 1, per_unit: 1 }, { part_id: 2, per_unit: 1 }] }],
};

let options: PlateSplitOptions;
let splits: { itemId: number; body: unknown }[];

beforeEach(() => {
  options = OPTIONS;
  splits = [];
  server.use(
    http.get('/api/v1/products/queue-items/:id/split-options', () => HttpResponse.json(options)),
    http.post('/api/v1/products/queue-items/:id/split', async ({ params, request }) => {
      splits.push({ itemId: Number(params.id), body: await request.json() });
      return HttpResponse.json({ split: [900, 901], removed: [42], created: 0, kept: 0, replaced: 0, planned_jobs: 2 });
    }),
  );
});

describe('PlateSplitSheet', () => {
  it('splits the plate the first way, each plate on its own printer by default', async () => {
    const onSplit = vi.fn();
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(<PlateSplitSheet queueItemId={42} onSplit={onSplit} onClose={onClose} />);
    expect(await screen.findByText('H2S.whole · Top ×1 · Bottom ×1 · Tray ×1')).toBeInTheDocument();
    expect(screen.getByText('On 006 BigBoy · 5h 0m')).toBeInTheDocument();
    expect(screen.getByTestId('plate-split-way-0')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('plate-split-way-0')).toHaveTextContent('H2S.set (Top ×1 · Bottom ×1) + H2S.tray (Tray ×1)');
    expect(screen.getByTestId('plate-split-printer-0')).toHaveValue('6');
    expect(screen.getByText('Together 4h 18m (now 5h 0m)')).toBeInTheDocument();
    // Lid and base stay on one plate: no warning.
    expect(screen.queryByTestId('plate-split-pairs')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Split into 2 plates' }));
    await waitFor(() =>
      expect(splits).toEqual([
        {
          itemId: 42,
          body: {
            plates: [
              { plate_id: 2, printer_id: 6 },
              { plate_id: 5, printer_id: 6 },
            ],
          },
        },
      ]),
    );
    expect(onSplit).toHaveBeenCalledWith([900, 901]);
    expect(onClose).toHaveBeenCalled();
    expect(await screen.findByText('Split into 2 plates – the plan is recalculated.')).toBeInTheDocument();
  });

  it('puts a plate on another printer and warns when a lid and its base part ways', async () => {
    const user = userEvent.setup();
    render(<PlateSplitSheet queueItemId={42} onClose={() => {}} />);
    await user.click(await screen.findByTestId('plate-split-way-1'));
    expect(screen.getByRole('button', { name: 'Split into 3 plates' })).toBeEnabled();
    await user.selectOptions(screen.getByTestId('plate-split-printer-1'), '8');
    expect(screen.getByTestId('plate-split-pairs')).toHaveTextContent(
      'Top + Bottom from this plate print on different printers: their walls may differ',
    );
    expect(screen.getByText('008 H2S is not connected now: the plate waits for it')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Split into 3 plates' }));
    await waitFor(() =>
      expect(splits[0]?.body).toEqual({
        plates: [
          { plate_id: 3, printer_id: 6 },
          { plate_id: 4, printer_id: 8 },
          { plate_id: 5, printer_id: 6 },
        ],
      }),
    );
  });

  it('shows the pieces a way prints beyond the plate', async () => {
    options = {
      ...OPTIONS,
      splits: [{ ...OPTIONS.splits[0], surplus: [{ part_id: 3, name: 'Tray', pieces: 1 }] }],
    };
    render(<PlateSplitSheet queueItemId={42} onClose={() => {}} />);
    expect(await screen.findByTestId('plate-split-way-0')).toHaveTextContent(
      'Also prints Tray ×1 nobody asked for (goes to stock)',
    );
  });

  it('says why a plate cannot be split', async () => {
    options = { ...OPTIONS, splittable: false, reason: 'no_smaller', splits: [] };
    render(<PlateSplitSheet queueItemId={42} onClose={() => {}} />);
    expect(
      await screen.findByText(
        'No smaller H2S plates print these parts. Add plates with fewer parts to the product to split it.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId('plate-split-confirm')).toBeDisabled();
  });
});
