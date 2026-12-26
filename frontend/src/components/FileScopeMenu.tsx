/**
 * "Files for: Conversation ▾" in the Files tab's button row
 * (design/context-scopes.md, step 5).  Chooses what the file tree's
 * checkboxes apply to:
 *
 *   Tab           this browser tab only; not saved
 *   Conversation  every tab showing this conversation (the default)
 *   Folder        every conversation in its chat folder
 *   Project       every conversation in the project
 *
 * While Folder or Project is chosen the tree shows that list.  The state
 * is in utils/conversationSelection.ts; ConversationSelectionSync loads and
 * saves the lists.
 */
import React, { useMemo, useState, useSyncExternalStore } from 'react';
import Button from '@mui/material/Button';
import Divider from '@mui/material/Divider';
import ListItemText from '@mui/material/ListItemText';
import Menu from '@mui/material/Menu';
import MenuItem from '@mui/material/MenuItem';
import ArrowDropDownIcon from '@mui/icons-material/ArrowDropDown';
import { useFolderContext } from '../context/FolderContext';
import { useActiveChatOptional } from '../context/ActiveChatContext';
import {
    boundSelection, diffOverlay, editScopeNow, endOverlay, FileScope, getOverlay,
    requestTabAfterLoad, scopeInfoNow, scopeOrigins, ScopeOrigin, selectionVersion,
    setEditScope, startOverlay, subscribeSelection,
} from '../utils/conversationSelection';

export const SCOPE_NAME: Record<FileScope, string> = {
    tab: 'Tab', conversation: 'Conversation', folder: 'Folder', project: 'Project',
};
export const SCOPE_HINT: Record<FileScope, string> = {
    tab: 'Only this browser tab. Not saved.',
    conversation: 'Every tab showing this conversation.',
    folder: 'Every conversation in this folder.',
    project: 'Every conversation in this project.',
};

/** Where each checked file comes from, for the tree's badges. */
export function useScopeOrigins(): Record<string, ScopeOrigin> {
    const { checkedKeys } = useFolderContext();
    const cid = useActiveChatOptional()?.currentConversationId ?? null;
    const version = useSyncExternalStore(subscribeSelection, selectionVersion);
    // eslint-disable-next-line react-hooks/exhaustive-deps
    return useMemo(() => scopeOrigins(cid, checkedKeys.map(String)), [cid, checkedKeys, version]);
}

export const FileScopeMenu: React.FC = () => {
    const { checkedKeys, setCheckedKeys } = useFolderContext();
    const cid = useActiveChatOptional()?.currentConversationId ?? null;
    useSyncExternalStore(subscribeSelection, selectionVersion);
    const [anchor, setAnchor] = useState<HTMLElement | null>(null);
    if (!cid) return null;

    // Usable once the tree shows this conversation's files; disabled, not
    // removed, while they load, so the row does not change shape.
    const ready = boundSelection() === cid;
    const checked = checkedKeys.map(String);
    const overlay = ready ? getOverlay(cid) : null;
    const scope: FileScope = overlay ? 'tab' : editScopeNow();
    const info = scopeInfoNow();
    const diff = overlay ? diffOverlay(overlay.base, checked) : null;
    const tabChanged = !!diff && diff.add.length + diff.remove.length > 0;

    const choose = (next: FileScope) => {
        setAnchor(null);
        if (next === scope) return;
        if (overlay) endOverlay(cid);            // reachable only with no tab changes
        if (next === 'tab') {
            if (editScopeNow() === 'conversation') startOverlay(cid, checked);
            else { requestTabAfterLoad(); setEditScope('conversation'); }
            return;
        }
        setEditScope(next);
    };

    const item = (s: FileScope, primary: string, secondary: string, disabled = false) => (
        <MenuItem key={s} data-testid={`file-scope-${s}`} selected={s === scope}
            disabled={disabled} onClick={() => choose(s)}>
            <ListItemText primary={primary} secondary={secondary}
                primaryTypographyProps={{ fontSize: 13, fontWeight: s === scope ? 700 : 500 }}
                secondaryTypographyProps={{ fontSize: 11 }} />
        </MenuItem>
    );

    return (
        <>
            <Button data-testid="file-scope-button" variant="outlined" size="small"
                color={scope === 'conversation' ? 'primary' : 'warning'}
                disabled={!ready} endIcon={<ArrowDropDownIcon />}
                onClick={e => setAnchor(e.currentTarget)}
                title="What the checkboxes below apply to"
                sx={{ textTransform: 'none', whiteSpace: 'nowrap' }}>
                Files for: {SCOPE_NAME[scope]}
                {tabChanged && diff ? ` +${diff.add.length} −${diff.remove.length}` : ''}
            </Button>
            <Menu anchorEl={anchor} open={!!anchor} onClose={() => setAnchor(null)}>
                {item('tab', SCOPE_NAME.tab, SCOPE_HINT.tab)}
                {item('conversation', SCOPE_NAME.conversation, SCOPE_HINT.conversation, tabChanged)}
                {item('folder',
                    info.folderName ? `Folder "${info.folderName}"` : SCOPE_NAME.folder,
                    info.folderId ? SCOPE_HINT.folder : 'This conversation is not in a folder.',
                    tabChanged || !info.folderId)}
                {item('project', SCOPE_NAME.project, SCOPE_HINT.project, tabChanged)}
                {tabChanged && overlay && [
                    <Divider key="divider" />,
                    <MenuItem key="save" data-testid="file-scope-save-tab"
                        onClick={() => { setAnchor(null); endOverlay(cid); }}>
                        <ListItemText primary="Save tab files to conversation"
                            primaryTypographyProps={{ fontSize: 13 }} />
                    </MenuItem>,
                    <MenuItem key="discard" data-testid="file-scope-discard-tab"
                        onClick={() => { setAnchor(null); setCheckedKeys(overlay.base); endOverlay(cid); }}>
                        <ListItemText primary="Discard tab changes"
                            primaryTypographyProps={{ fontSize: 13 }} />
                    </MenuItem>,
                ]}
            </Menu>
        </>
    );
};

export default FileScopeMenu;
