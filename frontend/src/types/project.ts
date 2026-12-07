/**
 * Project types
 */
import type { TaskScope } from './task_card';

export interface WritePolicy {
  /** "none" = safe paths + patterns only, "new_files" = also create new files anywhere, "all_files" = write any project file */
  direct_write_mode?: 'none' | 'new_files' | 'all_files';
  safe_write_paths?: string[];
  allowed_write_patterns?: string[];
  allowed_interpreters?: string[];
  always_blocked?: string[];
}

export interface ContextManagementSettings {
  /** Automatically add files referenced in diffs to the active context */
  auto_add_diff_files?: boolean;
  /** Per-file token cap for auto-added files (0 = no limit). Default 35000. */
  auto_add_token_limit?: number;
  /** Aggregate token cap across ALL auto-added files combined (0 = no limit). Default 100000. */
  auto_add_aggregate_budget?: number;
  /**
   * Replay-time elision of tool-result bodies provably redundant with a later
   * result (contained in a later read of the same file, or identical). Default true.
   */
  elide_redundant_tool_results?: boolean;
}

export interface ProjectSettings {
  defaultContextIds: string[];
  defaultSkillIds: string[];
  writePolicy?: WritePolicy;
  contextManagement?: ContextManagementSettings;
  // Which template seeded these settings. Provenance only — templates are
  // apply-once, so this is never resolved when reading settings. Use it to
  // explain WHY a default skill is on, not to compute what is on.
  templateId?: string;
  // Saved project-wide model pin (alias string).  The outermost model
  // scope: conversations/folders with no more-specific pin inherit it.
  // Absent = follow the server default.
  modelPreference?: string | null;
  // Saved project-wide research selectors; the outermost research layer.
  researchPreference?: Record<string, string> | null;
  // Deck-level (project-wide) Task Card permissions baseline.  Merged
  // additively with each card's own scope and every ancestor block's
  // scope (see app/models/task_card.py::merge_scopes and
  // app/agents/block_executor.py) — this is the outermost layer.
  taskScope?: TaskScope | null;
  // Per-project tool modes (app/utils/project_tool_modes.py).  Absent key =
  // inherit the global setting.
  toolModes?: Record<string, ProjectToolMode>;
}

export type ProjectToolMode = 'disabled' | 'gated' | 'autonomous';

export interface Project {
  id: string;
  name: string;
  path: string;
  createdAt: number;
  lastAccessedAt: number;
  settings: ProjectSettings;
}

export interface ProjectCreate {
  path?: string;
  name?: string;
  /**
   * Explicit template choice.  Omit to let the server autodetect from the
   * directory's build markers, then fall back to the user's default.
   */
  templateId?: string;
  /** Create `path` (and missing parents) before the project is stored. */
  createDirectory?: boolean;
}

export interface ProjectUpdate {
  name?: string;
  path?: string;
  settings?: ProjectSettings;
}

export interface ProjectListItem {
  id: string;
  name: string;
  path: string;
  lastAccessedAt: number;
  isCurrentWorkingDirectory: boolean;
  conversationCount: number;
}

export interface StartupInfo {
  /** Absolute path the server was started in (or --root/--directory). */
  root: string;
  /** True when --root/--directory was passed explicitly on the command line. */
  explicit: boolean;
  hasAnyProjects: boolean;
  /** Project already rooted at `root`, if one exists (null otherwise). */
  rootProject: Project | null;
  /** Stable id of this installation's data store (~/.ziya/instance_id).
   *  Absent/empty on a pre-feature backend. */
  instanceId?: string;
  /** Why `root` is too broad to be a good project root: "home",
   *  "filesystem-root" or "above-home".  Null or absent when it is fine. */
  rootKind?: string | null;
  /** A new directory to offer instead; set only when rootKind is. */
  suggestedProjectDir?: string | null;
  /** Root of the repository that `root` is a subdirectory of, if it is one. */
  repositoryRoot?: string | null;
}

/** The server's view of a directory proposed as a project root. */
export interface RootAdvice {
  /** The path as the server resolved it. */
  path: string;
  /** "home", "filesystem-root", "above-home", or null when it is fine. */
  kind: string | null;
  exists: boolean;
  /** Root of the repository the directory is a subdirectory of, if it is one. */
  repositoryRoot?: string | null;
}
