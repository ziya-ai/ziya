/**
 * Editor for a Schedule block — the "outer-outer" trigger decorator.
 *
 * A Schedule wraps any body and fires recurring TaskRuns according
 * to its mode: interval / at / daily_at / cron.  See
 * app/agents/task_scheduler.py for execution semantics.
 *
 * Schedules can nest like any other block.  Nested schedules are
 * legal (they execute as passthrough when run directly) but only the
 * topmost schedule in a card's tree is honored by the fire loop.
 *
 * The block is the author's REQUEST.  Nothing fires until the user
 * registers the card (ScheduleHistory's Register button, or the header's
 * Schedules list); from then on the registration owns enabled and the
 * cadence.  That is why there is no "enabled" checkbox here.
 */

import React from 'react';
import type {
  Block, ScheduleMode, IntervalUnit, TaskScope,
} from '../../types/task_card';
import { BlockBody } from './BlockBody';
import { BlockScopeButton } from './BlockScopeButton';
import { DragHandle } from './DragContext';
import { ScheduleHistory } from './ScheduleHistory';
import { CronScheduleFields } from './CronScheduleFields';
import { cadenceTab, cronTitle, humanizeCron, tabPatch, type CadenceTab } from './cronText';
import './task-card-editor.css';

interface Props {
  block: Block;
  onChange: (next: Block) => void;
  onDelete?: () => void;
  isRoot?: boolean;
}

export const ScheduleBlockEditor: React.FC<Props> = ({ block, onChange, onDelete, isRoot }) => {
  const update = (patch: Partial<Block>) => onChange({ ...block, ...patch });

  const mode: ScheduleMode = block.schedule_mode ?? 'interval';
  // "On chosen days" and "monthly" are stored as cron format; the choice
  // shown is derived from the expression (cronText.cadenceTab).
  const tab = cadenceTab(block);

  return (
    <div className="tc-block tc-block-schedule">
      <div className="tc-block-header">
        {!isRoot && <DragHandle id={block.id} />}
        <span className="tc-emoji">⏰</span>
        <span className="tc-block-label tc-block-label-schedule">Schedule</span>
        <select
          className="tc-select"
          value={tab}
          onChange={e => update(tabPatch(e.target.value as Exclude<CadenceTab, 'custom'>, block))}
        >
          <option value="interval">every N minutes/hours/days</option>
          <option value="daily_at">daily at HH:MM</option>
          <option value="days">on chosen days at set times</option>
          <option value="monthly">monthly on a day</option>
          <option value="at">once at datetime</option>
          {tab === 'custom' && <option value="custom" disabled>custom schedule</option>}
        </select>

        {mode === 'interval' && (
          <>
            <span className="tc-label-dim">every</span>
            <input
              type="number" min={1}
              className="tc-num-input"
              value={block.schedule_interval_value ?? 1}
              onChange={e => update({
                schedule_interval_value: parseInt(e.target.value, 10) || 1,
              })}
            />
            <select
              className="tc-select"
              value={block.schedule_interval_unit ?? 'hours'}
              onChange={e => update({
                schedule_interval_unit: e.target.value as IntervalUnit,
              })}
            >
              <option value="minutes">minutes</option>
              <option value="hours">hours</option>
              <option value="days">days</option>
            </select>
          </>
        )}
        {mode === 'at' && (
          <input
            type="datetime-local"
            className="tc-text-input"
            value={block.schedule_at_iso ?? ''}
            onChange={e => update({ schedule_at_iso: e.target.value || null })}
          />
        )}
        {mode === 'daily_at' && (
          <input
            type="time"
            className="tc-text-input"
            value={block.schedule_daily_at ?? '09:00'}
            onChange={e => update({ schedule_daily_at: e.target.value })}
          />
        )}
        {mode === 'cron' && (
          <span className="tc-label-dim tc-flex-grow" data-testid="schedule-block-sentence" title={cronTitle(block)}>
            {humanizeCron(block.schedule_cron)}
          </span>
        )}

        <label className="tc-checkbox-label" title="Run once on recovery if a fire was missed (default cron behavior)">
          <input
            type="checkbox"
            checked={block.schedule_catch_up !== false}
            onChange={e => update({ schedule_catch_up: e.target.checked })}
          /> catch-up
        </label>
        <span className="tc-label-dim">max runs</span>
        <input
          type="number" min={0}
          className="tc-num-input"
          placeholder="∞"
          value={block.schedule_max_runs ?? ''}
          onChange={e => update({
            schedule_max_runs: e.target.value ? parseInt(e.target.value, 10) : null,
          })}
        />
        <span className="tc-label-dim">if still running</span>
        <select
          className="tc-select"
          value={block.schedule_concurrency ?? 'skip'}
          onChange={e => update({ schedule_concurrency: e.target.value as any })}
          title="What a due fire does while a run of this card (scheduled or hand-launched) is still live. Also applies to catch-up fires."
        >
          <option value="skip">skip the slot</option>
          <option value="queue">queue until it ends</option>
          <option value="parallel">fire anyway</option>
        </select>
        {onDelete && (
          <button className="tc-icon-btn tc-icon-btn-delete" onClick={onDelete} title="Delete">×</button>
        )}
      </div>
      {mode === 'cron' && (
        <div className="tc-block-body" data-testid="schedule-block-cron">
          <CronScheduleFields cron={block.schedule_cron ?? ''} onChange={c => update({ schedule_cron: c })} />
        </div>
      )}
      <div className="tc-block-body tc-block-body-scope-row">
        <BlockScopeButton
          scope={block.scope}
          onChange={(next: TaskScope) => update({ scope: next })}
          title={block.name || 'this Schedule block'}
        />
      </div>
      <ScheduleHistory blockId={block.id} />
      <BlockBody
        parentId={block.id}
        body={block.body}
        bodyClassName="tc-block-body-schedule"
        sequenceLabel="When triggered, run:"
        allowSchedule={false}
        onChange={body => update({ body })}
      />
    </div>
  );
};
