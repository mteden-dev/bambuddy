/**
 * Fork: "Why?" in the queue job details reads the decision trace (services/decision_trace).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import i18next from 'i18next';
import { initReactI18next } from 'react-i18next';

import { QueueJobWhy } from '../../components/QueueJobWhy';
import { api, type Printer, type QueueDecision } from '../../api/client';
import en from '../../i18n/locales/en';
import pl from '../../i18n/locales/pl';
import enServer from '../../i18n/serverMessages/en';
import plServer from '../../i18n/serverMessages/pl';

vi.mock('../../api/client', () => ({
  api: { getQueueDecisions: vi.fn() },
}));

const printers = [
  { id: 1, name: 'P1S-A' },
  { id: 2, name: 'P1S-B' },
] as Printer[];

function decision(over: Partial<QueueDecision>): QueueDecision {
  return {
    id: 1,
    first_seen_at: '2026-11-30T08:00:00',
    last_seen_at: '2026-11-30T08:00:00',
    repeat_count: 1,
    pass_id: 'q-abc123',
    source: 'queue',
    kind: 'queue.select',
    queue_item_id: 7,
    printer_id: null,
    outcome: 'hold',
    code: 'printing',
    summary: null,
    candidates: [],
    facts: {},
    code_version: '1.3.2+abc',
    ...over,
  };
}

async function renderWhy(lng: 'en' | 'pl') {
  const i18n = i18next.createInstance();
  await i18n.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: {
      en: { translation: { ...en, serverMessages: enServer } },
      pl: { translation: { ...pl, serverMessages: plServer } },
    },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const t = i18n.t.bind(i18n) as unknown as (key: string, options?: Record<string, unknown>) => string;
  return render(
    <QueryClientProvider client={client}>
      <QueueJobWhy itemId={7} printers={printers} t={t} />
    </QueryClientProvider>,
  );
}

describe('QueueJobWhy', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('asks for nothing until opened', async () => {
    await renderWhy('pl');
    expect(screen.getByRole('button', { name: /Dlaczego\?/ })).toHaveAttribute('aria-expanded', 'false');
    expect(api.getQueueDecisions).not.toHaveBeenCalled();
  });

  it('shows the newest decision first, with every printer and why, in Polish', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({
      code_version: 'x',
      decisions: [
        decision({
          id: 1,
          repeat_count: 40,
          last_seen_at: '2026-11-30T08:20:00',
          candidates: [
            { id: 1, name: 'P1S-A', verdict: 'rejected', code: 'printing', detail: { remaining_min: 34 } },
            { id: 2, name: 'P1S-B', verdict: 'rejected', code: 'claimed', detail: { by_item: 12 } },
          ],
        }),
        decision({
          id: 2,
          first_seen_at: '2026-11-30T08:21:00',
          outcome: 'selected',
          code: 'first_eligible',
          printer_id: 2,
          candidates: [
            { id: 1, name: 'P1S-A', verdict: 'rejected', code: 'printing', detail: { remaining_min: 13 } },
            { id: 2, name: 'P1S-B', verdict: 'chosen', code: 'first_eligible' },
          ],
        }),
      ],
    });
    await renderWhy('pl');
    fireEvent.click(screen.getByRole('button', { name: /Dlaczego\?/ }));

    const entries = await screen.findAllByTestId('queue-job-why-entry');
    expect(api.getQueueDecisions).toHaveBeenCalledWith(7);
    expect(entries).toHaveLength(2);
    expect(entries[0]).toHaveTextContent('idzie do druku');
    expect(entries[0]).toHaveTextContent('wybrana: pierwsza wolna w kolejności drukarek');
    expect(entries[1]).toHaveTextContent('czeka');
    expect(entries[1]).toHaveTextContent('40 razy');
    expect(entries[1]).toHaveTextContent('nie ta: drukuje, zostało 34 min');
    expect(entries[1]).toHaveTextContent('zajęta wcześniej w tym przebiegu, przez zadanie #12');
  });

  it('names the hours an Any job ordered printers by, and where they came from', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({
      code_version: 'x',
      decisions: [
        decision({
          outcome: 'selected',
          code: 'first_eligible',
          printer_id: 1,
          facts: { model_dispatch_order: 'fewest_hours' },
          candidates: [
            {
              id: 1,
              name: 'P1S-A',
              verdict: 'chosen',
              code: 'first_eligible',
              detail: { hours: 10.2, hours_set_at: '2026-11-30T09:30:00+00:00' },
            },
            { id: 2, name: 'P1S-B', verdict: 'not_reached', code: 'later_in_order', detail: { hours: 50.4 } },
          ],
        }),
      ],
    });
    await renderWhy('pl');
    fireEvent.click(screen.getByRole('button', { name: /Dlaczego\?/ }));
    const entry = await screen.findByTestId('queue-job-why-entry');
    expect(entry).toHaveTextContent('10 h (z drukarki, ustawione 30.11)');
    expect(entry).toHaveTextContent('50 h (licznik Bambuddy)');
  });

  it('leaves the hours out where the printer order did not go by them', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({
      code_version: 'x',
      decisions: [
        decision({
          outcome: 'selected',
          code: 'first_eligible',
          printer_id: 1,
          facts: { model_dispatch_order: 'priority' },
          candidates: [{ id: 1, name: 'P1S-A', verdict: 'chosen', code: 'first_eligible', detail: { hours: 10 } }],
        }),
      ],
    });
    await renderWhy('en');
    fireEvent.click(screen.getByRole('button', { name: /Why\?/ }));
    const entry = await screen.findByTestId('queue-job-why-entry');
    expect(entry).not.toHaveTextContent('10 h');
  });

  it('says where the planner passed over a printer rather than load a spool, by name', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({
      code_version: 'x',
      decisions: [
        decision({
          source: 'planner',
          kind: 'planner.job',
          outcome: 'planned',
          code: 'pinned',
          printer_id: 2,
          candidates: [
            { id: 2, name: 'printer #2', verdict: 'planned', code: 'pinned', detail: { no_load_on: [1] } },
            { id: 1, name: 'printer #1', verdict: 'planned', code: 'pinned', detail: { spool: 'load' } },
          ],
        }),
      ],
    });
    await renderWhy('pl');
    fireEvent.click(screen.getByRole('button', { name: /Dlaczego\?/ }));
    const entry = await screen.findByTestId('queue-job-why-entry');
    expect(entry).toHaveTextContent('nie na P1S-A: tam trzeba by założyć szpulę, ta ma filament');
    expect(entry).toHaveTextContent('trzeba założyć szpulę');
  });

  it('shows a code it does not know as it came', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({
      code_version: 'x',
      decisions: [decision({ code: 'brand_new_reason', kind: 'future.kind' })],
    });
    await renderWhy('en');
    fireEvent.click(screen.getByRole('button', { name: /Why\?/ }));
    const entry = await screen.findByTestId('queue-job-why-entry');
    expect(entry).toHaveTextContent('brand new reason');
  });

  it('says when reading the trace is not allowed', async () => {
    vi.mocked(api.getQueueDecisions).mockRejectedValue(Object.assign(new Error('Forbidden'), { status: 403 }));
    await renderWhy('pl');
    fireEvent.click(screen.getByRole('button', { name: /Dlaczego\?/ }));
    expect(await screen.findByText(/wymaga uprawnienia/)).toBeInTheDocument();
  });

  it('says when nothing is recorded yet', async () => {
    vi.mocked(api.getQueueDecisions).mockResolvedValue({ code_version: 'x', decisions: [] });
    await renderWhy('en');
    fireEvent.click(screen.getByRole('button', { name: /Why\?/ }));
    expect(await screen.findByText(/No decisions recorded/)).toBeInTheDocument();
  });

  it('has a Polish text for every English one', () => {
    const keys = (o: object, prefix = ''): string[] =>
      Object.entries(o).flatMap(([k, v]) => (typeof v === 'object' ? keys(v, `${prefix}${k}.`) : [`${prefix}${k}`]));
    expect(keys(plServer.decisions).sort()).toEqual(keys(enServer.decisions).sort());
  });
});
