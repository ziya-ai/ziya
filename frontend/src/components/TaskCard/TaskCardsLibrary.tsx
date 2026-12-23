import { listenMouseDrag } from '../../utils/mouseDrag';
/**
 * TaskCardsLibrary — browse, edit, launch saved task cards.
 *
 * Option (a) from the rollout plan: a Modal-hosted library surface,
 * mirroring MemoryBrowser's shape.  Inline-in-chat rendering is a
 * separate component (option b) that reuses TaskCardEditor directly.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Modal, Input, Button, Tooltip, message, Empty, Tag, Dropdown, Segmented, Space,
} from 'antd';
import {
  PlusOutlined, DeleteOutlined, CopyOutlined, SearchOutlined,
  PlayCircleOutlined, StopOutlined, ReloadOutlined, InboxOutlined,
  MoreOutlined, PushpinOutlined, FolderOutlined, FolderAddOutlined,
  DownloadOutlined, UploadOutlined, AppstoreOutlined, ClockCircleOutlined,
  DownOutlined,
} from '@ant-design/icons';
import { useProject } from '../../context/ProjectContext';
import { useChatContext } from '../../context/ChatContext';
import { shouldSeedTitleFromTaskCard } from '../../utils/conversationTitle';
import type { TaskCard, Block, TaskScope } from '../../types/task_card';
import type { TaskRun } from '../../types/task_run';
import { useTaskRunStream } from '../../hooks/useTaskRunStream';
import { TASK_CARD_SAVED_EVENT } from '../../hooks/useTaskBindings';
import { taskCardApi, type CardScopeStatus } from '../../services/taskCardApi';
import { cancelTaskRun, listTaskRuns } from '../../services/taskRunApi';
import { createBinding } from '../../services/taskBindingApi';
import { TaskCardEditor } from './TaskCardEditor';
import { LessonsPanel } from './LessonsPanel';
import type { LessonCardSummary } from '../../services/taskCardApi';
import { BlockScopeButton } from './BlockScopeButton';
import { ImportCwdMapModal } from './ImportCwdMapModal';
import {
  hasLiveRuns, indexRunsByCard, summarizeCardRuns,
} from './deckRunIndex';
import { PROPOSED_TAG } from '../TaskCardLaunchButton';
import { SchedulesPanel } from './SchedulesPanel';
import { DeckRunPane } from './DeckRunPane';
import { DeckPaneStrip, DeckPaneTab } from './DeckPaneChrome';
import { useDeckRunEntries } from './useDeckRunEntries';
import {
  defaultEntryId, entriesWantEyes, type OutlineMarker,
} from './deckRunPaneModel';
import {
  DEF_MIN_WIDTH, effectivePaneView, loadDeckLayout, saveDeckLayout,
  settleDivider, viewOnCardOpen, type DeckLayout, type DeckPaneView,
} from './deckLayout';
import { SCHEDULES_OPEN_EVENT } from './scheduleCadence';
import { layoutViewportHeight, layoutViewportWidth, toLayoutPx } from '../../utils/uiScale';

// Client-only pin set, mirroring the conversation sidebar's
// ZIYA_PINNED_FOLDERS pattern (see MUIChatHistory.tsx). Task Cards have no
// `pinned` field server-side by design: pins are a personal, per-browser
// affordance layered on top of the card list, not a shared card property.
const PINNED_TASK_CARDS_KEY = 'ZIYA_PINNED_TASK_CARDS';

function loadPinnedCardIds(): Set<string> {
  try {
    const raw = localStorage.getItem(PINNED_TASK_CARDS_KEY);
    if (raw) return new Set(JSON.parse(raw));
  } catch (error) {
    console.error('Error loading pinned task cards:', error);
  }
  return new Set();
}

// Deck sidebar width — personal, per-browser, like the pin set above.
const SIDEBAR_WIDTH_KEY = 'ZIYA_TASK_DECK_SIDEBAR_WIDTH';
const SIDEBAR_MIN_WIDTH = 180;
const SIDEBAR_MAX_WIDTH = 600;
const SIDEBAR_DEFAULT_WIDTH = 260;

const clampSidebarWidth = (w: number): number =>
  Math.max(SIDEBAR_MIN_WIDTH, Math.min(SIDEBAR_MAX_WIDTH, w));

function loadSidebarWidth(): number {
  try {
    const raw = localStorage.getItem(SIDEBAR_WIDTH_KEY);
    const parsed = raw ? parseInt(raw, 10) : NaN;
    if (Number.isFinite(parsed)) return clampSidebarWidth(parsed);
  } catch (error) {
    console.error('Error loading task deck sidebar width:', error);
  }
  return SIDEBAR_DEFAULT_WIDTH;
}

// Dialog (modal) size — same personal, per-browser treatment as the
// sidebar width above.  Stored raw and clamped on read, so moving between
// a laptop and a large display doesn't strand the dialog at a size the
// smaller screen cannot show.
const DIALOG_SIZE_KEY = 'ZIYA_TASK_DECK_DIALOG_SIZE';
const DIALOG_MIN_WIDTH = 640;
const DIALOG_MIN_HEIGHT = 320;
// The deck exists to edit card content, so the default is the available
// viewport, not a fixed 1000px that is under half of a large display.
const defaultDialogWidth = (): number => Math.round(layoutViewportWidth() * 0.92);
const defaultDialogHeight = (): number => layoutViewportHeight() - DIALOG_CHROME_HEIGHT;

// Chrome the Modal adds around the body (title bar, paddings, the resize
// grip) plus its top offset (DIALOG_TOP).  The stored height is the
// body's inner height, so the viewport cap has to leave room for this.
const DIALOG_TOP = 24;
const DIALOG_CHROME_HEIGHT = 160;

// Dialog geometry is in layout px; window.inner* is unzoomed viewport px and
// pointer deltas likewise — all go through uiScale.ts conversions.
const clampDialogWidth = (w: number): number =>
  Math.max(DIALOG_MIN_WIDTH, Math.min(layoutViewportWidth() - 32, w));
const clampDialogHeight = (h: number): number =>
  Math.max(DIALOG_MIN_HEIGHT, Math.min(layoutViewportHeight() - DIALOG_CHROME_HEIGHT, h));

function loadDialogSize(): { width: number; height: number } {
  // Layout px (zoom-aware), the same measure resetDialogSize uses, so the
  // first open and a reset agree under UI zoom.
  const fallbackWidth = defaultDialogWidth();
  const fallbackHeight = defaultDialogHeight();
  try {
    const raw = localStorage.getItem(DIALOG_SIZE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as { width?: number; height?: number };
      return {
        width: clampDialogWidth(Number.isFinite(parsed.width) ? parsed.width! : fallbackWidth),
        height: clampDialogHeight(Number.isFinite(parsed.height) ? parsed.height! : fallbackHeight),
      };
    }
  } catch (error) {
    console.error('Error loading task deck dialog size:', error);
  }
  return { width: clampDialogWidth(fallbackWidth), height: clampDialogHeight(fallbackHeight) };
}

// Tags double as "folders" for Task Cards (no dedicated folder model
// server-side). A tag prefixed with this marker is treated as a folder
// membership rather than a plain search-matchable tag, so it can be
// rendered/grouped distinctly without a schema change.
const FOLDER_TAG_PREFIX = 'folder:';
const folderNameFromTag = (tag: string): string => tag.slice(FOLDER_TAG_PREFIX.length);
const folderTagFromName = (name: string): string => `${FOLDER_TAG_PREFIX}${name}`;

// Cards saved straight from an AI proposal in chat (see
// TaskCardLaunchButton). Grouped separately so a burst of accepted
// proposals doesn't bury hand-authored cards, and because they're the
// ones most likely to still need their permissions signed. Deliberately a
// plain tag, not a `folder:` one, so it does not consume the card's single
// folder slot — a proposal can still be filed into a folder.
const isProposed = (c: TaskCard): boolean => c.tags.includes(PROPOSED_TAG);

// Save a JSON document through the browser's download path.  The server
// sets Content-Disposition too, but a fetch() response is not a navigation,
// so the file name has to be applied here.
function downloadJson(data: unknown, filename: string): void {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

const exportFilename = (stem: string): string =>
  `${(stem.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '') || 'task-cards')}.ziya-task-cards.json`;

interface Props {
  visible: boolean;
  onClose: () => void;
  /** When set, Launch creates a binding to this chat instead of a
   *  plain unbound launch.  The anchor_message_id should be the id
   *  of the last message in the chat at launch time. */
  chatId?: string;
  anchorMessageId?: string | null;
  /** When set, the deck opens directly into this card's editor (inline
   *  tile "Edit card" backlink).  One-shot: consumed on open. */
  initialCardId?: string;
  /** Which tab the dialog opens on.  "Manage schedules" links open it on
   *  Schedules; everything else opens on Cards. */
  initialView?: 'cards' | 'schedules';
}

