/**
 * Fork (backend services/tray_choice): the print dialog's auto-mapping takes
 * the tray the scheduler will. On a printer that pools its spools (the Tray
 * tag) the emptiest matching spool; everywhere else the smallest spool that
 * holds the slot's grams plus the margin.
 */

import { afterEach, describe, it, expect } from 'vitest';
import { computeAmsMapping } from '../../hooks/useFilamentMapping';
import { autoPickTrays } from '../../hooks/useMultiPrinterFilamentMapping';
import { effectivePreferLowest, orderForPick } from '../../utils/amsHelpers';
import type { PrinterStatus, TrayChoice } from '../../api/client';
import { setFilamentAliases } from '../../utils/filamentAliases';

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
    expect(effectivePreferLowest(false, true, EMPTIEST)).toBe(EMPTIEST);
    expect(effectivePreferLowest(false, null, EMPTIEST)).toBe(EMPTIEST);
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
    expect(ids(orderForPick([tray(0), tray(1), tray(2)], { used_grams: 107.5 }, EMPTIEST, inventory))).toEqual([
      1, 2, 0,
    ]);
  });

  it('leaves slot order without an order', () => {
    expect(ids(orderForPick([tray(0), tray(1)], { used_grams: 10 }, false, inventory))).toEqual([0, 1]);
  });
});

describe('an external spool without a spool on record', () => {
  // A P1S reports the filament last set for its external holder with nothing
  // there (003 on 2026-12-13: a phantom black, printed against instead of the
  // 14 g left in A3, and the print failed with "External filament is missing").
  const external = { globalTrayId: 254, amsId: -1, trayId: 0, remain: 0, isExternal: true };

  it('comes after even a too small AMS spool', () => {
    expect(ids(orderForPick([external, tray(2)], { used_grams: 94.8 }, FIT, new Map([[2, 14]])))).toEqual([2, 254]);
  });

  it('comes after an AMS spool of unknown amount, with or without grams', () => {
    expect(ids(orderForPick([external, tray(2)], { used_grams: 94.8 }, FIT, new Map()))).toEqual([2, 254]);
    expect(ids(orderForPick([external, tray(2)], {}, FIT, new Map()))).toEqual([2, 254]);
  });

  it('comes last on the Tray printer despite its zero per cent', () => {
    const order = effectivePreferLowest(false, true, EMPTIEST);
    expect(ids(orderForPick([external, tray(1), tray(2)], {}, order, new Map([[1, 38]])))).toEqual([1, 2, 254]);
  });

  it('keeps upstream with the global setting on', () => {
    expect(ids(orderForPick([tray(2), external], {}, true, new Map()))).toEqual([254, 2]);
  });

  it('is weighed like any tray once a spool is on record', () => {
    const inventory = new Map([
      [2, 14],
      [254, 600],
    ]);
    expect(ids(orderForPick([tray(2), external], { used_grams: 94.8 }, FIT, inventory))).toEqual([254, 2]);
  });

  it('the dialog maps 003 to A3', () => {
    const status = {
      ams: [
        {
          id: 0,
          tray: [
            { id: 0, tray_type: 'PETG', tray_color: 'E2DF60FF', tray_info_idx: 'Pae1b18a' },
            { id: 1 },
            { id: 2, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'Pae1b18a' },
            { id: 3, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG02' },
          ],
        },
      ],
      vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'Pae1b18a', remain: 0 }],
    } as unknown as PrinterStatus;
    const reqs = {
      filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 94.8, tray_info_idx: 'Pae1b18a' }],
    };
    const inventory = new Map([
      [0, 531.56],
      [2, 14.03],
      [3, 98.56],
    ]);
    expect(computeAmsMapping(reqs, status, FIT, inventory)).toEqual([2]);
  });
});

