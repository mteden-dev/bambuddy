/**
 * Fork: the server's English texts in the user's language.
 *
 * The API keeps its English error details and waiting reasons: tests,
 * PRODUCTS_API.md and API users read them. This turns the ones the fork sends
 * into keys under `serverMessages` (i18n/serverMessages). Anything it does not
 * know is shown as it came, so upstream messages stay as they are.
 */
import i18next from 'i18next';
import table from '../api/serverMessages.json';
import { formatWaitingReason } from './waitingReason';

export type Translate = (key: string, options?: Record<string, unknown>) => string;

interface ErrorEntry {
  text?: string;
  pattern?: string;
  key: string;
  lookup?: string;
}

const ERRORS = table.errors as ErrorEntry[];
const EXACT = new Map(ERRORS.filter((e) => e.text !== undefined).map((e) => [e.text as string, e]));
const PATTERNS = ERRORS.filter((e) => e.pattern !== undefined).map((e) => ({ re: new RegExp(e.pattern as string), entry: e }));

/** Every key the table points at under serverMessages.errors (for tests). */
export const SERVER_ERROR_KEYS = ERRORS.map((e) => e.key);

function appTranslate(): Translate | null {
  // Before i18n is up (or in a test without it) the English text is the answer.
  return i18next.isInitialized ? (i18next.t.bind(i18next) as unknown as Translate) : null;
}

/** A plan's refusal code ("offline", "model") in the words the timeline uses for it. */
function refusalReason(prefix: string, code: string, detail: string | undefined, t: Translate): string {
  if (code === 'model' && !detail) return t(`${prefix}.modelUnknown`);
  const text = t(`${prefix}.${code}`, { model: detail, location: detail, defaultValue: '' });
  if (text && text !== `${prefix}.${code}`) return text;
  return detail ? `${t(`${prefix}.other`)} (${detail})` : t(`${prefix}.other`);
}

/** One English error detail from the server in the user's language, or as it came when unknown. */
export function translateServerError(message: string, t: Translate | null = appTranslate()): string {
  if (!t) return message;
  const exact = EXACT.get(message);
  if (exact) return t(`serverMessages.errors.${exact.key}`);
  for (const { re, entry } of PATTERNS) {
    const match = re.exec(message);
    if (!match) continue;
    const params: Record<string, unknown> = { ...match.groups };
    if (entry.lookup && match.groups?.code) {
      params.reason = refusalReason(entry.lookup, match.groups.code, match.groups.detail, t);
    }
    return t(`serverMessages.errors.${entry.key}`, params);
  }
  return message;
}

// ---------------------------------------------------------------------------
// Waiting reasons. The scheduler writes one line per held job
// (print_scheduler.py): parts joined with " | ", and for a job with
// alternatives for several models, "MODEL: reason" per model joined with "; ".

const W = 'serverMessages.waiting';

type Fix = (value: string, t: Translate) => string;
const nozzleSides: Fix = (v, t) =>
  v.replace(/\(left nozzle\)/g, t(`${W}.leftNozzle`)).replace(/\(right nozzle\)/g, t(`${W}.rightNozzle`));
// Upstream 1.4.0's notes after a busy printer (``_rfid_read_hold_reason``, #3587).
const drying: Fix = (v, t) =>
  v
    .replace(/\(drying\)/g, t(`${W}.drying`))
    .replace(/\(reading AMS spools\)/g, t(`${W}.readingAmsSpools`))
    .replace(/\(kept free for a job waiting for filament\)/g, t(`${W}.keptFreeForFilament`));
