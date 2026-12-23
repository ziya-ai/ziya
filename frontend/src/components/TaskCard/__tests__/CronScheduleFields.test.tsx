/**
 * The schedule pickers (CronScheduleFields): days and times as buttons and
 * chips, a monthly day, and cron format only inside a closed "Advanced"
 * flap that explains itself.  Rendered, because the point is what is on
 * screen: the dialog used to offer a bare text box with a cron expression
 * as its placeholder.
 */
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { CronScheduleFields } from '../CronScheduleFields';

const Host: React.FC<{ initial: string; seen: string[] }> = ({ initial, seen }) => {
  const [cron, setCron] = React.useState(initial);
  return <CronScheduleFields cron={cron} onChange={c => { seen.push(c); setCron(c); }} />;
};

describe('CronScheduleFields', () => {
  it('shows days and times as buttons and chips, with cron format behind a closed flap', () => {
    render(<Host initial="30 7,12,17 * * 1-5" seen={[]} />);
    expect(screen.getByTestId('cron-days-picker')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Mon' }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByRole('button', { name: 'Sat' }).getAttribute('aria-pressed')).toBe('false');
    for (const t of ['07:30', '12:30', '17:30']) expect(screen.getByText(t)).toBeTruthy();
    const flap = screen.getByTestId('cron-advanced') as HTMLDetailsElement;
    expect(flap.open).toBe(false);
    expect(flap.textContent).toMatch(/Cron format is a five-part shorthand/);
    expect(screen.getByTestId('cron-means').textContent).toBe('Means: Weekdays at 07:30, 12:30 and 17:30');
  });

  it('toggling a day and adding a time write the expression', () => {
    const seen: string[] = [];
    render(<Host initial="30 7 * * 1-5" seen={seen} />);
    fireEvent.click(screen.getByRole('button', { name: 'Sat' }));
    expect(seen[seen.length - 1]).toBe('30 7 * * 1,2,3,4,5,6');
    fireEvent.change(screen.getByLabelText('Another time'), { target: { value: '12:30' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add time' }));
    expect(seen[seen.length - 1]).toBe('30 7,12 * * 1,2,3,4,5,6');
    // A different minute is refused, with the reason, and nothing is written.
    const n = seen.length;
    fireEvent.change(screen.getByLabelText('Another time'), { target: { value: '09:15' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add time' }));
    expect(seen.length).toBe(n);
    expect(screen.getByTestId('cron-time-refused').textContent).toMatch(/09:15 was not added/);
  });

  it('the last day cannot be switched off', () => {
    const seen: string[] = [];
    render(<Host initial="0 9 * * 1" seen={seen} />);
    fireEvent.click(screen.getByRole('button', { name: 'Mon' }));
    expect(seen).toEqual([]);
  });

  it('monthly shows a day and a time', () => {
    const seen: string[] = [];
    render(<Host initial="0 9 31 * *" seen={seen} />);
    expect(screen.getByTestId('cron-monthly-picker').textContent).toMatch(/A month with no 31st is skipped/);
    fireEvent.change(screen.getByLabelText('Time'), { target: { value: '06:45' } });
    expect(seen[seen.length - 1]).toBe('45 6 31 * *');
  });

  it('a schedule no picker can show is described, not dumped; Advanced stays closed', () => {
    render(<Host initial="*/15 9-17 * * 1-5" seen={[]} />);
    expect(screen.getByTestId('cron-custom-notice').textContent).toMatch(/more specific than the choices above/);
    expect(screen.queryByTestId('cron-days-picker')).toBeNull();
    expect((screen.getByTestId('cron-advanced') as HTMLDetailsElement).open).toBe(false);
  });

  it('a broken expression opens Advanced, says what is wrong, and one click fixes it', () => {
    const seen: string[] = [];
    render(<Host initial="30 7, 12,17 * * 1-5" seen={seen} />);
    const flap = screen.getByTestId('cron-advanced') as HTMLDetailsElement;
    expect(flap.open).toBe(true);
    expect(screen.getByTestId('cron-problem').textContent).toMatch(/6 fields, expected 5/);
    fireEvent.click(screen.getByText('30 7,12,17 * * 1-5'));
    expect(seen).toEqual(['30 7,12,17 * * 1-5']);
    // Fixed: the picker takes over, and the flap is still the same element.
    expect(screen.getByTestId('cron-days-picker')).toBeTruthy();
    expect(screen.getByTestId('cron-advanced')).toBe(flap);
  });

  it('typing in Advanced moves between pickers without remounting the field', () => {
    render(<Host initial="0 9 * * 1-5" seen={[]} />);
    const input = screen.getByLabelText('Schedule in cron format');
    fireEvent.change(input, { target: { value: '0 9 1 * *' } });
    expect(screen.getByTestId('cron-monthly-picker')).toBeTruthy();
    expect(screen.getByLabelText('Schedule in cron format')).toBe(input);
  });
});
