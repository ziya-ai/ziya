/**
 * The part of a schedule form that is stored as cron format, without
 * making anyone read cron format.
 *
 *   On   [Mon][Tue][Wed][Thu][Fri][Sat][Sun]
 *   At   07:30 x  12:30 x  17:30 x  [__:__] [Add time]
 *   > Advanced: edit as cron format          (closed)
 *
 * Shared by the Schedules tab's "Change schedule" dialog (SchedulesPanel)
 * and the Schedule block in the card editor (ScheduleBlockEditor), so a
 * schedule is entered the same way in both.  The value is the cron
 * expression itself; which picker shows is derived from it (cronText.ts),
 * so there is no second copy of the schedule to fall out of step.
 *
 * The raw expression lives only in the Advanced flap, which explains what
 * cron format is, labels the five fields, and says the expression back in
 * words.  It opens by itself only for an expression that cannot be read.
 */
import React from 'react';
import { Button, Input, InputNumber, Tag } from 'antd';
import {
  CRON_FIELDS, addTime, cronToDaysTimes, cronToMonthly, daysTimesToCron, humanizeCron,
  monthlyToCron, ordinal, parseClock, parseCron, timesOf,
  type DaysTimes, type MonthlyAt,
} from './cronText';

// Monday first, as the week is read; the values are cron's (Sunday = 0).
const DAY_BUTTONS: ReadonlyArray<[number, string]> = [
  [1, 'Mon'], [2, 'Tue'], [3, 'Wed'], [4, 'Thu'], [5, 'Fri'], [6, 'Sat'], [0, 'Sun'],
];

