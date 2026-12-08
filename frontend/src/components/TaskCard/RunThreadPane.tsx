import { listenMouseDrag } from '../../utils/mouseDrag';
/**
 * RunThreadPane — the inline tile's run view.
 *
 * Two columns: the card (the tile's run map, passed in as ``card``) and
 * the transcript of one block.  With no selection the transcript follows
 * the run; a click on a map row or an iteration dot selects, and "follow
 * run" goes back.  The card column can be put away to a rail of status
 * glyphs, remembered per tile.
 *
 * Selection is owned by the tile (its existing ``focus`` state), so the
 * map, this pane and the block detail panel agree on what is selected.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { Artifact, Block } from '../../types/task_card';
import type { SteerNote, TaskRun } from '../../types/task_run';
import type { LiveTaskState } from '../../hooks/useTaskRunStream';
import { getIterationArtifact } from '../../services/taskRunApi';
import {
  buildThread, defaultFocus, focusFor, liveActivity, type ThreadFocus,
} from './deckRunPaneModel';
import { blockLabel, findBlockInRun, STATUS_GLYPHS } from './runMapModel';
import { RunTranscript } from './TranscriptView';
import { SteerComposer, type SteerTarget } from './SteerComposer';
import { IterationStepper } from './IterationStepper';
import { buildIterationNav } from './iterationNav';
import { toLayoutPx } from '../../utils/uiScale';
import './run-transcript.css';

interface Selection {
  blockId: string;
  index: number | null;
  passKey?: string | null;
}

interface Props {
  projectId: string;
  root: Block | null | undefined;
  run: TaskRun;
  live: LiveTaskState;
  isLive: boolean;
  /** The card column's content: the tile's run map. */
  card: React.ReactNode;
  /** False for a single-block card, which has no map to show. */
  hasCard: boolean;
  /** The tile's selection; null follows the run. */
  focus: Selection | null;
  onFocus: (blockId: string, index: number | null, passKey?: string | null) => void;
  onFollow: () => void;
  /** localStorage key for "the card is put away". */
  storageKey: string;
  steer?: {
    targets: SteerTarget[];
    notes?: SteerNote[];
    busy?: boolean;
    onSend: (target: SteerTarget, text: string, hold: boolean) => void;
  };
}

function readAway(key: string): boolean {
  try { return window.localStorage.getItem(key) === '1'; } catch { return false; }
}

/** Narrowest the card column is drawn at. */
export const CARD_MIN_WIDTH = 200;
/** Narrowest the transcript is left at while the card column is dragged. */
export const PANE_MIN_WIDTH = 260;
/** Releasing a drag narrower than this puts the card away. */
export const CARD_SNAP_WIDTH = 120;
/** Where a drag starts when the column cannot be measured. */
const CARD_FALLBACK_WIDTH = 280;
const CARD_KEY_STEP = 24;
/** The last width dragged in any tile; a tile with none of its own starts here. */
const CARD_WIDTH_KEY = 'ziya.tc.cardWidth';

/** Keep both columns usable.  An unmeasured container (0) gives no upper bound. */
export function clampCardWidth(width: number, containerWidth: number): number {
  const max = containerWidth > 0
    ? Math.max(CARD_MIN_WIDTH, containerWidth - PANE_MIN_WIDTH)
    : Infinity;
  return Math.round(Math.max(CARD_MIN_WIDTH, Math.min(max, width)));
}

function readWidth(key: string): number | null {
  try {
    for (const k of [`${key}.width`, CARD_WIDTH_KEY]) {
      const raw = window.localStorage.getItem(k);
      const n = raw == null ? NaN : Number(raw);
      if (Number.isFinite(n) && n >= CARD_MIN_WIDTH) return n;
    }
  } catch { /* private mode */ }
  return null;
}

