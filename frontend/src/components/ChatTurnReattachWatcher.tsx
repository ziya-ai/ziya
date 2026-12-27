/**
 * Reattaches the viewed conversation to a chat turn the server is still
 * running (or finished while nobody was watching).
 *
 * Fires when the viewed conversation changes and on first load.  Renders
 * nothing.  Lives beside FeedbackRecoveryWatcher for the same reason: it
 * needs conversation state and the send pipeline, and must not re-render
 * the composer on every conversation mutation.
 *
 * Sequence per candidate conversation:
 *   1. GET /api/chat/turn/{id} — 404 means nothing to do (the common case).
 *   2. Probe other tabs in this browser; an owner replies with
 *      'streaming-state', which ChatContext turns into a streaming mark.
 *   3. decideReattach() with the fresh local facts.
 *   4. send({ reattach: true }) — the ordinary pipeline, sourced from
 *      GET /api/chat/turn/{id}/stream instead of POST /api/chat.
 *
 * See design/consent-runtime.md §Chat turn relay.
 */
import React, { useEffect, useRef } from 'react';
import { message as uiMessage } from 'antd';
import { useActiveChat } from '../context/ActiveChatContext';
import { useConversationList } from '../context/ConversationListContext';
import { useSendPayload } from '../hooks/useSendPayload';
import { projectSync } from '../utils/projectSync';
import {
  ACTIVE_CHAT_TURNS_EVENT,
  CHAT_TURN_ORPHANED_EVENT,
  HIDDEN_TURN_POLL_MS,
  ORPHAN_RECLAIM_DELAY_MS,
  ORPHAN_RECLAIM_JITTER_MS,
  SERVER_TURN_POLL_MS,
  backgroundReattachCandidates,
  decideReattach,
  fetchActiveChatTurns,
  fetchChatTurnStatus,
  fetchChatTurnStatuses,
  orphanTakeoverAllowed,
  postTurnWatch,
  probeOtherTabs,
  serverTurnCandidates,
  unattachedServerTurnIds,
} from '../utils/chatTurnReattach';
import { setViewedConversation } from '../utils/chatTurnMux';
import { bumpFlightCounter, heapSharePct } from '../utils/flightRecorder';
import {
  CHAT_STREAM_BROKEN_EVENT,
  RECOVERY_DELAYS_MS,
  StreamBrokenDetail,
  decideBreakRecovery,
  interruptedPartialMessage,
  probeTurn,
} from '../utils/streamBreakRecovery';
import {
  AUTO_RESUME_DELAYS_MS,
  CHAT_TURN_FAILED_EVENT,
  TurnFailedDetail,
  announceTurnFailed,
  causeIsResumable,
  planAutoResume,
} from '../utils/turnAutoResume';
import { deleteMessage, messageLocator, ownerProjectId } from '../api/conversationSyncApi';

