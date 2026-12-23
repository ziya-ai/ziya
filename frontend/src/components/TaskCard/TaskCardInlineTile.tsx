/**
 */
import { ScheduleRegisterControl, useScheduleState } from './ScheduleRegisterControl';
import { registrationPhrase } from './scheduleCadence';
import { humanizeCron } from './cronText';
/**
 * TaskCardInlineTile — renders at a binding's anchor point in the chat.
 *
 * Three visual states:
 * - Live (running): pulsing border, spinner, cancel button
 * - Complete (done/failed/cancelled): summary with metrics
 * - Receipt (collapsed): one-liner, click to expand
 *
 * Polls run status while active; stops on terminal state.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';import { Button, Modal, Spin, Tag, Tooltip } from 'antd';
import {
  CaretRightOutlined, CaretDownOutlined, StopOutlined,
  CheckCircleOutlined, CloseCircleOutlined, ExclamationCircleOutlined,
  ClockCircleOutlined, ThunderboltOutlined, ReloadOutlined, EditOutlined,
  PauseOutlined, PlayCircleOutlined, StepForwardOutlined, ApiOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import { useProject } from '../../context/ProjectContext';
import type { TaskBinding } from '../../types/task_binding';
import type {
  TaskRun, RunStatus, IterationsResponse, ProgressNote,
} from '../../types/task_run';import type { TaskCard, Block, Artifact } from '../../types/task_card';
import { cancelTaskRun, pauseTaskRun, resumeTaskRun, stepTaskRun, resumeRunFromBlock, resumeRunFromIteration, listIterations, getIterationArtifact, getRunLineage, answerTaskRunAsk, steerTaskRun } from '../../services/taskRunApi';import type { IterationResumeMode, ResumeMode } from '../../services/taskRunApi';import { createBinding, deleteBinding, launchStagedBinding } from '../../services/taskBindingApi';
import { TASK_BINDING_EVENT, TASK_CARD_OPEN_EVENT, TASK_CARD_SAVED_EVENT } from '../../hooks/useTaskBindings';
import { useTaskRunStream } from '../../hooks/useTaskRunStream';
import { taskCardApi, type CardScopeStatus } from '../../services/taskCardApi';
import { CommandBlock } from '../CommandBlock';
import { TaskRunInspector, type TaskRunInspectorHandle } from './TaskRunInspector';
import type { SteerTarget } from './SteerComposer';
import { TaskRunMap } from './TaskRunMap';
import { RunThreadPane } from './RunThreadPane';
import { RunTranscriptTail } from './TranscriptView';
import { liveTail } from './runTranscript';
import { AskAnswerPanel } from './AskAnswerPanel';
import { BlockDetailPanel } from './BlockDetailPanel';
import { BlockOutline } from './BlockOutline';
import { RunResourcesPanel } from './RunResourcesPanel';
import { ArtifactViewer } from './ArtifactViewer';
import { RunRecoveryBanner } from './RunRecoveryBanner';
import {
  blockConfigLines, blockLabel, findBlockById, findBlockInRun, flattenBlocks, resolveBlockStatus,
} from './runMapModel';
import { deriveRunControls, heldLabel, canForceAbort } from './runControls';
import { useBlockControls } from '../../hooks/useBlockControls';
import { RUN_STATUS_FILL, RUN_STATUS_FG, RUN_STATUS_HINT } from './runStatusVocabulary';
import {
  attemptSummary, firstFailedBlock, isPartial, progressCounts, progressPhrase,
  provenance, resumeKindLabel, sideEffectSummary,
} from './partialOutcome';
import { bankedIterationPrefix, recoveryTarget } from './recoveryTarget';
import FailureClusters from './FailureClusters';
import { analyzeFailures } from '../../utils/iterationClusters';
import { formatLastActivity, HUNG_AFTER_S, isHung } from './liveActivity';
import {
  awaitsUser, decideAutoCollapse, markUserLaunched, takeUserLaunched,
} from './autoCollapse';
import { TaskMarkdown } from './TaskMarkdown';
import { countUnsigned, useCardSignatureStatus } from './useCardSignatureStatus';
import { deriveChipProgress, publishProgress } from './taskProgress';
import './task-card-editor.css';
import './task-card-inline-tile.css';

interface Props {
  binding: TaskBinding;
  /**
   * When true, render nothing once the run reaches a terminal state.
   * Used at the tail-of-chat fallback render site so finished
   * unanchored runs don't linger below the last message.
   */
  hideWhenTerminal?: boolean;
}

// The colour vocabulary moved to runStatusVocabulary.ts when the
// conversation sidebar needed it too.  Aliased rather than renamed at
// every use site: the names are load-bearing in this file's JSX, and a
// rename would bury a mechanical change in an otherwise unrelated diff.
// The distinction between the two maps is preserved there and documented
// at the definition — FILL for a chip background, FG for a glyph drawn
// directly on a surface.
const STATUS_COLORS = RUN_STATUS_FILL;
const STATUS_ICON_COLORS = RUN_STATUS_FG;

