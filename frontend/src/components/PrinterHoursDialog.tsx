import { useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Clock, Loader2, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { api } from '../api/client';
import { useToast } from '../contexts/ToastContext';
import { useModalBehavior } from '../hooks/useModalBehavior';
import { hoursSetDay, hoursSinceSet, parseHours } from '../utils/printerHours';
import { Button } from './Button';

interface PrinterHoursDialogProps {
  printerId: number;
  printerName: string;
  totalHours: number;
  hoursSetAt?: string | null;
  hoursSetTotal?: number | null;
  onClose: () => void;
}

/**
 * Fork: copy a printer's print hours from its own counter.
 *
 * Bambuddy counts hours only while it sees the printer printing, so prints from
 * before the printer was added, or while Bambuddy was off, are missing. The
 * number typed here becomes the total (the offset moves to match, below
 * Bambuddy's own count too) and Bambuddy keeps counting from it. The hours
 * order the printers of an "Any model" job and set when maintenance is due.
 */
export function PrinterHoursDialog({
  printerId,
  printerName,
  totalHours,
  hoursSetAt,
  hoursSetTotal,
  onClose,
}: PrinterHoursDialogProps) {
  const { t, i18n } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [text, setText] = useState(String(Math.round(totalHours)));
  const value = parseHours(text);

  const save = useMutation({
    mutationFn: (hours: number) => api.setPrinterHours(printerId, hours),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['maintenanceOverview'] });
      queryClient.invalidateQueries({ queryKey: ['maintenanceSummary'] });
      showToast(t('maintenance.printHoursUpdated'));
      onClose();
    },
    onError: (error: Error) => showToast(error.message, 'error'),
  });

  const dialogRef = useRef<HTMLDivElement>(null);
  const requestClose = useModalBehavior(onClose, dialogRef, { busy: save.isPending, backCloses: 'narrow' });

  const setDay = hoursSetDay(hoursSetAt, i18n.language);
  const since = hoursSinceSet(totalHours, hoursSetTotal);
  const submit = () => {
    if (value != null && !save.isPending) save.mutate(value);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end sm:items-center justify-center bg-black/60 p-0 sm:p-4"
      onClick={requestClose}
      role="presentation"
    >
      <div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="printer-hours-title"
        data-testid="printer-hours-dialog"
        className="outline-none w-full sm:max-w-md max-h-[90vh] flex flex-col bg-bambu-dark-secondary border border-bambu-dark-tertiary rounded-t-2xl sm:rounded-2xl shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="shrink-0 flex items-start justify-between gap-2 p-4 sm:p-5 border-b border-bambu-dark-tertiary">
          <div className="min-w-0">
            <h2 id="printer-hours-title" className="text-lg font-semibold text-white flex items-center gap-2">
              <Clock className="w-5 h-5 text-bambu-green shrink-0" />
              {t('printers.hoursDialog.title')}
            </h2>
            <p className="text-xs text-bambu-gray mt-1 truncate">{printerName}</p>
          </div>
          <button
            type="button"
            onClick={requestClose}
            className="p-1 -mr-1 shrink-0 inline-flex items-center justify-center rounded-lg text-bambu-gray hover:text-white hover:bg-bambu-dark-tertiary any-pointer-coarse:min-w-[44px] any-pointer-coarse:min-h-[44px]"
            aria-label={t('common.close')}
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        <form
          className="flex-1 min-h-0 overflow-y-auto p-4 sm:p-5 space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
          id="printer-hours-form"
        >
          <div className="flex items-baseline justify-between gap-3">
            <span className="text-sm text-bambu-gray">{t('printers.hoursDialog.now')}</span>
            <span className="text-2xl font-semibold text-white tabular-nums" data-testid="printer-hours-now">
              {Math.round(totalHours)} h
            </span>
          </div>
          <p className="text-xs text-bambu-gray" data-testid="printer-hours-source">
            {setDay
              ? t('printers.hoursDialog.lastSet', {
                  date: setDay,
                  total: Math.round(hoursSetTotal ?? 0),
                  since: Math.round(since ?? 0),
                })
              : t('printers.hoursDialog.counted')}
          </p>

          <div>
            <label htmlFor="printer-hours-input" className="block text-sm text-white mb-1">
              {t('printers.hoursDialog.inputLabel')}
            </label>
            <div className="flex items-center gap-2">
              <input
                id="printer-hours-input"
                type="text"
                inputMode="decimal"
                autoComplete="off"
                data-autofocus
                value={text}
                onChange={(e) => setText(e.target.value)}
                aria-invalid={value == null}
                aria-describedby="printer-hours-help"
                className="w-full min-w-0 px-3 py-2 text-base bg-bambu-dark border border-bambu-dark-tertiary rounded-lg text-white tabular-nums focus:outline-none focus:border-bambu-green"
              />
              <span className="text-sm text-bambu-gray shrink-0">h</span>
            </div>
            <p id="printer-hours-help" className={`text-xs mt-1 ${value == null ? 'text-red-400' : 'text-bambu-gray'}`}>
              {value == null ? t('printers.hoursDialog.invalid') : t('printers.hoursDialog.inputHelp')}
            </p>
          </div>

          <p className="text-xs text-bambu-gray">{t('printers.hoursDialog.usedFor')}</p>
        </form>

        <div className="shrink-0 flex flex-wrap items-center justify-end gap-2 px-4 sm:px-5 py-3 border-t border-bambu-dark-tertiary">
          <Button variant="secondary" onClick={requestClose} disabled={save.isPending}>
            {t('common.cancel')}
          </Button>
          <Button type="submit" form="printer-hours-form" disabled={value == null || save.isPending}>
            {save.isPending && <Loader2 className="w-4 h-4 animate-spin" />}
            {t('common.save')}
          </Button>
        </div>
      </div>
    </div>
  );
}