describe('an external spool without a spool on record in a nearest-colour pick', () => {
  // Since #3917 the similar and fallback picks take the nearest colour, so the
  // order alone only broke ties there and a phantom external of a nearer colour
  // beat the AMS tray. It ranks after every AMS tray there too (backend
  // `_match_filaments_to_slots`).
  const BLACK = { filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 50 }] };
  const BLACK_VARIANT = {
    filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 50, tray_info_idx: 'Pae1b18a' }],
  };
  const status = (amsColor: string, externalColor: string, tii = 'GFG99') =>
    ({
      ams: [{ id: 0, tray: [{ id: 0, tray_type: 'PETG', tray_color: `${amsColor}FF`, tray_info_idx: tii }] }],
      vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: `${externalColor}FF`, tray_info_idx: tii, remain: 0 }],
    }) as unknown as PrinterStatus;
  const ams = new Map([[0, 500]]);
  const loaded = (amsColor: string, externalColor: string) => [
    { ...tray(0), type: 'PETG', color: amsColor, label: 'A1', isExternal: false },
    { globalTrayId: 254, amsId: -1, trayId: 0, remain: 0, type: 'PETG', color: externalColor, label: 'Ext', isExternal: true },
  ];

  it('takes a similar AMS tray before a nearer similar external', () => {
    expect(computeAmsMapping(BLACK, status('202020', '101010'), FIT, ams)).toEqual([0]);
    const picks = autoPickTrays(BLACK.filaments, loaded('#202020', '#101010'), {}, FIT, ams);
    expect(picks.get(0)?.loaded?.globalTrayId).toBe(0);
  });

  it('falls back to an AMS tray of the type before a nearer external', () => {
    expect(computeAmsMapping(BLACK, status('FFFFFF', '505050'), FIT, ams)).toEqual([0]);
    const picks = autoPickTrays(BLACK.filaments, loaded('#FFFFFF', '#505050'), {}, FIT, ams);
    expect(picks.get(0)?.loaded?.globalTrayId).toBe(0);
  });

  it('takes the AMS tray of the right variant in another colour first', () => {
    expect(computeAmsMapping(BLACK_VARIANT, status('FFFFFF', '505050', 'Pae1b18a'), FIT, ams)).toEqual([0]);
  });

  it('takes a similar AMS colour before the very colour on the phantom', () => {
    expect(computeAmsMapping(BLACK, status('202020', '000000'), FIT, ams)).toEqual([0]);
  });

  it('lets the very colour on an external spool on record beat a similar one', () => {
    const inventory = new Map([
      [0, 500],
      [254, 600],
    ]);
    expect(computeAmsMapping(BLACK, status('202020', '000000'), FIT, inventory)).toEqual([254]);
  });

  it('ranks an external spool on record by its colour', () => {
    const inventory = new Map([
      [0, 500],
      [254, 600],
    ]);
    expect(computeAmsMapping(BLACK, status('202020', '101010'), FIT, inventory)).toEqual([254]);
  });

  it("keeps upstream's nearest colour with the global setting on", () => {
    expect(computeAmsMapping(BLACK, status('202020', '101010'), true, ams)).toEqual([254]);
  });
});

describe("the scheduler's grams travel with the tray order", () => {
  // The dialog's inventory map (`inventory_remain_g`) leaves externals out, while
  // the scheduler's order weighs them (TrayChoice.left, from build_slot_materials).
  // `left_g` brings those amounts along with the order.
  const BLACK = { filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 95 }] };
  const status = {
    ams: [{ id: 0, tray: [{ id: 0, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'GFG99' }] }],
    vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'GFG99', remain: 0 }],
  } as unknown as PrinterStatus;

  it('weighs an external spool on record as the scheduler does', () => {
    const order: TrayChoice = { ...FIT, left_g: { '0': 800, '254': 120 } };
    // The dialog's own map has no external: without left_g it would come last.
    expect(computeAmsMapping(BLACK, status, order, new Map([[0, 800]]))).toEqual([254]);
  });

  it('still takes a phantom external last', () => {
    const order: TrayChoice = { ...FIT, left_g: { '0': 14 } };
    expect(computeAmsMapping(BLACK, status, order, new Map([[0, 14]]))).toEqual([0]);
  });

  it('keeps the grams on the smallest-fit variant of an emptiest order', () => {
    const order = effectivePreferLowest(false, false, { ...EMPTIEST, left_g: { '0': 800, '254': 120 } });
    expect(order).not.toBe(true);
    expect(typeof order === 'object' && order.left_g).toEqual({ '0': 800, '254': 120 });
  });
});