const STATUS_ICONS: Record<RunStatus, React.ReactNode> = {
  queued: <ClockCircleOutlined />,
  running: <ThunderboltOutlined />,
  paused: <PauseOutlined />,
  done: <CheckCircleOutlined />,
  // A half-filled disc rather than another Ant glyph: partial's whole
  // point is "neither success nor failure", and every warning-shaped
  // icon in the set already reads as one or the other.
  partial: <span aria-hidden>◐</span>,
  failed: <CloseCircleOutlined />,
  cancelled: <ExclamationCircleOutlined />,
  // A plug, not a warning triangle: the fault is in the connection to
  // the outside world, not in the run.
  held: <ApiOutlined />,
  // A question mark rather than a pause glyph: the run is not merely
  // stopped, it is asking.  Text rather than an Ant icon for the same
  // reason as partial — no icon in the set carries "awaiting an answer".
  awaiting_input: <span aria-hidden>?</span>,
};

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${s % 60}s`;
}

/** Summaries longer than this get an expand/collapse affordance. */
const SUMMARY_COLLAPSE_THRESHOLD = 280;

/**
 * Render the summary.  Short summaries are shown inline; long ones are
 * collapsed behind a <details> element so the tile stays compact.
 *
 * Summary text is interpreted as markdown — task outputs routinely
 * include code fences, lists, and inline formatting.  The bottom
 * (live) inspector already does this; this brings the persisted
 * artifact summary view to parity.
 */
const ArtifactSummary: React.FC<{ summary: string }> = ({ summary }) => {
  const body = (
    <TaskMarkdown
      markdown={summary}
      enableCodeApply={false}
      isStreaming={false}
      isSubRender={true}
    />
  );
  if (summary.length <= SUMMARY_COLLAPSE_THRESHOLD) {
    return <div className="tc-tile__summary">{body}</div>;
  }
  // Preview stays plain text — it's a truncated teaser, not full content.
  const preview = summary.slice(0, SUMMARY_COLLAPSE_THRESHOLD).trimEnd() + '…';
  return (
    <details className="tc-tile__summary-expandable">
      <summary className="tc-tile__summary-preview">{preview}</summary>
      <div className="tc-tile__summary-full">{body}</div>
    </details>
  );
};

/**
* One metric in the run's summary strip: value on top, label beneath.
*
* Equal-width cells so runtime / tokens / tool calls read as a scannable
* row of figures rather than a sentence of inline spans.
 */
const MetricCell: React.FC<{ value: string; label: string }> = ({ value, label }) => (
 <div className="tc-tile__metric">
   <div className="tc-tile__metric-value">{value}</div>
   <div className="tc-tile__metric-label">{label}</div>
 </div>
);

/**
 * The amber banner shown on a partial run.
 *
 * Answers, in order, the two things a user needs and could not get from
 * a flat red "Failed": how far it got, and whether it changed anything.
 * The side-effect line is deliberately hedged when no files were
 * declared — an undeclared write is invisible to us, so claiming
 * "nothing changed" would be worse than the status it replaces.
 */
const PartialBanner: React.FC<{
  run: TaskRun;
  failedBlockLabel: string | null;
}> = ({ run, failedBlockLabel }) => {
  const p = progressCounts(run);
  const hazard = sideEffectSummary(run);
  const failed = firstFailedBlock(run);
  // progressPhrase, not the raw stage count: a loop card's body blocks
  // never reach 'done' (their status is not persisted mid-iteration),
  // so a stage-only figure said "0 of 5 stages completed" directly
  // beside a dot strip reading "5 passed".
  const phrase = progressPhrase(p);
  return (
    <div className="tc-partial" role="status">
      <div className="tc-partial__head">
        Stopped after partial progress
        {phrase && ` — ${phrase}`}
      </div>
      <div className="tc-partial__body">
        {(p.completed > 0 || p.passedIterations > 0) && (
          <>Completed stages kept their results. </>
        )}
        {failedBlockLabel
          ? <>Stopped at <strong>{failedBlockLabel}</strong>.</>
          : <>The run did not reach the end of the card.</>}
        {failed?.error && (
          <div className="tc-partial__error">{failed.error}</div>
        )}
      </div>
      {hazard && (
        <div className="tc-partial__hazard">
          ⚠ <strong>This run may have changed your workspace.</strong> {hazard}
        </div>
      )}
    </div>
  );
};

/**
 * "Where the work came from" — shown only on a resumed attempt.
 *
 * This is the direct answer to the question the old two-tile behaviour
 * left open ("is prior state preserved? I think it is?").  It IS
 * preserved — the resume gate replays every completed block — and
 * stating the split makes that answerable by looking.
 */
/**
 * The run's progress narrative, oldest first.
 *
 * The live progress line is a single slot, overwritten on every update,
 * so the story of a long run was destroyed as it was told: a rich
 * model-authored note ("reviewed 12/30 diffs; grouping into 3 commits")
 * survived only until the next tool call, and a finished run had no
 * progress history at all.  This renders the durable trail the server
 * now keeps.
 *
 * Collapsed by default and capped in the preview: on a long run this is
 * reference material you open when you want it, not something that
 * should push the result off screen.
 */
const ProgressTrail: React.FC<{ notes: ProgressNote[] }> = ({ notes }) => {
  if (!notes.length) return null;
  const modelCount = notes.filter(n => n.source === 'model').length;
  return (
    <details className="tc-trail">
      <summary className="tc-trail__summary">
        Progress trail ({notes.length})
        {modelCount > 0 && (
          <span className="tc-trail__hint">
            {' '}· {modelCount} authored by the model
          </span>
        )}
      </summary>
      <ol className="tc-trail__list">
        {notes.map((n, i) => (
          <li
            key={`${n.at}-${i}`}
            className={
              'tc-trail__item'
              + (n.source === 'model' ? ' tc-trail__item--model' : '')
            }
          >
            <span className="tc-trail__at">
              {(() => {
                try {
                  const d = new Date(n.at);
                  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString();
                } catch { return ''; }
              })()}
            </span>
            <span className="tc-trail__note">{n.note}</span>
          </li>
        ))}
      </ol>
    </details>
  );
};

const ProvenanceBlock: React.FC<{ run: TaskRun }> = ({ run }) => {
  const p = provenance(run);
  if (!p) return null;
  return (
    <div className="tc-prov">
      <div className="tc-prov__head">Where the work came from</div>
      <ul className="tc-prov__list">
        {p.replayed > 0 && (
          <li>
            <strong>{p.replayed}</strong> stage{p.replayed === 1 ? '' : 's'}
            {' '}replayed from an earlier attempt — not re-executed
          </li>
        )}
        {p.executed > 0 && (
          <li>
            <strong>{p.executed}</strong> stage{p.executed === 1 ? '' : 's'}
            {' '}executed fresh in this attempt
          </li>
        )}
      </ul>
    </div>
  );
};

/**
 * The attempt rail: every run in this lineage, newest highlighted.
 *
 * Replaces the old behaviour of a second tile silently appearing beside
 * the first, which stated no relationship between them.  Rendered only
 * for a lineage of two or more — a single attempt has no history to
 * show and the rail would be pure noise.
 */
const AttemptRail: React.FC<{
  lineage: TaskRun[];
  currentRunId: string;
  onSelect: (runId: string) => void;
}> = ({ lineage, currentRunId, onSelect }) => {
  if (lineage.length < 2) return null;
  return (
    <div className="tc-rail">
      <div className="tc-rail__head">
        ATTEMPT HISTORY
        <span className="tc-rail__hint">
          {' '}· one card, one thread — nothing discarded
        </span>
      </div>
      {lineage.map(r => {
        const isCurrent = r.id === currentRunId;
        return (
          <button
            key={r.id}
            className={
              'tc-rail__row' + (isCurrent ? ' tc-rail__row--current' : '')
            }
            onClick={() => onSelect(r.id)}
            title={isCurrent ? 'Showing this attempt' : 'View this attempt'}
          >
            <span className="tc-rail__num">{r.attempt ?? 1}</span>
            <span
              className="tc-rail__icon"
              style={{ color: STATUS_ICON_COLORS[r.status] }}
            >
              {STATUS_ICONS[r.status]}
            </span>
            <span className="tc-rail__label">
              <span className="tc-rail__kind">{resumeKindLabel(r)}</span>
              {' '}{attemptSummary(r)}
            </span>
            {isCurrent && <span className="tc-rail__shown">shown</span>}
          </button>
        );
      })}
    </div>
  );
};

/**
 * Render a single wrapper block as a one-line plain-language summary.
 * Returns `null` for Task blocks (those carry the actual instructions
 * shown below the wrapper chain).
 */
function describeWrapper(block: Block): string | null {
  if (block.block_type === 'task') return null;

  if (block.block_type === 'repeat') {
    const mode = block.repeat_mode || 'count';
    const parallel = block.repeat_parallel ? ' in parallel' : '';
    if (mode === 'count') {
      const n = block.repeat_count ?? 1;
      return `Repeat ${n} time${n === 1 ? '' : 's'}${parallel}`;
    }
    if (mode === 'until') {
      const max = block.repeat_max ?? 1;
      const cond = (block.repeat_until || '').trim();
      return cond
        ? `Repeat until summary contains "${cond}" (max ${max})${parallel}`
        : `Repeat until first success (max ${max})${parallel}`;
    }
    if (mode === 'for_each') {
      const src = (block.repeat_for_each_source || '').trim();
      return src
        ? `For each item in: ${src.length > 60 ? src.slice(0, 60) + '…' : src}${parallel}`
        : `For each item${parallel}`;
    }
  }

  if (block.block_type === 'until') {
    const max = block.until_max ?? 5;
    const cond = (block.until_condition || '').trim();
    return cond
      ? `Loop until: ${cond} (max ${max})`
      : `Loop until first success (max ${max})`;
  }

  if (block.block_type === 'parallel') {
    return `Run all branches in parallel`;
  }

  if (block.block_type === 'schedule') {
    const mode = block.schedule_mode || 'interval';
    if (mode === 'interval') {
      const n = block.schedule_interval_value ?? 1;
      const u = block.schedule_interval_unit || 'hours';
      return `Schedule: every ${n} ${u}`;
    }
    if (mode === 'at') return `Schedule: once at ${block.schedule_at_iso || '?'}`;
    if (mode === 'daily_at') return `Schedule: daily at ${block.schedule_daily_at || '?'}`;
    if (mode === 'cron') return `Schedule: ${humanizeCron(block.schedule_cron)}`;
  }

  return null;
}

/**
 * Walk a block tree and return both the wrapper-condition chain and the
 * first leaf Task's instructions.  The chain is top-down (outermost
 * first) so users can read it like a sentence: "Repeat 100 times → For
 * each file → <task instructions>".
 */
function findInstructionsAndWrappers(
  block: Block | undefined | null,
): { wrappers: string[]; instructions: string | null } {
  if (!block) return { wrappers: [], instructions: null };
  const wrap = describeWrapper(block);
  if (block.block_type === 'task') {
    return { wrappers: [], instructions: block.instructions?.trim() || null };
  }
  for (const child of block.body ?? []) {
    const inner = findInstructionsAndWrappers(child);
    if (inner.instructions) {
      return {
        wrappers: wrap ? [wrap, ...inner.wrappers] : inner.wrappers,
        instructions: inner.instructions,
      };
    }
  }
  return { wrappers: wrap ? [wrap] : [], instructions: null };
}

/**
 * Choose the card definition to DISPLAY for a run.  Prefers the
 * snapshot captured at launch (run.card_snapshot) over the live card,
 * so editing the card afterward does not retroactively rewrite what a
 * completed run is shown to have executed.  The snapshot's block ids
 * also match this run's block_states (a card edit reassigns ids), so
 * driving the run map from it stays consistent.  Falls back to the
 * live card for runs created before snapshotting existed.
 */
export function resolveDisplayCard(
  run: TaskRun | null | undefined,
  liveCard: TaskCard | null,
): TaskCard | null {
  if (run?.card_snapshot) {
    return {
      ...(liveCard ?? {}),
      name: run.card_snapshot.name,
      description: run.card_snapshot.description,
      root: run.card_snapshot.root,
    } as TaskCard;
  }
  return liveCard;
}

/**
 * The `ziya-approve` command(s) for a card's unsigned blocks, rendered in
 * place.  Shared by both tiles so their signing notices cannot drift —
 * before this, both said "open Task Cards for the command" while already
 * holding signCommand/signAllCommand unrendered in scopeStatus.
 */
const SignCommands: React.FC<{
  status: CardScopeStatus | null;
  unsignedCount: number;
}> = ({ status, unsignedCount }) => {
  // signCommand first: an older server's or a preview response's ""
  // must never render as a blank command box.
  const blocks = (status?.blocks ?? [])
    .filter(b => b.signCommand && (b.needsSignature ?? !b.authorized));
  if (status?.signAllCommand) {
    return (
      <>
        <div style={{ marginTop: 8 }}>
          <strong>To sign all {unsignedCount}</strong>, run this in a terminal:
        </div>
        <CommandBlock cmd={status.signAllCommand} />
      </>
    );
  }
  if (blocks.length === 0) return null;
  return (
    <>
      <div style={{ marginTop: 8 }}>
        <strong>To sign</strong>, run this in a terminal:
      </div>
      {blocks.map(b => (
        <CommandBlock
          key={b.blockId}
          cmd={b.signCommand}
          label={blocks.length > 1 ? (b.name || b.blockId) : undefined}
        />
      ))}
    </>
  );
};

export const TaskCardInlineTile: React.FC<Props> = ({ binding, hideWhenTerminal = false }) => {
  // Dispatch on staged vs launched.  React's rules-of-hooks forbid an
  // early return between hook calls, so we split into two sibling
  // components and render whichever the binding shape demands.  The
  // chosen component then owns its own hook order without conditions.
  if (!binding.run_id) {
    return <StagedCardTile binding={binding} />;
  }
  return <LaunchedCardTile binding={binding} hideWhenTerminal={hideWhenTerminal} />;
};

const LaunchedCardTile: React.FC<Props> = ({ binding, hideWhenTerminal = false }) => {
  const { currentProject } = useProject();
  // Prefer the project the binding actually lives in (stamped by the
  // server on GET /task-bindings for cross-project global chats) over
  // the viewing project: the card, run, and binding file all live
  // there, so targeting the viewing project 404s every follow-up call.
  const projectId = binding.project_id ?? currentProject?.id ?? '';

  // Signature status: shown while running and after finishing, because a
  // clamped run is indistinguishable from an authorized one otherwise —
  // the permission failure surfaces mid-iteration as an opaque error.
  const { unsignedCount, needsSigning, status: scopeStatus } =
    useCardSignatureStatus(projectId, binding.card_id);

  /**
   * Which attempt in the lineage the body shows.  Defaults to the
   * binding's own run; the rail can switch it.  Held here rather than
   * derived so a user inspecting attempt 1 is not yanked to attempt 3
   * when a resume lands.
   */
  const [shownRunId, setShownRunId] = useState<string>(binding.run_id ?? '');
  useEffect(() => {
    setShownRunId(binding.run_id ?? '');
  }, [binding.run_id]);

  // Live-streamed run state.  Hook handles initial REST fetch, WS
  // subscription, and terminal refetch for the final artifact.
  const { run, error: streamError, refresh, live, clearLive } = useTaskRunStream(
    projectId, shownRunId,
  );
  /** Whole attempt lineage, oldest first.  Empty until fetched. */
  const [lineage, setLineage] = useState<TaskRun[]>([]);
  const [card, setCard] = useState<TaskCard | null>(null);
  const [iterations, setIterations] = useState<IterationsResponse['items']>([]);
  const [expanded, setExpanded] = useState(true);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [rerunning, setRerunning] = useState(false);
  const [answering, setAnswering] = useState(false);
  const [steering, setSteering] = useState(false);
  // Focus: which block (and optional loop iteration) the output region
  // shows detail for.  null = the whole-run artifact (default).  This
  // is the "uplevel": the run map navigates, the region below reflects
  // whatever is focused.
  // ``passKey`` qualifies ``index`` for a nested loop, whose index
  // repeats once per enclosing pass (IterationSummary.pass_key).
  const [focus, setFocus] = useState<
    { blockId: string; index: number | null; passKey?: string | null } | null>(null);
  const [iterArtifact, setIterArtifact] = useState<Artifact | null>(null);
  const [iterLoading, setIterLoading] = useState(false);
  const [iterError, setIterError] = useState<string | null>(null);
  /** Block id whose resume-from request is in flight. */
  const [resumingBlockId, setResumingBlockId] = useState<string | null>(null);
  /** Iteration index whose mid-loop resume is in flight. */
  const [resumingIteration, setResumingIteration] = useState<number | null>(null);

  // Fetch the card once — it's immutable from the tile's POV.
  useEffect(() => {
    if (!projectId || !binding.card_id) return;
    let cancelled = false;
    taskCardApi.get(projectId, binding.card_id)
      .then(c => { if (!cancelled) setCard(c); })
      .catch(() => { /* non-fatal — title falls back to "Task Run" */ });
    return () => { cancelled = true; };
  }, [projectId, binding.card_id]);

  // Attempt lineage.  Keyed on the run's terminal status as well as its
  // id, because a resume launched from THIS tile adds an attempt that
  // the rail must pick up without a reload.
  //
  // Non-fatal on failure: the rail is additive, so an error degrades to
  // the single-attempt view rather than breaking the tile — the run
  // itself is unaffected either way.
  useEffect(() => {
    if (!projectId || !shownRunId) return;
    let cancelled = false;
    getRunLineage(projectId, shownRunId, { light: true })
      .then(l => { if (!cancelled) setLineage(l); })
      .catch(() => { if (!cancelled) setLineage([]); });
    return () => { cancelled = true; };
  }, [projectId, shownRunId, run?.status]);

  /**
   * Switch the tile to another attempt in the lineage.
   *
   * Clears everything scoped to the attempt being LEFT.  Live buffers
   * especially: they accumulate per-block text and tool calls keyed by
   * block id, and the ids are shared across attempts (a resumed run
   * executes the source run's snapshot tree), so carrying them over
   * would attribute one attempt's output to another — the precise
   * confusion this whole change removes.
   */
  const selectAttempt = useCallback((runId: string) => {
    setShownRunId(runId);
    clearLive();
    setFocus(null);
    setIterations([]);
    setIterArtifact(null);
    setIterError(null);
  }, [clearLive]);

  // Prefer the launch-time snapshot over the live card so later card
  // edits don't retroactively rewrite this run's displayed definition.
  const displayCard = useMemo(
    () => resolveDisplayCard(run, card), [run?.card_snapshot, card],
  );

  // Focus toggle: clicking the focused element again clears focus back
  // to the whole run.  index=null focuses the block; index=N a loop
  // iteration of it.
  const onFocus = useCallback((
    blockId: string, index: number | null, passKey: string | null = null,
  ) => {
    setFocus(prev =>
      prev && prev.blockId === blockId && prev.index === index
        && (prev.passKey ?? null) === passKey
        ? null
        : { blockId, index, passKey });
    setIterArtifact(null);
    setIterError(null);
  }, []);
  const clearFocus = useCallback(() => {
    setFocus(null);
    setIterArtifact(null);
    setIterError(null);
  }, []);

  // Fetch a focused loop iteration's artifact on demand.  Block-level
  // focus needs no fetch (config is in the card; output is in the run
  // snapshot / live text).
  useEffect(() => {
    if (!focus || focus.index == null || !run) return;
    let cancelled = false;
    setIterLoading(true);
    getIterationArtifact(
      projectId, run.id, focus.blockId, focus.index, focus.passKey)
      .then(a => { if (!cancelled) setIterArtifact(a); })
      .catch(e => { if (!cancelled) setIterError(String(e)); })
      .finally(() => { if (!cancelled) setIterLoading(false); });
    return () => { cancelled = true; };
  }, [focus, projectId, run?.id]);

  // Control state is derived from pause_requested / step_budget rather
  // than from status: a stepped run's status blips paused → running →
  // paused per step, so status-keyed booleans made the Resume button
  // vanish mid-step.  See runControls.ts.
  const controls = deriveRunControls(run);
  const isTerminal = controls.isTerminal;
  const isLive = run != null && !isTerminal;
  // Per-block operator controls: pause / skip / bypass ONE subtask while
  // the rest of the run continues.  Re-read whenever the run snapshot is
  // refetched (``run`` is a new object each time).
  const {
    controls: blockControls, busyId: controlBusyId, apply: applyBlockControl,
  } = useBlockControls(projectId, run?.id, isLive, run, setCancelError);

  /**
   * Where a steer note can land: every live iteration bucket the
   * inspector shows.  Keyed (blockId, index) exactly as the executor
   * tags deltas, so a note reaches the iteration whose transcript the
   * user was reading and not a sibling.  ``index`` is always passed —
   * for a bare task the bucket's synthetic 0 is discarded server-side.
   */
  const steerTargets = useMemo<SteerTarget[]>(() => {
    if (!isLive || !displayCard) return [];
    return live.iterations
      .filter(it => it.status === 'running' && it.blockId)
      .map(it => {
        const b = findBlockInRun(
          displayCard.root, run?.call_snapshots, it.blockId!);
        const name = b ? blockLabel(b) : it.blockId!;
        const isLoop = b?.block_type === 'repeat' || b?.block_type === 'until';
        return {
          blockId: it.blockId!,
          index: it.index,
          label: isLoop ? `${name} · #${it.index}` : name,
        };
      });
  }, [isLive, displayCard, live.iterations, run?.call_snapshots]);
  const queuedSteers = useMemo(
    () => (run?.steer_notes ?? []).filter(n => n.status === 'queued').length,
    [run?.steer_notes]);
  // The progress-line chip opens the inspector on Live output and focuses
  // its composer through this handle; see TaskRunInspectorHandle.
  const inspectorRef = useRef<TaskRunInspectorHandle>(null);

  /**
   * Whether the user's most recent request was a step.  Not derivable
   * from the run record — a spent credit leaves step_budget at 0 and
   * status at 'running', identical to a pause in flight — so it is
   * tracked here purely to word the progress line honestly.  Cleared
   * once the run actually holds again.
   */
  const [stepping, setStepping] = useState(false);
  useEffect(() => {
    if (controls.isAtBoundary || !controls.isHeld || isTerminal) {
      setStepping(false);
    }
  }, [controls.isAtBoundary, controls.isHeld, isTerminal]);

  // Live-progress surface.  Both sources carry a server-clock activity
  // timestamp, so pick whichever is genuinely newer instead of always
  // preferring the WS stream.  A nullish-coalescing preference consults
  // the run snapshot only while the live value has NEVER been set, so a
  // single WS event pins the note permanently and later, fresher REST
  // snapshots are ignored — which is what leaves the line showing a
  // tool call from minutes ago once WS delivery falls behind the poll.
  // A 5s tick keeps the "Ns ago" label moving while the run is live.
  const liveTs = live.lastActivityTs ?? null;
  const runTs = run?.last_activity_at ?? null;
  const preferRun = liveTs == null
    || (runTs != null && runTs > liveTs);
  const latestProgressNote = (preferRun
    ? (run?.progress_note ?? live.progressNote)
    : (live.progressNote ?? run?.progress_note)) ?? null;
  // B8a: a model-authored note ("reviewed 12/30 diffs; grouping into 3
  // commits") is semantically richer than a tool-derived one ("ran grep:
  // ...") and was previously overwritten by the very next tool call —
  // usually within a second or two — even though the model may still be
  // mid-phase.  Keep the latest model note as the sticky headline for as
  // long as this WS session has one; tool activity still moves the
  // "Ns ago" age label below, so staleness is still visible.  Only the
  // REST snapshot's undifferentiated ``progress_note`` is available
  // before a model note has ever streamed (e.g. right after attaching).
  const progressNote = live.modelProgressNote ?? latestProgressNote;
  const lastActivityTs = (preferRun ? (runTs ?? liveTs) : (liveTs ?? runTs));
  const [, setActivityTick] = useState(0);
  useEffect(() => {
    if (!isLive) return;
    const t = setInterval(() => setActivityTick(x => x + 1), 5000);
    return () => clearInterval(t);
  }, [isLive]);
  const activity = (isLive && lastActivityTs != null)
    ? formatLastActivity(lastActivityTs)
    : null;
  // Force-stop: the lever for a run stuck INSIDE a block, where the
  // soft cancel flag is never read.  Offered once cancel has been asked
  // for and not landed, or once the run has been silent long enough to
  // look hung.  Re-evaluated on the same 5s tick that moves the age
  // label, so the button appears without a refetch.
  const hung = isLive && lastActivityTs != null && isHung(lastActivityTs);
  const forceAbort = canForceAbort(run, hung);

  /**
   * Epoch ms of the last interaction anywhere inside this tile, or null
   * while untouched.  A ref rather than state: it is read only when the
   * collapse timer is (re)armed, so storing it in state would re-render
   * the whole tile on every click for no visible effect.
   *
   * ``collapseTick`` is the deliberate, cheap re-render that DOES rearm
   * the timer — bumped once per interaction so the effect below re-runs
   * without the ref itself being a dependency (refs don't trigger
   * effects, which is the trap that makes engagement tracking silently
   * not work).
   */
  const lastInteractionRef = useRef<number | null>(null);
  const [collapseTick, setCollapseTick] = useState(0);
  const noteInteraction = useCallback(() => {
    lastInteractionRef.current = Date.now();
    setCollapseTick(t => t + 1);
  }, []);
  /**
   * True while the tile's open state was reached by the user clicking
   * the chevron or the receipt, rather than by the tile rendering open.
   * Suppresses auto-collapse entirely — see rule 3 in autoCollapse.ts.
   *
   * A ref for the same reason as ``lastInteractionRef``: it is read only
   * when the timer is armed, and ``collapseTick`` (bumped by the same
   * toggle that writes this) is what re-runs the effect.
   */
  const manuallyExpandedRef = useRef<boolean>(false);
  // Rule 4 (autoCollapse.ts): a Retry / Continue launched from a tile
  // lands in a different tile, mounted fresh with the refs above empty.
  // Keyed on the BINDING's run: the old tile switches its shown run to
  // the new attempt before it unmounts and would consume the claim.
  // The tick re-runs the collapse effect so a timer armed in the same
  // commit is cleared.
  useEffect(() => {
    if (takeUserLaunched(binding.run_id)) {
      manuallyExpandedRef.current = true;
      setCollapseTick(t => t + 1);
    }
  }, [binding.run_id]);

  // Auto-collapse after terminal.  Deferred while the user is engaged,
  // and suppressed outright for a run that is waiting on them — see
  // autoCollapse.ts for why the policy lives in a pure helper.
  useEffect(() => {
    const { arm, delayMs } = decideAutoCollapse(
      run, isTerminal, expanded, lastInteractionRef.current,
      Date.now(), manuallyExpandedRef.current,
    );
    if (!arm) return;
    const timer = setTimeout(() => setExpanded(false), delayMs);
    return () => clearTimeout(timer);
    // ``expanded`` is included so re-expanding a collapsed tile re-arms
    // the timer; without it a user who reopened a finished tile got no
    // further auto-collapse, which is a different bug in the other
    // direction.  ``collapseTick`` is what carries interaction through.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isTerminal, expanded, collapseTick, run?.status]);
  // Fetch per-iteration artifacts when expanded.  Refetch when iteration
  // count grows (live updates) and once more at terminal state.
  const iterTotal = useMemo(() => {
    if (!run) return 0;
    let t = 0;
    for (const s of Object.values(run.block_states)) t += s.iteration_summaries.length;
    return t;
  }, [run?.updated_at]);
  useEffect(() => {
    if (!projectId || !expanded || !run || iterTotal === 0) return;
    let cancelled = false;
    listIterations(projectId, run.id, { include_artifact: true, limit: 100 })
      .then(resp => { if (!cancelled) setIterations(resp.items); })
      .catch(() => { /* non-fatal */ });
    return () => { cancelled = true; };
  }, [projectId, run?.id, expanded, iterTotal, run?.status]);

  const handleCancel = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !run) return;
    try {
      await cancelTaskRun(projectId, run.id);
      // Hook will observe the run_completed event and refetch;
      // prompt a refresh in case the WS is slow to deliver.
      refresh();
    } catch (e) {
      setCancelError(String(e));
    }
  }, [projectId, run, refresh]);

  const handleForceAbort = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !run) return;
    try {
      // The server cancels the run's coroutine in place and records it
      // as held at the interrupted block; the recovery banner then
      // offers resume from there.
      await cancelTaskRun(projectId, run.id, { force: true });
      refresh();
    } catch (e) {
      setCancelError(String(e));
    }
  }, [projectId, run, refresh]);

  const handlePause = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !run) return;
    try {
      await pauseTaskRun(projectId, run.id);
      refresh();
    } catch (err) {
      setCancelError(String(err));
    }
  }, [projectId, run, refresh]);

  const handleResume = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !run) return;
    try {
      await resumeTaskRun(projectId, run.id);
      setStepping(false);
      refresh();
    } catch (err) {
      setCancelError(String(err));
    }
  }, [projectId, run, refresh]);

  /**
   * Advance one block boundary and hold again.  Offered on a running
   * run too, not just a held one: the server sets the pause flag as
   * part of the step, so this is how you take control of a card that
   * is already in flight.
   */
  const handleStep = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !run) return;
    setStepping(true);
    try {
      await stepTaskRun(projectId, run.id, 1);
      refresh();
    } catch (err) {
      // Leave `stepping` set only on success — a rejected step never
      // advanced anything, so claiming "advancing…" would be a lie.
      setStepping(false);
      setCancelError(String(err));
    }
  }, [projectId, run, refresh]);

  /**
   * Answer the Ask checkpoint the run is holding at.  The block id comes
   * from the run's own ``pending_ask`` rather than a prop, so the panel
   * cannot answer a checkpoint other than the one currently open — the
   * server also refuses a block the run has not reached, but keying off
   * pending_ask means the UI never even offers the wrong one.
   */
  const handleAnswer = useCallback(async (
    decision: 'approve' | 'reject', answer: string,
  ) => {
    if (!projectId || !run?.pending_ask) return;
    setAnswering(true);
    try {
      await answerTaskRunAsk(projectId, run.id, run.pending_ask.block_id, {
        decision, answer,
      });
      refresh();  // WS delivers ask_answered too; this covers a slow socket
    } catch (err) {
      setCancelError(String(err));
    } finally {
      setAnswering(false);
    }
  }, [projectId, run, refresh]);

  /**
   * Send an operator note to one live block/iteration.  ``hold`` asks
   * the server to also grant a step credit, so the run holds at the
   * next block boundary — the Step button's semantics, not a new one.
   * The tile refetches on the WS ``task_steer_queued`` event too; the
   * explicit refresh covers a slow socket so the chip appears at once.
   */
  const handleSteer = useCallback(async (
    target: SteerTarget, text: string, hold: boolean,
  ) => {
    if (!projectId || !run) return;
    setSteering(true);
    try {
      await steerTaskRun(projectId, run.id, {
        block_id: target.blockId, index: target.index, text, hold,
      });
      if (hold) setStepping(true);
      refresh();
    } catch (err) {
      setCancelError(String(err));
    } finally {
      setSteering(false);
    }
  }, [projectId, run, refresh]);

  /**
  * Launch a NEW attempt that replays this run's completed blocks.
   *
  * ``retry`` re-executes ``blockId``; ``continue`` accepts its recorded
  * outcome and starts at the block after it.  Either way every earlier
  * block replays from record, so prior deck state is preserved — the
  * provenance block states the split so the user need not take that on
  * faith.
  *
  * The source run is left untouched as a record, and the new attempt
  * joins its lineage, so it appears on THIS tile's rail rather than as
  * an unexplained second tile.  The server also creates the binding
  * (reusing this run's anchor) so it survives a reload.
   */
  const handleResumeFrom = useCallback(async (
   blockId: string, mode: ResumeMode = 'retry',
  ) => {
    if (!projectId || !run || resumingBlockId) return;
    // A 'retry' RE-EXECUTES blockId.  The run record replays earlier
    // blocks from their artifacts, but that guarantee stops at the run
    // record: whatever the target block wrote OUTSIDE it — files under
    // .ziya/, deck state — is produced again from scratch, overwriting
    // what is there now.  A card whose first block consolidates a
    // backlog file loses every disposition later blocks recorded into
    // it, including those written by a DIFFERENT lineage of the same
    // card.  That is not recoverable from the run records, so confirm
    // before launching.  'continue' needs no gate: it accepts the
    // block's recorded outcome and re-executes nothing.
    // A retried PARALLEL replays its finished branches, so it discards
    // nothing; a fresh re-run of one does.
    const _target = run.block_states?.[blockId];
    const discards = mode === 'rerun'
      || (mode === 'retry' && _target?.block_type !== 'parallel');
    if (discards && _target?.artifact) {
      const proceed = await new Promise<boolean>((resolve) => {
        Modal.confirm({
          title: 'Re-run this block?',
          okText: 'Re-run',
          okButtonProps: { danger: true },
          cancelText: 'Cancel',
          width: 520,
          onOk: () => resolve(true),
          onCancel: () => resolve(false),
          content: (
            <div style={{ fontSize: 13 }}>
              <p style={{ marginTop: 0 }}>
                This block already produced a result. Re-running
                {' '}<strong>executes it again</strong> and discards that
                result — including any files it wrote outside the run
                record.
              </p>
              <p style={{ marginBottom: 0 }}>
                To keep it and carry on from the next block, cancel and
                use <strong>▶ past here</strong> instead.
              </p>
            </div>
          ),
        });
      });
      if (!proceed) return;
    }
    setResumingBlockId(blockId);
    setCancelError(null);
    try {
     const res = await resumeRunFromBlock(projectId, run.id, blockId, mode);
     // Before the binding event below: the tile that event mounts is
     // the one that claims the entry.
     markUserLaunched(res.run.id);
     // Switch this tile to the new attempt immediately: it is the
     // newest in the lineage, and leaving the tile on the old one would
     // make the click look like it did nothing.
     selectAttempt(res.run.id);
      if (res.binding) {
        window.dispatchEvent(new CustomEvent(TASK_BINDING_EVENT, {
          detail: { bindingId: res.binding.id, runId: res.run.id },
        }));
      } else {
        // Server launched the run but could not bind it (no source
        // chat).  Say so — the run IS executing, so silence would look
        // like the click did nothing.
        setCancelError(
          'Resumed run started, but it is not attached to this ' +
          'conversation and will not appear as a tile.',
        );
      }
    } catch (err) {
      setCancelError(String(err));
    } finally {
      setResumingBlockId(null);
    }
  }, [projectId, run, resumingBlockId, selectAttempt]);

  /**
   * Launch a new attempt from a point INSIDE a loop.
   *
   * Deliberately mirrors handleResumeFrom — same attempt switch, same
   * binding-event dispatch, same non-fatal treatment of a missing
   * binding — because the two are one user-facing idea at two
   * granularities, and divergence here would mean a mid-loop resume
   * behaved subtly differently from a block-level one for no reason the
   * user could see.
   *
   * The server refuses some requests (parallel loop, dropped predecessor
   * artifact) with a 422 whose detail names WHY; surfacing it verbatim is
   * the point, since each refusal has a different remedy.
   */
  const handleResumeIteration = useCallback(async (
    blockId: string, index: number, mode: IterationResumeMode,
  ) => {
    if (!projectId || !run || resumingIteration != null) return;
    setResumingIteration(index);
    setCancelError(null);
    try {
      const res = await resumeRunFromIteration(
        projectId, run.id, blockId, index, mode,
      );
      markUserLaunched(res.run.id);
      selectAttempt(res.run.id);
      if (res.binding) {
        window.dispatchEvent(new CustomEvent(TASK_BINDING_EVENT, {
          detail: { bindingId: res.binding.id, runId: res.run.id },
        }));
      } else {
        setCancelError(
          'Resumed run started, but it is not attached to this ' +
          'conversation and will not appear as a tile.',
        );
      }
    } catch (err) {
      setCancelError(String(err));
    } finally {
      setResumingIteration(null);
    }
  }, [projectId, run, resumingIteration, selectAttempt]);

  /**
   * Re-launch the same card against the same anchor message.  The
   * server creates a new binding + run; the existing one is
   * preserved so the user can still see what happened.  The
   * task-binding-created event causes ``useTaskBindings`` to
   * re-fetch and the new tile renders alongside this one.
   */
  const handleRerun = useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (!projectId || !binding.card_id || rerunning) return;
    setRerunning(true);
    try {
      const resp = await createBinding(projectId, binding.chat_id, {
        card_id: binding.card_id,
        anchor_message_id: binding.anchor_message_id ?? null,
      });
      window.dispatchEvent(new CustomEvent(TASK_BINDING_EVENT, {
        // `run` is Optional since staged bindings landed (a staged copy has no
        // run).  This path never stages, so it is non-null in practice, but the
        // type must be narrowed.  Every listener for this event ignores
        // `detail` entirely, so a null runId is inert.
        detail: { bindingId: resp.binding.id, runId: resp.run?.id ?? null },
      }));
    } catch (err) {
      // Surface as a soft error — keep the existing tile intact.
      console.error('Task rerun failed', err);
    } finally {
      setRerunning(false);
    }
  }, [projectId, binding.card_id, binding.chat_id, binding.anchor_message_id, rerunning]);

  /**
   * Expand/collapse by hand — and count it as engagement.
   *
   * The engagement capture handlers live on the EXPANDED container, so
   * the collapsed receipt (whose only handler is this toggle) never
   * stamped the interaction ref.  Opening a receipt therefore re-armed
   * the collapse effect with lastInteractionAt === null, i.e. the
   * UNTOUCHED 8s delay, and the tile the user had just deliberately
   * opened folded shut again a few seconds later.  Deliberately opening
   * a tile is the strongest possible signal of intent to read it, so it
   * has to defer the collapse at least as much as a stray mousedown
   * inside one does.
   *
   * It does more than defer: an expand by hand PINS the tile open, and
   * only a manual collapse clears the pin.  Deferring alone still closed
   * the tile under a reader after the quiet period, and re-opening it
   * re-armed the same timer — so a tile the user kept opening kept
   * closing itself.  Written to the ref from ``!expanded`` rather than
   * inside the state updater, because an updater may run twice under
   * StrictMode and must stay free of side effects.
   */
  const toggleExpand = useCallback(() => {
    noteInteraction();
    manuallyExpandedRef.current = !expanded;
    setExpanded(v => !v);
  }, [noteInteraction, expanded]);

  // Iteration counts from block_states, over iterations THIS attempt
  // executed.  Replayed records are excluded for the same reason they
  // are in progressCounts: they are seeded from a prior attempt so the
  // run map can show the work was preserved, and folding them in here
  // would report a resume's inherited passes as its own.
  const iterCounts = useMemo(() => {
    if (!run) return null;
    let passed = 0, failed = 0, total = 0;
    for (const state of Object.values(run.block_states)) {
      for (const s of state.iteration_summaries) {
        if (s.replayed) continue;
        total++;
        if (s.status === 'passed') passed++;
        if (s.status === 'failed') failed++;
      }
    }
    return total > 0 ? { passed, failed, total } : null;
  }, [run?.updated_at]);

  // Failure-signature clustering ("10,000 runs, 4 error patterns").
  // analyzeFailures is pure over block_states; shouldCluster gates it.
  const clusterAnalysis = useMemo(
    () => (run ? analyzeFailures(run.block_states) : null),
    [run?.updated_at],
  );

  // Publish this binding's progress for the task rail's chip.  Only for
  // the binding's own run: the attempt rail can switch the tile to an
  // older attempt, whose counts must not overwrite the live one.  A
  // finished run clears it (the rail no longer shows it anyway).
  useEffect(() => {
    if (!run || run.id !== binding.run_id) return;
    publishProgress(binding.id, isTerminal ? null : deriveChipProgress(run, progressNote));
  }, [binding.id, binding.run_id, run, progressNote, isTerminal]);

  // At-tail fallback: once the run is terminal, render nothing so a
  // finished ghost tile doesn't linger below the last message.
  // 'held' is deliberately EXCLUDED: it is terminal for the run object
  // but the work is unfinished and continuable, and the tile is the only
  // surface offering "resume from here".  Hiding it would silently strand
  // the run — the exact failure this status was introduced to fix.
  if (hideWhenTerminal && run && ['done', 'failed', 'cancelled'].includes(run.status)) {
    return null;
  }

  if (streamError && !run) {
    return (
      <div className="tc-tile tc-tile--error">
        <span>⚠️ Task binding failed to load</span>
      </div>
    );
  }

  if (!run) {
    return (
      <div className="tc-tile tc-tile--loading">
        <Spin size="small" />
        <span>Loading task…</span>
      </div>
    );
  }

  const statusColor = STATUS_COLORS[run.status];
  const statusIconColor = STATUS_ICON_COLORS[run.status];
  const title = displayCard?.name || 'Task Run';
  const { wrappers, instructions } = findInstructionsAndWrappers(displayCard?.root);
  // The block a stopped run continues from; null when there is none
  // (a finished run, or a record too old to resume).  Same target the
  // recovery banner in the body names.
  const headerTarget = controls.canResumeFromBlock ? recoveryTarget(run) : null;

  // A collapsed tile of a run in flight keeps the running block and its
  // newest transcript lines in view.
  const receiptTail = isLive ? liveTail(live.iterations, 2) : null;
  const receiptTailBlock = receiptTail
    ? findBlockInRun(displayCard?.root, run.call_snapshots, receiptTail.blockId)
    : null;
  const receiptTailLabel = receiptTail
    ? (receiptTailBlock ? blockLabel(receiptTailBlock) : receiptTail.blockId)
      + (receiptTailBlock?.block_type === 'repeat' || receiptTailBlock?.block_type === 'until'
        ? ` · #${receiptTail.index}` : '')
    : '';

  // Collapsed receipt view
  if (!expanded) {
    return (
      <div
        className={`tc-tile tc-tile--receipt tc-tile--${run.status}${receiptTail ? ' tc-tile--receipt-live' : ''}`}
        onClick={toggleExpand}
        title="Click to expand"
      >
        <CaretRightOutlined className="tc-tile__chevron" />
        <span className="tc-tile__status-icon" style={{ color: statusIconColor }}>
          {STATUS_ICONS[run.status]}
        </span>
        <span className="tc-tile__text">
          {title}
          {run.artifact?.summary
            ? ` — ${run.artifact.summary.slice(0, 80)}${run.artifact.summary.length > 80 ? '…' : ''}`
            : ` (${run.status})`}
        </span>
        {/* A run that stopped without finishing must not read as done.
            The receipt carries no controls, so the only state waiting on
            the user would otherwise look inert.

            Two separate conditions, because they are genuinely different
            states and ``isHeld`` does NOT cover the first:
            deriveRunControls returns a spread of IDLE for a terminal
            run, so ``isHeld`` is false for status==='held' and only ever
            describes a PAUSED/STEPPING (non-terminal) run.  This guard
            was written for the infra-held case and, keyed on isHeld
            alone, never fired for it — the one status it was meant to
            protect.  A paused run can also reach the receipt if the user
            collapses it by hand, so both are kept. */}
        {awaitsUser(run) && (
          <span
            className="tc-tile__held"
            title={
              'Stopped on an infrastructure fault, not a failure of the '
              + 'work. Expand to resume from where it stopped.'
            }
          >
            held
          </span>
        )}
        {controls.isHeld && (
          <span className="tc-tile__held" title={heldLabel(controls, stepping)}>
            {controls.isAtBoundary ? 'paused' : 'pausing'}
            {controls.stepCredits > 0 ? ` +${controls.stepCredits}` : ''}
          </span>
        )}
        {run.artifact?.duration_ms ? (
          <span className="tc-tile__meta">{formatDuration(run.artifact.duration_ms)}</span>
        ) : null}
        {receiptTail && (
          <RunTranscriptTail label={receiptTailLabel} lines={receiptTail.lines} />
        )}
      </div>
    );
  }

  // Expanded view
  return (
    <div
      className={`tc-tile tc-tile--expanded tc-tile--${run.status}`}
      /* Capture-phase, on the container: every click, key and text
         selection inside the tile counts as engagement, so the collapse
         timer defers.  Capture rather than bubble because several inner
         controls call stopPropagation (the header's Edit button, the
         map's resume/continue, the dots) and a bubble listener would
         miss exactly the interactions that most clearly mean "I am
         using this".  onMouseDownCapture rather than onClickCapture so
         a drag-select of trace text — reading, not clicking — also
         registers. */
      onMouseDownCapture={noteInteraction}
      onKeyDownCapture={noteInteraction}>
      <div className="tc-tile__header" onClick={toggleExpand}>
        <CaretDownOutlined className="tc-tile__chevron" />
        <span className="tc-tile__status-icon" style={{ color: statusIconColor }}
          title={RUN_STATUS_HINT[run.status]}>
          {STATUS_ICONS[run.status]}
        </span>
        <span className="tc-tile__title">{title}</span>
        <Tag color={statusColor} style={{ marginLeft: 'auto', fontSize: 10 }}
          title={RUN_STATUS_HINT[run.status]}>
          {run.status}
        </Tag>
        {/* Signature state travels with the card wherever it is shown.
            Placed before the attempt ordinal so it is never pushed off
            the visible row by a long lineage. */}
        {needsSigning && (
          <Tooltip title={
            `${unsignedCount} block(s) request shell/write permissions beyond ` +
            `the default safe set without a signature. Those blocks run ` +
            `clamped to the floor.`}>
            <Tag icon={<WarningOutlined />} color="warning"
              style={{ marginLeft: 4, fontSize: 10 }}>
              unsigned · {unsignedCount}
            </Tag>
          </Tooltip>
        )}
        {/* Attempt ordinal.  Present as soon as a lineage exists, so a
            user looking at attempt 3 is never left wondering whether
            attempts 1 and 2 still exist. */}
        {lineage.length > 1 && (
          <span className="tc-tile__attempt">
            attempt {run.attempt ?? 1} of {lineage.length}
          </span>
        )}
        {/* Pause chip.  The status Tag alone is misleading under step
            debugging — it reads "running" for the whole time the
            stepped block executes, so a user who is single-stepping
            sees no indication the run is still under their control.

            Worded "paused"/"pausing", not "held": the status Tag beside
            it already reads "held" for the infra-fault case, and one word
            meaning two unrelated states in the same header is worse than
            no chip.  ``controls.isHeld`` is only ever true for a
            NON-terminal (paused/stepping) run — see the receipt's note. */}
        {controls.isHeld && (
          <span className="tc-tile__held" title={heldLabel(controls, stepping)}>
            {controls.isAtBoundary ? 'paused' : 'pausing'}
            {controls.stepCredits > 0 ? ` +${controls.stepCredits}` : ''}
          </span>
        )}
        <Tooltip title="Edit this card in the deck">
          <button
            className="tc-tile__edit"
            onClick={(e) => {
              e.stopPropagation();  // header onClick toggles expand
              window.dispatchEvent(new CustomEvent(TASK_CARD_OPEN_EVENT, {
                detail: { cardId: binding.card_id },
              }));
            }}
          >
            <EditOutlined />
          </button>
        </Tooltip>
        {controls.canPause && (
          <Tooltip title="Pause at the next block boundary">
            <button
              className="tc-tile__pause"
              onClick={handlePause}
            >
              <PauseOutlined />
              {/* Labelled, not icon-only: Step in particular is not
                  guessable from its glyph, and an unlabelled control
                  reads as decoration rather than an available action. */}
              <span>Pause</span>
            </button>
          </Tooltip>
        )}
        {controls.canStep && (
          <Tooltip
            title={
              'Advance one block, then hold. Granularity is a whole block — ' +
              'stepping past a Task runs all of its LLM iterations and tool ' +
              'calls. Click repeatedly to queue more steps.'
            }
          >
            <button
              className="tc-tile__step"
              onClick={handleStep}
              disabled={controls.isSettling}
            >
              <StepForwardOutlined />
              <span>Step</span>
            </button>
          </Tooltip>
        )}
        {controls.canResume && (
          <Tooltip title="Release the hold and run to completion">
            <button className="tc-tile__resume" onClick={handleResume}>
              <PlayCircleOutlined />
              <span>Resume</span>
            </button>
          </Tooltip>
        )}
        {controls.canCancel && !forceAbort && (
          <Tooltip title="Cancel run">
            <button className="tc-tile__cancel" onClick={handleCancel}>
              <StopOutlined />
            </button>
          </Tooltip>
        )}
        {forceAbort && (
          <Tooltip
            title={run?.cancel_requested
              ? 'Cancel was requested but the run has not reached a block '
                + 'boundary. Force stop interrupts the in-flight block now '
                + 'and holds the run there so it can be resumed.'
              : `No activity for over ${Math.round(HUNG_AFTER_S / 60)} minutes. `
                + 'Force stop interrupts the in-flight block now and holds '
                + 'the run there so it can be resumed.'}
          >
            <button
              className="tc-tile__cancel tc-tile__cancel--force"
              onClick={handleForceAbort}
            >
              <StopOutlined />
              <span>Force stop</span>
            </button>
          </Tooltip>
        )}
        {/* Resume, where Restart is.  The banner in the body offers the
            same action with its explanation; a stopped run whose only
            header control is Restart reads as "start over or nothing". */}
        {headerTarget && (
          <Tooltip
            title={
              'Continue from the block this run stopped at. Blocks that '
              + 'already finished are replayed from record, not re-run.'
            }
          >
            <button
              className="tc-tile__resume"
              disabled={resumingBlockId != null}
              onClick={(e) => {
                e.stopPropagation();  // header onClick toggles expand
                void handleResumeFrom(headerTarget.blockId, 'retry');
              }}
            >
              <PlayCircleOutlined />
              <span>Resume</span>
            </button>
          </Tooltip>
        )}
        {isTerminal && (
          <Tooltip
            /* Names the cost.  This control relaunches the card from
               scratch, which for a run that stopped partway is usually
               NOT what the user wants — but it was the loudest thing on
               the tile, so it read as the intended action. */
            title={
              run.status === 'done'
                ? 'Rerun this task'
                : controls.canResumeFromBlock
                  ? 'Restart from the beginning, discarding this run’s '
                    + 'progress. To keep it, use Retry / Continue above.'
                  : run.status === 'held'
                    ? 'Restart — this run stopped on an infrastructure fault, not a failure of the work'
                    : run.status === 'cancelled'
                      ? 'Restart cancelled task'
                      : 'Restart failed task'
            }
          >
            <button
              className={
                'tc-tile__rerun' +
                (run.status === 'done' ? '' : ' tc-tile__rerun--restart')
              }
              onClick={handleRerun}
              disabled={rerunning}
            >
              <ReloadOutlined />
              <span>{run.status === 'done' ? 'Rerun' : 'Restart'}</span>
            </button>
          </Tooltip>
        )}
      </div>

      <div className="tc-tile__body">
        {/* Ask checkpoint FIRST: a run stopped waiting on the user's
            answer, so the control that unsticks it outranks the
            description, the signing notice and the run map.

            Mounted for 'held' as well as 'awaiting_input': a server
            restart reconciles an unanswered Ask to held with the question
            kept, and the answer endpoint accepts on a held run — but
            without this branch nothing in the browser could reach it.
            Gated on the Ask still being OPEN (pending_ask set, no answer
            recorded for its block): on a held run the answer does not
            clear pending_ask until the resumed run reaches the block, so
            status+pending_ask alone would re-ask a settled question. */}
        {(run.status === 'awaiting_input' || run.status === 'held')
          && run.pending_ask
          && !run.ask_answers?.[run.pending_ask.block_id] && (
          <AskAnswerPanel
            pending={run.pending_ask}
            busy={answering}
            onAnswer={handleAnswer}
          />
        )}
        {displayCard?.description && (
          <div className="tc-tile__description">{displayCard.description}</div>
        )}

        {/* Signature notice ahead of the partial banner: when a run
            stopped because a clamped block could not do its work, the
            missing signature IS the verdict, and reading "stopped at
            step 3" first sends the user hunting through the trace for a
            cause that is stated right here. */}
        {needsSigning && (
          <div className="tc-staged-signing-notice" role="alert">
            🔒 <strong>Requires signing.</strong>{' '}
            {unsignedCount === 1 ? 'One block requests' : `${unsignedCount} blocks request`}{' '}
            shell/write permissions beyond the default safe set without a
            signature, so {unsignedCount === 1 ? 'it runs' : 'they run'} clamped
            to the default floor.
            {(scopeStatus?.blocks ?? [])
              .filter(b => b.needsSignature ?? !b.authorized)
              .map(b => (
                <div key={b.blockId} style={{ marginTop: 4, opacity: 0.85 }}>
                  ⚠ {b.name || b.blockId}
                  {Object.entries(b.escalation).map(([field, vals]) => (
                    <span key={field} style={{
                      marginLeft: 6, fontFamily: 'ui-monospace, monospace',
                    }}>
                      {field}: {vals.join(', ')}
                    </span>
                  ))}
                </div>
              ))}
            <SignCommands status={scopeStatus} unsignedCount={unsignedCount} />
          </div>
        )}

        {/* Banner first: "how far did it get / did it change anything"
            outranks the run map, because a user arriving at a stopped
            run needs the verdict before the detail. */}
        {isPartial(run) && (
          <PartialBanner
            run={run}
            failedBlockLabel={(() => {
              const fb = firstFailedBlock(run);
              if (!fb || !displayCard) return null;
              // block_states carries CALLEE blocks too, so the card's own
              // tree alone leaves a called card's failure unnamed.
              const b = findBlockInRun(
                displayCard.root, run.call_snapshots, fb.block_id);
              return b ? blockLabel(b) : null;
            })()}
          />
        )}

        {/* Tile-level recovery, placed BEFORE the run map on purpose.
            The map's per-row buttons cannot carry this: the map is
            suppressed entirely for a single-node card, and where it does
            render the buttons are 10px, hover-faded, and repeated on
            every row with nothing marking the one the user wants.  This
            names the natural target once, states what is preserved, and
            says how it differs from Restart. */}
        {controls.canResumeFromBlock && (() => {
          const target = recoveryTarget(run);
          if (!target) return null;   // done run / no recorded stages
          const b = displayCard
            ? findBlockInRun(
                displayCard.root, run.call_snapshots, target.blockId)
            : null;
          // Where a mid-loop resume will land, when the target is a serial
          // loop.  Computed here rather than in the banner because it needs
          // the RESOLVED block — the target may live in a callee tree — and
          // ``b`` is already that lookup.
          const resumeAt = bankedIterationPrefix(run, b);
          return (
            <RunRecoveryBanner
              run={run}
              target={target}
              targetLabel={b ? blockLabel(b) : target.blockId}
              resumeAtIteration={resumeAt}
              onRetry={(id) => handleResumeFrom(id, 'retry')}
              onContinue={
                controls.canContinueFromBlock
                  ? (id) => handleResumeFrom(id, 'continue')
                  : undefined
              }
              busy={resumingBlockId != null}
            />
          );
        })()}

        <ProvenanceBlock run={run} />

        <AttemptRail
          lineage={lineage} currentRunId={run.id} onSelect={selectAttempt}
        />

        {displayCard && (
          <RunThreadPane
            projectId={projectId} root={displayCard.root} run={run} live={live}
            isLive={isLive} focus={focus} onFocus={onFocus} onFollow={clearFocus}
            storageKey={`ziya.tc.cardAway.${binding.id}`}
            hasCard={flattenBlocks(displayCard.root, 0, run.call_snapshots).length > 1}
            steer={isLive ? {
              targets: steerTargets, notes: run.steer_notes,
              busy: steering, onSend: handleSteer,
            } : undefined}
            card={
          <TaskRunMap
            projectId={projectId} card={displayCard} run={run} live={live}
            focusedId={focus?.blockId ?? null}
            focusedIndex={focus?.index ?? null}
            focusedPassKey={focus?.passKey ?? null}
            onFocus={onFocus}
            onResumeFrom={
              controls.canResumeFromBlock ? handleResumeFrom : undefined
            }
            onContinueFrom={
              controls.canContinueFromBlock
                ? (blockId: string) => handleResumeFrom(blockId, 'continue')
                : undefined
            }
            onRerunFrom={
              controls.canResumeFromBlock
                ? (blockId: string) => handleResumeFrom(blockId, 'rerun')
                : undefined
            }
            resumingBlockId={resumingBlockId}
            blockControls={isLive ? blockControls : undefined}
            onBlockControl={isLive ? applyBlockControl : undefined}
            controlBusyId={controlBusyId}
          />
            }
          />
        )}

        {/* Control-action errors.  Previously cancelError was set by
            every control handler and rendered NOWHERE, so a failed
            pause/step/resume was silently swallowed.  resume-from makes
            that untenable: its 404/409/422 each mean something specific
            and actionable. */}
        {cancelError && (
          <div className="tc-tile__error-msg" role="alert">
            {cancelError}
            <button className="tc-tile__error-dismiss"
                    onClick={() => setCancelError(null)}>dismiss</button>
          </div>
        )}

        {focus && displayCard && (() => {
          // TaskRunMap splices callee trees in from ``call_snapshots``, so
          // a focusable row can name a block that is not in the card's own
          // tree.  Searching only the card returned null and the panel
          // rendered nothing at all — clicking a called card's row did
          // visibly nothing.
          const fb = findBlockInRun(
            displayCard.root, run.call_snapshots, focus.blockId);
          if (!fb) return null;
          return (
            <div className="tc-focus">
              <button className="tc-focus__crumb" onClick={clearFocus}>
                ‹ Whole run
              </button>
              <BlockDetailPanel
                block={fb}
                status={resolveBlockStatus(fb.id, live.blockStatuses, run)}
                run={run}
                blockState={run.block_states?.[fb.id]}
                projectId={projectId}
                runId={run.id}
                iterationIndex={focus.index}
                iterationArtifact={iterArtifact}
                iterationLoading={iterLoading}
                iterationError={iterError}
                // Gated on the same flags as the block-level buttons:
                // both call an endpoint that 409s on a live run and 422s
                // without a card_snapshot, so offering them otherwise
                // would only produce errors.
                onRetryIteration={
                  controls.canResumeFromBlock
                    ? (b, i) => handleResumeIteration(b, i, 'retry_iteration')
                    : undefined
                }
                onContinueIteration={
                  controls.canContinueFromBlock
                    ? (b, i) => handleResumeIteration(b, i, 'continue_iteration')
                    : undefined
                }
                resumingIteration={resumingIteration}
              />
            </div>
          );
        })()}

        {isLive && (
          <div className="tc-tile__progress">
            {controls.isAtBoundary
              ? <PauseOutlined style={{ color: '#8957e5' }} />
              : <Spin size="small" />}
            <span>
              {controls.isHeld
                ? heldLabel(controls, stepping)
                : run.status === 'queued'
                ? 'Waiting to start…'
                : (progressNote || 'Executing…')}
              {iterCounts && ` (${iterCounts.passed + iterCounts.failed} iterations)`}
            </span>
            {steerTargets.length > 0 && (
              <button
                type="button"
                className={`tc-tile__steer-chip${queuedSteers > 0 ? ' tc-tile__steer-chip--queued' : ''}`}
                title="Send a note to a running block"
                data-testid="steer-chip"
                onClick={() => inspectorRef.current?.openSteer()}
              >
                {queuedSteers > 0
                  ? `💬 ${queuedSteers} queued`
                  : '💬 say something'}
              </button>
            )}
            {activity && (
              <span
                style={{
                  marginLeft: 'auto',
                  fontSize: 11,
                  opacity: 0.75,
                  color: activity.stale ? '#d48806' : undefined,
                }}
                title="Time since the task's last tool call or output"
              >{activity.stale ? '⚠ ' : ''}{activity.label}</span>
            )}
          </div>
        )}

        {run.artifact && !focus && (
          <div className="tc-tile__artifact">
            <div className="tc-tile__artifact-label">Result</div>
            {run.artifact.summary ? (
              <ArtifactSummary summary={run.artifact.summary} />
            ) : (
              // Surface the empty-artifact case.  Without this fallback,
              // a run that produced a result but no summary text looks
              // identical to a run that hasn't started yet.
              <div className="tc-tile__summary tc-tile__summary--empty">
                (No summary produced)
              </div>
            )}
            {run.artifact.decisions && run.artifact.decisions.length > 0 && (
              <ul className="tc-tile__decisions">
                {run.artifact.decisions.slice(0, 8).map((d, i) => (
                  <li key={i}>{d}</li>
                ))}
                {run.artifact.decisions.length > 8 && (
                  <li className="tc-tile__decisions-more">
                    …{run.artifact.decisions.length - 8} more
                  </li>
                )}
              </ul>
            )}
            {run.artifact.outputs && run.artifact.outputs.length > 0 && (
              <div className="tc-tile__outputs">
                <div className="tc-tile__outputs-head">
                  OUTPUT ARTIFACTS
                  <span className="tc-tile__outputs-count">
                    {run.artifact.outputs.length}
                  </span>
                </div>
                <ArtifactViewer
                  parts={run.artifact.outputs}
                  projectId={projectId}
                  runId={run.id}
                />
              </div>
            )}
            {/* Metrics strip: equal-width cells with value-over-label so
                run cost reads at a glance instead of as a text run-on. */}
            <div className="tc-tile__metrics tc-tile__metrics--strip">
              <MetricCell value={formatDuration(run.artifact.duration_ms)} label="⏱ runtime" />
              <MetricCell value={run.artifact.tokens.toLocaleString()} label="🔤 tokens" />
              <MetricCell value={String(run.artifact.tool_calls)} label="🔧 tool calls" />
              {iterCounts && iterCounts.total > 0 && (
                <MetricCell
                  value={`${iterCounts.passed} / ${iterCounts.total}`}
                  label="🎯 iterations"
                />
              )}
            </div>
          </div>
        )}

        {/* The resource log that stays with the run.  Deliberately outside
            the result block above: that collapses with the result and is
            absent on a run that produced none, which is exactly when the
            question "what did this cost" is sharpest. */}
        {run.status !== 'queued' && !focus && (
          <RunResourcesPanel
            projectId={projectId} runId={run.id} status={run.status}
          />
        )}

        {run.error && <div className="tc-tile__error-msg">{run.error}</div>}

        {iterCounts && iterCounts.total > 0 && (
          <div className="tc-tile__iterations">
            <span className="tc-tile__iter-passed">{iterCounts.passed} passed</span>
            {iterCounts.failed > 0 && (
              <span className="tc-tile__iter-failed">{iterCounts.failed} failed</span>
            )}
          </div>
        )}

        {clusterAnalysis?.shouldCluster && (
          <FailureClusters
            projectId={projectId}
            runId={run.id}
            analysis={clusterAnalysis}
          />
        )}

        {/* The whole-run progress narrative.  Placed after the result and
            before the instructions: it explains HOW the run got to that
            result, so it reads as supporting evidence rather than as the
            headline. */}
        {run.progress_notes && run.progress_notes.length > 0 && (
          <ProgressTrail notes={run.progress_notes} />
        )}

        {(wrappers.length > 0 || instructions) && (
          <details className="tc-tile__instructions">
            <summary>Instructions</summary>
            {wrappers.length > 0 && (
              <ul className="tc-tile__wrappers">
                {wrappers.map((w, i) => (
                  <li key={i}>
                    <span className="tc-tile__wrapper-arrow">{i === 0 ? '▸' : '↳'}</span> {w}
                  </li>
                ))}
              </ul>
            )}
            {instructions && wrappers.length > 0 && (
              <div className="tc-tile__wrapper-divider">Task instructions:</div>
            )}
            <pre>{instructions}</pre>
          </details>
        )}

        {Object.keys(live.variables).length > 0 && (
          <div className="tc-tile__vars">
            <div className="tc-tile__vars-label">State variables</div>
            <ul className="tc-tile__vars-list">
              {Object.entries(live.variables).map(([k, v]) => (
                <li key={k} className="tc-tile__var">
                  <code className="tc-tile__var-name">{k}</code>
                  <span className="tc-tile__var-eq">=</span>
                  <code className="tc-tile__var-val">
                    {typeof v === 'string' ? v : JSON.stringify(v)}
                  </code>
                </li>
              ))}
            </ul>
          </div>
        )}

        {iterations.length > 0 && (
          <details className="tc-tile__iter-list" open={isTerminal && iterations.length <= 5}>
            <summary>
              Results ({iterations.length})
              <span className="tc-tile__iter-list-hint"> · persisted summaries</span>
            </summary>
            <ol className="tc-tile__iter-items">
              {iterations.map((it, idx) => (
                <li key={`${it.block_id}-${it.summary.index}-${idx}`}
                    className={`tc-tile__iter tc-tile__iter--${it.summary.status}`}>
                  <span className="tc-tile__iter-num">#{it.summary.index}</span>
                  <span className="tc-tile__iter-status">{it.summary.status}</span>
                  {it.artifact?.summary && (
                    <span className="tc-tile__iter-summary">{it.artifact.summary}</span>
                  )}
                  <span className="tc-tile__iter-dur">{formatDuration(it.summary.duration_ms)}</span>
                </li>
              ))}
            </ol>
          </details>
        )}

        <TaskRunInspector
          ref={inspectorRef}
          live={live}
          onClear={clearLive}
          // Closed by default: the run pane above carries the live
          // transcript, so this drawer is the raw tool and event log.
          defaultOpen={false}
          persistedIterations={iterations}
          runStatus={run.status as RunStatus}
          steer={isLive ? {
            targets: steerTargets, notes: run.steer_notes,
            busy: steering, onSend: handleSteer,
          } : undefined}
        />
      </div>
    </div>
  );
};

