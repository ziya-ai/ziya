/**
 * Keeps the file tree's checked files in step with the conversation on
 * screen (design/context-scopes.md, step 4).  Renders nothing.
 *
 *  - On a change of conversation: loads that conversation's files and
 *    checks them.  One with no stored selection keeps what the tab has,
 *    without the files the system put in the previous conversation's
 *    context: those on its record when it was opened, those the backend
 *    reported adding while it was on screen, and the tab's auto-added list.
 *  - On a change of the checked files: stores them on the conversation,
 *    with what was unchecked.  Not while a window overlay is on.
 *
 * Mounted inside FolderProvider (AppProviders.tsx), which is inside the
 * chat and project providers.
 */
import React, { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from 'react';
import { useFolderContext } from '../context/FolderContext';
import { useActiveChatOptional } from '../context/ActiveChatContext';
import { useProjectOptional } from '../context/ProjectContext';
import { useConfig } from '../context/ConfigContext';
import {
    bindSelection, boundSelection, carriedSelection, fetchSelection, getOverlay,
    rememberOverlayChecked, sameSet, saveSelection, selectionPaused, selectionVersion,
    setSelectionPaused, setSynced, shownFor, subscribeSelection, syncedSelection,
} from '../utils/conversationSelection';

export const SELECTION_SAVE_DELAY_MS = 800;

export const ConversationSelectionSync: React.FC = () => {
    const { checkedKeys, setCheckedKeys, isSwitchingProject, autoAddedFiles } = useFolderContext();
    const { isEphemeralMode } = useConfig();
    const projectId = useProjectOptional()?.currentProject?.id ?? null;
    const cid = useActiveChatOptional()?.currentConversationId ?? null;
    const version = useSyncExternalStore(subscribeSelection, selectionVersion);

    const checkedRef = useRef<string[]>([]);
    checkedRef.current = checkedKeys.map(String);
    // System-owned files of the conversation on screen: not carried into a
    // conversation that has no selection of its own.
    const systemRef = useRef<string[]>([]);
    const autoAddedRef = useRef<string[]>([]);
    autoAddedRef.current = Array.from(autoAddedFiles ?? []);

    // A file the conversation writes, or the model adds, after it was opened
    // is system-owned on its record but was not in the record read at open.
    // Carried as it was, it became the next conversation's own selection,
    // stored there as the user's.  A file the user had already checked keeps
    // its standing, as in FolderContext's handling of the same event.
    useEffect(() => {
        const onSync = (event: Event) => {
            const detail = (event as CustomEvent).detail || {};
            const strs = (v: unknown): string[] =>
                Array.isArray(v) ? v.filter((p): p is string => typeof p === 'string' && !!p) : [];
            const had = new Set(checkedRef.current);
            const removed = new Set(strs(detail.removedFiles));
            const next = systemRef.current.filter(p => !removed.has(p));
            for (const p of strs(detail.addedFiles)) if (!had.has(p) && !next.includes(p)) next.push(p);
            systemRef.current = next;
        };
        window.addEventListener('syncContextFromBackend', onSync);
        return () => window.removeEventListener('syncContextFromBackend', onSync);
    }, []);

    // A project switch clears the tree before the conversation changes; an
    // empty tree must not be read as the user unchecking everything.
    useLayoutEffect(() => { setSelectionPaused(!!isSwitchingProject); }, [isSwitchingProject]);

    useEffect(() => {
        if (isEphemeralMode || !projectId || !cid) {
            bindSelection(null);
            return;
        }
        let stale = false;
        const carried = carriedSelection(checkedRef.current, [...systemRef.current, ...autoAddedRef.current]);
        bindSelection(null);
        void (async () => {
            const view = await fetchSelection(projectId, cid);
            if (stale) return;
            const overlay = getOverlay(cid);
            const next = overlay ? overlay.checked : shownFor(view, carried);
            systemRef.current = (view?.record ?? []).filter(r => r.owner !== 'user').map(r => r.path);
            if (!sameSet(next, checkedRef.current)) setCheckedKeys(next);
            bindSelection(cid, overlay ? overlay.base : next);
        })();
        return () => {
            stale = true;
            if (getOverlay(cid) && !selectionPaused()) rememberOverlayChecked(cid, checkedRef.current);
            bindSelection(null);
        };
    }, [projectId, cid, isEphemeralMode, setCheckedKeys]);

    useEffect(() => {
        if (!projectId || !cid || boundSelection() !== cid || getOverlay(cid) || selectionPaused()) return;
        if (sameSet(checkedRef.current, syncedSelection())) return;
        const timer = window.setTimeout(() => {
            if (boundSelection() !== cid || getOverlay(cid) || selectionPaused()) return;
            const cur = checkedRef.current;
            const before = syncedSelection();
            const removed = before.filter(p => !cur.includes(p));
            setSynced(cur);
            void saveSelection(projectId, cid, cur, removed).then(ok => {
                // Not taken (no record yet, or offline): the next send or
                // change reports the same difference again.
                if (!ok && boundSelection() === cid && sameSet(syncedSelection(), cur)) setSynced(before);
            });
        }, SELECTION_SAVE_DELAY_MS);
        return () => window.clearTimeout(timer);
    }, [checkedKeys, projectId, cid, version]);

    return null;
};

export default ConversationSelectionSync;
