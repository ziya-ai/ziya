import { listenMouseDrag } from '../utils/mouseDrag';
import React, { useState, useCallback, useEffect, useLayoutEffect, memo, useRef, useMemo, useSyncExternalStore } from 'react';
import { anchoredScrollOffset, ChatListAnchor } from '../utils/chatListAnchor';
import { FixedSizeList, ListProps as ReactWindowListProps } from 'react-window';
import { message, Modal, Form, Spin, Input, Switch, Dropdown, Menu as AntMenu } from 'antd';
import { ConversationHealthDebugModal } from './ConversationHealthDebug';
import ExportConversationModal from './ExportConversationModal';
import ConversationInfoModal from './ConversationInfoModal';
import ForkGlyph from './ForkGlyph';
import SpawnGlyph from './SpawnGlyph';
import { useConversationList } from '../context/ConversationListContext';
import { useActiveChat } from '../context/ActiveChatContext';
import { useStreamingContext } from '../context/StreamingContext';
import { useTheme } from '../context/ThemeContext';
import { useProject } from '../context/ProjectContext';
import { Conversation, ConversationFolder, SearchResult } from '../utils/types';
import SwarmRecoveryPanel from './SwarmRecoveryPanel';
import { db } from '../utils/db';
import { buildSearchPattern, buildSearchSplitPattern } from '../utils/searchPattern';
import {
  titleSearchResults, mergeTitleHits, MIN_CONTENT_QUERY_LENGTH, SEARCH_RESULT_LIMIT,
} from '../utils/titleSearch';
import { useRecoveryHoldLookup } from '../utils/contextRecoveryHold';
import { useConsentWaitLookup } from '../utils/consentWaitStore';
import { useServerWaitLookup, useServerRunningIds, unionIds } from '../utils/serverWaitStore';
import { useDiffWaitLookup } from '../utils/diffWaitStore';
import { folderIsEffectivelyGlobal, conversationIsEffectivelyGlobal, globalMenuItemState } from '../utils/folderUtil';import { v4 as uuidv4 } from 'uuid';
import { dispatchHandoffOpen } from '../utils/handoffOpen';
import { handoffSegmentOrdinals, isDirectSpawn } from '../utils/lineage';
import {
  chainAnchorIndex, chainFoldLabel, chainRailStyle, familyRails, handoffChainInfo, hoistHandoffChains,
  handoffChainSegmentIds, planChainFolds, regroupHandoffChains,
} from '../utils/handoffChains';
import type { ChainFoldMarker, HandoffChainInfo } from '../utils/handoffChains';
import { sortComparator } from '../utils/chatTreeSort';
import { computeStructuralHash, fnv1a } from '../utils/chatTreeHash';
import { stableIdSet } from '../utils/chatPins';
import { folderBadge, countDirectSubfolders, isTargetFolderRow, withParentExpanded, rollUpFolderStatus, WAIT_REASONS } from '../utils/chatTreeFolderBadge';
import type { FolderStatusRollup, WaitReason } from '../utils/chatTreeFolderBadge';
import {
  effectiveChildFold, expandAllDescendants, forgetStoredChildFolds, hiddenSummaryParts, latestActivity,
  splitChildren, summarizeChildren, summarizeNodes, withChildFold,
} from '../utils/chatTreeChildren';
import { postTreeAction, stopChildrenQuestion } from '../utils/childTreeActions';
import { childrenMenuState } from '../utils/childTreeActions';
import {
  getPausedConversations, refreshPausedConversations, subscribePausedConversations,
} from '../utils/pausedConversations';
import { spawnedDescendantIds } from '../utils/spawnedDescendants';
import type { ChildFold, ChildFoldChoice, ChildFoldContext, ChildFolds, ChildSummary, LatestActivity } from '../utils/chatTreeChildren';
import {
  childActivityTime, childIsActive, conversationRollup, rollUpConversationChildren,
} from '../utils/chatTreeActivity';
import {
  CONVERSATION_STEP_EVENT, ConversationStepDetail,
  allConversationIds, listedConversationIds, stepConversationId,
} from '../utils/conversationStep';
import { formatAbsolute, formatRelativeShort } from '../utils/relativeTime';
import {
  applyRecencyFilter, loadRecencyWindow, RECENCY_STORAGE_KEY, RECENCY_WINDOWS, RECENCY_WINDOW_LABELS,
  customRecencyLabel, loadCustomRecency, saveCustomRecency, recencyPredicate,
} from '../utils/chatTreeRecency';
import type { CustomRecency, RecencyWindow } from '../utils/chatTreeRecency';
import {
  applyFlagFilter, conversationMatchesFlagFilter, countConversationRows, countFlagUsage,
  effectivelyPinnedFolderIds, EMPTY_FLAG_FILTER, flagFilterActive, flagFilterKinds,
  loadFlagFilter, saveFlagFilter, toggleId,
} from '../utils/chatTreeFlagFilter';
import type { FlagFilter } from '../utils/chatTreeFlagFilter';
import ChatFilterChip from './ChatFilterChip';
import RecencyCustomPopover from './RecencyCustomPopover';
import { useAppearancePrefs } from './AppearancePopover';
import {
  chatListItemCount,
  isChatListFooterRow,
  chatListHasMoreBelow,
  chatListFooterBox,
} from '../utils/chatListLayout';
import type { DelegateMeta, TaskPlan, DelegateStatus } from '../types/delegate';
import { CONVERSATION_FLAG_LABELS, CONVERSATION_FLAG_COLORS, getFlagColorDef } from '../utils/conversationFlags';
// MUI imports
import { styled } from '@mui/material/styles';
import Typography from '@mui/material/Typography';
import TextField from '@mui/material/TextField';
import Button from '@mui/material/Button';
import Menu from '@mui/material/Menu';
import PublicIcon from '@mui/icons-material/Public';
import ListItemIcon from '@mui/material/ListItemIcon';
import ListItemText from '@mui/material/ListItemText';
import IconButton from '@mui/material/IconButton';
import Tooltip from '@mui/material/Tooltip';
import { Divider as AntDivider } from 'antd';
// MUI icons
import CreateNewFolderIcon from '@mui/icons-material/CreateNewFolder';
import FolderIcon from '@mui/icons-material/Folder';
import FolderOpenIcon from '@mui/icons-material/FolderOpen';
import Box from '@mui/material/Box';
import MenuItem from '@mui/material/MenuItem';
import ChatIcon from '@mui/icons-material/Chat';
import AddIcon from '@mui/icons-material/Add';
import MoreVertIcon from '@mui/icons-material/MoreVert';
import PushPinIcon from '@mui/icons-material/PushPin';
import CheckCircleIcon from '@mui/icons-material/CheckCircle';
import WarningIcon from '@mui/icons-material/Warning';
import CancelIcon from '@mui/icons-material/Cancel';
import MailOutlineIcon from '@mui/icons-material/MailOutline';
import { unreadMark as conversationUnreadMark, UnreadOutcome } from '../utils/unreadOutcome';
import DownloadIcon from '@mui/icons-material/Download';
import UploadIcon from '@mui/icons-material/Upload';
import ArrowDropDownIcon from '@mui/icons-material/ArrowDropDown';
import ArrowRightIcon from '@mui/icons-material/ArrowRight';
import SyncIcon from '@mui/icons-material/Sync';
import SettingsIcon from '@mui/icons-material/Settings';
import SearchIcon from '@mui/icons-material/Search';
import FilterAltIcon from '@mui/icons-material/FilterAlt';
import FilterAltOutlinedIcon from '@mui/icons-material/FilterAltOutlined';
import HistoryIcon from '@mui/icons-material/History';
import CloseIcon from '@mui/icons-material/Close';
import AddCommentIcon from '@mui/icons-material/AddComment';
import RunStatusGears from './TaskCard/RunStatusGears';
import { gearFontSize, GEAR_SPIN_SECONDS, statusClusters, clustersFromCounts } from './TaskCard/runStatusVocabulary';
import { WaitingMark, WaitingChip, roomyWrapSx, roomyTitleSx, ASK_STATUSES } from './WaitingOnYou';
import JobStatusGlyphs from './TaskCard/JobStatusGlyphs';
import { jobsSignature } from './TaskCard/jobStatusGlyph';
import { readJobsSeen, markJobsSeen } from '../utils/jobSeen';
import type { TaskBinding } from '../types/task_binding';
import type { JobSummary } from '../services/taskRunApi';
import { useRunStatusIndex } from '../hooks/useRunStatusIndex';
import { toLayoutPx } from '../utils/uiScale';
import { classifyRowGesture, hasSelectionWithin } from '../utils/rowGesture';
// Ant Design Icons for the menu items
import {
  EditOutlined,
  DeleteOutlined,
  InfoCircleOutlined,
  CopyOutlined as AntCopyOutlined,
  CompressOutlined as AntCompressOutlined,
  SettingOutlined as AntSettingOutlined,
  ExportOutlined as AntExportOutlined,
  FolderOutlined as AntFolderOutlined,
  PushpinOutlined as AntPushpinOutlined,
  GlobalOutlined as AntGlobalOutlined,
  SwapOutlined as AntSwapOutlined,
  BranchesOutlined as AntBranchesOutlined,
  CheckSquareOutlined as AntCheckSquareOutlined,
  FlagOutlined as AntFlagOutlined,
} from '@ant-design/icons';

// Ids already reported by the current-conversation consistency check in
// treeDataRaw, so each state is logged once rather than on every render.
// Module-level because the check runs inside a useMemo body.
const reportedMissingCurrentIds = new Set<string>();
const reportedInactiveCurrentIds = new Set<string>();

// Spinning animation for the loading icon
const SpinningSync = styled(SyncIcon)(({ theme }) => ({
  animation: 'spin 2s linear infinite',
  '@keyframes spin': {
    '0%': {
      color: theme.palette.mode === 'dark' ? '#1890ff' : 'inherit',
      transform: 'rotate(0deg)',
    },
    '100%': {
      transform: 'rotate(360deg)',
    },
  },
}));

// Spinning gear for "task running" — visually distinct from the
// dots-spinner used for chat streaming so the user can tell at a
// glance which kind of work the conversation is waiting on.  Slower
// rotation than SpinningSync to read as "machinery" rather than
// "thinking".
const SpinningGear = styled(SettingsIcon)(({ theme }) => ({
  animation: `gear-spin ${GEAR_SPIN_SECONDS}s linear infinite`,
  '@keyframes gear-spin': {
    '0%': { transform: 'rotate(0deg)' },
    '100%': { transform: 'rotate(360deg)' },
  },
}));

// Custom TreeItem component for chat items
interface ChatTreeItemProps {
  nodeId: string;
  labelText: string;  // This property is used in the component
  isFolder?: boolean;
  isTaskPlanFolder?: boolean;
  taskPlanProgress?: string;   // e.g. "3/4"
  onSwarmRecovery?: (folderId: string) => void;
  delegateStatus?: DelegateStatus | 'orchestrator' | null;
  // Handoff trail (design/conversation-handoff.md).  isHandedOff: this
  // segment has been continued in another conversation — dimmed + ⇢, never
  // disabled.  isHandoffContinuation: this row IS a continuation (🧬).
  isHandedOff?: boolean;
  isHandoffContinuation?: boolean;
  // Plain fork (lineageKind='fork'): child row under its source, marked
  // with ForkGlyph the way a continuation is marked with 🧬.
  isForkChild?: boolean;
  // Directly started by chat_spawn, not inherited reporting parentage.
  // Takes the leading slot ahead of DNA and ForkGlyph: a direct spawn's
  // lineageKind describes its context transport, not its creation operation.
  isSpawnedChild?: boolean;
  // Position in a handoff chain (1-based / length).  Present on every
  // segment of a chain, including the root source.  Rows are never hidden.
  handoffOrdinal?: { index: number; total: number };
  // The row is a segment of a chain drawn at one depth with a bracket
  // (utils/handoffChains): the rail says "chain", so the badge drops ⛓ / ⇢.
  inHandoffBracket?: boolean;
  onDelegateRetry?: (nodeId: string) => void;
  onDelegateSkip?: (nodeId: string) => void;
  isPinned?: boolean;
  isCurrentItem?: boolean;
  isGlobalItem?: boolean;
  isGlobalByInheritanceOnly?: boolean;
  isEphemeralItem?: boolean;
  isStreaming?: boolean;
  // While streaming: epoch ms of the last stream activity (tool call,
  // tool result, content).  Shown in the time slot instead of lastActiveAt.
  activityAt?: number;
  // Conversation has a task card with a non-terminal run.  Renders a
  // distinct gear affordance instead of the chat-streaming spinner.
  isRunningTask?: boolean;
  /**
   * This conversation's task bindings.  Drives a gear per run status with
   * a count — see RunStatusGears.  Distinct from ``isRunningTask``, which
   * is set optimistically at launch before any run record exists and so
   * covers the window this cannot: bindings arrive from the server.
   */
  taskBindings?: ReadonlyArray<TaskBinding>;
  /**
   * Pre-counted statuses from the project-wide index, for conversations
   * that are not open.  ``taskBindings`` wins when present: the open
   * chat's bindings are fresher than a polled projection, and they are
   * what the tile itself renders from, so preferring them keeps the row
   * and the tile from disagreeing while a run is actively changing.
   */
  taskStatusCounts?: Record<string, number>;
  /**
   * Chat-started managed jobs (job_start) of this conversation, from the
   * project-wide index.  Jobs owned by a task run are already that run's
   * gear and are not in this list.
   */
  jobs?: ReadonlyArray<JobSummary>;
  /** Epoch seconds the user last opened this conversation (utils/jobSeen). */
  jobsSeenAt?: number;
  hasUnreadResponse?: boolean;
  /** How the unread turn ended: the check is drawn only for 'complete'
   *  (utils/unreadOutcome.ts). */
  unreadMark?: UnreadOutcome | null;
  /** The turn is held until its diffs are applied (design/await-diff-apply.md):
   *  it needs the user, so the row shows the check, not "Processing…". */
  awaitingApply?: boolean;
  /** The turn is held on the context recovery card
   *  (design/context-overflow-recovery.md): the row shows the
   *  "Waiting on you" chip, not "Processing…". */
  awaitingRecovery?: boolean;
  /** A tool call of the turn is waiting for approval
   *  (design/consent-runtime.md): the same chip, with a key glyph. */
  awaitingConsent?: boolean;
  conversationCount?: number;
  // Direct child folders (folder rows only) — shown in the trailing badge so
  // a folder containing only subfolders is distinguishable from an empty one.
  subfolderCount?: number;
  // Descendants' status for a COLLAPSED folder row (unread / processing /
  // run-status counts).  Null when there is nothing to show or the folder
  // is open: an expanded folder's children carry their own indicators.
  folderRollup?: FolderStatusRollup | null;
  // This folder is currentFolderId: where New chat / New folder will land.
  // Distinct from isCurrentItem (the open conversation).
  isTargetFolder?: boolean;
  // Child conversations of a conversation row (spawned, forked, branched,
  // continued) and how the user has folded them (utils/chatTreeChildren).
  childSummary?: ChildSummary | null;
  childFold?: ChildFold;
  onSetChildFold?: (id: string, fold: ChildFoldChoice | null) => void;
  onExpandDescendants?: (id: string) => void;
  // Open-work indicators (conversation rows only): parked+active beads and
  // open work items.  openWorkItemCount is a correct shell — always 0 until
  // the work-item queue is built (design/work-primitives-taxonomy.md).
  openBeadCount?: number;
  openWorkItemCount?: number;
  // Conversation flags (triage). Folders never carry flags today.
  flags?: string[];
  flagColor?: string | null;
  // Last activity (epoch ms) for the trailing relative-time label; conversation rows only.
  lastActiveAt?: number;
  onToggleFlag?: (id: string, flagId: string) => void;
  onSetFlagColor?: (id: string, colorId: string | null) => void;
  onEdit: (id: string) => void;
  onDelete: (id: string) => void;
  onAddChat: (id: string) => void;
  onPin: (id: string) => void;
  onConfigure: (id: string) => void;
  onFork: (id: string) => void;
  onCompress: (id: string) => void;
  onExport?: (id: string) => void;
  onInfo?: (id: string) => void;
  onMove: (id: string, folderId: string | null) => void;
  onHandoff?: (id: string) => void;
  onToggleGlobal?: (id: string) => void;
  onMoveToProject?: (id: string, anchorEl: HTMLElement) => void;
  onCopyToProject?: (id: string, anchorEl: HTMLElement) => void;
  onOpenMoveMenu?: (id: string, anchorEl: HTMLElement) => void;
  onPromoteEphemeral?: (id: string) => void;
  onCreateSubfolder?: (id: string) => void;
  onMoveFolder?: (id: string, parentId: string | null) => void;
  onCustomDragEnd?: (draggedId: string, targetId: string, dragType: 'folder' | 'conversation') => void;
  onMouseDown?: (event: React.MouseEvent) => void;
  isEditing?: boolean;
  editValue?: string;
  onEditChange?: (value: string) => void;
  depth?: number;
  isExpanded?: boolean;
  hasChildren?: boolean;
  children?: React.ReactNode;
  isDragOver?: boolean;
  className?: string;
  onEditSubmit: (id: string, value: string) => void;
  style?: React.CSSProperties;
  onDragOver?: (event: React.DragEvent) => void;
  onDragLeave?: () => void;
  onDrop?: (event: React.DragEvent) => void;
}

