/**
 * Wiring for the Schedules surface.  Static source assertions, as in
 * jobRailWiring.test.ts: the API, the panel and the helpers can each be
 * right while nothing opens them -- which is exactly how the schedule
 * registry first shipped with no way to reach it.
 *
 * Schedules live as a tab of the Task Cards dialog (Tasks -> Schedules),
 * not as a top-level header button.
 */
import * as fs from 'fs';
import * as path from 'path';

const read = (rel: string) =>
  fs.readFileSync(path.join(__dirname, '..', '..', '..', rel), 'utf8');
const exists = (rel: string) => fs.existsSync(path.join(__dirname, '..', '..', '..', rel));

describe('entry point: the Task Cards dialog', () => {
  it('App has no top-level Schedules button or modal', () => {
    const s = read('components/App.tsx');
    expect(s).not.toMatch(/schedules-button/);
    expect(s).not.toMatch(/SchedulesModal/);
    expect(exists('components/TaskCard/SchedulesModal.tsx')).toBe(false);
  });

  it('the open event opens the deck on the Schedules tab', () => {
    const s = read('components/App.tsx');
    expect(s).toMatch(/addEventListener\(SCHEDULES_OPEN_EVENT/);
    expect(s).toMatch(/setTaskCardInitialView\('schedules'\)/);
    expect(s).toMatch(/initialView=\{taskCardInitialView\}/);
  });

  it('the deck switches between Cards and Schedules and hosts the panel', () => {
    const s = read('components/TaskCard/TaskCardsLibrary.tsx');
    expect(s).toMatch(/import \{ SchedulesPanel \} from '\.\/SchedulesPanel'/);
    expect(s).toMatch(/useState<'cards' \| 'schedules'>\(initialView \?\? 'cards'\)/);
    expect(s).toMatch(/<Segmented[\s\S]*?value=\{view\}/);
    expect(s).toMatch(/view === 'schedules' \?/);
    // Already open (e.g. "Manage schedules" from a block in the editor).
    expect(s).toMatch(/addEventListener\(SCHEDULES_OPEN_EVENT/);
  });

  it('opening a card from the list switches to Cards and loads it', () => {
    const s = read('components/TaskCard/TaskCardsLibrary.tsx');
    const m = s.match(/<SchedulesPanel[\s\S]*?\/>/);
    expect(m).not.toBeNull();
    expect(m![0]).toMatch(/setView\('cards'\)/);
    expect(m![0]).toMatch(/loadCard\(id\)/);
  });

  it('the shared registration control dispatches the open event', () => {
    const ctl = read('components/TaskCard/ScheduleRegisterControl.tsx');
    expect(ctl).toMatch(/dispatchEvent\(new CustomEvent\(SCHEDULES_OPEN_EVENT\)\)/);
  });
});

describe('Schedule block', () => {
  it('shows the shared registration control (one Register path for every surface)', () => {
    const s = read('components/TaskCard/ScheduleHistory.tsx');
    expect(s).toMatch(/useScheduleState\(projectId, cardId\)/);
    expect(s).toMatch(/<ScheduleRegisterControl projectId=\{projectId\} cardId=\{cardId\} rec=\{rec\}/);
    expect(s).toMatch(/cadence_error/);
    expect(s).not.toMatch(/scheduleApi\.register\(/);
    expect(s).not.toMatch(/dispatchEvent\(new CustomEvent\(SCHEDULES_OPEN_EVENT\)\)/);
  });

  it('the shared control registers, fires now and opens the list through the schedules API', () => {
    const s = read('components/TaskCard/ScheduleRegisterControl.tsx');
    expect(s).toMatch(/scheduleApi\.register\(projectId, cardId\)/);
    expect(s).toMatch(/scheduleApi\.fire\(projectId, cardId\)/);
    expect(s).toMatch(/registrationPhrase\(rec\)/);
    expect(s).toMatch(/data-testid="schedule-registration"/);
  });

  it('a card staged in chat with a Schedule root shows the registration line', () => {
    const s = read('components/TaskCard/TaskCardInlineTile.tsx');
    expect(s).toMatch(/block_type === 'schedule' && projectId && binding\.card_id/);
    expect(s).toMatch(/data-testid="tile-schedule-line"/);
    expect(s).toMatch(/<ScheduleRegisterControl projectId=\{projectId\} cardId=\{cardId\} rec=\{rec\}/);
    expect(s).toMatch(/'Run once now' : 'Run'/);
  });

  it('the block editor and the chat tile say a cron schedule in words', () => {
    const ed = read('components/TaskCard/ScheduleBlockEditor.tsx');
    expect(ed).not.toMatch(/cron expression/);
    expect(ed).not.toMatch(/placeholder="\*\/15/);
    expect(ed).toMatch(/value=\{tab\}/);
    expect(ed).toMatch(/<CronScheduleFields cron=\{block\.schedule_cron \?\? ''\}/);
    expect(ed).toMatch(/humanizeCron\(block\.schedule_cron\)/);
    const tile = read('components/TaskCard/TaskCardInlineTile.tsx');
    expect(tile).not.toMatch(/Schedule: cron /);
    expect(tile).toMatch(/Schedule: \$\{humanizeCron\(block\.schedule_cron\)\}/);
  });

  it('cron format is explained, and typed, only inside the Advanced flap', () => {
    const f = read('components/TaskCard/CronScheduleFields.tsx');
    const flap = f.match(/<details data-testid="cron-advanced"[\s\S]*?<\/details>/);
    expect(flap).not.toBeNull();
    expect(flap![0]).toMatch(/Advanced: edit as cron format/);
    expect(flap![0]).toMatch(/Cron format is a five-part shorthand/);
    expect(flap![0]).toMatch(/aria-label="Schedule in cron format"/);
    // No other input for the expression outside the flap.
    expect(f.replace(flap![0], '')).not.toMatch(/Schedule in cron format/);
  });

  it('no longer offers an "enabled" checkbox the scheduler ignores', () => {
    const s = read('components/TaskCard/ScheduleBlockEditor.tsx');
    expect(s).not.toMatch(/schedule_enabled: e\.target\.checked/);
    expect(s).toMatch(/schedule_catch_up: e\.target\.checked/);
  });
});

describe('SchedulesPanel', () => {
  const s = () => read('components/TaskCard/SchedulesPanel.tsx');

  it('reads the list and drives register / update / unregister / fire', () => {
    expect(s()).toMatch(/scheduleApi\.list\(projectId\)/);
    expect(s()).toMatch(/scheduleApi\.register\(projectId, /);
    expect(s()).toMatch(/scheduleApi\.update\(projectId, /);
    expect(s()).toMatch(/scheduleApi\.unregister\(projectId, /);
    expect(s()).toMatch(/scheduleApi\.fire\(projectId, r\.card_id\)/);
    expect(s()).toMatch(/normalizeCadence\(/);
  });

  it('renders rows in words, not a table of raw fields', () => {
    expect(s()).not.toMatch(/<Table\b/);
    expect(s()).toMatch(/humanizeCadence\(r\.cadence\)/);
    expect(s()).toMatch(/nextLine\(r, now\)/);
    expect(s()).toMatch(/lastOutcome\(r, now\)/);
    // Only on a row that cannot run: the id sits on the "next" line and is
    // set when its tone is 'error' (since the three-line row layout).
    expect(s()).toMatch(/data-testid=\{next\.tone === 'error' \? 'schedule-problem' : undefined\}/);
    expect(s()).not.toMatch(/croniter/);
  });

  it('names what the body calls on both row kinds and opens the called card', () => {
    expect(s()).toMatch(/describeCall\(c\)/);
    expect(s()).toMatch(/data-testid="schedule-calls"/);
    expect(s()).toMatch(/callsEl\(r\.calls\)/);
    expect(s()).toMatch(/callsEl\(u\.calls\)/);
    expect(s()).toMatch(/onClick=\{\(\) => onOpenCard\(d\.cardId!\)\}/);
    // The server resolves; the panel must not re-derive names from the raw target.
    expect(read('services/scheduleApi.ts')).toMatch(/calls: ScheduleCallRef\[\];/);
  });

  it('offers kinds of schedule in words and no cron text box', () => {
    expect(s()).not.toMatch(/cron expression/);
    expect(s()).not.toMatch(/placeholder="\*\/15/);
    expect(s()).toMatch(/<Radio\.Group[\s\S]*?options=\{KINDS\}[\s\S]*?value=\{tab\}/);
    expect(s()).toMatch(/set\(tabPatch\(e\.target\.value, value\)\)/);
    expect(s()).toMatch(/mode === 'cron' && \(\s*<CronScheduleFields cron=\{value\.schedule_cron \?\? ''\}/);
    // The expression is reachable on hover, not on screen.
    expect(s()).toMatch(/title=\{cronTitle\(r\.cadence\)\}/);
  });

  it('the dialog shows the next runs from the server, and a server problem blocks Save', () => {
    expect(s()).toMatch(/scheduleApi\.preview\(/);
    expect(s()).toMatch(/data-testid="schedule-preview-next"/);
    expect(s()).toMatch(/okButtonProps=\{\{ disabled: !!editProblem \}\}/);
    const api = read('services/scheduleApi.ts');
    expect(api).toMatch(/fetch\('\/api\/v1\/scheduler\/preview', send\('POST', \{ cadence, count \}\)\)/);
  });

  it('unregistering asks first', () => {
    expect(s()).toMatch(/Modal\.confirm\(/);
  });
});
