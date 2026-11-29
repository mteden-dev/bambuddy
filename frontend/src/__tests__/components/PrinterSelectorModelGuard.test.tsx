/**
 * Fork: the print dialog never offers a printer of another model than the file
 * was sliced for (backend services/printer_model_guard, gate 4). A P1S file
 * once reached an H2S through "show all" and damaged its nozzle and bed.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { PrinterSelector } from '../../components/PrintModal/PrinterSelector';
import type { Printer } from '../../api/client';

const printers = [
  { id: 1, name: '001', model: 'P1S', ip_address: '10.0.0.1', is_active: true },
  { id: 5, name: '004', model: 'P1S', ip_address: '10.0.0.5', is_active: true },
  { id: 6, name: 'BigBoy', model: 'H2S', ip_address: '10.0.0.6', is_active: true },
  { id: 7, name: 'Nameless', model: null, ip_address: '10.0.0.7', is_active: true },
] as unknown as Printer[];

describe('PrinterSelector — printers of another model', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/printers/:id/status', () =>
        HttpResponse.json({ connected: true, state: 'IDLE', ams: [], vt_tray: [] }),
      ),
    );
  });

  it('lists only the printers the file fits, with no way to show the others', async () => {
    render(
      <PrinterSelector printers={printers} selectedPrinterIds={[]} onMultiSelect={vi.fn()} slicedForModel="H2S" />,
    );

    expect(await screen.findByText('BigBoy')).toBeInTheDocument();
    expect(screen.queryByText('001')).not.toBeInTheDocument();
    expect(screen.queryByText('004')).not.toBeInTheDocument();
    expect(screen.queryByText('Nameless')).not.toBeInTheDocument();
    expect(screen.queryByText(/show all/i)).not.toBeInTheDocument();
    expect(screen.getByTestId('printers-of-other-models')).toHaveTextContent('the file was sliced for H2S');
  });

  it('offers no printer at all when none fits, rather than every printer', async () => {
    render(
      <PrinterSelector
        printers={printers.filter((p) => p.model !== 'H2S')}
        selectedPrinterIds={[]}
        onMultiSelect={vi.fn()}
        slicedForModel="H2S"
      />,
    );

    expect(await screen.findByTestId('printers-of-other-models')).toHaveTextContent(
      'No printer this file fits: it was sliced for H2S',
    );
    expect(screen.queryByText('001')).not.toBeInTheDocument();
  });

  it('drops a selected printer of another model, as an existing queue job on one would be', async () => {
    const onMultiSelect = vi.fn();
    render(
      <PrinterSelector
        printers={printers}
        selectedPrinterIds={[5]}
        onMultiSelect={onMultiSelect}
        slicedForModel="H2S"
      />,
    );

    await waitFor(() => expect(onMultiSelect).toHaveBeenCalledWith([]));
  });

  it('keeps the family rule: X1C G-code may go to a P1S', async () => {
    render(
      <PrinterSelector printers={printers} selectedPrinterIds={[]} onMultiSelect={vi.fn()} slicedForModel="X1C" />,
    );

    expect(await screen.findByText('001')).toBeInTheDocument();
    expect(screen.queryByText('BigBoy')).not.toBeInTheDocument();
  });
});