const ChatTreeItem = memo<ChatTreeItemProps>((props) => {
  const {
    nodeId,
    labelText,
    isFolder = false,
    isTaskPlanFolder = false,
    taskPlanProgress,
    delegateStatus,
    isHandedOff = false,
    isHandoffContinuation = false,
    isForkChild = false,
    isSpawnedChild = false,
    handoffOrdinal,
    inHandoffBracket = false,
    isPinned = false,
    isCurrentItem = false,
    onDelegateRetry,
    onDelegateSkip,
    isGlobalItem = false,
    isGlobalByInheritanceOnly = false,
    isEphemeralItem = false,
    isStreaming = false,
    activityAt,
    isRunningTask = false,
    taskBindings,
    taskStatusCounts,
    jobs,
    jobsSeenAt,
    hasUnreadResponse = false,
    unreadMark = null,
    awaitingApply = false,
    awaitingRecovery = false,
    awaitingConsent = false,
    conversationCount = 0,
    subfolderCount = 0,
    folderRollup = null,
    isTargetFolder = false,
    childSummary = null,
    childFold,
    onSetChildFold,
    onExpandDescendants,
    openBeadCount = 0,
    openWorkItemCount = 0,
    flags = [],
    flagColor = null,
    lastActiveAt,
    onToggleFlag,
    onSetFlagColor,
  } = props;

  // The time slot is computed at render.  A streaming row whose stream has
  // stalled gets no re-render, so its "time since last activity" would
  // freeze at "now" -- the one case the label exists to expose.  Tick while
  // streaming so it ages; idle rows keep the existing render-time label.
  const [, forceTick] = useState(0);
  useEffect(() => {
    if (!isStreaming) return;
    const t = setInterval(() => forceTick(n => n + 1), 30_000);
    return () => clearInterval(t);
  }, [isStreaming]);
  const {
    onEdit,
    onDelete,
    onAddChat,
    onExport,
    onPin,
    onConfigure,
    onToggleGlobal,
    onMoveToProject,
    onFork,
    onHandoff,
    onCompress,
    onMove,
    onOpenMoveMenu,
    onCreateSubfolder,
    isEditing = false,
    editValue = '',
    onMoveFolder,
    onCustomDragEnd,
    onMouseDown,
    onEditChange,
    onEditSubmit,
    className,
    style,
    onDragOver,
    onDragLeave,
    onDrop,
    depth,
    isExpanded,
    hasChildren,
    ...other
  } = props;

  const { isDarkMode } = useTheme();
  const rowHeight = useChatRowHeight();
  const compact = rowHeight < VIRTUAL_ROW_HEIGHT;
  // Why this row is waiting on the user, if it is (components/WaitingOnYou.tsx).
  // The left column then shows one amber mark, and no unread mark from an
  // earlier turn beside it.
  const askCount = isFolder ? 0 : ((taskBindings && taskBindings.length > 0
    ? statusClusters(taskBindings) : clustersFromCounts(taskStatusCounts))
    .find(c => c.status === 'awaiting_input')?.count ?? 0);
  const waitReason: WaitReason | null = awaitingApply ? 'apply' : awaitingRecovery ? 'context'
    : awaitingConsent ? 'consent' : askCount > 0 ? 'question' : null;
  const heldForUser = waitReason !== null;
  // A collapsed folder speaks for the conversations inside it.
  const folderWaiting = isFolder && !isExpanded && folderRollup ? folderRollup.waiting : 0;
  // The words are drawn only where the title leaves room for them.
  const chipCount = waitReason ? 1 : folderWaiting;
  const [isHovered, setIsHovered] = useState(false);
  // Tracks whether the row's "..." action menu (Dropdown) is actually open,
  // as reported by antd's onOpenChange. This is distinct from isHovered:
  // moving the pointer from the row onto the popup menu itself (or briefly
  // off the row while clicking) would otherwise flip isHovered to false and
  // unmount the Dropdown mid-interaction, closing/removing the menu before
  // a selection could be made. Keeping the row's action affordances visible
  // whenever either the row is hovered OR the menu is open, and never
  // unmounting the Dropdown itself, keeps the menu stable and clickable.
  const [isActionMenuOpen, setIsActionMenuOpen] = useState(false);
  const showRowActions = isHovered || isActionMenuOpen;
  const editInputRef = useRef<HTMLInputElement>(null);

  // Focus the edit input when it becomes visible
  useEffect(() => {
    if (!isEditing) return;
    const timer = setTimeout(() => {
      const el = editInputRef.current;
      // Skip if already focused — the TextField's own autoFocus (or a
      // prior invocation of this effect) may have already focused it,
      // and .select() the user has since performed (e.g. Cmd+A) would
      // otherwise be silently collapsed by this redundant .focus() call.
      if (el && document.activeElement !== el) {
        el.focus();
      }
    }, 50);
    return () => clearTimeout(timer);
  }, [isEditing]);

  // Handle menu interactions

  // Double-click handler for editing
  const handleLabelDoubleClick = (e) => {
    e.stopPropagation();
    onEdit(nodeId);
  };

  const handleEditKeyDown = (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      onEditSubmit(nodeId, editValue);
    } else if (e.key === 'Escape') {
      onEdit(nodeId);
    }
  };

  let itemClassName = className || '';

  return (
    <div
      className={`virtual-tree-row ${itemClassName.trim()}`}
      data-node-id={nodeId}
      style={{
        ...style,
        display: 'flex',
        alignItems: 'center',
        height: rowHeight,
        boxSizing: 'border-box',
        cursor: 'default',
        borderRadius: '0 4px 4px 0',
        padding: `0 8px 0 ${9 + (depth || 0) * 20}px`,
        transition: 'background-color 0.15s',
        // design/visual-refresh.md: the open conversation gets the same
        // teal rule the human turn uses, so "selected" means one thing.
        // The target folder (where New chat lands) shares the device but
        // dashed: solid = selection, dashed = pointer.  An inset-only fill
        // for the open chat was invisible on linen (#efeeea on #f1f0ec)
        // while the folder's teal wash read as the selection.
        borderLeft: props.isCurrentItem
          ? '3px solid var(--z-accent)'
          : isTargetFolder
            ? '3px dashed var(--z-accent)'
            : '3px solid transparent',
        backgroundColor: props.isCurrentItem
          ? 'var(--z-accent-soft)'
          : isTargetFolder
            ? 'var(--z-inset)'
            : undefined,
        color: 'var(--z-text)',
        fontWeight: props.isCurrentItem ? 600 : undefined,
      }}
      data-target-folder={isTargetFolder ? 'true' : undefined}
    >
      <div style={{ flex: 1, minWidth: 0 }}>
        <div
          style={{ width: '100%' }}
          onMouseDown={onMouseDown}
        >
          <Box // This Box is for the entire label content layout
            onMouseEnter={() => setIsHovered(true)}
            onMouseLeave={() => setIsHovered(false)}
            sx={{
              display: 'flex',
              alignItems: 'center',
              py: compact ? 0 : 0.5, px: 0.5,
              width: '100%',
            }}
          >
            {isFolder ? (
              isTaskPlanFolder ? (
                <span style={{ marginRight: 8, fontSize: 16 }}>⚡</span>
              ) : (
                (isExpanded && hasChildren
                  ? <FolderOpenIcon color="primary" sx={{ mr: 1, fontSize: 20 }} />
                  : <FolderIcon color="primary" sx={{ mr: 1, fontSize: 20 }} />)
              )
            ) : (
              delegateStatus ? (
                <span style={{
                  marginRight: 8,
                  fontSize: 14,
                  display: 'inline-flex',
                  alignItems: 'center',
                }}>
                  {delegateStatus === 'orchestrator' && '🎯'}
                  {delegateStatus === 'crystal' && '💎'}
                  {delegateStatus === 'running' && <span style={{ animation: 'pulse 2s infinite' }}>🔵</span>}
                  {delegateStatus === 'compacting' && <span style={{ animation: 'pulse 1.5s infinite' }}>🟢</span>}
                  {delegateStatus === 'proposed' && '⏳'}
                  {delegateStatus === 'ready' && '⏳'}
                  {delegateStatus === 'failed' && '❌'}
                </span>
              ) : isSpawnedChild ? (
                <SpawnGlyph style={{ marginRight: 8, width: compact ? 16 : 20, fontSize: compact ? 16 : 20,
                  justifyContent: 'center', flexShrink: 0 }} />
              ) : isHandoffContinuation ? (
                /* Lineage glyph REPLACES the chat bubble in the leading slot
                   rather than sitting beside it inside the label, where a
                   long title's ellipsis clipped it and a bubble-then-glyph
                   pair read as two icons.  Same box as ChatIcon so the title
                   x is unchanged. */
                <span data-testid="handoff-glyph" title="Continuation of an earlier segment"
                  style={{ marginRight: 8, width: compact ? 16 : 20, fontSize: compact ? 13 : 16,
                    display: 'inline-flex', justifyContent: 'center', opacity: 0.85, flexShrink: 0 }}>🧬</span>
              ) : isForkChild ? (
                <ForkGlyph style={{ marginRight: 8, width: compact ? 16 : 20, fontSize: compact ? 16 : 20,
                  justifyContent: 'center', flexShrink: 0 }} />
              ) : (
                /* Chat glyph before the title, same x as a folder icon at the
                   same depth.  A reserved leading gutter was tried and
                   rejected (design/visual-refresh.md): it pushed root chat
                   titles onto the folder NAME's x, so they read as children. */
                <ChatIcon sx={{ mr: 1, fontSize: compact ? 16 : 20 }} />
              )
            )}

            {isEditing ? (
              <TextField
                inputRef={editInputRef}
                value={editValue}
                onChange={(e) => onEditChange && onEditChange(e.target.value)}
                onKeyDown={handleEditKeyDown}
                onBlur={() => onEditSubmit(nodeId, editValue)}
                variant="standard"
                size="small"
                fullWidth
                autoFocus
                onClick={(e) => e.stopPropagation()}
              />
            ) : (
              <Box sx={{ display: 'flex', alignItems: 'center', flex: 1, minWidth: 0, overflow: 'hidden' }}>
                {/* Waiting on you: one amber mark where the checks are; its
                    glyph says why. */}
                {waitReason && (
                  <WaitingMark reason={waitReason} compact={compact}
                    testId="chat-row-waiting-on-you" sx={{ ml: '1px', mr: '5px' }} />
                )}
                {/* A collapsed folder: the same marks for the conversations
                    inside it, between the folder icon and its name, one per
                    reason with a count.  Never in the trailing slot. */}
                {isFolder && !isExpanded && folderRollup && WAIT_REASONS.map(r => folderRollup.waitingBy[r] > 0 && (
                  <WaitingMark key={r} reason={r} count={folderRollup.waitingBy[r]} compact={compact}
                    testId="folder-rollup-waiting" sx={{ mr: '5px' }} />
                ))}
                {unreadMark === 'complete' && hasUnreadResponse && !isCurrentItem && !heldForUser && (
                  <Tooltip title="Finished while you were away">
                    <CheckCircleIcon data-testid="chat-row-unread" fontSize="small" color="success"
                      sx={{ mr: 0.5, fontSize: compact ? 14 : 16, flexShrink: 0 }} />
                  </Tooltip>
                )}
                {unreadMark === 'interrupted' && hasUnreadResponse && !isCurrentItem && !heldForUser && (
                  <Tooltip title="Stopped or interrupted before it finished">
                    <WarningIcon data-testid="chat-row-unread-warning" fontSize="small" color="warning"
                      sx={{ mr: 0.5, fontSize: compact ? 14 : 16, flexShrink: 0 }} />
                  </Tooltip>
                )}
                {unreadMark === 'error' && hasUnreadResponse && !isCurrentItem && !heldForUser && (
                  <Tooltip title="Ended with an error">
                    <CancelIcon data-testid="chat-row-unread-error" fontSize="small" color="error"
                      sx={{ mr: 0.5, fontSize: compact ? 14 : 16, flexShrink: 0 }} />
                  </Tooltip>
                )}
                {unreadMark === 'posted' && hasUnreadResponse && !isCurrentItem && !heldForUser && (
                  <Tooltip title="Another conversation posted a message here">
                    <MailOutlineIcon data-testid="chat-row-unread-posted" fontSize="small" color="info"
                      sx={{ mr: 0.5, fontSize: compact ? 14 : 16, flexShrink: 0 }} />
                  </Tooltip>
                )}
                <Box sx={roomyWrapSx(chipCount > 0)}>
                <Typography
                  variant="body2"
                  sx={{
                    ...roomyTitleSx(chipCount > 0), minWidth: 0,
                    fontWeight: isFolder ? 'bold' : 'normal',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                    ...(isEphemeralItem ? { opacity: 0.55, fontStyle: 'italic' } : {}),
                    ...(isHandedOff && !isCurrentItem ? { opacity: 0.6 } : {}),
                  }}
                  onDoubleClick={handleLabelDoubleClick}
                >
                  {/* Before the title: the title is ellipsis-clipped, and a badge
                      after it vanished on a long title, a deep row or a narrow panel. */}
                  {handoffOrdinal && (
                    <Typography component="span" variant="caption"
                      title={`Segment ${handoffOrdinal.index} of ${handoffOrdinal.total} in this handoff chain`}
                      sx={{ mr: 0.6, opacity: 0.75, fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap' }}>
                      {handoffOrdinal.index}/{handoffOrdinal.total}
                      {!inHandoffBracket && handoffOrdinal.index < handoffOrdinal.total ? ' ⇢' : ''}
                    </Typography>
                  )}
                  {labelText}
                  {isHandedOff && !handoffOrdinal && (
                    <Typography component="span" variant="caption" sx={{ ml: 0.5, opacity: 0.7 }} title="Continued in a later segment">⇢</Typography>
                  )}
                  {isEphemeralItem && (
                    <Typography component="span" variant="caption" sx={{ ml: 0.5, opacity: 0.7, fontStyle: 'italic' }}>· ephemeral</Typography>
                  )}
                </Typography>
                {/* The words, when the whole title and the chip fit together. */}
                {chipCount > 0 && (
                  <WaitingChip compact={compact} count={chipCount} />
                )}
                </Box>
                {/* Delegate status badge (after label text) */}
                {delegateStatus === 'crystal' && (
                  <Typography variant="caption" sx={{ ml: 0.5, color: '#52c41a', fontWeight: 500 }}>✓</Typography>
                )}
                {(delegateStatus === 'running' || delegateStatus === 'compacting') && (
                  <Typography variant="caption" sx={{ ml: 0.5, color: '#1890ff', fontSize: 10 }}>⟳</Typography>
                )}
                {delegateStatus === 'failed' && (
                  <Typography variant="caption" sx={{ ml: 0.5, color: '#ff4d4f', fontWeight: 500 }}>✗</Typography>
                )}
                {isPinned && (
                  <PushPinIcon fontSize="small" color="primary" sx={{ ml: 0.5, fontSize: 14 }} />
                )}
                {isGlobalItem && (
                  <Tooltip title={isGlobalByInheritanceOnly ? "Shared across projects via parent folder" : "Shared across all projects"}>
                    <PublicIcon fontSize="small" color="info" sx={{ ml: 0.5, fontSize: 14 }} />
                  </Tooltip>
                )}
                {!isFolder && flagColor && (
                  <Tooltip title={getFlagColorDef(flagColor)?.label || 'Flagged'}>
                    <span data-testid="chat-row-flag" style={{
                      display: 'inline-block', width: 7, height: 7, borderRadius: '50%',
                      backgroundColor: getFlagColorDef(flagColor)?.hex || '#999',
                      marginLeft: 6, flexShrink: 0,
                    }} />
                  </Tooltip>
                )}
                {!isFolder && flags.length > 0 && (
                  <Tooltip title={flags.map(fid => CONVERSATION_FLAG_LABELS.find(f => f.id === fid)?.label || fid).join(', ')}>
                    <span style={{ marginLeft: 4, fontSize: 12, whiteSpace: 'nowrap' }}>
                      {flags.map(fid => CONVERSATION_FLAG_LABELS.find(f => f.id === fid)?.emoji || '🏳️').join('')}
                    </span>
                  </Tooltip>
                )}
                {/* Trailing slot, fixed order: state · beads · work · time.
                    State first because it is the thing that changes.  Moved
                    here from after the label box so it precedes the bead
                    count instead of trailing the hover actions. */}
                {taskBindings && taskBindings.length > 0 ? (
                  <RunStatusGears bindings={taskBindings} compact={compact} omit={ASK_STATUSES} />
                ) : taskStatusCounts && Object.keys(taskStatusCounts).length > 0 ? (
                  <RunStatusGears counts={taskStatusCounts} compact={compact} omit={ASK_STATUSES} />
                ) : isRunningTask ? (
                  <Tooltip title="Task starting…">
                    <Box sx={{ display: 'flex', alignItems: 'center', ml: 0.75, color: isDarkMode ? '#a78bfa' : '#7c3aed' }}>
                      <SpinningGear sx={{ fontSize: gearFontSize(true) }} />
                      {!compact && <Typography variant="caption" sx={{ fontSize: '11px', ml: 0.25 }}>Task starting…</Typography>}
                    </Box>
                  </Tooltip>
                ) : null}
                {/* Managed jobs started from this chat.  Finished ones clear
                    on visit; the open conversation shows only running ones,
                    its rail and exit card cover the rest. */}
                {!isFolder && jobs && jobs.length > 0 && (
                  <JobStatusGlyphs jobs={jobs} seenAt={jobsSeenAt} hideFinished={isCurrentItem} compact={compact} />
                )}
                {isStreaming && (
                  <Tooltip title="Processing…">
                    <Box sx={{ display: 'flex', alignItems: 'center', ml: 0.75, color: isDarkMode ? '#4cc9f0' : '#1d6fb8' }}>
                      <SpinningSync sx={{ fontSize: '12px' }} />
                      <Typography variant="caption" sx={{ fontSize: '11px', ml: 0.25, whiteSpace: 'nowrap' }}>Processing…</Typography>
                    </Box>
                  </Tooltip>
                )}
                {/* Open-work indicators (conversation rows only).  Beads use
                    the branch glyph + amber, matching the BeadTree chip; work
                    items use a check-square.  The work-item count is a shell —
                    always 0 today, so its icon never renders until the queue
                    lands (design/work-primitives-taxonomy.md). */}
                {!isFolder && openBeadCount > 0 && (
                  <Tooltip title={`${openBeadCount} parked task thread${openBeadCount !== 1 ? 's' : ''} (beads)`}>
                    <span style={{ display: 'inline-flex', alignItems: 'center', marginLeft: 4, color: '#f59e0b', fontSize: 11, gap: 1 }}>
                      <AntBranchesOutlined style={{ fontSize: 12 }} />
                      {openBeadCount}
                    </span>
                  </Tooltip>
                )}
                {!isFolder && openWorkItemCount > 0 && (
                  <Tooltip title={`${openWorkItemCount} open work item${openWorkItemCount !== 1 ? 's' : ''}`}>
                    <span style={{ display: 'inline-flex', alignItems: 'center', marginLeft: 4, color: '#3b82f6', fontSize: 11, gap: 1 }}>
                      <AntCheckSquareOutlined style={{ fontSize: 12 }} />
                      {openWorkItemCount}
                    </span>
                  </Tooltip>
                )}
                {/* Child conversations: count and fold toggle.  A real
                    button, so the row's click handler does not also open
                    the conversation. */}
                {!isFolder && childSummary && (
                  <Tooltip title={childFold
                    ? 'Show child conversations'
                    : `Hide ${childSummary.direct} child conversation${childSummary.direct === 1 ? '' : 's'}`
                      + (childSummary.total > childSummary.direct ? ` (${childSummary.total} with nested)` : '')}>
                    <button
                      type="button" data-testid="child-fold-toggle" aria-expanded={!childFold}
                      onClick={(e) => { e.stopPropagation(); onSetChildFold?.(nodeId, childFold ? 'open' : 'collapsed'); }}
                      onDoubleClick={(e) => e.stopPropagation()}
                      onMouseDown={(e) => e.stopPropagation()}
                      style={{
                        marginLeft: 4, padding: '0 6px', flexShrink: 0, cursor: 'pointer',
                        display: 'inline-flex', alignItems: 'center', gap: 3,
                        font: 'inherit', fontSize: 11, lineHeight: '16px', borderRadius: 9,
                        border: 'none', color: 'inherit',
                        background: isDarkMode ? 'rgba(255,255,255,0.10)' : 'rgba(0,0,0,0.07)',
                      }}
                    >
                      <span style={{ fontSize: 9 }}>{childFold ? '▸' : '▾'}</span>
                      {childSummary.direct}
                    </button>
                  </Tooltip>
                )}
                {/* Children held by Pause children / Pause all. */}
                {!isFolder && childSummary && (childSummary.paused ?? 0) > 0 && (
                  <Tooltip title="Child conversations under this one are paused. Resume children in the row menu carries them on.">
                    <span data-testid="child-paused-chip" style={{
                      marginLeft: 4, padding: '0 6px', flexShrink: 0, whiteSpace: 'nowrap',
                      fontSize: 11, lineHeight: '16px', borderRadius: 9,
                      background: isDarkMode ? '#3d3200' : '#fff8c5',
                      color: isDarkMode ? '#e3b341' : '#9a6700',
                    }}>
                      ⏸ {childSummary.paused} paused
                    </span>
                  </Tooltip>
                )}
                {/* Collapsed folder: the descendants' status, so a chat that
                    finished, is processing, or has a run in flight is visible
                    without opening the folder.  Same vocabulary as the chat
                    rows; an expanded folder shows it on the children instead
                    (design/visual-refresh.md). */}
                {isFolder && !isExpanded && folderRollup && (
                  <Box data-testid="folder-rollup" sx={{ display: 'inline-flex', alignItems: 'center', gap: 0.5, ml: 0.5, flexShrink: 0 }}>
                    {folderRollup.processing > 0 && (
                      <Tooltip title={`${folderRollup.processing} processing`}>
                        <SpinningSync sx={{ fontSize: '12px', color: isDarkMode ? '#4cc9f0' : '#1d6fb8' }} />
                      </Tooltip>
                    )}
                    {folderRollup.unread > 0 && (
                      <Tooltip title={`${folderRollup.unread} finished while you were away`}>
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>
                          <CheckCircleIcon color="success" sx={{ fontSize: compact ? 14 : 16 }} />
                          {folderRollup.unread > 1 && (
                            <span style={{ fontSize: 10, fontWeight: 600, color: isDarkMode ? '#3fb950' : '#116329' }}>{folderRollup.unread}</span>
                          )}
                        </span>
                      </Tooltip>
                    )}
                    {folderRollup.interrupted > 0 && (
                      <Tooltip title={`${folderRollup.interrupted} stopped or interrupted before finishing`}>
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>
                          <WarningIcon color="warning" sx={{ fontSize: compact ? 14 : 16 }} />
                          {folderRollup.interrupted > 1 && (
                            <span style={{ fontSize: 10, fontWeight: 600 }}>{folderRollup.interrupted}</span>
                          )}
                        </span>
                      </Tooltip>
                    )}
                    {folderRollup.failed > 0 && (
                      <Tooltip title={`${folderRollup.failed} ended with an error`}>
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>
                          <CancelIcon color="error" sx={{ fontSize: compact ? 14 : 16 }} />
                          {folderRollup.failed > 1 && (
                            <span style={{ fontSize: 10, fontWeight: 600 }}>{folderRollup.failed}</span>
                          )}
                        </span>
                      </Tooltip>
                    )}
                    {folderRollup.posted > 0 && (
                      <Tooltip title={`${folderRollup.posted} with a post from another conversation`}>
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 1 }}>
                          <MailOutlineIcon color="info" sx={{ fontSize: compact ? 14 : 16 }} />
                          {folderRollup.posted > 1 && (
                            <span style={{ fontSize: 10, fontWeight: 600 }}>{folderRollup.posted}</span>
                          )}
                        </span>
                      </Tooltip>
                    )}
                    {Object.keys(folderRollup.counts).length > 0 && (
                      <RunStatusGears counts={folderRollup.counts} compact omit={ASK_STATUSES} />
                    )}
                  </Box>
                )}
                {isFolder && (() => {
                  const badge = folderBadge({ conversationCount, subfolderCount, hasChildren: !!hasChildren, isTaskPlanFolder });
                  if (!badge) return null;
                  return badge.kind === 'count' ? (
                    <Typography variant="caption" sx={{ ml: 0.5, color: 'text.secondary' }}>{badge.text}</Typography>
                  ) : (
                    <Typography variant="caption" sx={{ ml: 0.5, color: 'text.secondary', fontStyle: 'italic', opacity: 0.7 }}>{badge.text}</Typography>
                  );
                })()}
                {isTaskPlanFolder && taskPlanProgress && (
                  <Typography variant="caption" sx={{ ml: 0.5, px: 0.5, borderRadius: '8px', backgroundColor: '#52c41a', color: '#fff', fontWeight: 600, fontSize: 10 }}>{taskPlanProgress}</Typography>
                )}
                {/* lastActiveAt is stamped when a message is appended, so for
                    the whole of a long tool-heavy turn it points at the
                    previous turn's end.  While streaming, show time since the
                    last stream activity instead: "now" while tool calls are
                    flowing, and visibly ageing when the turn has stalled. */}
                {!isFolder && (isStreaming ? (activityAt || lastActiveAt) : lastActiveAt) ? (
                  <Typography variant="caption"
                    title={isStreaming
                      ? `Last activity ${formatAbsolute(activityAt || lastActiveAt)}`
                      : formatAbsolute(lastActiveAt)}
                    data-testid="chat-row-time"
                    sx={{ ml: 0.75, fontSize: '10.5px', color: 'var(--z-text-faint)', whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>
                    {formatRelativeShort(isStreaming ? (activityAt || lastActiveAt) : lastActiveAt)}
                  </Typography>
                ) : null}

                <Box sx={{
                  ml: 0.5,
                  flexShrink: 0,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'flex-end',
                  opacity: showRowActions ? 1 : 0,
                  pointerEvents: showRowActions ? 'auto' : 'none',
                  transition: 'opacity 0.2s ease-in-out'
                }}>
                  {isFolder && !isTaskPlanFolder && (
                    <Tooltip title="New chat in this folder">
                      <IconButton
                        size="small"
                        onClick={(e) => { e.stopPropagation(); onAddChat(nodeId); }}
                        sx={{ p: 0.5, mr: 0.5 }}
                      >
                        <AddIcon fontSize="small" sx={{ fontSize: '16px' }} />
                      </IconButton>
                    </Tooltip>
                  )}
                  {/*
                    Always mount the Dropdown (never conditionally render it on
                    isHovered). Previously this whole block was swapped for a
                    disabled placeholder icon the instant isHovered went false,
                    which unmounted an already-open menu (e.g. while moving the
                    pointer from the row toward the popup, or during the click
                    itself) before a selection could register. onOpenChange now
                    drives isActionMenuOpen so showRowActions keeps the row's
                    actions visible for as long as the menu is open, regardless
                    of hover state.
                  */}
                  <Dropdown
                    dropdownRender={() => <AntActionMenu
                      isFolder={isFolder}
                      nodeId={nodeId} isTaskPlanFolder={isTaskPlanFolder} onCopyToProject={props.onCopyToProject}
                      delegateStatus={delegateStatus} onDelegateRetry={props.onDelegateRetry} onDelegateSkip={props.onDelegateSkip}
                      onSwarmRecovery={props.onSwarmRecovery}
                      onEdit={onEdit} onDelete={onDelete} onFork={onFork} onHandoff={onHandoff} onCompress={onCompress} onExport={onExport} onInfo={props.onInfo}
                      onOpenMoveMenu={onOpenMoveMenu}
                      onToggleGlobal={onToggleGlobal} onMoveToProject={onMoveToProject} isGlobalItem={isGlobalItem}
                      isEphemeralItem={isEphemeralItem}
                      isGlobalByInheritanceOnly={isGlobalByInheritanceOnly}
                      onPromoteEphemeral={(props as any).onPromoteEphemeral}
                      onConfigure={onConfigure} onPin={onPin} isPinned={isPinned} onCreateSubfolder={onCreateSubfolder}
                      flags={flags} flagColor={flagColor}
                      onToggleFlag={onToggleFlag} onSetFlagColor={onSetFlagColor}
                      childSummary={childSummary} childFold={childFold}
                      onSetChildFold={onSetChildFold} onExpandDescendants={onExpandDescendants}
                    />}
                    trigger={['click']}
                    placement="bottomRight"
                    // antd's corner placements only flip (adjustY); with no
                    // shiftY a menu taller than the space both above and below
                    // the row (e.g. with the child-fold items) stays below and
                    // runs off the screen.  shiftY slides it back into view.
                    // antd's AdjustOverflow type only declares adjustX/adjustY
                    // as 0 | 1, but getOverflowOptions merges the whole object
                    // into the trigger's overflow config, so shiftY is honoured.
                    autoAdjustOverflow={{ adjustY: 1, shiftY: true } as { adjustY: 1 }}
                    open={isActionMenuOpen}
                    onOpenChange={setIsActionMenuOpen}
                  >
                    <IconButton size="small" sx={{ p: 0.5 }} onClick={e => e.stopPropagation()} >
                      <MoreVertIcon fontSize="small" sx={{ fontSize: '16px' }} />
                    </IconButton>
                  </Dropdown>
                </Box>
              </Box>
            )}
          </Box>
        </div>
      </div>
    </div>
  );
});

// Globe with a diagonal slash — the "Stop sharing across projects" (un-share)
// action.  Visually distinct from the plain globe (share) and from the
// pushpin the real "Pin to Top" action uses, so the sharing control never
// reads as a pin.
const GlobalUnshareIcon = () => (
  <span style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
    <AntGlobalOutlined />
    <span style={{
      position: 'absolute',
      left: '50%',
      top: '50%',
      width: '140%',
      height: 0,
      borderTop: '1.5px solid currentColor',
      transform: 'translate(-50%, -50%) rotate(-45deg)',
      pointerEvents: 'none',
    }} />
  </span>
);
const AntActionMenu = ({ isFolder, nodeId, onEdit, onDelete, onFork, onHandoff, onCompress, onExport, onOpenMoveMenu, onToggleGlobal, onMoveToProject, onCopyToProject, isGlobalItem, isGlobalByInheritanceOnly, isEphemeralItem, onPromoteEphemeral, onConfigure, onPin, isPinned, onCreateSubfolder, isTaskPlanFolder, onSwarmRecovery, delegateStatus, onDelegateRetry, onDelegateSkip, flags, flagColor, onToggleFlag, onSetFlagColor, onInfo, childSummary, childFold, onSetChildFold, onExpandDescendants }: any) => {
  const handleAntAction = (actionCallback: (id: string) => void, originalEvent?: React.MouseEvent | Event) => {
    originalEvent?.stopPropagation();
    actionCallback(nodeId);
  };

  const items: any[] = [];

  if (!isFolder) {
    // Delegate recovery actions for failed/interrupted delegates
    const isFailedDelegate = delegateStatus === 'failed' || delegateStatus === 'interrupted';
    if (isFailedDelegate && onDelegateRetry) {
      items.push(
        { key: 'delegate-retry', label: '🔄 Retry delegate', onClick: (e) => { e.domEvent.stopPropagation(); onDelegateRetry(nodeId); } },
        { key: 'delegate-skip', label: '⏭️ Skip & unblock downstream', onClick: (e) => { e.domEvent.stopPropagation(); onDelegateSkip?.(nodeId); } },
        { type: 'divider' as const },
      );
    }

    if (isEphemeralItem && onPromoteEphemeral) {
      items.push(
        {
          key: 'promote-ephemeral',
          label: '💾 Promote to retained',
          onClick: (e) => { e.domEvent.stopPropagation(); onPromoteEphemeral(nodeId); },
        },
        { type: 'divider' as const },
      );
    }

    // Child conversations: fold and unfold (utils/chatTreeChildren).
    if (childSummary && onSetChildFold) {
      const setFold = (e: any, value: ChildFoldChoice) => { e.domEvent.stopPropagation(); onSetChildFold(nodeId, value); };
      if (childFold) items.push({ key: 'children-expand', label: 'Expand children', onClick: (e: any) => setFold(e, 'open') });
      if (childFold !== 'collapsed') items.push({ key: 'children-collapse', label: 'Collapse children', onClick: (e: any) => setFold(e, 'collapsed') });
      if (childFold !== 'finished') items.push({ key: 'children-finished', label: 'Collapse finished only', onClick: (e: any) => setFold(e, 'finished') });
      if (onExpandDescendants && childSummary.total > childSummary.direct) {
        items.push({ key: 'children-expand-all', label: 'Expand all descendants',
          onClick: (e: any) => { e.domEvent.stopPropagation(); onExpandDescendants(nodeId); } });
      }
      // Hold, release or stop every conversation under this one, as the
      // composer's wait line does (app/utils/spawn_supervisor.py).  The
      // server says so when there is nothing running under it.
      const treeAction = (e: any, action: 'pause' | 'resume' | 'stop') => {
        e.domEvent.stopPropagation();
        if (action === 'stop' && !window.confirm(stopChildrenQuestion(childSummary.total))) return;
        void postTreeAction(nodeId, 'children', action)
          .then(r => {
            void refreshPausedConversations();
            return r.ok ? message.success(r.message) : message.info(r.message);
          });
      };
      // What applies now: Resume only with something paused, Pause not when
      // everything known is already paused (utils/childTreeActions).
      const menuState = childrenMenuState(childSummary);
      items.push(
        { type: 'divider' as const },
        ...(menuState.status ? [{
          key: 'children-status', disabled: true,
          label: <span data-testid="children-status" style={{
            fontSize: 11, cursor: 'default', color: menuState.held ? '#9a6700' : undefined,
          }}>{menuState.status}</span>,
        }] : []),
        { key: 'children-pause', label: menuState.pauseLabel, disabled: menuState.pauseDisabled, onClick: (e: any) => treeAction(e, 'pause') },
        { key: 'children-resume', label: menuState.resumeLabel, disabled: menuState.resumeDisabled, onClick: (e: any) => treeAction(e, 'resume') },
        { key: 'children-stop', label: 'Stop children', danger: true, onClick: (e: any) => treeAction(e, 'stop') },
      );
      items.push({ type: 'divider' as const });
    }

    items.push(
      { key: 'edit', label: 'Rename', icon: <EditOutlined />, onClick: (e) => handleAntAction(onEdit, e.domEvent) },
      { key: 'pin', label: isPinned ? 'Unpin' : 'Pin to Top', icon: <AntPushpinOutlined />, onClick: (e) => handleAntAction(onPin, e.domEvent) },
      { key: 'fork', label: 'Fork', icon: <AntCopyOutlined />, onClick: (e) => handleAntAction(onFork, e.domEvent) },
      ...(onHandoff ? [
        { key: 'handoff', label: 'Hand off…', icon: <span style={{ display: 'inline-block', width: 14 }}>⇢</span>, onClick: (e) => handleAntAction(onHandoff, e.domEvent) },
      ] : []),
      { key: 'compress', label: 'Compress', icon: <AntCompressOutlined />, onClick: (e) => handleAntAction(onCompress, e.domEvent) },
      {
        key: 'flags',
        label: 'Flags',
        icon: <AntFlagOutlined />,
        children: [
          // Selected flags are HIGHLIGHTED (accent background + bold label)
          // rather than prefixed with ✅ — the old prefix was identical to
          // the 'complete' flag's own ✅ emoji, so selection state and the
          // flag glyph were indistinguishable.
          ...CONVERSATION_FLAG_LABELS.map(f => {
            const selected = (flags || []).includes(f.id);
            return {
              key: `flag-label-${f.id}`,
              style: selected ? { backgroundColor: 'rgba(82, 196, 26, 0.15)' } : undefined,
              label: (
                <span style={{ fontWeight: selected ? 600 : 400, color: selected ? '#52c41a' : undefined }}>
                  {f.emoji} {f.label}
                </span>
              ),
              onClick: (e) => { e.domEvent.stopPropagation(); onToggleFlag && onToggleFlag(nodeId, f.id); },
            };
          }),
          { type: 'divider' as const },
          ...CONVERSATION_FLAG_COLORS.map(c => {
            const selected = flagColor === c.id;
            return {
              key: `flag-color-${c.id}`,
              style: selected ? { backgroundColor: 'rgba(82, 196, 26, 0.15)' } : undefined,
              label: <span style={{ fontWeight: selected ? 600 : 400 }}>{c.label}</span>,
              icon: <span style={{
                display: 'inline-block', width: 10, height: 10, borderRadius: '50%', backgroundColor: c.hex,
              }} />,
              onClick: (e) => { e.domEvent.stopPropagation(); onSetFlagColor && onSetFlagColor(nodeId, selected ? null : c.id); },
            };
          }),
          { type: 'divider' as const },
          {
            key: 'flag-color-clear', label: 'Clear color',
            onClick: (e) => { e.domEvent.stopPropagation(); onSetFlagColor && onSetFlagColor(nodeId, null); },
          },
        ],
      },
      {
        key: 'move', label: 'Move to folder', icon: <AntFolderOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onOpenMoveMenu && onOpenMoveMenu(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      {
        key: 'global-toggle',
        ...(({ label, disabled, tooltip }) => ({ label, disabled, title: tooltip }))(globalMenuItemState(isGlobalItem, !isGlobalByInheritanceOnly && isGlobalItem)),
        icon: (isGlobalItem && !isGlobalByInheritanceOnly) ? <GlobalUnshareIcon /> : <AntGlobalOutlined />,
        onClick: (e) => {
          e.domEvent.stopPropagation();
          if (isGlobalByInheritanceOnly) return;
          onToggleGlobal && onToggleGlobal(nodeId);
        }
      },
      {
        key: 'move-project', label: 'Move to project', icon: <AntSwapOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onMoveToProject && onMoveToProject(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      {
        key: 'copy-project', label: 'Copy to project', icon: <AntCopyOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onCopyToProject && onCopyToProject(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      { key: 'export', label: 'Export', icon: <AntExportOutlined />, onClick: (e) => handleAntAction(onExport, e.domEvent) },
      { type: 'divider' as const },
      { key: 'info', label: 'Info', icon: <InfoCircleOutlined />, onClick: (e) => { e.domEvent.stopPropagation(); onInfo && onInfo(nodeId); } },
      { key: 'delete', label: 'Delete', icon: <DeleteOutlined />, onClick: (e) => handleAntAction(onDelete, e.domEvent), danger: true }
    );
  } else { // isFolder
    items.push(
      { key: 'edit', label: 'Rename', icon: <EditOutlined />, onClick: (e) => handleAntAction(onEdit, e.domEvent) },
    );
    if (isTaskPlanFolder && onSwarmRecovery) {
      items.push({ key: 'swarm-recovery', label: '🔧 Swarm Recovery', onClick: (e) => { e.domEvent.stopPropagation(); onSwarmRecovery(nodeId); } });
    }
    if (!isTaskPlanFolder) {
      items.push(
        { key: 'new-subfolder', label: 'New Subfolder', icon: <CreateNewFolderIcon />, onClick: (e) => handleAntAction(onCreateSubfolder, e.domEvent) },
      );
    }
    items.push(
      { key: 'configure', label: 'Configuration', icon: <AntSettingOutlined />, onClick: (e) => handleAntAction(onConfigure, e.domEvent) },
      { key: 'pin', label: isPinned ? 'Unpin' : 'Pin to Top', icon: <AntPushpinOutlined />, onClick: (e) => handleAntAction(onPin, e.domEvent) },
      {
        key: 'move', label: 'Move to folder', icon: <AntFolderOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onOpenMoveMenu && onOpenMoveMenu(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      {
        key: 'global-toggle',
        label: isGlobalByInheritanceOnly ? 'Shared via parent folder' : (isGlobalItem ? 'Stop sharing across projects' : 'Share across projects'),
        icon: (isGlobalItem && !isGlobalByInheritanceOnly) ? <GlobalUnshareIcon /> : <AntGlobalOutlined />,
        disabled: isGlobalByInheritanceOnly,
        title: isGlobalByInheritanceOnly ? 'Shared via a parent folder — unshare the parent to change this' : undefined,
        onClick: (e) => {
          e.domEvent.stopPropagation();
          if (isGlobalByInheritanceOnly) return;
          onToggleGlobal && onToggleGlobal(nodeId);
        }
      },
      {
        key: 'move-project', label: 'Move to project', icon: <AntSwapOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onMoveToProject && onMoveToProject(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      {
        key: 'copy-project', label: 'Copy to project', icon: <AntCopyOutlined />, onClick: (e) => {
          e.domEvent.stopPropagation();
          onCopyToProject && onCopyToProject(nodeId, e.domEvent.currentTarget as HTMLElement);
        }
      },
      { type: 'divider' as const },
      { key: 'delete', label: 'Delete', icon: <DeleteOutlined />, onClick: (e) => handleAntAction(onDelete, e.domEvent), danger: true }
    );
  }

  // Cap at the viewport so a window shorter than the menu scrolls it instead
  // of clipping; submenus (Flags) render in their own portal, so they are not
  // clipped by this scroll container.
  return <AntMenu items={items} style={{ maxHeight: 'calc(100vh - 16px)', overflowY: 'auto' }} />;
};

// Re-anchor TaskPlan folders immediately after their source conversation.
// Sorting may separate them; this restores adjacency.
function reanchorTaskPlanFolders(
  items: any[],
  anchoredIds: Set<string>,
  folderMap: Map<string, any>,
  _depth = 0,
): void {
  if (_depth > 20 || anchoredIds.size === 0) return;
  for (const fid of anchoredIds) {
    const fn = folderMap.get(fid);
    const srcId = fn?.taskPlan?.source_conversation_id;
    if (!srcId) continue;
    // After the source's whole handoff chain, so a swarm folder never
    // sits between two segments.
    const srcIdx = chainAnchorIndex(items, `conv-${srcId}`);
    const curIdx = items.findIndex(n => n.id === fid);
    if (srcIdx !== -1 && curIdx !== -1 && curIdx !== srcIdx + 1) {
      items.splice(curIdx, 1);
      const ns = chainAnchorIndex(items, `conv-${srcId}`);
      items.splice(ns + 1, 0, fn);
    }
  }
  for (const item of items) {
    if (item.children?.length) reanchorTaskPlanFolders(item.children, anchoredIds, folderMap, _depth + 1);
  }
}

// Virtualization: flattened node for react-window rendering
interface FlatNode {
  id: string;
  name: string;
  depth: number;
  isFolder: boolean;
  isExpanded: boolean;
  hasChildren: boolean;
  node: any; // original tree node
  // Synthetic "N unfiled" divider between the root folders and the root
  // chats (design/visual-refresh.md).  Not a tree node: no conversation,
  // no folder, never selectable or draggable.
  isDivider?: boolean;
  dividerCount?: number;
  // Child conversations of a conversation row, and the user's fold of them.
  childSummary?: ChildSummary | null;
  childFold?: ChildFold;
  // Synthetic line under a folded parent counting the children it hides.
  // isDivider is set on it too, so nothing takes it for a conversation.
  hiddenChildren?: ChildSummary;
  hiddenChildrenOf?: string;
  // Newest activity among those hidden children, at any depth.
  hiddenLatest?: LatestActivity | null;
  // Segment of a handoff chain (utils/handoffChains): drives the bracket.
  chain?: HandoffChainInfo;
  // Synthetic line standing for the folded middle of a long chain.
  // isDivider is set on it too.
  chainFold?: ChainFoldMarker;
}

export const UNFILED_DIVIDER_ID = '__unfiled-divider__';

/** Walk the tree and return only visible (expanded-ancestor) nodes with depth. */
function flattenVisibleNodes(
  nodes: any[],
  expandedSet: Set<string>,
  depth: number = 0,
  visited?: Set<string>,
  // Folded child conversations.  Omitted: every child is listed.
  // expandedChains: handoff chains whose folded middle the user opened.
  // unfolded: a parent the user has not touched is open (a filter is on).
  childFolding?: { folds: ChildFolds; ctx: ChildFoldContext; expandedChains?: ReadonlySet<string>;
    unfolded?: boolean },
): FlatNode[] {
  if (depth > 20) return []; // Prevent stack overflow from circular references
  const seen = visited || new Set<string>();
  const result: FlatNode[] = [];
  // Root only: the comparator puts every folder before every chat, so the
  // first non-folder root node marks the boundary.  Count the chats so the
  // divider can say how many are unfiled.
  const rootChatCount = depth === 0
    ? nodes.filter(n => !(n.folder || n.taskPlan)).length
    : 0;
  let dividerDecided = false;
  const chainFolds = childFolding?.expandedChains
    ? planChainFolds(nodes, childFolding.expandedChains, childFolding.ctx) : null;
  for (const node of nodes) {
    if (seen.has(node.id)) continue; // Skip circular references
    seen.add(node.id);
    // Only real folders (with node.folder or node.taskPlan) are collapsible.
    // Conversations may have children (e.g. delegate swarm anchoring) but
    // should always render their children inline, not require expansion.
    const isFolder = Boolean(node.folder) || Boolean(node.taskPlan);
    const hasChildren = Boolean(node.children?.length);
    const isExpanded = isFolder && expandedSet.has(node.id);
    // Decided once, at the first root chat: the divider separates folders
    // from chats, so it is drawn only when rows already precede that chat.
    // With no root folder in view (none exist, or the recency window hid
    // them all) there is no divider.
    if (depth === 0 && !isFolder && !dividerDecided) {
      dividerDecided = true;
      if (result.length > 0) {
        result.push({
          id: UNFILED_DIVIDER_ID, name: '', depth: 0, isFolder: false, isExpanded: false,
          hasChildren: false, node: null, isDivider: true, dividerCount: rootChatCount,
        });
      }
    }
    // The folded middle of a long handoff chain: one line where its first
    // hidden segment would be, then the hidden segments are skipped.
    const chainFold = chainFolds?.markers.get(node.id);
    if (chainFold) {
      result.push({
        id: `__chain-fold-${chainFold.rootId}-${chainFold.from}`, name: '', depth, isFolder: false,
        isExpanded: false, hasChildren: false, node: null, isDivider: true, chainFold,
      });
    }
    if (chainFolds?.hidden.has(node.id)) continue;
    const childSummary = !isFolder && hasChildren && childFolding
      ? summarizeChildren(node, childFolding.ctx) : null;
    const childFold = childSummary && childFolding
      ? effectiveChildFold(childFolding.folds, node.id, childFolding.unfolded) : undefined;
    result.push({
      id: node.id,
      name: node.name,
      depth,
      isFolder,
      isExpanded,
      hasChildren,
      node,
      childSummary,
      childFold,
      chain: node.handoffChain,
    });
    // Only recurse into children if this node is expanded; non-folder nodes
    // with children (delegates, forks, branches, handoff continuations)
    // show them inline unless the user folded them.
    if (hasChildren && (!isFolder || isExpanded)) {
      let children = node.children;
      if (childFold && childFolding) {
        const split = splitChildren(node, childFold, childFolding.ctx);
        children = split.visible;
        if (split.hidden.length > 0) {
          result.push({
            id: `__hidden-children-${node.id}`, name: '', depth: depth + 1, isFolder: false,
            isExpanded: false, hasChildren: false, node: null, isDivider: true,
            hiddenChildren: summarizeNodes(split.hidden, childFolding.ctx), hiddenChildrenOf: node.id,
            hiddenLatest: latestActivity(split.hidden),
          });
        }
      }
      result.push(...flattenVisibleNodes(children, expandedSet, depth + 1, seen, childFolding));
    }
  }
  return result;
}

const VIRTUAL_ROW_HEIGHT = 36;
const COMPACT_ROW_HEIGHT = 26;

/** Row height follows the Appearance density preference
    (design/visual-refresh.md): Comfortable 36px with the bubble glyph,
    Compact 26px without.  Both the virtualised list's itemSize and each
    row's height read this so they can never disagree. */
function useChatRowHeight(): number {
  return useAppearancePrefs().density === 'comfortable' ? VIRTUAL_ROW_HEIGHT : COMPACT_ROW_HEIGHT;
}

/**
 * Stable element type for the virtualized tree's rows.
 *
 * react-window renders rows via createElement(children, ...), so passing an
 * inline arrow as the children prop gives every render a NEW component type
 * and React unmounts/remounts every visible row.  That reset each
 * ChatTreeItem's local hover / action-menu-open state, so an open
 * conversation menu closed on every streamed chunk and tool-call boundary.
 * Keeping the element type module-constant and passing the per-row closure
 * through itemData makes those renders ordinary updates instead of remounts.
 */
const VirtualRow = ({ index, style, data }: any) => data.renderRow(index, style);

const MoveToFolderMenu = ({
  anchorEl,
  open,
  onClose,
  folders,
  onMove,
  nodeId,
  onMoveFolder
}) => {
  const isMovingFolder = nodeId && !nodeId.startsWith('conv-');

  // Helper function to check if a folder is a descendant of another
  const isDescendantFolder = (folderId: string, potentialAncestorId: string): boolean => {
    if (folderId === potentialAncestorId) return true;

    const folder = folders.find(f => f.id === folderId);
    if (!folder || !folder.parentId) return false;

    return isDescendantFolder(folder.parentId, potentialAncestorId);
  };

  // Group folders by parent ID
  const foldersByParent = useMemo(() => {
    const map = new Map();
    map.set(null, []); // Root level folders

    folders.forEach(folder => {
      // Skip the folder being moved and its descendants when moving a folder
      if (folder.taskPlan) {
        return;
      }

      if (isMovingFolder && (folder.id === nodeId || isDescendantFolder(folder.id, nodeId))) {
        return;
      }

      const parentId = folder.parentId || null;
      if (!map.has(parentId)) {
        map.set(parentId, []);
      }
      map.get(parentId).push(folder);
    });

    return map;
  }, [folders, nodeId, isMovingFolder]);

  // Recursive function to render folder menu items
  const renderFolderItems = (parentId = null, level = 0): React.ReactNode => {
    if (level > 20) return null;
    const foldersInLevel = (foldersByParent.get(parentId) || []).slice().sort((a, b) => a.name.localeCompare(b.name));

    return foldersInLevel.map(folder => (
      <React.Fragment key={folder.id}>
        <MenuItem
          onClick={(e) => {
            e.stopPropagation();
            if (isMovingFolder) {
              // Handle folder move
              onMoveFolder(nodeId, folder.id);
            } else {
              // Handle conversation move
              onMove(nodeId, folder.id);
            }
            onClose();
          }}
          sx={{ pl: 2 + level * 2 }}
        >
          <ListItemIcon>
            <FolderIcon fontSize="small" />
          </ListItemIcon>
          <ListItemText>{folder.name}</ListItemText>
        </MenuItem>
        {foldersByParent.has(folder.id) && renderFolderItems(folder.id, level + 1)}
      </React.Fragment>
    ));
  };

  return (
    <Menu
      anchorEl={anchorEl}
      open={open}
      onClose={onClose}
      anchorOrigin={{
        vertical: 'top',
        horizontal: 'right',
      }}
      transformOrigin={{
        vertical: 'top',
        horizontal: 'right',
      }}
    >
      <MenuItem onClick={(e) => {
        e.stopPropagation();
        if (isMovingFolder) {
          onMoveFolder(nodeId, null);
        } else {
          onMove(nodeId, null);
        }
        onClose();
      }}>
        <ListItemIcon><FolderIcon fontSize="small" /></ListItemIcon>
        <ListItemText>Root</ListItemText>
      </MenuItem>
      {renderFolderItems()}
    </Menu>
  );
};

const MoveToProjectMenu = ({
  anchorEl,
  open,
  onClose,
  projects,
  currentProjectId,
  onMoveToProject,
  nodeId
}: {
  anchorEl: HTMLElement | null;
  open: boolean;
  onClose: () => void;
  projects: Array<{ id: string; name: string; path: string }>;
  currentProjectId: string | undefined;
  onMoveToProject: (conversationId: string, projectId: string) => void;
  nodeId: string | null;
}) => {
  if (!nodeId) return null;

  // Strip conv- prefix for conversations
  const cleanId = nodeId.startsWith('conv-') ? nodeId.substring(5) : nodeId;

  return (
    <Menu
      anchorEl={anchorEl}
      open={open}
      onClose={onClose}
      anchorOrigin={{ vertical: 'top', horizontal: 'right' }}
      transformOrigin={{ vertical: 'top', horizontal: 'right' }}
    >
      {projects
        .filter(p => p.id !== currentProjectId)
        .map(project => (
          <MenuItem
            key={project.id}
            onClick={(e) => {
              e.stopPropagation();
              onMoveToProject(cleanId, project.id);
              onClose();
            }}
          >
            <ListItemIcon><FolderIcon fontSize="small" /></ListItemIcon>
            <ListItemText primary={project.name} secondary={project.path} />
          </MenuItem>
        ))}
      {projects.filter(p => p.id !== currentProjectId).length === 0 && (
        <MenuItem disabled>No other projects available</MenuItem>
      )}
    </Menu>
  );
};

const MUIChatHistory = () => {
  const {
    conversations,
    isProjectSwitching,
    hasLoadedConversations,
    setConversations,
    isLoadingConversation,
    toggleConversationGlobal,
    moveConversationToProject,
    moveFolderToProject,
    toggleFolderGlobal,
    copyConversationToProject,
    folders,
    setFolders,
    currentFolderId,
    setCurrentFolderId,
    createFolder,
    updateFolder,
    deleteFolder,
    moveConversationToFolder,
    forkConversation,
  } = useConversationList();
  const isAwaitingApply = useDiffWaitLookup();
  const isAwaitingRecovery = useRecoveryHoldLookup();
  const isAwaitingConsent = useConsentWaitLookup();
  const serverWait = useServerWaitLookup();
  const {
    currentConversationId,
    selectingConversationId,
    setCurrentConversationId,
    startNewChat,
    promoteEphemeralToRetained,
    loadConversation,
    loadConversationAndScrollToMessage,
    streamingConversations: tabStreamingConversations,
    runningTaskConversations,
    conversationTaskBindings,
    getProcessingActivityAt,
  } = useActiveChat();
  // Turns streaming in this tab, plus turns the server started that this
  // tab only watches (it attaches to the one on screen).
  const serverRunningIds = useServerRunningIds();
  const streamingConversations = useMemo(
    () => unionIds(tabStreamingConversations, serverRunningIds),
    [tabStreamingConversations, serverRunningIds]);
  // The row to highlight: the conversation a click is moving to, before the
  // view switches to it (loadConversation reads its messages first), else
  // the open one.
  const highlightedConversationId = selectingConversationId || currentConversationId;
  // Assigned during render.  Nothing nested in this component may read
  // `conversations` or the tree built from it directly: memoised callbacks
  // keep older renders' closure scopes alive, and a scope that holds one of
  // these pins that render's copy of every conversation.  Read the refs.
  // Enforced by context/__tests__/renderScopeCapture.test.ts.
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;

  const { isDarkMode } = useTheme();
  const rowHeight = useChatRowHeight();
  const { projects, currentProject, switchProject } = useProject();

  // Project-wide run status, so a row that is NOT the open conversation
  // still reports its tasks.  Polls only while something is live and the
  // tab is visible; see the hook for the gating and why this is a cheap
  // projection rather than the run list.
  const { index: runStatusIndex } = useRunStatusIndex(currentProject?.id);
  // Last-visit marks for the clear-on-visit rule on finished jobs.  A
  // conversation is marked when opened AND when left: a job that finishes
  // while the user is in it was shown by that chat's rail, so its row must
  // not light up the moment they move on.
  const [jobsSeen, setJobsSeen] = useState<Record<string, number>>(() => readJobsSeen(currentProject?.id));
  useEffect(() => { setJobsSeen(readJobsSeen(currentProject?.id)); }, [currentProject?.id]);
  const prevSeenConvRef = useRef<string | null>(null);
  useEffect(() => {
    if (!currentProject?.id) return;
    const prev = prevSeenConvRef.current;
    if (prev && prev !== currentConversationId) {
      setJobsSeen(markJobsSeen(currentProject.id, prev));
    }
    if (currentConversationId) {
      setJobsSeen(markJobsSeen(currentProject.id, currentConversationId));
    }
    prevSeenConvRef.current = currentConversationId ?? null;
  }, [currentProject?.id, currentConversationId]);
  const [expandedNodes, setExpandedNodes] = useState<React.Key[]>([]);
  // What the user did to each parent's child conversations in this page
  // session.  Not stored: every parent starts folded (utils/chatTreeChildren).
  const [childFolds, setChildFolds] = useState<ChildFolds>(() => { forgetStoredChildFolds(); return {}; });
  // Long handoff chains whose folded middle is open.  Not persisted: a
  // reload returns to the folded default.
  const [expandedChains, setExpandedChains] = useState<ReadonlySet<string>>(() => new Set());
  const chatHistoryRef = useRef<HTMLDivElement>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editValue, setEditValue] = useState<string>('');
  const virtualListRef = useRef<FixedSizeList>(null);
  // When set, the next flatNodes change scrolls to this node instead of the
  // current conversation.  Used after folder creation so the user sees the
  // new folder rather than being yanked to the active chat.
  const scrollToNodeIdRef = useRef<string | null>(null);
  // Tracks the last conversation ID we auto-scrolled to, so expand/collapse
  // (which changes flatNodes) does not re-yank the scroll position.
  const lastScrolledConvIdRef = useRef<string | null>(null);
  // Pins are fields on the records (ConversationFolder.pinned,
  // Conversation.pinned), so they sync to the server and show in every
  // browser.  legacyPinnedFolders holds folder pins made before that,
  // which lived only in this browser's localStorage: they still count,
  // and the migration effect below moves them onto the folder record.
  // Both sets keep their identity while membership is unchanged, because
  // the records they derive from change identity on every streamed chunk.
  const [legacyPinnedFolders, setLegacyPinnedFolders] = useState<Set<string>>(new Set());
  const pinnedFoldersRef = useRef<Set<string>>(new Set());
  const pinnedFolders = useMemo(() => {
    const ids = new Set(legacyPinnedFolders);
    (folders || []).forEach(f => { if (f.pinned) ids.add(f.id); });
    pinnedFoldersRef.current = stableIdSet(pinnedFoldersRef.current, ids);
    return pinnedFoldersRef.current;
  }, [folders, legacyPinnedFolders]);
  const pinnedConversationsRef = useRef<Set<string>>(new Set());
  const pinnedConversations = useMemo(() => {
    const ids: string[] = [];
    (conversationsRef.current || []).forEach(c => { if (c.pinned) ids.push(c.id); });
    pinnedConversationsRef.current = stableIdSet(pinnedConversationsRef.current, ids);
    return pinnedConversationsRef.current;
  }, [conversations]);
  const [newFolderDialogOpen, setNewFolderDialogOpen] = useState(false);
  const [newFolderName, setNewFolderName] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const initialExpandedRef = useRef<boolean>(false);
  const [folderConfigForm] = Form.useForm();

  const [moveToMenuState, setMoveToMenuState] =
    useState<{
      anchorEl: null | HTMLElement;
      nodeId: null | string
    }>({ anchorEl: null, nodeId: null });
  const [moveToProjectMenuState, setMoveToProjectMenuState] =
    useState<{
      anchorEl: null | HTMLElement;
      nodeId: null | string;
      mode: 'move' | 'copy';
    }>({ anchorEl: null, nodeId: null, mode: 'move' });
  const [showExportModal, setShowExportModal] = useState(false);
  const [exportConversationId, setExportConversationId] = useState<string | null>(null);
  const [infoConversationId, setInfoConversationId] = useState<string | null>(null);
  const [showHealthDebug, setShowHealthDebug] = useState(false);
  const [swarmRecoveryFolderId, setSwarmRecoveryFolderId] = useState<string | null>(null);
  const [showSwarmRecovery, setShowSwarmRecovery] = useState(false);

  // Search state
  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  // Recency filter: hides conversations whose last write is older than the
  // window, and folders left empty by that.  Global preference, persisted
  // like pinned folders.  Applied to the cached tree below, not inside the
  // tree memo (see utils/chatTreeRecency.ts for why).
  const [recencyWindow, setRecencyWindow] = useState<RecencyWindow>(() => loadRecencyWindow());
  const [recencyMenuAnchor, setRecencyMenuAnchor] = useState<null | HTMLElement>(null);
  useEffect(() => {
    try { localStorage.setItem(RECENCY_STORAGE_KEY, recencyWindow); } catch { /* storage unavailable */ }
  }, [recencyWindow]);
  // Custom range: replaces the preset while set.  Kept for the tab's
  // session only, so the saved preset above is left as it was and is what
  // the next session opens with.
  const [recencyCustom, setRecencyCustom] = useState<CustomRecency | null>(() => loadCustomRecency());
  const [recencyCustomAnchor, setRecencyCustomAnchor] = useState<null | HTMLElement>(null);
  useEffect(() => { saveCustomRecency(recencyCustom); }, [recencyCustom]);
  const recencyActive = recencyCustom !== null || recencyWindow !== 'all';
  const recencyLabel = recencyCustom
    ? customRecencyLabel(recencyCustom, Date.now())
    : RECENCY_WINDOW_LABELS[recencyWindow];
  const recencyChipLabel = recencyCustom ? recencyLabel : recencyWindow === '1d' ? '24 hours' : '7 days';
  // Pin / flag filter (utils/chatTreeFlagFilter.ts).  Kept for the tab's
  // session, and applied after the recency filter on the same cached tree.
  const [flagFilter, setFlagFilter] = useState<FlagFilter>(() => loadFlagFilter());
  useEffect(() => { saveFlagFilter(flagFilter); }, [flagFilter]);
  const [showAllFlagLabels, setShowAllFlagLabels] = useState(false);
  const flagsActive = flagFilterActive(flagFilter);
  // One per chip in the strip: time, pinned, colour, label.
  const filterCount = (recencyActive ? 1 : 0) + flagFilterKinds(flagFilter);
  // While a filter is on, what survives it is listed unfolded, and the
  // folds the user sets there are kept apart from the unfiltered ones: a
  // parent collapsed before the filter must not hide a match under it.
  // They are dropped when the last filter is cleared.
  const filtersOn = recencyActive || flagsActive;
  const filtersOnRef = useRef(filtersOn);
  filtersOnRef.current = filtersOn;
  const [filteredChildFolds, setFilteredChildFolds] = useState<ChildFolds>({});
  useEffect(() => {
    if (!filtersOn) setFilteredChildFolds(prev => (Object.keys(prev).length ? {} : prev));
  }, [filtersOn]);
  const clearAllFilters = useCallback(() => {
    setRecencyWindow('all');
    setRecencyCustom(null);
    setFlagFilter(EMPTY_FLAG_FILTER);
  }, []);
  const flagUsage = useMemo(
    () => countFlagUsage(recencyMenuAnchor ? conversationsRef.current : []),
    [conversations, recencyMenuAnchor]); // eslint-disable-line react-hooks/exhaustive-deps

  const [isSearching, setIsSearching] = useState(false);
  const [searchAllProjects, setSearchAllProjects] = useState(false);
  // Result ordering. 'relevance' is a weighted score computed server-side
  // (see app/storage/chat_search._relevance_score), not a raw occurrence
  // count; 'newest'/'oldest' order by the conversation's last activity.
  const [searchSort, setSearchSort] =
    useState<'relevance' | 'newest' | 'oldest'>('relevance');
  const [sortMenuAnchor, setSortMenuAnchor] = useState<null | HTMLElement>(null);
  const SEARCH_SORT_LABELS: Record<'relevance' | 'newest' | 'oldest', string> = {
    relevance: 'Best match',
    newest: 'Newest activity',
    oldest: 'Oldest activity',
  };

  // Drop context survives even if the insertion-line DOM element is torn
  // down between the last mousemove and mouseup (pointer briefly leaves
  // the container, scroll rebuild, etc). Previously the context was
  // encoded in data-* attributes on the line itself; when the line was
  // gone, mouseup fell back to elementFromPoint, which may resolve to a
  // row the user wasn't targeting. The ref is the source of truth;
  // data-* attrs are retained for DOM inspection / debugging only.
  const dropContextRef = useRef<{
    type: 'above' | 'below' | 'inside';
    targetNodeId?: string;
    level: number;
    target?: string;
  } | null>(null);
  // True from the moment a drop begins until the next drag starts.  The
  // listeners may hold the previous render until React commits, so the
  // still-attached mousemove/scroll handlers can hold a closure in which
  // isDragging is true and ghostElement is non-null, so a pointer move or
  // the move's own re-render scrolling the list redrew the "Drop inside
  // folder" highlight after the drop.  A ref is read live, not from the
  // closure, so the handlers can see the drop has already happened.
  const dragSettlingRef = useRef(false);
  const dragSelectRef = useRef<string | null>(null);
  const pendingPressRef = useRef<(() => void) | null>(null);
  const clearDragVisuals = useCallback(() => {
    document.getElementById('mui-drag-ghost')?.remove();
    document.querySelectorAll('.drop-insertion-line').forEach(el => el.remove());
    document.querySelectorAll<HTMLElement>('[data-node-id], [data-root-drop-zone]').forEach(el => {
      el.style.backgroundColor = ''; el.style.border = ''; el.style.borderBottom = '';
      el.style.opacity = ''; el.style.boxShadow = '';
    });
    if (dragSelectRef.current !== null) document.body.style.userSelect = dragSelectRef.current;
    dragSelectRef.current = null;
    dropContextRef.current = null;
  }, []);

  // Custom drag state to replace HTML5 drag and drop
  const [customDragState, setCustomDragState] = useState<{
    isDragging: boolean;
    draggedNodeId: string | null;
    draggedNodeType: 'folder' | 'conversation' | null;
    ghostElement: HTMLElement | null;
    draggedText: string;
  }>({
    isDragging: false,
    draggedNodeId: null,
    draggedNodeType: null,
    ghostElement: null,
    draggedText: ''
  });

  // Debounced search function
  const searchTimeoutRef = useRef<NodeJS.Timeout>();
  // Each search takes a sequence number and a response that is no longer the
  // latest is dropped, so a slow earlier query cannot overwrite newer results.
  const searchSeqRef = useRef(0);
  // The request of the search in flight.  A newer search aborts it, so the
  // browser stops waiting and the server stops scanning for it.
  const searchAbortRef = useRef<AbortController | null>(null);
  const performSearch = useCallback(async (query: string) => {
    const seq = ++searchSeqRef.current;
    searchAbortRef.current?.abort();
    searchAbortRef.current = null;
    if (!query || query.trim().length === 0) {
      setSearchResults([]);
      setIsSearching(false);
      return;
    }

    // Enrich results with project names for display
    const withProjectNames = (rs: SearchResult[]) => rs.map(r => ({
      ...r,
      projectName: r.projectId ? projects.find(p => p.id === r.projectId)?.name : undefined
    }));

    // Titles first, from the conversations already in memory: shown at
    // once, then replaced by the server's results (which rank title
    // matches highest) when the message search returns.
    const titleHits = titleSearchResults(conversationsRef.current || [], query, {
      projectId: searchAllProjects ? undefined : currentProject?.id,
      sort: searchSort,
    });
    setSearchResults(withProjectNames(titleHits));
    if (query.trim().length < MIN_CONTENT_QUERY_LENGTH) {
      setIsSearching(false);
      return;
    }

    setIsSearching(true);
    const controller = new AbortController();
    searchAbortRef.current = controller;

    try {
      const results = await db.searchConversations(query, {
        caseSensitive: false,
        maxSnippetLength: 150,
        sort: searchSort,
        projectId: searchAllProjects ? undefined : currentProject?.id,
        signal: controller.signal
      });
      if (seq !== searchSeqRef.current) return;
      const enriched = withProjectNames(mergeTitleHits(results, titleHits));
      setSearchResults(enriched);
      if (db.lastSearchSource === 'local') {
        message.warning({
          content: 'Server search was unavailable or timed out. These results only cover conversations opened in this browser and may be incomplete.',
          key: 'ziya-search-local-fallback',
          duration: 6,
        });
      }
      console.log(`🔍 Search for "${query}" found ${results.length} conversations`);
    } catch (error) {
      if (seq !== searchSeqRef.current) return;
      // Cancelled, not failed; the title matches stay.
      if ((error as any)?.name === 'AbortError') return;
      console.error('Search error:', error);
      message.error('Search failed');
      setSearchResults([]);
    } finally {
      if (seq === searchSeqRef.current) setIsSearching(false);
    }
  }, [searchAllProjects, searchSort, currentProject?.id, projects]);

  // Handle search input with debouncing
  const handleSearchChange = useCallback((value: string) => {
    setSearchQuery(value);

    // Clear previous timeout
    if (searchTimeoutRef.current) {
      clearTimeout(searchTimeoutRef.current);
    }

    // Debounce search by 300ms
    searchTimeoutRef.current = setTimeout(() => {
      performSearch(value);
    }, 300);
  }, [performSearch]);

  // Load browser-local (pre-sync) folder pins from localStorage on mount
  useEffect(() => {
    try {
      const savedPinnedFolders = localStorage.getItem('ZIYA_PINNED_FOLDERS');
      if (savedPinnedFolders) {
        setLegacyPinnedFolders(new Set(JSON.parse(savedPinnedFolders)));
      }
    } catch (error) {
      console.error('Error loading pinned folders:', error);
    }
    // Mount-only. Previously had [searchAllProjects, currentProject?.id, projects]
    // deps, which made every project switch or search-scope toggle re-read
    // localStorage and overwrite any pin changes the user had just made in
    // the current session.
  }, []);

  // Re-run search when scope or sort order changes
  useEffect(() => {
    if (searchQuery.trim()) {
      performSearch(searchQuery);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchAllProjects, searchSort]);

  // Initialize expanded nodes with folder IDs on first render
  useEffect(() => {
    if (!initialExpandedRef.current && folders.length > 0) {
      // Expand all folders initially
      const folderIds = folders.map(folder => folder.id);
      setExpandedNodes(folderIds);
      initialExpandedRef.current = true;

      // Log the expanded nodes for debugging
      console.log('Initial expanded nodes:', folderIds);
    }
  }, [folders]);

  // Ensure the folder chain containing the current conversation is always expanded.
  // This handles project switches, search-result navigation, and any other code path
  // that programmatically selects a conversation that might live inside a collapsed folder.
  useEffect(() => {
    if (!currentConversationId) return;

    const conversation = conversationsRef.current.find(c => c.id === currentConversationId);
    if (!conversation?.folderId) return;

    // Collect this folder and all its ancestors
    const foldersToExpand: string[] = [];
    let currentId: string | null | undefined = conversation.folderId;
    const visited = new Set<string>(); // guard against circular parentId references

    while (currentId && !visited.has(currentId)) {
      visited.add(currentId);
      const folder = folders.find(f => f.id === currentId);
      if (!folder) break;
      foldersToExpand.push(folder.id);
      currentId = folder.parentId;
    }

    if (foldersToExpand.length === 0) return;

    // Only update state if there are folders that aren't already expanded
    setExpandedNodes(prev => {
      const prevSet = new Set(prev.map(String));
      const missing = foldersToExpand.filter(id => !prevSet.has(id));
      if (missing.length === 0) return prev; // no-op, avoid re-render
      return [...prev, ...missing];
    });

  }, [currentConversationId, conversations, folders]);

  // Auto-expand newly appeared TaskPlan folders and their source conversations
  useEffect(() => {
    folders.forEach(folder => {
      const sourceId = folder.taskPlan?.source_conversation_id;
      if (!sourceId) return;
      setExpandedNodes(prev => {
        const needsFolder = !prev.includes(folder.id);
        if (!needsFolder) return prev;
        return [...prev, folder.id];
      });
    });
  }, [folders]);
  // Add keyboard shortcut to open debug modal (Ctrl+Shift+D)
  useEffect(() => {
    const handleKeyPress = (e: KeyboardEvent) => {
      if (e.ctrlKey && e.shiftKey && e.key === 'D') {
        e.preventDefault();
        setShowHealthDebug(true);
      }
    };
    window.addEventListener('keydown', handleKeyPress);
    return () => window.removeEventListener('keydown', handleKeyPress);
  }, []);

  // Save the remaining browser-local folder pins when they change
  useEffect(() => {
    // Always persist — including the empty case.  Previous "size > 0"
    // guard combined with the mount-only loader above meant unpinning
    // every folder wouldn't save, so reopening the app restored the
    // last non-empty snapshot.
    localStorage.setItem('ZIYA_PINNED_FOLDERS', JSON.stringify([...legacyPinnedFolders]));
  }, [legacyPinnedFolders]);

  // Move browser-local folder pins onto the folder record so they sync.
  // Only folders loaded here can be moved; ids belonging to other
  // projects stay in the legacy set until that project is open.
  const migratingPinsRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (legacyPinnedFolders.size === 0) return;
    const due = (folders || []).filter(
      f => legacyPinnedFolders.has(f.id) && !migratingPinsRef.current.has(f.id));
    if (due.length === 0) return;
    due.forEach(f => migratingPinsRef.current.add(f.id));
    (async () => {
      const done: string[] = [];
      for (const f of due) {
        try {
          if (!f.pinned) await updateFolder({ ...f, pinned: true });
          done.push(f.id);
        } catch (e) {
          // Leave it in the legacy set; the next folders change retries.
          migratingPinsRef.current.delete(f.id);
          console.warn('Folder pin migration failed:', f.id, e);
        }
      }
      if (done.length === 0) return;
      setLegacyPinnedFolders(prev => {
        const next = new Set(prev);
        done.forEach(id => next.delete(id));
        return next;
      });
    })();
  }, [folders, legacyPinnedFolders, updateFolder]);

  // Custom drag implementation
  const createDragGhost = useCallback((text: string): HTMLElement => {
    const ghost = document.createElement('div');
    ghost.style.cssText = `
      position: fixed;
      background: linear-gradient(135deg, rgba(24, 144, 255, 0.95), rgba(64, 169, 243, 0.95));
      color: white;
      padding: 6px 12px;
      border-radius: 4px;
      font-size: 12px;
      pointer-events: none;
      z-index: 10000;
      box-shadow: 0 2px 8px rgba(0,0,0,0.3);
      font-family: system-ui;
      border: 1px solid rgba(255,255,255,0.3);
    `;
    ghost.textContent = `Moving: ${text}`;
    ghost.id = 'mui-drag-ghost';
    document.body.appendChild(ghost);
    return ghost;
  }, []);

  // Handle opening the move menu
  const handleOpenMoveMenu = (nodeId: string, anchorEl: HTMLElement) => {
    console.log("Opening move menu for:", nodeId, "anchored to:", anchorEl);
    setMoveToMenuState({ anchorEl, nodeId });
  };

  // Handle closing the move menu
  const handleCloseMoveMenu = () => {
    console.log("Closing move menu");
    setMoveToMenuState({ anchorEl: null, nodeId: null });
  };

  // Handle toggling global status
  const handleToggleGlobal = async (nodeId: string) => {
    const isConversation = nodeId.startsWith('conv-');

    if (isConversation) {
      const cleanId = nodeId.substring(5);
      // Capture effective-global BEFORE the toggle (closure arrays are the
      // render-time snapshot, unaffected by the await) so the toast direction
      // matches the menu label, which is also effective-global driven.
      const wasGlobal = conversationIsEffectivelyGlobal(
        conversationsRef.current.find(c => c.id === cleanId), folders);
      await toggleConversationGlobal(cleanId);
      message.success(!wasGlobal ? 'Shared across all projects' : 'Restricted to current project');
    } else {
      // It's a folder ID directly
      const wasGlobal = folderIsEffectivelyGlobal(folders.find(f => f.id === nodeId), folders);
      await toggleFolderGlobal(nodeId);
      message.success(!wasGlobal ? 'Folder shared across all projects' : 'Folder restricted to current project');
    }
  };

  // Handle toggling a label flag (multi-select) on a conversation.
  // Flags are conversation-only today (folders don't carry them).
  const handleToggleFlag = useCallback(async (nodeId: string, flagId: string) => {
    if (!nodeId.startsWith('conv-')) return;
    const conversationId = nodeId.substring(5);
    const conv = conversationsRef.current.find(c => c.id === conversationId);
    const current = conv?.flags || [];
    const next = current.includes(flagId)
      ? current.filter(f => f !== flagId)
      : [...current, flagId];
    try {
      const { mutateConversationMeta } = await import('../utils/conversationMutations');
      const result = await mutateConversationMeta(
        conversationId, { flags: next }, { projectId: currentProject?.id, fallback: conv }
      );
      if (!result.ok) throw result.error;
      // Functional update, NOT a map over the captured `conversations`.
      // mutateConversationMeta awaits an IDB write and a bulkSync network
      // round-trip; during that window a live stream commits assistant
      // messages via addMessageToConversation.  Writing back the array
      // captured before the await discards those commits, so flagging a
      // streaming conversation silently reverts its in-flight response.
      setConversations(prev => prev.map(c =>
        c.id === conversationId ? { ...c, flags: next, _version: result.conversation?._version } : c
      ));
    } catch (error) {
      console.error('Error toggling conversation flag:', error);
      message.error('Failed to update flag');
    }
  }, [conversations, currentProject?.id, setConversations]);

  // Handle setting (or clearing, when colorId is null) the single color flag.
  const handleSetFlagColor = useCallback(async (nodeId: string, colorId: string | null) => {
    if (!nodeId.startsWith('conv-')) return;
    const conversationId = nodeId.substring(5);
    const conv = conversationsRef.current.find(c => c.id === conversationId);
    try {
      const { mutateConversationMeta } = await import('../utils/conversationMutations');
      const result = await mutateConversationMeta(
        conversationId, { flagColor: colorId }, { projectId: currentProject?.id, fallback: conv }
      );
      if (!result.ok) throw result.error;
      // Functional update — same post-await staleness hazard as
      // handleToggleFlag above.
      setConversations(prev => prev.map(c =>
        c.id === conversationId ? { ...c, flagColor: colorId, _version: result.conversation?._version } : c
      ));
    } catch (error) {
      console.error('Error setting conversation flag color:', error);
      message.error('Failed to update flag color');
    }
  }, [conversations, currentProject?.id, setConversations]);

  // Handle opening the move-to-project menu
  const handleOpenMoveToProjectMenu = (nodeId: string, anchorEl: HTMLElement) => {
    setMoveToProjectMenuState({ anchorEl, nodeId, mode: 'move' });
  };

  // Handle opening the copy-to-project menu
  const handleOpenCopyToProjectMenu = (nodeId: string, anchorEl: HTMLElement) => {
    setMoveToProjectMenuState({ anchorEl, nodeId, mode: 'copy' });
  };

  // Handle moving a conversation to another project
  const handleMoveToProject = async (nodeId: string, targetProjectId: string) => {
    const targetProject = projects.find(p => p.id === targetProjectId);
    const targetName = targetProject?.name || 'Unknown';
    const isMove = moveToProjectMenuState.mode === 'move';

    // Check if this is a folder (folder IDs exist in the folders array)
    const isFolder = folders.some(f => f.id === nodeId);
    if (isFolder) {
      if (isMove) {
        await moveFolderToProject(nodeId, targetProjectId);
        message.success(`Folder moved to project "${targetName}"`);
      } else {
        message.info('Folder copy is not yet supported');
      }
      setMoveToProjectMenuState({ anchorEl: null, nodeId: null, mode: 'move' });
      return;
    }

    if (isMove) {
      // Also clears isGlobal (local and server) and, if this is the
      // conversation in view, switches to the target project with it.
      await moveConversationToProject(nodeId, targetProjectId);
      message.success(`Moved to project "${targetName}"`);
    } else {
      await copyConversationToProject(nodeId, targetProjectId);
      message.success(`Copied to project "${targetName}"`);
    }
    setMoveToProjectMenuState({ anchorEl: null, nodeId: null, mode: 'move' });
  };

  // Handle moving a conversation to a folder
  const handleMoveConversation = useCallback(async (conversationId: string, folderId: string | null) => {
    console.log('🔧 handleMoveConversation called:', { conversationId, folderId });

    // Get the original conversation ID for finding the conversation
    const originalConversationId = conversationId;

    // Strip conv- prefix if present
    let cleanConversationId = conversationId;
    if (conversationId.startsWith('conv-')) {
      cleanConversationId = conversationId.substring(5);
      console.log('🔧 Stripped conv- prefix, new ID:', cleanConversationId);
    }

    // A handoff chain is drawn as one unit in the list that holds its first
    // segment, so one segment cannot sit in a folder on its own: the move
    // applies to every segment.  Segments already in the target are skipped,
    // which also repairs a chain left half-moved by an earlier attempt.
    const folderOf = (id: string): string | null =>
      conversationsRef.current.find(c => c.id === id)?.folderId ?? null;
    const toMove = handoffChainSegmentIds(
      conversationsRef.current.filter(c => c.isActive !== false) as any,
      cleanConversationId,
    ).filter(id => folderOf(id) !== folderId);
    const currentFolderId = folderOf(toMove[0] ?? cleanConversationId);
    console.log('🔧 Current folder ID before move:', currentFolderId, 'Target folder ID:', folderId);

    try {
      // Check if we're actually moving to a different folder
      if (toMove.length === 0) {
        console.log('🔧 No move needed - conversation is already in target folder:', folderId);
        return; // Exit early without showing success message
      }

      // Defensive check: ensure conversation is active before moving
      // This prevents corrupting conversations that somehow had isActive set to false
      const conversationToMove = conversationsRef.current.find(c => c.id === cleanConversationId);
      if (conversationToMove && conversationToMove.isActive === false) {
        console.warn('🔧 DEFENSIVE: Conversation was marked inactive, restoring to active before move');
        // Unified mutation path: hydrates the full record (the sidebar
        // entry may be a shell), bumps _version, and pushes to the server
        // so the restore can't be reverted by the next periodic sync.
        // The previous direct db.saveConversation of the (possibly-shell)
        // state object also mutated React state in place.
        const { mutateConversationMeta } = await import('../utils/conversationMutations');
        await mutateConversationMeta(cleanConversationId, { isActive: true }, {
          projectId: currentProject?.id,
        });
      }

      console.log('🔧 Calling moveConversationToFolder with:', { conversationIds: toMove, folderId });
      for (const id of toMove) {
        await moveConversationToFolder(id, folderId);
      }

      // Force a re-render by checking if the state actually changed
      setTimeout(() => {
        const updatedConv = conversationsRef.current.find(c => c.id === cleanConversationId);
        console.log('📊 Conversation state after move:', {
          id: cleanConversationId,
          folderId: updatedConv?.folderId,
          expectedFolderId: folderId,
          moveWorked: updatedConv?.folderId === folderId
        });

        if (updatedConv?.folderId !== folderId) {
          console.error('❌ MOVE WAS OVERWRITTEN - conversation folder ID was reset!');
        }
      }, 100);

      // Show a more descriptive success message
      const targetFolderName = folderId
        ? folders.find(f => f.id === folderId)?.name || 'selected folder'
        : 'root';
      const sourceFolderName = currentFolderId
        ? folders.find(f => f.id === currentFolderId)?.name || 'previous folder'
        : 'root';
      message.success(`Conversation moved from ${sourceFolderName} to ${targetFolderName}`);
      console.log('✅ Move completed successfully');
    } catch (error) {
      console.error('❌ Move failed:', error);
      message.error('Failed to move conversation');
    }
  }, [conversations, moveConversationToFolder, folders, currentProject?.id]);

  // Handle moving a folder
  const handleMoveFolder = useCallback(async (folderId: string, targetParentId: string | null, insertionContext?: { type: string; targetNodeId?: string }) => {
    try {
      const folder = folders.find(f => f.id === folderId);
      if (!folder) return;

      // Prevent moving a folder into itself or its descendants
      if (targetParentId === folderId) {
        message.error("Cannot move a folder into itself");
        return;
      }

      const isDescendant = (checkId: string, ancestorId: string): boolean => {
        if (checkId === ancestorId) return true;
        const checkFolder = folders.find(f => f.id === checkId);
        if (!checkFolder || !checkFolder.parentId) return false;
        return isDescendant(checkFolder.parentId, ancestorId);
      };

      if (targetParentId && isDescendant(targetParentId, folderId)) {
        message.error("Cannot move a folder into one of its descendants");
        return;
      }

      // Calculate the appropriate timestamp for ordering
      let orderingTimestamp = Date.now();

      if (insertionContext && (insertionContext.type === 'above' || insertionContext.type === 'below')) {
        // Find the target folder for insertion ordering
        const targetFolder = folders.find(f => f.id === insertionContext.targetNodeId);

        if (targetFolder) {
          // Get all sibling folders in the target parent
          const siblings = folders
            .filter(f => f.parentId === targetParentId && f.id !== folderId)
            .sort((a, b) => (a.updatedAt || a.createdAt || 0) - (b.updatedAt || b.createdAt || 0));

          const targetIndex = siblings.findIndex(f => f.id === targetFolder.id);

          if (targetIndex !== -1) {
            if (insertionContext.type === 'above') {
              // Insert before target - set timestamp slightly before target
              const targetTime = targetFolder.updatedAt || targetFolder.createdAt || Date.now();
              const previousFolder = targetIndex > 0 ? siblings[targetIndex - 1] : null;
              const previousTime = previousFolder ? (previousFolder.updatedAt || previousFolder.createdAt || 0) : 0;

              // Set timestamp between previous and target
              orderingTimestamp = previousTime + Math.floor((targetTime - previousTime) / 2);
              if (orderingTimestamp <= previousTime) orderingTimestamp = previousTime + 1;
            } else {
              // Insert after target - set timestamp slightly after target
              const targetTime = targetFolder.updatedAt || targetFolder.createdAt || Date.now();
              const nextFolder = targetIndex < siblings.length - 1 ? siblings[targetIndex + 1] : null;
              const nextTime = nextFolder ? (nextFolder.updatedAt || nextFolder.createdAt || Date.now() + 10000) : Date.now() + 10000;

              // Set timestamp between target and next
              orderingTimestamp = targetTime + Math.floor((nextTime - targetTime) / 2);
              if (orderingTimestamp <= targetTime) orderingTimestamp = targetTime + 1;
            }
          }
        }
      }

      // Update the folder's parent
      const updatedFolder = {
        ...folder,
        parentId: targetParentId,
        updatedAt: orderingTimestamp
      };

      await updateFolder(updatedFolder);
      message.success('Folder moved successfully');
    } catch (error) {
      message.error('Failed to move folder');
      console.error('Move folder error:', error);
    }
  }, [folders, updateFolder]);

  const cancelCustomDrag = useCallback(() => {
    dragSettlingRef.current = true;
    clearDragVisuals();
    setCustomDragState({
      isDragging: false, draggedNodeId: null, draggedNodeType: null,
      ghostElement: null, draggedText: '',
    });
  }, [clearDragVisuals]);

  const startCustomDrag = useCallback((nodeId: string, nodeType: 'folder' | 'conversation', text: string) => {
    const ghostElement = createDragGhost(text);

    // Clean up any existing ghost elements first (defensive programming)
    const existingGhost = document.getElementById('mui-drag-ghost');
    if (existingGhost && existingGhost !== ghostElement) {
      console.log('🧹 DRAG_START: Cleaning up existing ghost element');
      existingGhost.remove();
    }

    dragSettlingRef.current = false;
    setCustomDragState({
      isDragging: true,
      draggedNodeId: nodeId,
      draggedNodeType: nodeType,
      ghostElement,
      draggedText: text
    });

    // Suppress native text selection while dragging
    dragSelectRef.current = document.body.style.userSelect;
    document.body.style.userSelect = 'none';
  }, [createDragGhost]);

  const endCustomDrag = useCallback(async (dropTargetId?: string | undefined, insertionContext?: { type: string; targetNodeId?: string }) => {
    if (dragSettlingRef.current || !customDragState.isDragging || !customDragState.draggedNodeId) return;
    dragSettlingRef.current = true;
    // Capture remains in this closure; retire the gesture before awaiting I/O.
    cancelCustomDrag();
    try {
      if (dropTargetId === customDragState.draggedNodeId) return;
      const parentId = dropTargetId?.startsWith('conv-') ? null : (dropTargetId ?? null);
      if (customDragState.draggedNodeType === 'conversation') {
        await handleMoveConversation(customDragState.draggedNodeId, parentId);
      } else {
        await handleMoveFolder(customDragState.draggedNodeId, parentId, insertionContext);
      }
    } catch (error) {
      console.error('Drop error:', error);
      message.error('Failed to move item');
    }
  }, [customDragState, handleMoveConversation, handleMoveFolder, cancelCustomDrag]);

  // Global mouse tracking for custom drag
  useEffect(() => {
    // Tracks pointer position so scroll handlers can re-run hit detection
    // with the same coords. Mouse-wheel / programmatic scroll doesn't fire
    // mousemove, so without this the insertion line freezes on the row it
    // was anchored to and visibly detaches once that row scrolls away.
    const lastMousePos = { x: -1, y: -1 };
    const handleMouseMove = (e: MouseEvent) => {
      if (!customDragState.isDragging || !customDragState.ghostElement) return;
      // The drop has started; nothing may be drawn after it.
      if (dragSettlingRef.current) return;

            lastMousePos.x = e.clientX;
            lastMousePos.y = e.clientY;

      // Only handle mouse events within the chat history area
      const chatHistoryContainer = chatHistoryRef.current;
      if (!chatHistoryContainer || !chatHistoryContainer.contains(e.target as Node)) {
        // Mouse is outside chat history - don't interfere
        return;
      }

      // The ghost is positioned in layout px under the body UI zoom, while
      // clientX/Y are viewport px (uiScale.ts).  elementFromPoint calls
      // below take viewport px and are left as-is.
      customDragState.ghostElement.style.left = (toLayoutPx(e.clientX) + 10) + 'px';
      customDragState.ghostElement.style.top = (toLayoutPx(e.clientY) + 10) + 'px';

      // Clear all highlighting first
      document.querySelectorAll<HTMLElement>('[data-node-id]').forEach((item) => {
        if (item instanceof HTMLElement) {
          item.style.backgroundColor = '';
          item.style.border = '';
          item.style.boxShadow = '';
        }
      });

      // Remove any existing insertion lines
      document.querySelectorAll('.drop-insertion-line').forEach(line => {
        line.remove();
      });
      // Line is gone — ref will be repopulated below if a new line is drawn
      dropContextRef.current = null;

      // Check for root drop zone hover
      const rootDropZone = document.elementFromPoint(e.clientX, e.clientY)?.closest('[data-root-drop-zone]') as HTMLElement | null;
      if (rootDropZone) {
        rootDropZone.style.borderBottom = '2px solid #1890ff';
        rootDropZone.style.boxShadow = '0 2px 4px rgba(24, 144, 255, 0.3)';
        return; // Don't process tree item highlighting
      }

      // Clear root drop zone styling when not hovering over it
      document.querySelectorAll<HTMLElement>('[data-root-drop-zone]').forEach(el => {
        el.style.borderBottom = '';
        el.style.boxShadow = '';
      });

      // Enhanced drop zone detection with hierarchical insertion
      const elementBelow = document.elementFromPoint(e.clientX, e.clientY);
      const treeItemBelow = elementBelow?.closest('[data-node-id]');
      let targetNodeId: string | undefined = treeItemBelow?.getAttribute('data-node-id') || undefined;

      if (treeItemBelow && treeItemBelow instanceof HTMLElement) {
        const dropTargetText = treeItemBelow.textContent?.trim();

        // Folder detection: folder node IDs are raw UUIDs; conversation IDs start with "conv-"
        const isFolder = targetNodeId ? !targetNodeId.startsWith('conv-') : false;

        const treeContainer = treeItemBelow.closest('.chat-history-tree');
        const rect = treeItemBelow.getBoundingClientRect();
        const itemHeight = rect.height;
        const relativeY = e.clientY - rect.top;

        // Determine insertion position and target
        let insertionType: 'above' | 'below' | 'inside' = 'below';
        const targetLevel = 0;

        // When dragging a conversation over a folder, always show as "inside"
        // since the drop handler treats it as "move into folder" regardless.
        const draggingConversation = customDragState.draggedNodeType === 'conversation';

        if (isFolder && (draggingConversation || (relativeY > itemHeight * 0.3 && relativeY < itemHeight * 0.7))) {
          // Folder target: always "inside" for conversations,
          // center zone "inside" for folder-on-folder reordering
          insertionType = 'inside';
        } else if (relativeY < itemHeight * 0.5) {
          // Top half - insert ABOVE
          insertionType = 'above';
        } else {
          // Bottom half - insert BELOW
          insertionType = 'below';
        }

        // Create insertion line/highlight with proper visual feedback
        const insertionLine = document.createElement('div');
        insertionLine.className = 'drop-insertion-line';

        if (insertionType === 'inside') {
          // Inside folder - show as green highlight
          insertionLine.style.cssText = `
            position: absolute;
            left: ${20 + targetLevel * 15}px;
            right: 10px;
            height: ${itemHeight}px;
            background: rgba(82, 196, 26, 0.15);
            border: 2px dashed #52c41a;
            border-radius: 4px;
            z-index: 999;
            pointer-events: none;
            display: flex;
            align-items: center;
            padding-left: 8px;
            font-size: 12px;
            color: #52c41a;
            font-weight: bold;
          `;
          insertionLine.textContent = '📁 Drop inside folder';
        } else {
          // Above/below - show as insertion line with proper indentation
          insertionLine.style.cssText = `
            position: absolute;
            left: ${20 + targetLevel * 15}px;
            right: 10px;
            height: 2px;
            background: #1890ff;
            z-index: 1000;
            pointer-events: none;
            box-shadow: 0 0 4px rgba(24, 144, 255, 0.5);
          `;
        }

        const containerRect = treeContainer?.getBoundingClientRect();

        if (containerRect) {
                    // The insertion line is an absolute child of the scroll
                    // container, so its `top` is content-relative and must
                    // include scrollTop. Without this the line renders too
                    // high once the list has been scrolled down.
                    const scrollTop = (treeContainer as HTMLElement).scrollTop || 0;
          const lineY = insertionType === 'above' ?
                        rect.top - containerRect.top - 2 + scrollTop :
            insertionType === 'inside' ?
                            rect.top - containerRect.top + scrollTop :
                            rect.bottom - containerRect.top + 2 + scrollTop;

          insertionLine.style.top = lineY + 'px';

          // Add to the tree container
          if (treeContainer instanceof HTMLElement) {
            treeContainer.style.position = 'relative';
            treeContainer.appendChild(insertionLine);
          }
        }

        // Store the insertion context for the drop handler
        insertionLine.setAttribute('data-insertion-type', insertionType);
        insertionLine.setAttribute('data-target-node-id', targetNodeId || '');
        insertionLine.setAttribute('data-target-level', targetLevel.toString());
        insertionLine.setAttribute('data-target-node', dropTargetText || '');
        dropContextRef.current = {
          type: insertionType,
          targetNodeId,
          level: targetLevel,
          target: dropTargetText,
        };
      }
    };

    const handleMouseUp = (e: MouseEvent) => {
      if (dragSettlingRef.current) return;
      if (customDragState.isDragging) {
        // Read from ref, not the DOM. The insertion line may have been
        // removed between the last mousemove and this mouseup (pointer
        // leaving the container, scroll teardown, etc); the ref holds
        // the last valid drop target regardless of DOM state.
        const insertionContext = dropContextRef.current ? {
          type: dropContextRef.current.type,
          targetNodeId: dropContextRef.current.targetNodeId,
          level: String(dropContextRef.current.level),
          target: dropContextRef.current.target,
        } : null;

        console.log('📍 Insertion context captured:', insertionContext);

        // Clear all visual feedback immediately
        document.querySelectorAll<HTMLElement>('[data-node-id]').forEach((item) => {
          if (item instanceof HTMLElement) {
            item.style.backgroundColor = '';
            item.style.border = '';
            item.style.opacity = '1';
            item.style.boxShadow = '';
          }
        });

        // Remove all insertion lines (AFTER reading the context)
        document.querySelectorAll('.drop-insertion-line').forEach(line => {
          line.remove();
        });

        // Remove ghost element BEFORE elementFromPoint so it can't intercept
        if (customDragState.ghostElement) {
          customDragState.ghostElement.remove();
        }
        // Clear root drop zone styling
        document.querySelectorAll<HTMLElement>('[data-root-drop-zone]').forEach(el => {
          el.style.borderBottom = '';
          el.style.boxShadow = '';
        });

        const elementBelow = document.elementFromPoint(e.clientX, e.clientY);
        // Check for root drop zone first
        const rootDropZone = elementBelow?.closest('[data-root-drop-zone]');
        const dropTarget = rootDropZone ? null : elementBelow?.closest('[data-node-id]');
        // No hit is a cancellation, not an implicit move to root. Root
        // moves remain available via the explicit zone or a root-level row.
        if ((!rootDropZone && !dropTarget) ||
            !chatHistoryRef.current?.contains(elementBelow ?? null)) {
          cancelCustomDrag();
          return;
        }

        let targetNodeId: string | undefined;
        let insertionType = insertionContext?.type || 'below'; // Use captured context

        if (dropTarget) {
          targetNodeId = dropTarget.getAttribute('data-node-id') || undefined;
          console.log('🎯 Found exact target nodeId from DOM:', targetNodeId);
        }

        // Root drop zone → move to root level
        if (rootDropZone) {
          targetNodeId = undefined;
          console.log('🎯 Dropped on root drop zone - moving to root level');
        }

        if (dropTarget) {
          console.log('📍 Using captured insertion context:', insertionType);
          console.log('🔍 Target nodeId from data attribute:', targetNodeId);

          // When dragging a CONVERSATION onto a FOLDER row, always treat as
          // "move into folder" regardless of insertion position.
          const targetIsFolder = targetNodeId && !targetNodeId.startsWith('conv-');
          const draggingConversation = customDragState.draggedNodeType === 'conversation';

          if (draggingConversation && targetIsFolder) {
            // Keep targetNodeId as the folder ID — drop INTO the folder
          } else if (insertionType !== 'inside') {
            // For other cases (folder reorder, conv-to-conv), resolve to parent level
            if (targetNodeId?.startsWith('conv-')) {
              const convId = targetNodeId.substring(5);
              const conv = conversationsRef.current.find(c => c.id === convId);
              targetNodeId = conv?.folderId || undefined;
            } else {
              const folder = folders.find(f => f.id === targetNodeId);
              targetNodeId = folder?.parentId || undefined;
            }
          }
        }

        // A valid row may resolve to its root-level parent.
        if (targetNodeId === undefined) {
          console.log('🎯 No specific target found - treating as root level drop');
        }

        console.log('🎯 Final target resolution:', { targetNodeId, draggedId: customDragState.draggedNodeId });
        console.log('🎯 Target folder details:', {
          targetFolder: targetNodeId ? folders.find(f => f.id === targetNodeId) : null,
          exactMatch: true, // Now using exact nodeId match instead of text matching
          insertionContext: insertionContext
        });
        endCustomDrag(targetNodeId ?? undefined, insertionContext || undefined);
      }
    };

    if (customDragState.isDragging) {
      const detach = listenMouseDrag(handleMouseMove, handleMouseUp, cancelCustomDrag);

            // Re-run hit detection when the list scrolls under a stationary
            // pointer. handleMouseMove only reads clientX/clientY and target
            // from the event, so a minimal synthetic event suffices.
            const treeEl = treeContainerRef.current?.querySelector('.chat-history-tree') as HTMLElement | null;
            const handleScroll = () => {
                if (lastMousePos.x < 0) return;
                const target = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
                if (!target) return;
                handleMouseMove({
                    buttons: 1, // synthetic hit-test during an already-owned drag
                    clientX: lastMousePos.x,
                    clientY: lastMousePos.y,
                    target,
                } as unknown as MouseEvent);
            };
            treeEl?.addEventListener('scroll', handleScroll, { passive: true });

      return () => {
        detach();
                treeEl?.removeEventListener('scroll', handleScroll);
        // Backstop: a drop-position line drawn by a stale handler between
        // endCustomDrag's final sweep and this teardown has no other owner,
        // so it would otherwise stay on screen until the next drag.
        document.querySelectorAll<HTMLElement>('.drop-insertion-line')
          .forEach(el => el.remove());
      };
    }
  }, [customDragState, endCustomDrag, cancelCustomDrag, folders, conversations, pinnedFolders]);

  // A component can disappear while a press or drag is still active.
  useEffect(() => () => {
    pendingPressRef.current?.();
    clearDragVisuals();
  }, [clearDragVisuals]);

  // Toggle a folder's pin.  Written to the folder record, which
  // updateFolder saves locally and pushes to the server.
  const togglePinFolder = async (folderId: string) => {
    const folder = folders.find(f => f.id === folderId);
    if (!folder) return;
    const next = !pinnedFolders.has(folderId);
    try {
      await updateFolder({ ...folder, pinned: next });
      if (!next) {
        // A browser-local pin would keep the row pinned after the unpin.
        setLegacyPinnedFolders(prev => {
          if (!prev.has(folderId)) return prev;
          const s = new Set(prev);
          s.delete(folderId);
          return s;
        });
      }
      if (next) message.success('Folder pinned to top'); else message.info('Folder unpinned');
    } catch (error) {
      console.error('Error toggling folder pin:', error);
      message.error('Failed to update pin');
    }
  };

  // Toggle a conversation's pin.  Same path as flags: the unified
  // metadata mutation persists, broadcasts cross-tab and pushes to the
  // server, and state is updated functionally because a stream may commit
  // messages while the mutation is awaited.
  const togglePinConversation = async (nodeId: string) => {
    const conversationId = nodeId.substring(5);
    const conv = conversationsRef.current.find(c => c.id === conversationId);
    const next = !conv?.pinned;
    try {
      const { mutateConversationMeta } = await import('../utils/conversationMutations');
      const result = await mutateConversationMeta(
        conversationId, { pinned: next }, { projectId: currentProject?.id, fallback: conv }
      );
      if (!result.ok) throw result.error;
      setConversations(prev => prev.map(c =>
        c.id === conversationId ? { ...c, pinned: next, _version: result.conversation?._version } : c
      ));
      if (next) message.success('Conversation pinned to top'); else message.info('Conversation unpinned');
    } catch (error) {
      console.error('Error toggling conversation pin:', error);
      message.error('Failed to update pin');
    }
  };

  // Row "Pin to Top" handler for both kinds of row.
  const togglePin = (id: string) => {
    if (id.startsWith('conv-')) void togglePinConversation(id);
    else void togglePinFolder(id);
  };

  // Handle edit actions
  const handleEdit = (id: string) => {
    if (id.startsWith('conv-')) {
      const conversationId = id.substring(5);
      const conversation = conversationsRef.current.find(c => c.id === conversationId);
      if (conversation) {
        setEditValue(conversation.title);
        setEditingId(conversationId);
      }
    } else {
      const folder = folders.find(f => f.id === id);
      if (folder) {
        setEditValue(folder.name);
        setEditingId(folder.id);
      }
    }
  };



  // Handle adding a new chat to a folder
  const handleAddChat = async (folderId: string) => {
    try {
      console.log('Adding new chat to folder:', folderId);

      // Ensure the folder is expanded before creating the chat
      if (!expandedNodes.includes(folderId)) {
        setExpandedNodes(prev => [...prev, folderId]);
      }

      // Also expand any parent folders
      const expandParentFolders = (targetFolderId: string, _depth = 0) => {
        if (_depth > 20) return;
        const folder = folders.find(f => f.id === targetFolderId);
        if (folder?.parentId) {
          const parentId = folder.parentId;
          if (!expandedNodes.includes(parentId)) {
            setExpandedNodes(prev => [...prev, parentId]);
          }
          expandParentFolders(parentId, _depth + 1);
        }
      };
      expandParentFolders(folderId);

      await setCurrentFolderId(folderId);
      setIsLoading(true);
      await startNewChat(folderId);
      setIsLoading(false);
    } catch (error) {
      console.error('Error creating new chat in folder:', error);
      message.error('Failed to create new chat');
      setIsLoading(false);
    }
  };

  // Add the missing handleEditChange function
  const handleEditChange = (value: string) => {
    setEditValue(value);
  };

  // Handle edit submission
  const handleEditSubmit = async (id: string, newValue: string) => {
    if (!newValue.trim()) {
      message.error('Name cannot be empty');
      return;
    }

    if (id.startsWith('conv-')) {
      const conversationId = id.substring(5);
      try {
        // Unified mutation path: hydrates the full record from IDB,
        // bumps _version, persists, broadcasts cross-tab, and pushes to
        // the server immediately (so server-side _version bumps during a
        // chat turn can't revert the rename at the next periodic sync).
        const { mutateConversationMeta } = await import('../utils/conversationMutations');
        const result = await mutateConversationMeta(
          conversationId,
          { title: newValue },
          {
            projectId: currentProject?.id,
            // Brand-new conversations may not be in IDB yet — fall back
            // to the in-memory record only if it isn't a stripped shell.
            fallback: conversationsRef.current.find(
              c => c.id === conversationId && !(c as any)._isShell
            ),
          }
        );
        if (!result.ok) throw result.error;

        // Reflect the rename in sidebar state.  Keep the existing shell
        // entries — only overlay the patched metadata; don't inject the
        // hydrated full record (sidebar state holds shells by design).
        setConversations(conversationsRef.current.map(conv =>
          conv.id === conversationId
            ? { ...conv, title: newValue, _version: result.conversation?._version }
            : conv
        ));
        setEditingId(null);
        setEditValue('');
      } catch (error) {
        console.error('Error saving conversation title:', error);
        message.error('Failed to save conversation title');
      }
    } else {
      try {
        // Find the folder
        const folder = folders.find(f => f.id === id);
        if (!folder) return;

        // Update the folder name
        const updatedFolder = {
          ...folder,
          name: newValue,
          updatedAt: Date.now()
        };

        // Save to database
        await updateFolder(updatedFolder);

        // Clear editing state
        setEditingId(null);
        setEditValue('');

        message.success('Folder renamed successfully');
      } catch (error) {
        console.error('Error saving folder name:', error);
        message.error('Failed to save folder name');
      }
    }
  };

  // Handle delete action
  const handleDelete = (id: string) => {
    handleNodeSelect(null as any, id);
  };

  // Show the conversation Info modal (id, project id, storage statistics)
  const handleShowInfo = (id: string) => {
    setInfoConversationId(id.startsWith('conv-') ? id.substring(5) : id);
  };
  // Handle node selection
  const handleNodeSelect = (event: React.SyntheticEvent, nodeId: string) => {
    if (nodeId.startsWith('conv-')) {
      const conversationId = nodeId.substring(5);

      // If this is a direct click on a conversation (not a delete action)
      if (event !== null) {
        // Load the conversation
        handleConversationClick(conversationId);
        return;
      }

      // This is a delete action (called from handleDelete)
      if (event === null) {
        const performDelete = async () => {
            try {
              console.debug('Deleting conversation:', {
                folderId: conversationsRef.current.find(c => c.id === conversationId)?.folderId,
                id: conversationId,
                currentActive: conversationsRef.current.filter(c => c.isActive).length,
                isCurrentConversation: conversationId === currentConversationId
              });

              // Delete from server first (cross-port sync)
              const projectId = conversationsRef.current.find(c => c.id === conversationId)?.projectId;
              // Track the folder this conversation belonged to so we can touch its timestamp
              const parentFolderId = conversationsRef.current.find(c => c.id === conversationId)?.folderId;
              // Everything this conversation spawned goes with it; the server
              // cascades the same way (spawn_supervisor.delete_tree).
              const removed = new Set<string>([
                conversationId, ...spawnedDescendantIds(conversationsRef.current, conversationId)]);

              if (projectId) {
                const { deleteChat } = await import('../api/conversationSyncApi');
                await deleteChat(projectId, conversationId);
                console.log('📡 Server delete succeeded for', conversationId.substring(0, 8));
              }

              // Remove from IndexedDB entirely so no sync path re-pushes it
              await Promise.all(Array.from(removed).map(id => db.deleteConversation(id)));
              const updatedConversations = conversationsRef.current.filter(
                (conv: any) => !removed.has(conv.id)
              );
              // Apply the filter to React state — without this the sidebar
              // keeps showing the deleted entry until the next sync cycle.
              setConversations(updatedConversations);
              // If the deleted conversation was active, switch to another existing
              // one rather than creating a new one. Do NOT call startNewChat here —
              // its stale conversations closure would write the deleted conversation
              // back to IDB before the deletion save can land.
              if (currentConversationId && removed.has(currentConversationId)) {
                const next = updatedConversations
                  .filter((c: any) => c.isActive !== false)
                  .sort((a: any, b: any) => (b.lastAccessedAt || 0) - (a.lastAccessedAt || 0));
                if (next.length > 0) {
                  await loadConversation(next[0].id);
                } else {
                  setCurrentConversationId('');
                }
              }

              message.success(removed.size > 1 ? `Conversation and ${removed.size - 1} child conversation(s) deleted` : 'Conversation deleted');

              // Update the parent folder's updatedAt so it sorts correctly
              if (parentFolderId) {
                const parentFolder = folders.find(f => f.id === parentFolderId);
                if (parentFolder) {
                  await updateFolder({
                    ...parentFolder,
                    updatedAt: Date.now(),
                  });
                }
              }
            } catch (error) {
              console.error('Error deleting conversation:', error);
              message.error('Failed to delete conversation');
            }
        };

        // An empty conversation (no messages yet) has nothing to lose —
        // delete it immediately without asking for confirmation, mirroring
        // the empty-folder fast path below.
        const targetConversation = conversationsRef.current.find(c => c.id === conversationId);
        const isEmptyConversation = !targetConversation?.messages || targetConversation.messages.length === 0;
        const cascadeCount = spawnedDescendantIds(conversationsRef.current, conversationId).length;

        if (isEmptyConversation && cascadeCount === 0) {
          performDelete();
        } else {
          Modal.confirm({
            title: 'Delete Conversation',
            content: cascadeCount > 0 ? `Delete this conversation and the ${cascadeCount} conversation(s) it spawned? This cannot be undone.` : 'Are you sure you want to delete this conversation?',
            onOk: performDelete
          });
        }
      }
    } else if (nodeId && event !== null) {
      // This is a folder selection (not a delete action)
      // If this is a direct click on a folder
      // Set the current folder
      setCurrentFolderId(nodeId);
      return;
    }

    // Find the folder
    const folder = folders.find(f => f.id === nodeId);
    if (!folder) return;

    // Count conversations in this folder
    const conversationsInFolder = conversationsRef.current.filter(c => c.folderId === nodeId && c.isActive !== false);
    const isEmpty = conversationsInFolder.length === 0;

    // If folder is empty, delete without confirmation
    if (isEmpty) {
      deleteFolder(nodeId)
        .then(() => {
          message.success('Folder deleted');
        })
        .catch(error => {
          message.error('Failed to delete folder');
        });
      return;
    }

    // Otherwise, ask for confirmation
    Modal.confirm({
      title: 'Delete Folder',
      content: `Are you sure you want to delete this folder? All ${conversationsInFolder.length} conversation(s) within the folder will also be deleted.`,
      onOk: async () => {
        try {
          // Collect this folder and all descendant folder IDs
          const allFolderIds = new Set<string>();
          const collectFolderIds = (folderId: string) => {
            allFolderIds.add(folderId);
            folders
              .filter(f => f.parentId === folderId)
              .forEach(child => collectFolderIds(child.id));
          };
          collectFolderIds(nodeId);

          // Remove all conversations belonging to these folders
          const updatedConversations = conversationsRef.current.filter(
            c => !c.folderId || !allFolderIds.has(c.folderId)
          );
          const toDelete = conversationsRef.current.filter(c => c.folderId && allFolderIds.has(c.folderId));
          await Promise.all(toDelete.map(c => db.deleteConversation(c.id)));
          setConversations(updatedConversations);

          await deleteFolder(nodeId);
          message.success('Folder deleted successfully');
        } catch (error) {
          message.error('Failed to delete folder');
        }
      }
    });
  };

  // Handle forking a conversation
  const handleForkConversation = async (conversationId: string) => {
    // Delegates to ChatContext.forkConversation, which handles:
    // - shell hydration from IDB
    // - optimistic state update + navigation
    // - IDB persist with rollback on failure
    // - dirty-tracking for server dual-write
    // - projectSync broadcast to sibling tabs
    await forkConversation(conversationId);
  };

  // Hand off: open the drawer (draft review / edit / commit).  The drawer
  // owns the commit and the shell insert; see HandoffDrawer.  It is mounted
  // by HandoffDrawerHost (App), not here: this component only exists once
  // the sidebar's Chats tab has been opened.
  const handleHandoffConversation = (id: string) => {
    dispatchHandoffOpen(id.startsWith('conv-') ? id.substring(5) : id);
  };

  // Handle compressing a conversation (placeholder)
  const handleCompressConversation = (conversationId: string) => {
    if (conversationId.startsWith('conv-')) {
      conversationId = conversationId.substring(5);
    }

    message.info('Conversation compression is not yet implemented');
  };

  // Handle exporting a conversation
  const handleExportConversation = (conversationId: string) => {
    if (conversationId.startsWith('conv-')) {
      conversationId = conversationId.substring(5);
    }

    console.log('Opening export modal for conversation:', conversationId);
    setExportConversationId(conversationId);
    setShowExportModal(true);
  };

  // Handle configuring a folder
  const handleConfigureFolder = (folderId: string) => showFolderConfigDialog(folderId);

  // Handle swarm recovery panel
  const handleSwarmRecovery = useCallback((folderId: string) => {
    setSwarmRecoveryFolderId(folderId);
    setShowSwarmRecovery(true);
  }, []);

  // Delegate-level recovery actions (retry / skip) directly from context menu
  const handleDelegateRetry = useCallback(async (nodeId: string) => {
    const convId = nodeId.startsWith('conv-') ? nodeId.substring(5) : nodeId;
    const conv = conversationsRef.current.find(c => c.id === convId);
    if (!conv?.delegateMeta) return;

    const delegateId = conv.delegateMeta.delegate_id;
    const groupId = conv.folderId;
    const projectId = currentProject?.id;
    if (!delegateId || !groupId || !projectId) {
      message.error('Missing delegate or project information');
      return;
    }

    try {
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      const projectPath = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
      if (projectPath) headers['X-Project-Root'] = projectPath;

      const res = await fetch(
        `/api/v1/projects/${projectId}/groups/${groupId}/retry-delegate`,
        { method: 'POST', headers, body: JSON.stringify({ delegate_id: delegateId }) }
      );
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
        throw new Error(err.detail || `Retry failed: ${res.status}`);
      }
      message.success(`🔄 Retrying "${conv.title.replace(/^[\p{Emoji_Presentation}\p{Extended_Pictographic}]\s*/u, '')}"`);
    } catch (err: any) {
      message.error(`Retry failed: ${err.message}`);
    }
  }, [conversations, currentProject?.id]);

  const handleDelegateSkip = useCallback(async (nodeId: string) => {
    const convId = nodeId.startsWith('conv-') ? nodeId.substring(5) : nodeId;
    const conv = conversationsRef.current.find(c => c.id === convId);
    if (!conv?.delegateMeta) return;

    const delegateId = conv.delegateMeta.delegate_id;
    const delegateName = conv.title.replace(/^[\p{Emoji_Presentation}\p{Extended_Pictographic}]\s*/u, '');
    const groupId = conv.folderId;
    const projectId = currentProject?.id;
    if (!delegateId || !groupId || !projectId) {
      message.error('Missing delegate or project information');
      return;
    }

    Modal.confirm({
      title: 'Skip delegate?',
      content: (
        <div>
          <p>Creates a stub crystal for <strong>{delegateName}</strong> so downstream delegates can proceed.</p>
          <p style={{ color: '#faad14' }}>The delegate's work will be marked as incomplete.</p>
        </div>
      ),
      okText: 'Skip & Unblock',
      onOk: async () => {
        try {
          const headers: Record<string, string> = { 'Content-Type': 'application/json' };
          const projectPath = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
          if (projectPath) headers['X-Project-Root'] = projectPath;

          const res = await fetch(
            `/api/v1/projects/${projectId}/groups/${groupId}/promote-stub`,
            { method: 'POST', headers, body: JSON.stringify({ delegate_id: delegateId }) }
          );
          if (!res.ok) {
            const err = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
            throw new Error(err.detail || `Skip failed: ${res.status}`);
          }
          message.success(`⏭️ Skipped "${delegateName}" — downstream unblocked`);
        } catch (err: any) {
          message.error(`Skip failed: ${err.message}`);
        }
      },
    });
  }, [conversations, currentProject?.id]);

  const swarmRecoveryFolder = swarmRecoveryFolderId ? folders.find(f => f.id === swarmRecoveryFolderId) : null;

  // Handle creating a subfolder
  // Shared by the row context menu and the toolbar "New folder" button.  A
  // null parent creates at the root.
  const handleCreateSubfolder = async (parentFolderId: string | null) => {
    try {
      // Create a new subfolder with default name and settings
      const createdFolderId = await createFolder('New Folder', parentFolderId);
      const newFolderId = String(createdFolderId);

      // Tell the scroll effect to focus on the new folder instead of the active conversation
      scrollToNodeIdRef.current = newFolderId;

      // Ensure parent folder is expanded to show the new subfolder.  Without
      // this a collapsed parent swallows the new child with no visible change.
      setExpandedNodes(prev => withParentExpanded(prev.map(String), parentFolderId));

      message.success('New folder created successfully');

      // start editing the folder name immediately
      if (newFolderId) {
        setTimeout(() => {
          setEditingId(newFolderId);
          setEditValue('New Folder');
        }, 100);
      }
    } catch (error) {
      console.error('Error creating subfolder:', error);
      message.error('Failed to create subfolder');
    }
  };

  // Handle conversation click
  const handleConversationClick = useCallback(async (conversationId: string) => {
    try {
      setIsLoading(true);
      // Only load if it's a different conversation (or not already loading)
      if (conversationId !== highlightedConversationId) {
        console.log('Loading conversation:', conversationId);
        await loadConversation(conversationId);
      }
    } catch (error) {
      message.error('Failed to load conversation');
    } finally {
      setIsLoading(false);
    }
  }, [highlightedConversationId, loadConversation]);

  // Export/import functionality

  // Handle exporting conversations
  const handleExportConversations = async () => {
    try {
      const data = await db.exportConversations();
      const blob = new Blob([data], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `ziya-conversations-${new Date().toISOString()}.json`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      message.success('Conversations exported successfully');
    } catch (error) {
      message.error('Failed to export conversations');
    }
  };

  // Handle importing conversations
  const handleImportConversations = () => {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.json';
    input.onchange = async (e) => {
      const file = (e.target as HTMLInputElement).files?.[0];
      if (!file) return;

      try {
        const reader = new FileReader();
        reader.onload = async (e) => {
          message.destroy(); // Clear any existing messages
          const content = e.target?.result as string;

          let parsedContent: any;
          try {
            parsedContent = JSON.parse(content);
          } catch (parseErr) {
            message.error('Invalid JSON file');
            return;
          }

          // Extract conversations list from either format
          const importedConversations: any[] = Array.isArray(parsedContent)
            ? parsedContent
            : (parsedContent?.conversations || []);
          const importedFolders: any[] = Array.isArray(parsedContent)
            ? []
            : (parsedContent?.folders || []);

          if (importedConversations.length === 0) {
            message.warning('No conversations found in file');
            return;
          }

          // Pre-flight: check how many are actually new (not already in DB)
          const existingConversations = await db.getConversations();
          const existingIds = new Set(existingConversations.map(c => c.id));
          const newCount = importedConversations.filter(c => c.id && !existingIds.has(c.id)).length;

          if (newCount === 0) {
            message.info('All conversations in this file already exist — nothing to import');
            return;
          }

          // Create the import root folder (named after the file).
          // Only created after we've confirmed there's something to import.
          const folderName = file.name.replace(/\.json$/i, '');
          let importFolderId: string;
          try {
            importFolderId = await createFolder(folderName, null);
          } catch (folderErr) {
            console.error('Failed to create import folder:', folderErr);
            message.error('Failed to create import folder — import aborted');
            return;
          }

          message.loading(`Importing ${newCount} conversation(s)...`, 0);

          try {
            await db.importConversations(content, importFolderId);

            const newConversations = await db.getConversations();
            const newFolders = await db.getFolders();
            setConversations(newConversations);
            setFolders(newFolders);

            // Expand the new import folder so the user sees the result
            setExpandedNodes(prev => prev.includes(importFolderId) ? prev : [...prev, importFolderId]);

            message.destroy();
            let successMsg = `Imported ${newCount} conversation(s) into "${folderName}"`;
            if (importedFolders.length > 0) {
              successMsg += ` with ${importedFolders.length} folder(s) preserved`;
            }
            message.success(successMsg);
          } catch (importErr) {
            console.error('Import failed:', importErr);
            message.destroy();
            message.error('Import failed — see console for details');
            // Clean up the empty import folder on failure
            try { await deleteFolder(importFolderId); } catch (_) { /* best effort */ }
          }
        };
        reader.readAsText(file);
      } catch (error) {
        message.destroy();
        message.error('Failed to read import file');
      }
    };
    input.click();
  };
  // Build tree data from folders and conversations
  // Stability refs to prevent unnecessary rebuilds
  const lastTreeDataInputsRef = useRef<number>(0);
  const lastSortHashRef = useRef<number>(0);
  const lastTreeDataRef = useRef<any[]>([]);
  // Project-id sentinel: every cached tree belongs to exactly one project.
  // When currentProject.id changes, all tree-build caches must be invalidated
  // before any reuse check runs — otherwise the previous project's tree can
  // be rendered for the new project (root cause of the "ghost folders" class).
  const lastCacheProjectIdRef = useRef<string | undefined>(undefined);
  // Refs for sort-only fast path: reuse structure, only re-sort
  const lastAnchoredIdsRef = useRef<Set<string>>(new Set());
  const lastFolderMapRef = useRef<Map<string, any>>(new Map());
  const lastTaskPlanBoostRef = useRef<Map<string, number>>(new Map());

  const treeDataRaw = useMemo(() => {
    // PRE-RENDER CHECKPOINT: Write to localStorage BEFORE the expensive
    // tree build so we can diagnose stack overflows that kill the JS engine
    // before any error handler can fire.
    try {
      localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
        timestamp: new Date().toISOString(),
        conversationCount: conversationsRef.current.length,
        folderCount: folders.length,
        phase: 'start',
      }));
    } catch {}

    // PRE-RENDER CHECKPOINT: Write to localStorage BEFORE the expensive
    // tree build so we can diagnose stack overflows that kill the JS engine
    // before any error handler can fire.
    try {
      localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
        timestamp: new Date().toISOString(),
        conversationCount: conversationsRef.current.length,
        folderCount: folders.length,
        phase: 'start',
      }));
    } catch {}

    // Project-scoped cache invalidation.  Run BEFORE every cache-reuse check
    // (including the isProjectSwitching early-return) so a stale tree from
    // a previous project can never be returned for the current one.
    const activeProjectId = currentProject?.id;
    if (lastCacheProjectIdRef.current !== activeProjectId) {
      console.debug('[TREE-CACHE-PROJECT-CHANGE]', {
        from: lastCacheProjectIdRef.current?.substring(0, 8) ?? 'none',
        to: activeProjectId?.substring(0, 8) ?? 'none',
      });
      lastTreeDataInputsRef.current = 0;
      lastSortHashRef.current = 0;
      lastTreeDataRef.current = [];
      lastCacheProjectIdRef.current = activeProjectId;
    }

    // During project switch, conversation/folder arrays are transitional
    // (mix of old + new project data). Return cached tree to avoid
    // rendering a broken hierarchy that flashes nonsensical state.
    if (isProjectSwitching) return lastTreeDataRef.current;

    // Filter null/undefined entries that can slip in from corrupt IDB data
    // or cross-tab sync races.  A single null entry in the forEach causes
    // a TypeError that kills the React tree (useMemo runs during render,
    // errors propagate above all error boundaries).
    const safeFolders = folders.filter(Boolean);
    const safeConversations = conversationsRef.current.filter(Boolean);

    // Guard against building a tree before folders have synced. If we have
    // conversations but zero folders, the server/IDB load is still in flight:
    // a full rebuild now would produce a conversations-only tree that would
    // then match the structural hash on every subsequent render and freeze.
    // Return whatever prior tree we had (or empty) WITHOUT updating cache refs,
    // so the next render — once folders arrive — rebuilds normally.
    if (safeFolders.length === 0 && safeConversations.length > 0) {
      // However, if the cached tree was built for a different project
      // (e.g. after switching to an unrooted project that legitimately has
      // zero folders), the cache is stale and returning it would permanently
      // hide the new project's conversations. Detect staleness by checking
      // whether any cached conversation id is still present in the current
      // conversations array — if none overlap, invalidate and fall through
      // to a full rebuild.
      //
      // Three reasons to invalidate this cache:
      //   1. Cross-project switch (zero overlap with cached IDs).
      //   2. Set grew: server sync added conversations that weren't in the
      //      preload commit.  This is the normal path on first visit to a
      //      folder-less project — preload writes the cache from globals only,
      //      then server adds the project's locals.  Without invalidation here
      //      the locals never appear in the sidebar.
      //   3. Set shrank or membership shifted (deletion, rare but defensive).
      // When cached IDs and current IDs are equal as sets, the cache is for
      // THIS folder-less project and the decision falls through to the
      // two-level hash below.  It used to be returned here outright, which
      // judged reuse on membership alone: a rename (or a flag, folder move,
      // or any other hashed field) changes no ids, so the cached tree, with
      // the old node.name, was returned on every render — React state held
      // the new title (re-opening the editor showed it) while the row kept
      // the old one, for every conversation in a project with no folders.
      const currentConvIds = new Set(safeConversations.map(c => c.id));
      const cachedConvIds = new Set<string>();
      let cachedFolderCount = 0;
      const collect = (nodes: any[], _d = 0): void => {
        if (_d > 20) return;
        for (const n of nodes) {
          if (n.conversation?.id) cachedConvIds.add(n.conversation.id);
          if (n.folder) cachedFolderCount++;
          if (n.children) collect(n.children, _d + 1);
        }
      };
      collect(lastTreeDataRef.current);
      const sameSize = cachedConvIds.size === currentConvIds.size;
      const isSubset = sameSize && [...currentConvIds].every(id => cachedConvIds.has(id));
      // Folder-count guard: if the current input has zero folders but the
      // cached tree contains folder nodes, the cache belongs to a previous
      // project (whose folders haven't been cleared from state yet on this
      // render path, but ARE absent from the inputs we were just handed).
      // Reusing it would render the previous project's folder hierarchy
      // permanently — the "open new project shows hundreds of stale folders
      // and swarm containers" symptom.  Only reuse when the cached tree's
      // folder population also matches the current input (zero == zero).
      const cacheIsForThisSet =
        lastTreeDataRef.current.length > 0
        && sameSize
        && isSubset
        && cachedFolderCount === 0;
      if (!cacheIsForThisSet) {
        console.debug('[TREE-CACHE-INVALIDATE]', { cached: cachedConvIds.size, current: currentConvIds.size, sameSize, isSubset, cachedFolderCount });
        // Cache is empty or belongs to a different project → invalidate and rebuild
        lastTreeDataInputsRef.current = 0;
        lastSortHashRef.current = 0;
        lastTreeDataRef.current = [];
      }
    }

    // Two-level hash: structural (folder/conversation identity) vs sort
    // (activity times that only affect display order).  When only sort
    // Guard against a cached tree that was built with incomplete inputs.
    // If a previous render ran the full-rebuild path while folders were
    // still mid-sync (e.g. folders=0 on first paint, or a transitional
    // SERVER_SYNC state), that build produced a tree missing folder nodes.
    // The result then gets frozen: structural hash matches on every
    // subsequent render and the fast-exit keeps returning the stale tree.
    // Detect the discrepancy (fewer folder nodes cached than inputs
    // currently provide) and invalidate so fast-exit and sort-only fall
    // through to a full rebuild on this render.
    if (lastTreeDataRef.current.length > 0 && safeFolders.length > 0) {
      let cachedFolderCount = 0;
      const countFolders = (nodes: any[], _d = 0): void => {
        if (_d > 20) return;
        for (const n of nodes) {
          if (n.folder) cachedFolderCount++;
          if (n.children) countFolders(n.children, _d + 1);
        }
      };
      countFolders(lastTreeDataRef.current);
      if (cachedFolderCount < safeFolders.length) {
        lastTreeDataInputsRef.current = 0;
        lastSortHashRef.current = 0;
        lastTreeDataRef.current = [];
      }
    }
    // fields change we skip the expensive tree assembly and only re-sort.
    // Structural hash: identity, titles, folder placement, delegate status,
    // badge state (beads, flags, …).  Extracted to utils/chatTreeHash.ts so
    // the "field omitted from the hash" bug class is unit-testable — a field
    // that drives a row badge but is missing here leaves the cache valid and
    // the row renders stale until an unrelated rebuild (the flags bug).
    const structuralHash = computeStructuralHash(safeFolders, safeConversations);

    // Sort hash: activity times and pin state that only affect ordering
    const oh = fnv1a();
    // lastActiveAt is read by the sort comparator and the recency filter;
    // omitting it let a sync that corrected it leave the cached node holding
    // the stale conversation object (a fork vanished from the 24h/7d view
    // until an unrelated structural rebuild).
    // createdAt likewise: the custom range's "first activity" and
    // "lifetime" read it, and the sync merge fills it in after the row is
    // first cached.
    safeConversations.forEach(c => { oh.add(String(c.lastAccessedAt || 0)); oh.add(String((c as any).lastActiveAt || 0)); oh.add(String((c as any).createdAt || 0)); });
    pinnedFolders.forEach(id => oh.add(id));
    pinnedConversations.forEach(id => oh.add('pinconv:' + id));
    // Active-processing membership (streaming / running task cards) is an
    // ordering input: active conversations sort above idle ones, so a
    // stream/task starting or stopping must invalidate the cached order
    // and trigger a re-sort even when timestamps haven't changed.
    const activeConvIds = new Set<string>();
    streamingConversations.forEach(id => activeConvIds.add(id));
    runningTaskConversations.forEach(id => activeConvIds.add(id));
    // Task-status membership is an ordering input for the same reason the
    // other two are: a gear cluster appears, changes status, or gains a
    // count without any timestamp moving, so omitting it leaves the cached
    // sort order — and therefore the rendered list — stale.  The run
    // statuses are part of the key, not just the ids: a conversation whose
    // only run went running -> held must invalidate the order even though
    // its membership did not change.
    conversationTaskBindings.forEach((arr, id) => {
      activeConvIds.add(id + ':' + arr.map(x => x.run_status ?? '').sort().join(','));
    });
    // Same reasoning for the project-wide index: a run finishing in a
    // conversation the user is not looking at changes that row's gears
    // without touching any timestamp, so the cached order has to be
    // invalidated or the row keeps its old indicator.  Statuses AND counts
    // are in the key, since "2 done" -> "3 done" is a visible change.
    Object.entries(runStatusIndex.conversations).forEach(([id, counts]) => {
      const sig = Object.keys(counts).sort().map(s => `${s}=${counts[s]}`).join(',');
      activeConvIds.add('idx:' + id + ':' + sig);
    });
    // Jobs likewise, plus the seen mark: a finished job clearing on visit
    // is a visible change with no timestamp behind it.
    Object.entries(runStatusIndex.jobs ?? {}).forEach(([id, jobs]) => {
      activeConvIds.add('job:' + id + ':' + jobsSignature(jobs) + ':' + (jobsSeen[id] ?? 0));
    });
    Array.from(activeConvIds).sort().forEach(id => oh.add('act:' + id));
    const sortHash = oh.value();

    // Fast exit: nothing changed at all
    if (structuralHash === lastTreeDataInputsRef.current
      && sortHash === lastSortHashRef.current
      && lastTreeDataRef.current.length > 0) {
      return lastTreeDataRef.current;
    }

    // ── Sort-only fast path ─────────────────────────────────────────
    // Structure unchanged but activity times shifted → reuse tree
    // structure, just update activity times and re-sort in place.
    if (structuralHash === lastTreeDataInputsRef.current
      && lastTreeDataRef.current.length > 0) {
      try {
        localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
          timestamp: new Date().toISOString(), phase: 'sort-only-start',
          conversationCount: conversationsRef.current.length, folderCount: folders.length,
        }));
      } catch {}
      try {
        localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
          timestamp: new Date().toISOString(), phase: 'sort-only-start',
          conversationCount: conversationsRef.current.length, folderCount: folders.length,
        }));
      } catch {}
      const convMap = new Map(conversationsRef.current.map(c => [c.id, c]));
      const anchoredFolderIds = lastAnchoredIdsRef.current;
      const folderMap = lastFolderMapRef.current;

      // Shallow-copy each node so we never mutate the previous render's
      // tree.  Mutating in place violates React's immutability contract
      // and causes inconsistent renders during concurrent updates
      // (e.g. streaming + SERVER_SYNC firing in the same frame).
      const cloneNode = (node: any, _depth = 0): any => {
        if (_depth > 30) return { ...node, children: [], conversationCount: 0 };

        // Check if the conversation reference actually changed
        let conversationChanged = false;
        if (node.conversation) {
          const fresh = convMap.get(node.conversation.id);
          if (fresh && fresh !== node.conversation) {
            conversationChanged = true;
          }
        }

        // Recurse into children first to see if any changed
        let newChildren = node.children;
        if (node.children) {
          newChildren = node.children.map((c: any) => cloneNode(c, _depth + 1));
        }
        const childrenChanged = newChildren !== node.children &&
          newChildren.some((c: any, i: number) => c !== node.children[i]);

        // Recompute folder activity time if this is a folder with children
        let newActivityTime = node.lastActivityTime;
        let activityChanged = false;
        if (node.folder && newChildren) {
          let maxTime = 0;
          for (const child of newChildren) {
            const t = childActivityTime(child);
            if (t > maxTime) maxTime = t;
          }
          if (maxTime !== node.lastActivityTime) {
            newActivityTime = maxTime;
            activityChanged = true;
          }
        }

        const pinChanged = node.folder && (pinnedFolders.has(node.id) !== node.isPinned);

        // Recompute active-descendant status.  Streaming/task-running
        // membership is external to node identity — a conversation node's
        // reference doesn't change when it starts/stops streaming — so this
        // must be recomputed unconditionally on every folder clone rather
        // than gated behind conversationChanged/childrenChanged, otherwise a
        // stream starting inside an already-built subtree would never float
        // its containing folder.
        // A conversation with children takes the same roll-up, so a parent
        // whose spawned child or grandchild is running rises with it
        // (utils/chatTreeActivity).  Children were cloned first, so their
        // fields are current.
        const convParent = !node.folder && !node.taskPlan && !!node.conversation && !!newChildren?.length;
        let newHasActiveDescendant = false;
        if ((node.folder || convParent) && newChildren) {
          newHasActiveDescendant = newChildren.some((c: any) => childIsActive(c, activeConvIds));
        }
        const activeDescendantChanged = (node.folder || convParent)
          && newHasActiveDescendant !== !!node.hasActiveDescendant;
        const newDescendantTime = convParent
          ? conversationRollup(newChildren, activeConvIds).time : node.descendantActivityTime;
        const descendantTimeChanged = convParent && newDescendantTime !== node.descendantActivityTime;

        // If nothing changed, reuse the original node reference
        if (!conversationChanged && !childrenChanged && !activityChanged && !pinChanged && !activeDescendantChanged
          && !descendantTimeChanged) {
          return node;
        }

        // Something changed — create a shallow copy with only the changed fields
        const copy = { ...node };
        if (conversationChanged) {
          copy.conversation = convMap.get(node.conversation.id);
        }
        if (childrenChanged) {
          copy.children = newChildren;
        }
        if (activityChanged) {
          copy.lastActivityTime = newActivityTime;
        }
        if (pinChanged) {
          copy.isPinned = pinnedFolders.has(node.id);
        }
        if (activeDescendantChanged) {
          copy.hasActiveDescendant = newHasActiveDescendant;
        }
        if (descendantTimeChanged) {
          copy.descendantActivityTime = newDescendantTime;
        }
        return copy;
      };
      // Not .map(cloneNode): map passes the index as the second argument,
      // which cloneNode reads as _depth, so every top-level node past
      // index 30 came back with its children emptied.
      const tree = lastTreeDataRef.current.map((n: any) => cloneNode(n));
      try {
        localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
          timestamp: new Date().toISOString(), phase: 'sort-only-cloned',
          treeLength: tree.length,
        }));
      } catch {}

      // Rebuild taskPlanBoost from refreshed data
      const taskPlanBoost = new Map<string, number>();
      for (const fid of anchoredFolderIds) {
        const origFn = folderMap.get(fid);
        const srcId = origFn?.taskPlan?.source_conversation_id;
        if (!srcId) continue;
        // Find the cloned version in the new tree for accurate activity time
        const findNode = (items: any[], _depth = 0): any => {
          if (_depth > 30) return null;
          for (const n of items) {
            if (n.id === fid) return n;
            if (n.children) { const f = findNode(n.children, _depth + 1); if (f) return f; }
          }
          return null;
        };
        const clonedFn = findNode(tree);
        const activity = clonedFn?.lastActivityTime || origFn?.lastActivityTime || 0;
        if (activity > (taskPlanBoost.get(srcId) || 0)) {
          taskPlanBoost.set(srcId, activity);
        }
      }
      lastTaskPlanBoostRef.current = taskPlanBoost;

      // Sort the cloned arrays (safe — we own these copies)
      const resortRecursive = (nodes: any[], _d = 0): any[] => {
        if (_d > 20) return nodes;
        nodes.sort((a, b) => sortComparator(a, b, taskPlanBoost, activeConvIds, pinnedConversations));
        nodes.forEach(n => { if (n.children?.length) n.children = resortRecursive(n.children, _d + 1); });
        return nodes;
      };
      resortRecursive(tree);
      regroupHandoffChains(tree);

      // Re-anchor TaskPlan folders after sort
      if (anchoredFolderIds.size > 0) {
        const reanchor = (items: any[], _d = 0) => {
          if (_d > 20) return;
          for (const fid of anchoredFolderIds) {
            const origFn = folderMap.get(fid);
            const srcId = origFn?.taskPlan?.source_conversation_id;
            if (!srcId) continue;
            const srcIdx = chainAnchorIndex(items, `conv-${srcId}`);
            const curIdx = items.findIndex(n => n.id === fid);
            if (srcIdx !== -1 && curIdx !== -1 && curIdx !== srcIdx + 1) {
              const [moved] = items.splice(curIdx, 1);
              const ns = chainAnchorIndex(items, `conv-${srcId}`);
              items.splice(ns + 1, 0, moved);
            }
          }
          for (const item of items) { if (item.children?.length) reanchor(item.children, _d + 1); }
        };
        reanchor(tree);
      }

      lastSortHashRef.current = sortHash;
      lastTreeDataRef.current = tree;
      return tree;
    }

    // ── Full rebuild ────────────────────────────────────────────────
    const folderMap = new Map();
    safeFolders.forEach(folder => {
      folderMap.set(folder.id, {
        id: folder.id,
        name: folder.name,
        children: [], // Initialize for sub-folders and conversations
        folder: folder, // Keep the original folder object
        conversationCount: 0,
        taskPlan: folder.taskPlan || null,
        isPinned: pinnedFolders.has(folder.id),
        lastActivityTime: 0, // Will be calculated from conversations
        createdAt: folder.createdAt || 0 // Use creation time as fallback
      });
    });

    // Add conversations to their respective folders in the map
    const activeConversations = safeConversations.filter(conv => conv.isActive !== false);
    // Handoff chain ordinals (1/3 ⇢, ⛓ 2/3 …) — every segment stays a row;
    // this only labels the order.  See design/conversation-handoff.md.
    const segmentOrdinals = handoffSegmentOrdinals(activeConversations as any);
    const chainInfo = handoffChainInfo(activeConversations as any, segmentOrdinals);

    // Map conv.id → tree node, for reparenting TaskPlan folders under source conversation
    const convNodeMap = new Map<string, any>();

    // Consistency check on the selected conversation.  Two distinct states:
    //  - Present but isActive === false: genuinely inconsistent (the user is
    //    looking at a soft-deleted chat).  Error, once per id.
    //  - Absent entirely: expected, not corruption.  ChatContext mints a bare
    //    id for an empty project and only creates the Conversation object on
    //    the first message; the id is also legitimately absent while a
    //    project-switch preload or server sync is still landing.  Logging this
    //    as HISTORY_CORRUPTION on every render buried real signals.
    if (currentConversationId && !activeConversations.some(c => c.id === currentConversationId)) {
      const record = safeConversations.find(c => c.id === currentConversationId);
      if (record) {
        if (!reportedInactiveCurrentIds.has(currentConversationId)) {
          reportedInactiveCurrentIds.add(currentConversationId);
          console.error('🚨 HISTORY_CORRUPTION: Current conversation is present but inactive:', currentConversationId, record);
        }
      } else if (!reportedMissingCurrentIds.has(currentConversationId)) {
        reportedMissingCurrentIds.add(currentConversationId);
        console.debug('📝 Current conversation not yet in list (blank chat or load in flight):', currentConversationId);
      }
    } else if (currentConversationId) {
      reportedMissingCurrentIds.delete(currentConversationId);
      reportedInactiveCurrentIds.delete(currentConversationId);
    }

    activeConversations.forEach(conv => {
      if (conv.folderId && folderMap.has(conv.folderId)) {
        const folderNode = folderMap.get(conv.folderId);
        const convNode = {
          id: `conv-${conv.id}`,
          name: conv.title || 'Untitled',
          conversation: conv,
          delegateMeta: conv.delegateMeta || null,
          children: [] as any[],  // May hold TaskPlan folders spawned from this conversation
        };
        folderNode.children.push(convNode);
        convNodeMap.set(conv.id, convNode);
        (convNode as any).handoffOrdinal = segmentOrdinals.get(conv.id);
        folderNode.conversationCount++;

        // Only update folder's lastActivityTime if conversation has actual activity
        // Use lastAccessedAt only if it's greater than 0 (indicating actual access)
        const convActivityTime = conv.lastAccessedAt || 0;
        if (convActivityTime > 0 && convActivityTime > folderNode.lastActivityTime) {
          folderNode.lastActivityTime = convActivityTime;
        }
      }

    });

    // The nodes in folderMap now contain their conversation children
    const rootItems: any[] = [];
    safeFolders.forEach(folder => {
      const node = folderMap.get(folder.id); // Get the node (which now includes conversation children)
      // Detect ancestor cycles: walk up the parentId chain and ensure
      // we never revisit a folder.  Mutual cycles like A→B→A would
      // cause circular children references that crash cloneNode.
      let hasCycle = false;
      if (folder.parentId && folder.parentId !== folder.id) {
        const visited = new Set<string>([folder.id]);
        let cur: string | null | undefined = folder.parentId;
        while (cur) {
          if (visited.has(cur)) { hasCycle = true; break; }
          visited.add(cur);
          const ancestor = folders.find(f => f.id === cur);
          cur = ancestor?.parentId;
        }
        if (hasCycle) {
          console.error(`🔄 CYCLE: Folder "${folder.name}" (${folder.id}) → parent ${folder.parentId} creates a cycle. Placing at root.`);
        }
      }
      if (!hasCycle && folder.parentId && folder.parentId !== folder.id && folderMap.has(folder.parentId)) {
        const parentNode = folderMap.get(folder.parentId);
        // Ensure parentNode.children is initialized
        if (!parentNode.children) parentNode.children = [];
        parentNode.children.push(node); // Add this folder (with its conv children) to its parent
      } else {
        rootItems.push(node);
      }
    });

    // Add conversations that are not in any folder (or whose folder is missing from
    // the current view, e.g. a globally-shared conv whose folder isn't shared) to root
    activeConversations.forEach(conv => {
      if (!conv.folderId || !folderMap.has(conv.folderId)) {
        // Delegate conversations belong in their swarm folder. If the folder
        // hasn't synced yet, hide them rather than showing orphaned "New
        // Conversation" entries at root that vanish when clicked.
        if (conv.delegateMeta && conv.folderId) return;

        const convNode = {
          id: `conv-${conv.id}`,
          name: conv.title || 'Untitled',
          conversation: conv,
          delegateMeta: conv.delegateMeta || null,
          children: [] as any[],
        };
        rootItems.push(convNode);
        convNodeMap.set(conv.id, convNode);
        (convNode as any).handoffOrdinal = segmentOrdinals.get(conv.id);
      }
    });

    // Anchor TaskPlan folders as siblings immediately after their source
    // conversation.  MUI TreeView can't expand conversation nodes, so we
    // place swarm folders adjacent to their parent chat instead.
    const anchoredFolderIds = new Set<string>();
    // Remove a node from anywhere in the tree (cross-level).
    const removeNodeFromTree = (tree: any[], node: any, _depth = 0): boolean => {
      if (_depth > 20) return false;
      const idx = tree.indexOf(node);
      if (idx !== -1) { tree.splice(idx, 1); return true; }
      for (const item of tree) {
        if (item.children && removeNodeFromTree(item.children, node, _depth + 1)) return true;
      }
      return false;
    };
    const anchorFolder = (items: any[], folder: any, sourceConvId: string, _depth = 0): boolean => {
      if (_depth > 20) return false;
      const srcIdx = items.findIndex(n => n.id === `conv-${sourceConvId}`);
      if (srcIdx !== -1) {
        // Remove folder from wherever it currently sits in the whole tree
        removeNodeFromTree(rootItems, folder);
        // Re-find source index after possible splice shift
        const newSrcIdx = items.findIndex(n => n.id === `conv-${sourceConvId}`);
        items.splice(newSrcIdx + 1, 0, folder);
        return true;
      }
      for (const item of items) {
        // Skip recursing into folder's own subtree — inserting folder there creates a cycle
        if (item !== folder && item.children && anchorFolder(item.children, folder, sourceConvId, _depth + 1)) return true;
      }
      return false;
    };
    safeFolders.forEach(folder => {
      const sourceConvId = folder.taskPlan?.source_conversation_id;
      if (!sourceConvId) return;
      const folderNode = folderMap.get(folder.id);
      if (!folderNode) return;
      if (anchorFolder(rootItems, folderNode, sourceConvId)) {
        anchoredFolderIds.add(folder.id);
      }
    });
    // Deduplicate: anchored folders may appear twice (once from folder tree
    // building, once from anchoring).  Keep only the anchored position.
    if (anchoredFolderIds.size > 0) {
      const removeDupes = (items: any[], seen: Set<string>, _depth = 0) => {
        if (_depth > 30) return;
        for (let i = items.length - 1; i >= 0; i--) {
          if (!items[i]) continue;
          // Process children first so the deeper (anchored) copy is found first
          if (items[i].children) removeDupes(items[i].children, seen, _depth + 1);
          if (items[i].folder && anchoredFolderIds.has(items[i].id)) {
            if (seen.has(items[i].id)) {
              items.splice(i, 1);
            } else {
              seen.add(items[i].id);
            }
          }
        }
      };
      removeDupes(rootItems, new Set<string>());
    }

    // Nest branched conversations under the conversation they branched from
    // (bead-branching Mode 1; design/bead-branching.md).  A branch carries
    // branchedFrom = parent conversation id.  Render it as a child of the
    // parent's node — the same inline-children pattern delegate swarm members
    // use (flattenVisibleNodes renders non-folder children inline, no expand
    // affordance needed) — rather than as a flat sibling row.  This is the
    // "as if the conversation itself is a folder" placement: a step lower in
    // the hierarchy, directly under its origin.  If the parent isn't present
    // in this view (filtered out / not yet synced), the branch is left at its
    // computed position so it never disappears entirely.
    // Handoff continuations are nested here like everything else and then
    // lifted back out by hoistHandoffChains below: a chain is drawn at one
    // depth, so only a continuation that is NOT a chain link stays nested.
    activeConversations.forEach(conv => {
      const parentId = (conv as any).branchedFrom;
      if (!parentId) return;
      const childNode = convNodeMap.get(conv.id);
      const parentNode = convNodeMap.get(parentId);
      if (!childNode || !parentNode || childNode === parentNode) return;
      // Pull the branch out of wherever it currently sits (root or a folder)
      // and attach it beneath its origin conversation node.
      if (removeNodeFromTree(rootItems, childNode)) {
        if (!parentNode.children) parentNode.children = [];
        parentNode.children.push(childNode);
      }
    });

    // A handoff chain is a sequence: its segments are siblings in the list
    // that holds the first one, joined by a bracket (utils/handoffChains).
    // One indent per hop clipped titles by the fourth segment.
    hoistHandoffChains(rootItems, convNodeMap, chainInfo);

    // Build a map of source-conversation → max activity time across all
    // anchored TaskPlan folders.  This lets the parent conversation sort
    // by the newest change in *either* itself or its TaskPlan members.
    const taskPlanBoost = new Map<string, number>();
    for (const fid of anchoredFolderIds) {
      const fn = folderMap.get(fid);
      const srcId = fn?.taskPlan?.source_conversation_id;
      if (!srcId) continue;
      const activity = fn.lastActivityTime || 0;
      if (activity > (taskPlanBoost.get(srcId) || 0)) {
        taskPlanBoost.set(srcId, activity);
      }
    }

    // Roll up conversation counts from subfolders into parent folders.
    // After the tree is assembled, each folder's conversationCount only
    // reflects its direct conversation children.  Walk bottom-up so that
    // nested subfolder counts propagate all the way to the root.
    const rollUpConversationCount = (node: any, _depth = 0): number => {
      if (_depth > 20) return 0;
      if (!node.folder) return 0; // leaf conversation node
      let total = node.conversationCount || 0; // direct conversations
      if (node.children) {
        for (const child of node.children) {
          if (child.folder) {
            total += rollUpConversationCount(child, _depth + 1);
          }
        }
      }
      node.conversationCount = total;
      return total;
    };

    // Roll up lastActivityTime from subfolders into parent folders.
    // After the tree is assembled, each folder's lastActivityTime only
    // reflects its direct conversation children.  Walk bottom-up so that
    // nested subfolder activity propagates all the way to the root.
    // Without this, a folder 2+ levels above the active conversation
    // won't sort to the top because its lastActivityTime is stale.
    const rollUpLastActivityTime = (node: any, _depth = 0): number => {
      if (_depth > 20) return 0;
      if (!node.folder) return 0;
      let maxTime = node.lastActivityTime || 0;
      if (node.children) {
        for (const child of node.children) {
          if (child.folder) {
            const childTime = rollUpLastActivityTime(child, _depth + 1);
            if (childTime > maxTime) maxTime = childTime;
          } else if (child.conversation) {
            const convTime = childActivityTime(child);
            if (convTime > maxTime) maxTime = convTime;
          }
        }
      }
      node.lastActivityTime = maxTime;
      return maxTime;
    };

    // Roll up "has an actively-processing descendant" from subfolders and
    // direct conversation children into parent folders.  Bottom-up, same
    // shape as the two roll-ups above.  This is what lets a folder float
    // to the active tier when the streaming/task-running conversation is
    // nested inside it (possibly several levels down, possibly collapsed).
    const rollUpActiveDescendant = (node: any, _depth = 0): boolean => {
      if (_depth > 20) return false;
      if (!node.folder) return false;
      let anyActive = false;
      if (node.children) {
        for (const child of node.children) {
          if (child.folder) {
            if (rollUpActiveDescendant(child, _depth + 1)) anyActive = true;
          } else if (childIsActive(child, activeConvIds)) {
            anyActive = true;
          }
        }
      }
      node.hasActiveDescendant = anyActive;
      return anyActive;
    };

    // Conversation children first (spawned, forked, handed off), so the
    // folder roll-ups below see activity anywhere under a conversation.
    rollUpConversationChildren(rootItems, activeConvIds);
    // Apply roll-up before sorting
    rootItems.forEach(item => { if (item.folder) { rollUpConversationCount(item); rollUpLastActivityTime(item); rollUpActiveDescendant(item); } });

    // Sort using extracted comparator shared with the fast path
    const sortRecursive = (nodes: any[], _depth = 0): any[] => {
      if (_depth > 20) return nodes;
      const sorted = nodes.sort((a, b) => sortComparator(a, b, taskPlanBoost, activeConvIds, pinnedConversations));
      sorted.forEach(node => {
        if (node.children && node.children.length > 0) {
          node.children = sortRecursive(node.children, _depth + 1);
        }
      });
      return sorted;
    };

    let result = sortRecursive(rootItems);
    // The sort ranks segments one by one; put each chain back together, in
    // order, where its first-sorted segment landed.
    regroupHandoffChains(result);

    // Re-anchor TaskPlan folders that sorting separated from their source
    reanchorTaskPlanFolders(result, anchoredFolderIds, folderMap);

    // Save refs for sort-only fast path on next render.
    // Without storing the hashes, the fast-exit and sort-only paths
    // never activate — every render triggers a full O(N·M) rebuild.
    lastAnchoredIdsRef.current = anchoredFolderIds;
    lastFolderMapRef.current = folderMap;
    lastTreeDataInputsRef.current = structuralHash;
    lastSortHashRef.current = sortHash;

    lastTreeDataRef.current = result;
    // Observability: log every cache write with folder coverage. If a future
    // tree-display regression reoccurs, grep for [TREE-CACHE-WRITE] entries
    // where reachableFolders < safeFolders.length — that is a partial build
    // that would otherwise freeze via structural-hash match.
    let _reachable = 0;
    const _walkCount = (nodes: any[], _d = 0): void => {
      if (_d > 30) return;
      for (const n of nodes) { if (n?.folder) _reachable++; if (n?.children?.length) _walkCount(n.children, _d + 1); }
    };
    _walkCount(result);
    // eslint-disable-next-line no-console
    console.debug('[TREE-CACHE-WRITE]', { folders: safeFolders.length, convs: safeConversations.length, resultLen: result.length, reachableFolders: _reachable });

    // POST-RENDER CHECKPOINT: If we get here, the tree built successfully
    try {
      localStorage.setItem('ZIYA_TREE_BUILD_CHECKPOINT', JSON.stringify({
        timestamp: new Date().toISOString(),
        conversationCount: conversationsRef.current.length,
        folderCount: folders.length,
        phase: 'complete',
        nodeCount: result.length,
      }));
    } catch {}

    return result;
  }, [conversations, folders, pinnedFolders, pinnedConversations, isProjectSwitching, currentProject?.id, streamingConversations, runningTaskConversations, conversationTaskBindings, runStatusIndex, jobsSeen]); // eslint-disable-line react-hooks/exhaustive-deps

  // Recency view.  The current, streaming, running-task and pinned
  // conversations are always shown; with the window at 'all' this returns
  // treeDataRaw itself, so the identity check in the debounce below still
  // short-circuits.  With the Pinned filter ticked the window applies to
  // pinned rows too, or the time chip would do nothing.
  const recencyExempt = useMemo(() => {
    const s = new Set<string>();
    if (currentConversationId) s.add(currentConversationId);
    streamingConversations.forEach(id => s.add(id));
    runningTaskConversations.forEach(id => s.add(id));
    if (!flagFilter.pinned) pinnedConversations.forEach(id => s.add(id));
    return s;
  }, [currentConversationId, streamingConversations, runningTaskConversations, pinnedConversations, flagFilter.pinned]);
  const treeDataRawRef = useRef(treeDataRaw);
  treeDataRawRef.current = treeDataRaw;
  const recencyFiltered = useMemo(
    () => applyRecencyFilter(treeDataRawRef.current, { window: recencyWindow, custom: recencyCustom, now: Date.now(), exempt: recencyExempt }),
    [treeDataRaw, recencyWindow, recencyCustom, recencyExempt]
  );
  // Pin / flag view, on the recency output.  Only the open conversation is
  // exempt.  Inactive, it returns its input, keeping the identity check.
  const flagExempt = useMemo(
    () => new Set<string>(currentConversationId ? [currentConversationId] : []),
    [currentConversationId]);
  const flagFiltered = useMemo(
    () => applyFlagFilter(recencyFiltered.nodes, { filter: flagFilter, exempt: flagExempt }),
    [recencyFiltered, flagFilter, flagExempt]
  );
  const treeDataVisible = flagFiltered.nodes;
  const treeDataVisibleRef = useRef(treeDataVisible);
  treeDataVisibleRef.current = treeDataVisible;
  const filterTotals = useMemo(() => {
    if (!recencyActive && !flagsActive) return null;
    const total = countConversationRows(treeDataRawRef.current);
    return { total, shown: total - recencyFiltered.hiddenConversations - flagFiltered.hiddenConversations };
  }, [treeDataRaw, recencyFiltered, flagFiltered, recencyActive, flagsActive]);

  // The same filters narrow search results.  Pins and flags are read from
  // the loaded record; a result from a project not loaded in this browser
  // has none to test, so it is hidden while a pin / flag filter is on.
  const visibleSearchResults = useMemo(() => {
    if (!recencyActive && !flagsActive) return searchResults;
    const inWindow = recencyPredicate({ window: recencyWindow, custom: recencyCustom, now: Date.now() });
    const byId = new Map(conversationsRef.current.map(c => [c.id, c]));
    const pinnedFolderIds = flagFilter.pinned ? effectivelyPinnedFolderIds(folders || []) : null;
    return searchResults.filter(r => {
      const conv: any = byId.get(r.conversationId);
      if (inWindow && !inWindow(conv ?? { lastActiveAt: r.lastActivityAt, lastAccessedAt: r.lastAccessedAt })) return false;
      if (!flagsActive) return true;
      return !!conv && conversationMatchesFlagFilter(
        conv, flagFilter, !!(conv.folderId && pinnedFolderIds?.has(conv.folderId)));
    });
  }, [searchResults, conversations, folders, recencyActive, flagsActive, recencyWindow, recencyCustom, flagFilter]); // eslint-disable-line react-hooks/exhaustive-deps
  const hiddenSearchResults = searchResults.length - visibleSearchResults.length;

  // Debounce treeData updates: during startup, conversations change 4+ times
  // in rapid succession. Only rebuild the flattened tree once things settle.
  const [treeData, setTreeData] = useState<any[]>([]);
  const treeDataRef = useRef(treeData);
  treeDataRef.current = treeData;
  const treeDataTimerRef = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => {
    if (treeDataTimerRef.current) clearTimeout(treeDataTimerRef.current);
    // If tree is empty OR the raw reference is identical (useMemo cache hit),
    // update immediately. Otherwise debounce to coalesce rapid changes.
    if (treeDataRef.current.length === 0 || treeDataVisibleRef.current === treeDataRef.current) {
      setTreeData(treeDataVisibleRef.current);
    } else {
      treeDataTimerRef.current = setTimeout(() => setTreeData(treeDataVisibleRef.current), 150);
    }
  }, [treeDataVisible]);

  // Virtualization: flatten visible tree nodes
  const expandedSet = useMemo(() => new Set(expandedNodes.map(String)), [expandedNodes]);
  const pausedIds = useSyncExternalStore(subscribePausedConversations, getPausedConversations);
  const childFoldCtx = useMemo<ChildFoldContext>(() => {
    const activeIds = new Set<string>();
    streamingConversations.forEach(id => activeIds.add(id));
    runningTaskConversations.forEach(id => activeIds.add(id));
    return { currentConversationId, activeIds, pausedIds };
  }, [currentConversationId, streamingConversations, runningTaskConversations, pausedIds]);
  const flatNodes = useMemo(
    () => flattenVisibleNodes(treeDataRef.current, expandedSet, 0, undefined,
      { folds: filtersOn ? filteredChildFolds : childFolds, ctx: childFoldCtx, expandedChains, unfolded: filtersOn }),
    [treeData, expandedSet, childFolds, filteredChildFolds, filtersOn, childFoldCtx, expandedChains]);
  const flatNodesRef = useRef(flatNodes);
  flatNodesRef.current = flatNodes;
  const handleSetChildFold = useCallback((nodeId: string, fold: ChildFoldChoice | null) => {
    const setFolds = filtersOnRef.current ? setFilteredChildFolds : setChildFolds;
    setFolds(prev => withChildFold(prev, nodeId, fold));
  }, []);
  const handleExpandDescendants = useCallback((nodeId: string) => {
    const setFolds = filtersOnRef.current ? setFilteredChildFolds : setChildFolds;
    setFolds(prev => expandAllDescendants(prev, treeDataRef.current, nodeId));
  }, []);
  const handleToggleChain = useCallback((rootId: string) => {
    setExpandedChains(prev => {
      const next = new Set(prev);
      if (next.has(rootId)) next.delete(rootId); else next.add(rootId);
      return next;
    });
  }, []);

  // Cmd/Ctrl+←/→ (App.tsx): load the neighbouring conversation in this
  // list's order.  Read through a ref so the listener is bound once.
  const stepRef = useRef({ flatNodes, treeData, currentConversationId, loadConversation });
  stepRef.current = { flatNodes, treeData, currentConversationId, loadConversation };
  useEffect(() => {
    const onStep = (e: Event) => {
      const s = stepRef.current;
      const next = stepConversationId(
        listedConversationIds(s.flatNodes), allConversationIds(s.treeData),
        s.currentConversationId, (e as CustomEvent<ConversationStepDetail>).detail?.direction);
      if (next) s.loadConversation(next);
    };
    window.addEventListener(CONVERSATION_STEP_EVENT, onStep);
    return () => window.removeEventListener(CONVERSATION_STEP_EVENT, onStep);
  }, []);

  // Priority scroll: when scrollToNodeIdRef is set (e.g. after folder creation),
  // scroll to that node instead of the current conversation.
  useEffect(() => {
    const targetId = scrollToNodeIdRef.current;
    if (!targetId || !virtualListRef.current) return;
    const rowIndex = flatNodesRef.current.findIndex(n => n.id === targetId);
    if (rowIndex !== -1) {
      virtualListRef.current.scrollToItem(rowIndex, 'smart');
      scrollToNodeIdRef.current = null; // consume — one-shot
    }
    // If the node isn't visible yet (expand hasn't propagated), keep the ref
    // so the next flatNodes change can pick it up.
  }, [flatNodes]);

  useEffect(() => {
    if (!currentConversationId || !virtualListRef.current || scrollToNodeIdRef.current) return;
    // Only auto-scroll when the active conversation actually changes, not when
    // flatNodes changes due to user expanding/collapsing a folder.
    if (lastScrolledConvIdRef.current === currentConversationId) return;
    const targetNodeId = `conv-${currentConversationId}`;
    const rowIndex = flatNodesRef.current.findIndex(n => n.id === targetNodeId);
    console.log('🔍 SCROLL_EFFECT:', { hasRef: !!virtualListRef.current, targetNodeId, rowIndex, flatNodesLen: flatNodesRef.current.length });
    if (rowIndex === -1) return;
    virtualListRef.current.scrollToItem(rowIndex, 'smart');
    lastScrolledConvIdRef.current = currentConversationId;
  }, [currentConversationId, flatNodes]);

  // After search clears and tree becomes visible again, scroll to active conversation
  useEffect(() => {
    // Entering search: invalidate last-scrolled so that on search-clear
    // we re-scroll to the active conversation even if it hasn't changed.
    if (searchQuery) {
      lastScrolledConvIdRef.current = null;
      return;
    }
    if (!currentConversationId || !virtualListRef.current) return;
    if (lastScrolledConvIdRef.current === currentConversationId) return;
    const timer = setTimeout(() => {
      if (!virtualListRef.current) return;
      const targetNodeId = `conv-${currentConversationId}`;
      const rowIndex = flatNodesRef.current.findIndex(n => n.id === targetNodeId);
      if (rowIndex !== -1) { virtualListRef.current.scrollToItem(rowIndex, 'smart'); lastScrolledConvIdRef.current = currentConversationId; }
    }, 150);
    return () => clearTimeout(timer);
  }, [searchQuery, currentConversationId, flatNodes]);

  // Precompute indent guide continuation flags for each visible row.
  // guides[i][d] === true means "a sibling at depth d exists below row i",
  // so a vertical guide line should be drawn at that indent level.
  const indentGuides = useMemo(() => {
    const n = flatNodesRef.current.length;
    if (n === 0) return [] as boolean[][];
    const maxDepth = flatNodesRef.current.reduce((m, f) => Math.max(m, f.depth), 0);
    const hasNext: boolean[] = new Array(maxDepth + 1).fill(false);
    const guides: boolean[][] = new Array(n);
    for (let i = n - 1; i >= 0; i--) {
      const depth = flatNodesRef.current[i].depth;
      const flags: boolean[] = [];
      for (let d = 0; d < depth; d++) flags.push(hasNext[d]);
      guides[i] = flags;
      hasNext[depth] = true;
      for (let d = depth + 1; d <= maxDepth; d++) hasNext[d] = false;
    }
    return guides;
  }, [flatNodes]);
  // Bracket joining the segments of a handoff chain, and the lighter rail
  // hanging from a conversation down its children, per visible row.
  const chainRailRows = useMemo(() => familyRails(flatNodesRef.current), [flatNodes]);
  const renderChainRails = (index: number) => chainRailRows[index]?.map(rail => (
    <div key={`rail-${rail.tone || 'chain'}-${rail.depth}`} data-testid="chain-rail" data-rail={rail.kind}
      data-rail-tone={rail.tone || 'chain'}
      style={chainRailStyle(rail) as React.CSSProperties} />
  ));

  // Measure available height for the virtual list.
  //
  // The container is mounted by a late branch of the render — it does not
  // exist while the loading spinner or the empty state is on screen.  A plain
  // ref plus a mount-only effect therefore observed nothing on a cold start:
  // the effect ran with a null ref, bailed out, and never re-ran, leaving the
  // list pinned at its fallback height regardless of the parent's real size.
  // Tracking the node in state re-runs the effect when it actually appears.
  const treeContainerRef = useRef<HTMLDivElement | null>(null);
  const [treeContainerEl, setTreeContainerEl] = useState<HTMLDivElement | null>(null);
  const attachTreeContainer = useCallback((el: HTMLDivElement | null) => {
    treeContainerRef.current = el;
    setTreeContainerEl(el);
  }, []);
  const [treeContainerHeight, setTreeContainerHeight] = useState(600);
  // Drives the bottom-fade affordance: without it a row that happens to align
  // flush with the container edge reads as the end of the list.
  const [listScrollOffset, setListScrollOffset] = useState(0);
  // Same value as a ref, for the anchor below, which must read the offset
  // without re-running on every scroll.
  const listScrollOffsetRef = useRef(0);
  // Where the selected conversation was in the last flatNodes we rendered.
  const selectedAnchorRef = useRef<ChatListAnchor | null>(null);
  // A re-sort (sending a message makes the chat active and bumps its
  // timestamp) moves the selected row; keep it at the same viewport position
  // instead of leaving it wherever the old pixel offset now points.  Layout
  // effect so the corrected offset lands before paint.  Skipped for a
  // conversation switch (the scroll-to effect owns that), an expand/collapse
  // (the user's click must not shift the folder under the cursor), search,
  // and a pending scroll-to-node.
  useLayoutEffect(() => {
    const cid = currentConversationId || null;
    const index = cid ? flatNodesRef.current.findIndex(n => n.id === `conv-${cid}`) : -1;
    const prev = selectedAnchorRef.current;
    selectedAnchorRef.current = { convId: cid, index, expanded: expandedSet };
    if (!prev || !cid || prev.convId !== cid || prev.expanded !== expandedSet) return;
    if (searchQuery || scrollToNodeIdRef.current || !virtualListRef.current) return;
    const offset = anchoredScrollOffset({
      prevIndex: prev.index, newIndex: index,
      scrollOffset: listScrollOffsetRef.current,
      rowHeight, viewportHeight: treeContainerHeight,
      itemCount: chatListItemCount(flatNodesRef.current.length),
    });
    if (offset === null) return;
    virtualListRef.current.scrollTo(offset);
    listScrollOffsetRef.current = offset;
    // treeContainerHeight / rowHeight are read, not triggers: a resize is
    // not a re-sort.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [flatNodes, expandedSet, currentConversationId, searchQuery]);
  useEffect(() => {
    const el = treeContainerEl;
    if (!el) return;
    // Set initial height immediately
    setTreeContainerHeight(el.clientHeight || 600);
    const ro = new ResizeObserver(([entry]) => {
      const h = entry.contentRect.height;
      if (h > 0) setTreeContainerHeight(h);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [treeContainerEl]);

  const showFolderConfigDialog = (folderId?: string) => {
    const isEditing = !!folderId;

    const folder: ConversationFolder | undefined = isEditing ? folders.find(f => f.id === folderId) : undefined;
    // Add dark mode styles for modal
    if (isDarkMode) {
      const styleEl = document.createElement('style');
      styleEl.id = 'dark-modal-styles';
      styleEl.textContent = `
              .dark-theme-modal .ant-modal-content {
                background-color: #141414 !important;
              color: #ffffff !important;
        }
              .dark-theme-modal .ant-modal-header {
                background-color: #141414 !important;
              border-bottom-color: #303030 !important;
        }
              .dark-theme-modal .ant-modal-title {
                color: #ffffff !important;
        }
              .dark-theme-modal .ant-btn {
                 color: rgba(255, 255, 255, 0.85) !important; /* Light text for default buttons */
                border-color: #434343 !important; /* Dark border for default buttons */
                background-color: #262626 !important; /* Dark background for default buttons */
        }
              .dark-theme-modal .ant-btn:hover:not(.ant-btn-primary) {
                 color: #ffffff !important;
                 border-color: #535353 !important;
                 background-color: #303030 !important; /* Slightly lighter on hover */
         }
              .dark-theme-modal .ant-btn-primary {
                background-color: #1890ff !important;
               border-color: #1890ff !important;
               text-shadow: none !important;
               color: #ffffff !important;
        }
              .dark-theme-modal .ant-modal-body {
                background-color: #141414 !important;
              color: #ffffff !important;
        }
              .dark-theme-modal .ant-modal-footer {
                border-top-color: #303030 !important;
              background-color: #141414 !important;
        }
              .dark-theme-modal .ant-modal-close {
                color: #ffffff !important;
        }
              .dark-theme-modal .ant-radio-button-wrapper {
                color: #ffffff !important;
              border-color: #434343 !important;
        }
              .dark-theme-modal .ant-radio-button-wrapper-checked:not(.ant-radio-button-wrapper-disabled) {
                color: #ffffff !important;
              background: #177ddc !important;
              border-color: #177ddc !important;
        }
              .dark-theme-modal .ant-form-item-label > label {
                color: #ffffff !important;
        }
              .dark-theme-modal .ant-input {
                background-color: #1f1f1f !important;
              color: #ffffff !important;
              border-color: #434343 !important;
        }
              .dark-theme-modal .ant-input-textarea {
                background-color: #1f1f1f !important;
              color: #ffffff !important;
              border-color: #434343 !important;
        }
              .dark-theme-modal .ant-divider {
                border-color: #303030 !important;
        }
              .dark-theme-modal .ant-switch {
                background-color: rgba(255, 255, 255, 0.25) !important;
        }
              .dark-theme-modal .ant-switch-checked {
                background-color: #1890ff !important;
        }
              `;

      // Remove any existing style element and add the new one
      document.getElementById('dark-modal-styles')?.remove();
      document.head.appendChild(styleEl);
    }

    // Reset form to default values
    folderConfigForm.resetFields();

    // Set initial values based on whether we're editing or creating
    folderConfigForm.setFieldsValue({
      name: folder?.name || '',
      useGlobalContext: folder?.useGlobalContext !== false, // Default to true if undefined
      systemInstructions: folder?.systemInstructions || ''
    });

    console.log("Folder config dialog initial values:", {
      isEditing,
      name: folder?.name || '',
      useGlobalContext: folder?.useGlobalContext !== false,
      systemInstructions: folder?.systemInstructions || ''
    });

    Modal.confirm({
      title: <span style={{ color: isDarkMode ? '#ffffff' : '#000000' }}>
        {isEditing ? 'Edit Folder' : 'Create New Folder'}
      </span>,
      width: 500,
      wrapClassName: isDarkMode ? 'dark-theme-modal' : '',
      content: (
        <div style={{
          color: isDarkMode ? '#ffffff' : '#000000',
          padding: '14px'
        }}>
          <Form
            form={folderConfigForm}
            layout="vertical"
          >
            <Form.Item
              name="name"
              label={<span style={{ color: isDarkMode ? '#ffffff' : '#000000' }}>Folder Name</span>}
              rules={[{ required: true, message: 'Please enter a folder name' }]}
            >
              <Input
                style={{
                  backgroundColor: isDarkMode ? '#1f1f1f' : '#ffffff',
                  color: isDarkMode ? '#ffffff' : '#000000',
                  borderColor: isDarkMode ? '#434343' : '#d9d9d9'
                }}
              />
            </Form.Item>

            <AntDivider style={{ borderColor: isDarkMode ? '#303030' : '#f0f0f0' }} />

            <Form.Item
              name="useGlobalContext"
              label={<span style={{ color: isDarkMode ? '#ffffff' : '#000000' }}>Use Global File Context</span>}
              valuePropName="checked"
              tooltip="When enabled, this folder will use the global file context. When disabled, you can set a specific file context for this folder."
            >
              <Switch
                className={isDarkMode ? 'dark-theme-switch' : ''}
              />
            </Form.Item>


            <Form.Item
              name="systemInstructions"
              label={<span style={{ color: isDarkMode ? '#ffffff' : '#000000' }}>Additional System Instructions</span>}
            >
              <Input.TextArea
                autoSize={{ minRows: 4, maxRows: 12 }}
                style={{
                  width: '100%',
                  backgroundColor: isDarkMode ? '#1f1f1f' : '#ffffff',
                  color: isDarkMode ? '#ffffff' : '#000000',
                  borderColor: isDarkMode ? '#434343' : '#d9d9d9'
                }}
              />
            </Form.Item>
          </Form>
        </div>
      ),
      onOk: async () => {
        try {
          // Get form values
          const values = folderConfigForm.getFieldsValue();
          if (!values.name || !values.name.trim()) {
            message.error('Please enter a folder name');
            return Promise.reject('Please enter a folder name');
          }

          if (isEditing && folder) {
            // Update existing folder
            const updatedFolder = {
              ...folder,
              name: values.name,
              useGlobalContext: values.useGlobalContext,
              systemInstructions: values.systemInstructions,
              updatedAt: Date.now()
            };
            await updateFolder(updatedFolder);
            message.success(`Folder "${values.name}" updated successfully`);
          } else {
            // Create new folder
            const newFolderId = await createFolder(values.name, currentFolderId);

            scrollToNodeIdRef.current = String(newFolderId);

            // Ensure parent folder is expanded when creating a subfolder
            if (currentFolderId && !expandedNodes.includes(currentFolderId)) {
              setExpandedNodes(prev => [...prev, currentFolderId]);
            }

            const updatedFolder = {
              id: newFolderId,
              name: values.name,
              parentId: currentFolderId,
              useGlobalContext: values.useGlobalContext,
              systemInstructions: values.systemInstructions,
              createdAt: Date.now(),
              updatedAt: Date.now()
            };
            await updateFolder(updatedFolder);
            message.success(`Folder "${values.name}" created successfully`);
          }
        } catch (error) {
          message.error('Failed to create folder');
          console.error('Error creating folder:', error);
          return Promise.reject(error);
        }
      },
      okButtonProps: {
        style: {
          backgroundColor: isDarkMode ? '#177ddc' : '#1890ff',
        }
      },
      cancelButtonProps: {
        style: {
          color: isDarkMode ? '#ffffff' : undefined,
        }
      }
    });
  };

  // renderVirtualRow is defined inline in the FixedSizeList below

  const highlightSnippet = useCallback((text: string, query: string) => {
    if (!query || !text) return <>{text}</>;
    // Same whitespace-tolerant pattern the search itself used, so a hit
    // returned for "⏱️ STALL" against "⏱️  STALL" is actually marked.
    const splitter = buildSearchSplitPattern(query);
    if (!splitter) return <>{text}</>;
    const parts = text.split(splitter);
    const matcher = buildSearchPattern(query, { global: false })!;
    return (
      <>
        {parts.map((part, i) =>
          (i % 2 === 1 && matcher.test(part))
            ? <mark key={i} style={{
                backgroundColor: isDarkMode ? '#b8860b' : '#fff176',
                color: isDarkMode ? '#fff' : '#000',
                borderRadius: '2px',
                padding: '0 1px'
              }}>{part}</mark>
            : part
        )}
      </>
    );
  }, [isDarkMode]);

  return isLoading && !currentConversationId ? (
    <Box sx={{
      height: '100%',
      display: 'flex',
      justifyContent: 'center',
      alignItems: 'center'
    }}>
      <Spin size="large" />
    </Box>
  ) : (
    <>
      {/* flex:1 + minHeight:0, not height:100% — this Box shares a flex column
          with ActiveContextBar, so a hard 100% overflows the panel and pushes
          the bottom of the list off-screen. */}
      <Box ref={chatHistoryRef} sx={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
        {/* Tree View with integrated action buttons */}

        {/* Search Input */}
        <Box sx={{ p: 2, borderBottom: isDarkMode ? '1px solid #303030' : '1px solid #e8e8e8', display: 'flex', gap: 1, alignItems: 'center' }}>
          <TextField
            fullWidth
            size="small"
            placeholder="Search conversations..."
            value={searchQuery}
            onChange={(e) => handleSearchChange(e.target.value)}
            InputProps={{
              startAdornment: (
                <SearchIcon sx={{ mr: 1, color: isDarkMode ? '#888' : '#999' }} />
              ),
              endAdornment: searchQuery && (
                <IconButton
                  size="small"
                  onClick={() => {
                    setSearchQuery('');
                    setSearchResults([]);
                  }}
                >
                  <CloseIcon fontSize="small" />
                </IconButton>
              )
            }}
            sx={{ flex: 1, minWidth: 0 }}
          />
          {/* One filter button: time, pins, colours, labels.  Shown while
              searching too; the filters narrow search results.  Search
              scope and sort live in the strip under this row. */}
          <Tooltip title={filterCount > 0 ? `${filterCount} filter${filterCount !== 1 ? 's' : ''} on` : 'Filter conversations'}>
            <IconButton
              size="small"
              data-testid="chat-filter-button"
              aria-pressed={filterCount > 0}
              onClick={(e) => setRecencyMenuAnchor(e.currentTarget)}
              sx={{
                position: 'relative',
                color: filterCount > 0 ? '#1890ff' : (isDarkMode ? '#888' : '#999'),
                border: `1px solid ${filterCount > 0 ? '#1890ff' : (isDarkMode ? '#555' : '#ccc')}`,
                width: 32,
                height: 32,
                flexShrink: 0
              }}
            >
              {filterCount > 0
                ? <FilterAltIcon sx={{ fontSize: 18 }} />
                : <FilterAltOutlinedIcon sx={{ fontSize: 18 }} />}
              {filterCount > 0 && (
                <Box component="span" data-testid="chat-filter-count" sx={{
                  position: 'absolute', top: -6, right: -6, minWidth: 14, height: 14, px: '3px',
                  borderRadius: '7px', backgroundColor: '#1890ff', color: '#fff',
                  fontSize: 9, lineHeight: '14px', textAlign: 'center',
                }}>
                  {filterCount}
                </Box>
              )}
            </IconButton>
          </Tooltip>
              <Menu
                anchorEl={sortMenuAnchor}
                open={Boolean(sortMenuAnchor)}
                onClose={() => setSortMenuAnchor(null)}
              >
                {(['relevance', 'newest', 'oldest'] as const).map((mode) => (
                  <MenuItem
                    key={mode}
                    selected={searchSort === mode}
                    onClick={() => { setSearchSort(mode); setSortMenuAnchor(null); }}
                  >
                    {SEARCH_SORT_LABELS[mode]}
                  </MenuItem>
                ))}
              </Menu>
              <Menu
                anchorEl={recencyMenuAnchor}
                open={Boolean(recencyMenuAnchor)}
                onClose={() => setRecencyMenuAnchor(null)}
                MenuListProps={{ dense: true }}
              >
                <Box component="li" aria-disabled="true" sx={{
                  px: 2, pt: 0.5, pb: 0.25, fontSize: 10, textTransform: 'uppercase',
                  color: isDarkMode ? '#888' : '#999', listStyle: 'none',
                }}>Last active</Box>
                {RECENCY_WINDOWS.map((w) => (
                  <MenuItem
                    key={w}
                    selected={!recencyCustom && recencyWindow === w}
                    onClick={() => { setRecencyWindow(w); setRecencyCustom(null); }}
                  >
                    {RECENCY_WINDOW_LABELS[w]}
                  </MenuItem>
                ))}
                <MenuItem
                  data-testid="recency-custom-item"
                  selected={recencyCustom !== null}
                  onClick={() => { setRecencyCustomAnchor(recencyMenuAnchor); setRecencyMenuAnchor(null); }}
                  sx={{
                    borderTop: isDarkMode ? '1px solid #434343' : '1px solid #e8e8e8',
                    display: 'flex', justifyContent: 'space-between', gap: 2,
                  }}
                >
                  <span>Custom…</span>
                  {recencyCustom && (
                    <Box component="span" sx={{ fontSize: 11, opacity: 0.6 }}>{recencyLabel}</Box>
                  )}
                </MenuItem>
                <MenuItem
                  data-testid="chat-filter-pinned"
                  selected={flagFilter.pinned}
                  onClick={() => setFlagFilter(f => ({ ...f, pinned: !f.pinned }))}
                  sx={{ borderTop: isDarkMode ? '1px solid #434343' : '1px solid #e8e8e8', display: 'flex', gap: 1 }}
                >
                  <PushPinIcon sx={{ fontSize: 14 }} />
                  <Box component="span" sx={{ flex: 1 }}>Pinned</Box>
                  <Box component="span" sx={{ fontSize: 11, opacity: 0.6 }}>{flagUsage.pinned}</Box>
                </MenuItem>
                <Box component="li" aria-disabled="true" sx={{
                  px: 2, py: 1, display: 'flex', gap: 1.5, listStyle: 'none',
                  borderTop: isDarkMode ? '1px solid #434343' : '1px solid #e8e8e8',
                }}>
                  {CONVERSATION_FLAG_COLORS.map(c => {
                    const on = flagFilter.colors.includes(c.id);
                    const used = flagUsage.colors[c.id] || 0;
                    return (
                      <Tooltip key={c.id} title={`${c.label} (${used})`}>
                        <Box
                          component="span"
                          role="checkbox"
                          aria-checked={on}
                          data-testid={`chat-filter-color-${c.id}`}
                          onClick={() => setFlagFilter(f => ({ ...f, colors: toggleId(f.colors, c.id) }))}
                          sx={{
                            width: 16, height: 16, borderRadius: '50%', backgroundColor: c.hex, cursor: 'pointer',
                            outline: on ? '2px solid #1890ff' : 'none', outlineOffset: '2px',
                            opacity: on || used ? 1 : 0.35,
                          }}
                        />
                      </Tooltip>
                    );
                  })}
                </Box>
                {CONVERSATION_FLAG_LABELS
                  .filter(l => showAllFlagLabels || flagUsage.labels[l.id] || flagFilter.labels.includes(l.id))
                  .map((l, i) => (
                    <MenuItem
                      key={l.id}
                      data-testid={`chat-filter-label-${l.id}`}
                      selected={flagFilter.labels.includes(l.id)}
                      onClick={() => setFlagFilter(f => ({ ...f, labels: toggleId(f.labels, l.id) }))}
                      sx={{
                        display: 'flex', gap: 1,
                        ...(i === 0 ? { borderTop: isDarkMode ? '1px solid #434343' : '1px solid #e8e8e8' } : {}),
                      }}
                    >
                      <span>{l.emoji}</span>
                      <Box component="span" sx={{ flex: 1 }}>{l.label}</Box>
                      <Box component="span" sx={{ fontSize: 11, opacity: 0.6 }}>{flagUsage.labels[l.id] || 0}</Box>
                    </MenuItem>
                  ))}
                {!showAllFlagLabels && (
                  <MenuItem onClick={() => setShowAllFlagLabels(true)} sx={{ color: '#1890ff', fontSize: 12 }}>
                    Show all {CONVERSATION_FLAG_LABELS.length} labels…
                  </MenuItem>
                )}
                {filterCount > 0 && (
                  <MenuItem
                    data-testid="chat-filter-clear"
                    onClick={() => { clearAllFilters(); setRecencyMenuAnchor(null); }}
                    sx={{ borderTop: isDarkMode ? '1px solid #434343' : '1px solid #e8e8e8', color: '#1890ff', justifyContent: 'flex-end' }}
                  >
                    Clear all
                  </MenuItem>
                )}
              </Menu>
              <RecencyCustomPopover
                anchorEl={recencyCustomAnchor}
                initial={recencyCustom}
                onApply={(c) => { setRecencyCustom(c); setRecencyCustomAnchor(null); }}
                onClose={() => setRecencyCustomAnchor(null)}
              />
          <Tooltip title="New folder">
            <IconButton
              size="small"
              onClick={() => handleCreateSubfolder(currentFolderId)}
              sx={{
                color: '#1890ff',
                border: '1px solid #1890ff',
                width: 32,
                height: 32,
                flexShrink: 0
              }}
            >
              <CreateNewFolderIcon sx={{ fontSize: 18 }} />
            </IconButton>
          </Tooltip>
          <Tooltip title="New chat">
            <IconButton
              size="small"
              onClick={() => startNewChat(currentFolderId)}
              sx={{
                color: '#1890ff',
                border: '1px solid #1890ff',
                width: 32,
                height: 32,
                flexShrink: 0
              }}
            >
              <AddCommentIcon sx={{ fontSize: 18 }} />
            </IconButton>
          </Tooltip>
        </Box>

        {/* Filter strip: what is narrowing the list, each removable, and
            while searching the result count, scope and sort. */}
        {(filterCount > 0 || searchQuery) && (
          <Box
            data-testid="chat-filter-strip"
            sx={{
              px: 2, py: 0.5, display: 'flex', flexDirection: 'column', gap: 0.5,
              fontSize: 11, color: isDarkMode ? '#888' : '#999',
              borderBottom: isDarkMode ? '1px solid #303030' : '1px solid #e8e8e8',
            }}
          >
            {searchQuery && (
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                <Box component="span" data-testid="chat-search-summary" sx={{ flex: 1 }}>
                  {isSearching
                    ? (searchResults.length === 0
                      ? 'Searching…'
                      : `${searchResults.length} title match${searchResults.length !== 1 ? 'es' : ''} · searching messages…`)
                    : hiddenSearchResults > 0
                      ? `${visibleSearchResults.length} of ${searchResults.length} results`
                      : `${searchResults.length}${searchResults.length >= SEARCH_RESULT_LIMIT ? '+' : ''} result${searchResults.length !== 1 ? 's' : ''}`}
                </Box>
                <Tooltip title="Switch between this project and all projects">
                  <Box component="span" data-testid="chat-search-scope"
                    onClick={() => setSearchAllProjects(prev => !prev)}
                    sx={{ cursor: 'pointer', color: '#1890ff', whiteSpace: 'nowrap' }}>
                    {searchAllProjects ? 'All projects' : 'This project'}
                  </Box>
                </Tooltip>
                <Box component="span" data-testid="chat-search-sort"
                  onClick={(e) => setSortMenuAnchor(e.currentTarget)}
                  sx={{ cursor: 'pointer', color: '#1890ff', whiteSpace: 'nowrap' }}>
                  {SEARCH_SORT_LABELS[searchSort]} ▾
                </Box>
              </Box>
            )}
            {filterCount > 0 && (
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, flexWrap: 'wrap' }}>
                {recencyActive && (
                  <ChatFilterChip testId="chat-filter-chip-time" isDarkMode={isDarkMode}
                    onRemove={() => { setRecencyWindow('all'); setRecencyCustom(null); }}>
                    <HistoryIcon sx={{ fontSize: 12 }} />{recencyChipLabel}
                  </ChatFilterChip>
                )}
                {flagFilter.pinned && (
                  <ChatFilterChip testId="chat-filter-chip-pinned" isDarkMode={isDarkMode}
                    onRemove={() => setFlagFilter(f => ({ ...f, pinned: false }))}>
                    <PushPinIcon sx={{ fontSize: 12 }} />Pinned
                  </ChatFilterChip>
                )}
                {flagFilter.colors.length > 0 && (
                  <ChatFilterChip testId="chat-filter-chip-colors" isDarkMode={isDarkMode}
                    onRemove={() => setFlagFilter(f => ({ ...f, colors: [] }))}>
                    {flagFilter.colors.map(id => (
                      <Box key={id} component="span" sx={{
                        width: 8, height: 8, borderRadius: '50%',
                        backgroundColor: getFlagColorDef(id)?.hex || '#999',
                      }} />
                    ))}
                  </ChatFilterChip>
                )}
                {flagFilter.labels.length > 0 && (
                  <ChatFilterChip testId="chat-filter-chip-labels" isDarkMode={isDarkMode}
                    onRemove={() => setFlagFilter(f => ({ ...f, labels: [] }))}>
                    {flagFilter.labels.map(id => CONVERSATION_FLAG_LABELS.find(l => l.id === id)?.emoji || '🏳️').join('')}
                  </ChatFilterChip>
                )}
                <Box component="span" data-testid="chat-filter-totals" sx={{ flex: 1, textAlign: 'right' }}>
                  {!searchQuery && filterTotals ? `${filterTotals.shown} of ${filterTotals.total}` : ''}
                </Box>
                {filterCount > 1 && (
                  <Box component="span" data-testid="chat-filter-strip-clear" onClick={clearAllFilters}
                    sx={{ cursor: 'pointer', color: '#1890ff' }}>
                    Clear
                  </Box>
                )}
              </Box>
            )}
          </Box>
        )}

        {/* Search Results or Tree View */}
        {searchQuery && searchResults.length > 0 ? (
          <Box sx={{ flexGrow: 1, overflow: 'auto', pt: 1 }}>
            {visibleSearchResults.map((result) => (
              <Box
                key={result.conversationId}
                onClick={async () => {
                  try {
                    const firstMatchIndex = result.matches.length > 0 ? result.matches[0].messageIndex : undefined;
                    // If the conversation belongs to a different project, switch first
                    if (result.projectId && result.projectId !== currentProject?.id) {
                      await switchProject(result.projectId);
                      // Small delay to let project switch settle before loading conversation
                      await new Promise(resolve => setTimeout(resolve, 300));
                    }
                    (window as any).__ziyaSearchHighlight = searchQuery;
                    await loadConversationAndScrollToMessage(
                      result.conversationId, firstMatchIndex ?? 0);
                    setSearchQuery('');
                    setSearchResults([]);
                  } catch (error) {
                    console.error('Error navigating to conversation:', error);
                    message.error('Failed to load conversation');
                  }
                }}
                sx={{
                  p: 2,
                  borderBottom: isDarkMode ? '1px solid #303030' : '1px solid #e8e8e8',
                  cursor: 'pointer',
                  '&:hover': {
                    backgroundColor: isDarkMode ? 'rgba(255, 255, 255, 0.04)' : 'rgba(0, 0, 0, 0.04)'
                  }
                }}
              >
                <Typography
                  variant="body2"
                  sx={{ fontWeight: 'bold', mb: 1, display: 'flex', alignItems: 'center', gap: 1 }}
                >
                  <ChatIcon fontSize="small" />
                  {result.conversationTitle}
                  <Typography variant="caption" sx={{ color: isDarkMode ? '#888' : '#666', ml: 'auto', whiteSpace: 'nowrap' }}>
                    ({result.totalMatches} match{result.totalMatches > 1 ? 'es' : ''})
                  </Typography>
                </Typography>
                {/* Show project badge for cross-project results */}
                {result.projectId && result.projectId !== currentProject?.id && result.projectName && (
                  <Typography variant="caption" sx={{
                    color: isDarkMode ? '#b89aff' : '#7c3aed',
                    fontSize: '11px', fontWeight: 500,
                    display: 'flex', alignItems: 'center', gap: '4px', mt: 0.25
                  }}>
                    📁 {result.projectName}
                  </Typography>
                )}
                {result.matches.slice(0, 3).map((match, idx) => (
                  <Box
                    key={idx}
                    sx={{
                      pl: 2,
                      py: 0.5,
                      cursor: 'pointer',
                      '&:hover': {
                        backgroundColor: isDarkMode ? 'rgba(255, 255, 255, 0.08)' : 'rgba(0, 0, 0, 0.08)'
                      }
                    }}
                    onClick={async () => {
                      try {
                        // If the conversation belongs to a different project, switch first
                        if (result.projectId && result.projectId !== currentProject?.id) {
                          await switchProject(result.projectId);
                          // Small delay to let project switch settle before loading conversation
                          await new Promise(resolve => setTimeout(resolve, 300));
                        }
                        (window as any).__ziyaSearchHighlight = searchQuery;
                        await loadConversationAndScrollToMessage(
                          result.conversationId, match.messageIndex);
                        setSearchQuery('');
                        setSearchResults([]);
                      } catch (error) {
                        console.error('Error navigating to message:', error);
                        message.error('Failed to navigate to message');
                      }
                    }}
                  >
                    <Typography variant="caption" sx={{ color: isDarkMode ? '#1890ff' : '#1890ff', display: 'block', mb: 0.5 }}>
                      {match.messageRole === 'human' ? '👤 You' : '🤖 AI'} · {new Date(match.timestamp).toLocaleDateString()}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{
                        color: isDarkMode ? '#ccc' : '#555',
                        display: 'block',
                        fontStyle: 'italic',
                        whiteSpace: 'pre-wrap'
                      }}
                    >
                      {highlightSnippet(match.snippet, searchQuery)}
                    </Typography>
                  </Box>
                ))}
                {result.matches.length > 3 && (
                  <Typography variant="caption" sx={{ pl: 2, color: isDarkMode ? '#888' : '#666', display: 'block', mt: 0.5 }}>
                    +{result.matches.length - 3} more match{result.matches.length - 3 > 1 ? 'es' : ''}...
                  </Typography>
                )}
              </Box>
            ))}
            {/* A filter left on must not read as "not found". */}
            {hiddenSearchResults > 0 && (
              <Box data-testid="chat-search-hidden" sx={{ p: 2, fontSize: 12, color: isDarkMode ? '#888' : '#666' }}>
                {hiddenSearchResults} more result{hiddenSearchResults !== 1 ? 's' : ''} hidden by filters ·{' '}
                <Box component="span" onClick={clearAllFilters} sx={{ cursor: 'pointer', color: '#1890ff' }}>
                  clear filters
                </Box>
              </Box>
            )}
          </Box>
        ) : searchQuery && !isSearching ? (
          <Box sx={{ p: 4, textAlign: 'center', color: isDarkMode ? '#888' : '#666' }}>
            <Typography variant="body2">No results found for "{searchQuery}"</Typography>
          </Box>
        ) : searchQuery && isSearching ? (
          <Box sx={{ p: 4, textAlign: 'center' }}>
            <Spin size="small" />
            <Typography variant="caption" sx={{ display: 'block', mt: 1, color: isDarkMode ? '#888' : '#666' }}>
              Searching...
            </Typography>
          </Box>
        ) : !hasLoadedConversations && flatNodes.length === 0 ? (
          // Conversations have not been committed for this project yet.  The
          // tree memo returns [] in this window (it holds the last tree, which
          // is empty on a cold start), so without this branch the sidebar
          // renders as a blank panel with no indication anything is happening.
          // Gated on flatNodes.length === 0 so a project that already has rows
          // on screen — e.g. from the IDB preload while the server sync runs —
          // keeps showing them rather than flipping to a spinner.
          <Box sx={{ p: 4, textAlign: 'center' }}>
            <Spin size="small" />
            <Typography variant="caption" sx={{ display: 'block', mt: 1, color: isDarkMode ? '#888' : '#666' }}>
              Loading conversations…
            </Typography>
          </Box>
        ) : hasLoadedConversations && flatNodes.length === 0 ? (
          // Genuinely empty: the list has loaded and there is nothing in it.
          // Previously indistinguishable from the loading case above — both
          // rendered as an empty panel.
          <Box sx={{ p: 4, textAlign: 'center', color: isDarkMode ? '#888' : '#666' }}>
            <Typography variant="body2">No conversations yet</Typography>
            <Typography variant="caption" sx={{ display: 'block', mt: 0.5, opacity: 0.8 }}>
              Start a new chat to begin.
            </Typography>
          </Box>
        ) : (
          <div ref={attachTreeContainer} style={{ flexGrow: 1, overflow: 'hidden', paddingTop: 8, display: 'flex', flexDirection: 'column', minHeight: 0, position: 'relative' }}>
            {/* Root-level drop zone: visible only during drag when first item is a folder */}
            {customDragState.isDragging && flatNodes.length > 0 && flatNodes[0].isFolder && (
              <div
                data-root-drop-zone="true"
                style={{
                  height: 8,
                  flexShrink: 0,
                  marginLeft: 12,
                  marginRight: 12,
                  marginBottom: 2,
                  borderBottom: '2px solid transparent',
                  transition: 'border-color 0.15s, box-shadow 0.15s',
                  borderRadius: 1,
                  cursor: 'default',
                }}
              />
            )}
            <FixedSizeList
              height={treeContainerHeight}
              width="100%"
              // No sideways scrolling: a horizontal scrollbar appearing and
              // disappearing changes the viewport height and, at the bottom,
              // re-clamps the scroll position on every flip.
              style={{ overflowX: 'hidden' }}
              ref={virtualListRef}
              itemCount={chatListItemCount(flatNodes.length)}
              itemSize={rowHeight}
              overscanCount={8}
              className="chat-history-tree"
              onScroll={({ scrollOffset }) => {
                listScrollOffsetRef.current = scrollOffset;
                setListScrollOffset(scrollOffset);
              }}
              itemKey={(index) => isChatListFooterRow(index, flatNodesRef.current.length)
                ? '__chat-list-footer__'
                : flatNodesRef.current[index].id}
              itemData={{
                renderRow: (index: number, rowStyle: React.CSSProperties) => {
                // Footer row. Checked before indexing flatNodes — this index is
                // past the end of that array.
                if (isChatListFooterRow(index, flatNodesRef.current.length)) {
                  const box = chatListFooterBox(flatNodesRef.current.length, rowHeight, treeContainerHeight);
                  return (
                    <div data-testid="chat-list-footer" style={{
                      ...rowStyle,
                      top: box.top,
                      height: box.height,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      gap: 8,
                      boxSizing: 'border-box',
                    }}>
                      <Button variant="outlined" startIcon={<DownloadIcon />} onClick={handleExportConversations} size="small">Export</Button>
                      <Button variant="outlined" startIcon={<UploadIcon />} onClick={handleImportConversations} size="small">Import</Button>
                    </div>
                  );
                }
                const flat = flatNodesRef.current[index];
                if (flat.hiddenChildren && flat.hiddenChildrenOf) {
                  // Under a folded parent: what its hidden children are
                  // doing.  Click to list them again.
                  const foldedParentId = flat.hiddenChildrenOf;
                  const partColor = {
                    running: '#1890ff', unread: isDarkMode ? '#3fb950' : '#116329', idle: 'var(--z-text-faint)',
                  };
                  return (
                    <div data-testid="hidden-children-summary" title="Show child conversations"
                      onClick={() => handleSetChildFold(foldedParentId, 'open')}
                      style={{
                        ...rowStyle, display: 'flex', alignItems: 'center', gap: 10, boxSizing: 'border-box',
                        padding: `0 8px 0 ${20 + flat.depth * 20}px`, fontSize: 11,
                        cursor: 'pointer', userSelect: 'none',
                      }}>
                      {renderChainRails(index)}
                      {hiddenSummaryParts(flat.hiddenChildren).map(part => (
                        <span key={part.kind} style={{ color: partColor[part.kind] }}>{part.text}</span>
                      ))}
                      <span style={{ color: 'var(--z-text-faint)' }}>hidden</span>
                      {flat.hiddenLatest && (
                        <span data-testid="hidden-children-latest"
                          title={`Newest activity among them: “${flat.hiddenLatest.title || 'untitled'}”, ${formatAbsolute(flat.hiddenLatest.at)}`}
                          style={{ marginLeft: 'auto', color: 'var(--z-text-faint)', fontVariantNumeric: 'tabular-nums' }}>
                          ↳ {formatRelativeShort(flat.hiddenLatest.at)}
                        </span>
                      )}
                    </div>
                  );
                }
                if (flat.chainFold) {
                  // The folded middle of a long handoff chain.  Click to
                  // list the segments; when listed, click to fold again.
                  const fold = flat.chainFold;
                  return (
                    <div data-testid="chain-fold" data-expanded={fold.expanded ? 'true' : 'false'}
                      title={fold.expanded ? 'Fold these segments' : 'Show these segments'}
                      onClick={() => handleToggleChain(fold.rootId)}
                      style={{
                        ...rowStyle, display: 'flex', alignItems: 'center', gap: 6, boxSizing: 'border-box',
                        padding: `0 8px 0 ${20 + flat.depth * 20}px`, fontSize: 11,
                        color: 'var(--z-text-faint)', cursor: 'pointer', userSelect: 'none',
                      }}>
                      {renderChainRails(index)}
                      <span>{fold.expanded ? '▾' : '▸'}</span>
                      <span>{chainFoldLabel(fold)}</span>
                    </div>
                  );
                }
                if (flat.isDivider) {
                  return (
                    <div data-testid="unfiled-divider" style={{
                      ...rowStyle, display: 'flex', alignItems: 'center', gap: 6,
                      boxSizing: 'border-box',
                      padding: '0 8px 0 12px', fontSize: 10.5, letterSpacing: '0.06em',
                      textTransform: 'uppercase', color: 'var(--z-text-faint)',
                      userSelect: 'none', pointerEvents: 'none',
                    }}>
                      <span>{(flat.dividerCount ?? 0).toLocaleString()} unfiled</span>
                      <span style={{ flex: 1, height: 1, background: 'var(--z-border)' }} />
                    </div>
                  );
                }
                const node = flat.node;
                const isFolder = flat.isFolder;
                const nodeId = flat.id;

                const taskPlan = isFolder ? node.taskPlan : null;
                const isTaskPlanFolder = Boolean(taskPlan);
                let taskPlanProgress: string | undefined;
                if (isTaskPlanFolder && node.children) {
                  const dels = node.children.filter((c: any) => c.delegateMeta?.role === 'delegate');
                  if (dels.length > 0) {
                    const done = dels.filter((c: any) => c.delegateMeta?.status === 'crystal').length;
                    taskPlanProgress = `${done}/${dels.length}`;
                  }
                }

                const delegateMeta = !isFolder ? node.delegateMeta : null;
                let delegateStatus: DelegateStatus | 'orchestrator' | null = null;
                if (delegateMeta) {
                  delegateStatus = delegateMeta.role === 'orchestrator' ? 'orchestrator' : (delegateMeta.status || null);
                }

                let labelText = node.name || 'Untitled';
                if (delegateStatus && !isFolder) labelText = labelText.replace(/^[\p{Emoji_Presentation}\p{Extended_Pictographic}]\s*/u, '');
                if (isTaskPlanFolder) labelText = labelText.replace(/^⚡\s*/, '');

                const isPinned = isFolder
                  ? pinnedFolders.has(nodeId)
                  : nodeId.startsWith('conv-') && pinnedConversations.has(nodeId.substring(5));
                const isCurrentItem = isFolder
                  ? false : nodeId.startsWith('conv-') && nodeId.substring(5) === highlightedConversationId;
                const isTargetFolder = isTargetFolderRow(isFolder, nodeId, currentFolderId);
                // Effective-global: the globe affordance and "This project only"
                // menu label reflect inherited globalness (own flag OR any
                // ancestor folder global), matching the visibility model — a
                // child of a global folder is already shared cross-project even
                // with its own isGlobal false, so it should read as global here.
                const isGlobalItem = isFolder
                  ? folderIsEffectivelyGlobal(node.folder, folders)
                  : conversationIsEffectivelyGlobal(node.conversation, folders);
                // Global *only* by inheritance: effectively global, but the
                // node's own isGlobal flag is false (it inherits from an
                // ancestor folder).  Toggling such a node's own flag is a
                // no-op for visibility — it stays shared via the ancestor —
                // so the menu disables the toggle with an explanatory tooltip
                // and directs the user to unshare the parent instead.
                const ownGlobalFlag = isFolder
                  ? node.folder?.isGlobal === true
                  : node.conversation?.isGlobal === true;
                const isGlobalByInheritanceOnly = isGlobalItem && !ownGlobalFlag;
                const isEphemeralItem = !isFolder && node.conversation?.isEphemeral === true;
                const hasUnreadResponse = !isFolder && nodeId.startsWith('conv-') &&
                  node.conversation?.hasUnreadResponse && nodeId.substring(5) !== highlightedConversationId;
                const rowUnreadMark = hasUnreadResponse ? conversationUnreadMark(node.conversation) : null;
                const convId = !isFolder && nodeId.startsWith('conv-') ? nodeId.substring(5) : null;
                const isStreamingConv = !!(convId && streamingConversations.has(convId));
                // What the server's poll says this conversation waits on.  It
                // holds in any window, whether or not this one saw the turn
                // start, and is replaced on every poll.
                const rowServerWait = convId ? serverWait(convId) : null;
                // The stream-fed waits count only while this window's stream
                // is live, so a stale entry cannot outlive its stream.
                // Held for its diffs to be applied.
                const rowAwaitingApply = (isStreamingConv && isAwaitingApply(convId)) || rowServerWait === 'apply';
                // Held on the context recovery card.
                const rowAwaitingRecovery = !rowAwaitingApply
                  && ((isStreamingConv && isAwaitingRecovery(convId)) || rowServerWait === 'context');
                // A tool call waiting for approval.
                const rowAwaitingConsent = !rowAwaitingApply && !rowAwaitingRecovery
                  && ((isStreamingConv && isAwaitingConsent(convId)) || rowServerWait === 'consent');
                // Optimistic pre-binding indicator only; every terminal
                // status is reported by the gear cluster from the bindings
                // below.  This declaration was overwritten when the
                // superseded held-Set change landed, leaving the row's
                // isRunningTask prop referencing an undeclared name.
                const isRunningTaskConv = !!(convId && runningTaskConversations.has(convId));
                const rowTaskBindings = convId ? conversationTaskBindings.get(convId) : undefined;
                // Project-wide fallback for rows that are not the open
                // conversation, which is every row but one.
                const rowTaskCounts = convId
                  ? runStatusIndex.conversations[convId] : undefined;
                // Chat-started jobs for this row, and when the user last opened it.
                const rowJobs = convId ? runStatusIndex.jobs?.[convId] : undefined;
                const rowJobsSeenAt = convId ? jobsSeen[convId] : undefined;
                const conversationCount = isFolder ? node.conversationCount : 0;
                const subfolderCount = isFolder ? countDirectSubfolders(node.children) : 0;
                // Only collapsed folders aggregate; open ones show status on
                // the children.  Task-plan folders have their own progress
                // badge.  Computed here, not stored on the tree, so it
                // follows streaming / unread / run-status changes without
                // touching either tree-build path or its cache hashes.
                const folderRollup = isFolder && !flat.isExpanded && !isTaskPlanFolder
                  ? rollUpFolderStatus(node, { currentConversationId, streamingIds: streamingConversations,
                      isWaitingOnUser: (id: string) => isAwaitingRecovery(id) || isAwaitingConsent(id),
                      isAwaitingConsent,
                      isAwaitingApply,
                      serverWait,
                      runStatusCounts: runStatusIndex.conversations })
                  : null;
                const openBeadCount = isFolder ? 0 : (node.conversation?.openBeadCount || 0);
                const openWorkItemCount = isFolder ? 0 : (node.conversation?.openWorkItemCount || 0);
                const rowHandedOff = !isFolder && !!node.conversation?.handedOffTo;
                const rowIsContinuation = !isFolder && node.conversation?.lineageKind === 'handoff';
                const rowIsFork = !isFolder && node.conversation?.lineageKind === 'fork';
                const rowIsSpawned = !isFolder && isDirectSpawn(node.conversation);
                const rowOrdinal = !isFolder ? node.handoffOrdinal : undefined;
                const rowInBracket = !!flat.chain;
                const rowFlags = isFolder ? [] : (node.conversation?.flags || []);
                const rowFlagColor = isFolder ? null : (node.conversation?.flagColor || null);
                const isEditingNode = editingId === (isFolder ? nodeId : nodeId.substring(5));

                const handleCustomMouseDown = (e: React.MouseEvent) => {
                  const target = e.target as HTMLElement;
                  if (e.button !== 0 || target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.closest('input') || target.closest('.MuiTextField-root')) return;
                  const container = chatHistoryRef.current;
                  if (!container || !container.contains(target)) return;
                  const startX = e.clientX, startY = e.clientY;
                  pendingPressRef.current?.();
                  let down = true;
                  const detect = (me: MouseEvent) => {
                    if (!down) { document.removeEventListener('mousemove', detect); return; }
                    const gesture = classifyRowGesture(me.clientX - startX, me.clientY - startY);
                    if (gesture === 'drag') {
                      me.preventDefault();
                      startCustomDrag(nodeId, isFolder ? 'folder' : 'conversation', labelText);
                      cleanup();
                    } else if (gesture === 'select') {
                      // Horizontal motion is text selection: stop watching
                      // this press so the browser's native selection proceeds
                      // and the title can be copied.
                      cleanup();
                    }
                  };
                  const cleanup = () => { down = false; detach(); pendingPressRef.current = null; };
                  const detach = listenMouseDrag(detect, cleanup, cleanup);
                  pendingPressRef.current = cleanup;
                };

                return (
                  <div style={rowStyle} onClick={(e) => {
                    // Ignore clicks that are part of a multi-click burst so a
                    // rapid double-click doesn't re-select/navigate on the
                    // second click right before onDoubleClick opens the
                    // rename editor (see ChatTreeItem's onDoubleClick handler).
                    // This is the SINGLE click handler for the row — it also
                    // owns folder expand/collapse (previously duplicated on
                    // ChatTreeItem's own onClick, which fired redundantly on
                    // every click since that div is nested inside this one).
                    if (e.detail > 1) return;
                    // Mouseup that ends a text selection is not a click:
                    // navigating would discard the selection the user wants to copy.
                    if (hasSelectionWithin(e.currentTarget)) return;
                    // Don't navigate on icon button clicks
                    if ((e.target as HTMLElement).closest('button') || (e.target as HTMLElement).closest('.MuiIconButton-root')) return;
                    if (nodeId.startsWith('conv-')) {
                      // Move the target-folder pointer with the click, from
                      // the node we already hold.  loadConversation also sets
                      // this (ChatContext) but does so asynchronously and
                      // indirectly; the row that renders the highlight should
                      // not depend on that to stay consistent with itself.
                      setCurrentFolderId(node.conversation?.folderId ?? null);
                      handleConversationClick(nodeId.substring(5));
                    } else {
                      setCurrentFolderId(nodeId);
                      if (flat.hasChildren) {
                        setExpandedNodes(prev => {
                          const s = new Set(prev.map(String));
                          if (s.has(nodeId)) { s.delete(nodeId); } else { s.add(nodeId); }
                          return Array.from(s);
                        });
                      }
                    }
                  }}>
                    {/* Indent guide lines aligned with parent chevrons */}
                    {indentGuides[index]?.map((show, d) => show && (
                      <div
                        key={`guide-${d}`}
                        style={{
                          position: 'absolute',
                          left: 22 + d * 20,
                          top: 0,
                          bottom: 0,
                          width: 1,
                          backgroundColor: isDarkMode ? 'rgba(255,255,255,0.12)' : 'rgba(0,0,0,0.12)',
                          pointerEvents: 'none',
                        }}
                      />
                    ))}
                    {renderChainRails(index)}
                    <ChatTreeItem
                      nodeId={nodeId} labelText={labelText} isFolder={isFolder}
                      isTaskPlanFolder={isTaskPlanFolder} taskPlanProgress={taskPlanProgress}
                      delegateStatus={delegateStatus} isPinned={isPinned}
                      isHandedOff={rowHandedOff} isHandoffContinuation={rowIsContinuation}
                      isForkChild={rowIsFork}
                      isSpawnedChild={rowIsSpawned}
                      handoffOrdinal={rowOrdinal}
                      inHandoffBracket={rowInBracket}
                      isCurrentItem={isCurrentItem} isGlobalItem={isGlobalItem}
                      isEphemeralItem={isEphemeralItem}
                      isStreaming={isStreamingConv && !rowAwaitingApply && !rowAwaitingRecovery && !rowAwaitingConsent} hasUnreadResponse={hasUnreadResponse}
                      unreadMark={rowUnreadMark}
                      awaitingApply={rowAwaitingApply}
                      awaitingRecovery={rowAwaitingRecovery}
                      awaitingConsent={rowAwaitingConsent}
                      activityAt={isStreamingConv && convId ? getProcessingActivityAt(convId) : undefined}
                      isRunningTask={isRunningTaskConv}
                      taskBindings={rowTaskBindings}
                      taskStatusCounts={rowTaskCounts}
                      jobs={rowJobs} jobsSeenAt={rowJobsSeenAt}
                      isGlobalByInheritanceOnly={isGlobalByInheritanceOnly}
                      openBeadCount={openBeadCount} openWorkItemCount={openWorkItemCount}
                      conversationCount={conversationCount} subfolderCount={subfolderCount}
                      folderRollup={folderRollup}
                      isTargetFolder={isTargetFolder}
                      flags={rowFlags} flagColor={rowFlagColor}
                      lastActiveAt={isFolder ? undefined : (node.conversation?.lastActiveAt || node.conversation?.lastAccessedAt || undefined)}
                      onToggleFlag={handleToggleFlag} onSetFlagColor={handleSetFlagColor}
                      onEdit={handleEdit} onDelete={handleDelete} onInfo={handleShowInfo} onAddChat={handleAddChat}
                      onExport={handleExportConversation} onPin={togglePin}
                      onConfigure={handleConfigureFolder} onFork={handleForkConversation} onHandoff={handleHandoffConversation}
                      onCompress={handleCompressConversation} onMove={handleMoveConversation}
                      onDelegateRetry={delegateStatus === 'failed' || delegateStatus === 'interrupted' ? handleDelegateRetry : undefined}
                      onDelegateSkip={delegateStatus === 'failed' || delegateStatus === 'interrupted' ? handleDelegateSkip : undefined}
                      onSwarmRecovery={isTaskPlanFolder ? handleSwarmRecovery : undefined}
                      onOpenMoveMenu={handleOpenMoveMenu} onToggleGlobal={handleToggleGlobal}
                      onMoveToProject={handleOpenMoveToProjectMenu}
                      onCopyToProject={handleOpenCopyToProjectMenu}
                      onCreateSubfolder={handleCreateSubfolder}
                      onPromoteEphemeral={(id) => promoteEphemeralToRetained(id.startsWith('conv-') ? id.substring(5) : id)}
                      isEditing={isEditingNode} editValue={editValue}
                      onEditChange={handleEditChange} onEditSubmit={handleEditSubmit}
                      onMouseDown={handleCustomMouseDown}
                      depth={flat.depth} isExpanded={flat.isExpanded}
                      hasChildren={flat.hasChildren}
                      childSummary={flat.childSummary} childFold={flat.childFold}
                      onSetChildFold={handleSetChildFold} onExpandDescendants={handleExpandDescendants}
                      style={{
                        cursor: customDragState.isDragging && customDragState.draggedNodeId === nodeId ? 'grabbing' : 'default',
                        opacity: customDragState.isDragging && customDragState.draggedNodeId === nodeId ? 0.6 : 1,
                        ...(isTaskPlanFolder ? { borderLeft: '3px solid #6366f1' } : {}),
                      }}
                    />
                  </div>
                );
                },
              }}
            >
              {VirtualRow}
            </FixedSizeList>
            {/* Bottom fade: content continues below the fold. Needed because a
                row can align flush with the container edge, which otherwise
                reads as the end of the list. */}
            {chatListHasMoreBelow(listScrollOffset, chatListItemCount(flatNodes.length), rowHeight, treeContainerHeight) && (
              <div
                data-chat-list-bottom-fade="true"
                style={{
                  position: 'absolute', left: 0, right: 0, bottom: 0, height: 24,
                  pointerEvents: 'none',
                  background: isDarkMode
                    ? 'linear-gradient(to bottom, rgba(20,20,20,0), rgba(20,20,20,0.92))'
                    : 'linear-gradient(to bottom, rgba(255,255,255,0), rgba(255,255,255,0.94))',
                }}
              />
            )}
          </div>
        )}

        {/* Render the move menu */}
        <MoveToFolderMenu
          anchorEl={moveToMenuState.anchorEl}
          open={Boolean(moveToMenuState.anchorEl)}
          onClose={handleCloseMoveMenu}
          folders={folders}
          onMove={handleMoveConversation}
          onMoveFolder={handleMoveFolder}
          nodeId={moveToMenuState.nodeId}
        />

        {/* Move to project menu */}
        <MoveToProjectMenu
          anchorEl={moveToProjectMenuState.anchorEl}
          open={Boolean(moveToProjectMenuState.anchorEl)}
          onClose={() => setMoveToProjectMenuState({ anchorEl: null, nodeId: null, mode: 'move' })}
          projects={projects}
          currentProjectId={currentProject?.id}
          onMoveToProject={handleMoveToProject}
          nodeId={moveToProjectMenuState.nodeId}
        />
      </Box>

      {/* Export modal - only for conversations, not folders */}
      {exportConversationId && (
        <ExportConversationModal visible={showExportModal} conversationId={exportConversationId} onClose={() => { setShowExportModal(false); setExportConversationId(null); }} />
      )}

      {/* Conversation Info modal — id, project id, and storage statistics */}
      {infoConversationId && (
        <ConversationInfoModal
          visible={!!infoConversationId}
          conversationId={infoConversationId}
          conversation={conversations.find(c => c.id === infoConversationId) || null}
          projectId={currentProject?.id}
          onClose={() => setInfoConversationId(null)}
        />
      )}
      {/* Swarm Recovery Modal */}
      {swarmRecoveryFolder && (
        <Modal
          title={`🔧 Swarm Recovery: ${swarmRecoveryFolder.name?.replace(/^⚡\s*/, '')}`}
          open={showSwarmRecovery}
          onCancel={() => { setShowSwarmRecovery(false); setSwarmRecoveryFolderId(null); }}
          footer={null}
          width={480}
        >
          <SwarmRecoveryPanel
            groupId={swarmRecoveryFolder.id}
            planStatus={swarmRecoveryFolder.taskPlan?.status || 'unknown'}
            planName={swarmRecoveryFolder.taskPlan?.name || swarmRecoveryFolder.name || ''}
            delegates={(() => {
              // Build delegate info from conversations in this folder
              const folderConvs = conversationsRef.current.filter(c => c.folderId === swarmRecoveryFolder.id);
              return folderConvs
                .filter(c => c.delegateMeta?.role === 'delegate')
                .map(c => ({
                  id: c.delegateMeta!.delegate_id || c.id,
                  name: c.title.replace(/^[\p{Emoji_Presentation}\p{Extended_Pictographic}]\s*/u, ''),
                  emoji: (() => {
                    const match = c.title.match(/^([\p{Emoji_Presentation}\p{Extended_Pictographic}])/u);
                    return match ? match[1] : '🔵';
                  })(),
                  status: c.delegateMeta!.status,
                  hasCrystal: c.delegateMeta!.status === 'crystal',
                }));
            })()}
            onActionComplete={() => {
              // Trigger a polling cycle to pick up the status change
              setTimeout(() => {
                setShowSwarmRecovery(false);
                setSwarmRecoveryFolderId(null);
              }, 1000);
            }}
          />
        </Modal>
      )}

      {/* Health Debug Modal */}
      <ConversationHealthDebugModal
        visible={showHealthDebug}
        onClose={() => setShowHealthDebug(false)}
      />
    </>
  );
};

/**
 * Error boundary wrapping MUIChatHistory so sidebar crashes (circular
 * folder references, corrupted data, etc.) show a retry button instead
 * of killing the entire application.
 */
class ChatHistoryErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { hasError: boolean; error: Error | null }
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false, error: null };
  }
  static getDerivedStateFromError(error: Error) {
    return { hasError: true, error };
  }
  componentDidCatch(error: Error, info: React.ErrorInfo) {
    console.error('💥 Chat sidebar crashed:', error.message, info.componentStack?.slice(0, 500));
  }
  render() {
    if (this.state.hasError) {
      return (
        <Box sx={{ p: 2, textAlign: 'center', color: 'text.secondary' }}>
          <Typography variant="body2" sx={{ mb: 1 }}>
            Sidebar encountered an error
          </Typography>
          <Button size="small" variant="outlined"
            onClick={() => this.setState({ hasError: false, error: null })}>
            Retry
          </Button>
        </Box>
      );
    }
    return this.props.children;
  }
}

export default function SafeMUIChatHistory() {
  return <ChatHistoryErrorBoundary><MUIChatHistory /></ChatHistoryErrorBoundary>;
}
