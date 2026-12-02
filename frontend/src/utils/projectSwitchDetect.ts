/**
 * Is this run of ChatContext's project-switch effect a project switch?
 *
 * The effect used to decide from serverSyncedForProject alone.  That ref is
 * set only by a server sync that got as far as listing chats, and the sync
 * returns before that while a conversation in this tab is streaming, while
 * the tab is hidden, and while the server is unreachable.  After X -> Y
 * under any of those the ref still named X, so Y -> X read as "same
 * project": PROJECT_CLEAR had emptied the list, the IndexedDB preload was
 * skipped, and the sidebar stayed empty until a sync finally ran.
 *
 * The project the effect last ran for is the second input: it changes on
 * every switch whether or not a sync completed.
 */
export interface ProjectSwitchState {
    /** The viewed project differs from the one the list was last loaded for. */
    isActualProjectSwitch: boolean;
    /** No server sync has completed in this tab yet. */
    isInitialLoad: boolean;
    /** Reset the loading flags (and, on a switch, show the spinner). */
    needsListReset: boolean;
    /** The project being left, when this is a switch. */
    outgoingProjectId: string | null;
}

export function detectProjectSwitch(
    lastEffectProjectId: string | null,
    serverSyncedProjectId: string | null,
    projectId: string,
): ProjectSwitchState {
    const projectChanged = lastEffectProjectId !== null
        && lastEffectProjectId !== projectId;
    const syncedElsewhere = serverSyncedProjectId !== null
        && serverSyncedProjectId !== projectId;
    const isActualProjectSwitch = projectChanged || syncedElsewhere;
    return {
        isActualProjectSwitch,
        isInitialLoad: serverSyncedProjectId === null,
        needsListReset: projectChanged || serverSyncedProjectId !== projectId,
        // The project the effect last ran for is the one on screen until
        // now; the synced project is only a fallback for the first run
        // after a sync (lastEffectProjectId not yet recorded).
        outgoingProjectId: !isActualProjectSwitch
            ? null
            : projectChanged
                ? lastEffectProjectId
                : serverSyncedProjectId,
    };
}
