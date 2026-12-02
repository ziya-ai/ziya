/**
 * useBlockControls — per-block operator controls for one live run.
 *
 * Controls live in a sidecar next to the run record, not on it, so they
 * are fetched separately.  ``tick`` is any value that changes when the
 * run snapshot is refetched (the run object itself works): the executor
 * emits ``block_control`` when a pause takes hold or a skip is carried
 * out, the stream hook refetches the run on it, and that refetch is what
 * brings the controls up to date here.
 */
import { useCallback, useEffect, useState } from 'react';
import {
  clearBlockControl, getBlockControls, setBlockControl,
} from '../services/taskRunApi';
import type { BlockControlAction, BlockControls } from '../types/task_run';

export function useBlockControls(
  projectId: string | null | undefined,
  runId: string | null | undefined,
  live: boolean,
  tick: unknown,
  onError?: (message: string) => void,
) {
  const [controls, setControls] = useState<BlockControls>({});
  const [busyId, setBusyId] = useState<string | null>(null);

  useEffect(() => {
    if (!projectId || !runId || !live) {
      // A finished run has no controls; keep the same object when
      // already empty so this does not re-render on every refetch.
      setControls(prev => (Object.keys(prev).length ? {} : prev));
      return;
    }
    let cancelled = false;
    getBlockControls(projectId, runId)
      .then(c => { if (!cancelled) setControls(c); })
      .catch(() => { /* keep the last known controls */ });
    return () => { cancelled = true; };
  }, [projectId, runId, live, tick]);

  /** Set a control, or clear it with ``null``. */
  const apply = useCallback(async (
    blockId: string, action: BlockControlAction | null,
  ) => {
    if (!projectId || !runId) return;
    setBusyId(blockId);
    try {
      setControls(action == null
        ? await clearBlockControl(projectId, runId, blockId)
        : await setBlockControl(projectId, runId, blockId, action));
    } catch (e) {
      onError?.(String(e instanceof Error ? e.message : e));
    } finally {
      setBusyId(null);
    }
  }, [projectId, runId, onError]);

  return { controls, busyId, apply };
}

export default useBlockControls;
