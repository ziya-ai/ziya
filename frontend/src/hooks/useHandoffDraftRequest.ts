/**
 * useHandoffDraftRequest — ask the conversation's own model to write the
 * handoff draft as a BACKGROUND, NON-PERSISTED turn.
 *
 * Nothing is placed in the composer and nothing streams into the transcript.
 * The request carries the same history / checked files / skills / model pin
 * a normal send would (derived exactly as useSendPayload does), so the draft
 * is written from the full live context.  The MODEL is the exception: by
 * default the turn is pinned to the `medium` tier (the standard model, see
 * utils/handoffDraftModel.ts); the caller may pass another tier or null for
 * the conversation's own model.  The model saves the draft server-side with
 * handoff_write; when the stream ends we re-read the record and drop a LOCAL
 * notice into the conversation (role 'system', muted — never sent to the
 * model) with a link back to the drawer.
 *
 * The request is bounded and observable through utils/handoffDraftStore.ts:
 * an AbortController the drawer's Cancel aborts, a watchdog that abandons a
 * request with no frame for DEFAULT_LIMITS.stallMs or longer than maxMs in
 * all, and the phase from each frame.  Nothing else bounds it: the browser
 * may hold the POST in its connection queue, the server keeps the socket
 * alive through any wait, and a provider can stall.
 */
import { useCallback, useRef } from 'react';
import { v4 as uuidv4 } from 'uuid';
import { useActiveChat } from '../context/ActiveChatContext';
import { useConversationList } from '../context/ConversationListContext';
import { useProject } from '../context/ProjectContext';
import { useFolderContext } from '../context/FolderContext';
import { useStreamedContentRef } from '../context/StreamedContentContext';
import { getDiffWait } from '../utils/diffWaitStore';
import { hydrateConversationMessages } from '../utils/conversationHydration';
import { useResolvedModelPin } from './useResolvedModelPin';
import { runBackgroundTurn } from '../apis/chatApi';
import { convertKeysToStrings } from '../utils/types';
import type { Message } from '../utils/types';
import * as handoffApi from '../api/handoffApi';
import type { HandoffDocument } from '../api/handoffApi';
import { DEFAULT_DRAFT_TIER, resolveDraftTierModel, type DraftTierChoice } from '../utils/handoffDraftModel';
import { describeNoDraft } from '../utils/handoffDrafter';
import {
  beginDraft, getDraft, markAbort, noteFrame, noteResponse, setDraftController, watchdogVerdict,
  withTimeout,
} from '../utils/handoffDraftStore';

/** Instruction for the drafting turn.  The tool writes to the same record
 *  the drawer reads; the model must not create the continuation itself. */
export const DRAFT_REQUEST_PROMPT =
  "Write the handoff draft for this conversation with handoff_write(mode='replace'): " +
  'objective, current state, decisions (with turn or messageIndex references), gotchas, ' +
  'and references worth retrieving later. Do not create a new conversation and do not ' +
  'write to any file — the user commits the handoff from the UI. Reply with one sentence ' +
  'confirming the draft was saved.';

export interface DraftRequestOptions {
  /** Tier to draft on; undefined = DEFAULT_DRAFT_TIER, null = the conversation's own model. */
  tier?: DraftTierChoice;
  /** Called with the reason when the turn ends and no draft was saved. */
  onNoDraft?: (reason: string) => void;
}

