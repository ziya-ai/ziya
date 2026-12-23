/**
 * Cron format in words, and the pickers that write it.
 *
 * A schedule may be stored as a 5-field cron expression, but nobody should
 * have to read one.  humanizeCron turns every expression this module can
 * parse into a sentence ("Weekdays at 07:30, 12:30 and 17:30"); the
 * Schedules tab, the Schedule block and the chat tile show only that.
 * The raw text is reachable in one place, the "Advanced" flap of
 * CronScheduleFields, where parseCron's messages say what is wrong with a
 * hand-typed expression.
 *
 * Three outcomes, because the server (croniter) accepts more than this
 * module translates:
 *   ok      parsed; has a sentence
 *   opaque  syntax croniter takes and this does not translate (L, #, a
 *           wrapped range with a step); shown as "Custom schedule"
 *   error   certainly wrong (field count, empty list item, out of range)
 *
 * Pure: no React, no fetch.  Upcoming run times come from the server
 * (scheduleApi.preview), which owns time zones and croniter's semantics.
 */

const DAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const MONTH_NAMES = [
  'January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
  'September', 'October', 'November', 'December',
];
const DAY_ABBR = DAY_NAMES.map(d => d.slice(0, 3).toLowerCase());
const MONTH_ABBR = MONTH_NAMES.map(m => m.slice(0, 3).toLowerCase());

const pad = (n: number) => String(n).padStart(2, '0');
const hhmm = (h: number, m: number) => `${pad(h)}:${pad(m)}`;
const cap = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s);
const low = (s: string) => (s ? s[0].toLowerCase() + s.slice(1) : s);

export function ordinal(n: number): string {
  const v = n % 100;
  if (v >= 11 && v <= 13) return `${n}th`;
  return `${n}${['th', 'st', 'nd', 'rd'][n % 10] ?? 'th'}`;
}

/** "a", "a and b", "a, b and c". */
export function andList(xs: string[]): string {
  return xs.length <= 1 ? xs.join('') : `${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}`;
}

interface FieldSpec {
  label: string;
  min: number;
  /** Largest number accepted as written (7 for weekday). */
  max: number;
  /** Largest distinct value (6 for weekday). */
  top: number;
  names?: string[];
  nameBase?: number;
}

/** The five fields in order, with the labels the Advanced flap shows. */
export const CRON_FIELDS: ReadonlyArray<FieldSpec & { hint: string }> = [
  { label: 'minute', min: 0, max: 59, top: 59, hint: '0–59' },
  { label: 'hour', min: 0, max: 23, top: 23, hint: '0–23' },
  { label: 'day of month', min: 1, max: 31, top: 31, hint: '1–31' },
  { label: 'month', min: 1, max: 12, top: 12, names: MONTH_ABBR, nameBase: 1, hint: '1–12' },
  { label: 'weekday', min: 0, max: 7, top: 6, names: DAY_ABBR, nameBase: 0, hint: '0–6, Sun = 0' },
];

export interface CronPiece {
  lo: number;
  hi: number;
  step: number;
  /** Written as `*` (or `?`), with or without a step. */
  star: boolean;
}

export interface CronField {
  raw: string;
  /** Matches every value of the field. */
  any: boolean;
  /** Sorted, distinct; weekday 7 is folded into 0. */
  values: number[];
  pieces: CronPiece[];
}

export type CronParse =
  | { kind: 'ok'; fields: CronField[] }
  | { kind: 'opaque' }
  | { kind: 'error'; message: string; suggestion?: string };

const ITEM = /^(\*|\?|[0-9a-z]+(?:-[0-9a-z]+)?)(?:\/(\d+))?$/i;

