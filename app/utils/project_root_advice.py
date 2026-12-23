"""Advice about a directory proposed as a project root.

A terminal opens in the user's home directory, so a first ``ziya`` with no
``--root`` starts there.  A project rooted at the home directory, at the
top of a drive or filesystem, or at a directory that contains the home
directory takes in far more than one project: the file tree scan walks
everything under it, and AST indexing declines such a root altogether
(``ZiyaASTEnhancer.process_codebase``).

The opposite miss is starting too deep: in a subdirectory of a repository,
where a project would see only part of the code.  ``enclosing_repository_root``
finds the repository root so the dialog can offer it.

Nothing here refuses a root.  These functions only say that a directory is
too broad to be a good project and offer a new directory to use instead,
or name a better root; the first-run dialog shows the advice and lets the
user choose.
"""
import os
import re
from typing import Optional

HOME = "home"
FILESYSTEM_ROOT = "filesystem-root"
ABOVE_HOME = "above-home"

# Where the first-run dialog offers to create a project when the startup
# directory is too broad: ~/ziya-projects/my-project.
SUGGESTED_PARENT = "ziya-projects"
SUGGESTED_NAME = "my-project"

# A directory holding one of these is the root of a repository.  ``.git`` is
# a file, not a directory, in a worktree or submodule.
VCS_MARKERS = (".git", ".hg", ".svn")

# Build files found in every subdirectory of a Make or CMake tree.  Unlike a
# package manifest, one of these does not make a directory a project of its
# own.
_PER_DIRECTORY_BUILD_FILES = frozenset({"Makefile", "CMakeLists.txt"})


def _canonical(path: str) -> str:
    """One comparable form of ``path``: symlinks resolved and, on Windows,
    case and separators folded (``normcase`` is the identity on POSIX)."""
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


def home_dir() -> str:
    """The user's home directory as an absolute path."""
    return os.path.abspath(os.path.expanduser("~"))


def broad_root_kind(path: str) -> Optional[str]:
    """Why ``path`` is too broad to be a good project root, or None.

    ``"home"``: the user's home directory.
    ``"filesystem-root"``: the top of a filesystem or of a Windows drive.
    ``"above-home"``: a directory that contains the home directory, such as
    ``/Users`` or ``C:\\Users``.
    """
    if not path:
        return None
    candidate = _canonical(path)
    home = _canonical("~")
    if candidate == home:
        return HOME
    if os.path.dirname(candidate) == candidate:
        return FILESYSTEM_ROOT
    if home.startswith(candidate.rstrip(os.sep) + os.sep):
        return ABOVE_HOME
    return None


def _is_own_project(path: str) -> bool:
    """True when ``path`` is itself a repository root or holds a package
    manifest (``pyproject.toml``, ``package.json``, ...), the same markers
    the Software Development template detects, less the per-directory
    build files."""
    try:
        names = set(os.listdir(path))
    except OSError:
        return False
    if names.intersection(VCS_MARKERS):
        return True
    from .project_templates import BUILT_IN_TEMPLATES
    manifests = {
        marker
        for template in BUILT_IN_TEMPLATES
        for marker in (template.detectMarkers or [])
    } - _PER_DIRECTORY_BUILD_FILES
    return bool(names & manifests)


def enclosing_repository_root(path: str) -> Optional[str]:
    """The root of the repository that ``path`` is a subdirectory of, or None.

    None when ``path`` is itself a repository root or a package with its own
    manifest (a deliberate place to start, such as one package of a
    monorepo), when it is too broad to be a project, or when no directory
    above it is a repository.  The search stops below the home directory
    and below a filesystem root: a dotfiles repository makes the home
    directory a repository root, and offering that would lead straight back
    to a too-broad project.
    """
    if not path:
        return None
    start = os.path.abspath(os.path.expanduser(path))
    if broad_root_kind(start) or _is_own_project(start):
        return None
    current = os.path.dirname(start)
    for _ in range(64):
        if broad_root_kind(current):
            return None
        if any(os.path.lexists(os.path.join(current, m)) for m in VCS_MARKERS):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return None


def _occupied(path: str) -> bool:
    """True when ``path`` is something other than a missing or empty directory."""
    if not os.path.lexists(path):
        return False
    if not os.path.isdir(path):
        return True
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is not None
    except OSError:
        return True


def _free_dir(parent: str, base: str) -> str:
    """``parent/base``, or ``base-2`` and so on when that name already holds
    something (an empty directory counts as free)."""
    candidate = os.path.join(parent, base)
    suffix = 2
    while _occupied(candidate) and suffix <= 100:
        candidate = os.path.join(parent, f"{base}-{suffix}")
        suffix += 1
    return candidate


def suggested_project_dir() -> str:
    """A directory under the home directory to offer for a first project.

    ``~/ziya-projects/my-project``, or ``my-project-2`` and so on when that
    name already holds something.  Nothing is created.
    """
    return _free_dir(os.path.join(home_dir(), SUGGESTED_PARENT), SUGGESTED_NAME)


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:60].rstrip("-") or SUGGESTED_NAME


def scratch_project_dir(name: Optional[str]) -> str:
    """The directory for a project created with no directory path:
    ``~/ziya-projects/<slug of name>`` (``-2`` and so on when taken).

    A project's path is its working directory everywhere (the
    X-Project-Root header, the file tree, the write policy), so a project
    with an empty path cannot be opened.  Nothing is created here; call
    ``ensure_project_dir`` on the result.
    """
    return _free_dir(os.path.join(home_dir(), SUGGESTED_PARENT), _slug(name or ""))


def ensure_project_dir(path: str) -> None:
    """Create ``path`` and any missing parents; leave an existing directory
    untouched.  Raises ValueError with a message for the user when the path
    is not a directory or cannot be created."""
    if os.path.lexists(path) and not os.path.isdir(path):
        raise ValueError(f"{path} exists and is not a directory")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        raise ValueError(
            f"Could not create {path}: {e.strerror or e}"
        ) from e
