/**
 * useResearchMode: the research selectors for a conversation, resolved from
 * the saved `researchPreference` on the conversation, its folder and the
 * project, with what is held for the next question on top
 * (design/research-modes.md).  Mirrors useResolvedModelPin.
 *
 *   saved      what the records resolve to
 *   mode       `saved` with the next question's choice on top
 *   sources    per selector, where its value comes from
 *   keptHere   whether the conversation saves anything itself
 *   armed      Exhaustive is armed for the next question
 *   choose     a choice from the mode button: next question, or kept
 *   turnOff    the chip's ×: the mode off wherever it comes from
 *   setRigor   the footer pulldown: a depth for the next question
 *   saveAt     write the changed selectors at a scope (the dialog)
 *   arm        arm or disarm Exhaustive for the next question, with its
 *              limits on child conversations
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useChatContext } from '../context/ChatContext';
import { useProject } from '../context/ProjectContext';
import {
  DEFAULTS, LIMIT_KEYS, RESEARCH_MODE_CHANGED_EVENT, armExhaustive, armOverlay, armedOverlay,
  changedSelectors, coerce, layerPatch, nonDefaultKeys, planChoice, resolveResearchMode,
  selectorSources, withoutKeys,
  type ModeSource, type ResearchLimits, type ResearchSelectors, type Rigor, type SelectorKey,
} from '../utils/researchMode';

export type ResearchScope = 'server' | 'project' | 'folder' | 'conversation';

export interface ResearchModeHandle {
  saved: ResearchSelectors;
  mode: ResearchSelectors;
  sources: Record<SelectorKey, ModeSource>;
  keptHere: boolean;
  armed: boolean;
  resolveFor: (conversationId: string | null | undefined) => ResearchSelectors;
  choose: (next: ResearchSelectors, keepAll: boolean, keepAction: boolean) => void;
  turnOff: () => Promise<void>;
  setRigor: (rigor: Rigor) => Promise<void>;
  saveAt: (scope: ResearchScope, next: ResearchSelectors) => Promise<void>;
  arm: (on: boolean, limits?: ResearchLimits) => void;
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
  const overlay = useMemo(() => armedOverlay(currentConversationId), [currentConversationId, tick]);
  const mode = useMemo<ResearchSelectors>(() => ({ ...saved, ...(overlay ?? {}) }), [saved, overlay]);
  const armed = overlay?.rigor === 'exhaustive';
  const sources = useMemo(() => {
    const l = layersFor(currentConversationId);
    return selectorSources(overlay, [l.conversation, l.folderPref, l.project]);
  }, [layersFor, currentConversationId, overlay]);
  const keptHere = useMemo(
    () => Object.keys(coerce(layersFor(currentConversationId).conversation)).length > 0,
    [layersFor, currentConversationId]);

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

  const arm = useCallback((on: boolean, limits?: ResearchLimits) => {
    armExhaustive(currentConversationId, on, limits);
  }, [currentConversationId]);

  // A choice from the mode button.  Only what is kept is saved on the
  // conversation (and so copied into forks and children); the rest is
  // held for the next question and spent by the send.
  const choose = useCallback((next: ResearchSelectors, keepAll: boolean, keepAction: boolean) => {
    const cid = currentConversationId;
    if (!cid) return;
    const l = layersFor(cid);
    const plan = planChoice(next, keepAll, keepAction,
      resolveResearchMode([l.folderPref, l.project]));
    const had = coerce(l.conversation);
    const pin = plan.pin ?? {};
    const same = Object.keys(had).length === Object.keys(pin).length
      && (Object.keys(pin) as SelectorKey[]).every(k => had[k] === pin[k]);
    if (!same) setConversationResearchPreference(cid, plan.pin);
    armOverlay(cid, plan.overlay);
  }, [layersFor, currentConversationId, setConversationResearchPreference]);

  // The chip's ×: every selector not at its default goes back to it, on
  // each layer that saves it (this conversation, its folder, the project)
  // and in what is held for the next question.  Clearing it on the project
  // clears it for every conversation that sets nothing itself.
  const turnOff = useCallback(async () => {
    const cid = currentConversationId;
    const l = layersFor(cid);
    const current = { ...resolveFor(cid), ...(armedOverlay(cid) ?? {}) };
    const off = nonDefaultKeys(current);
    armOverlay(cid, null);
    if (off.length === 0) return;
    // The limits on child conversations go with the mode.
    const keys = [...off, ...LIMIT_KEYS];
    const conv = withoutKeys(l.conversation, keys);
    if (conv !== undefined && cid) setConversationResearchPreference(cid, conv);
    const folder = withoutKeys(l.folderPref, keys);
    if (folder !== undefined && l.folder) {
      await updateFolder({ ...l.folder, researchPreference: folder, updatedAt: Date.now() } as any);
    }
    const project = withoutKeys(l.project, keys);
    if (project !== undefined && currentProject?.id) {
      await updateProject(currentProject.id, {
        settings: { ...currentProject.settings, researchPreference: project },
      } as any);
    }
  }, [layersFor, resolveFor, currentConversationId, currentProject,
      setConversationResearchPreference, updateFolder, updateProject]);

  // The footer pulldown: a depth for the next question.  Nothing is saved.
  const setRigor = useCallback(async (rigor: Rigor) => {
    const cid = currentConversationId;
    if (rigor === 'exhaustive' || !cid) return;
    const held = armedOverlay(cid) ?? {};
    // An armed Exhaustive is replaced, its limits with it.
    if (held.rigor === 'exhaustive') for (const k of LIMIT_KEYS) delete held[k];
    if (rigor === resolveFor(cid).rigor) delete held.rigor;
    else held.rigor = rigor;
    armOverlay(cid, held);
  }, [currentConversationId, resolveFor]);

  return { saved, mode, sources, keptHere, armed, resolveFor, choose, turnOff, setRigor, saveAt, arm };
}