export const RunThreadPane: React.FC<Props> = ({
  projectId, root, run, live, isLive, card, hasCard,
  focus, onFocus, onFollow, storageKey, steer,
}) => {
  const [cardAway, setCardAwayState] = useState<boolean>(() => readAway(storageKey));
  const setCardAway = useCallback((away: boolean) => {
    setCardAwayState(away);
    try { window.localStorage.setItem(storageKey, away ? '1' : '0'); } catch { /* private mode */ }
  }, [storageKey]);

  // Card column width in layout px; null leaves it to the stylesheet.
  const [cardWidth, setCardWidth] = useState<number | null>(() => readWidth(storageKey));
  const [dragging, setDragging] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<{
    startX: number; startW: number; raw: number; moved: boolean;
  } | null>(null);

  const commitWidth = useCallback((w: number | null) => {
    setCardWidth(w);
    try {
      if (w == null) {
        window.localStorage.removeItem(`${storageKey}.width`);
        window.localStorage.removeItem(CARD_WIDTH_KEY);
      } else {
        window.localStorage.setItem(`${storageKey}.width`, String(w));
        window.localStorage.setItem(CARD_WIDTH_KEY, String(w));
      }
    } catch { /* private mode */ }
  }, [storageKey]);

  const containerWidth = () => rootRef.current?.offsetWidth ?? 0;
  const currentWidth = () =>
    cardWidth ?? (cardRef.current?.offsetWidth || CARD_FALLBACK_WIDTH);

  const onDividerMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const startW = currentWidth();
    // clientX is unzoomed viewport px; the column width is a layout
    // length, so convert through the UI zoom or it lags the cursor.
    dragRef.current = {
      startX: toLayoutPx(e.clientX), startW, raw: startW, moved: false,
    };
    setDragging(true);
  };

  useEffect(() => {
    if (!dragging) return;
    const onMove = (e: MouseEvent) => {
      const d = dragRef.current;
      if (!d) return;
      d.raw = d.startW + toLayoutPx(e.clientX) - d.startX;
      d.moved = true;
      setCardWidth(clampCardWidth(d.raw, containerWidth()));
    };
    const onUp = () => {
      const d = dragRef.current;
      dragRef.current = null;
      setDragging(false);
      if (!d || !d.moved) return;
      if (d.raw < CARD_SNAP_WIDTH) {
        // Dragged nearly shut: put the card away and keep the width it
        // had, so bringing it back does not return a sliver.
        setCardWidth(readWidth(storageKey));
        setCardAway(true);
        return;
      }
      commitWidth(clampCardWidth(d.raw, containerWidth()));
    };
    const prevCursor = document.body.style.cursor;
    const prevSelect = document.body.style.userSelect;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    const onCancel = () => {
      const d = dragRef.current;
      dragRef.current = null;
      setDragging(false);
      if (d) setCardWidth(d.startW);
    };
    const detach = listenMouseDrag(onMove, onUp, onCancel);
    return () => {
      detach();
      document.body.style.cursor = prevCursor;
      document.body.style.userSelect = prevSelect;
    };
  }, [dragging, storageKey, setCardAway, commitWidth]);

  const onDividerKeyDown = (e: React.KeyboardEvent) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const step = e.key === 'ArrowRight' ? CARD_KEY_STEP : -CARD_KEY_STEP;
    commitWidth(clampCardWidth(currentWidth() + step, containerWidth()));
  };

  const cardShown = hasCard && !cardAway;
  const sized = cardShown && cardWidth != null;

  const sections = useMemo(
    () => buildThread(root, run, live.blockStatuses),
    [root, run, live.blockStatuses]);

  const runningByBlock = useMemo(() => {
    const out: Record<string, number[]> = {};
    for (const it of live.iterations) {
      if (it.status === 'running' && it.blockId) {
        (out[it.blockId] ??= []).push(it.index);
      }
    }
    return out;
  }, [live.iterations]);

  const activity = useMemo(() => liveActivity(live.iterations), [live.iterations]);
  // The lane following is on.  Joining picks the lane with the newest
  // output; after that it stays put until that lane finishes, so the
  // pane does not jump between lanes that are all producing output.
  const followedRef = useRef<string | null>(null);

  // What the transcript shows.  A loop body's output is recorded against
  // the loop and an iteration index, so a selected body row resolves to
  // its loop (focusFor).
  const shown = useMemo<ThreadFocus | null>(() => {
    if (!focus) {
      return defaultFocus(sections, run, runningByBlock,
        { activity, keep: followedRef.current });
    }
    if (focus.index != null) {
      return { blockId: focus.blockId, index: focus.index, passKey: focus.passKey ?? null };
    }
    const s = sections.find(x => x.block.id === focus.blockId);
    if (!s) return { blockId: focus.blockId, index: null, passKey: null };
    const at = focusFor(s, run);
    return focusFor(s, run, runningByBlock[at.blockId] ?? []);
  }, [focus, sections, run, runningByBlock, activity]);

  // A selection ends following; the next follow joins afresh.
  useEffect(() => {
    followedRef.current = focus ? null : (shown?.blockId ?? null);
  }, [focus, shown?.blockId]);

  const bucket = useMemo(() => {
    if (!shown) return null;
    for (let i = live.iterations.length - 1; i >= 0; i--) {
      const it = live.iterations[i];
      if (it.blockId === shown.blockId
        && (shown.index == null || it.index === shown.index)) return it;
    }
    return null;
  }, [shown, live.iterations]);

  const streamText = bucket?.streamText
    || (shown && shown.index == null ? live.text[shown.blockId] : '') || '';
  const hasTranscript = !!bucket?.segments?.length || !!streamText;

  // A block with nothing streamed this session shows what the run kept.
  const [artifact, setArtifact] = useState<Artifact | null>(null);
  useEffect(() => {
    setArtifact(null);
    if (!shown || hasTranscript) return;
    if (shown.index == null) {
      setArtifact(run.block_states?.[shown.blockId]?.artifact ?? null);
      return;
    }
    const summary = run.block_states?.[shown.blockId]?.iteration_summaries
      ?.find(s => s.index === shown.index
        && (s.pass_key ?? null) === (shown.passKey ?? null));
    if (!summary?.has_artifact) return;
    let cancelled = false;
    getIterationArtifact(projectId, run.id, shown.blockId, shown.index, shown.passKey)
      .then(a => { if (!cancelled) setArtifact(a); })
      .catch(() => { /* the pane says no output was kept */ });
    return () => { cancelled = true; };
  }, [shown?.blockId, shown?.index, shown?.passKey, run.id, run.status, projectId, hasTranscript]);  // eslint-disable-line react-hooks/exhaustive-deps

  // With the card away the outline no longer says where this is, so the
  // header carries the path.
  const headLabel = useMemo(() => {
    if (!shown) return '';
    const owner = findBlockInRun(root, run.call_snapshots, shown.blockId);
    const parts = [owner ? blockLabel(owner) : shown.blockId];
    if (focus && focus.blockId !== shown.blockId) {
      const sel = findBlockInRun(root, run.call_snapshots, focus.blockId);
      if (sel) parts.push(blockLabel(sel));
    }
    return parts.join(' › ') + (shown.index != null ? ` · #${shown.index}` : '');
  }, [shown, focus, root, run.call_snapshots]);

  const shownStatus = shown
    ? (sections.find(s => s.block.id === shown.blockId)?.status ?? 'queued')
    : 'queued';
  const blockLive = isLive && (bucket ? bucket.status === 'running' : shownStatus === 'running');

  // The note composer starts on the block being read.
  const steerTargets = useMemo(() => {
    if (!steer || !shown) return steer?.targets ?? [];
    const mine = (t: SteerTarget) => t.blockId === shown.blockId
      && (shown.index == null || t.index === shown.index);
    return [...steer.targets.filter(mine), ...steer.targets.filter(t => !mine(t))];
  }, [steer, shown]);

  const topLevel = useMemo(() => sections.filter(s => s.depth === 0), [sections]);

  // The stepper in the header: only when the block in view is a loop.
  const iterNav = useMemo(() => {
    if (!shown) return null;
    if (!sections.find(s => s.block.id === shown.blockId)?.isLoop) return null;
    const st = run.block_states?.[shown.blockId];
    const liveIndices = live.iterations
      .filter(it => it.blockId === shown.blockId
        && (it.segments?.length || it.streamText))
      .map(it => it.index);
    return buildIterationNav(st?.iteration_summaries, {
      runningIndices: isLive ? (runningByBlock[shown.blockId] ?? []) : [],
      liveIndices,
      planned: st?.planned_iterations,
    });
  }, [shown, sections, run, live.iterations, runningByBlock, isLive]);

  return (
    <div ref={rootRef}
         className={`tc-run${cardShown ? '' : ' tc-run--card-away'}${sized ? ' tc-run--sized' : ''}`}
         style={sized
           ? ({ '--tc-run-card-w': `${cardWidth}px` } as React.CSSProperties)
           : undefined}
         data-testid="run-thread-pane">
      {hasCard && !cardAway && (
        <>
        <div className="tc-run__card" ref={cardRef}>
          <div className="tc-run__card-head">
            <span>CARD</span>
            <button type="button" className="tc-run__toggle"
                    title="Put the card away" onClick={() => setCardAway(true)}>«</button>
          </div>
          {card}
        </div>
        <div
          className={`tc-run__divider${dragging ? ' tc-run__divider--dragging' : ''}`}
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize the card column"
          tabIndex={0}
          title="Drag to resize the card. Double-click to reset."
          data-testid="run-card-divider"
          onMouseDown={onDividerMouseDown}
          onDoubleClick={() => commitWidth(null)}
          onKeyDown={onDividerKeyDown}
        />
        </>
      )}
      {hasCard && cardAway && (
        <div className="tc-run__rail">
          <button type="button" className="tc-run__toggle"
                  title="Show the card" onClick={() => setCardAway(false)}>»</button>
          {topLevel.map(s => (
            <button
              key={s.block.id}
              type="button"
              data-testid="run-rail-glyph"
              className={
                `tc-run__rail-glyph tc-run__rail-glyph--${s.status}`
                + (focus?.blockId === s.block.id ? ' tc-run__rail-glyph--selected' : '')
              }
              title={blockLabel(s.block)}
              onClick={() => onFocus(s.block.id, null)}
            >
              {STATUS_GLYPHS[s.status] ?? '○'}
            </button>
          ))}
          <span className="tc-run__rail-label">CARD</span>
        </div>
      )}

      <div className="tc-run__pane">
        <div className="tc-run__pane-head" data-testid="run-pane-head">
          <span className={`tc-run__pane-glyph tc-run__pane-glyph--${shownStatus}`}>
            {STATUS_GLYPHS[shownStatus] ?? '○'}
          </span>
          <span className="tc-run__pane-label">{headLabel || 'Run'}</span>
          {iterNav && shown && (
            <IterationStepper
              nav={iterNav}
              current={{ index: shown.index, passKey: shown.passKey }}
              onSelect={(index, passKey) => onFocus(shown.blockId, index, passKey)}
            />
          )}
          {focus && (
            <button type="button" className="tc-run__follow"
                    title={isLive
                      ? 'Go back to following whichever block is running'
                      : 'Clear the selection and show the run as it ended'}
                    onClick={onFollow}>
              {isLive ? 'follow run' : 'show run log'}
            </button>
          )}
        </div>
        <div className="tc-run__body">
          {hasTranscript ? (
            <RunTranscript
              segments={bucket?.segments}
              fallbackText={streamText}
              live={blockLive}
            />
          ) : artifact?.summary ? (
            <RunTranscript fallbackText={artifact.summary} live={false} />
          ) : (
            <div className="tc-run__empty">
              {!shown
                ? 'Nothing has run yet.'
                : shownStatus === 'queued'
                ? 'Not reached.'
                : shownStatus === 'running'
                ? 'Waiting for output…'
                : 'No output was kept for this block.'}
            </div>
          )}
        </div>
        {steer && isLive && (
          <SteerComposer
            targets={steerTargets} notes={steer.notes}
            busy={steer.busy} onSend={steer.onSend}
          />
        )}
      </div>
    </div>
  );
};

export default RunThreadPane;
