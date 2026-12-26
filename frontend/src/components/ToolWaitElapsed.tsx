/**
 * ToolWaitElapsed — how long a job_wait / shadow_wait call has been
 * waiting, shown in the tool block's header and ticking once a second.
 *
 * Shown only while the conversation on screen has a turn streaming.  A
 * placeholder left behind by a turn that ended without its result must
 * not count up forever.
 */
import React, { useEffect, useState } from 'react';
import { useStreamingContext } from '../context/StreamingContext';
import { waitElapsedSeconds } from '../utils/toolWaitTimer';
import { formatElapsed } from './TaskCard/jobStatusGlyph';

export const ToolWaitElapsed: React.FC<{ startMs: number }> = ({ startMs }) => {
    const { streamingConversations, currentConversationId } = useStreamingContext();
    const live = streamingConversations.has(currentConversationId);
    const [nowMs, setNowMs] = useState(() => Date.now());

    useEffect(() => {
        if (!live) return undefined;
        setNowMs(Date.now());
        const id = window.setInterval(() => setNowMs(Date.now()), 1000);
        return () => window.clearInterval(id);
    }, [live]);

    if (!live) return null;
    return (
        <span
            data-testid="tool-wait-elapsed"
            title={`waiting since ${new Date(startMs).toLocaleTimeString()}`}
            style={{
                fontSize: '11px', opacity: 0.7, fontWeight: 'normal',
                fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap',
            }}
        >
            ⏱ {formatElapsed(waitElapsedSeconds(startMs, nowMs))}
        </span>
    );
};

export default ToolWaitElapsed;