function emptyRoot(): Block {
  return {
    block_type: 'task', id: '', name: 'New task',
    instructions: '', body: [],
  };
}

export const TaskCardsLibrary: React.FC<Props> = ({
  visible, onClose, chatId, anchorMessageId, initialCardId, initialView,
}) => {
  const { currentProject, updateProject } = useProject();
  const {
    addRunningTaskConversation, startNewChat, loadConversation,
    conversations, setConversations,
  } = useChatContext();
  const projectId = currentProject?.id ?? '';

  // Deck-level (project-wide) Task Card permissions baseline — merged
  // additively with each card's own scope (see ProjectSettings.taskScope).
  const deckScope: TaskScope = currentProject?.settings?.taskScope ?? { paths: [], tools: [], skills: [] };
  const handleDeckScopeChange = useCallback((next: TaskScope) => {
    if (!currentProject) return;
    updateProject(currentProject.id, {
      settings: { ...currentProject.settings, taskScope: next },
    });
  }, [currentProject, updateProject]);

  const [cards, setCards] = useState<TaskCard[]>([]);
  // Cards or Schedules.  Schedules live here rather than behind their own
  // header button: they are a property of cards, and opening one from the
  // list lands on it in the Cards tab.
  const [view, setView] = useState<'cards' | 'schedules'>(initialView ?? 'cards');
  // Already open (e.g. "Manage schedules" from a Schedule block in the editor).
  useEffect(() => {
    const onOpen = () => setView('schedules');
    window.addEventListener(SCHEDULES_OPEN_EVENT, onOpen);
    return () => window.removeEventListener(SCHEDULES_OPEN_EVENT, onOpen);
  }, []);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [draft, setDraft] = useState<TaskCard | null>(null);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState('');

  // cardId -> escalation/signature status, for the deck-list badge.
  const [scopeMap, setScopeMap] = useState<Record<string, CardScopeStatus>>({});

  // cardId -> self-improvement aggregates (🌱 badge + lessons panel
  // gate).  ONE request for the whole deck (see the run-index comment
  // below for why per-card fetching is the wrong shape here).
  const [lessonsMap, setLessonsMap] =
    useState<Record<string, LessonCardSummary>>({});

  // cardId -> that card's runs, newest first.  One project-wide request
  // rather than a fetch per card: the deck opens with every card visible,
  // so per-card fetching would be an N-request burst on every open — the
  // reason the deck previously settled for the card's `run_count` integer
  // and could say nothing about whether anything was still running.
  const [runIndex, setRunIndex] = useState<Map<string, TaskRun[]>>(new Map());

  // Pinned card ids — client-only (see loadPinnedCardIds above).
  const [pinnedIds, setPinnedIds] = useState<Set<string>>(() => loadPinnedCardIds());
  useEffect(() => {
    try {
      localStorage.setItem(PINNED_TASK_CARDS_KEY, JSON.stringify([...pinnedIds]));
    } catch (error) {
      console.error('Error saving pinned task cards:', error);
    }
  }, [pinnedIds]);
  const togglePinCard = useCallback((id: string) => {
    setPinnedIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  // Resizable list pane.  Width is committed to localStorage only on
  // pointer-up so a drag doesn't produce a write per mousemove frame.
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => loadSidebarWidth());
  const [resizing, setResizing] = useState(false);
  const dragRef = useRef<{ startX: number; startWidth: number } | null>(null);

  const handleResizeStart = useCallback((e: React.MouseEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    dragRef.current = { startX: e.clientX, startWidth: sidebarWidth };
    setResizing(true);
  }, [sidebarWidth]);

  useEffect(() => {
    if (!resizing) return;
    const onMove = (e: MouseEvent) => {
      if (!dragRef.current) return;
      const { startX, startWidth } = dragRef.current;
      setSidebarWidth(clampSidebarWidth(startWidth + toLayoutPx(e.clientX - startX)));
    };
    const onUp = () => {
      dragRef.current = null;
      setResizing(false);
    };
    const onCancel = onUp;
    const detach = listenMouseDrag(onMove, onUp, onCancel);
    const prevUserSelect = document.body.style.userSelect;
    const prevCursor = document.body.style.cursor;
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
    return () => {
      detach();
      document.body.style.userSelect = prevUserSelect;
      document.body.style.cursor = prevCursor;
    };
  }, [resizing]);

  useEffect(() => {
    if (resizing) return;
    try {
      localStorage.setItem(SIDEBAR_WIDTH_KEY, String(sidebarWidth));
    } catch (error) {
      console.error('Error saving task deck sidebar width:', error);
    }
  }, [sidebarWidth, resizing]);

  // Resizable dialog.  The grip sits at the bottom-right of the body, so a
  // horizontal drag moves the width by 2x the pointer delta: the Modal is
  // centre-aligned, so its right edge only advances by half of any width
  // increase.  Vertically the Modal is top-anchored, so height tracks the
  // pointer 1:1.
  const [dialogSize, setDialogSize] = useState(() => loadDialogSize());
  const [dialogResizing, setDialogResizing] = useState(false);
  const dialogDragRef = useRef<
    { startX: number; startY: number; startWidth: number; startHeight: number } | null
  >(null);

  const handleDialogResizeStart = useCallback((e: React.MouseEvent) => {
    if (e.button !== 0) return;
    e.preventDefault();
    dialogDragRef.current = {
      startX: e.clientX, startY: e.clientY,
      startWidth: dialogSize.width, startHeight: dialogSize.height,
    };
    setDialogResizing(true);
  }, [dialogSize]);

  const resetDialogSize = useCallback(() => {
    setDialogSize({
      width: clampDialogWidth(defaultDialogWidth()),
      height: clampDialogHeight(defaultDialogHeight()),
    });
  }, []);

  useEffect(() => {
    if (!dialogResizing) return;
    const onMove = (e: MouseEvent) => {
      const d = dialogDragRef.current;
      if (!d) return;
      setDialogSize({
        width: clampDialogWidth(d.startWidth + toLayoutPx(e.clientX - d.startX) * 2),
        height: clampDialogHeight(d.startHeight + toLayoutPx(e.clientY - d.startY)),
      });
    };
    const onUp = () => {
      dialogDragRef.current = null;
      setDialogResizing(false);
    };
    const onCancel = onUp;
    const detach = listenMouseDrag(onMove, onUp, onCancel);
    const prevUserSelect = document.body.style.userSelect;
    const prevCursor = document.body.style.cursor;
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'nwse-resize';
    return () => {
      detach();
      document.body.style.userSelect = prevUserSelect;
      document.body.style.cursor = prevCursor;
    };
  }, [dialogResizing]);

  useEffect(() => {
    if (dialogResizing) return;
    try {
      localStorage.setItem(DIALOG_SIZE_KEY, JSON.stringify(dialogSize));
    } catch (error) {
      console.error('Error saving task deck dialog size:', error);
    }
  }, [dialogSize, dialogResizing]);

  // The dialog can now be narrowed below the stored sidebar width, so the
  // sidebar has to yield rather than squeeze the editor pane to nothing.
  // Reserve 320px for the editor before honouring the sidebar's width.
  const effectiveSidebarWidth = Math.min(
    sidebarWidth,
    Math.max(SIDEBAR_MIN_WIDTH, dialogSize.width - 320),
  );

  // Active run tracking — id is seeded on launch; hook streams status.
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const { run: activeRun, refresh: refreshActiveRun } =
    useTaskRunStream(projectId, activeRunId ?? undefined);

  const reload = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    // Runs are supplementary to the card list, so this is its own
    // try/catch: a deck that refuses to render its cards because the run
    // endpoint hiccuped is strictly worse than one showing no run badges.
    try {
      setRunIndex(indexRunsByCard(await listTaskRuns(projectId, { summary: true })));
    } catch (e) {
      console.debug('TaskCardsLibrary: run list fetch failed', e);
      setRunIndex(new Map());
    }
    // Lesson aggregates are supplementary the same way runs are: a
    // deck without 🌱 badges is degraded, not broken, so a failure
    // here must not take the card list down with it.
    try {
      setLessonsMap((await taskCardApi.lessonsSummary(projectId)).cards);
    } catch (e) {
      console.debug('TaskCardsLibrary: lessons summary fetch failed', e);
      setLessonsMap({});
    }
    try {
      const list = await taskCardApi.list(projectId);
      setCards(list);
      // Fetch per-card escalation/signature status in parallel so the deck
      // list can badge which cards carry shell/write escalation and whether
      // it is signed. Failures are non-fatal: a card simply shows no badge.
      const entries = await Promise.all(list.map(async (c) => {
        try {
          return [c.id, await taskCardApi.scopeStatus(projectId, c.id)] as const;
        } catch {
          return [c.id, null] as const;
        }
      }));
      const next: Record<string, CardScopeStatus> = {};
      for (const [id, st] of entries) {
        if (st) next[id] = st;
      }
      setScopeMap(next);
    } catch (e) {
      message.error(`Failed to load task cards: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, [projectId]);

  useEffect(() => { if (visible) reload(); }, [visible, reload]);

  // Keep the run rows current while the deck is open and something is
  // actually live.  Gated on `hasLiveRuns` in both directions: an idle
  // deck issues no requests at all, and a deck watching a running card
  // does not need a manual Refresh to notice it finished — the previous
  // behaviour, where a card's state was only as fresh as the last open.
  //
  // Polling rather than the WS stream used for a single active run: this
  // watches EVERY card's runs, and opening a socket per run would be a
  // connection per row for a surface the user glances at.
  const runsLive = hasLiveRuns(runIndex);
  useEffect(() => {
    if (!visible || !projectId || !runsLive) return;
    let cancelled = false;
    // One request at a time: a tick that finds the last one unanswered is
    // skipped, so a slow server does not accumulate responses.
    let inFlight = false;
    const timer = setInterval(async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const runs = await listTaskRuns(projectId, { summary: true });
        if (!cancelled) setRunIndex(indexRunsByCard(runs));
      } catch {
        // Transient: keep the last good index rather than blanking the
        // rows on one failed poll.
      } finally {
        inFlight = false;
      }
    }, 4000);
    return () => { cancelled = true; clearInterval(timer); };
  }, [visible, projectId, runsLive]);

  // Keep the deck-list "Unsigned" badge in lock-step with the editor's own
  // re-check: when the open editor re-fetches a card's escalation status
  // (e.g. after you sign its scope), it calls this so scopeMap — the source
  // for the badge — updates without a full modal reload.  Stable identity
  // (empty deps, functional setState) so it never retriggers the editor's
  // status-refresh effect.
  const handleScopeStatusChange = useCallback(
    (cardId: string, status: CardScopeStatus | null) => {
      setScopeMap(prev => {
        if (!status) {
          const { [cardId]: _drop, ...rest } = prev;
          return rest;
        }
        return { ...prev, [cardId]: status };
      });
    }, []);

  const loadCard = useCallback(async (id: string) => {
    if (!projectId) return;
    try {
      const c = await taskCardApi.get(projectId, id);
      setSelectedId(id);
      setDraft(c);
      setActiveRunId(null);
    } catch (e) {
      message.error(`Failed to load card: ${String(e)}`);
    }
  }, [projectId]);

  // One-shot deep-link: when the deck opens with an initialCardId (the inline
  // tile "Edit card" backlink), jump straight into that card's editor.  A ref
  // guards against re-firing — without it, closing the editor back to the
  // list while the prop is still set would immediately reopen the card.
  const consumedInitialId = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!visible) { consumedInitialId.current = undefined; return; }
    if (initialCardId && consumedInitialId.current !== initialCardId) {
      consumedInitialId.current = initialCardId;
      setView('cards');
      loadCard(initialCardId);
    }
  }, [visible, initialCardId, loadCard]);

  const handleNew = useCallback(async () => {
    if (!projectId) return;
    try {
      const c = await taskCardApi.create(projectId, {
        name: 'Untitled', description: '', root: emptyRoot(), tags: [],
      });
      await reload();
      loadCard(c.id);
    } catch (e) {
      message.error(`Failed to create: ${String(e)}`);
    }
  }, [projectId, reload, loadCard]);

  const handleSave = useCallback(async () => {
    if (!projectId || !draft) return;
    try {
      await taskCardApi.update(projectId, draft.id, {
        name: draft.name, description: draft.description,
        root: draft.root, scope: draft.scope, tags: draft.tags,
      });
      window.dispatchEvent(new CustomEvent(TASK_CARD_SAVED_EVENT, {
        detail: { cardId: draft.id },
      }));
      await reload();
      message.success('Saved');
    } catch (e) {
      message.error(`Save failed: ${String(e)}`);
    }
  }, [projectId, draft, reload]);

  // An unlisted (conversation-only) card opens here via a tile's Edit
  // backlink even though the list never shows it.  Promote in place —
  // an UPDATE keeps card and block ids, so a signature obtained against
  // the conversation-only copy still applies.  Plain Save deliberately
  // leaves the flag alone: editing a card is not the same as filing it.
  const handleAddToDeck = useCallback(async () => {
    if (!projectId || !draft) return;
    try {
      const updated = await taskCardApi.update(projectId, draft.id, {
        name: draft.name, description: draft.description,
        root: draft.root, scope: draft.scope, tags: draft.tags, draft: false,
      });
      setDraft(updated);
      window.dispatchEvent(new CustomEvent(TASK_CARD_SAVED_EVENT, {
        detail: { cardId: draft.id },
      }));
      await reload();
      message.success('Added to deck');
    } catch (e) {
      message.error(`Add to deck failed: ${String(e)}`);
    }
  }, [projectId, draft, reload]);

  const handleDuplicate = useCallback(async (id: string) => {
    if (!projectId) return;
    try {
      const copy = await taskCardApi.duplicate(projectId, id);
      await reload();
      loadCard(copy.id);
    } catch (e) {
      message.error(`Duplicate failed: ${String(e)}`);
    }
  }, [projectId, reload, loadCard]);

  const handleDelete = useCallback(async (id: string) => {
    if (!projectId) return;
    try {
      await taskCardApi.delete(projectId, id);
      if (selectedId === id) {
        setSelectedId(null); setDraft(null); setActiveRunId(null);
      }
      await reload();
    } catch (e) {
      message.error(`Delete failed: ${String(e)}`);
    }
  }, [projectId, selectedId, reload]);

  // Export: one card, or the whole deck.  Portable form only (no id, run
  // history or version), so the file imports cleanly into another project.
  const handleExport = useCallback(async (ids?: string[]) => {
    if (!projectId) return;
    try {
      const data = await taskCardApi.exportCards(projectId, ids);
      const stem = data.cards.length === 1 ? (data.cards[0].name || 'task-card') : 'task-cards';
      downloadJson(data, exportFilename(stem));
      message.success(data.cards.length === 1
        ? 'Card exported' : `${data.cards.length} cards exported`);
    } catch (e) {
      message.error(`Export failed: ${String(e)}`);
    }
  }, [projectId]);

  // Import: a hidden <input type=file> is the whole picker.  Imported
  // cards get fresh block ids, so an escalating card arrives unsigned —
  // the deck badge and the editor banner carry the ziya-approve command.
  // Before writing, the file is inspected for absolute scope.cwd paths
  // (they belong to the exporting machine); if any, ImportCwdMapModal
  // lets the user map each to a local directory.
  const importInputRef = useRef<HTMLInputElement | null>(null);
  const [pendingImport, setPendingImport] = useState<
    { payload: unknown; cwds: string[]; count: number } | null>(null);
  const runImport = useCallback(async (payload: unknown, cwdMap?: Record<string, string>) => {
    if (!projectId) return;
    try {
      const result = await taskCardApi.importCards(projectId, payload, cwdMap);
      await reload();
      if (result.cards.length === 1) loadCard(result.cards[0].id);
      message.success(result.count === 1
        ? `Imported "${result.cards[0].name || 'Untitled'}"`
        : `Imported ${result.count} cards`);
      if (result.warnings.length > 0) {
        Modal.warning({
          title: 'Imported with warnings',
          width: 560,
          content: (
            <ul style={{ paddingLeft: 18, fontSize: 12, maxHeight: 300, overflow: 'auto' }}>
              {result.warnings.map((w, i) => (
                <li key={i} style={{ whiteSpace: 'pre-wrap' }}>{w}</li>
              ))}
            </ul>
          ),
        });
      }
    } catch (e) {
      message.error(`Import failed: ${String(e)}`);
    }
  }, [projectId, reload, loadCard]);
  const handleImportFile = useCallback(async (file: File | undefined) => {
    if (!projectId || !file) return;
    let payload: unknown;
    try {
      payload = JSON.parse(await file.text());
    } catch {
      message.error(`${file.name} is not valid JSON`);
      return;
    }
    let cwds: string[] = [];
    let count = 0;
    try {
      const insp = await taskCardApi.inspectImport(projectId, payload);
      cwds = insp.cwds;
      count = insp.count;
    } catch (e) {
      message.error(`Import failed: ${String(e)}`);
      return;
    }
    if (cwds.length > 0) {
      setPendingImport({ payload, cwds, count });
      return;
    }
    await runImport(payload);
  }, [projectId, runImport]);

  // "Folders" are just tags prefixed with FOLDER_TAG_PREFIX (see note near
  // the constant above) — no dedicated backend model, so these mutate a
  // card's existing `tags` array through the normal update endpoint.
  const setCardFolder = useCallback(async (id: string, folderName: string | null) => {
    if (!projectId) return;
    const card = cards.find(c => c.id === id) ?? (draft?.id === id ? draft : null);
    if (!card) return;
    const withoutFolders = card.tags.filter(t => !t.startsWith(FOLDER_TAG_PREFIX));
    const nextTags = folderName ? [...withoutFolders, folderTagFromName(folderName)] : withoutFolders;
    try {
      const updated = await taskCardApi.update(projectId, id, { tags: nextTags });
      if (draft?.id === id) setDraft(updated);
      await reload();
    } catch (e) {
      message.error(`Move to folder failed: ${String(e)}`);
    }
  }, [projectId, cards, draft, reload]);

  const [newFolderModalCardId, setNewFolderModalCardId] = useState<string | null>(null);
  const [newFolderName, setNewFolderName] = useState('');
  const handleCreateFolderAndAssign = useCallback(async () => {
    const name = newFolderName.trim();
    if (!name || !newFolderModalCardId) return;
    await setCardFolder(newFolderModalCardId, name);
    setNewFolderModalCardId(null);
    setNewFolderName('');
  }, [newFolderName, newFolderModalCardId, setCardFolder]);

  // Shared bind path: persist the draft (the binding endpoint needs a
  // durable card to reference), bind the card to targetChatId, surface the
  // inline tile, and close the deck so the user lands on the conversation.
  // All four buttons funnel through here — every bind targets a
  // conversation (the old unbound launchTaskCard path was removed).
  //
  // `staged` copies the card in WITHOUT running it: no run exists, so
  // there is no run to track and no running-task gear to raise.
  const launchToChat = useCallback(async (
    targetChatId: string, anchor: string | null, staged = false,
  ) => {
    if (!draft) return;
    await taskCardApi.update(projectId, draft.id, {
      name: draft.name, description: draft.description,
      root: draft.root, scope: draft.scope, tags: draft.tags,
    });
    const resp = await createBinding(projectId, targetChatId, {
      card_id: draft.id,
      anchor_message_id: anchor,
      staged,
    });
    if (resp.run) setActiveRunId(resp.run.id);
    // Notify the chat's useTaskBindings hook so the inline tile renders
    // immediately — same event TaskCardLaunchButton dispatches.
    window.dispatchEvent(new CustomEvent('task-binding-created', {
      detail: { bindingId: resp.binding.id, runId: resp.run?.id ?? null },
    }));
    // Gear affordance in the conversation list without waiting for the run.
    // Skipped when staged: claiming a running task with no run behind it
    // leaves a gear the reconciler has no terminal state to clear.
    if (!staged) addRunningTaskConversation(targetChatId);
    // A card bound into a conversation that has no dialog yet should take
    // the card's name rather than stay at the "New Conversation"
    // placeholder: title derivation fires only on the first HUMAN message
    // (see conversationTitle.ts), which a conversation whose first content
    // is a task tile never receives.  Applies to both run and staged binds
    // into the CURRENT conversation; the two "new" paths already seed
    // draft.name via startNewChat, so the guard is a no-op there.  Rename
    // through the unified metadata mutation path (the sidebar-rename
    // contract) so the title persists and is not reverted by the next
    // sync.  Best-effort: a rename failure must not fail a bind that
    // already succeeded.
    const target = conversations.find(c => c.id === targetChatId);
    if (target && shouldSeedTitleFromTaskCard(target) && (draft.name || '').trim()) {
      try {
        const { mutateConversationMeta } = await import('../../utils/conversationMutations');
        const result = await mutateConversationMeta(
          targetChatId, { title: draft.name },
          { projectId, fallback: target },
        );
        if (result.ok) {
          setConversations(prev => prev.map(c =>
            c.id === targetChatId
              ? { ...c, title: draft.name, _version: result.conversation?._version }
              : c));
        }
      } catch (e) {
        console.warn('TaskCardsLibrary: could not seed conversation title from card name:', e);
      }
    }
    onClose();
  }, [projectId, draft, conversations, setConversations, addRunningTaskConversation, onClose]);

  // Unsigned escalation on the card about to be launched.  Read from
  // scopeMap, which the open editor keeps current via
  // onScopeStatusChange, so this never needs its own fetch.
  const draftUnsignedCount = useMemo(() => {
    if (!draft) return 0;
    const st = scopeMap[draft.id];
    if (!st) return 0;
    return st.blocks.filter(b => b.needsSignature ?? !b.authorized).length;
  }, [draft, scopeMap]);

  // Same gate as the chat proposal block: launching with unsigned
  // escalation is allowed (authorize_scope clamps to the floor) but must
  // not be silent, or the clamp resurfaces mid-run as an opaque
  // permission failure well after the user has stopped watching.
  const confirmIfUnsigned = useCallback((onProceed: () => void) => {
    if (draftUnsignedCount === 0) { onProceed(); return; }
    Modal.confirm({
      title: 'Run without signed permissions?',
      okText: 'Run anyway',
      cancelText: 'Cancel',
      width: 520,
      content: (
        <div style={{ fontSize: 13 }}>
          <p style={{ marginTop: 0 }}>
            {draftUnsignedCount === 1
              ? '1 task in this card requests'
              : `${draftUnsignedCount} tasks in this card request`}
            {' '}shell or write permissions beyond the default safe set, and
            that escalation is <strong>not signed</strong>.
          </p>
          <p style={{ marginBottom: 0 }}>
            The run will start, but those tasks are clamped to the default
            floor — so work depending on the extra permissions fails partway
            through rather than up front. The banner in the editor lists the{' '}
            <code>ziya-approve</code> command for each block.
          </p>
        </div>
      ),
      onOk: onProceed,
    });
  }, [draftUnsignedCount]);

  const handleLaunchCurrent = useCallback(async () => {
    if (!projectId || !draft || !chatId) return;
    confirmIfUnsigned(async () => {
      try {
        await launchToChat(chatId, anchorMessageId ?? null);
        message.success('Task launched in current conversation');
      } catch (e) {
        message.error(`Launch failed: ${String(e)}`);
      }
    });
  }, [projectId, draft, chatId, anchorMessageId, launchToChat, confirmIfUnsigned]);

  // Copy without running.  Deliberately NOT gated by confirmIfUnsigned:
  // nothing executes, so there is no clamp to warn about — and staging is
  // the recommended route for an unsigned card, since the staged tile
  // carries the ziya-approve command and its own Run gate.
  const handleStageCurrent = useCallback(async () => {
    if (!projectId || !draft || !chatId) return;
    try {
      await launchToChat(chatId, anchorMessageId ?? null, true);
      message.success('Task card copied into current conversation (not started)');
    } catch (e) {
      message.error(`Copy failed: ${String(e)}`);
    }
  }, [projectId, draft, chatId, anchorMessageId, launchToChat]);

  const handleStageNew = useCallback(async () => {
    if (!projectId || !draft) return;
    try {
      const newId = await startNewChat(null, draft.name);
      if (!newId) { message.error('Could not create a new conversation'); return; }
      await launchToChat(newId, null, true);
      message.success('Task card copied into new conversation (not started)');
    } catch (e) {
      message.error(`Copy failed: ${String(e)}`);
    }
  }, [projectId, draft, startNewChat, launchToChat]);

  const handleLaunchNew = useCallback(async () => {
    if (!projectId || !draft) return;
    confirmIfUnsigned(async () => {
      try {
        // Name the new conversation after the card; startNewChat returns the
        // id and sets it current, so the user navigates there automatically.
        const newId = await startNewChat(null, draft.name);
        if (!newId) { message.error('Could not create a new conversation'); return; }
        // New chat has no messages → no anchor; the tile anchors at the top.
        await launchToChat(newId, null);
        message.success('Task launched in new conversation');
      } catch (e) {
        message.error(`Launch failed: ${String(e)}`);
      }
    });
  }, [projectId, draft, startNewChat, launchToChat, confirmIfUnsigned]);

  const handleCancel = useCallback(async () => {
    if (!projectId || !activeRun) return;
    try {
      await cancelTaskRun(projectId, activeRun.id);
      // Hook picks up run_completed; prompt a refresh in case WS lags.
      refreshActiveRun();
    } catch (e) {
      message.error(`Cancel failed: ${String(e)}`);
    }
  }, [projectId, activeRun, refreshActiveRun]);

  /** The selected card's runs, newest first.  Empty until fetched. */
  const draftRuns = useMemo(
    () => (draft ? runIndex.get(draft.id) ?? [] : []), [draft, runIndex]);

  // ── Panes: card list | definition | run ──────────────────────────
  // Each collapses to a labelled strip on its own (see deckLayout.ts).
  // The run pane exists only for a card that has runs, counting the runs
  // it is being called inside; without one the definition has the width.
  const runEntries = useDeckRunEntries(projectId, selectedId, draftRuns, runIndex);
  const hasRunPane = !!draft && runEntries.length > 0;
  const [layout, setLayout] = useState<DeckLayout>(() => loadDeckLayout());
  useEffect(() => { saveDeckLayout(layout); }, [layout]);
  const paneView = effectivePaneView(layout.view, hasRunPane);
  const setPaneView = useCallback((v: DeckPaneView) =>
    setLayout(prev => ({ ...prev, view: v })), []);
  const setListCollapsed = useCallback((c: boolean) =>
    setLayout(prev => ({ ...prev, listCollapsed: c })), []);

  // A card whose run is held, failed or live opens with the run visible.
  // Once per card: after that the view is whatever the user left it as,
  // and the run pane is never closed automatically.
  const autoOpenedFor = useRef<string | null>(null);
  useEffect(() => {
    if (!selectedId || autoOpenedFor.current === selectedId) return;
    if (!entriesWantEyes(runEntries)) return;
    autoOpenedFor.current = selectedId;
    setLayout(prev => ({ ...prev, view: viewOnCardOpen(prev.view, true) }));
  }, [selectedId, runEntries]);

  /** Status of the run the pane would open on, for the collapsed strip. */
  const leadRunStatus = useMemo(() => {
    const id = defaultEntryId(runEntries);
    return runEntries.find(e => e.runId === id)?.status ?? null;
  }, [runEntries]);
  const cardNames = useMemo(
    () => Object.fromEntries(cards.map(c => [c.id, c.name])), [cards]);
  const attentionCards = useMemo(
    () => cards.filter(c => summarizeCardRuns(runIndex.get(c.id)).attention > 0).length,
    [cards, runIndex]);

  /** Refetch the run index only; a resume from the run pane adds a run. */
  const refreshRuns = useCallback(async () => {
    if (!projectId) return;
    try {
      setRunIndex(indexRunsByCard(await listTaskRuns(projectId, { summary: true })));
    } catch {
      // Keep the last good index.
    }
  }, [projectId]);

  const handleOpenConversation = useCallback((convId: string) => {
    loadConversation(convId);
    onClose();
  }, [loadConversation, onClose]);

  // Divider between definition and run.  The width follows the pointer
  // freely while dragging and settles on release: dragged most of the
  // way to an edge, the pane on that side collapses.
  const workRef = useRef<HTMLDivElement | null>(null);
  const PANE_DIVIDER_WIDTH = 17;
  const paneAvailable = () =>
    Math.max(0, (workRef.current?.clientWidth ?? 0) - PANE_DIVIDER_WIDTH);
  const [dragRunWidth, setDragRunWidth] = useState<number | null>(null);
  const paneDragRef = useRef<
    { startX: number; startWidth: number; available: number; raw: number } | null
  >(null);
  const paneDragging = dragRunWidth != null;

  const handlePaneDragStart = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    const available = paneAvailable();
    const startWidth = Math.min(layout.runWidth, Math.max(0, available - DEF_MIN_WIDTH));
    paneDragRef.current = { startX: e.clientX, startWidth, available, raw: startWidth };
    setDragRunWidth(startWidth);
  }, [layout.runWidth]);

  useEffect(() => {
    if (!paneDragging) return;
    const onMove = (e: MouseEvent) => {
      const d = paneDragRef.current;
      if (!d) return;
      // The run pane is on the right: dragging left widens it.
      d.raw = Math.max(0, Math.min(
        d.available, d.startWidth - toLayoutPx(e.clientX - d.startX)));
      setDragRunWidth(d.raw);
    };
    const onUp = () => {
      const d = paneDragRef.current;
      paneDragRef.current = null;
      setDragRunWidth(null);
      if (d) {
        setLayout(prev => ({
          ...prev, ...settleDivider(d.raw, d.available, prev.runWidth),
        }));
      }
    };
    const onCancel = () => {
      paneDragRef.current = null;
      setDragRunWidth(null);
    };
    const detach = listenMouseDrag(onMove, onUp, onCancel);
    const prevUserSelect = document.body.style.userSelect;
    const prevCursor = document.body.style.cursor;
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
    return () => {
      detach();
      document.body.style.userSelect = prevUserSelect;
      document.body.style.cursor = prevCursor;
    };
  }, [paneDragging]);

  // Definition <-> run linking.  The run pane reports per-block markers
  // for the outline; selecting a block in either pane selects it in the
  // other.  Requests carry a sequence number so a repeat selection of
  // the same block is still delivered.
  const [outlineMarkersById, setOutlineMarkersById] =
    useState<Record<string, OutlineMarker> | null>(null);
  const markerOf = useCallback(
    (id: string) => outlineMarkersById?.[id] ?? null, [outlineMarkersById]);
  const linkSeq = useRef(0);
  const [revealBlock, setRevealBlock] =
    useState<{ blockId: string; seq: number } | null>(null);
  const [editorFocus, setEditorFocus] =
    useState<{ blockId: string; seq: number } | null>(null);
  const handleOutlineSelect = useCallback((blockId: string) =>
    setRevealBlock({ blockId, seq: ++linkSeq.current }), []);
  const handleSectionSelect = useCallback((blockId: string) =>
    setEditorFocus({ blockId, seq: ++linkSeq.current }), []);

  // Card actions, in the title bar.  Launch runs in the current
  // conversation when there is one; the caret holds the other targets.
  const runActive = activeRun?.status === 'running';
  const launchMenu = {
    items: [
      { key: 'launch-current', label: 'Launch in current conversation',
        icon: <PlayCircleOutlined />, disabled: !chatId || runActive },
      { key: 'launch-new', label: 'Launch in new conversation',
        icon: <PlayCircleOutlined />, disabled: runActive },
      { type: 'divider' as const },
      { key: 'stage-current', label: 'Copy to current conversation (no run)',
        icon: <InboxOutlined />, disabled: !chatId },
      { key: 'stage-new', label: 'Copy to new conversation (no run)',
        icon: <InboxOutlined /> },
    ],
    onClick: ({ key }: { key: string }) => {
      if (key === 'launch-current') void handleLaunchCurrent();
      else if (key === 'launch-new') void handleLaunchNew();
      else if (key === 'stage-current') void handleStageCurrent();
      else if (key === 'stage-new') void handleStageNew();
    },
  };
  const moreMenu = {
    items: [
      ...(draft?.draft
        ? [{ key: 'add-to-deck', label: 'Add to deck', icon: <InboxOutlined /> }]
        : []),
      { key: 'duplicate', label: 'Duplicate', icon: <CopyOutlined /> },
      { key: 'export', label: 'Export this card', icon: <DownloadOutlined /> },
      { type: 'divider' as const },
      { key: 'delete', label: 'Delete…', icon: <DeleteOutlined />, danger: true },
    ],
    onClick: ({ key }: { key: string }) => {
      if (!draft) return;
      if (key === 'add-to-deck') void handleAddToDeck();
      else if (key === 'duplicate') void handleDuplicate(draft.id);
      else if (key === 'export') void handleExport([draft.id]);
      else if (key === 'delete') {
        Modal.confirm({
          title: `Delete "${draft.name}"?`,
          okText: 'Delete', okButtonProps: { danger: true },
          onOk: () => handleDelete(draft.id),
        });
      }
    },
  };

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return cards;
    return cards.filter(c =>
      c.name.toLowerCase().includes(q) ||
      c.description.toLowerCase().includes(q) ||
      c.tags.some(t => t.toLowerCase().includes(q)),
    );
  }, [cards, search]);

  // Card-derived folder name for a card (first folder: tag, since a card
  // lives in at most one folder in this lightweight scheme).
  const folderOfCard = useCallback((c: TaskCard): string | null => {
    const tag = c.tags.find(t => t.startsWith(FOLDER_TAG_PREFIX));
    return tag ? folderNameFromTag(tag) : null;
  }, []);

  // Every folder name in use, so "Move to folder" can offer existing
  // folders even if their only member is currently filtered out.
  const allFolderNames = useMemo(() => {
    const names = new Set<string>();
    for (const c of cards) {
      const n = folderOfCard(c);
      if (n) names.add(n);
    }
    return [...names].sort((a, b) => a.localeCompare(b));
  }, [cards, folderOfCard]);

  // Grouping for render: pinned cards float to the top regardless of
  // folder, then folders (alphabetical), then chat-proposed cards, then
  // unfiled cards.  Proposals are split out because they arrive in bursts
  // from conversations and would otherwise bury hand-authored cards.
  const grouped = useMemo(() => {
    const pinned = filtered.filter(c => pinnedIds.has(c.id));
    const unpinned = filtered.filter(c => !pinnedIds.has(c.id));
    const byFolder = new Map<string, TaskCard[]>();
    const proposed: TaskCard[] = [];
    const unfiled: TaskCard[] = [];
    for (const c of unpinned) {
      const f = folderOfCard(c);
      if (f) {
        if (!byFolder.has(f)) byFolder.set(f, []);
        byFolder.get(f)!.push(c);
      } else if (isProposed(c)) {
        // Only when unfiled: an explicitly foldered proposal has been
        // deliberately organized, so respect that over this grouping.
        proposed.push(c);
      } else {
        unfiled.push(c);
      }
    }
    const folders = [...byFolder.entries()].sort((a, b) => a[0].localeCompare(b[0]));
    return { pinned, folders, proposed, unfiled };
  }, [filtered, pinnedIds, folderOfCard]);

  // Per-row "⋯" context menu — mirrors the conversation sidebar's
  // AntActionMenu affordances (Duplicate, Delete, Pin, Move to folder).
  const cardMenuItems = useCallback((c: TaskCard) => {
    const currentFolder = folderOfCard(c);
    const folderSubmenu = [
      ...allFolderNames.map(name => ({
        key: `folder:${name}`,
        label: name,
        icon: <FolderOutlined />,
        disabled: name === currentFolder,
      })),
      ...(allFolderNames.length > 0 ? [{ type: 'divider' as const }] : []),
      { key: 'folder:__new__', label: 'New folder…', icon: <FolderAddOutlined /> },
      ...(currentFolder ? [{ key: 'folder:__none__', label: 'Remove from folder' }] : []),
    ];
    return {
      items: [
        { key: 'duplicate', label: 'Duplicate', icon: <CopyOutlined /> },
        { key: 'export', label: 'Export…', icon: <DownloadOutlined /> },
        {
          key: 'pin',
          label: pinnedIds.has(c.id) ? 'Unpin' : 'Pin',
          icon: <PushpinOutlined />,
        },
        { key: 'move', label: 'Add to folder', icon: <FolderOutlined />, children: folderSubmenu },
        { type: 'divider' as const },
        { key: 'delete', label: 'Delete', icon: <DeleteOutlined />, danger: true },
      ],
      onClick: (info: { key: string; domEvent: { stopPropagation: () => void } }) => {
        const { key } = info;
        info.domEvent.stopPropagation();
        if (key === 'duplicate') { handleDuplicate(c.id); return; }
        if (key === 'export') { handleExport([c.id]); return; }
        if (key === 'pin') { togglePinCard(c.id); return; }
        if (key === 'delete') {
          Modal.confirm({
            title: `Delete "${c.name || 'Untitled'}"?`,
            okType: 'danger',
            onOk: () => handleDelete(c.id),
          });
          return;
        }
        if (key === 'folder:__new__') { setNewFolderModalCardId(c.id); return; }
        if (key === 'folder:__none__') { setCardFolder(c.id, null); return; }
        if (key.startsWith('folder:')) { setCardFolder(c.id, key.slice('folder:'.length)); return; }
      },
    };
  }, [allFolderNames, folderOfCard, pinnedIds, handleDuplicate, handleExport, handleDelete, togglePinCard, setCardFolder]);

  const renderCardRow = useCallback((c: TaskCard) => (
    <div
      key={c.id}
      onClick={() => loadCard(c.id)}
      style={{
        padding: '8px 10px',
        borderBottom: '1px solid rgba(128,128,128,0.15)',
        background: c.id === selectedId ? 'rgba(24,144,255,0.12)' : 'transparent',
        cursor: 'pointer',
        display: 'flex',
        alignItems: 'flex-start',
        justifyContent: 'space-between',
        gap: 4,
      }}
    >
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ fontWeight: 500, fontSize: 13, display: 'flex', alignItems: 'center', gap: 6 }}>
          {pinnedIds.has(c.id) && <PushpinOutlined style={{ fontSize: 11, opacity: 0.7 }} />}
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {c.name || 'Untitled'}
          </span>
        </div>
        {/* Badges share the metadata line, not the name line.  In the
            name row they were the only unshrinkable items, so three
            badges on a 260px sidebar left the name ellipsized to a few
            characters — the one thing the row exists to show.  Wrapping
            here lets a narrow sidebar grow the row instead. */}
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4, marginTop: 3 }}>
          {(() => {
            // Escalation/signature badge: only for cards whose blocks
            // request shell/write escalation. Red when any block is
            // unsigned, green when all escalation is signed.
            const st = scopeMap[c.id];
            const escBlocks = st?.blocks.filter(b => b.hasEscalation) ?? [];
            if (escBlocks.length === 0) return null;
            const unsigned = escBlocks.filter(b => !b.authorized).length;
            return unsigned > 0 ? (
              <Tag color="red" style={{ marginInlineEnd: 0, fontSize: 10, lineHeight: '16px', padding: '0 5px' }}>
                Unsigned · {unsigned}
              </Tag>
            ) : (
              <Tag color="green" style={{ marginInlineEnd: 0, fontSize: 10, lineHeight: '16px', padding: '0 5px' }}>
                Signed
              </Tag>
            );
          })()}
          {(() => {
            // 🌱 learning badge: cards with self-improvement history.
            // The number is ALWAYS edits applied — the count of times
            // the card's text durably changed.  Verdict-only history
            // badges as a dimmed 🌱 0 so an observe-only trial is
            // visible without reading as ten improvements (the former
            // count fallback showed 🌱 10 for a card that had never
            // once revised).  Verdicts and judge errors go in the tip.
            const ls = lessonsMap[c.id];
            if (!ls || ls.count === 0) return null;
            const errs = ls.judge_errors ?? 0;
            const streak = ls.stop_streak ?? 0;
            const tip = `${ls.edits_applied} self-revision(s) applied · `
              + `${ls.count} judge verdict(s)`
              + (errs > 0 ? ` · ${errs} judge error(s)` : '')
              + (streak > 0
                ? ` · a block has stopped ${streak} runs in a row for a reason task text cannot fix`
                : '')
              + ' — click the card, then open “Lessons learned”';
            // Orange when the environment is what's blocking the card:
            // that is the one ledger finding a person must act on.
            return (
              <Tooltip title={tip}>
                <Tag color={streak > 0 ? 'orange' : 'cyan'} style={{ marginInlineEnd: 0, fontSize: 10, lineHeight: '16px', padding: '0 5px', opacity: (ls.edits_applied > 0 || streak > 0) ? 1 : 0.7 }}>
                  🌱 {ls.edits_applied}{streak > 0 ? ` ⛔${streak}` : ''}
                </Tag>
              </Tooltip>
            );
          })()}
          {(() => {
            // Live / needs-attention badges.  Both can be present at
            // once — a retry running while the failed attempt it came
            // from is still on record — so they are separate badges
            // rather than one derived "state", which would hide
            // whichever of the two the user was not looking for.
            const s = summarizeCardRuns(runIndex.get(c.id));
            if (s.live === 0 && s.attention === 0) return null;
            return (
              <>
                {s.live > 0 && (
                  <Tooltip title={`${s.live} run(s) still in flight — click the card to open them`}>
                    <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 10, lineHeight: '16px', padding: '0 5px' }}>
                      {s.live === 1 ? 'Running' : `Running · ${s.live}`}
                    </Tag>
                  </Tooltip>
                )}
                {s.attention > 0 && (
                  <Tooltip title={
                    'Runs stopped without finishing: '
                    + Object.entries(s.byStatus)
                        .filter(([k]) => k === 'failed' || k === 'partial' || k === 'held')
                        .map(([k, n]) => `${n} ${k}`).join(', ')
                  }>
                    <Tag color="gold" style={{ marginInlineEnd: 0, fontSize: 10, lineHeight: '16px', padding: '0 5px' }}>
                      {s.attention === 1 ? 'Attention' : `Attention · ${s.attention}`}
                    </Tag>
                  </Tooltip>
                )}
              </>
            );
          })()}
        <span style={{ fontSize: 11, opacity: 0.6 }}>
          {c.root.block_type}
          {c.is_template ? ' · template' : ''}
          {/* Distinguish "saved but never launched" from "has history".
              A run_count of 0 previously rendered as nothing at all, so a
              proposal saved-but-not-yet-run looked identical to a card
              that had been exercised. */}
          {c.run_count > 0
            ? ` · ${c.run_count} run${c.run_count === 1 ? '' : 's'}`
            : ' · never run'}
          {isProposed(c) ? ' · from chat' : ''}
        </span>
        </div>
      </div>
      <Dropdown menu={cardMenuItems(c)} trigger={['click']} placement="bottomRight">
        <MoreOutlined
          style={{ fontSize: 14, opacity: 0.6, padding: '2px 4px' }}
          onClick={(e) => e.stopPropagation()}
        />
      </Dropdown>
    </div>
  ), [selectedId, pinnedIds, scopeMap, runIndex, cardMenuItems, loadCard]);

  const statusTag = activeRun ? (
    <Tag color={
      activeRun.status === 'running' ? 'blue' :
      activeRun.status === 'done' ? 'green' :
      activeRun.status === 'failed' ? 'red' :
      // Violet, matching the tile chip: a held run is stopped, not
      // broken.  Without this case it fell through to 'default' grey and
      // read as an unremarkable terminal state — indistinguishable at a
      // glance from queued.
      activeRun.status === 'held' ? 'purple' :
      activeRun.status === 'cancelled' ? 'orange' : 'default'
    }>{activeRun.status}</Tag>
  ) : null;

  return (
    <Modal
      title={
        <div className="tc-deck__title">
          <span>Task Cards</span>
          <Segmented size="small" value={view} data-testid="deck-view-switch"
            onChange={v => setView(v as 'cards' | 'schedules')}
            options={[
              { label: 'Cards', value: 'cards', icon: <AppstoreOutlined /> },
              { label: 'Schedules', value: 'schedules', icon: <ClockCircleOutlined /> },
            ]} />
          {view === 'cards' && draft && (
            <>
              <span className="tc-deck__card-name" title={draft.name}>{draft.name}</span>
              {statusTag}
              {activeRun?.error && (
                <span className="tc-deck__title-error" title={activeRun.error}>
                  {activeRun.error}
                </span>
              )}
            </>
          )}
          <span className="tc-deck__spacer" />
          {view === 'cards' && hasRunPane && (
            <Segmented size="small" value={paneView} data-testid="deck-pane-switch"
              onChange={v => setPaneView(v as DeckPaneView)}
              options={[
                { label: 'Definition', value: 'definition' },
                { label: 'Split', value: 'split' },
                { label: 'Run', value: 'run' },
              ]} />
          )}
          {view === 'cards' && draft && (
            <span className="tc-deck__actions" data-testid="deck-card-actions">
              {runActive && (
                <Button size="small" danger icon={<StopOutlined />} onClick={handleCancel}>
                  Cancel
                </Button>
              )}
              <Button size="small" onClick={handleSave}>Save</Button>
              <Space.Compact size="small">
                <Tooltip title={chatId
                  ? 'Launch and bind to the current conversation'
                  : 'No current conversation — launches in a new one'}>
                  <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                    disabled={runActive}
                    onClick={chatId ? handleLaunchCurrent : handleLaunchNew}>
                    Launch
                  </Button>
                </Tooltip>
                <Dropdown menu={launchMenu} trigger={['click']} placement="bottomRight">
                  <Button size="small" type="primary" icon={<DownOutlined />}
                    aria-label="Launch or copy to a conversation" />
                </Dropdown>
              </Space.Compact>
              <Dropdown menu={moreMenu} trigger={['click']} placement="bottomRight">
                <Button size="small" icon={<MoreOutlined />} aria-label="More card actions" />
              </Dropdown>
            </span>
          )}
        </div>
      }
      open={visible}
      style={{ top: DIALOG_TOP }}
      onCancel={onClose}
      width={dialogSize.width}
      footer={null}
      destroyOnClose
    >
      {view === 'schedules' ? (
        <div style={{ height: dialogSize.height, overflowY: 'auto', paddingRight: 4 }}>
          <SchedulesPanel projectId={projectId} active={visible}
            onOpenCard={(id: string) => { setView('cards'); void loadCard(id); }} />
        </div>
      ) : (
      <div style={{ display: 'flex', gap: 12, height: dialogSize.height }}>
        {layout.listCollapsed ? (
          <DeckPaneStrip label="CARDS" side="left"
            onOpen={() => setListCollapsed(false)}
            title="Show the card list"
            badge={attentionCards > 0 ? `⏸ ${attentionCards}` : undefined} />
        ) : (<>
        {/* Left: list */}
        <div style={{ width: effectiveSidebarWidth, flexShrink: 0, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div style={{ display: 'flex' }}>
            <DeckPaneTab label="CARDS" side="left"
              onCollapse={() => setListCollapsed(true)}
              title="Collapse the card list" />
          </div>
          {currentProject && (
            <BlockScopeButton
              scope={deckScope}
              onChange={handleDeckScopeChange}
              title={`${currentProject.name} (deck)`}
              label="Deck Permissions"
            />
          )}
          <div style={{ display: 'flex', gap: 6 }}>
            <Input
              size="small"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              prefix={<SearchOutlined />}
              placeholder="Search"
            />
            <Tooltip title="New card"><Button size="small" icon={<PlusOutlined />} onClick={handleNew} /></Tooltip>
            <Tooltip title="Refresh"><Button size="small" icon={<ReloadOutlined />} onClick={reload} loading={loading} /></Tooltip>
            <Tooltip title="Import cards from a file">
              <Button size="small" icon={<UploadOutlined />} onClick={() => importInputRef.current?.click()} />
            </Tooltip>
            <input
              ref={importInputRef}
              type="file"
              accept=".json,application/json"
              style={{ display: 'none' }}
              data-testid="task-card-import-input"
              onChange={(e) => {
                void handleImportFile(e.target.files?.[0]);
                e.target.value = '';
              }}
            />
            {pendingImport && (
              <ImportCwdMapModal
                open
                cwds={pendingImport.cwds}
                cardCount={pendingImport.count}
                projectPath={currentProject?.path ?? null}
                onCancel={() => setPendingImport(null)}
                onImport={async (cwdMap) => {
                  const { payload } = pendingImport;
                  setPendingImport(null);
                  await runImport(payload, cwdMap);
                }}
              />
            )}
            <Tooltip title="Export all cards"><Button size="small" icon={<DownloadOutlined />} onClick={() => handleExport()} disabled={cards.length === 0} /></Tooltip>
          </div>
          <div style={{ overflowY: 'auto', flex: 1, border: '1px solid rgba(128,128,128,0.2)', borderRadius: 4 }}>
            {filtered.length === 0 ? <Empty description="No cards" style={{ marginTop: 40 }} /> : (
              <>
                {grouped.pinned.length > 0 && (
                  <div>
                    <div style={{ padding: '4px 10px', fontSize: 11, opacity: 0.55, fontWeight: 600 }}>PINNED</div>
                    {grouped.pinned.map(renderCardRow)}
                  </div>
                )}
                {grouped.folders.map(([folderName, cardsInFolder]) => (
                  <div key={folderName}>
                    <div style={{ padding: '4px 10px', fontSize: 11, opacity: 0.55, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 4 }}>
                      <FolderOutlined /> {folderName.toUpperCase()}
                    </div>
                    {cardsInFolder.map(renderCardRow)}
                  </div>
                ))}
                {grouped.proposed.length > 0 && (
                  <div>
                    <div style={{ padding: '4px 10px', fontSize: 11, opacity: 0.55, fontWeight: 600 }}>
                      PROPOSED IN CHAT
                    </div>
                    {grouped.proposed.map(renderCardRow)}
                  </div>
                )}
                {grouped.unfiled.length > 0 && (
                  grouped.pinned.length > 0 || grouped.folders.length > 0 ||
                  grouped.proposed.length > 0
                ) && (
                  <div style={{ padding: '4px 10px', fontSize: 11, opacity: 0.55, fontWeight: 600 }}>OTHER</div>
                )}
                {grouped.unfiled.map(renderCardRow)}
              </>
            )}
          </div>
        </div>
        {/* Divider: drag to resize the list pane */}
        <div
          onMouseDown={handleResizeStart}
          onDoubleClick={() => setSidebarWidth(SIDEBAR_DEFAULT_WIDTH)}
          title="Drag to resize · double-click to reset"
          style={{
            flex: '0 0 6px',
            marginInline: -3,
            cursor: 'col-resize',
            borderRadius: 3,
            alignSelf: 'stretch',
            background: resizing ? 'rgba(24,144,255,0.45)' : 'rgba(128,128,128,0.18)',
            transition: resizing ? 'none' : 'background 0.15s',
          }}
        />
        </>)}
        <div ref={workRef} className="tc-deck__work">
        {/* Right: editor.  overflow auto, not hidden: the status panels
            above the editor have content-driven heights, and when they
            outgrew the pane the editor (flex: 1, min-height 0) collapsed
            to nothing with no way to scroll to it.  The editor now keeps
            a floor and the pane scrolls past what does not fit. */}
        {paneView === 'run' ? (
          <DeckPaneStrip label="DEFINITION" side="left"
            onOpen={() => setPaneView('split')}
            title="Show the card definition beside the run" />
        ) : (
        <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 8, overflow: 'auto' }}>
          {draft ? (
            <>
              {hasRunPane && (
                <div style={{ display: 'flex' }}>
                  <DeckPaneTab label="DEFINITION" side="left"
                    onCollapse={() => setPaneView('run')}
                    title="Collapse the definition — the run takes the space" />
                </div>
              )}
              {/* The card's learning history.  Above the editor because it
                  is a fact about the card's current state, not its
                  definition — the text in the editor below may exist
                  BECAUSE of a revision listed here.  onReverted reloads
                  the card so the editor
                  shows the restored text, and refreshes the ledger
                  aggregates so the badge count stays honest. */}
              <LessonsPanel
                projectId={projectId}
                cardId={selectedId}
                lessonCount={selectedId ? (lessonsMap[selectedId]?.count ?? 0) : 0}
                onReverted={() => {
                  if (selectedId) void loadCard(selectedId);
                  void reload();
                }}
              />
              <div style={{ flex: 1, minHeight: 160, overflow: 'auto', border: '1px solid rgba(128,128,128,0.2)', borderRadius: 4, padding: 8 }}>
                <TaskCardEditor
                  card={draft}
                  onChange={setDraft}
                  projectId={projectId}
                  onScopeStatusChange={handleScopeStatusChange}
                  layout="outline"
                  outlineMarkerOf={hasRunPane ? markerOf : undefined}
                  onOutlineSelect={hasRunPane ? handleOutlineSelect : undefined}
                  focusBlockRequest={editorFocus}
                />
              </div>
            </>
          ) : (
            <Empty description="Select or create a card" style={{ marginTop: 80 }} />
          )}
        </div>
        )}
        {hasRunPane && paneView === 'split' && (
          <div
            className={'tc-deck__divider' + (paneDragging ? ' tc-deck__divider--dragging' : '')}
            onMouseDown={handlePaneDragStart}
            onDoubleClick={() => setLayout(prev => (
              { ...prev, runWidth: Math.round(paneAvailable() / 2) }))}
            title="Drag to resize · drag to an edge to collapse that side · double-click for an even split"
          />
        )}
        {hasRunPane && paneView === 'definition' && (
          <DeckPaneStrip
            label={leadRunStatus ? `RUN · ${leadRunStatus.toUpperCase()}` : 'RUN'}
            side="right"
            tone={leadRunStatus === 'held' ? 'held' : 'plain'}
            onOpen={() => setPaneView('split')}
            title="Show the run beside the definition" />
        )}
        {/* Mounted while collapsed (hidden), so the outline keeps the
            run's markers and the pane keeps its selected run and section. */}
        {hasRunPane && (
          <div style={paneView === 'definition'
            ? { display: 'none' }
            : paneView === 'run'
            ? { flex: 1, minWidth: 0, display: 'flex' }
            : {
              width: dragRunWidth ?? layout.runWidth, flexShrink: 0, display: 'flex',
              // While dragging the width follows the pointer; at rest the
              // definition keeps its floor.
              maxWidth: paneDragging ? undefined : `calc(100% - ${DEF_MIN_WIDTH}px)`,
            }}>
            <DeckRunPane
              projectId={projectId}
              cardId={selectedId}
              cardRoot={draft?.root}
              entries={runEntries}
              cardNames={cardNames}
              onCollapse={() => setPaneView('definition')}
              onOpenConversation={handleOpenConversation}
              onRunsChanged={refreshRuns}
              onMarkersChange={setOutlineMarkersById}
              revealBlock={revealBlock}
              onSectionSelect={handleSectionSelect}
            />
          </div>
        )}
        </div>
      </div>
      )}
      {/* Bottom-right grip: drag to resize the dialog itself */}
      <div
        onMouseDown={handleDialogResizeStart}
        onDoubleClick={resetDialogSize}
        title="Drag to resize the dialog · double-click to reset"
        style={{
          height: 14,
          marginTop: 6,
          display: 'flex',
          justifyContent: 'flex-end',
          alignItems: 'center',
          cursor: 'nwse-resize',
        }}
      >
        <div style={{
          width: 11,
          height: 11,
          borderRight: '2px solid rgba(128,128,128,0.55)',
          borderBottom: '2px solid rgba(128,128,128,0.55)',
          borderBottomRightRadius: 3,
          opacity: dialogResizing ? 1 : 0.7,
        }} />
      </div>
      <Modal
        title="New folder"
        open={newFolderModalCardId !== null}
        onOk={handleCreateFolderAndAssign}
        onCancel={() => { setNewFolderModalCardId(null); setNewFolderName(''); }}
        okButtonProps={{ disabled: !newFolderName.trim() }}
        destroyOnClose
      >
        <Input
          placeholder="Folder name"
          value={newFolderName}
          onChange={e => setNewFolderName(e.target.value)}
          onPressEnter={handleCreateFolderAndAssign}
          autoFocus
        />
      </Modal>
    </Modal>
  );
};

export default TaskCardsLibrary;
