// Upstream's assignBarRows tests (#3796), kept from its QueueTimelineView.test.tsx:
// the fork's timeline replaces that view and its test file, the util stays.
import { describe, it, expect } from 'vitest';
import { assignBarRows } from '../../utils/timelineRows';

describe('assignBarRows', () => {
  it('stacks a bar that starts under the minimum width of the one before', () => {
    // 1% of 400px is 4px; the first bar is drawn 32px wide.
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 400, 32)).toEqual([0, 1]);
  });

  it('reuses a row once the bar on it has ended as drawn', () => {
    expect(
      assignBarRows(
        [
          { leftPct: 0, widthPct: 1 },
          { leftPct: 1, widthPct: 1 },
          { leftPct: 8, widthPct: 1 },
        ],
        400,
        32,
      ),
    ).toEqual([0, 1, 0]);
  });

  it('keeps back-to-back bars wider than the minimum on one row', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 25 }, { leftPct: 25, widthPct: 25 }], 400, 32)).toEqual([0, 0]);
  });

  it('leaves every bar on row 0 before the track is measured', () => {
    expect(assignBarRows([{ leftPct: 0, widthPct: 1 }, { leftPct: 1, widthPct: 1 }], 0, 32)).toEqual([0, 0]);
  });
});
