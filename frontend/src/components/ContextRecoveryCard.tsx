/**
 * ContextRecoveryCard — wires ContextRecoveryCardView to the app.
 *
 * Resume: remove the chosen files, mute the chosen turns, then resend the
 * question through the existing context-error retry path (which also
 * removes this card's message).  Hand off: remove the chosen files,
 * record the question that did not fit (utils/handoffResubmit.ts; the
 * drawer sends it as the continuation's first message) and open the Hand
 * off drawer.  With a holdId the turn is still open
 * (utils/contextRecoveryHold.ts): the same changes are made here and the
 * answer is posted to the held turn, which applies them and goes on.
 */
import React, { useMemo, useState } from 'react';
import { message as notify } from 'antd';
import { useActiveChat } from '../context/ActiveChatContext';
import { useFolderContext } from '../context/FolderContext';
import { useConversationList } from '../context/ConversationListContext';
import { ownerProjectId } from '../api/conversationSyncApi';
import { AUTO_CONTEXT_CHANGED, clearAutoContext } from '../utils/autoAddedContext';
import { dispatchHandoffOpen } from '../utils/handoffOpen';
import { clearPendingQuery, rememberPendingQuery } from '../utils/handoffResubmit';
import type { Message } from '../utils/types';
import {
    RecoveryChoices, RecoveryRecord, messageIndicesForTurns, option,
} from '../utils/contextRecovery';
import { answerRecoveryHold } from '../utils/contextRecoveryHold';
import { ContextRecoveryCardView } from './ContextRecoveryCardView';

interface Props {
    record: RecoveryRecord;
    /** Set while the refused turn is held open on the server. */
    holdId?: string;
    conversationId: string;
    messages: ReadonlyArray<Message>;
}

/** Lets the mute and file changes reach the retry handler's next render. */
const RESEND_DELAY_MS = 300;

const ContextRecoveryCard: React.FC<Props> = ({ record, holdId, conversationId, messages }) => {
    const { toggleMessageMute } = useActiveChat();
    const { setCheckedKeys, removeAutoAddedFiles } = useFolderContext();
    const { conversations } = useConversationList();
    const [busy, setBusy] = useState(false);

    const offered = useMemo(
        () => (option(record, 'mute_turns')?.items || []).map(i => i.turn as number),
        [record]);
    const unresolved = useMemo(
        () => messageIndicesForTurns(messages, record, offered).unresolved,
        [messages, record, offered]);

    const removeFiles = async (c: RecoveryChoices) => {
        const paths = new Set<string>(c.removeFiles);
        if (c.removeAutoFiles) {
            (option(record, 'remove_auto_files')?.items || []).forEach(i => i.path && paths.add(i.path));
            removeAutoAddedFiles();
            const conv = conversations.find(x => x.id === conversationId);
            const pid = ownerProjectId(conv as any);
            if (pid) {
                try {
                    await clearAutoContext(pid, conversationId);
                    window.dispatchEvent(new Event(AUTO_CONTEXT_CHANGED));
                } catch (e) {
                    console.warn('Context recovery: could not clear added files on the record', e);
                }
            }
        }
        if (paths.size) setCheckedKeys(prev => prev.filter(k => !paths.has(String(k))));
    };

    const resume = async (c: RecoveryChoices) => {
        setBusy(true);
        try {
            if (holdId) {
                // The server answers first: a hold that has closed must not
                // leave turns muted for a request that will not be sent.
                await answerRecoveryHold(holdId, {
                    action: 'resume', muteTurns: c.muteTurns, removeFiles: c.removeFiles,
                    removeAutoFiles: c.removeAutoFiles,
                });
            }
            // Answered here: a handoff opened earlier must not send it too.
            clearPendingQuery(conversationId);
            await removeFiles(c);
            const { indices } = messageIndicesForTurns(messages, record, c.muteTurns);
            indices.filter(i => !messages[i]?.muted).forEach(i => toggleMessageMute(conversationId, i));
            if (!holdId) window.setTimeout(() => window.dispatchEvent(
                new CustomEvent('retryContextError', { detail: { conversationId } })), RESEND_DELAY_MS);
        } catch (e: any) {
            notify.error(e?.message || 'Could not apply the changes');
            setBusy(false);
        }
    };

    const handoff = async (c: RecoveryChoices) => {
        // The question that did not fit goes with the handoff: the drawer
        // sends it as the continuation's first message when it commits.
        rememberPendingQuery(conversationId, messages);
        if (holdId) {
            try { await answerRecoveryHold(holdId, { action: 'handoff' }); } catch { /* already closed */ }
        }
        await removeFiles(c);
        dispatchHandoffOpen(conversationId);
    };

    return <ContextRecoveryCardView record={record} unresolvedTurns={unresolved} busy={busy}
        onResume={resume} onHandoff={handoff} />;
};

export default ContextRecoveryCard;
