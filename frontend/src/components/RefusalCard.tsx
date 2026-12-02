/**
 * RefusalCard — wires RefusalCardView to the app.
 *
 * Edit: opens the turn's question for editing (resubmitting rewinds the
 * turn, this card included).  Mute this turn: mutes the question, anything
 * kept from the response, and this card, so none of it is sent with later
 * turns.  Copy details: the record as plain text, for a report to the
 * provider.  The reasoning trace is read from the session's thinking map;
 * it is never saved, so after a reload the card says so.
 */
import React, { useMemo } from 'react';
import { message as notify } from 'antd';
import { useActiveChat } from '../context/ActiveChatContext';
import { useStreamedContent } from '../context/StreamedContentContext';
import { thinkingMarker } from '../utils/thinkingBlocks';
import type { Message } from '../utils/types';
import { RefusalRecord, reportText, turnIndices } from '../utils/refusalRecord';
import { MarkdownRenderer } from './MarkdownRenderer';
import { RefusalCardView } from './RefusalCardView';

interface Props {
    record: RefusalRecord;
    muted?: boolean;
    conversationId: string;
    messages: ReadonlyArray<Message>;
    /** Index of the card's message in `messages`. */
    index: number;
}

/** Subscribes to the thinking map on its own, so its churn while another
 *  conversation streams re-renders this and not the card. */
const ReasoningTrace: React.FC<{ turnId: string; blocks: number }> = React.memo(({ turnId, blocks }) => {
    const { reasoningContentMap } = useStreamedContent();
    const held = Math.min(blocks, (reasoningContentMap.get(turnId) || []).length);
    const markdown = useMemo(
        () => Array.from({ length: held }, (_, i) => thinkingMarker(turnId, i)).join('\n\n'),
        [turnId, held]);
    if (!held) {
        return (
            <div data-testid="refusal-reasoning-gone" style={{ color: 'var(--z-text-muted, #72736f)', fontSize: 12 }}>
                The reasoning that streamed is kept only for the browser session it streamed in, and is no longer held.
            </div>
        );
    }
    return <MarkdownRenderer markdown={markdown} enableCodeApply={false} isStreaming={false} />;
});
ReasoningTrace.displayName = 'ReasoningTrace';

const RefusalCard: React.FC<Props> = ({ record, muted = false, conversationId, messages, index }) => {
    const { toggleMessageMute, setEditingMessageIndex } = useActiveChat();
    const turn = useMemo(() => turnIndices(messages, index), [messages, index]);
    const question = messages[turn[0]]?.role === 'human' ? turn[0] : null;

    const edit = () => {
        if (question === null) return;
        setEditingMessageIndex(question);
        document.querySelector(`[data-message-index="${question}"]`)
            ?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    };
    const muteTurn = () => turn.filter(i => !messages[i]?.muted)
        .forEach(i => toggleMessageMute(conversationId, i));
    const copy = async () => {
        try {
            await navigator.clipboard.writeText(reportText(record));
            notify.success('Refusal details copied');
        } catch {
            notify.error('Could not copy to the clipboard');
        }
    };

    return (
        <RefusalCardView record={record} muted={muted}
            reasoning={record.reasoning
                ? <ReasoningTrace turnId={record.reasoning.turnId} blocks={record.reasoning.blocks} />
                : undefined}
            onEdit={question !== null ? edit : undefined}
            onMuteTurn={muteTurn}
            onUnmute={() => toggleMessageMute(conversationId, index)}
            onCopy={copy} />
    );
};

export default RefusalCard;
