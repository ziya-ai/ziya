/**
 * HandoffDrawer — inspect, edit and commit a conversation handoff.
 *
 * A handoff is a deliberate move to a fresh conversation, not compaction:
 * the source stays whole and searchable; the continuation starts empty
 * with the document below as a per-turn prelude plus the source id for
 * full-fidelity retrieval (chat_read / chat_search).  See
 * design/conversation-handoff.md.
 *
 * The document is the LIVING DRAFT the model maintains via handoff_write;
 * the user edits the same record here.  "Open threads" is read-only — it
 * is the shared bead tree, which the continuation shares rather than
 * copies, so it is never baked into the document.
 *
 * A handoff started from the context recovery card carries the question
 * that did not fit (utils/handoffResubmit.ts): commit sends it as the
 * continuation's first message instead of leaving an idle composer.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { v4 as uuidv4 } from 'uuid';
import { Alert, Button, Checkbox, Drawer, Input, Select, Space, Spin, Tag, Tooltip, Typography, message } from 'antd';
import { useActiveChat } from '../context/ActiveChatContext';
import { useConversationList } from '../context/ConversationListContext';
import { useTheme } from '../context/ThemeContext';
import * as handoffApi from '../api/handoffApi';
import type { HandoffState } from '../api/handoffApi';
import { useHandoffDraftRequest } from '../hooks/useHandoffDraftRequest';
import { useSendPayload } from '../hooks/useSendPayload';
import { isContextOverflowError } from '../utils/handoffDrafter';
import { foldedSendRatio } from '../utils/handoffPressure';
import { clearPendingQuery, continuationFirstTurn, pendingQueryFor } from '../utils/handoffResubmit';
import { useDiffWait } from '../utils/diffWaitStore';
import {
  DRAFT_TIER_LABELS, DRAFT_TIER_ORDER, fetchModelTiers, readDraftTier, writeDraftTier,
  type DraftTierChoice, type TierInfo,
} from '../utils/handoffDraftModel';
import {
  beginDraft, cancelDraft, clearDraftOutcome, describePhase, endDraft, getDraft, useHandoffDraft,
  type DraftOutcome,
} from '../utils/handoffDraftStore';

const { Text } = Typography;

interface Props {
  conversationId: string | null;
  onClose: () => void;
}

const HandoffDrawer: React.FC<Props> = ({ conversationId, onClose }) => {
  const { isDarkMode } = useTheme();
  const {
    loadConversation, currentConversationId, streamingConversations, addMessageToConversation,
    addStreamingConversation, removeStreamingConversation,
  } = useActiveChat();
  const { conversations, setConversations } = useConversationList();
  const requestDraft = useHandoffDraftRequest();
  const { send } = useSendPayload();
  const [state, setState] = useState<HandoffState | null>(null);
  const [loading, setLoading] = useState(false);
  const [doc, setDoc] = useState('');
  const [workingSet, setWorkingSet] = useState<string[]>([]);
  const [busy, setBusy] = useState<'save' | 'commit' | null>(null);
  // Whether commit sends the question the source never answered (below).
  const [sendPending, setSendPending] = useState(true);
  // Which model writes the draft: a portable tier (default `medium`, the
  // standard model) or the conversation's own pin.  Remembered per browser.
  const [draftTier, setDraftTier] = useState<DraftTierChoice>(() => readDraftTier());
  const [tierInfo, setTierInfo] = useState<TierInfo[]>([]);
  const chooseDraftTier = (t: DraftTierChoice) => { setDraftTier(t); writeDraftTier(t); };

  const open = !!conversationId;
  // The drawer is mounted once and switched by prop.  Everything about a
  // draft REQUEST is keyed by conversation in handoffDraftStore, so a request
  // started for A is shown for A only, survives the drawer being closed, and
  // keeps its outcome until the next request.  Results of async work are
  // applied only while the drawer still shows the conversation they are for.
  const conversationIdRef = useRef<string | null>(conversationId);
  conversationIdRef.current = conversationId;
  const draftState = useHandoffDraft(conversationId);
  const drafting = draftState?.request ?? null;
  const outcome = draftState?.outcome ?? null;
  // Re-render each second while a request runs: the progress line carries
  // the time since the last frame.
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!drafting) return undefined;
    const t = setInterval(() => setTick(n => n + 1), 1000);
    return () => clearInterval(t);
  }, [drafting]);
  // The SOURCE conversation's own project, read through a ref so that
  // `reload` keeps a stable identity (every sync commit replaces
  // `conversations`; re-running the load effect would reset an
  // in-progress edit).  Every handoff call routes by it.
  const sourceProjectRef = useRef<string | null>(null);
  sourceProjectRef.current =
    (conversations.find(c => c.id === conversationId) as any)?.projectId ?? null;
  // The question the context recovery card recorded for this source, while
  // it is still the source's last one.
  const sourceMessages = (conversations.find(c => c.id === conversationId) as any)?.messages;
  const pendingQuery = pendingQueryFor(conversationId, sourceMessages);

  const reload = useCallback(async (id: string) => {
    setLoading(true);
    try {
      const s = await handoffApi.getHandoffState(id, sourceProjectRef.current);
      // The drawer moved to another conversation meanwhile: this is not its state.
      if (conversationIdRef.current !== id) return;
      setState(s);
      setDoc(s.draft?.document ?? '');
      setWorkingSet(s.additionalFiles ?? []);
    } catch (e: any) {
      if (conversationIdRef.current === id) message.error(e?.message || 'Could not load handoff state');
    } finally {
      if (conversationIdRef.current === id) setLoading(false);
    }
  }, []);

  useEffect(() => {
    setSendPending(true);
    // A failed load must not leave the previous conversation's draft editable.
    setState(null); setDoc(''); setWorkingSet([]);
    if (conversationId) reload(conversationId);
  }, [conversationId, reload]);

  // Resolved model names for the tier selector's labels (cached per page;
  // the selector works without them).
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    fetchModelTiers().then(r => { if (!cancelled) setTierInfo(r.tiers); }).catch(() => { /* labels only */ });
    return () => { cancelled = true; };
  }, [open]);

  const dirty = useMemo(() => (state?.draft?.document ?? '') !== doc, [state, doc]);
  const hasDraft = !!state?.draft?.document || doc.trim().length > 0;
  // Gate on THIS conversation streaming, not on `isStreaming`: that flag is
  // `streamingConversations.size > 0` (ChatContext), i.e. any conversation
  // in the tab.  A background turn elsewhere kept "Ask the model" disabled
  // with "Wait for the current response to finish" while the current
  // response had been finished for hours.
  //
  // A turn held for its diffs to be applied is in streamingConversations
  // too, for as long as they stay unapplied, but no model call is running.
  // The draft request goes beside it as a background turn
  // (app/utils/background_turn.py), so it does not block.
  const awaitingApply = !!useDiffWait(conversationId);
  const isStreaming = !!conversationId && streamingConversations.has(conversationId) && !awaitingApply;
  // Any conversation can be drafted, not only the one on screen: the draft
  // hook loads the messages of whichever conversation the drawer is for.
  const canRequestDraft = !!conversationId && !isStreaming;

  // The conversation is too large for even the drafting turn.  Hand the job
  // to a new, empty conversation that reads this one in windows and writes
  // its draft (app/utils/handoff_drafter.py).  No checked files: the source's
  // working set is part of what overflowed.
  const openDrafter = async (sourceId: string) => {
    const { drafter, prompt } = await handoffApi.createHandoffDrafter(sourceId, sourceProjectRef.current);
    const now = Date.now();
    setConversations(prev => (prev.some(c => c.id === drafter.id) ? prev : prev.concat([{
      ...drafter, messages: [], lastAccessedAt: now, isActive: true,
      _isShell: false, hasUnreadResponse: false,
    } as any])));
    onClose();
    loadConversation(drafter.id);
    const userMessage = { role: 'human' as const, content: prompt, _timestamp: now };
    addMessageToConversation(userMessage, drafter.id);
    addStreamingConversation(drafter.id);
    message.info('This conversation is too large to draft its own handoff. '
      + `"${drafter.title}" is reading it and will write the draft onto it.`);
    void send({
      messages: [userMessage],
      question: prompt,
      conversationId: drafter.id,
      checkedItems: [],
      isStreamingToCurrentConversation: true,
      includeReasoning: true,
    }).catch(err => {
      console.error('Handoff drafter send failed:', err);
      removeStreamingConversation(drafter.id);
    });
  };

  const startDrafter = async (id: string) => {
    try {
      await openDrafter(id);
    } catch (e2: any) {
      const text = e2?.message || 'Could not start a drafter conversation';
      endDraft(id, { kind: 'error', text });
      message.error(text);
    }
  };

  // Background, non-persisted turn on the conversation's full context.  The
  // request's progress, Cancel and outcome render from the store entry of
  // the conversation it was asked for; the draft appears here when it lands
  // and a local (muted) notice is added to the transcript by the hook.
  const askModelToDraft = async () => {
    const id = conversationId;
    if (!id) return;
    beginDraft(id);
    const here = () => conversationIdRef.current === id;
    const finish = (o: Omit<DraftOutcome, 'at'>) => endDraft(id, o);
    try {
      let reason = '';
      const draft = await requestDraft(id, { tier: draftTier, onNoDraft: r => { reason = r; } });
      if (draft) {
        finish({ kind: 'success', text: 'Handoff draft written. Review it below, edit as you like, then create the continuation.' });
        if (here()) {
          await reload(id);
          message.success('Handoff draft written');
        }
      } else {
        const text = reason
          ? `No draft was saved: ${reason}`
          : 'The model finished without saving a draft — try again or write it below.';
        finish({ kind: 'no_draft', text });
        message.warning(text, 10);
      }
    } catch (e: any) {
      const req = getDraft(id)?.request;
      const aborted = req?.abortReason ?? null;
      if (aborted === 'cancel') {
        finish({ kind: 'cancelled', text: 'Draft request cancelled.' });
      } else if (aborted) {
        const text = aborted === 'stall'
          ? (req?.responseAt == null
            ? 'The draft request was abandoned: the browser never sent it in two minutes. Every tab of '
              + 'this browser shares six connections to Ziya; close other Ziya tabs (or stop live '
              + 'conversations in them) and try again.'
            : 'The draft request was abandoned: nothing arrived from the server for two minutes. '
              + 'Try again, or draft from a separate conversation.')
          : 'The draft request was abandoned after fifteen minutes. Try again, or draft from a separate conversation.';
        finish({ kind: 'timeout', text });
        message.warning(text, 10);
      } else if (isContextOverflowError(e)) {
        finish({ kind: 'drafter', text: 'This conversation is too large to draft its own handoff. A separate '
          + 'drafter conversation is reading it and will write the draft here; reopen this drawer when it is done.' });
        await startDrafter(id);
      } else {
        const text = e?.message || 'Draft request failed';
        finish({ kind: 'error', text });
        message.error(text);
      }
    }
  };

  const saveDraft = async () => {
    if (!conversationId) return;
    setBusy('save');
    try {
      await handoffApi.editHandoffDraft(conversationId, doc, sourceProjectRef.current);
      await reload(conversationId);
      message.success(doc.trim() ? 'Draft saved' : 'Draft cleared');
    } catch (e: any) {
      message.error(e?.message || 'Save failed');
    } finally {
      setBusy(null);
    }
  };

  const commit = async () => {
    if (!conversationId || !doc.trim()) return;
    setBusy('commit');
    try {
      const res = await handoffApi.commitHandoff(
        conversationId, { document: doc, workingSet }, sourceProjectRef.current);
      const child = res.child;
      const parent = conversations.find(c => c.id === conversationId);
      const now = Date.now();
      // Insert the continuation now (same pattern as useBranchFromBead)
      // and link the source forward, so the sidebar shows the chain before
      // the next server sync.
      //
      // Not a shell: a fresh continuation has no messages BY CONSTRUCTION,
      // so its empty list is complete.  Marked `_isShell` it armed
      // SHELL_GUARD on the first send, whose recovery then had to find the
      // record on the server — and when it looked in the wrong project it
      // held the whole first turn in memory, where a reload discarded it.
      // The project is the server's: it wrote the record and knows where.
      const shell: any = {
        ...child,
        messages: [],
        projectId: child.projectId ?? (parent as any)?.projectId,
        folderId: child.folderId ?? (parent as any)?.folderId ?? null,
        lastAccessedAt: now,
        isActive: true,
        _isShell: false,
        hasUnreadResponse: false,
      };
      setConversations(prev => prev
        .map(c => (c.id === conversationId ? { ...c, handedOffTo: res.handedOffTo } as any : c))
        .concat(prev.some(c => c.id === shell.id) ? [] : [shell]));
      // Leave the trail's last item on the SOURCE: a local notice (system +
      // muted, never sent to the model) that links forward to the child.  The
      // sticky banner says the same at the top; this is what a reader who
      // scrolled to the end of the segment sees.
      addMessageToConversation({
        id: uuidv4(),
        role: 'system',
        muted: true,
        content: `Handed off to “${child.title}”.`,
        _timestamp: now,
        handoffNotice: { kind: 'handed_off', targetId: res.handedOffTo },
      }, conversationId, conversationId !== currentConversationId);
      // Read again, not from the last render: the question may have been
      // sent again in the source since the drawer drew itself.
      const resend = sendPending ? pendingQueryFor(conversationId, sourceMessages) : null;
      message.success(`Continuing in "${child.title}" — the original stays intact`
        + (resend ? '; sending your question there' : ''));
      onClose();
      loadConversation(res.handedOffTo);
      // Sent or declined, it is not offered by a later handoff of this source.
      clearPendingQuery(conversationId);
      if (resend) {
        // As a typed message is sent (SendChatContainer): the transcript
        // keeps the typed text, the model gets the attachments in front of
        // it.  The file selection is this tab's, which the recovery card has
        // already trimmed.
        const { userMessage, question } = continuationFirstTurn(resend, Date.now());
        addMessageToConversation(userMessage, res.handedOffTo);
        addStreamingConversation(res.handedOffTo);
        void send({
          messages: [{ ...userMessage, content: question }],
          question,
          conversationId: res.handedOffTo,
          images: userMessage.images,
          isStreamingToCurrentConversation: true,
          includeReasoning: true,
        }).catch(err => {
          console.error('Handoff: sending the pending question to the continuation failed:', err);
          removeStreamingConversation(res.handedOffTo);
        });
      }
    } catch (e: any) {
      message.error(e?.message || 'Could not create continuation');
    } finally {
      setBusy(null);
    }
  };

  const pressurePct = state?.contextPressure != null ? Math.round(state.contextPressure * 100) : null;
  const sentRatio = foldedSendRatio(state?.contextPressure, state?.sentPressure);
  const sentPct = sentRatio !== null ? Math.round(sentRatio * 100) : null;
  const muted = isDarkMode ? '#94a3b8' : '#64748b';

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={640}
      // The body is a flex column so the document editor (the one section
      // that can grow) takes every pixel the viewport offers.  With a fixed
      // autoSize row cap the textarea scrolled internally at ~24 lines and
      // left the lower half of a tall screen blank.  No section shrinks: the
      // lists below the editor are capped and scroll inside themselves, and
      // when the viewport is still too short the body scrolls (antd's
      // default) rather than one section being drawn over another.
      styles={{ body: { display: 'flex', flexDirection: 'column', minHeight: 0 } }}
      title={
        <Space direction="vertical" size={0}>
          <span>Hand off: {state?.title || '…'}</span>
          <Text type="secondary" style={{ fontSize: 11, fontWeight: 400 }}>
            {state ? `${state.messageCount} messages` : ''}
            {pressurePct != null ? ` · context ${pressurePct}%${sentPct != null ? ` (sent ${sentPct}% after folding)` : ''}` : ''}
            {state?.draft?.editedAt ? ' · draft edited by you' : state?.draft ? ' · model-maintained draft' : ''}
          </Text>
        </Space>
      }
      footer={
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <Text type="secondary" style={{ fontSize: 11 }}>
            The source stays intact and searchable. The continuation can read any turn via chat_read.
          </Text>
          <Space>
            <Button onClick={onClose}>Cancel</Button>
            <Button onClick={saveDraft} disabled={!dirty} loading={busy === 'save'}>
              Save draft
            </Button>
            <Tooltip title={!doc.trim() ? 'Write or request a draft first' : undefined}>
              <Button type="primary" onClick={commit} disabled={!doc.trim()} loading={busy === 'commit'}>
                {pendingQuery && sendPending ? 'Create continuation and send ⇢' : 'Create continuation ⇢'}
              </Button>
            </Tooltip>
          </Space>
        </div>
      }
    >
      {state?.handedOffTo && (
        <Alert
          type="info" showIcon style={{ marginBottom: 12 }}
          message="This conversation has already been continued elsewhere"
          description="Committing again creates a second continuation. The existing one is unaffected."
        />
      )}
      {state?.handoff && (
        <Alert
          type="warning" showIcon style={{ marginBottom: 12 }}
          message="This is itself a continuation"
          description="A new hop starts from THIS conversation's own draft, not from the document it inherited."
        />
      )}

      <Section label="Handoff document" hint="markdown · the model maintains this via handoff_write; edit freely" grow>
        {drafting && (
          <div data-testid="handoff-draft-progress" style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 }}>
            <Spin size="small" />
            <Text type="secondary" style={{ fontSize: 12, flex: 1 }}>
              Drafting from the full conversation context… {describePhase(drafting, Date.now())} Nothing is added to the transcript.
            </Text>
            <Button size="small" onClick={() => conversationId && cancelDraft(conversationId)}>Cancel</Button>
          </div>
        )}
        {outcome && !drafting && (
          // Kept until the next request or dismissed: the toast is gone in
          // seconds, and a user who looked away during a minutes-long draft
          // has to find out here what happened.
          <Alert
            data-testid="handoff-draft-outcome"
            type={outcome.kind === 'success' ? 'success' : outcome.kind === 'drafter' || outcome.kind === 'cancelled' ? 'info' : 'warning'}
            showIcon closable style={{ marginBottom: 8 }}
            onClose={() => conversationId && clearDraftOutcome(conversationId)}
            message={outcome.text}
            description={outcome.kind !== 'success' && outcome.kind !== 'drafter' ? (
              <Space size="small" wrap>
                <Button size="small" onClick={askModelToDraft} disabled={!canRequestDraft}>Try again</Button>
                <Button size="small" onClick={() => conversationId && startDrafter(conversationId)}>
                  Draft from a separate conversation
                </Button>
              </Space>
            ) : undefined}
          />
        )}
        {!hasDraft && !loading && !drafting && (
          <div style={{ marginBottom: 8, display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <Tooltip title={isStreaming ? 'Wait for the current response to finish' : undefined}>
              <Button size="small" onClick={askModelToDraft} disabled={!canRequestDraft}>Ask the model to draft it</Button>
            </Tooltip>
            <Text type="secondary" style={{ fontSize: 11 }}>using</Text>
            <Select
              size="small"
              data-testid="handoff-draft-tier"
              aria-label="Model tier for drafting"
              style={{ minWidth: 190 }}
              value={draftTier ?? 'conversation'}
              onChange={(v: string) => chooseDraftTier(v === 'conversation' ? null : (v as DraftTierChoice))}
              options={[
                ...DRAFT_TIER_ORDER.map(t => {
                  const info = tierInfo.find(i => i.tier === t);
                  return {
                    value: t,
                    label: info ? `${DRAFT_TIER_LABELS[t]} · ${info.resolved_model}${info.exact ? '' : ' (≈)'}` : DRAFT_TIER_LABELS[t],
                  };
                }),
                { value: 'conversation', label: "This conversation's model" },
              ]}
            />
            <Text type="secondary" style={{ fontSize: 11 }}>or write it below</Text>
          </div>
        )}
        <Input.TextArea
          value={doc}
          onChange={e => setDoc(e.target.value)}
          placeholder="## Objective&#10;…&#10;&#10;## State&#10;…&#10;&#10;## Decisions&#10;…"
          // Fills the growing section instead of a fixed row count; the
          // 10-row floor keeps the editor usable on a short viewport.
          style={{
            fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace', fontSize: 12,
            flex: '1 1 auto', minHeight: 'calc(10 * 1.5em + 10px)', resize: 'none',
          }}
          disabled={loading || !!drafting}
        />
      </Section>

      <Section label="Open threads" hint="live · shared with the continuation, not copied">
        {state?.openBeads?.length ? (
          // Capped: a long-lived lineage can carry dozens of open beads.
          <ul data-testid="handoff-open-threads"
            style={{ margin: 0, paddingLeft: 18, maxHeight: 132, overflowY: 'auto' }}>
            {state.openBeads.map(b => (
              <li key={b.id} style={{ fontSize: 13 }}>
                <Tag style={{ fontSize: 10, lineHeight: '16px', padding: '0 5px' }}>{b.status}</Tag>{b.content}
              </li>
            ))}
          </ul>
        ) : <Text type="secondary" style={{ fontSize: 12 }}>none open</Text>}
      </Section>

      <Section label="Working set" hint="files the continuation opens with">
        <div data-testid="handoff-working-set" style={{ maxHeight: 112, overflowY: 'auto' }}>
          <Space size={[4, 6]} wrap>
            {workingSet.map(f => (
              <Tag key={f} closable onClose={() => setWorkingSet(ws => ws.filter(x => x !== f))} style={{ fontSize: 11 }}>
                {f}
              </Tag>
            ))}
            {workingSet.length === 0 && <Text type="secondary" style={{ fontSize: 12 }}>none</Text>}
          </Space>
        </div>
      </Section>

      {pendingQuery && (
        <Section label="First message" hint="the question this conversation did not answer">
          <Checkbox checked={sendPending} onChange={e => setSendPending(e.target.checked)}>
            Send it in the continuation as soon as it is created
          </Checkbox>
          <div data-testid="handoff-pending-query" title={pendingQuery.content}
            style={{
              fontSize: 12, color: muted, marginTop: 4,
              whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
            }}>
            {pendingQuery.content.trim() || 'attachments only'}
          </div>
        </Section>
      )}

      {state?.predecessors?.length ? (
        <Section label="Earlier segments">
          {state.predecessors.map(p => (
            <div key={p.id} style={{ fontSize: 12, color: muted }}>
              {p.title || p.id}{p.messageCount != null ? ` · ${p.messageCount} messages` : ''}
            </div>
          ))}
        </Section>
      ) : null}
    </Drawer>
  );
};

const Section: React.FC<{ label: string; hint?: string; grow?: boolean; children: React.ReactNode }> = ({ label, hint, grow, children }) => (
  // \`grow\` marks the one section that absorbs spare drawer height.  It is a
  // flex column itself so its textarea can stretch.  It grows but does not
  // shrink: shrinking it below the editor's minimum height let the editor
  // overflow underneath the sections that follow.
  <div data-testid={`handoff-section-${label.toLowerCase().replace(/\s+/g, '-')}`}
    style={grow
      ? { marginBottom: 16, flex: '1 0 auto', display: 'flex', flexDirection: 'column' }
      : { marginBottom: 16, flexShrink: 0 }}>
    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: 6 }}>
      <Text style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '.04em' }} type="secondary">{label}</Text>
      {hint && <Text type="secondary" style={{ fontSize: 11 }}>{hint}</Text>}
    </div>
    {children}
  </div>
);

export default HandoffDrawer;
