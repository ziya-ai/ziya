"""
Project API endpoints.

Handlers here are plain ``def``, not ``async def``: they do synchronous
project-store / template / chat-dir I/O and await nothing, so as ``async
def`` that disk work ran on the event loop (and the startup-path handlers
hit it during startup scans).  Starlette runs plain ``def`` handlers on its
worker threadpool.  ``tests/test_projects_not_event_loop_blocking.py``
enforces this.
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import List, Optional
import os

from ..storage.chats import ChatStorage
from ..models.project import Project, ProjectCreate, ProjectUpdate, ProjectListItem, StartupInfo
from ..storage.projects import ProjectStorage
from ..utils.paths import get_ziya_home

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])

def get_project_storage() -> ProjectStorage:
    return ProjectStorage(get_ziya_home())


# ── Project templates ────────────────────────────────────────────────────
# Registered BEFORE the /{project_id} routes below: FastAPI matches in
# declaration order, so a later /templates would be swallowed by
# /{project_id} and arrive as a project lookup for the id "templates".

class TemplateListResponse(BaseModel):
    """Templates plus the current default, in one round trip.

    Combined because the create dialog needs both to render a single line
    of UI, and two calls would let it paint a stale default.
    """
    templates: List[dict]
    defaultTemplateId: Optional[str] = None


class DetectTemplateResponse(BaseModel):
    templateId: str
    # The marker file that produced the match, so the UI can say
    # "detected from pyproject.toml" rather than asking for trust.
    marker: Optional[str] = None
    detected: bool = False


class SetDefaultTemplateRequest(BaseModel):
    # Explicit null clears the preference.
    templateId: Optional[str] = None


class ApplyTemplateRequest(BaseModel):
    templateId: str


class SnapshotTemplateRequest(BaseModel):
    """Save an existing project's settings as a reusable template.

    The authoring UX is a snapshot rather than a template editor: configure
    one project the way you want, then name it.
    """
    id: str
    name: str
    description: str = ""
    detectMarkers: List[str] = []


@router.get("/templates", response_model=TemplateListResponse)
def list_project_templates():
    """List built-in and user templates, plus the default preference."""
    from ..utils.template_store import all_templates, get_default_template_id
    return TemplateListResponse(
        templates=[t.model_dump() for t in all_templates()],
        defaultTemplateId=get_default_template_id(),
    )


@router.get("/templates/detect", response_model=DetectTemplateResponse)
def detect_project_template(path: str):
    """Sniff a directory for template markers, without creating anything.

    Lets the create dialog show its detection before the user commits.
    """
    from ..utils.project_templates import detect_template
    from ..utils.template_store import all_templates
    resolved = os.path.abspath(os.path.expanduser(path)) if path else path
    got = detect_template(resolved, templates=all_templates())
    return DetectTemplateResponse(
        templateId=got.template_id, marker=got.marker, detected=got.detected,
    )


@router.put("/templates/default", response_model=TemplateListResponse)
def set_default_project_template(data: SetDefaultTemplateRequest):
    """Set or clear the default template for new projects."""
    from ..utils.template_store import (
        all_templates, get_default_template_id, get_template,
        set_default_template_id,
    )
    if data.templateId and get_template(data.templateId) is None:
        raise HTTPException(status_code=404, detail="Template not found")
    set_default_template_id(data.templateId)
    return TemplateListResponse(
        templates=[t.model_dump() for t in all_templates()],
        defaultTemplateId=get_default_template_id(),
    )


@router.delete("/templates/{template_id}")
def delete_project_template(template_id: str):
    """Delete a user template.  Built-ins cannot be deleted.

    Safe for projects created from it: apply-once means they already own
    their settings, and templateId is only provenance.
    """
    from ..utils.template_store import delete_user_template
    try:
        if not delete_user_template(template_id):
            raise HTTPException(status_code=404, detail="Template not found")
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return {"deleted": True, "id": template_id}


@router.get("", response_model=List[ProjectListItem])
def list_projects():
    """List all known projects."""
    storage = get_project_storage()
    projects = storage.list_deduped()
    from app.context import get_project_root
    cwd = get_project_root()
    ziya_home = get_ziya_home()
    projects_dir = ziya_home / "projects"
    
    # Add flag for current working directory
    result = []
    for p in projects:
        result.append(ProjectListItem(
            id=p.id,
            name=p.name,
            path=p.path,
            lastAccessedAt=p.lastAccessedAt,
            isCurrentWorkingDirectory=(p.path == cwd),
            conversationCount=_count_chats(projects_dir / p.id / "chats"),
        ))
    
    return result


def _count_chats(chats_dir) -> int:
    """Count chat JSON files in a project's chats directory (excluding internal files)."""
    from pathlib import Path
    d = Path(chats_dir)
    if not d.is_dir():
        return 0
    return sum(1 for f in d.iterdir() if f.suffix == '.json' and not f.name.startswith('_'))

