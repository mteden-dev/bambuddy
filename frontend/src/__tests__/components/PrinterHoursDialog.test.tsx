/**
 * Fork: copying a printer's print hours from its own counter (PrinterHoursDialog).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor } from '@testing-library/react';

import { render } from '../utils';
import { PrinterHoursDialog } from '../../components/PrinterHoursDialog';
import { api } from '../../api/client';

describe('PrinterHoursDialog', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('says the hours are Bambuddy\'s count while they were never set', () => {
    render(<PrinterHoursDialog printerId={4} printerName="001" totalHours={1165.1} onClose={vi.fn()} />);
    expect(screen.getByTestId('printer-hours-now')).toHaveTextContent('1165 h');
    expect(screen.getByTestId('printer-hours-source')).toHaveTextContent(/only while it sees the printer printing/);
    expect(screen.getByLabelText('Hours from the printer')).toHaveValue('1165');
  });

  it('says when they were set and what was counted since', () => {
    render(
      <PrinterHoursDialog
        printerId={4}
        printerName="001"
        totalHours={1214.4}
        hoursSetAt="2026-11-30T09:00:00+00:00"
        hoursSetTotal={1200}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByTestId('printer-hours-source')).toHaveTextContent(/Set to 1200 h on .*counted 14 h since/);
  });

  it('saves the number typed, a comma as the decimal point, below Bambuddy\'s count too', async () => {
    const save = vi
      .spyOn(api, 'setPrinterHours')
      .mockResolvedValue({ printer_id: 4, total_hours: 980.5, runtime_hours: 1165, offset_hours: -184.5 });
    const onClose = vi.fn();
    render(<PrinterHoursDialog printerId={4} printerName="001" totalHours={1165} onClose={onClose} />);

    fireEvent.change(screen.getByLabelText('Hours from the printer'), { target: { value: '980,5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(save).toHaveBeenCalledWith(4, 980.5));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it('will not save what is not a number of hours', () => {
    const save = vi.spyOn(api, 'setPrinterHours');
    render(<PrinterHoursDialog printerId={4} printerName="001" totalHours={10} onClose={vi.fn()} />);

    fireEvent.change(screen.getByLabelText('Hours from the printer'), { target: { value: '-3' } });

    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(screen.getByText('Enter a number of hours, 0 or more.')).toBeInTheDocument();
    fireEvent.submit(screen.getByLabelText('Hours from the printer').closest('form')!);
    expect(save).not.toHaveBeenCalled();
  });
});