describe('the very colour on a phantom external', () => {
  // Backend ``ams_has_colour``: an AMS tray of a colour no eye tells apart is
  // taken before an external with no spool on record of the very hex.
  const status = (ams: string, ext: string) =>
    ({
      ams: [{ id: 0, tray: [{ id: 0, tray_type: 'PETG', tray_color: `${ams}FF`, tray_info_idx: 'GFG99' }] }],
      vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: `${ext}FF`, tray_info_idx: 'GFG99', remain: 0 }],
    }) as unknown as PrinterStatus;
  const reqs = { filaments: [{ slot_id: 1, type: 'PETG', color: '#161616', used_grams: 95 }] };
  const inventory = new Map([[0, 500]]);

  it('does not beat a similar colour in the AMS', () => {
    expect(computeAmsMapping(reqs, status('171717', '161616'), FIT, inventory)).toEqual([0]);
    const loaded = [
      { ...tray(0), type: 'PETG', color: '#171717', label: 'A1', isExternal: false },
      { globalTrayId: 254, amsId: -1, trayId: 0, remain: 0, type: 'PETG', color: '#161616', label: 'Ext', isExternal: true },
    ];
    expect(autoPickTrays(reqs.filaments, loaded, {}, FIT, inventory).get(0)?.loaded?.globalTrayId).toBe(0);
  });

  it('is still taken when the AMS has no such colour', () => {
    expect(computeAmsMapping(reqs, status('FFFFFF', '161616'), FIT, inventory)).toEqual([254]);
  });
});

describe('a profile only the phantom external names', () => {
  // Backend `_ams_tray_of_the_colour`: a unique tray_info_idx on an external with
  // no spool on record does not beat an AMS tray of the colour.
  const status = {
    ams: [{ id: 0, tray: [{ id: 0, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'GFG99' }] }],
    vt_tray: [{ id: 254, tray_type: 'PETG', tray_color: '000000FF', tray_info_idx: 'Pae1b18a', remain: 0 }],
  } as unknown as PrinterStatus;
  const reqs = { filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 95, tray_info_idx: 'Pae1b18a' }] };

  it('takes the AMS tray of the colour', () => {
    expect(computeAmsMapping(reqs, status, FIT, new Map([[0, 500]]))).toEqual([0]);
  });

  it('keeps the unique profile with the global setting on', () => {
    expect(computeAmsMapping(reqs, status, true, new Map([[0, 500]]))).toEqual([254]);
  });
});

describe('the right profile in another colour, with a profile group', () => {
  // The second pass (#3917) compared tray_info_idx raw, the first pass and the
  // scheduler by its group (utils/filamentAliases), so they picked different trays.
  afterEach(() => setFilamentAliases(null));

  it('takes the tray of the grouped profile, as the scheduler does', () => {
    setFilamentAliases({ colors: [], presets: [['GFG99', 'Pae1b18a']] });
    const status = {
      ams: [
        {
          id: 0,
          tray: [
            { id: 0, tray_type: 'PETG', tray_color: '803030FF', tray_info_idx: 'GFG02' },
            { id: 1, tray_type: 'PETG', tray_color: 'E2DF60FF', tray_info_idx: 'Pae1b18a' },
          ],
        },
      ],
      vt_tray: [],
    } as unknown as PrinterStatus;
    const reqs = { filaments: [{ slot_id: 1, type: 'PETG', color: '#000000', used_grams: 50, tray_info_idx: 'GFG99' }] };
    expect(computeAmsMapping(reqs, status, FIT, new Map([[0, 500], [1, 500]]))).toEqual([1]);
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
