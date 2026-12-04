import { describe, expect, it } from 'vitest';
import { filamentToLoad, holdIsProblem, queueHold } from '../../utils/queueHold';

const t = (key: string) => key;
const item = (over: Record<string, unknown>) =>
  ({ status: 'pending', manual_start: true, filament_short: false, waiting_reason: null, ...over }) as Parameters<typeof queueHold>[0];

describe('queueHold (fork)', () => {
  it('says a short spool or a missing filament holds the job: a problem', () => {
    expect(queueHold(item({ filament_short: true }), t)).toEqual({ problem: true, text: 'queue.filamentShort.rowBadge' });
    // The scheduler's English reason goes through translateWaitingReason (utils/serverMessages).
    expect(queueHold(item({ waiting_reason: 'Needs PLA Black' }), t)).toEqual({ problem: true, text: 'serverMessages.waiting.needs' });
    expect(queueHold(item({ waiting_reason: 'Some reason it does not know' }), t)).toEqual({
      problem: true,
      text: 'Some reason it does not know',
    });
  });

  it('says a job staged on purpose waits for Start, not a problem', () => {
    expect(queueHold(item({}), t)).toEqual({ problem: false, text: 'queue.hold.staged' });
  });

  it('has nothing to say about a job that starts by itself, or one not waiting', () => {
    expect(queueHold(item({ manual_start: false, waiting_reason: 'All printers busy' }), t)).toBeNull();
    expect(queueHold(item({ status: 'printing', filament_short: true }), t)).toBeNull();
  });
});

describe('queueHold: a filament hold whose spool is now loaded (fork)', () => {
  it('waits for Start only: not a problem any more, ready', () => {
    expect(queueHold(item({ waiting_reason: 'Filament loaded — press Start' }), t)).toEqual({
      problem: false,
      ready: true,
      text: 'serverMessages.waiting.filamentLoaded',
    });
    expect(holdIsProblem(item({ waiting_reason: 'Filament loaded — press Start' }))).toBe(false);
  });

  it('a short spool replaced by a full one says it is loaded, not the old short flag', () => {
    // 004, 4.12.2026: staged for 80 g of green, a full roll in A2 the next day.
    expect(queueHold(item({ filament_short: true, waiting_reason: 'Filament loaded — press Start' }), t)).toEqual({
      problem: false,
      ready: true,
      text: 'serverMessages.waiting.filamentLoaded',
    });
  });
});

describe('queueHold: what the scheduler finds now about a short spool (fork)', () => {
  it('says the grams now, or the filament missing, over the bare flag', () => {
    expect(
      queueHold(item({ filament_short: true, waiting_reason: 'Short of filament: PETG #408002 (115 g needed, 80 g left)' }), t),
    ).toEqual({ problem: true, text: 'serverMessages.waiting.short' });
    expect(queueHold(item({ waiting_reason: 'Needs PETG #408002' }), t)).toEqual({
      problem: true,
      text: 'serverMessages.waiting.needs',
    });
    expect(holdIsProblem(item({ filament_short: true }))).toBe(true);
  });
});

describe('filamentToLoad (fork)', () => {
  const next = (over: Record<string, unknown>) =>
    ({ status: 'pending', manual_start: false, waiting_reason: null, ...over }) as Parameters<typeof filamentToLoad>[0];

  it('finds the spool the next job still needs, whatever it waits for first', () => {
    expect(filamentToLoad(next({ waiting_reason: 'Busy: 003 | Needs PETG #408002' }), t)).toBe('serverMessages.waiting.needs');
    expect(filamentToLoad(next({ waiting_reason: 'Waiting for plate confirmation: 003 | Needs PETG #408002' }), t)).toBe(
      'serverMessages.waiting.needs',
    );
  });

  it('finds a spool too light for the next job', () => {
    expect(
      filamentToLoad(
        next({ waiting_reason: 'Waiting for plate confirmation: 005 | Short of filament: PETG #408002 (112 g needed, 83 g left)' }),
        t,
      ),
    ).toBe('serverMessages.waiting.short');
  });

  it('has nothing to say when nothing is missing, or for a held job (queueHold says that)', () => {
    expect(filamentToLoad(next({ waiting_reason: 'Busy: 003' }), t)).toBeNull();
    expect(filamentToLoad(next({}), t)).toBeNull();
    expect(filamentToLoad(next({ manual_start: true, waiting_reason: 'Needs PETG #408002' }), t)).toBeNull();
    expect(filamentToLoad(next({ status: 'printing', waiting_reason: 'Busy: 003 | Needs PETG #408002' }), t)).toBeNull();
  });
});
