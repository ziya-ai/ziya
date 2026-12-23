/**
 * Cron format in words (cronText.ts).
 *
 * The Schedules tab showed `cron 30 7,12,17 * * 1-5` for any expression
 * that was not one of a dozen fixed shapes, and the only way to enter a
 * schedule with several times was to type one.  Every expression this
 * module parses now reads as a sentence, and the two pickers ("on days at
 * times", "monthly") write the expression so nobody types it.
 *
 * The expected fire days in comments were checked against croniter, which
 * is what the server runs.
 */
import {
  addTime, cadenceTab, cronTitle, cronToDaysTimes, cronToMonthly, daysTimesToCron,
  humanizeCron, monthlyToCron, parseCron, tabPatch, timesOf,
} from '../cronText';

describe('humanizeCron', () => {
  it.each([
    // the expression that started this
    ['30 7,12,17 * * 1-5', 'Weekdays at 07:30, 12:30 and 17:30'],
    // shapes the first version already handled
    ['0 6 * * 1', 'Mondays at 06:00'],
    ['0 6 * * 7', 'Sundays at 06:00'],
    ['0 10 * * 0,6', 'Weekends at 10:00'],
    ['0 6 * * 1,4', 'Mondays and Thursdays at 06:00'],
    ['15 3 * * *', 'Daily at 03:15'],
    ['0 0 1 * *', 'Monthly on the 1st at 00:00'],
    ['*/15 * * * *', 'Every 15 minutes'],
    ['* * * * *', 'Every minute'],
    ['0 * * * *', 'Every hour'],
    ['30 * * * *', 'Every hour at :30'],
    ['0 */6 * * *', 'Every 6 hours'],
    ['15 */6 * * *', 'Every 6 hours at :15'],
    // lists, ranges and steps
    ['0,30 9 * * *', 'Daily at 09:00 and 09:30'],
    ['*/15 9-17 * * 1-5', 'Every 15 minutes from 09:00 to 17:59, weekdays'],
    ['0 9-17 * * *', 'Every hour from 09:00 to 17:00'],
    ['5,35 * * * *', 'Every hour at :05 and :35'],
    ['5,35 */3 1-7 * *', 'At minutes 5 and 35 past every 3rd hour, on the 1st to 7th of the month'],
    ['0 6 * * 1-4', 'Mondays to Thursdays at 06:00'],
    ['0 9 1,15 * *', 'On the 1st and 15th of the month at 09:00'],
    // months
    ['0 6 1 1,4,7,10 *', 'The 1st of January, April, July and October at 06:00'],
    ['0 0 1 */3 *', 'The 1st of January, April, July and October at 00:00'],
    ['0 6 1 1 *', 'Yearly on the 1st of January at 06:00'],
    ['0 6 * 1 *', 'Daily at 06:00 in January'],
    ['0 6 * 6-8 1', 'Mondays at 06:00 in June to August'],
    // names, `?`, `5/15`, a wrapped range: all valid to croniter
    ['0 6 * JAN,apr MON-FRI', 'Weekdays at 06:00 in January and April'],
    ['0 6 ? * sun', 'Sundays at 06:00'],
    ['0 6 * * 5-1', 'Sundays, Mondays, Fridays and Saturdays at 06:00'],
    ['0 6 * * 0-7', 'Daily at 06:00'],
    // day-of-month AND weekday both set fire on either (croniter: Mon 14,
    // 21, 28 Dec, then Fri 1 Jan), so the sentence says "and on".
    ['0 6 1-7 * 1', 'On the 1st to 7th of the month and on Mondays at 06:00'],
  ])('%s -> %s', (expr, text) => {
    expect(humanizeCron(expr)).toBe(text);
  });

  it('`5/15` starts at 5 and runs to the end of the hour', () => {
    const p = parseCron('5/15 * * * *');
    expect(p.kind === 'ok' && p.fields[0].values).toEqual([5, 20, 35, 50]);
  });

  it('never shows the expression: untranslated syntax and broken text get a label', () => {
    for (const expr of ['0 6 L * *', '0 6 * * 1#2', '0 22-2/2 * * *']) {
      expect(parseCron(expr).kind).toBe('opaque');
      expect(humanizeCron(expr)).toBe('Custom schedule');
    }
    for (const expr of ['0 3 * *', '61 * * * *', '', '0 6 * * 1,']) {
      expect(humanizeCron(expr)).toBe('Unreadable schedule');
    }
    // A month name containing L is a name, not croniter's "last".
    expect(humanizeCron('0 6 1 jul *')).toBe('Yearly on the 1st of July at 06:00');
  });
});

describe('parseCron errors', () => {
  const err = (expr: string) => {
    const p = parseCron(expr);
    if (p.kind !== 'error') throw new Error(`${expr} parsed as ${p.kind}`);
    return p;
  };

  it('a space after a comma: says how many fields, which one, and offers the fix', () => {
    const p = err('30 7, 12,17 * * 1-5');
    expect(p.message).toMatch(/^6 fields, expected 5/);
    expect(p.message).toMatch(/“7,” ends with a comma/);
    expect(p.suggestion).toBe('30 7,12,17 * * 1-5');
    // The suggestion is itself readable.
    expect(humanizeCron(p.suggestion)).toBe('Weekdays at 07:30, 12:30 and 17:30');
  });

  it('offers no fix when joining commas does not give a valid expression', () => {
    expect(err('0 3 * *').suggestion).toBeUndefined();
    expect(err('0 3 * *').message).toMatch(/^4 fields, expected 5/);
  });

  it('names the field and the reason', () => {
    expect(err('61 * * * *').message).toBe('The minute field “61” is out of range (0–59).');
    expect(err('0 24 * * *').message).toMatch(/hour field “24” is out of range \(0–23\)/);
    expect(err('0 6 0 * *').message).toMatch(/day of month field “0” is out of range/);
    expect(err('0 6 * * 1,').message).toBe('The weekday field “1,” ends in a comma.');
    expect(err('*/0 * * * *').message).toMatch(/minute field .* has a step of 0/);
    expect(err('0 6 * * xyz').message).toMatch(/weekday field .* name it does not know/);
    expect(err('0 6 * 1.5 *').message).toMatch(/month field .* is not cron format/);
    expect(err('   ').message).toMatch(/Enter a schedule/);
  });
});