const label: React.CSSProperties = { fontSize: 12, opacity: 0.7, marginBottom: 4 };
const note: React.CSSProperties = { fontSize: 12, opacity: 0.7 };
const row: React.CSSProperties = { display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' };
const mono: React.CSSProperties = { fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' };
const pad = (n: number) => String(n).padStart(2, '0');

type OnCron = (cron: string) => void;

const DaysTimesPicker: React.FC<{ value: DaysTimes; onChange: OnCron }> = ({ value, onChange }) => {
  const [draft, setDraft] = React.useState('');
  const [refused, setRefused] = React.useState<string | null>(null);
  const put = (d: DaysTimes) => { setRefused(null); onChange(daysTimesToCron(d)); };
  const toggleDay = (day: number) => {
    const on = value.days.includes(day);
    // The last day stays on: no days is not a schedule, and the
    // expression could not record it.
    if (on && value.days.length === 1) return;
    put({ ...value, days: on ? value.days.filter(d => d !== day) : [...value.days, day] });
  };
  const add = () => {
    const r = addTime(value, draft);
    if ('error' in r) { setRefused(r.error); return; }
    setDraft('');
    put(r.next);
  };
  const times = timesOf(value);
  return (
    <div data-testid="cron-days-picker" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div>
        <div style={label}>On</div>
        <div style={{ ...row, gap: 4 }}>
          {DAY_BUTTONS.map(([d, name]) => (
            <Button key={d} size="small" style={{ minWidth: 46 }}
              type={value.days.includes(d) ? 'primary' : 'default'}
              aria-pressed={value.days.includes(d)} onClick={() => toggleDay(d)}>
              {name}
            </Button>
          ))}
        </div>
      </div>
      <div>
        <div style={label}>At</div>
        <div style={row}>
          {times.length === 1 ? (
            // A lone time is edited in place, hour and minute both.
            <Input type="time" size="small" style={{ width: 120 }} aria-label="Time" value={times[0]}
              onChange={e => {
                const c = parseClock(e.target.value);
                if (c) put({ ...value, hours: [c[0]], minute: c[1] });
              }} />
          ) : times.map((t, i) => (
            <Tag key={t} closable style={{ marginInlineEnd: 0 }}
              onClose={e => {
                e.preventDefault();
                put({ ...value, hours: value.hours.filter((_, j) => j !== i) });
              }}>
              {t}
            </Tag>
          ))}
          <Input type="time" size="small" style={{ width: 120 }} aria-label="Another time" value={draft}
            onChange={e => { setDraft(e.target.value); setRefused(null); }} onPressEnter={add} />
          <Button size="small" disabled={!parseClock(draft)} onClick={add}>Add time</Button>
        </div>
        {refused && (
          <div data-testid="cron-time-refused" style={{ fontSize: 12, color: '#d48806', marginTop: 4 }}>{refused}</div>
        )}
      </div>
    </div>
  );
};

const MonthlyPicker: React.FC<{ value: MonthlyAt; onChange: OnCron }> = ({ value, onChange }) => (
  <div data-testid="cron-monthly-picker">
    <div style={row}>
      <span>On day</span>
      <InputNumber size="small" min={1} max={31} precision={0} value={value.day} aria-label="Day of the month"
        onChange={v => { if (typeof v === 'number') onChange(monthlyToCron({ ...value, day: v })); }} />
      <span>of every month at</span>
      <Input type="time" size="small" style={{ width: 120 }} aria-label="Time"
        value={`${pad(value.hour)}:${pad(value.minute)}`}
        onChange={e => {
          const c = parseClock(e.target.value);
          if (c) onChange(monthlyToCron({ ...value, hour: c[0], minute: c[1] }));
        }} />
    </div>
    {value.day > 28 && (
      <div style={{ ...note, marginTop: 4 }}>A month with no {ordinal(value.day)} is skipped.</div>
    )}
  </div>
);

/** The only place the expression itself is shown or typed. */
export const CronAdvanced: React.FC<{ cron: string; onChange: OnCron }> = ({ cron, onChange }) => {
  // Open at first only when there is something to fix.  Afterwards the
  // flap is the user's: React leaves `open` alone while this stays equal.
  const [openAtFirst] = React.useState(() => parseCron(cron).kind === 'error');
  const p = parseCron(cron);
  const parts = cron.trim().split(/\s+/).filter(Boolean);
  return (
    <details data-testid="cron-advanced" open={openAtFirst || undefined}
      style={{ borderTop: '1px solid rgba(128,128,128,0.22)', paddingTop: 8 }}>
      <summary style={{ cursor: 'pointer', ...note }}>Advanced: edit as cron format</summary>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 10 }}>
        <div style={note}>
          Cron format is a five-part shorthand for schedules, used by Unix schedulers. Most
          schedules do not need it: the choices above write it for you. Editing it here replaces them.
        </div>
        <Input size="small" style={mono} spellCheck={false} aria-label="Schedule in cron format"
          value={cron} onChange={e => onChange(e.target.value)} />
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(5, 1fr)', gap: 4, textAlign: 'center' }}>
          {CRON_FIELDS.map((f, i) => (
            <div key={f.label}>
              <div style={{ ...mono, border: '1px solid rgba(128,128,128,0.3)', borderRadius: 4, padding: '2px 0',
                overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {parts[i] ?? '—'}
              </div>
              <div style={{ fontSize: 11, opacity: 0.7 }}>{f.label}<br />{f.hint}</div>
            </div>
          ))}
        </div>
        <div style={note}>
          <code>*</code> any · <code>a,b</code> list · <code>a-b</code> range · <code>*/n</code> every n
        </div>
        {p.kind === 'error' && (
          <div data-testid="cron-problem" style={{ fontSize: 12, color: '#cf1322' }}>
            {p.message}
            {p.suggestion && (
              <> Did you mean <a role="button" style={mono} onClick={() => onChange(p.suggestion!)}>{p.suggestion}</a>?</>
            )}
          </div>
        )}
        {p.kind === 'opaque' && (
          <div style={note}>This uses cron syntax that cannot be put into words here. It is checked when you save.</div>
        )}
        {p.kind === 'ok' && (
          <div data-testid="cron-means" style={{ fontSize: 12 }}>Means: <b>{humanizeCron(cron)}</b></div>
        )}
      </div>
    </details>
  );
};

export const CronScheduleFields: React.FC<{ cron: string; onChange: OnCron }> = ({ cron, onChange }) => {
  const days = cronToDaysTimes(cron);
  const monthly = days ? null : cronToMonthly(cron);
  return (
    <div data-testid="cron-schedule-fields" style={{ display: 'flex', flexDirection: 'column', gap: 10, width: '100%' }}>
      {days && <DaysTimesPicker value={days} onChange={onChange} />}
      {monthly && <MonthlyPicker value={monthly} onChange={onChange} />}
      {!days && !monthly && (
        <div data-testid="cron-custom-notice" style={note}>
          {parseCron(cron).kind === 'error'
            ? 'This schedule cannot be read. Fix it under Advanced, or choose a kind of schedule above to replace it.'
            : 'This schedule is more specific than the choices above can show. Keep it as it is, adjust it under '
              + 'Advanced, or choose a kind of schedule above to replace it.'}
        </div>
      )}
      {/* Always the last child, so it keeps its open state and the caret
          while typing moves the expression between the pickers above. */}
      <CronAdvanced cron={cron} onChange={onChange} />
    </div>
  );
};

export default CronScheduleFields;
