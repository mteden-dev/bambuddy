// Fork: scheduler reasons that are new or reworded in upstream 1.4.0 reached a
// Polish user in English, whole or in part, until the fork's translator
// (utils/serverMessages.ts) knew their shape.
import { describe, it, expect } from 'vitest';
import i18next from 'i18next';
import en from '../../i18n/locales/en';
import pl from '../../i18n/locales/pl';
import enServer from '../../i18n/serverMessages/en';
import plServer from '../../i18n/serverMessages/pl';
import { translateWaitingReason, type Translate } from '../../utils/serverMessages';

async function plT(): Promise<Translate> {
  const instance = i18next.createInstance();
  await instance.init({
    lng: 'pl',
    fallbackLng: 'en',
    resources: {
      en: { translation: { ...en, serverMessages: enServer } },
      pl: { translation: { ...pl, serverMessages: plServer } },
    },
    interpolation: { escapeValue: false },
  });
  return instance.t.bind(instance) as unknown as Translate;
}

// [reason as print_scheduler.py writes it on HEAD, English words that must not survive]
const CASES: [string, RegExp][] = [
  ['Maintenance: 003', /Maintenance/], // #3922
  ['Plate changer empty: 003', /Plate changer empty/],
  ['Busy: 003 (reading AMS spools)', /reading AMS spools/], // _rfid_read_hold_reason
  ['Busy: 003 (kept free for a job waiting for filament)', /kept free/], // #3587
  ['Waiting for filament: 003 (needs more filament)', /more filament/], // #3659, half translated
  ['Waiting for filament: PLA (20 g left, needs 300 g)', /g left, needs/], // _describe_deficit
  ['Waiting for filament: PLA #FFFFFF – none left in inventory', /none left in inventory/], // #3590
  ['No H2D has the nozzles the file prints with (left 0.4mm): H2D-1 (left 0.6mm)', /has the nozzles/], // #3814
  ['File was sliced for H2S, which is not compatible with P1S — move it to a printer of a compatible model', /File was sliced/], // #3843 gate
];

describe('1.4.0 waiting reasons in Polish', () => {
  it('reads them whole', async () => {
    const t = await plT();
    expect(translateWaitingReason('Maintenance: 003', t)).toBe('Konserwacja: 003');
    expect(translateWaitingReason('Waiting for filament: PLA (20 g left, needs 300 g)', t)).toBe(
      'Czeka na filament: PLA (zostało 20 g, potrzeba 300 g)',
    );
  });

  it.each(CASES)('%s', async (reason, english) => {
    const t = await plT();
    expect(translateWaitingReason(reason, t)).not.toMatch(english);
  });

  it('reads a sensor that "needs" something as a sensor, not a filament hold', async () => {
    const t = await plT();
    expect(translateWaitingReason('Waiting on Door sensor needs closing', t)).not.toMatch(/filamentu/);
  });

  it('still translates the ones the fork knew (control)', async () => {
    const t = await plT();
    expect(translateWaitingReason('003 needs PETG #408002', t)).toBe('003 potrzebuje filamentu: PETG #408002');
    expect(
      translateWaitingReason(
        'The file was sliced for H2S and cannot be printed on 003 (P1S) — move the job to a H2S printer or cancel it',
        t,
      ),
    ).toMatch(/^Plik pocięto dla H2S/);
  });
});
