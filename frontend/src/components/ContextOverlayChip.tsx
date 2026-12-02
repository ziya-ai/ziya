/**
 * Window overlay control in ActiveContextBar (design/context-scopes.md,
 * step 4).  Off: one small link, "Try files in this window only".  On: a
 * chip with what this window adds and leaves out, Keep and Discard.
 *
 * While on, checking and unchecking files changes this tab's turns of this
 * conversation only; other windows and server-started turns use the
 * conversation's own selection.
 */
import React, { useSyncExternalStore } from 'react';
import { useFolderContext } from '../context/FolderContext';
import {
    boundSelection, diffOverlay, endOverlay, getOverlay, selectionVersion,
    startOverlay, subscribeSelection,
} from '../utils/conversationSelection';

interface Props { conversationId: string | null; text: string; accent: string; muted: string; }

const link: React.CSSProperties = {
    border: 'none', background: 'none', padding: 0, cursor: 'pointer',
    color: 'inherit', textDecoration: 'underline', fontSize: 11,
};

export const ContextOverlayChip: React.FC<Props> = ({ conversationId, text, accent, muted }) => {
    const { checkedKeys, setCheckedKeys } = useFolderContext();
    useSyncExternalStore(subscribeSelection, selectionVersion);
    // Only once the tree shows this conversation's files.
    if (!conversationId || boundSelection() !== conversationId) return null;
    const checked = checkedKeys.map(String);
    const overlay = getOverlay(conversationId);

    if (!overlay) {
        return (
            <div style={{ fontSize: 11, color: muted, marginTop: 4 }}>
                <button type="button" data-testid="context-overlay-start" style={link}
                    title="After you click this, checking or unchecking files changes only what this window sends. The conversation's own files stay as they are for other windows and background turns, until you save or undo."
                    onClick={() => startOverlay(conversationId, checked)}>
                    Use different files in this window
                </button>
            </div>
        );
    }

    const { add, remove } = diffOverlay(overlay.base, checked);
    return (
        <div data-testid="context-overlay-chip" style={{
            fontSize: 11, color: text, marginTop: 4, padding: '2px 8px', borderRadius: 10,
            border: `1px dashed ${accent}`, display: 'inline-flex', gap: 8, alignItems: 'center',
        }}
            title={[...add.map(p => `+ ${p}`), ...remove.map(p => `− ${p}`)].join('\n') || 'No changes yet'}>
            <span>This window only: +{add.length} −{remove.length}</span>
            <button type="button" data-testid="context-overlay-keep" style={link}
                title="Make this window's files the conversation's files, for every window"
                onClick={() => endOverlay(conversationId)}>
                Save to conversation
            </button>
            <button type="button" data-testid="context-overlay-discard" style={link}
                title="Drop this window's changes and go back to the conversation's files"
                onClick={() => { setCheckedKeys(overlay.base); endOverlay(conversationId); }}>
                Undo
            </button>
        </div>
    );
};

export default ContextOverlayChip;
