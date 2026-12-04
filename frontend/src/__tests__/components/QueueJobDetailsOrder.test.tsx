/**
 * Fork (products): a plate printing now still takes another order from its details
 * (QueueJobDetails with orderPicker, PlateOrderPicker).
 */

import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { QueueJobDetails } from '../../components/QueueJobDetails';
import type { PrintQueueItem, Printer } from '../../api/client';

const PRINTING = {
  id: 703,
  printer_id: 6,
  target_model: null,
  status: 'printing',
  position: 1,
  archive_name: 'H2S.top.gcode.3mf',
  library_file_id: 1682,
  archive_id: null,
  print_time_seconds: 7630,
  scheduled_time: null,
  manual_start: false,
  waiting_reason: null,
  created_by_id: null,
} as unknown as PrintQueueItem;

const printers = [{ id: 6, name: '006 BigBoy', model: 'H2S', is_active: true }] as unknown as Printer[];

describe('QueueJobDetails order picker', () => {
  it('lets a printing product plate go to another order', async () => {
    server.use(
      http.get('/api/v1/products/queue-items/:id/order-options', () =>
        HttpResponse.json({
          queue_item_id: 703,
          job_id: 9,
          assignable: true,
          reason: null,
          for_order_id: null,
          by_hand: false,
          counted: true,
          orders: [
            { product_order_id: 10, label: 'nick_a', title: 'Base 1', product: 'Box', quantity: 1, due: null, priority: false },
            { product_order_id: 20, label: '#1243', title: 'Base 2', product: 'Box', quantity: 1, due: null, priority: false },
          ],
          serving: [{ product_order_id: 10, label: 'nick_a' }],
        }),
      ),
    );
    render(
      <QueueJobDetails
        item={PRINTING}
        printers={printers}
        pinChoices={[]}
        canModify
        progress={99}
        orderPicker
        onClose={() => {}}
        t={(key: string) => key}
      />,
    );
    expect(await screen.findByTestId('plate-order-select')).toBeEnabled();
    expect(screen.getByTestId('plate-order-serving')).toHaveTextContent('nick_a');
  });
});
