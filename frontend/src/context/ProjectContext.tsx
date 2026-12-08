/**
 * ProjectContext - Manages projects, contexts, and skills
 */
 import React, {
  createContext, 
  useContext, 
  useState, 
  useEffect, 
  useCallback,
  useMemo,
  ReactNode 
} from 'react';
import { message } from 'antd';
import { Project, ProjectListItem, ProjectUpdate, StartupInfo } from '../types/project';
import { Context, ContextCreate, ContextUpdate } from '../types/context';
import { Skill, SkillCreate, SkillUpdate } from '../types/skill';
import { formatActiveSkillPrompt } from '../utils/skillPrompt';
import { TokenCalculationResponse } from '../types/token';
import * as projectApi from '../api/projectApi';
import * as contextApi from '../api/contextApi';
import * as skillApi from '../api/skillApi';
import * as tokenApi from '../api/tokenApi';
import { db } from '../utils/db';
import {
  effectiveActiveSkillIds as computeEffectiveActiveSkillIds,
  staleSkillIds,
} from '../utils/skillActivation';
import { SKILLS_CHANGED_EVENT } from '../utils/skillsChanged';
import { announceBenchChanged } from '../hooks/useBench';
import * as syncApi from '../api/conversationSyncApi';
import * as folderSyncApi from '../api/folderSyncApi';
import FirstRunProjectDialog from '../components/FirstRunProjectDialog';
import { scopedNameSync, setServerInstanceId } from '../utils/instanceIdentity';
import { getTabState, setTabState } from '../utils/tabState';

// Scoped to the connected server instance: a project id remembered against
// one installation means nothing to another sharing the same origin.  Only
// read after /projects/startup has answered (see init below), which is when
// the instance id becomes known.
const lastProjectKey = () => scopedNameSync('ZIYA_LAST_PROJECT_ID');

// The project THIS tab has open (sessionStorage), so a reload lands back on
// it without being pulled to whatever project another tab switched to last.
// A new tab has no value here and falls back to the browser-wide key.
const tabProjectKey = () => scopedNameSync('ZIYA_TAB_PROJECT_ID');

function readTabProjectId(): string | undefined {
  try { return getTabState(tabProjectKey()) || undefined; } catch { return undefined; }
}

function forgetTabProjectId(): void {
  try { sessionStorage.removeItem(tabProjectKey()); } catch { /* ignore */ }
}

/** Record the project this tab is on: per-tab for reload, per-browser for new tabs. */
function rememberProject(projectId: string): void {
  try { setTabState(tabProjectKey(), projectId); } catch { /* ignore */ }
  localStorage.setItem(lastProjectKey(), projectId);
}

/**
 * The project id this tab is expected to open against the connected
 * instance, for code that needs it before currentProject is set
 * (ChatContext's startup filter and server fallback).  Prefers the tab's own
 * project (sessionStorage) so a reload scopes the conversation list to the
 * project the tab was on, then the browser-wide last project.  undefined
 * when nothing is stored or the instance id is not known yet; never falls
 * back to the unscoped key, which may name another installation's project.
 */
export function readLastProjectId(): string | undefined {
  const tabId = readTabProjectId();
  if (tabId) return tabId;
  try { return localStorage.getItem(lastProjectKey()) || undefined; } catch { return undefined; }
}

interface ProjectContextType {
  // Project state
  currentProject: Project | null;
  projects: ProjectListItem[];
  isLoadingProject: boolean;
  switchProject: (projectId: string) => Promise<void>;
  refreshProjects: () => Promise<void>;
  updateProject: (id: string, updates: ProjectUpdate) => Promise<void>;
  deleteProject: (id: string) => Promise<void>;
  mergeProjects: (sourceId: string, targetId: string) => Promise<void>;
  createProject: (path: string, name?: string, templateId?: string, createDirectory?: boolean) => Promise<Project>;
  
  // Context state
  contexts: Context[];
  isLoadingContexts: boolean;
  createContext: (name: string, files: string[]) => Promise<Context>;
  updateContext: (id: string, updates: ContextUpdate) => Promise<void>;
  deleteContext: (id: string) => Promise<void>;
  
  // Skill state
  skills: Skill[];
  isLoadingSkills: boolean;
  // Which project ``skills`` describes; null until the first load.  Consumers
  // that reconcile against ``skills`` must gate on this equalling currentProject.id.
  skillsProjectId: string | null;
  createSkill: (data: SkillCreate) => Promise<Skill>;
  updateSkill: (id: string, updates: SkillUpdate) => Promise<void>;
  deleteSkill: (id: string) => Promise<void>;
  
  // Active lens (current selection)
  activeContextIds: string[];
  activeSkillIds: string[];
  additionalFiles: string[];
  additionalPrompt: string | null;
  setActiveContextIds: (ids: string[]) => void;
  setActiveSkillIds: (ids: string[]) => void;
  addContextToLens: (contextId: string) => void;
  removeContextFromLens: (contextId: string) => void;
  addSkillToLens: (skillId: string) => void;
  removeSkillFromLens: (skillId: string) => void;
  setAdditionalFiles: (files: string[]) => void;
  setAdditionalPrompt: (prompt: string | null) => void;
  clearLens: () => void;
  