const StagedCardTile: React.FC<{ binding: TaskBinding }> = ({ binding }) => {
  const { currentProject } = useProject();
  // Same cross-project resolution as LaunchedCardTile: the staged card
  // and its binding live in the binding's own project.
  const projectId = binding.project_id ?? currentProject?.id ?? '';
  const [card, setCard] = useState<TaskCard | null>(null);
  const [launching, setLaunching] = useState(false);
  const [promoting, setPromoting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A staged card IS persisted — /goal creates it before staging, and a
  // deck copy was persisted long before — so the by-id status endpoint
  // applies here, unlike the chat proposal block, which has no card yet
  // and uses the preview endpoint.
  //
  // Shared with LaunchedCardTile via the hook: a per-tile copy of this
  // logic is exactly how the launched tile ended up never checking.
  const { unsignedCount, status: scopeStatus, fetchFresh } =
    useCardSignatureStatus(projectId, binding.card_id);

  useEffect(() => {
    if (!projectId) return;
    let cancelled = false;
    taskCardApi.get(projectId, binding.card_id)
      .then(c => { if (!cancelled) setCard(c); })
      .catch(() => { /* non-fatal */ });
    return () => { cancelled = true; };
  }, [projectId, binding.card_id]);

  // Edit opens the deck over this window; when it saves this card, show
  // the saved version (and re-check signatures: an edit can change scope).
  useEffect(() => {
    const onSaved = (e: Event) => {
      if ((e as CustomEvent).detail?.cardId !== binding.card_id || !projectId) return;
      taskCardApi.get(projectId, binding.card_id)
        .then(setCard)
        .catch(() => { /* non-fatal */ });
      void fetchFresh();
    };
    window.addEventListener(TASK_CARD_SAVED_EVENT, onSaved);
    return () => window.removeEventListener(TASK_CARD_SAVED_EVENT, onSaved);
  }, [projectId, binding.card_id, fetchFresh]);

  // The whole card, not a summary: the same outline the deck uses (so the
  // two cannot drift) beside the selected block's definition.  Nothing has
  // run yet, so the outline is in edit mode with no status glyphs.
  const [selectedBlockId, setSelectedBlockId] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set());
  const toggleCollapse = useCallback((id: string) => {
    setCollapsed(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);
  // Falls back to the root when nothing is selected or an edit in the
  // deck removed the selected block.
  const selectedBlock = useMemo(() => {
    if (!card) return null;
    return (selectedBlockId && findBlockById(card.root, selectedBlockId)) || card.root;
  }, [card, selectedBlockId]);
  const configLines = selectedBlock ? blockConfigLines(selectedBlock) : [];

  const handleEdit = () => {
    window.dispatchEvent(new CustomEvent(TASK_CARD_OPEN_EVENT, {
      detail: { cardId: binding.card_id },
    }));
  };

  const handleRun = async () => {
    if (!projectId) return;
    const doLaunch = async () => {
      setLaunching(true);
      setError(null);
      try {
        await launchStagedBinding(projectId, binding.chat_id, binding.id);
        window.dispatchEvent(new CustomEvent(TASK_BINDING_EVENT));
      } catch (e: any) {
        setError(String(e));
        setLaunching(false);
      }
    };
    // Signing happens out of band, so the hook's reading can predate a
    // signature minted seconds ago.  Re-read at the moment of truth —
    // the same guarantee the proposal panel's Start gives.  A failed
    // read falls back to the last reading rather than blocking the run.
    const fresh = await fetchFresh();
    const gateUnsigned = fresh ? countUnsigned(fresh) : unsignedCount;
    if (gateUnsigned === 0) { void doLaunch(); return; }
    // Modal.confirm, not window.confirm: this was the one browser-native
    // dialog in the signing flow, unable to carry the formatting or
    // vocabulary the other two gates share.
    Modal.confirm({
      title: 'Run without signed permissions?',
      okText: 'Run anyway',
      cancelText: 'Cancel',
      width: 520,
      content: (
        <div style={{ fontSize: 13 }}>
          <p style={{ marginTop: 0 }}>
            {gateUnsigned === 1
              ? '1 task in this card requests'
              : `${gateUnsigned} tasks in this card request`}
            {' '}shell or write permissions beyond the default safe set, and
            that escalation is <strong>not signed</strong>.
          </p>
          <p style={{ marginBottom: 0 }}>
            The run will start, but those tasks are clamped to the default
            floor — so anything depending on the extra permissions fails
            partway through instead of up front. The{' '}
            <code>ziya-approve</code> command is in the notice above.
          </p>
        </div>
      ),
      onOk: () => { void doLaunch(); },
    });
  };

  const handleDiscard = async () => {
    if (!projectId) return;
    try {
      await deleteBinding(projectId, binding.chat_id, binding.id);
      window.dispatchEvent(new CustomEvent(TASK_BINDING_EVENT));
    } catch (e: any) {
      setError(String(e));
    }
  };

  // A model-staged card is CONVERSATION-ONLY (an unlisted draft): runnable
  // from here, absent from the deck.  Promotion is an UPDATE of the same
  // card, not a re-create — a fresh create would assign fresh block ids
  // and strand any signature already obtained against this one.
  const handleSaveToDeck = async () => {
    if (!projectId) return;
    setPromoting(true);
    setError(null);
    try {
      const updated = await taskCardApi.update(
        projectId, binding.card_id, { draft: false });
      setCard(updated);
    } catch (e: any) {
      setError(String(e));
    } finally {
      setPromoting(false);
    }
  };

  return (
    <div className="task-card-inline-tile staged">
      <div className="header">
        <span>🎯</span>
        {/* Fallback is generic: a staged binding is now either a /goal
            synthesis or a card copied in from the deck. */}
        <strong>{card?.name ?? 'Task card'}</strong>
        <Tag color="default">staged</Tag>
        {(binding.revision ?? 0) > 0 && (
          <Tooltip title={
            `Revised by the model at ${new Date(binding.created_at).toLocaleTimeString()}`
            + (binding.revision_after_run_id
              ? '. An earlier version ran above; this is the current definition.'
              : '. Moved here from where it was first staged.')
          }>
            <Tag color="processing" data-testid="tc-staged-revised">
              revised{(binding.revision ?? 0) > 1 ? ` ×${binding.revision}` : ''}
            </Tag>
          </Tooltip>
        )}
        {card?.draft && (
          <Tooltip title="Lives in this conversation only; not filed in the Task Cards deck">
            <Tag color="default">conversation-only</Tag>
          </Tooltip>
        )}
        {unsignedCount > 0 && (
          <Tag color="warning">Needs signing · {unsignedCount}</Tag>
        )}
      </div>
      {unsignedCount > 0 && (
        <div className="tc-staged-signing-notice" role="alert">
          🔒 <strong>Requires signing.</strong>{' '}
          {unsignedCount === 1 ? 'One task requests' : `${unsignedCount} tasks request`}{' '}
          shell/write permissions beyond the default safe set. Run works either
          way, but those tasks are clamped to the default floor until signed.
          <SignCommands status={scopeStatus} unsignedCount={unsignedCount} />
        </div>
      )}
      {card?.description && <div className="tc-staged__desc">{card.description}</div>}
      {!card && <Spin size="small" />}
      {card && (
        <div className="tc-card-canvas--outline tc-staged__canvas">
          <div className="tc-outline-col">
            <BlockOutline
              root={card.root}
              mode="edit"
              selectedId={selectedBlock?.id ?? null}
              onSelect={setSelectedBlockId}
              collapsed={collapsed}
              onToggleCollapse={toggleCollapse}
            />
          </div>
          <div className="tc-staged__defn" aria-label="Block definition">
            {selectedBlock && (
              <div className="tc-staged__defn-title">{blockLabel(selectedBlock)}</div>
            )}
            {configLines.map(l => (
              <div key={l.label} className="tc-staged__defn-row">
                <span className="tc-staged__defn-label">{l.label}</span>
                {l.pre
                  ? <pre className="tc-staged__defn-pre">{l.value}</pre>
                  : <span>{l.value}</span>}
              </div>
            ))}
          </div>
        </div>
      )}
      {/* A Schedule-root card fires nothing until registered.  Drafts
          never reach the deck, so this line (shared with the block editor's
          status line) is where a card staged in chat gets registered. */}
      {card?.root?.block_type === 'schedule' && projectId && binding.card_id && (
        <ScheduleTileLine projectId={projectId} cardId={binding.card_id} />
      )}
      <div className="actions" style={{ display: 'flex', gap: 8, marginTop: 8 }}>
        <Button type="primary" loading={launching} onClick={handleRun}
          title={card?.root?.block_type === 'schedule'
            ? 'Runs the scheduled body once, now. Does not register the schedule and does not count as a fire.'
            : undefined}>
          {card?.root?.block_type === 'schedule' ? 'Run once now' : 'Run'}
        </Button>
        <Tooltip title="Open this card in the editor; changes show here when you save">
          <Button icon={<EditOutlined />} onClick={handleEdit} disabled={launching}>
            Edit
          </Button>
        </Tooltip>
        {card?.draft && (
          <Tooltip title="Keep this card in the Task Cards deck for reuse">
            <Button loading={promoting} onClick={handleSaveToDeck} disabled={launching}>
              Save to deck
            </Button>
          </Tooltip>
        )}
        <Button onClick={handleDiscard} disabled={launching}>
          Discard
        </Button>
      </div>
      {error && <div className="error" style={{ color: '#f85149', marginTop: 4 }}>{error}</div>}
    </div>
  );
};

export default TaskCardInlineTile;

/** The registration line under a staged Schedule card: state, Register /
 *  Manage schedules, Fire now.  Styled with the tile's warning colour when
 *  the card will not fire. */
const ScheduleTileLine: React.FC<{ projectId: string; cardId: string }> = ({ projectId, cardId }) => {
  const { rec, reload } = useScheduleState(projectId, cardId);
  const reg = registrationPhrase(rec);
  if (!reg.text) return null;
  return (
    <div data-testid="tile-schedule-line" style={{
      fontSize: 12, marginTop: 6, padding: '4px 8px', borderRadius: 4,
      ...(reg.attention
        ? { background: 'rgba(250, 173, 20, 0.12)', border: '1px solid rgba(250, 173, 20, 0.5)' }
        : { opacity: 0.8 }),
    }}>
      {reg.attention && <span aria-label="needs attention">⚠ </span>}
      <ScheduleRegisterControl projectId={projectId} cardId={cardId} rec={rec} onChanged={reload} />
    </div>
  );
};
