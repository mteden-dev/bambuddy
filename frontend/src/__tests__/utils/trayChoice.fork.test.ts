/**
 * Fork (backend services/tray_choice): the print dialog's auto-mapping takes
 * the tray the scheduler will. On a printer that pools its spools (the Tray
 * tag) the emptiest matching spool; everywhere else the smallest spool that
 * holds the slot's grams plus the margin.
 */

import { describe, it, expect } from 'vitest';
import { computeAmsMapping } from '../../hooks/useFilamentMapping';
import { autoPickTrays } from '../../hooks/useMultiPrinterFilamentMapping';
import { effectivePreferLowest, orderForPick } from '../../utils/amsHelpers';
import type { PrinterStatus, TrayChoice } from '../../api/client';

const EMPTIEST: TrayChoice = { mode: 'emptiest', margin_pct: 5 };
const FIT: TrayChoice = { mode: 'smallest_fit', margin_pct: 5 };

// 002 on 2026-12-07: A1 495 g, A2 38 g, A3 62 g of the same green.
const STATUS_002 = {
  ams: [
    {
      id: 0,
      tray: [
        { id: 0, tray_type: 'PETG', tray_color: '408002FF', tray_info_idx: 'GFG99' },
        { id: 1, tray_type: 'PETG', tray_color: '408002FF', tray_info_idx: 'GFG99' },
        { id: 2, tray_type: 'PETG', tray_color: '408002FF', tray_info_idx: 'GFG99' },
      ],
    },
  ],
  vt_tray: [],
} as unknown as PrinterStatus;

const REQS = { filaments: [{ slot_id: 1, type: 'PETG', color: '#408002', used_grams: 107.5, tray_info_idx: 'GFG99' }] };

const tray = (globalTrayId: number) => ({ globalTrayId, amsId: 0, trayId: globalTrayId, remain: -1 });
const ids = (trays: { globalTrayId: number }[]) => trays.map((t) => t.globalTrayId);

describe('effectivePreferLowest with the printer tray order', () => {
  it('drains a Tray printer with backup on', () => {
    expect(effectivePreferLowest(false, true, EMPTIEST)).toBe(true);
    expect(effectivePreferLowest(false, null, EMPTIEST)).toBe(true);
  });

  it('takes a spool that fits on a Tray printer without backup', () => {
    expect(effectivePreferLowest(false, false, EMPTIEST)).toEqual({ mode: 'smallest_fit', margin_pct: 5 });
  });

  it('hands back the same object each render, so memos keep', () => {
    expect(effectivePreferLowest(false, false, EMPTIEST)).toBe(effectivePreferLowest(false, false, EMPTIEST));
    expect(effectivePreferLowest(false, true, FIT)).toBe(FIT);
  });

  it('takes the smallest spool that fits everywhere else', () => {
    expect(effectivePreferLowest(false, true, FIT)).toBe(FIT);
  });

  it('keeps upstream when the global setting is on', () => {
    expect(effectivePreferLowest(true, true, FIT)).toBe(true);
    expect(effectivePreferLowest(true, false, FIT)).toBe(FIT);
  });

  it('keeps upstream without an order from the backend', () => {
    expect(effectivePreferLowest(false, true, undefined)).toBe(false);
    expect(effectivePreferLowest(true, false, null)).toBe(false);
  });
});

describe('orderForPick', () => {
  const inventory = new Map([
    [0, 495],
    [1, 38],
    [2, 110],
    [3, 150],
  ]);

  it('puts the smallest spool holding the slot first, then unknown, then too small', () => {
    // 107.5 g + 5 % = 112.9 g, so 110 g no longer holds it.
    const order = orderForPick([tray(0), tray(1), tray(2), tray(3), tray(4)], { used_grams: 107.5 }, FIT, inventory);
    expect(ids(order)).toEqual([3, 0, 4, 2, 1]);
  });

  it('keeps slot order without grams', () => {
    expect(ids(orderForPick([tray(0), tray(1)], {}, FIT, inventory))).toEqual([0, 1]);
  });

  it('drains the emptiest first', () => {
    expect(ids(orderForPick([tray(0), tray(1), tray(2)], { used_grams: 107.5 }, true, inventory))).toEqual([1, 2, 0]);
  });

  it('leaves slot order without an order', () => {
    expect(ids(orderForPick([tray(0), tray(1)], { used_grams: 10 }, false, inventory))).toEqual([0, 1]);
  });
});

describe('the dialog maps 002 as the scheduler does', () => {
  const inventory = new Map([
    [0, 495],
    [1, 38],
    [2, 62],
  ]);

  it('prints from the emptiest green spool on the Tray printer', () => {
    const order = effectivePreferLowest(false, true, EMPTIEST);
    expect(computeAmsMapping(REQS, STATUS_002, order, inventory)).toEqual([1]);
  });

  it('prints from the smallest green spool that holds it on another printer', () => {
    const fits = new Map([
      [0, 495],
      [1, 38],
      [2, 160],
    ]);
    expect(computeAmsMapping(REQS, STATUS_002, FIT, fits)).toEqual([2]);
  });

  it('prints from the fullest when none holds it', () => {
    const order = effectivePreferLowest(false, true, FIT);
    expect(computeAmsMapping(REQS, STATUS_002, order, inventory)).toEqual([0]);
  });

  it('the printer picker auto-matches the same tray', () => {
    // The picker shows the tray autoPickTrays sends (#3917), so it is the one weighed here.
    const loaded = [0, 1, 2].map((g) => ({ ...tray(g), type: 'PETG', color: '#408002', label: `A${g + 1}` }));
    const picks = autoPickTrays(REQS.filaments, loaded, {}, FIT, new Map([[0, 495], [1, 38], [2, 160]]));
    expect(picks.get(0)?.loaded?.globalTrayId).toBe(2);
  });
});