function parseField(raw: string, spec: FieldSpec): CronField | 'opaque' | { error: string } {
  const bad = (why: string) => ({ error: `The ${spec.label} field “${raw}” ${why}.` });
  const values = new Set<number>();
  const pieces: CronPiece[] = [];
  let opaque = false;
  for (const item of raw.split(',')) {
    if (!item) {
      return bad(raw.endsWith(',') ? 'ends in a comma' : raw.startsWith(',') ? 'starts with a comma' : 'has an empty item');
    }
    const m = item.match(ITEM);
    if (!m) {
      // croniter extras (L, 1#2, 15W) are the server's to judge.
      if (/^[0-9a-z#/*?-]+$/i.test(item) && /[lw#]/i.test(item)) { opaque = true; continue; }
      return bad('is not cron format');
    }
    const step = m[2] === undefined ? 1 : +m[2];
    if (step < 1) return bad('has a step of 0');
    const star = m[1] === '*' || m[1] === '?';
    let lo = spec.min, hi = spec.top;
    if (!star) {
      const nums: number[] = [];
      for (const tok of m[1].split('-')) {
        if (/^\d+$/.test(tok)) { nums.push(+tok); continue; }
        const i = spec.names ? spec.names.indexOf(tok.toLowerCase()) : -1;
        if (i < 0) {
          if (/^[lw]$/i.test(tok)) { opaque = true; nums.length = 0; break; }
          return bad(spec.names ? `has a name it does not know (“${tok}”)` : 'is not a number');
        }
        nums.push(i + (spec.nameBase ?? 0));
      }
      if (!nums.length) continue;
      if (nums.some(n => n < spec.min || n > spec.max)) {
        return bad(`is out of range (${spec.min}–${spec.max})`);
      }
      lo = nums[0];
      // `5/15` means "from 5, every 15".
      hi = nums.length === 2 ? nums[1] : m[2] === undefined ? lo : spec.top;
    }
    if (lo > hi) {
      // A wrapped range (22-2, FRI-MON) is valid to croniter.
      if (step > 1) { opaque = true; continue; }
      for (let v = lo; v <= spec.max; v++) values.add(v);
      for (let v = spec.min; v <= hi; v++) values.add(v);
    } else {
      for (let v = lo; v <= hi; v += step) values.add(v);
    }
    pieces.push({ lo, hi, step, star });
  }
  if (opaque) return 'opaque';
  const folded = spec.max !== spec.top
    ? new Set(Array.from(values, v => (v > spec.top ? spec.min : v))) : values;
  const sorted = Array.from(folded).sort((a, b) => a - b);
  return { raw, any: sorted.length === spec.top - spec.min + 1, values: sorted, pieces };
}

/** Parse a 5-field cron expression. */
export function parseCron(expr: string | null | undefined): CronParse {
  const text = (expr || '').trim();
  if (!text) return { kind: 'error', message: 'Enter a schedule in cron format.' };
  const parts = text.split(/\s+/);
  if (parts.length !== 5) {
    const commas = parts.filter(p => p.endsWith(',') || p.startsWith(','))
      .map(p => ` “${p}” ${p.endsWith(',') ? 'ends' : 'starts'} with a comma, so the space next to it splits one field in two.`);
    const joined = text.replace(/\s*,\s*/g, ',');
    const fixed = joined !== text && parseCron(joined).kind !== 'error' ? joined : undefined;
    return {
      kind: 'error',
      message: `${parts.length} field${parts.length === 1 ? '' : 's'}, expected 5 `
        + `(minute, hour, day of month, month, weekday).${commas.join('')}`,
      ...(fixed ? { suggestion: fixed } : {}),
    };
  }
  const fields: CronField[] = [];
  let opaque = false;
  for (let i = 0; i < 5; i++) {
    const f = parseField(parts[i], CRON_FIELDS[i]);
    if (f === 'opaque') { opaque = true; continue; }
    if ('error' in f) return { kind: 'error', message: f.error };
    fields.push(f);
  }
  return opaque ? { kind: 'opaque' } : { kind: 'ok', fields };
}

/** A bare star with a step and nothing else ("every nth"): the step,
 *  else null. */
const pureStep = (f: CronField): number | null =>
  f.pieces.length === 1 && f.pieces[0].star && f.pieces[0].step > 1 ? f.pieces[0].step : null;

const contiguous = (v: number[]) => v.length > 1 && v[v.length - 1] - v[0] === v.length - 1;

function numbers(f: CronField): string {
  if (f.values.length <= 8) return andList(f.values.map(String));
  return andList(f.pieces.map(p => (p.lo === p.hi ? String(p.lo)
    : p.step > 1 ? `every ${ordinal(p.step)} from ${p.lo} to ${p.hi}` : `${p.lo} to ${p.hi}`)));
}

/** The time-of-day half: a list of clock times, or a frequency. */
function timePhrase(min: CronField, hour: CronField): { clock?: string; freq?: string } {
  const ms = pureStep(min), hs = pureStep(hour);
  const one = min.values.length === 1 ? min.values[0] : null;
  const everyMin = min.any ? 'every minute' : ms ? `every ${ms} minutes` : null;
  if (hour.any) {
    if (everyMin) return { freq: everyMin };
    if (one !== null) return { freq: one === 0 ? 'every hour' : `every hour at :${pad(one)}` };
    if (min.values.length <= 6) return { freq: `every hour at ${andList(min.values.map(v => `:${pad(v)}`))}` };
    return { freq: `at minutes ${numbers(min)} past every hour` };
  }
  if (hs && one !== null) return { freq: `every ${hs} hours${one === 0 ? '' : ` at :${pad(one)}`}` };
  if (!hs && !min.any && min.values.length * hour.values.length <= 6) {
    const times: string[] = [];
    for (const h of hour.values) for (const m of min.values) times.push(hhmm(h, m));
    return { clock: andList(times) };
  }
  const lo = hour.values[0], hi = hour.values[hour.values.length - 1];
  const range = !hs && contiguous(hour.values);
  if (everyMin) {
    if (range) return { freq: `${everyMin} from ${hhmm(lo, 0)} to ${hhmm(hi, 59)}` };
    return { freq: `${everyMin} during ${hs ? `every ${ordinal(hs)} hour` : `hours ${numbers(hour)}`}` };
  }
  if (range && one !== null) return { freq: `every hour from ${hhmm(lo, one)} to ${hhmm(hi, one)}` };
  const mins = `at minute${min.values.length === 1 ? '' : 's'} ${numbers(min)}`;
  const hours = hs ? `every ${ordinal(hs)} hour`
    : range ? `each hour from ${hhmm(lo, 0)} to ${hhmm(hi, 0)}`
      : hour.values.length <= 8 ? andList(hour.values.map(h => hhmm(h, 0))) : `hours ${numbers(hour)}`;
  return { freq: `${mins} past ${hours}` };
}

function weekdaysText(v: number[]): string {
  const key = v.join(',');
  if (key === '1,2,3,4,5') return 'Weekdays';
  if (key === '0,6') return 'Weekends';
  if (v.length >= 3 && contiguous(v)) return `${DAY_NAMES[v[0]]}s to ${DAY_NAMES[v[v.length - 1]]}s`;
  return andList(v.map(d => `${DAY_NAMES[d]}s`));
}

function monthsText(v: number[]): string {
  if (v.length >= 3 && contiguous(v)) return `${MONTH_NAMES[v[0] - 1]} to ${MONTH_NAMES[v[v.length - 1] - 1]}`;
  return andList(v.map(m => MONTH_NAMES[m - 1]));
}

/** "the 1st", "the 1st and 15th", "the 1st to 7th", "every 2nd day". */
function monthDaysText(f: CronField): string {
  const v = f.values;
  if (v.length >= 3 && contiguous(v)) return `the ${ordinal(v[0])} to ${ordinal(v[v.length - 1])}`;
  if (v.length <= 4) return `the ${andList(v.map(ordinal))}`;
  const s = pureStep(f);
  return s ? `every ${ordinal(s)} day` : `days ${numbers(f)}`;
}

function sentence(f: CronField[]): string {
  const [min, hour, dom, mon, dow] = f;
  // lead opens a clock-time sentence ("Weekdays at 09:30"); tail follows a
  // frequency ("Every 15 minutes, weekdays").
  let lead = 'Daily', tail = '', monthsSaid = false;
  if (!dom.any && !dow.any) {
    // Both set: cron fires when EITHER matches.
    tail = `on ${monthDaysText(dom)} of the month and on ${weekdaysText(dow.values)}`;
    lead = cap(tail);
  } else if (!dow.any) {
    lead = weekdaysText(dow.values);
    tail = /^Week/.test(lead) ? low(lead) : lead;
  } else if (!dom.any) {
    const d = monthDaysText(dom);
    if (!mon.any) {
      monthsSaid = true;
      tail = `on ${d} of ${monthsText(mon.values)}`;
      lead = dom.values.length === 1 && mon.values.length === 1 ? `Yearly ${tail}` : cap(`${d} of ${monthsText(mon.values)}`);
    } else {
      tail = `on ${d} of the month`;
      lead = dom.values.length === 1 ? `Monthly on ${d}` : cap(tail);
    }
  }
  const months = !mon.any && !monthsSaid ? ` in ${monthsText(mon.values)}` : '';
  const t = timePhrase(min, hour);
  if (t.clock) return `${lead} at ${t.clock}${months}`;
  return cap(`${t.freq}${tail ? `, ${tail}` : ''}${months}`);
}

/** The expression as a sentence.  Never the raw text: an expression this
 *  module cannot translate reads "Custom schedule", a broken one
 *  "Unreadable schedule". */
export function humanizeCron(expr: string | null | undefined): string {
  const p = parseCron(expr);
  if (p.kind === 'error') return 'Unreadable schedule';
  if (p.kind === 'opaque') return 'Custom schedule';
  return sentence(p.fields);
}

// -- pickers -------------------------------------------------------------------

/** "On days at times": chosen weekdays, at one or more hours sharing one
 *  minute (a single cron expression cannot say 07:30 and 09:15). */
export interface DaysTimes {
  /** 0 = Sunday … 6 = Saturday, sorted. */
  days: number[];
  hours: number[];
  minute: number;
}

/** "Monthly": one day of the month at one time. */
export interface MonthlyAt {
  day: number;
  hour: number;
  minute: number;
}

const plainNumbers = (f: CronField) => f.pieces.every(p => p.lo === p.hi);

export function cronToDaysTimes(expr: string | null | undefined): DaysTimes | null {
  const p = parseCron(expr);
  if (p.kind !== 'ok') return null;
  const [min, hour, dom, mon, dow] = p.fields;
  if (!dom.any || !mon.any || min.values.length !== 1 || hour.any || !plainNumbers(hour)) return null;
  if (dow.pieces.some(x => x.step > 1)) return null;
  return { days: dow.values, hours: hour.values, minute: min.values[0] };
}

export function daysTimesToCron(d: DaysTimes): string {
  const days = Array.from(new Set(d.days)).sort((a, b) => a - b);
  const key = days.join(',');
  const dow = days.length === 7 ? '*' : key === '1,2,3,4,5' ? '1-5' : key;
  const hours = Array.from(new Set(d.hours)).sort((a, b) => a - b).join(',');
  return `${d.minute} ${hours} * * ${dow}`;
}

export function cronToMonthly(expr: string | null | undefined): MonthlyAt | null {
  const p = parseCron(expr);
  if (p.kind !== 'ok') return null;
  const [min, hour, dom, mon, dow] = p.fields;
  if (!mon.any || !dow.any) return null;
  if (min.values.length !== 1 || hour.values.length !== 1 || dom.values.length !== 1) return null;
  return { day: dom.values[0], hour: hour.values[0], minute: min.values[0] };
}

export const monthlyToCron = (m: MonthlyAt): string => `${m.minute} ${m.hour} ${m.day} * *`;

/** "HH:MM" -> [hour, minute], or null. */
export function parseClock(t: string | null | undefined): [number, number] | null {
  const m = (t || '').match(/^([01]\d|2[0-3]):([0-5]\d)$/);
  return m ? [+m[1], +m[2]] : null;
}

/** The picker's times as "HH:MM", in order. */
export const timesOf = (d: DaysTimes): string[] => d.hours.map(h => hhmm(h, d.minute));

/** Add a time to the picker.  With no time left any minute is taken;
 *  otherwise the new time must share the minute, and the reason says so. */
export function addTime(d: DaysTimes, t: string): { next: DaysTimes } | { error: string } {
  const c = parseClock(t);
  if (!c) return { error: 'Enter a time as HH:MM (24-hour).' };
  const [h, m] = c;
  if (m !== d.minute && d.hours.length > 0) {
    return {
      error: `${t} was not added: the times of one schedule share their minutes past the hour (:${pad(d.minute)}).`,
    };
  }
  return { next: { ...d, minute: m, hours: Array.from(new Set([...d.hours, h])).sort((a, b) => a - b) } };
}

/** What the schedule form shows selected.  `custom` is a cron expression
 *  neither picker can show; it has no button of its own. */
export type CadenceTab = 'interval' | 'daily_at' | 'days' | 'monthly' | 'at' | 'custom';

interface CadenceLike {
  schedule_mode?: string | null;
  schedule_cron?: string | null;
  schedule_daily_at?: string | null;
}

export function cadenceTab(c: CadenceLike | null | undefined): CadenceTab {
  const mode = c?.schedule_mode ?? 'interval';
  if (mode !== 'cron') return mode as CadenceTab;
  if (cronToDaysTimes(c?.schedule_cron)) return 'days';
  if (cronToMonthly(c?.schedule_cron)) return 'monthly';
  return 'custom';
}

/** The fields to set when the user picks a kind of schedule.  The two
 *  pickers are stored as cron; a daily time carries over to them. */
export function tabPatch(
  tab: Exclude<CadenceTab, 'custom'>, current?: CadenceLike | null,
): { schedule_mode: 'interval' | 'daily_at' | 'at' | 'cron'; schedule_cron?: string } {
  if (tab !== 'days' && tab !== 'monthly') return { schedule_mode: tab };
  const [h, m] = (current?.schedule_mode === 'daily_at' && parseClock(current.schedule_daily_at)) || [9, 0];
  return {
    schedule_mode: 'cron',
    schedule_cron: tab === 'days'
      ? daysTimesToCron({ days: [1, 2, 3, 4, 5], hours: [h], minute: m })
      : monthlyToCron({ day: 1, hour: h, minute: m }),
  };
}

/** Hover text for a row whose cadence is stored as cron, so the exact
 *  expression is reachable without being the thing on screen. */
export function cronTitle(c: CadenceLike | null | undefined): string | undefined {
  return c?.schedule_mode === 'cron' && c.schedule_cron ? `Cron format: ${c.schedule_cron}` : undefined;
}