// A forced filament the inventory has none of (#3590, ``_NO_STOCK_SUFFIX``).
const noStock: Fix = (v, t) => v.replace(/ \u2013 none left in inventory/g, ` \u2013 ${t(`${W}.noneLeftInInventory`)}`);
const needs: Fix = (v, t) =>
  nozzleSides(
    noStock(
      v
        .replace(/\(needs more filament\)/g, t(`${W}.needsMoreFilament`))
        .replace(/\((\d+) g left, needs (\d+) g\)/g, (_m, left: string, need: string) =>
          t(`${W}.gramsLeftNeeds`, { left, need }),
        )
        .replace(/\(needs /g, `(${t(`${W}.needsWord`)} `),
      t,
    ),
    t,
  );
const filamentsFix: Fix = (v, t) => nozzleSides(noStock(v, t), t);
// Fork: "(112 g needed, 83 g left)" after each filament a spool is too light for.
const shortAmounts: Fix = (v, t) =>
  nozzleSides(v.replace(/\((\d+) g needed, (\d+) g left\)/g, (_m, need: string, left: string) => t(`${W}.shortAmounts`, { need, left })), t);
const nozzles: Fix = (v, t) =>
  v
    .replace(/no nozzle mounted/g, t(`${W}.noNozzleMounted`))
    .replace(/, rack /g, `, ${t(`${W}.rack`)} `)
    // A side and its size, "left 0.4mm" (``describe_extruder_nozzles``, #3814).
    .replace(/\bleft (?=[\d.]+mm)/g, `${t(`${W}.sideLeft`)} `)
    .replace(/\bright (?=[\d.]+mm)/g, `${t(`${W}.sideRight`)} `);

interface Shape {
  re: RegExp;
  key: string;
  // Words of the scheduler inside a parameter ("P1S-2 (drying)").
  fix?: Record<string, Fix>;
}

// Order matters where one shape starts like another (the Offline ones).
const SHAPES: Shape[] = [
  { re: /^Offline: (?<printer>.+) — the smart plug could not power it on$/, key: 'offlinePlugFailed' },
  { re: /^Offline, no Auto On smart plug: (?<printers>.+)$/, key: 'offlineNoPlug' },
  { re: /^Offline: (?<printers>.+)$/, key: 'offline' },
  { re: /^Busy: (?<printers>.+)$/, key: 'busy', fix: { printers: drying } },
  { re: /^Waiting for plate confirmation: (?<printer>.+)$/, key: 'plateConfirmation' },
  { re: /^Waiting for filament: (?<printers>.+)$/, key: 'filament', fix: { printers: needs } },
  { re: /^No matching material\/color\. Waiting on (?<filaments>.+)$/, key: 'noMatchingFilament', fix: { filaments: filamentsFix } },
  { re: /^Needs (?<filaments>.+)$/, key: 'needs', fix: { filaments: filamentsFix } },
  // The same hold naming the printer to load it on (#3590): "003 needs PETG #408002". Not
  // upstream's filament scope hold ("This file needs a filament ...", #3522), a sensor
  // interlock ("Waiting on ..."), a reason with a colon in front, nor a sentence (backend
  // print_scheduler ``_NAMED_UNMATCHED_HOLD_RE``).
  { re: /^(?!This file |Waiting on )(?<printer>[^.|;():]{1,40}?) needs (?<filaments>.+)$/, key: 'needsOn', fix: { filaments: filamentsFix } },
  // Fork: the next job's spool is loaded but too light for it (print_scheduler ``_SHORT_AHEAD_PREFIX``).
  { re: /^Short of filament: (?<filaments>.+)$/, key: 'short', fix: { filaments: shortAmounts } },
  // Fork: a filament hold whose spool is now loaded, on a printer that could start it (print_scheduler).
  { re: /^Filament loaded — press Start$/, key: 'filamentLoaded' },
  // Fork: a job of an order whose Print is not confirmed yet (services/print_confirm ``WAITING_REASON``).
  { re: /^Waiting for its order's print to be confirmed on the Orders page$/, key: 'awaitingConfirm' },
  { re: /^Waiting on (?<sensor>.+)$/, key: 'sensor' },
  // Upstream 1.4.0: maintenance mode (#3922) and an empty plate changer.
  { re: /^Maintenance: (?<printer>.+)$/, key: 'maintenance' },
  { re: /^Plate changer empty: (?<printers>.+)$/, key: 'plateChangerEmpty' },
  // Fork: the whole queue's staggered start (services/start_stagger).
  { re: /^Staggered start: starts in (?<minutes>\d+) min \((?<group>\d+) per (?<interval>\d+) min\)$/, key: 'staggered' },
  { re: /^Its owner no longer has access to this printer — move it to another printer$/, key: 'ownerLostAccess' },
  { re: /^Every file for this job has been deleted — add a file back or remove the item$/, key: 'filesDeleted' },
  // Fork: a job pinned to a printer its file was not sliced for (services/printer_model_guard).
  {
    re: /^The file was sliced for (?<sliced>.+) and cannot be printed on (?<printer>.+) \((?<model>[^()]*)\) — move the job to a (?<target>.+) printer or cancel it$/,
    key: 'slicedForOtherPrinter',
  },
  {
    re: /^File was sliced for (?<sliced>.+), which is not compatible with (?<target>.+) — edit the item and fix its target model$/,
    key: 'slicedForOtherModel',
  },
  // Upstream's second model gate for a pinned job (#3843), behind the fork's own.
  {
    re: /^File was sliced for (?<sliced>.+), which is not compatible with (?<target>.+) — move it to a printer of a compatible model$/,
    key: 'slicedForOtherModelMove',
  },
  { re: /^The last print failed on every free matching printer$/, key: 'lastPrintFailed' },
  { re: /^No active (?<model>.+?) printers in (?<location>.+) configured$/, key: 'noActivePrintersIn' },
  { re: /^No active (?<model>.+?) printers configured$/, key: 'noActivePrinters' },
  { re: /^No available (?<model>.+?) printers in (?<location>.+)$/, key: 'noAvailablePrintersIn' },
  { re: /^No available (?<model>.+?) printers$/, key: 'noAvailablePrinters' },
  // The file prints from given sides (#3814): "No H2D has the nozzles the file prints with (left 0.4mm): ...".
  {
    re: /^No (?<model>.+?) in (?<location>.+) has the nozzles the file prints with \((?<nozzles>[^()]+)\): (?<printers>.+)$/,
    key: 'noNozzlesIn',
    fix: { nozzles, printers: nozzles },
  },
  {
    re: /^No (?<model>.+?) has the nozzles the file prints with \((?<nozzles>[^()]+)\): (?<printers>.+)$/,
    key: 'noNozzles',
    fix: { nozzles, printers: nozzles },
  },
  { re: /^No (?<model>.+?) in (?<location>.+) has a (?<nozzle>[\d.]+)mm nozzle: (?<printers>.+)$/, key: 'noNozzleIn', fix: { printers: nozzles } },
  { re: /^No (?<model>.+?) has a (?<nozzle>[\d.]+)mm nozzle: (?<printers>.+)$/, key: 'noNozzle', fix: { printers: nozzles } },
  {
    re: /^(?<printer>.+) refused to store the file — check its SD card or USB drive\. Bambuddy will retry automatically$/,
    key: 'refusedStorage',
  },
  {
    re: /^(?<printer>.+) refused the file transfer — check its access code on the Printers page\. Bambuddy will retry automatically$/,
    key: 'refusedAuth',
  },
  {
    re: /^(?<printer>.+) has no file-transfer sessions left \(421 too many connections\) — if this does not clear within a few minutes, restart the printer\. Bambuddy will retry automatically$/,
    key: 'refusedSessions',
  },
  // Fork: its file service took the connection and never answered (print_scheduler TIMEOUT).
  {
    re: /^(?<printer>.+)'s file service is not answering — if this does not clear, restart the printer\. Bambuddy will retry automatically$/,
    key: 'refusedTimeout',
  },
  { re: /^(?<printer>.+) is not accepting files — Bambuddy will retry automatically$/, key: 'refusedOther' },
  {
    re: /^No filament loaded on this printer matches the file\. It needs (?<want>.+); the printer has (?<have>.+) and no AMS\. Load the required filament on the external spool holder, or send this job to a printer that has it\.$/,
    key: 'noFilamentNoAms',
    fix: { want: nozzleSides, have: nozzleSides },
  },
];

function matchShape(text: string): { shape: Shape; groups: Record<string, string> } | null {
  for (const shape of SHAPES) {
    const match = shape.re.exec(text);
    if (match) return { shape, groups: { ...match.groups } };
  }
  return null;
}

function translateClause(clause: string, t: Translate): string {
  const found = matchShape(clause);
  if (!found) return clause;
  const params: Record<string, string> = {};
  for (const [name, value] of Object.entries(found.groups)) {
    const fix = found.shape.fix?.[name];
    params[name] = fix ? fix(value, t) : value;
  }
  return t(`${W}.${found.shape.key}`, params);
}

const translateClauses = (text: string, t: Translate) =>
  text.split(' | ').map((clause) => translateClause(clause.trim(), t)).join(' | ');

function translateModelPart(part: string, t: Translate): string {
  if (matchShape(part.split(' | ')[0].trim())) return translateClauses(part, t);
  // "P1S: Busy: P1S-2", where the model is not itself a reason.
  const prefixed = /^(?<model>[^:|]{1,40}): (?<rest>.+)$/s.exec(part);
  if (prefixed?.groups && matchShape(prefixed.groups.rest.split(' | ')[0].trim())) {
    const model = prefixed.groups.model === 'unassigned' ? t(`${W}.unassigned`) : prefixed.groups.model;
    return `${model}: ${translateClauses(prefixed.groups.rest, t)}`;
  }
  return translateClauses(part, t);
}

// A "; " that starts another model's reason ("; X1C: Busy: ..."), not one
// inside a filament list ("A (needs PLA); B (needs PETG)").
const MODEL_SEPARATOR = /; (?=[^;:|()]{1,40}: )/;

// "Loaded filament first" (#3587) ends the whole reason with one of these.
const HAS_PRIORITY_SUFFIX = ' · has priority';
const PRIORITY_IN_SUFFIX = /^(.*) · priority in (\d+) h$/s;

/** A queue job's waiting_reason in the user's language; parts it does not know stay as they are. */
export function translateWaitingReason(reason: string, t: Translate): string;
export function translateWaitingReason(reason: string | null | undefined, t: Translate): string | null | undefined;
export function translateWaitingReason(reason: string | null | undefined, t: Translate): string | null | undefined {
  if (!reason) return reason;
  let body = reason;
  let suffix = '';
  if (body.endsWith(HAS_PRIORITY_SUFFIX)) {
    body = body.slice(0, -HAS_PRIORITY_SUFFIX.length);
    suffix = t('queue.waiting.hasPriority');
  } else {
    const m = PRIORITY_IN_SUFFIX.exec(body);
    if (m) {
      body = m[1];
      suffix = t('queue.waiting.priorityIn', { hours: m[2] });
    }
  }
  // Upstream's own clauses (#3587) for a language this file does not translate:
  // its English text is left as it was and upstream's keys translate it.
  const text = formatWaitingReason(
    body
      .split(MODEL_SEPARATOR)
      .map((part) => translateModelPart(part, t))
      .join('; '),
    t,
  );
  return suffix ? `${text} · ${suffix}` : text;
}