@router.get("/current", response_model=Project)
def get_current_project():
    """Get or create project for current working directory."""
    storage = get_project_storage()
    # Use the REQUEST-SCOPED root only. get_project_root() falls back to
    # ZIYA_USER_CODEBASE_DIR and then os.getcwd() -- both the server's launch
    # directory -- so a request arriving without X-Project-Root (notably during
    # frontend bootstrap, before __ZIYA_CURRENT_PROJECT_PATH__ is assigned)
    # silently resolved to whatever directory the server was started in.
    #
    # That is not a harmless read: get_by_path() maps it to a real project
    # record and touch() then stamps lastAccessedAt on it, so an unrelated
    # project becomes "most recently accessed". The frontend's reload path
    # (/last-accessed, plus the localStorage id written from this response)
    # then restores THAT project -- a tab whose live state was correct all
    # session came back rooted somewhere else, and the wrong value persisted
    # after the original cause was gone.
    from app.context import get_project_root_or_none
    cwd = get_project_root_or_none()
    if not cwd:
        raise HTTPException(
            status_code=400,
            detail=(
                "No project root for this request. Send X-Project-Root, or use "
                "/projects/startup (pure read) to discover the launch directory."
            ),
        )

    project = storage.get_by_path(cwd)
    if not project:
        # Auto-create project for current directory
        project = storage.create(ProjectCreate(path=cwd))
    else:
        # Update access time
        storage.touch(project.id)
    
    return project

@router.get("/last-accessed", response_model=Project)
def get_last_accessed_project():
    """Return the most recently accessed project across all projects.

    With no projects at all, one is created for the server's working
    directory, unless that directory is too broad to be a project.
    """
    storage = get_project_storage()
    projects = storage.list()
    if not projects:
        # No projects at all — fall back to creating one for cwd.  Not when
        # cwd is the home directory, a filesystem root or a parent of the
        # home directory: a terminal opens in the home directory, and a
        # project made here without being asked for would be rooted at all
        # of it.  The client is told there is nothing to open, and asks the
        # user (the first-run dialog) or creates a project by path.
        cwd = os.getcwd()
        from ..utils.project_root_advice import broad_root_kind
        if broad_root_kind(cwd):
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No projects exist, and {cwd} is too broad a directory "
                    "to create one in automatically. Create a project with "
                    "POST /api/v1/projects."
                ),
            )
        return storage.create(ProjectCreate(path=cwd))
    # list() is already sorted by lastAccessedAt descending.  Skip records
    # whose directory no longer exists: a stale ~/.ziya (e.g. a user
    # returning after a year) otherwise hands the client a project it can
    # do nothing with, and every X-Project-Root it then sends is rejected by
    # the middleware while the UI claims to be in that project.
    best = next((p for p in projects if os.path.isdir(p.path)), None)
    if best is None:
        raise HTTPException(
            status_code=404,
            detail="No known project has an existing directory",
        )
    storage.touch(best.id)
    return best


def _require_project_dir(project: Project) -> None:
    """Refuse to hand out a project whose working directory is gone."""
    if not os.path.isdir(project.path):
        raise HTTPException(
            status_code=404,
            detail=f"Project directory no longer exists: {project.path}",
        )

@router.get("/startup", response_model=StartupInfo)
def get_startup_info():
    """Return startup-directory context for new web sessions.

    Pure read: unlike /current and /last-accessed this never creates a
    project. The frontend uses ``explicit`` to decide whether the startup
    directory should win over a browser's remembered last project, and
    ``hasAnyProjects``/``rootProject`` to decide whether to show the
    first-run project picker.
    """
    storage = get_project_storage()
    # Read the startup root directly from the env (not get_project_root(),
    # which would honor an X-Project-Root header — absent at first boot).
    root = os.environ.get("ZIYA_USER_CODEBASE_DIR") or os.getcwd()
    root = os.path.abspath(os.path.expanduser(root))
    explicit = os.environ.get("ZIYA_EXPLICIT_ROOT") == "true"
    from ..utils.instance_id import get_instance_id
    from ..utils.project_root_advice import (
        broad_root_kind, enclosing_repository_root, suggested_project_dir,
    )
    root_kind = broad_root_kind(root)
    return StartupInfo(
        root=root,
        explicit=explicit,
        hasAnyProjects=len(storage.list_deduped()) > 0,
        rootProject=storage.get_by_path(root),
        instanceId=get_instance_id(),
        rootKind=root_kind,
        suggestedProjectDir=suggested_project_dir() if root_kind else None,
        repositoryRoot=enclosing_repository_root(root),
    )


class RootAdvice(BaseModel):
    """Whether a directory is too broad to be a good project root."""
    # The path as resolved by the server (``~`` expanded, made absolute).
    path: str
    # "home", "filesystem-root", "above-home", or None when it is fine.
    kind: Optional[str] = None
    exists: bool = False
    # Root of the repository the directory is a subdirectory of, when it is
    # one (see enclosing_repository_root); None otherwise.
    repositoryRoot: Optional[str] = None