export const ChatTurnReattachWatcher: React.FC = () => {
  const {
    currentConversationId, currentMessages, streamingConversations,
    addStreamingConversation, removeStreamingConversation, addMessageToConversation,
  } = useActiveChat();
  const { hasLoadedConversations, conversations, setConversations } = useConversationList();
  const { send } = useSendPayload();

  // Streams of conversations that are not on screen share one connection
  // (design/chat-turn-mux.md, Stage 2).
  useEffect(() => {
    setViewedConversation(currentConversationId || null);
  }, [currentConversationId]);

  // Read at decision time, not captured at effect time: the probe wait
  // is exactly when another tab's reply may change these.
  const streamingRef = useRef(streamingConversations);
  streamingRef.current = streamingConversations;
  const messagesRef = useRef(currentMessages);
  messagesRef.current = currentMessages;
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;
  const currentIdRef = useRef(currentConversationId);
  currentIdRef.current = currentConversationId;
  // A reattached turn is live in this tab exactly as a sent one is, so it
  // carries the same streaming mark: Stop button, probe replies, relay to
  // other tabs, and the 'streaming-ended' that releases their mirrors
  // (removeStreamingConversation posts nothing for an id never marked).
  // Via a ref: removeStreamingConversation changes identity on every
  // conversation switch and must not re-run the effects below.
  const markRef = useRef({ add: addStreamingConversation, remove: removeStreamingConversation });
  markRef.current = { add: addStreamingConversation, remove: removeStreamingConversation };
  const addMessageRef = useRef(addMessageToConversation);
  addMessageRef.current = addMessageToConversation;
  const setConversationsRef = useRef(setConversations);
  setConversationsRef.current = setConversations;

  // Turn ids this tab has already reattached to.  A turn id is minted per
  // server-side turn, so this is exact: the same conversation can be
  // reattached again later for a NEW turn.
  const reattachedRef = useRef<Set<string>>(new Set());
  // Serialises concurrent checks for the same conversation (rapid switching).
  const inFlightRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    const conversationId = currentConversationId;
    if (!conversationId || !hasLoadedConversations) return;
    if (inFlightRef.current.has(conversationId)) return;
    inFlightRef.current.add(conversationId);
    let stale = false;
    // Only a mark THIS path set is released on failure.  The conversation
    // may carry another tab's mirror mark, which is not ours to remove.
    let marked = false;

    (async () => {
      try {
        const status = await fetchChatTurnStatus(conversationId);
        if (stale || !status) return;
        // Cheap early exit before the probe wait.
        if (streamingRef.current.has(conversationId)) return;

        await probeOtherTabs((t, p) => projectSync.post(t, p), conversationId);
        if (stale) return;

        const decision = decideReattach(
          status, messagesRef.current,
          streamingRef.current.has(conversationId), reattachedRef.current,
        );
        if (!decision.reattach) {
          console.log(`📡 REATTACH: skip ${conversationId.slice(0, 8)} — ${decision.reason}`);
          return;
        }
        reattachedRef.current.add(decision.turnId);
        console.log(`📡 REATTACH: resuming turn ${decision.turnId.slice(0, 8)} for ${conversationId.slice(0, 8)}`);
        markRef.current.add(conversationId);
        marked = true;
        await send({
          conversationId,
          question: decision.question,
          messages: messagesRef.current.filter(m => !m.muted),
          reattach: true,
          includeReasoning: true,
        });
      } catch (e) {
        console.warn('📡 REATTACH: failed', e);
        if (marked) markRef.current.remove(conversationId);
      } finally {
        inFlightRef.current.delete(conversationId);
      }
    })();

    return () => { stale = true; };
  }, [currentConversationId, hasLoadedConversations, send]);

  // Reload sweep, once per page load: resubscribe to turns in conversations
  // this tab is NOT showing.  The effect above only covers the viewed one,
  // so before this a turn running elsewhere (typically parked in a
  // job_wait / shadow_wait) had no subscriber after a reload, hit the
  // relay's disconnect grace timer (60 s) and was cancelled.
  const sweptRef = useRef(false);
  useEffect(() => {
    if (!hasLoadedConversations || sweptRef.current) return;
    sweptRef.current = true;
    (async () => {
      const statuses = await fetchChatTurnStatuses();
      const candidates = backgroundReattachCandidates(
        statuses, currentIdRef.current, conversationsRef.current);
      if (candidates.length === 0) return;
      // One probe window for all of them, not 250 ms each.
      for (const c of candidates) {
        projectSync.post('streaming-probe', { conversationId: c.status.conversation_id });
      }
      await new Promise(resolve => setTimeout(resolve, 250));
      for (const c of candidates) {
        const id = c.status.conversation_id;
        // The user may have opened it during the probe; that path owns it now.
        if (id === currentIdRef.current || inFlightRef.current.has(id)) continue;
        const decision = decideReattach(
          c.status, c.messages, streamingRef.current.has(id), reattachedRef.current);
        if (!decision.reattach) {
          console.log(`📡 REATTACH: sweep skip ${id.slice(0, 8)} — ${decision.reason}`);
          continue;
        }
        reattachedRef.current.add(decision.turnId);
        inFlightRef.current.add(id);
        console.log(`📡 REATTACH: sweep resuming turn ${decision.turnId.slice(0, 8)} for ${id.slice(0, 8)}`);
        markRef.current.add(id);
        // Not awaited: each background stream runs concurrently.
        send({
          conversationId: id,
          question: decision.question,
          messages: c.messages.filter(m => !m.muted),
          reattach: true,
          includeReasoning: true,
          isStreamingToCurrentConversation: false,
        })
          .catch(e => {
            console.warn('📡 REATTACH: sweep failed', e);
            markRef.current.remove(id);
          })
          .finally(() => inFlightRef.current.delete(id));
      }
    })().catch(e => console.warn('📡 REATTACH: sweep failed', e));
  }, [hasLoadedConversations, send]);

  // Turns the SERVER started (a post from another conversation, a spawned
  // child) have no tab that sent them.  A visible tab finds them here and
  // attaches through the ordinary pipeline, which is what gives the row
  // its spinner, the conversation its live text and Stop, and the row its
  // unread check when the turn ends.
  useEffect(() => {
    if (!hasLoadedConversations) return;
    let stopped = false;
    let busy = false;
    let lastRun = 0;

    const run = async () => {
      if (stopped || busy) return;
      // A hidden tab attaches to nothing; it only renews its watch.
      const hidden = document.hidden;
      if (hidden && Date.now() - lastRun < HIDDEN_TURN_POLL_MS) return;
      busy = true;
      lastRun = Date.now();
      try {
        const statuses = await fetchActiveChatTurns();
        if (stopped) return;
        const known = serverTurnCandidates(statuses, conversationsRef.current);
        // Turns off screen are watched, not attached to: the server saves
        // their answers, and each attach holds the turn's text in this tab.
        postTurnWatch(unattachedServerTurnIds(
          known, hidden ? null : currentIdRef.current,
          id => streamingRef.current.has(id) || inFlightRef.current.has(id)));
        if (hidden) return;
        // For ChatContext, which settles finished spawned children from it.
        window.dispatchEvent(new CustomEvent(ACTIVE_CHAT_TURNS_EVENT, { detail: { statuses } }));
        const fresh = (id: string, turnId: string) =>
          !streamingRef.current.has(id) && !inFlightRef.current.has(id)
          && !reattachedRef.current.has(turnId);
        const candidates = known.filter(c =>
          c.status.conversation_id === currentIdRef.current
          && fresh(c.status.conversation_id, c.status.turn_id));
        if (candidates.length === 0) return;
        // One tab owns each stream; the others mirror it.
        for (const c of candidates) {
          projectSync.post('streaming-probe', { conversationId: c.status.conversation_id });
        }
        await new Promise(resolve => setTimeout(resolve, 250));
        if (stopped) return;
        for (const c of candidates) {
          const id = c.status.conversation_id;
          if (!fresh(id, c.status.turn_id)) continue;
          const viewed = id === currentIdRef.current;
          // Left during the probe: the next poll watches it.
          if (!viewed) continue;
          const messages = viewed ? messagesRef.current : c.messages;
          const decision = decideReattach(c.status, messages, false, reattachedRef.current);
          if (!decision.reattach) continue;
          reattachedRef.current.add(decision.turnId);
          inFlightRef.current.add(id);
          console.log(`📡 REATTACH: attaching to server turn ${decision.turnId.slice(0, 8)} for ${id.slice(0, 8)}`);
          markRef.current.add(id);
          // Not awaited: each stream runs concurrently.
          send({
            conversationId: id,
            question: decision.question,
            messages: messages.filter(m => !m.muted),
            reattach: true,
            includeReasoning: true,
            isStreamingToCurrentConversation: viewed,
          })
            .catch(e => {
              console.warn('📡 REATTACH: server turn attach failed', e);
              markRef.current.remove(id);
            })
            .finally(() => inFlightRef.current.delete(id));
        }
      } finally {
        busy = false;
      }
    };

    const tick = () => { void run(); };
    const timer = setInterval(tick, SERVER_TURN_POLL_MS);
    tick();
    return () => { stopped = true; clearInterval(timer); };
  }, [hasLoadedConversations, send]);

  // A tab this one was mirroring went away mid-turn.  ChatContext has
  // already released the mirror mark; take the turn over if the server is
  // still running it, whether or not the conversation is on screen.
  // Without this the turn ran on with no viewer and its answer reached
  // history only when some tab next opened the conversation.
  useEffect(() => {
    const timers = new Set<ReturnType<typeof setTimeout>>();

    const reclaim = async (id: string) => {
      // Another mirror claimed it during the delay, or the owner reloaded
      // and reattached: its 'streaming-state' has marked it here again.
      if (streamingRef.current.has(id) || inFlightRef.current.has(id)) return;
      // A tab short of heap does not take a turn over: the replay would
      // end the tab, and with it every turn it already follows.
      const heapPct = heapSharePct();
      if (!orphanTakeoverAllowed(heapPct)) {
        bumpFlightCounter('orphanDeclined');
        console.warn(`📡 REATTACH: orphaned turn for ${id.slice(0, 8)} not taken over — JS heap at ${heapPct}% of its limit`);
        return;
      }
      inFlightRef.current.add(id);
      let marked = false;
      try {
        const status = await fetchChatTurnStatus(id);
        // Only a turn still running.  A finished one is left to the
        // per-conversation path, which runs when it is next opened.
        if (!status || !status.active) return;
        if (streamingRef.current.has(id)) return;
        const viewed = id === currentIdRef.current;
        // A server-started turn off screen needs no stream here: the
        // server saves its answer.  Watch it so it keeps its viewer.
        if (status.server_authored && !viewed) {
          postTurnWatch([id]);
          return;
        }
        const messages = viewed
          ? messagesRef.current
          : (conversationsRef.current.find(c => c.id === id)?.messages ?? []);
        const decision = decideReattach(status, messages, false, reattachedRef.current);
        if (!decision.reattach) {
          console.log(`📡 REATTACH: orphan skip ${id.slice(0, 8)} — ${decision.reason}`);
          return;
        }
        reattachedRef.current.add(decision.turnId);
        console.log(`📡 REATTACH: taking over orphaned turn ${decision.turnId.slice(0, 8)} for ${id.slice(0, 8)}`);
        markRef.current.add(id);
        marked = true;
        await send({
          conversationId: id,
          question: decision.question,
          messages: messages.filter(m => !m.muted),
          reattach: true,
          includeReasoning: true,
          isStreamingToCurrentConversation: viewed,
        });
      } catch (e) {
        console.warn('📡 REATTACH: orphan takeover failed', e);
        if (marked) markRef.current.remove(id);
      } finally {
        inFlightRef.current.delete(id);
      }
    };

    const onOrphaned = (e: Event) => {
      const id = (e as CustomEvent<{ conversationId?: string }>).detail?.conversationId;
      if (!id) return;
      const t = setTimeout(() => { timers.delete(t); void reclaim(id); },
        ORPHAN_RECLAIM_DELAY_MS + Math.random() * ORPHAN_RECLAIM_JITTER_MS);
      timers.add(t);
    };
    window.addEventListener(CHAT_TURN_ORPHANED_EVENT, onOrphaned);
    return () => {
      window.removeEventListener(CHAT_TURN_ORPHANED_EVENT, onOrphaned);
      timers.forEach(t => clearTimeout(t));
    };
  }, [send]);

  // A stream's connection broke (network drop, suspend) without the turn
  // being stopped.  The turn is the server's; rejoin it rather than keep a
  // partial answer or send the question again (utils/streamBreakRecovery.ts).
  // For any conversation, on screen or not.
  const recoveriesRef = useRef<Map<string, number>>(new Map());
  useEffect(() => {
    let disposed = false;
    const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

    const recover = async (detail: StreamBrokenDetail) => {
      const id = detail.conversationId;
      // Another path is already attaching to this conversation's turn.
      if (inFlightRef.current.has(id)) return;
      inFlightRef.current.add(id);
      // Held for the whole recovery: the row and the conversation show work
      // in progress, and the poll and sweep above leave the turn alone.
      markRef.current.add(id);
      let handedOff = false;
      try {
        for (let attempt = 0; attempt < RECOVERY_DELAYS_MS.length; attempt++) {
          await sleep(RECOVERY_DELAYS_MS[attempt]);
          if (disposed) return;
          const probe = await probeTurn(id);
          if (disposed) return;
          const viewed = id === currentIdRef.current;
          const messages = viewed
            ? messagesRef.current
            : (conversationsRef.current.find(c => c.id === id)?.messages ?? []);
          const turnId = probe.status?.turn_id;
          const decision = decideBreakRecovery(probe, messages, {
            lastAttempt: attempt >= RECOVERY_DELAYS_MS.length - 1,
            priorRecoveries: turnId ? (recoveriesRef.current.get(turnId) ?? 0) : 0,
          });
          if (decision.action === 'wait') continue;
          if (decision.action === 'reattach') {
            recoveriesRef.current.set(
              decision.turnId, (recoveriesRef.current.get(decision.turnId) ?? 0) + 1);
            reattachedRef.current.add(decision.turnId);
            console.log(`📡 REATTACH: rejoining turn ${decision.turnId.slice(0, 8)} for ${id.slice(0, 8)} after a broken stream`);
            handedOff = true;
            await send({
              conversationId: id,
              question: decision.question,
              messages: messages.filter(m => !m.muted),
              reattach: true,
              includeReasoning: true,
              isStreamingToCurrentConversation: viewed,
            });
            return;
          }
          if (decision.action === 'fallback') {
            console.log(`📡 REATTACH: broken stream for ${id.slice(0, 8)} not rejoined — ${decision.reason}`);
            const partial = interruptedPartialMessage(detail);
            if (partial) addMessageRef.current(partial, id, !viewed);
            if (probe.reachable && !probe.status) {
              // The server answers and has no such turn: send the question
              // again (utils/turnAutoResume.ts), for any conversation.
              announceTurnFailed({ conversationId: id, cause: 'no_turn' });
            } else if (!partial) {
              uiMessage.error('The connection was lost and the turn could not be rejoined.');
            }
          } else {
            console.log(`📡 REATTACH: broken stream for ${id.slice(0, 8)} left as is — ${decision.reason}`);
          }
          return;
        }
      } catch (e) {
        console.warn('📡 REATTACH: recovery after a broken stream failed', e);
        handedOff = false;
      } finally {
        inFlightRef.current.delete(id);
        // A send that ran to its end released the mark itself.
        if (!handedOff) markRef.current.remove(id);
      }
    };

    const onBroken = (e: Event) => {
      const detail = (e as CustomEvent<StreamBrokenDetail>).detail;
      if (detail?.conversationId) void recover(detail);
    };
    window.addEventListener(CHAT_STREAM_BROKEN_EVENT, onBroken);
    return () => {
      disposed = true;
      window.removeEventListener(CHAT_STREAM_BROKEN_EVENT, onBroken);
    };
  }, [send]);

  // A turn failed for a reason expected to pass (the model endpoint was
  // unreachable, the relay ended the turn on a restart or for lack of a
  // viewer).  Remove the failed attempt and send the question again, for
  // any conversation held in full (utils/turnAutoResume.ts).
  const resumeCountsRef = useRef<Map<string, number>>(new Map());
  const resumingRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    let disposed = false;
    const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
    const find = (id: string) => conversationsRef.current.find(c => c.id === id);
    const messagesOf = (id: string) =>
      id === currentIdRef.current ? messagesRef.current : (find(id)?.messages ?? []);

    const resume = async (detail: TurnFailedDetail) => {
      const id = detail.conversationId;
      if (resumingRef.current.has(id)) return;
      resumingRef.current.add(id);
      let marked = false;
      try {
        // The failed attempt's messages reach state after this event.
        await sleep(AUTO_RESUME_DELAYS_MS[0]);
        if (disposed) return;
        const peek = planAutoResume(messagesOf(id), { isShell: !!find(id)?._isShell, attempts: 0 });
        if (!peek.resume) {
          console.log(`📡 RESUME: ${id.slice(0, 8)} not sent again — ${peek.reason}`);
          return;
        }
        const countKey = `${id}:${peek.key}`;
        const attempts = resumeCountsRef.current.get(countKey) ?? 0;
        if (attempts > 0) {
          await sleep(AUTO_RESUME_DELAYS_MS[Math.min(attempts, AUTO_RESUME_DELAYS_MS.length - 1)]);
          if (disposed) return;
        }
        // The user, or another path, has started something meanwhile.
        if (streamingRef.current.has(id) || inFlightRef.current.has(id)) return;
        const allowed = causeIsResumable(detail, await probeTurn(id));
        if (disposed) return;
        const conv = find(id);
        const plan = planAutoResume(messagesOf(id), { isShell: !!conv?._isShell, attempts });
        if (!allowed.ok || !plan.resume) {
          console.log(`📡 RESUME: ${id.slice(0, 8)} not sent again — ${allowed.ok ? (plan as { reason: string }).reason : allowed.reason}`);
          return;
        }
        resumeCountsRef.current.set(countKey, attempts + 1);
        // Remove the failed attempt, on the server too: bulk-sync merges by
        // id and never removes a message (as the Retry handlers do).
        if (conv) {
          const stored = planAutoResume(conv.messages, { isShell: false, attempts: 0 });
          if (stored.resume) {
            const pid = ownerProjectId(conv);
            for (const i of stored.dropIndexes) {
              void deleteMessage(pid, id, messageLocator(conv.messages, i)).then(r => {
                if (!r.ok && r.status !== 404) console.warn('📡 RESUME: server delete of a failed message failed', r.status);
              });
            }
          }
        }
        setConversationsRef.current?.(prev => prev.map(c => {
          if (c.id !== id) return c;
          const p = planAutoResume(c.messages, { isShell: false, attempts: 0 });
          if (!p.resume || p.dropIndexes.length === 0) return c;
          return { ...c, messages: p.keep, hasUnreadResponse: false, _version: Date.now() };
        }));
        console.log(`📡 RESUME: sending ${id.slice(0, 8)} again (${allowed.reason}, attempt ${attempts + 1})`);
        markRef.current.add(id);
        marked = true;
        // Released before the send: if this attempt fails too, its event
        // arrives while the send is still being awaited.
        resumingRef.current.delete(id);
        await send({
          conversationId: id,
          question: plan.question,
          messages: plan.keep.filter(m => !m.muted),
          includeReasoning: true,
          isStreamingToCurrentConversation: id === currentIdRef.current,
        });
        marked = false;               // the send released the mark
      } catch (e) {
        console.warn('📡 RESUME: sending again failed', e);
      } finally {
        resumingRef.current.delete(id);
        if (marked) markRef.current.remove(id);
      }
    };

    const onFailed = (e: Event) => {
      const detail = (e as CustomEvent<TurnFailedDetail>).detail;
      if (detail?.conversationId) void resume(detail);
    };
    window.addEventListener(CHAT_TURN_FAILED_EVENT, onFailed);
    return () => {
      disposed = true;
      window.removeEventListener(CHAT_TURN_FAILED_EVENT, onFailed);
    };
  }, [send]);

  return null;
};
