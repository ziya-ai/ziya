/**
 * useResearchMode: the research selectors for a conversation, resolved from
 * the saved `researchPreference` on the conversation, its folder and the
 * project (design/research-modes.md).  Mirrors useResolvedModelPin.
 *
 *   saved      what the records resolve to
 *   mode       `saved`, with rigor 'exhaustive' while it is armed
 *   setRigor   write this conversation's rigor (the footer pulldown)
 *   saveAt     write the changed selectors at a scope (the dialog)
 *   arm        arm or disarm Exhaustive for the next question
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useChatContext } from '../context/ChatContext';
import { useProject } from '../context/ProjectContext';
import {
  DEFAULTS, RESEARCH_MODE_CHANGED_EVENT, armExhaustive, changedSelectors, isArmed,
  layerPatch, resolveResearchMode,
  type ResearchSelectors, type Rigor,
} from '../utils/researchMode';

export type ResearchScope = 'server' | 'project' | 'folder' | 'conversation';

export interface ResearchModeHandle {
  saved: ResearchSelectors;
  mode: ResearchSelectors;
  armed: boolean;
  resolveFor: (conversationId: string | null | undefined) => ResearchSelectors;
  setRigor: (rigor: Rigor) => Promise<void>;
  saveAt: (scope: ResearchScope, next: ResearchSelectors) => Promise<void>;
  arm: (on: boolean) => void;
}

export function useResearchMode(): ResearchModeHandle {
  const {
    conversations, folders, currentConversationId, updateFolder,
    setConversationResearchPreference,
  } = useChatContext();
  const { currentProject, updateProject } = useProject();
  // Nested functions read the lists through refs, never by name.  This hook
  // is mounted once per rendered message (through useSendPayload), and the
  // event listener below lives as long as its component: a list a nested
  // function names is kept in this render's scope, so every mounted instance
  // would hold the conversation list as it was when that message appeared
  // (context/__tests__/renderScopeCapture.test.ts).
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;
  const foldersRef = useRef(folders);
  foldersRef.current = folders;

  const [tick, setTick] = useState(0);
  useEffect(() => {
    const onChanged = () => setTick(t => t + 1);
    window.addEventListener(RESEARCH_MODE_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(RESEARCH_MODE_CHANGED_EVENT, onChanged);
  }, []);

  const layersFor = useCallback((conversationId: string | null | undefined) => {
    const conv = conversationsRef.current.find(c => c.id === conversationId) || null;
    const folderId = conv?.folderId ?? null;
    const folder = folderId ? (foldersRef.current.find(f => f.id === folderId) || null) : null;
    return {
      folder,
      conversation: (conv as any)?.researchPreference ?? null,
      folderPref: (folder as any)?.researchPreference ?? null,
      project: (currentProject?.settings as any)?.researchPreference ?? null,
    };
  }, [conversations, folders, currentProject?.settings]);

  const resolveFor = useCallback((conversationId: string | null | undefined): ResearchSelectors => {
    const l = layersFor(conversationId);
    return resolveResearchMode([l.conversation, l.folderPref, l.project]);
  }, [layersFor]);

  const saved = useMemo(() => resolveFor(currentConversationId), [resolveFor, currentConversationId]);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const armed = useMemo(() => isArmed(currentConversationId), [currentConversationId, tick]);
  const mode = useMemo<ResearchSelectors>(
    () => (armed ? { ...saved, rigor: 'exhaustive' } : saved), [saved, armed]);

  const saveAt = useCallback(async (scope: ResearchScope, next: ResearchSelectors) => {
    const l = layersFor(currentConversationId);
    const changes = changedSelectors(next, resolveFor(currentConversationId));
    if (Object.keys(changes).length === 0) return;
    if (scope === 'conversation') {
      if (!currentConversationId) return;
      const outer = resolveResearchMode([l.folderPref, l.project]);
      setConversationResearchPreference(
        currentConversationId, layerPatch(l.conversation, changes, outer));
    } else if (scope === 'folder') {
      if (!l.folder) return;
      const outer = resolveResearchMode([l.project]);
      await updateFolder({
        ...l.folder,
        researchPreference: layerPatch(l.folderPref, changes, outer),
        updatedAt: Date.now(),
      } as any);
    } else {
      // 'server' has no research layer of its own: the project is outermost.
      if (!currentProject?.id) return;
      await updateProject(currentProject.id, {
        settings: {
          ...currentProject.settings,
          researchPreference: layerPatch(l.project, changes, DEFAULTS),
        },
      } as any);
    }
  }, [layersFor, resolveFor, currentConversationId, currentProject,
      setConversationResearchPreference, updateFolder, updateProject]);

  const arm = useCallback((on: boolean) => {
    armExhaustive(currentConversationId, on);
  }, [currentConversationId]);

  const setRigor = useCallback(async (rigor: Rigor) => {
    // Any pick from the pulldown ends an armed Exhaustive.
    armExhaustive(currentConversationId, false);
    if (rigor === 'exhaustive') return;
    await saveAt('conversation', { ...resolveFor(currentConversationId), rigor });
  }, [currentConversationId, saveAt, resolveFor]);

  return { saved, mode, armed, resolveFor, setRigor, saveAt, arm };
}