describe('pickers', () => {
  it('reads the days and times of an expression and writes it back unchanged', () => {
    const d = cronToDaysTimes('30 7,12,17 * * 1-5');
    expect(d).toEqual({ days: [1, 2, 3, 4, 5], hours: [7, 12, 17], minute: 30 });
    expect(timesOf(d!)).toEqual(['07:30', '12:30', '17:30']);
    expect(daysTimesToCron(d!)).toBe('30 7,12,17 * * 1-5');
  });

  it('writes every day as *, weekdays as 1-5, anything else as a list', () => {
    expect(daysTimesToCron({ days: [6, 0, 1, 2, 3, 4, 5], hours: [9], minute: 0 })).toBe('0 9 * * *');
    expect(daysTimesToCron({ days: [1, 3, 5], hours: [17, 9, 9], minute: 5 })).toBe('5 9,17 * * 1,3,5');
    expect(cronToDaysTimes('0 9 * * *')!.days).toEqual([0, 1, 2, 3, 4, 5, 6]);
    // Sunday written as 7 is day 0.
    expect(cronToDaysTimes('0 9 * * 7')!.days).toEqual([0]);
  });

  it('leaves to Advanced what a list of days and times cannot say', () => {
    for (const expr of [
      '*/15 9-17 * * 1-5', '0 */6 * * *', '0 9-17 * * *', '0,30 9 * * *', '0 6 1 * *',
      '0 6 * 1 *', '0 6 * * 1-5/2', '0 * * * *', '0 6 L * *', '0 3 * *',
    ]) {
      expect(cronToDaysTimes(expr)).toBeNull();
    }
  });

  it('monthly is one day at one time, round-tripped', () => {
    expect(cronToMonthly('30 6 15 * *')).toEqual({ day: 15, hour: 6, minute: 30 });
    expect(monthlyToCron({ day: 15, hour: 6, minute: 30 })).toBe('30 6 15 * *');
    for (const expr of ['0 6 1,15 * *', '0 6 1 1 *', '0 6 1 * 1', '0 6,7 1 * *', '0 6 * * *']) {
      expect(cronToMonthly(expr)).toBeNull();
    }
  });

  it('adding a time keeps one shared minute and says why it refused', () => {
    const d = { days: [1], hours: [7, 12], minute: 30 };
    expect(addTime(d, '17:30')).toEqual({ next: { days: [1], hours: [7, 12, 17], minute: 30 } });
    // Already present: no duplicate.
    expect(addTime(d, '07:30')).toEqual({ next: d });
    const refused = addTime(d, '09:15');
    expect('error' in refused && refused.error).toMatch(/09:15 was not added.*\(:30\)/);
    expect('error' in addTime(d, '9:15')).toBe(true);
    // With no time left, any minute is accepted.
    expect(addTime({ days: [1], hours: [], minute: 30 }, '09:15'))
      .toEqual({ next: { days: [1], hours: [9], minute: 15 } });
  });
});

describe('cadenceTab / tabPatch', () => {
  it('shows a stored cron expression under the picker that can edit it', () => {
    expect(cadenceTab({ schedule_mode: 'cron', schedule_cron: '30 7,12,17 * * 1-5' })).toBe('days');
    expect(cadenceTab({ schedule_mode: 'cron', schedule_cron: '0 6 1 * *' })).toBe('monthly');
    expect(cadenceTab({ schedule_mode: 'cron', schedule_cron: '*/15 9-17 * * 1-5' })).toBe('custom');
    expect(cadenceTab({ schedule_mode: 'cron', schedule_cron: 'nonsense' })).toBe('custom');
    expect(cadenceTab({ schedule_mode: 'daily_at' })).toBe('daily_at');
    expect(cadenceTab(null)).toBe('interval');
  });

  it('choosing a picker stores a cron expression that picker can read back', () => {
    const days = tabPatch('days');
    expect(days).toEqual({ schedule_mode: 'cron', schedule_cron: '0 9 * * 1-5' });
    expect(cadenceTab(days)).toBe('days');
    const monthly = tabPatch('monthly');
    expect(monthly).toEqual({ schedule_mode: 'cron', schedule_cron: '0 9 1 * *' });
    expect(cadenceTab(monthly)).toBe('monthly');
    // A daily time carries over rather than resetting to 09:00.
    expect(tabPatch('days', { schedule_mode: 'daily_at', schedule_daily_at: '06:45' }).schedule_cron)
      .toBe('45 6 * * 1-5');
    expect(tabPatch('interval')).toEqual({ schedule_mode: 'interval' });
  });

  it('the hover text carries the expression, and only for a cron cadence', () => {
    expect(cronTitle({ schedule_mode: 'cron', schedule_cron: '0 6 * * 1' })).toBe('Cron format: 0 6 * * 1');
    expect(cronTitle({ schedule_mode: 'daily_at' })).toBeUndefined();
  });
});
