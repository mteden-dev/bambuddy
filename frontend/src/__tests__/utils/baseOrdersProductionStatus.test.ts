/**
 * Fork (Base sync): what the badge of an order in production says on the one list of
 * waiting and in-production orders.
 */

import { describe, expect, it } from 'vitest';
import type { BaseOrder, BaseOrderStage } from '../../api/client';
import { productionStatus } from '../../utils/baseOrders';

const ORDER = {
  order_id: 1,
  state: 'accepted',
  ready: false,
  packed: false,
  partial: false,
  lines: [],
  progress: [],
  stages: [],
} as unknown as BaseOrder;

function stage(kind: BaseOrderStage['stage'], printer: string | null = null): BaseOrderStage {
  return {
    product_id: 1,
    stage: kind,
    printer_name: printer,
    until: null,
    starts_at: null,
    plates_printing: kind === 'printing' ? 1 : 0,
    plates_planned: kind === 'planned' ? 1 : 0,
  };
}

describe('productionStatus', () => {
  it('is nothing for an order that waits, is skipped, ready or packed', () => {
    expect(productionStatus({ ...ORDER, state: 'new' })).toBeNull();
    expect(productionStatus({ ...ORDER, state: 'skipped' })).toBeNull();
    expect(productionStatus({ ...ORDER, ready: true })).toBeNull();
    expect(productionStatus({ ...ORDER, packed: true })).toBeNull();
  });

  it('says printing, on every printer printing for it once', () => {
    const order = { ...ORDER, stages: [stage('planned', 'H2S'), stage('printing', 'P1S-A'), stage('printing', 'P1S-A')] };
    expect(productionStatus(order)).toEqual({ kind: 'printing', printers: ['P1S-A'] });
    const two = { ...ORDER, stages: [stage('printing', 'P1S-A'), stage('printing', 'H2S')] };
    expect(productionStatus(two)).toEqual({ kind: 'printing', printers: ['P1S-A', 'H2S'] });
    expect(productionStatus({ ...ORDER, stages: [stage('printing')] })).toEqual({ kind: 'printing', printers: [] });
  });

  it('says planned when nothing prints yet, else just in production', () => {
    expect(productionStatus({ ...ORDER, stages: [stage('done'), stage('planned', 'H2S')] })).toEqual({ kind: 'planned' });
    expect(productionStatus({ ...ORDER, stages: [stage('done'), stage('unsliced')] })).toEqual({ kind: 'inProduction' });
    expect(productionStatus({ ...ORDER, stages: undefined })).toEqual({ kind: 'inProduction' });
  });

  it('counts an order sent in part as in production too', () => {
    expect(productionStatus({ ...ORDER, partial: true, stages: [stage('printing', 'H2S')] })).toEqual({
      kind: 'printing',
      printers: ['H2S'],
    });
  });
});