export function useHandoffDraftRequest():
  (conversationId: string, opts?: DraftRequestOptions) => Promise<HandoffDocument | null> {
  const activeChat = useActiveChat();
  const { conversations } = useConversationList();
  const { checkedKeys } = useFolderContext();
  const project = useProject();
  const { resolveFor } = useResolvedModelPin();
  const streamed = useStreamedContentRef();
  const ref = useRef({ activeChat, conversations, checkedKeys, project, resolveFor, streamed });
  ref.current = { activeChat, conversations, checkedKeys, project, resolveFor, streamed };

  return useCallback(async (conversationId: string, opts: DraftRequestOptions = {}) => {
    const { activeChat: ac, conversations: convs, checkedKeys: ck, project: pj,
      resolveFor: rmp, streamed: sc } = ref.current;
    const record = convs.find(c => c.id === conversationId) ?? null;
    const ownProjectId = record?.projectId ?? null;
    const isActive = conversationId === ac.currentConversationId;
    const startedAt = Date.now();
    beginDraft(conversationId, startedAt);
    const controller = new AbortController();
    setDraftController(conversationId, controller);
    const readState = () => withTimeout(
      handoffApi.getHandoffState(conversationId, ownProjectId), 30_000,
      new Error('Reading the handoff record timed out'));
    // The conversation on screen is in memory.  Any other one (the drawer
    // opened from its sidebar row) is loaded in full: memory, then
    // IndexedDB, then the server.  A shell record holds only its first and
    // last message, so it is never offered as the source.
    let source: Message[];
    if (isActive) {
      source = ac.currentMessages;
    } else {
      const loaded = await withTimeout(hydrateConversationMessages(conversationId, {
        local: record && !record._isShell ? record : null,
        projectId: ownProjectId ?? pj.currentProject?.id,
      }), 60_000, new Error('Loading that conversation to draft its handoff timed out.'));
      if (loaded.source === 'empty') {
        throw new Error(loaded.error
          ? 'Could not load that conversation to draft its handoff.'
          : 'That conversation has no messages to draft a handoff from.');
      }
      source = loaded.messages;
    }
    const messages = source.filter(m => !m.muted);
    // A turn held for its diffs to be applied has a finished response that
    // is not a stored message until the turn ends; without it the draft
    // would miss the newest work.  Only when held: otherwise the streamed
    // text is a response still being written.
    const heldResponse = getDiffWait(conversationId)
      ? (sc.current.streamedContentMap.get(conversationId) ?? '') : '';
    if (heldResponse.trim()) {
      messages.push({ role: 'assistant', content: heldResponse, _timestamp: Date.now() } as Message);
    }
    // Pin the drafting turn to the chosen tier's model.  The conversation's
    // own pin is the fallback: the explicit "conversation model" choice, or a
    // tier table that could not be read.
    const tier = opts.tier === undefined ? DEFAULT_DRAFT_TIER : opts.tier;
    const tierModel = await withTimeout(resolveDraftTierModel(tier), 10_000, null);
    const resolvedModelPin = tierModel
      ? { model: tierModel, scope: 'conversation' as const, persistent: false }
      : rmp(conversationId);
    // The watchdog: a stall or the absolute cap aborts the fetch, which
    // ends the non-relayed server turn.  Only this request's controller is
    // judged, so a later request on the same conversation is left alone.
    const watchdog = setInterval(() => {
      const req = getDraft(conversationId)?.request;
      if (!req || req.controller !== controller || req.abortReason) return;
      const verdict = watchdogVerdict(req, Date.now());
      if (verdict) markAbort(conversationId, verdict);
    }, 1000);
    let outcome: Awaited<ReturnType<typeof runBackgroundTurn>> | null = null;
    let failure: unknown = null;
    try {
      // The window's checked files belong to the conversation it is showing.
      // Files pinned on the conversation itself are added by the server.
      outcome = await runBackgroundTurn(
        messages, DRAFT_REQUEST_PROMPT,
        isActive ? convertKeysToStrings(ck || []) : [], conversationId,
        {
          currentProject: pj.currentProject ?? null,
          activeSkillPrompts: pj.activeSkillPrompts || undefined,
          resolvedModelPin,
          signal: controller.signal,
          onResponse: () => noteResponse(conversationId),
          onFrame: evt => noteFrame(conversationId, evt),
        },
      );
    } catch (e) {
      failure = e;
    } finally {
      clearInterval(watchdog);
    }
    // Read the record whatever happened: a draft written just before an
    // abort, a dropped socket or a late error is still a draft.
    let state: handoffApi.HandoffState | null = null;
    try {
      state = await readState();
    } catch (e) {
      if (!failure) throw e;
    }
    const landed = state?.draft?.document
      && (state.draft.updatedAt ?? state.draft.generatedAt ?? 0) >= startedAt;
    if (failure && !landed) throw failure;
    if (!state) throw failure ?? new Error('Could not read the handoff record');
    if (!state.draft?.document) {
      const reason = describeNoDraft(outcome);
      console.warn('Handoff draft request ended without a draft:', reason || '(no detail)', outcome);
      opts.onNoDraft?.(reason);
      return null;
    }

    const notice: Message = {
      id: uuidv4(),
      role: 'system',
      muted: true,
      content: 'The model drafted a handoff document for this conversation.',
      _timestamp: Date.now(),
      handoffNotice: { kind: 'drafted' },
    };
    ac.addMessageToConversation(notice, conversationId, false);
    return state.draft;
  }, []);
}