@router.get("/root-advice", response_model=RootAdvice)
def get_root_advice(path: str):
    """Classify a directory the user is about to root a project at.

    Pure read.  The first-run dialog and the New Project form call this for
    a directory picked in a browser or typed by hand.  They warn before
    creating a project at the home directory, a filesystem root, or a
    parent of the home directory, and offer the repository root when the
    directory is a subdirectory of a repository.  Declared before the
    /{project_id} routes so it is not taken for a project id.
    """
    from ..utils.project_root_advice import (
        broad_root_kind, enclosing_repository_root,
    )
    resolved = os.path.abspath(os.path.expanduser(path))
    return RootAdvice(
        path=resolved,
        kind=broad_root_kind(resolved),
        exists=os.path.isdir(resolved),
        repositoryRoot=enclosing_repository_root(resolved),
    )


@router.post("", response_model=Project)
def create_project(data: ProjectCreate):
    """Create or get existing project for a path."""
    # If path is provided, resolve it to absolute
    if data.path:
        data.path = os.path.abspath(os.path.expanduser(data.path))
        if data.createDirectory:
            from ..utils.project_root_advice import ensure_project_dir
            try:
                ensure_project_dir(data.path)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
    else:
        # No directory given (the form marks it optional).  A project's path
        # is its working directory everywhere -- X-Project-Root, the file
        # tree, the write policy, _require_project_dir -- so a record with
        # an empty path can never be opened.  Give it its own directory.
        from ..utils.project_root_advice import (
            ensure_project_dir, scratch_project_dir,
        )
        data.name = data.name or "Unnamed Project"
        data.path = scratch_project_dir(data.name)
        try:
            ensure_project_dir(data.path)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    storage = get_project_storage()
    return storage.create(data)


def _repair_pathless(storage: ProjectStorage, project: Project) -> Project:
    """Give a project stored with an empty path (created before pathless
    creation got a directory) one now, so it can be opened."""
    if project.path:
        return project
    from ..utils.project_root_advice import ensure_project_dir, scratch_project_dir
    path = scratch_project_dir(project.name)
    try:
        ensure_project_dir(path)
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return storage.update(project.id, ProjectUpdate(path=path)) or project


@router.get("/{project_id}", response_model=Project)
def get_project(project_id: str):
    """Get a specific project."""
    storage = get_project_storage()
    project = storage.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    project = _repair_pathless(storage, project)
    _require_project_dir(project)
    storage.touch(project_id)
    return project

@router.put("/{project_id}", response_model=Project)
def update_project(project_id: str, data: ProjectUpdate):
    """Update project metadata."""
    storage = get_project_storage()
    project = storage.update(project_id, data)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project

@router.delete("/{project_id}")
def delete_project(project_id: str):
    """Delete a project and all its data."""
    storage = get_project_storage()
    if not storage.delete(project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return {"deleted": True, "id": project_id}


@router.post("/{project_id}/apply-template", response_model=Project)
def apply_template_to_project(project_id: str, data: ApplyTemplateRequest):
    """Apply a template to an existing project, on request.

    The same stamp project creation uses (project_templates.apply_template):
    the template's skill and context ids are added to the project's own,
    its other templatable settings replace the project's, and ``templateId``
    records which template was applied.  Nothing applies a template to an
    existing project unasked; a project created before templates keeps its
    settings until this is called.
    """
    storage = get_project_storage()
    project = storage.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    from ..models.project import ProjectSettings
    from ..utils.project_templates import apply_template
    from ..utils.template_store import get_template

    template = get_template(data.templateId)
    if template is None:
        raise HTTPException(status_code=404, detail="Template not found")
    stamped = apply_template(project.settings.model_dump(), template)
    updated = storage.update(
        project_id, ProjectUpdate(settings=ProjectSettings(**stamped)))
    if not updated:
        raise HTTPException(status_code=404, detail="Project not found")
    return updated


@router.post("/{project_id}/save-as-template")
def save_project_as_template(project_id: str, data: SnapshotTemplateRequest):
    """Snapshot this project's settings as a reusable template.

    Only the templatable subset is captured (see
    project_templates.TEMPLATABLE_SETTINGS_KEYS) — a template must not
    carry a project's identity or its context-id references, which mean
    nothing in a different project.

    Unlike the built-in Software Development preset, a snapshot DOES carry
    writePolicy if the source project had one: the user explicitly chose to
    save these settings, so there is no silent widening of permission.
    """
    storage = get_project_storage()
    project = storage.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    from ..utils.project_templates import (
        TEMPLATABLE_SETTINGS_KEYS, ProjectTemplate,
    )
    from ..utils.template_store import save_user_template

    raw = project.settings.model_dump()
    captured = {
        k: v for k, v in raw.items()
        if k in TEMPLATABLE_SETTINGS_KEYS and v not in (None, [], {})
        # Context ids are per-project record ids; carrying them into a
        # template would seed dangling references in every project it is
        # later applied to.
        and k != "defaultContextIds"
    }
    try:
        tpl = save_user_template(ProjectTemplate(
            id=data.id, name=data.name, description=data.description,
            detectMarkers=data.detectMarkers, settings=captured,
        ))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return tpl.model_dump()
