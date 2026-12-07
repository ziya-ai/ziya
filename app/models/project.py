"""
Project data models.
"""
from pydantic import BaseModel
from typing import Dict, List, Literal, Optional
from app.models.task_card import TaskScope

class WritePolicy(BaseModel):
    """Per-project write policy overrides."""
    safe_write_paths: List[str] = []
    allowed_write_patterns: List[str] = []
    allowed_interpreters: List[str] = []
    always_blocked: List[str] = []

class ContextManagementSettings(BaseModel):
    """Per-project automatic context management settings."""
    auto_add_diff_files: bool = True
    # Per-file token cap for automatically added context files.
    # Files larger than this are never auto-added.  0 disables the limit.
    auto_add_token_limit: int = 12500
    # Aggregate cap (running total) across ALL auto-added files, on top of
    # the per-file cap above.  Many individually-small files auto-added over
    # a long session otherwise accumulate without bound — the pattern that
    # let a token badge show <100k while the submitted prompt exceeded 1M.
    # 0 disables the limit.
    auto_add_aggregate_budget: int = 100000
    # Replay-time elision of tool-result bodies that are provably redundant
    # with a LATER result in the same history (contained in a later read of
    # the same file, or an identical body recurring).  The record is never
    # modified; only what is replayed to the model changes.  See
    # app/utils/tool_history_rewrite.py and design/tool-result-aging.md.
    elide_redundant_tool_results: bool = True
    # Tributary fold (design/tributary-fold.md): an assistant turn with at
    # least fold_min_calls tool blocks and prose after the last one is
    # replayed, once fold_grace_turns further human messages exist, as its
    # pre-hunt prose + a placeholder (call labels, counts, a content-
    # addressed tb-… handle recoverable via recall_tributary) + its final
    # prose.  Calls, results and interim narration are folded; the record
    # is never modified.  Nothing folds until the conversation's unfolded
    # replay reaches fold_pressure_ratio of the context limit; then the
    # oldest eligible turns fold first, until the projected size is back
    # under the limit minus tool_history_rewrite.FOLD_PRESSURE_HYSTERESIS.
    # Below pressure a fold costs the model verbatim text it had in view
    # for nothing.  0 folds every eligible turn regardless of pressure.
    fold_tributaries: bool = True
    fold_grace_turns: int = 2
    fold_min_calls: int = 2
    fold_min_chars: int = 1500
    fold_placeholder_max_labels: int = 12
    fold_pressure_ratio: float = 0.92
    # Share of the model's input window that system-added files (inherited
    # from a spawning conversation, written by this one, added by the model)
    # may fill.  Checked when a prompt is assembled; past it the least
    # recently used are set aside as handles.  Files the user selected are
    # never set aside.  0 disables.  See app/utils/context_budget.py and
    # design/context-scopes.md.
    system_context_ratio: float = 0.5

class ProjectSettings(BaseModel):
    defaultContextIds: List[str] = []
    defaultSkillIds: List[str] = []
    writePolicy: Optional[WritePolicy] = None
    contextManagement: Optional[ContextManagementSettings] = None
    externalPaths: List[str] = []
    # Saved project-wide model pin (alias string).  Outermost model
    # scope — inherited by conversations/folders with no more-specific
    # pin.  None = follow the server global model.
    modelPreference: Optional[str] = None
    # Saved project-wide research selectors (see Chat.researchPreference).
    # The outermost layer.
    researchPreference: Optional[Dict[str, str]] = None
    # Deck-level (project-wide) Task Card permissions baseline.  Merged
    # additively with each card's own scope and every block's ancestor
    # chain (see app.models.task_card.merge_scopes and
    # app/agents/block_executor.py) — this is the outermost layer.
    taskScope: Optional[TaskScope] = None
    # Per-project tool modes, ``{tool_name: "disabled"|"gated"|"autonomous"}``
    # (app/utils/project_tool_modes.py).  Absent key = inherit.  Unsigned by
    # decision; not a boundary against a hostile model — see
    # Docs/ThreatModel.md §6 item 7.
    toolModes: Dict[str, Literal["disabled", "gated", "autonomous"]] = {}
    # Which project template seeded these settings, recorded at creation.
    # PROVENANCE ONLY — deliberately NOT consulted when reading settings.
    # Template semantics are apply-once: the values above were stamped in
    # at creation and the project owns them from then on.  This exists so
    # "why is this skill on by default?" is answerable, and so a future
    # explicit "re-apply template" action has something to key off.
    # None means the project predates templates or was created without one.
    templateId: Optional[str] = None

class Project(BaseModel):
    id: str
    name: str
    path: str
    createdAt: int
    lastAccessedAt: int
    settings: ProjectSettings

class ProjectCreate(BaseModel):
    path: Optional[str] = None
    name: Optional[str] = None
    # Explicit template choice from the create dialog.  Omit to let the
    # server autodetect from the directory's build markers, then fall back
    # to the user's default-template preference.  See
    # app.utils.project_templates.resolve_template_id for precedence.
    templateId: Optional[str] = None
    # Create ``path`` (and missing parents) before the project is stored.
    # The first-run dialog sets this when it offers a new project folder in
    # place of a home-directory root.
    createDirectory: bool = False

class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    path: Optional[str] = None
    settings: Optional[ProjectSettings] = None

class ProjectListItem(BaseModel):
    """Project with additional computed fields for list view."""
    id: str
    name: str
    path: str
    lastAccessedAt: int
    isCurrentWorkingDirectory: bool = False
    conversationCount: int = 0
class StartupInfo(BaseModel):
    """Startup-directory context used to seed new web sessions."""
    # Absolute path the server was started in (or --root/--directory).
    root: str
    # True when --root/--directory was passed explicitly on the command line.
    explicit: bool
    hasAnyProjects: bool
    # Project already rooted at ``root``, if one exists (never auto-created).
    rootProject: Optional[Project] = None
    # Stable id of this installation's data store (~/.ziya/instance_id).
    # The client namespaces all origin-scoped browser storage by it so a
    # cache built against one server is never read as belonging to another.
    instanceId: str = ""
    # "home", "filesystem-root" or "above-home" when ``root`` is too broad to
    # be a good project root (app.utils.project_root_advice), else None.
    rootKind: Optional[str] = None
    # A new directory to offer instead; set only when rootKind is.
    suggestedProjectDir: Optional[str] = None
    # Root of the repository that ``root`` is a subdirectory of, when it is
    # one (app.utils.project_root_advice.enclosing_repository_root).
    repositoryRoot: Optional[str] = None