  // Computed values
  activeFiles: string[];
  activeSkillPrompts: string;
  activeModelOverrides: Record<string, any>;
  activeToolIds: string[];
  tokenInfo: TokenCalculationResponse | null;
  isCalculatingTokens: boolean;
}

const ProjectContext = createContext<ProjectContextType | undefined>(undefined);

export function ProjectProvider({ children }: { children: ReactNode }) {
  // Project state
  const [currentProject, setCurrentProject] = useState<Project | null>(null);
  const [projects, setProjects] = useState<ProjectListItem[]>([]);
  const [isLoadingProject, setIsLoadingProject] = useState(true);
  
  // Context state
  const [contexts, setContexts] = useState<Context[]>([]);
  const [isLoadingContexts, setIsLoadingContexts] = useState(false);
  
  // Skill state
  const [skills, setSkills] = useState<Skill[]>([]);
  const [isLoadingSkills, setIsLoadingSkills] = useState(false);
  // Which project the loaded ``skills`` list belongs to.  Needed because
  // switchProject restores the NEW project's lens immediately while the
  // skills fetch is still in flight, so for one render ``skills`` describes
  // the OLD project — reconciling the lens against it would prune every id.
  const [skillsProjectId, setSkillsProjectId] = useState<string | null>(null);
  
  // The Bench creates, edits and deletes skills through useBench(); it
  // announces SKILLS_CHANGED_EVENT so this list, which the chip bar and the
  // Skills tab resolve bench items against by name, is reloaded rather than
  // waiting for a page reload.
  const [skillsRevision, setSkillsRevision] = useState(0);
  useEffect(() => {
    const onChanged = (e: Event) => {
      const pid = (e as CustomEvent).detail?.projectId;
      if (!pid || pid === (window as any).__ZIYA_CURRENT_PROJECT_ID__) setSkillsRevision(r => r + 1);
    };
    window.addEventListener(SKILLS_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(SKILLS_CHANGED_EVENT, onChanged);
  }, []);

  // ── Lens persistence helpers ──────────────────────────────────────
  // Store active context/skill IDs per project in localStorage so they
  // survive page reloads AND project switches.
  const _lensKey = (projectId: string) => scopedNameSync(`ZIYA_LENS_${projectId}`);

  const _saveLens = useCallback((projectId: string, ctxIds: string[], skillIds: string[]) => {
    try {
      localStorage.setItem(_lensKey(projectId), JSON.stringify({ contextIds: ctxIds, skillIds }));
    } catch { /* quota exceeded — non-fatal */ }
  }, []);

  const _loadLens = useCallback((projectId: string): { contextIds: string[]; skillIds: string[] } => {
    try {
      const raw = localStorage.getItem(_lensKey(projectId));
      if (raw) {
        const parsed = JSON.parse(raw);
        return {
          contextIds: Array.isArray(parsed.contextIds) ? parsed.contextIds : [],
          skillIds: Array.isArray(parsed.skillIds) ? parsed.skillIds : [],
        };
      }
    } catch { /* corrupt data — start fresh */ }
    return { contextIds: [], skillIds: [] };
  }, []);

  // Active lens state
  const [activeContextIds, _setActiveContextIds] = useState<string[]>([]);
  const [activeSkillIds, _setActiveSkillIds] = useState<string[]>([]);

  // Wrapped setters that auto-persist to localStorage
  const setActiveContextIds = useCallback((ids: string[] | ((prev: string[]) => string[])) => {
    _setActiveContextIds(prev => {
      const next = typeof ids === 'function' ? ids(prev) : ids;
      // Persist (needs current project ID — read from ref to avoid stale closure)
      const pid = (window as any).__ZIYA_CURRENT_PROJECT_ID__;
      if (pid) _saveLens(pid, next, _activeSkillIdsRef.current);
      return next;
    });
  }, [_saveLens]);

  const setActiveSkillIds = useCallback((ids: string[] | ((prev: string[]) => string[])) => {
    _setActiveSkillIds(prev => {
      const next = typeof ids === 'function' ? ids(prev) : ids;
      const pid = (window as any).__ZIYA_CURRENT_PROJECT_ID__;
      if (pid) _saveLens(pid, _activeContextIdsRef.current, next);
      return next;
    });
  }, [_saveLens]);

  // Refs to let the setters read each other's current value without
  // creating circular dependencies.
  const _activeContextIdsRef = React.useRef(activeContextIds);
  const _activeSkillIdsRef = React.useRef(activeSkillIds);
  React.useEffect(() => { _activeContextIdsRef.current = activeContextIds; }, [activeContextIds]);
  React.useEffect(() => { _activeSkillIdsRef.current = activeSkillIds; }, [activeSkillIds]);

  const [additionalFiles, setAdditionalFiles] = useState<string[]>([]);
  const [additionalPrompt, setAdditionalPrompt] = useState<string | null>(null);
  
  // Token calculation
  const [tokenInfo, setTokenInfo] = useState<TokenCalculationResponse | null>(null);
  const [isCalculatingTokens, setIsCalculatingTokens] = useState(false);
  const [astRevision, setAstRevision] = useState(0);

  // When set, no usable project was found at boot — show the first-run picker.
  // Holds the startup context so the picker knows whether the startup
  // directory is too broad to offer as a project (rootKind).
  const [firstRun, setFirstRun] = useState<StartupInfo | null>(null);
  
  // Initialize - load current project
  useEffect(() => {
    const init = async () => {
      // Fetch project list immediately before any awaits.  The folder-scan
      // route calls get_ignored_patterns() synchronously inside the async
      // handler, blocking the uvicorn event loop for the duration of the
      // gitignore walk.  If listProjects arrives after that starts it has to
      // queue for potentially seconds.  Dispatching it first ensures it lands
      // at the server before fetchFolders() is triggered by the currentProject
      // state change that follows.
      projectApi.listProjects()
        .then(setProjects)
        .catch(err => console.error('Failed to load project list:', err));

      // Migrate from old sessionStorage key (one-time)
      try {
        const legacySkills = sessionStorage.getItem('ZIYA_ACTIVE_SKILL_IDS');
        if (legacySkills) {
          // Will be merged into the project-scoped key once we know the project ID
          (window as any).__ZIYA_LEGACY_SKILL_IDS__ = JSON.parse(legacySkills);
          sessionStorage.removeItem('ZIYA_ACTIVE_SKILL_IDS');
          console.log('ProjectContext: Migrated legacy skill IDs from sessionStorage');
        }
      } catch {}

      try {
        setIsLoadingProject(true);
        
        console.log('ProjectContext: Initializing (fast path)...');
        
        // ── Startup context from server (root + explicit-flag) ───────
        let startup: StartupInfo | null = null;
        try {
          startup = await projectApi.getStartupInfo();
        } catch (e) {
          console.warn('ProjectContext: startup info unavailable, using legacy fallback', e);
        }
        // Establish which installation this origin is serving BEFORE any
        // origin-scoped storage is touched.  The fetch latch has normally
        // already seen X-Ziya-Instance on the startup response; this call
        // covers a legacy backend that sends neither the header nor the
        // field (null = unsuffixed names, today's behaviour).  db.init()
        // and projectSync.join() await this.
        setServerInstanceId(startup?.instanceId || null);

        let project: Project | null = null;

        // (0) A reloaded tab reopens the project it had open.  Per-tab
        // (sessionStorage), so it never follows another tab's switch, and
        // it outranks the explicit startup root: that rule is for NEW
        // sessions, and a reload is not one.
        const tabProjectId = readTabProjectId();
        if (tabProjectId) {
          try {
            project = await projectApi.getProject(tabProjectId);
            console.log('ProjectContext: Restored this tab\'s project:', project.name);
          } catch {
            console.warn('ProjectContext: Tab project ID invalid, falling back');
            forgetTabProjectId();
          }
        }

        if (project) {
          // restored above
        } else if (startup?.explicit) {
          // (a) Explicit --root/--directory always wins for new sessions:
          // open (or create) the project rooted at the startup directory.
          try {
            project = startup.rootProject
              ?? await projectApi.createProject({ path: startup.root });
            console.log('ProjectContext: Explicit startup root wins:', project.name);
          } catch (e) {
            console.error('ProjectContext: Failed to open explicit root project', e);
          }
        } else {
          // Defaulted cwd: prefer this browser's last project, then the
          // server-wide last-accessed, then a project already rooted at cwd.
          const savedId = localStorage.getItem(lastProjectKey());
          if (savedId) {
            try {
              project = await projectApi.getProject(savedId);
              console.log('ProjectContext: Restored last project from localStorage:', project.name);
            } catch {
              console.warn('ProjectContext: Saved project ID invalid, falling back');
              localStorage.removeItem(lastProjectKey());
            }
          }
          if (!project && (startup?.hasAnyProjects ?? true)) {
            try {
              project = await projectApi.getLastAccessedProject();
              console.log('ProjectContext: Using last-accessed project:', project.name);
            } catch { /* fall through */ }
          }
          if (!project && startup?.rootProject) {
            project = startup.rootProject;
            console.log('ProjectContext: Using project rooted at startup dir:', project.name);
          }
        }

        // ── First-run / nothing usable: ask the user what to do ──────
        if (!project) {
          // Whenever the server gave us startup context and none of the
          // paths above produced a project, ask rather than guess.  The
          // server now refuses projects whose directory is gone, so "some
          // projects exist but none is usable" is a real state; falling to
          // /projects/current here would 400 (no X-Project-Root yet) and
          // leave the tab with no project AND no picker.
          if (startup) {
            console.log('ProjectContext: No usable project — prompting user');
            setFirstRun(startup);
            setIsLoadingProject(false);
            return;
          }
          // Safety net (e.g. old backend without /startup): open cwd project.
          project = await projectApi.getCurrentProject();
          console.log('ProjectContext: Fell back to CWD project:', project.name);
        }
        
        setCurrentProject(project);
        (window as any).__ZIYA_CURRENT_PROJECT_ID__ = project.id;
        rememberProject(project.id);
        
        // Restore lens state for this project
        const savedLens = _loadLens(project.id);
        const legacySkills = (window as any).__ZIYA_LEGACY_SKILL_IDS__;
        if (legacySkills && Array.isArray(legacySkills)) {
          const merged = new Set([...savedLens.skillIds, ...legacySkills]);
          savedLens.skillIds = Array.from(merged);
          delete (window as any).__ZIYA_LEGACY_SKILL_IDS__;
          console.log('ProjectContext: Merged legacy skill IDs:', legacySkills);
        }
        if (savedLens.contextIds.length > 0 || savedLens.skillIds.length > 0) {
          console.log('ProjectContext: Restoring lens state:', savedLens);
          _setActiveContextIds(savedLens.contextIds);
          _setActiveSkillIds(savedLens.skillIds);
        }
        
      } catch (error) {
        console.error('Failed to initialize project:', error);
      } finally {
        setIsLoadingProject(false);
      }
    };
    init();
  }, []);
  
  // Expose current project path globally for FolderContext (avoids circular hook dependency)
  useEffect(() => {
    (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = currentProject?.path || null;
    (window as any).__ZIYA_CURRENT_PROJECT_ID__ = currentProject?.id || null;
  }, [currentProject?.path]);
  
  // Load contexts when project changes
  useEffect(() => {
    if (!currentProject) {
      setContexts([]);
      return;
    }
    
    const loadContexts = async () => {
      setIsLoadingContexts(true);
      try {
        const ctx = await contextApi.listContexts(currentProject.id);
        setContexts(ctx);
      } catch (error) {
        console.error('Failed to load contexts:', error);
      } finally {
        setIsLoadingContexts(false);
      }
    };
    loadContexts();
  }, [currentProject?.id]);
  
  // Load skills when project changes
  useEffect(() => {
    if (!currentProject) {
      setSkills([]);
      setSkillsProjectId(null);
      return;
    }
    
    const loadSkills = async () => {
      setIsLoadingSkills(true);
      try {
        const skls = await skillApi.listSkills(currentProject.id);
        setSkills(skls);
        setSkillsProjectId(currentProject.id);
      } catch (error) {
        console.error('Failed to load skills:', error);
      } finally {
        setIsLoadingSkills(false);
      }
    };
    loadSkills();
  }, [currentProject?.id, skillsRevision]);

  // Drop lens ids that no longer resolve to a loaded skill.
  //
  // The lens outlives the skills it names.  ``deleteSkillFn`` prunes only
  // in the tab that performed the delete, and a backend-side deletion
  // (built-in adoption superseding a promoted custom skill) never notifies
  // the browser at all — so a dead id survives every reload.  The failure
  // is silent and total: SkillsSection renders cards from ``skills``, so a
  // dead id matches no card and EVERY card reads "off", while
  // activeSkillPrompts guards on ``if (skill)`` and injects nothing.  That
  // is indistinguishable from the skill having been switched off.
  //
  // Guards matter more than the prune: acting on a list that is still
  // loading, or that belongs to another project, destroys a good lens.
  useEffect(() => {
    if (!currentProject || isLoadingSkills) return;
    if (skillsProjectId !== currentProject.id) return;
    if (skills.length === 0 || activeSkillIds.length === 0) return;
    const stale = staleSkillIds(activeSkillIds, skills);
    if (stale.length === 0) return;
    console.warn('ProjectContext: pruning stale lens skill ids:', stale);
    const live = new Set(skills.map(s => s.id));
    setActiveSkillIds(prev => prev.filter(id => live.has(id)));
  }, [
    currentProject?.id, isLoadingSkills, skillsProjectId,
    skills, activeSkillIds, setActiveSkillIds,
  ]);

  // Hydrate full prompt bodies for any skills that are active but whose
  // body was omitted by listSkills (file-backed project/user skills, served
  // with load_body=False for a cheap catalog).  The interactive toggle
  // (addSkillToLens) hydrates on activation, but lens restore on page load /
  // project switch sets activeSkillIds directly from localStorage, bypassing
  // it — without this, a skill that was active before a reload injects an
  // empty "[Active Skill: <name>]" prompt.
  useEffect(() => {
    if (!currentProject || skills.length === 0 || activeSkillIds.length === 0) return;
    const needHydration = activeSkillIds.filter(id => {
      const s = skills.find(sk => sk.id === id);
      return s && !s.prompt;
    });
    if (needHydration.length === 0) return;
    Promise.all(
      needHydration.map(id =>
        skillApi.getSkill(currentProject.id, id)
          .then(full => (full?.prompt ? { id, full } : null))
          .catch(() => null)
      )
    ).then(results => {
      const valid = results.filter((r): r is { id: string; full: Skill } => r !== null);
      if (valid.length === 0) return;
      setSkills(prev => prev.map(s => {
        const hit = valid.find(v => v.id === s.id);
        return hit ? { ...s, ...hit.full } : s;
      }));
    });
  }, [currentProject?.id, skills, activeSkillIds]);
  
  // Which lens entries actually mean "inject this skill".
  //
  // ``activeSkillIds`` carries TWO OPPOSITE meanings, selected by the
  // skill's visibility (see SkillsSection.getLevel):
  //   - user_selectable    : membership means the user switched it ON
  //   - model_discoverable : membership means the user switched it OFF
  //
  // Every consumer below looped the RAW array, so switching a discoverable
  // skill OFF injected the prompt being suppressed AND applied that skill's
  // modelOverrides (temperature / model / thinkingMode), toolIds and files —
  // turning off Packet Diagrams could silently change the model settings for
  // the whole conversation.  Kept in one memo so the five consumers cannot
  // drift apart again; the predicate itself lives in utils/skillActivation
  // so it is unit-testable without rendering this provider.
  const effectiveActiveSkillIds = useMemo(
    () => computeEffectiveActiveSkillIds(activeSkillIds, skills),
    [activeSkillIds, skills],
  );
  
  // Calculate active files from contexts + additional
  const activeFiles = useMemo(() => {
    const files = new Set<string>();
    
    // Add files from active contexts
    for (const ctxId of activeContextIds) {
      const ctx = contexts.find(c => c.id === ctxId);
      if (ctx) {
        ctx.files.forEach(f => files.add(f));
      }
    }
    
    // Add additional files
    additionalFiles.forEach(f => files.add(f));
    
    // Add files from active skills
    for (const skillId of effectiveActiveSkillIds) {
      const skill = skills.find(s => s.id === skillId);
      if (skill?.files) {
        skill.files.forEach(f => files.add(f));
      }
    }

    return Array.from(files);
  }, [activeContextIds, effectiveActiveSkillIds, additionalFiles, contexts, skills]);
  
  // Combine active skill prompts
  const activeSkillPrompts = useMemo(() => {
    const prompts: string[] = [];
    
    for (const skillId of effectiveActiveSkillIds) {
      const skill = skills.find(s => s.id === skillId);
      if (skill) {
        prompts.push(formatActiveSkillPrompt(skill));
      }
    }
    
    if (additionalPrompt) {
      prompts.push(additionalPrompt);
    }
    
    return prompts.join('\n\n');
  }, [effectiveActiveSkillIds, additionalPrompt, skills]);
  
  // Recalculate tokens when selection changes
  // Merge modelOverrides from all active skills (last-write-wins per key)
  const activeModelOverrides = useMemo(() => {
    const merged: Record<string, any> = {};
    for (const skillId of effectiveActiveSkillIds) {
      const skill = skills.find(s => s.id === skillId);
      if (skill?.modelOverrides) {
        if (skill.modelOverrides.temperature !== undefined)
          merged.temperature = skill.modelOverrides.temperature;
        if (skill.modelOverrides.maxOutputTokens !== undefined)
          merged.maxOutputTokens = skill.modelOverrides.maxOutputTokens;
        if (skill.modelOverrides.thinkingMode !== undefined)
          merged.thinkingMode = skill.modelOverrides.thinkingMode;
      }
    }
    return merged;
  }, [effectiveActiveSkillIds, skills]);

  // Collect toolIds from active skills for tool filtering
  const activeToolIds = useMemo(() => {
    const ids = new Set<string>();
    for (const skillId of effectiveActiveSkillIds) {
      const skill = skills.find(s => s.id === skillId);
      if (skill?.toolIds) {
        skill.toolIds.forEach(t => ids.add(t));
      }
      if (skill?.allowedTools) {
        skill.allowedTools.forEach(t => ids.add(t));
      }
    }
    return Array.from(ids);
  }, [effectiveActiveSkillIds, skills]);

  // Bump astRevision when background AST indexing completes.
  // This is fired by FolderContext when the ws/file-tree WebSocket
  // delivers an ast_indexing_complete event from the backend.
  useEffect(() => {
    const handler = () => setAstRevision(r => r + 1);
    window.addEventListener('astIndexingComplete', handler);
    return () => window.removeEventListener('astIndexingComplete', handler);
  }, []);

  useEffect(() => {
    if (!currentProject) {
      setTokenInfo(null);
      return;
    }
    
    if (activeFiles.length === 0 && effectiveActiveSkillIds.length === 0 && !additionalPrompt) {
      setTokenInfo(null);
      return;
    }
    
    const calculateTokens = async () => {
      setIsCalculatingTokens(true);
      try {
        const info = await tokenApi.calculateTokens(
          currentProject.id,
          additionalFiles,
          activeContextIds,
          // Suppression markers must not be billed: a discoverable skill
          // toggled OFF is present in activeSkillIds, and app/api/tokens.py
          // sums the tokenCount of every id it is handed.
          effectiveActiveSkillIds,
          additionalPrompt || undefined
        );
        setTokenInfo(info);
      } catch (error) {
        console.error('Failed to calculate tokens:', error);
      } finally {
        setIsCalculatingTokens(false);
      }
    };
    
    // Debounce calculation
    const timeout = setTimeout(calculateTokens, 300);
    return () => clearTimeout(timeout);
  }, [currentProject?.id, activeFiles, activeContextIds, effectiveActiveSkillIds, additionalFiles, additionalPrompt, astRevision]);
  
  // Project actions
  const switchProject = useCallback(async (projectId: string) => {
    setIsLoadingProject(true);
    
    try {
      // Save current lens state for the project we're leaving
      const leavingId = (window as any).__ZIYA_CURRENT_PROJECT_ID__;
      if (leavingId) {
        _saveLens(leavingId, _activeContextIdsRef.current, _activeSkillIdsRef.current);
      }

      // 1. Load the project data FIRST
      const project = await projectApi.getProject(projectId);
      setCurrentProject(project);
      
      // 2. Update global path SYNCHRONOUSLY (before any events)
      (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = project.path;
      (window as any).__ZIYA_CURRENT_PROJECT_ID__ = project.id;
      rememberProject(project.id);
      
      // 3. Restore lens state for the project we're switching TO
      const savedLens = _loadLens(project.id);
      console.log(`ProjectContext: Restoring lens for project ${project.name}:`, savedLens);
      _setActiveContextIds(savedLens.contextIds);
      _setActiveSkillIds(savedLens.skillIds);
      setAdditionalFiles([]);
      setAdditionalPrompt(null);
      
      // 4. Dispatch single event with all project data
      window.dispatchEvent(new CustomEvent('projectSwitched', {
        detail: { 
          projectId: project.id,
          projectPath: project.path,
          projectName: project.name
        }
      }));
      
      console.log(`✅ Switched to project: ${project.name} at ${project.path}`);
    } catch (error) {
      console.error('Failed to switch project:', error);
      message.error(error instanceof Error ? error.message : 'Failed to switch project');
      throw error;
    } finally {
      setIsLoadingProject(false);
    }
  }, []);
  
  const refreshProjects = useCallback(async () => {
    const allProjects = await projectApi.listProjects();
    setProjects(allProjects);
  }, []);
  
  // templateId is optional and omitted rather than passed as undefined-in-a-
  // key so the server sees no field at all and runs its own detection —
  // autodetect is the default path, not a fallback for a failed lookup.
  const createProjectFn = useCallback(async (
    path: string, name?: string, templateId?: string, createDirectory?: boolean,
  ) => {
    const newProject = await projectApi.createProject({
      path, name,
      ...(templateId ? { templateId } : {}),
      ...(createDirectory ? { createDirectory: true } : {}),
    });
    
    // Add to projects list
    setProjects(prev => [...prev, {
      ...newProject,
      isCurrentWorkingDirectory: false,
      conversationCount: 0,
    }]);
    
    // Auto-switch to new project
    await switchProject(newProject.id);
    
    console.log(`✅ Created and switched to project: ${newProject.name} at ${newProject.path}`);
    
    return newProject;
  }, [switchProject]);
  
  const updateProjectFn = useCallback(async (id: string, updates: ProjectUpdate) => {
    const updated = await projectApi.updateProject(id, updates);
    
    // Update in state
    if (currentProject?.id === id) {
      setCurrentProject(updated);
    }
    setProjects(prev => prev.map(p => p.id === id ? { ...p, ...updated } : p));
  }, [currentProject]);
  
  const deleteProjectFn = useCallback(async (id: string) => {
    if (currentProject?.id === id) {
      throw new Error('Cannot delete the currently active project');
    }

    await projectApi.deleteProject(id);
    setProjects(prev => prev.filter(p => p.id !== id));
  }, [currentProject]);

  const mergeProjectsFn = useCallback(async (sourceId: string, targetId: string) => {
    if (sourceId === targetId) {
      throw new Error('Cannot merge a project into itself');
    }

    // Reassign conversations and folders directly in IndexedDB
    const allConversations = await db.getConversations();
    const reassignedConvIds = allConversations.filter(c => c.projectId === sourceId).map(c => c.id);
    const updated = allConversations.map(c =>
      c.projectId === sourceId
        ? (reassignedConvIds.push(c.id), { ...c, projectId: targetId, _version: Date.now() })
        : c
    );
    await db.saveConversations(updated);

    const allFolders = await db.getFolders();
    const foldersToUpdate = allFolders.filter(f => f.projectId === sourceId);
    for (const folder of foldersToUpdate) {
      await db.saveFolder({ ...folder, projectId: targetId });
    }

    // Push the reassigned records to the server under targetId BEFORE deleting
    // sourceId.  deleteProject below wipes the server's per-project chat
    // storage for sourceId; without this push, the reassigned conversations
    // exist only in local IDB and are invisible to any other browser /
    // machine — and lost entirely if this IDB is cleared.
    try {
      if (reassignedConvIds.length > 0) {
        const reassignedConvs = updated
          .filter(c => reassignedConvIds.includes(c.id))
          .map(c => syncApi.conversationToServerChat(c, targetId));
        await syncApi.bulkSync(targetId, reassignedConvs);
        console.log(`📡 MERGE: Pushed ${reassignedConvs.length} reassigned conversations to ${targetId}`);
      }
      if (foldersToUpdate.length > 0) {
        const reassignedFolders = foldersToUpdate.map(f => ({ ...f, projectId: targetId }));
        await folderSyncApi.bulkSyncFolders(targetId, reassignedFolders);
        console.log(`📡 MERGE: Pushed ${reassignedFolders.length} reassigned folders to ${targetId}`);
      }
    } catch (e) {
      console.error('📡 MERGE: Failed to push reassigned records to target project — aborting merge to avoid data loss:', e);
      throw new Error('Failed to migrate conversations to target project. Source project not deleted.');
    }

    // Push the reassigned records to the server under targetId BEFORE
    // calling deleteProject below.  deleteProject wipes the server's
    // per-project chat storage for sourceId; without this push, the
    // reassigned conversations exist only in local IDB and are invisible
    // to any other browser / machine — and lost entirely if this IDB is
    // cleared.  We abort the merge if the push fails so the user does not
    // silently lose data.
    try {
      if (reassignedConvIds.length > 0) {
        const reassignedConvs = updated
          .filter(c => reassignedConvIds.includes(c.id))
          .map(c => syncApi.conversationToServerChat(c, targetId));
        await syncApi.bulkSync(targetId, reassignedConvs);
        console.log(`📡 MERGE: Pushed ${reassignedConvs.length} reassigned conversations to ${targetId}`);
      }
      if (foldersToUpdate.length > 0) {
        const reassignedFolders = foldersToUpdate.map(f => ({ ...f, projectId: targetId }));
        await folderSyncApi.bulkSyncFolders(targetId, reassignedFolders);
        console.log(`📡 MERGE: Pushed ${reassignedFolders.length} reassigned folders to ${targetId}`);
      }
    } catch (e) {
      console.error('📡 MERGE: Failed to push reassigned records to target project — aborting:', e);
      throw new Error('Failed to migrate conversations to target project. Source project not deleted.');
    }

    console.log(
      `📦 MERGE: Reassigned ${updated.filter(c => c.projectId === targetId && allConversations.find(o => o.id === c.id)?.projectId === sourceId).length} conversations and ${foldersToUpdate.length} folders from ${sourceId} to ${targetId}`
    );

    // Delete the source project from backend storage
    await projectApi.deleteProject(sourceId);
    setProjects(prev => prev.filter(p => p.id !== sourceId));

    // If the deleted project was the current project, switch to target
    if (currentProject?.id === sourceId) {
      await switchProject(targetId);
    }

    // Notify ChatContext to reload from IndexedDB so it picks up the reassigned items
    window.dispatchEvent(new CustomEvent('projectSwitched', {
      detail: { projectId: targetId, projectPath: '', projectName: '' }
    }));
  }, [currentProject, switchProject]);

  // Context actions
  const createContextFn = useCallback(async (name: string, files: string[]) => {
    if (!currentProject) throw new Error('No project selected');
    
    const ctx = await contextApi.createContext(currentProject.id, { name, files });
    setContexts(prev => [...prev, ctx]);
    
    // Auto-activate the new context
    setActiveContextIds(prev => [...prev, ctx.id]);
    
    // Remove these files from additionalFiles since they're now in a context
    setAdditionalFiles(prev => prev.filter(f => !files.includes(f)));
    
    return ctx;
  }, [currentProject]);
  
  const updateContextFn = useCallback(async (id: string, updates: ContextUpdate) => {
    if (!currentProject) return;
    
    const updated = await contextApi.updateContext(currentProject.id, id, updates);
    setContexts(prev => prev.map(c => c.id === id ? updated : c));
  }, [currentProject]);
  
  const deleteContextFn = useCallback(async (id: string) => {
    if (!currentProject) return;
    
    await contextApi.deleteContext(currentProject.id, id);
    setContexts(prev => prev.filter(c => c.id !== id));
    setActiveContextIds(prev => prev.filter(cid => cid !== id));
  }, [currentProject]);
  
  // Skill actions
  // Each write announces BENCH_CHANGED_EVENT: the Skills tab draws its cards
  // from ``skills`` but enables them through a useBench() view, which has no
  // item for a skill created (or renamed) after it was fetched.
  const createSkillFn = useCallback(async (data: SkillCreate) => {
    if (!currentProject) throw new Error('No project selected');
    
    const skill = await skillApi.createSkill(currentProject.id, data);
    setSkills(prev => [...prev, skill]);
    announceBenchChanged(currentProject.id);
    
    return skill;
  }, [currentProject]);
  
  const updateSkillFn = useCallback(async (id: string, updates: SkillUpdate) => {
    if (!currentProject) return;
    
    const updated = await skillApi.updateSkill(currentProject.id, id, updates);
    setSkills(prev => prev.map(s => s.id === id ? updated : s));
    announceBenchChanged(currentProject.id);
  }, [currentProject]);
  
  const deleteSkillFn = useCallback(async (id: string) => {
    if (!currentProject) return;
    
    await skillApi.deleteSkill(currentProject.id, id);
    setSkills(prev => prev.filter(s => s.id !== id));
    setActiveSkillIds(prev => prev.filter(sid => sid !== id));
    announceBenchChanged(currentProject.id);
  }, [currentProject]);
  
  const addContextToLens = useCallback((contextId: string) => {
    const ctx = contexts.find(c => c.id === contextId);
    if (!ctx) return;
    
    setActiveContextIds(prev => 
      prev.includes(contextId) ? prev : [...prev, contextId]
    );
    
    // Dispatch event to add files to tree selection
    window.dispatchEvent(new CustomEvent('addFilesToSelection', {
      detail: { files: ctx.files }
    }));
  }, [contexts]);
  
  const removeContextFromLens = useCallback((contextId: string) => {
    const ctx = contexts.find(c => c.id === contextId);
    if (!ctx) return;
    
    setActiveContextIds(prev => prev.filter(id => id !== contextId));
    
    // Dispatch event to remove files from tree selection
    window.dispatchEvent(new CustomEvent('removeFilesFromSelection', {
      detail: { files: ctx.files }
    }));
  }, [contexts]);
  
  const addSkillToLens = useCallback((skillId: string) => {
    setActiveSkillIds(prev => 
      prev.includes(skillId) ? prev : [...prev, skillId]
    );

    // File-backed skills (project/user) are returned by listSkills with the
    // body omitted — the backend discovers them with load_body=False for a
    // cheap catalog (progressive disclosure stage 1).  So skill.prompt is ""
    // until hydrated.  Activating one and relying on that empty prompt injects
    // "[Active Skill: <name>]\n" with no instructions, which is why the
    // a file-backed metrics skill appeared active but was unusable.  Fetch the full
    // skill (GET /skills/{id} → storage.get → load_body=True) and patch the
    // body into local state so activeSkillPrompts produces the real prompt.
    const skill = skills.find(s => s.id === skillId);
    if (currentProject && skill && !skill.prompt) {
      skillApi.getSkill(currentProject.id, skillId)
        .then(full => {
          if (full?.prompt) {
            setSkills(prev => prev.map(s => s.id === skillId ? { ...s, ...full } : s));
          }
        })
        .catch(err => console.error(`Failed to hydrate skill ${skillId}:`, err));
    }

    // Auto-activate contexts referenced by this skill
    if (skill?.contextIds && skill.contextIds.length > 0) {
      setActiveContextIds(prev => {
        const merged = new Set([...prev, ...skill.contextIds!]);
        return Array.from(merged);
      });
    }
  }, [skills, currentProject]);
  const removeSkillFromLens = useCallback((skillId: string) => {
    setActiveSkillIds(prev => prev.filter(id => id !== skillId));
  }, []);
  
  const clearLens = useCallback(() => {
    setActiveContextIds([]);
    setActiveSkillIds([]);
    setAdditionalFiles([]);
    setAdditionalPrompt(null);
    // Also clear persisted state
    const pid = (window as any).__ZIYA_CURRENT_PROJECT_ID__;
    if (pid) {
      try { localStorage.removeItem(_lensKey(pid)); } catch {}
    }
  }, []);
  
  const value = useMemo(() => ({
    // Projects
    currentProject,
    projects,
    isLoadingProject,
    switchProject,
    refreshProjects,
    updateProject: updateProjectFn,
    createProject: createProjectFn,
    deleteProject: deleteProjectFn,
    mergeProjects: mergeProjectsFn,
    
    // Contexts
    contexts,
    isLoadingContexts,
    createContext: createContextFn,
    updateContext: updateContextFn,
    deleteContext: deleteContextFn,
    
    // Skills
    skills,
    isLoadingSkills,
    skillsProjectId,
    createSkill: createSkillFn,
    updateSkill: updateSkillFn,
    deleteSkill: deleteSkillFn,
    
    // Active lens
    activeContextIds,
    activeSkillIds,
    additionalFiles,
    additionalPrompt,
    setActiveContextIds,
    setActiveSkillIds,
    addContextToLens,
    removeContextFromLens,
    addSkillToLens,
    removeSkillFromLens,
    setAdditionalFiles,
    setAdditionalPrompt,
    clearLens,
    
    // Computed
    activeFiles,
    activeSkillPrompts,
    activeModelOverrides,
    activeToolIds,
    tokenInfo,
    isCalculatingTokens,
  }), [
    currentProject,
    projects,
    isLoadingProject,
    switchProject,
    refreshProjects,
    updateProjectFn,
    createProjectFn,
    deleteProjectFn,
    mergeProjectsFn,
    contexts,
    isLoadingContexts,
    createContextFn,
    updateContextFn,
    deleteContextFn,
    skills,
    isLoadingSkills,
    skillsProjectId,
    createSkillFn,
    updateSkillFn,
    deleteSkillFn,
    activeContextIds,
    activeSkillIds,
    additionalFiles,
    additionalPrompt,
    addContextToLens,
    removeContextFromLens,
    addSkillToLens,
    removeSkillFromLens,
    clearLens,
    activeFiles,
    activeSkillPrompts,
    activeModelOverrides,
    activeToolIds,
    tokenInfo,
    isCalculatingTokens,
  ]);
  
  return (
    <ProjectContext.Provider value={value}>
      {firstRun && (
        <FirstRunProjectDialog
          root={firstRun.root}
          rootKind={firstRun.rootKind}
          suggestedProjectDir={firstRun.suggestedProjectDir}
          repositoryRoot={firstRun.repositoryRoot}
          createProject={createProjectFn}
          onResolved={() => setFirstRun(null)}
        />
      )}
      {children}
    </ProjectContext.Provider>
  );
}

export function useProject() {
  const context = useContext(ProjectContext);
  if (!context) {
    throw new Error('useProject must be used within ProjectProvider');
  }
  return context;
}

/** Same as useProject, but undefined outside a ProjectProvider (strips and
 *  widgets that also mount standalone or under test). */
export function useProjectOptional(): ProjectContextType | undefined {
  return useContext(ProjectContext);
}
