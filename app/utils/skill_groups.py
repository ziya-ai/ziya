"""
Default "by package" grouping for skills, read from what is already on disk.

The Bench files a card under ``groups`` (a path, outermost first).  Plugins
supply that through ``register_capability_metadata_provider``; with none
registered nothing did, so a public build was always flat.  This module is
the open-core answer for a skill no plugin placed.  It tries, in order, and
stops at the first that answers:

  1. ``.provenance.json`` beside SKILL.md (Ziya's own Find > Install):
     the source's display name, then the group saved at install time;
  2. the ``npx skills`` global lock (``~/.agents/.skill-lock.json`` or
     ``$XDG_STATE_HOME/skills/.skill-lock.json``): ``source``, ``pluginName``;
  3. the project lock ``<project>/skills-lock.json``: ``source``;
  4. a link into a git checkout: the checkout's remote (``owner/repo``) or
     its folder name, then the group the checkout declares for the skill;
  5. grouping folders between the skills root and the skill.

A lock file is matched by where the skill sits, never by name alone: a
skill in a ``.ziya`` root is the user's own and is not filed under a repo
that happens to ship the same name.

Everything read here is remembered while the file is unchanged, because
the Bench assembles its items on every turn start.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROVENANCE_FILE = ".provenance.json"
GLOBAL_LOCK_FILE = ".skill-lock.json"
PROJECT_LOCK_FILE = "skills-lock.json"
MARKETPLACE_FILE = ".claude-plugin/marketplace.json"

# Folders that hold skills without saying anything about them.
_CONTAINERS = {"skills", "SKILLS", ".skills", ".agents", ".claude", ".kiro", ".ziya"}
# How far above a linked skill a checkout's .git is looked for.
_MAX_CHECKOUT_DEPTH = 8

# path -> ((mtime_ns, size), parsed); a missing or unparseable file is not kept.
_json_cache: Dict[str, Tuple[Tuple[int, int], Any]] = {}
_text_cache: Dict[str, Tuple[Tuple[int, int], str]] = {}
_CACHE_MAX = 4096


def _read_text(path: Path) -> Optional[str]:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        _text_cache.pop(key, None)
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _text_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if len(_text_cache) >= _CACHE_MAX:
        _text_cache.clear()
    _text_cache[key] = (stamp, text)
    return text


def _read_json(path: Path) -> Any:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        _json_cache.pop(key, None)
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _json_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if len(_json_cache) >= _CACHE_MAX:
        _json_cache.clear()
    _json_cache[key] = (stamp, data)
    return data


def _segments(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(s).strip() for s in value if isinstance(s, (str, int)) and str(s).strip()]


def _sanitize(name: str) -> str:
    """The folder name ``npx skills`` gives a skill."""
    return re.sub(r"[^a-z0-9._]+", "-", name.lower()).strip("-.")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# -- declared groups in a checkout or source --------------------------------

def declared_group(base: Path, skill_dir: Path) -> List[str]:
    """The group ``base`` (a checkout or a skill source) gives ``skill_dir``.

    The plugin that lists the skill in ``.claude-plugin/marketplace.json``
    (``plugins[].skills``), or else the folders between ``base`` and the
    skill, leaving out the ones that only hold skills (``skills``, ``.claude``).
    """
    try:
        real_base, real_skill = base.resolve(), skill_dir.resolve()
    except OSError:
        return []
    market = _read_json(real_base / MARKETPLACE_FILE)
    if isinstance(market, dict):
        meta = market.get("metadata")
        plugin_root = meta.get("pluginRoot") if isinstance(meta, dict) else None
        if plugin_root is None or (isinstance(plugin_root, str) and plugin_root.startswith("./")):
            for plugin in market.get("plugins") or []:
                if not isinstance(plugin, dict) or not isinstance(plugin.get("name"), str):
                    continue
                source = plugin.get("source")
                if source is not None and not (isinstance(source, str) and source.startswith("./")):
                    continue  # a remote plugin: its skills are not in this tree
                plugin_base = real_base / (plugin_root or "") / (source or "")
                for rel in plugin.get("skills") or []:
                    if not isinstance(rel, str) or not rel.startswith("./"):
                        continue
                    try:
                        listed = (plugin_base / rel).resolve()
                    except OSError:
                        continue
                    if _inside(listed, real_base) and (real_skill == listed or _inside(real_skill, listed)):
                        name = plugin["name"].strip()
                        if name:
                            return [name]
    try:
        between = real_skill.relative_to(real_base).parts[:-1]
    except ValueError:
        return []
    return [p for p in between if p not in _CONTAINERS and not p.startswith(".")]


# -- git checkouts -----------------------------------------------------------

_REMOTE_RE = re.compile(r'^\[remote\s+"([^"]+)"\]\s*$')
_URL_RE = re.compile(r"^\s*url\s*=\s*(\S+)\s*$")


def _remote_name(checkout: Path) -> Optional[str]:
    """``owner/repo`` from the checkout's origin (or first) remote; None when
    it has none.  Read from ``.git/config``: no subprocess on this path."""
    text = _read_text(checkout / ".git" / "config")
    if not text:
        return None
    urls: Dict[str, str] = {}
    section: Optional[str] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            m = _REMOTE_RE.match(stripped)
            section = m.group(1) if m else None
            continue
        if section:
            m = _URL_RE.match(line)
            if m and section not in urls:
                urls[section] = m.group(1)
    url = urls.get("origin") or next(iter(urls.values()), None)
    if not url:
        return None
    local = url.startswith(("/", ".", "~", "file:"))
    tail = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", url).rstrip("/")
    if tail.endswith(".git"):
        tail = tail[:-4]
    parts = [p for p in re.split(r"[/:]", tail) if p]
    if not parts:
        return None
    # host/owner/repo -> owner/repo; a local path has no owner worth showing.
    if local or len(parts) < 3:
        return parts[-1]
    return "/".join(parts[-2:])


def _checkout_of(path: Path) -> Optional[Path]:
    d = path
    for _ in range(_MAX_CHECKOUT_DEPTH):
        if (d / ".git").exists():
            return d
        if d.parent == d:
            return None
        d = d.parent
    return None


def _linked_checkout(skill_dir: Path, root: Path) -> List[str]:
    """Rule 4: the skill, or a grouping folder above it, is a link that leaves
    the skills root and lands in a git checkout."""
    d, linked = skill_dir, False
    while True:
        if os.path.islink(d):
            linked = True
            break
        if d == root or d.parent == d:
            break
        d = d.parent
    if not linked:
        return []
    try:
        real = skill_dir.resolve()
        if _inside(real, root.resolve()):
            return []
    except OSError:
        return []
    checkout = _checkout_of(real)
    if checkout is None:
        return []
    return [_remote_name(checkout) or checkout.name] + declared_group(checkout, real)


# -- lock files ---------------------------------------------------------------

def _global_lock_path() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "skills" / GLOBAL_LOCK_FILE
    return Path.home() / ".agents" / GLOBAL_LOCK_FILE


def _lock_entry(lock: Any, skill_dir: Path, name: str) -> Optional[Dict[str, Any]]:
    skills = lock.get("skills") if isinstance(lock, dict) else None
    if not isinstance(skills, dict):
        return None
    entry = skills.get(name) or skills.get(skill_dir.name)
    if entry is None:
        entry = next((v for k, v in skills.items() if _sanitize(str(k)) == skill_dir.name), None)
    return entry if isinstance(entry, dict) and isinstance(entry.get("source"), str) and entry["source"].strip() else None


def _from_lock(lock_path: Path, skill_dir: Path, name: str) -> List[str]:
    entry = _lock_entry(_read_json(lock_path), skill_dir, name)
    if entry is None:
        return []
    return [entry["source"].strip()] + _segments(entry.get("pluginName"))


# -- roots --------------------------------------------------------------------

def _roots(project_root: Optional[str]) -> List[Tuple[Path, str]]:
    """Open-core skill roots as ``(path, kind)``; kind is ``ziya`` (the user's
    own), ``user`` (a harness root under $HOME) or ``project``."""
    from app.services.skill_discovery import DISCOVERY_PATHS, USER_HARNESS_PATHS
    out: List[Tuple[Path, str]] = []
    if project_root:
        for rel in DISCOVERY_PATHS:
            out.append((Path(project_root) / rel, "ziya" if rel.startswith(".ziya") else "project"))
    try:
        from app.utils.paths import get_ziya_home
        out.append((get_ziya_home() / "skills", "ziya"))
    except Exception as e:  # noqa: BLE001
        logger.debug("skill groups: no Ziya home: %s", e)
    try:
        home = Path.home()
        out.extend((home / rel, "user") for rel in USER_HARNESS_PATHS)
    except Exception as e:  # noqa: BLE001
        logger.debug("skill groups: no $HOME: %s", e)
    return out


def skill_group(name: str, path: Optional[str], project_root: Optional[str] = None,
                roots: Optional[List[Tuple[Path, str]]] = None) -> List[str]:
    """The group path for one skill directory, before pruning; ``[]`` when
    nothing on disk says where it came from."""
    if not path:
        return []
    skill_dir = Path(path)
    if skill_dir.name == "SKILL.md":
        skill_dir = skill_dir.parent
    # 1. Ziya's own install record.
    prov = _read_json(skill_dir / PROVENANCE_FILE)
    if isinstance(prov, dict):
        top = prov.get("source_name") or prov.get("source")
        if isinstance(top, str) and top.strip():
            return [top.strip()] + _segments(prov.get("group"))
    root, kind = next(((r, k) for r, k in (roots if roots is not None else _roots(project_root))
                       if skill_dir != r and _inside(skill_dir, r)), (None, ""))
    if root is None:
        return []
    # 2, 3. npx skills lock files, for the roots that tool writes.
    if kind == "user":
        found = _from_lock(_global_lock_path(), skill_dir, name)
        if found:
            return found
    elif kind == "project" and project_root:
        found = _from_lock(Path(project_root) / PROJECT_LOCK_FILE, skill_dir, name)
        if found:
            return found
    # 4. A link into a checkout.
    found = _linked_checkout(skill_dir, root)
    if found:
        return found
    # 5. Grouping folders the user made.
    return [p for p in skill_dir.relative_to(root).parts[:-1]]


def prune(paths: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Drop the levels below the package that say nothing: one holding a
    single skill, or one holding everything its parent holds."""
    counts: Dict[Tuple[str, ...], int] = {}
    for segs in paths.values():
        for i in range(1, len(segs) + 1):
            counts[tuple(segs[:i])] = counts.get(tuple(segs[:i]), 0) + 1
    out: Dict[str, List[str]] = {}
    for name, segs in paths.items():
        kept = list(segs[:1])
        for i in range(1, len(segs)):
            here, parent = counts[tuple(segs[:i + 1])], counts[tuple(segs[:i])]
            if here > 1 and here < parent:
                kept.append(segs[i])
        out[name] = kept
    return out


def default_skill_groups(skills: Iterable[Tuple[str, Optional[str]]],
                         project_root: Optional[str] = None) -> Dict[str, List[str]]:
    """``{skill name: group path}`` for the ``(name, path)`` pairs that have
    one.  Never raises: grouping is display metadata."""
    found: Dict[str, List[str]] = {}
    try:
        roots = _roots(project_root)
    except Exception as e:  # noqa: BLE001
        logger.debug("skill groups: roots unavailable: %s", e)
        return found
    for name, path in skills:
        try:
            segs = skill_group(name, path, project_root, roots)
        except Exception as e:  # noqa: BLE001
            logger.debug("skill groups: %s not grouped: %s", name, e)
            continue
        if segs:
            found[name] = segs
    return prune(found)
