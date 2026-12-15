"""Declared coverage of a dataset (design/dataset-reuse.md, "Covers").

A *cover* is a writer's statement that it asked its source for everything in
a time window, for a set of entities::

    {"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2"], "provisional": false}

*Coverage* is what a dataset's covers add up to.  It is declared, never
inferred from rows: "no rows for e9 in this hour" is a result, and must not
be fetched again; a file's first and last timestamp say nothing about a gap
between them.

Rules, all pinned by tests/test_dataset_covers.py:

* A window is half-open, ``[t0, t1)``, in UTC.  Adjacent windows merge.
* ``entities`` is a list of string ids, or ``"all"``: the writer applied no
  entity filter, so the cover holds for every entity, including ones that
  have no rows.
* A cover's shape follows the dataset's columns.  A dataset with no time
  column takes covers with no window (they hold for all time); one with no
  entity column takes covers with no ``entities`` (they hold for all).
* The latest write over a region decides its state.  A final cover makes
  the region final.  A provisional cover makes it provisional, also where
  it was final before: the store holds whatever the latest write brought,
  so the region is reported missing and gets fetched again.  No clock and
  no knowledge of the source is involved.
* ``provisional`` left out means final, except for a window that ends after
  the server's clock: that one is recorded provisional, because a window
  that has not ended cannot be complete.  ``provisional: false`` said
  outright is honoured there too (a forecast, a schedule).

This module is pure (no I/O).  Times are integers, microseconds since the
epoch, so equal instants compare equal.  Its own ISO 8601 parser and
formatter keep it independent of the interpreter's (Python 3.10's
``fromisoformat`` refuses ``.5Z``).
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Interval = Tuple[int, int]
Intervals = Tuple[Interval, ...]      # sorted, disjoint, not touching, half-open

ALL = "all"
MAX_ENTITIES_PER_COVER = 10_000
MAX_COVERS_PER_WRITE = 100
MAX_TRACKED_ENTITIES = 200_000
MAX_STORED_WINDOWS = 500_000
MAX_ENTITY_CHARS = 512
MAX_REPLY_GROUPS = 200
MAX_REPLY_IDS = 20_000
MAX_REPLY_WINDOWS = 2_000

# The whole time axis: the window of a cover on a dataset with no time column.
T_MIN = -(1 << 62)
T_MAX = 1 << 62
EVER: Interval = (T_MIN, T_MAX)

_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
_EPOCH_ORDINAL = _dt.date(1970, 1, 1).toordinal()
_FORCED_REASON = "the window ends after the server's clock"


class CoverError(ValueError):
    """A cover or a request that cannot be used.  ``code`` is machine-readable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# Time
# --------------------------------------------------------------------------- #

_TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    r"(?:[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?"
    r"\s*([Zz]|[+-]\d{2}(?::?\d{2})?)?$")


def _bad_time(field_name: str, value: Any, why: str = "") -> CoverError:
    return CoverError(
        "bad_time", f"{field_name} {value!r} is not an ISO 8601 time"
        + (f" ({why})" if why else "") + "; use 2026-01-01 or 2026-01-01T00:00:00Z.")


def parse_time(value: Any, field_name: str = "time") -> int:
    """Microseconds since the epoch for an ISO 8601 instant.

    Accepted: a date (``2026-01-01``, midnight UTC), or a date and time with
    ``Z`` or a numeric offset.  A date and time with no zone is refused: read
    as UTC it would silently shift a local time by the host's offset.
    """
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            raise CoverError(
                "time_needs_zone", f"{field_name} {value!r} has no time zone. Give it one (UTC).")
        delta = value - _EPOCH
        return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    if isinstance(value, _dt.date):
        return (value.toordinal() - _EPOCH_ORDINAL) * 86_400_000_000
    if not isinstance(value, str) or not value.strip():
        raise CoverError(
            "bad_time", f"{field_name} must be an ISO 8601 string (2026-01-01 or "
            f"2026-01-01T00:00:00Z), not {type(value).__name__}.")
    m = _TIME_RE.match(value.strip())
    if m is None:
        raise _bad_time(field_name, value)
    y, mo, d, hh, mi, ss, frac, zone = m.groups()
    try:
        day = _dt.date(int(y), int(mo), int(d))
    except ValueError:
        raise _bad_time(field_name, value, "no such date") from None
    if hh is not None and zone is None:
        # Wording tested on three models (design/dataset-reuse.md §11): the
        # earlier "Add Z (UTC) or an offset" sent a small model to append Z
        # to a local time, which shifts it by the host's offset.
        raise CoverError(
            "time_needs_zone", f"{field_name} {value!r} has no time zone. If it is a local "
            "time, add its offset (2026-12-11T09:00:00+01:00) or convert it to UTC. Add Z only "
            "if the time already is UTC. A date alone (2026-01-01) means 00:00 UTC.")
    h, minute, sec = int(hh or 0), int(mi or 0), int(ss or 0)
    if h > 23 or minute > 59 or sec > 59:
        raise _bad_time(field_name, value, "hour, minute or second out of range")
    micro = 0
    if frac:
        digits = frac.ljust(9, "0")
        if digits[6:] != "000":
            raise _bad_time(field_name, value, "finer than a microsecond")
        micro = int(digits[:6])
    offset = 0
    if zone and zone not in "Zz":
        z = zone[1:].replace(":", "")
        zh, zm = int(z[:2]), int(z[2:] or 0)
        if zh > 23 or zm > 59:
            raise _bad_time(field_name, value, "offset out of range")
        offset = (zh * 3600 + zm * 60) * (-1 if zone[0] == "-" else 1)
    secs = (day.toordinal() - _EPOCH_ORDINAL) * 86_400 + h * 3600 + minute * 60 + sec - offset
    return secs * 1_000_000 + micro


def format_time(us: int) -> str:
    """``2026-01-01T00:00:00Z``, with 3 or 6 fraction digits only when needed.

    Zero, three or six digits is what every ISO 8601 reader accepts,
    Python 3.10's included.
    """
    try:
        d = _EPOCH + _dt.timedelta(microseconds=int(us))
    except (OverflowError, ValueError):
        raise CoverError("bad_time", "A time outside the years 0001 to 9999 cannot be written.") from None
    text = f"{d.year:04d}-{d.month:02d}-{d.day:02d}T{d.hour:02d}:{d.minute:02d}:{d.second:02d}"
    if d.microsecond:
        text += (f".{d.microsecond // 1000:03d}" if d.microsecond % 1000 == 0
                 else f".{d.microsecond:06d}")
    return text + "Z"


# --------------------------------------------------------------------------- #
# Interval sets
# --------------------------------------------------------------------------- #

def union(a: Intervals, b: Intervals) -> Intervals:
    if not b:
        return a
    if not a:
        return b
    out: List[Interval] = []
    for s, e in sorted(a + b):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return tuple(out)


def subtract(a: Intervals, b: Intervals) -> Intervals:
    if not a or not b:
        return a
    out: List[Interval] = []
    j = 0
    for s, e in a:
        while j < len(b) and b[j][1] <= s:
            j += 1
        cur, k = s, j
        while k < len(b) and b[k][0] < e:
            if b[k][0] > cur:
                out.append((cur, b[k][0]))
            cur = max(cur, b[k][1])
            if cur >= e:
                break
            k += 1
        if cur < e:
            out.append((cur, e))
    return tuple(out)


def intersect(a: Intervals, b: Intervals) -> Intervals:
    return subtract(a, subtract(a, b))


def clip(a: Intervals, t0: int, t1: int) -> Intervals:
    return tuple((max(s, t0), min(e, t1)) for s, e in a if s < t1 and e > t0)


def duration(a: Intervals) -> int:
    return sum(e - s for s, e in a)


# --------------------------------------------------------------------------- #
# Covers
# --------------------------------------------------------------------------- #

def normalize_entities(value: Any, field_name: str = "entities", *,
                       resolve_set: Optional[Callable[[str], Sequence[Any]]] = None,
                       ) -> Optional[Tuple[str, ...]]:
    """``None`` for ``"all"``, else the ids as strings, in order, once each.

    ``"@name"`` as the whole value is a saved entity set, resolved by
    ``resolve_set``.  Inside a list a string is always an id.
    """
    if isinstance(value, str):
        if value == ALL:
            return None
        if value.startswith("@") and resolve_set is not None:
            value = list(resolve_set(value))
        elif value.startswith("@"):
            raise CoverError("bad_entities", f"{field_name}: entity set {value!r} cannot be "
                                             "resolved here; pass the ids.")
        else:
            raise CoverError(
                "bad_entities", f"{field_name} must be a list of ids, \"all\" or \"@name\" (a saved "
                f"entity set). To name one entity pass [\"{value}\"].")
    if not isinstance(value, (list, tuple)) or not value:
        raise CoverError(
            "bad_entities", f"{field_name} must be a non-empty list of ids, or \"all\" only if "
            "the fetch had no entity filter.")
    seen: Dict[str, None] = {}
    for v in value:
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            raise CoverError("bad_entities", f"{field_name}: an id must be a string or an "
                                             f"integer, not {type(v).__name__}.")
        s = str(v)
        if not s or len(s) > MAX_ENTITY_CHARS:
            raise CoverError("bad_entities", f"{field_name}: an id must be 1 to "
                                             f"{MAX_ENTITY_CHARS} characters.")
        try:
            s.encode("utf-8")
        except UnicodeEncodeError:
            raise CoverError("bad_entities", f"{field_name}: an id is not valid Unicode text.") from None
        seen.setdefault(s)
    if len(seen) == 1 and next(iter(seen)) in (ALL, "*"):
        raise CoverError(
            "bad_entities", f"{field_name}: to cover every entity pass the string \"all\", not a "
            "list holding it (and only if the fetch had no entity filter).")
    if len(seen) > MAX_ENTITIES_PER_COVER:
        # "Split the call" sent models to split the batch too, landing it
        # twice; this wording was followed in 6 of 6 answers.
        raise CoverError(
            "too_many_entities", f"{field_name} names {len(seen):,} ids; the limit is "
            f"{MAX_ENTITIES_PER_COVER:,} in one cover. Send the batch once, with cover as a list "
            f"of covers of at most {MAX_ENTITIES_PER_COVER:,} ids each. Pass \"all\" only if the "
            "source was asked with no entity filter.")
    return tuple(seen)


def parse_window(t0: Any, t1: Any) -> Interval:
    a, b = parse_time(t0, "t0"), parse_time(t1, "t1")
    if b <= a:
        raise CoverError("bad_window", "t1 must be later than t0; the window is [t0, t1).")
    return a, b


@dataclass(frozen=True)
class Cover:
    t0: int
    t1: int
    entities: Optional[Tuple[str, ...]]        # None = all
    provisional: bool = False
    forced_provisional: bool = False           # not said, and t1 was after the server's clock
    timeless: bool = False                     # the dataset has no time column
    entityless: bool = False                   # the dataset has no entity column

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if not self.timeless:
            out.update(t0=format_time(self.t0), t1=format_time(self.t1))
        if not self.entityless:
            out["entities"] = ALL if self.entities is None else list(self.entities)
        out["provisional"] = self.provisional
        if self.forced_provisional:
            out["provisional_reason"] = _FORCED_REASON
        return out


_COVER_FIELDS = {"t0", "t1", "entities", "provisional"}


def normalize_cover(raw: Any, *, now_us: Optional[int], has_time: bool = True,
                    has_entities: bool = True,
                    resolve_set: Optional[Callable[[str], Sequence[Any]]] = None) -> Cover:
    """Validate one cover as a writer sent it.  Raises ``CoverError``.

    ``now_us`` is the server's clock (``None`` only where no clock applies,
    as in a replay); it has no default so that no caller forgets it.
    ``has_time`` / ``has_entities`` say which columns the dataset declares.
    """
    if not isinstance(raw, dict):
        raise CoverError("bad_cover", "cover must be an object {t0, t1, entities, provisional}.")
    unknown = sorted(set(raw) - _COVER_FIELDS)
    if unknown == ["windows"] and isinstance(raw.get("windows"), list):
        # A missing/covered item of a search reply sent back as a cover: the
        # small tier did this in 3 of 3 round-3 answers (.ziya/data-reuse/round3).
        ws = [w for w in raw["windows"] if isinstance(w, (list, tuple)) and len(w) == 2]
        example = [{"t0": w[0], "t1": w[1], "entities": raw.get("entities")} for w in ws[:3]]
        raise CoverError("bad_cover", "cover has windows: that is the shape of a missing or covered "
                                      "item in a reply, not of a cover. Send one cover per window, as a "
                                      f"list: {json.dumps(example)}. Nothing was stored.")
    if unknown:
        raise CoverError("bad_cover", f"cover has unknown field(s) {unknown}; the fields are "
                                      "t0, t1, entities, provisional.")
    if has_time:
        if "t0" not in raw or "t1" not in raw:
            raise CoverError(
                "bad_cover", "cover needs t0 and t1: the window you asked the source for, "
                "half-open [t0, t1).")
        t0, t1 = parse_window(raw["t0"], raw["t1"])
    else:
        if "t0" in raw or "t1" in raw:
            raise CoverError(
                "bad_cover", "This dataset has no time column, so a cover has no t0 or t1: "
                "send {\"entities\": [...]} (or \"all\" for a full snapshot).")
        t0, t1 = EVER
    if has_entities:
        if "entities" not in raw:
            raise CoverError(
                "bad_entities", "cover needs entities: the ids you asked the source for (also "
                "the ones that returned nothing), or \"all\" only if the fetch had no entity filter.")
        entities = normalize_entities(raw["entities"], "cover.entities", resolve_set=resolve_set)
    else:
        if raw.get("entities", ALL) != ALL:
            raise CoverError(
                "bad_cover", "This dataset has no entity column, so a cover names no entities: "
                "leave entities out.")
        entities = None
    prov = raw.get("provisional")
    if prov is not None and not isinstance(prov, bool):
        raise CoverError("bad_cover", "cover.provisional must be true or false.")
    forced = False
    if prov is None:
        prov = forced = bool(has_time and now_us is not None and t1 > now_us)
    return Cover(t0, t1, entities, prov, forced, timeless=not has_time, entityless=not has_entities)


def normalize_covers(raw: Any, **kwargs: Any) -> List[Cover]:
    """One cover or a list of them (one per request sent to the source)."""
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [normalize_cover(raw, **kwargs)]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise CoverError("bad_cover", "cover must be an object, or a non-empty list of them.")
    if len(raw) > MAX_COVERS_PER_WRITE:
        raise CoverError("bad_cover", f"{len(raw)} covers in one write; the limit is "
                                      f"{MAX_COVERS_PER_WRITE}. Send several writes.")
    return [normalize_cover(c, **kwargs) for c in raw]


# --------------------------------------------------------------------------- #
# Coverage state
# --------------------------------------------------------------------------- #

def _update(table: Dict[str, Intervals], keys: Iterable[str],
            fn: Callable[[Intervals], Intervals]) -> None:
    """``table[k] = fn(table[k])`` for each key, computing ``fn`` once per
    distinct interval set (entities of one cover usually share theirs)."""
    memo: Dict[Intervals, Intervals] = {}
    for k in keys:
        old = table.get(k, ())
        new = memo.get(old)
        if new is None:
            new = memo[old] = fn(old)
        if new:
            table[k] = new
        elif k in table:
            del table[k]


@dataclass
class Coverage:
    """What a dataset's covers add up to.

    ``star``       latest write was final, every entity
    ``prov_star``  latest write was provisional, every entity
    ``final``      latest write was final, one entity (beside ``star``)
    ``prov``       latest write was provisional, one entity; inside ``star``
                   it is the part of ``star`` that does not hold for it
    """
    star: Intervals = ()
    final: Dict[str, Intervals] = field(default_factory=dict)
    prov_star: Intervals = ()
    prov: Dict[str, Intervals] = field(default_factory=dict)

    # -- write ------------------------------------------------------------

    def apply(self, cover: Cover) -> None:
        """Apply one cover.  A refused cover leaves the state unchanged."""
        if cover.t1 <= cover.t0:
            raise CoverError("bad_window", "t1 must be later than t0; the window is [t0, t1).")
        r: Intervals = ((cover.t0, cover.t1),)
        star, prov_star = self.star, self.prov_star
        final, prov = dict(self.final), dict(self.prov)
        if cover.entities is None:
            if cover.provisional:
                star, prov_star = subtract(star, r), union(prov_star, r)
            else:
                star, prov_star = union(star, r), subtract(prov_star, r)
            # A write for every entity replaces what was said per entity there.
            for table in (final, prov):
                _update(table, list(table), lambda iv: subtract(iv, r))
        else:
            if cover.provisional:
                _update(final, cover.entities, lambda iv: subtract(iv, r))
                _update(prov, cover.entities, lambda iv: union(iv, r))
            else:
                _update(final, cover.entities, lambda iv: union(iv, r))
                _update(prov, cover.entities, lambda iv: subtract(iv, r))
            named = len(set(final) | set(prov))
            if named > MAX_TRACKED_ENTITIES and named > self.entity_count():
                raise CoverError(
                    "too_many_entities", f"This dataset's covers would name {named:,} entities; "
                    f"the limit is {MAX_TRACKED_ENTITIES:,}. Split the dataset. Cover \"all\" only "
                    "if the fetch had no entity filter.")
        nxt = Coverage(star, final, prov_star, prov)
        windows = nxt.stored_windows()
        if windows > MAX_STORED_WINDOWS and windows > self.stored_windows():
            raise CoverError(
                "coverage_too_fragmented", f"This dataset's coverage would hold {windows:,} "
                f"separate windows; the limit is {MAX_STORED_WINDOWS:,}. Fetch in fewer, larger "
                "windows, or the same windows for every entity.")
        self.star, self.final, self.prov_star, self.prov = star, final, prov_star, prov

    # -- read -------------------------------------------------------------

    def entity_count(self) -> int:
        return len(set(self.final) | set(self.prov))

    def stored_windows(self) -> int:
        """Windows the stored form holds: entities that share a set share it."""
        return (len(self.star) + len(self.prov_star)
                + sum(len(iv) for iv in set(self.final.values()))
                + sum(len(iv) for iv in set(self.prov.values())))

    def final_for(self, entity: Optional[str]) -> Intervals:
        """Where the latest write was final.  ``None`` asks about every
        entity: only an all-entity cover can answer that."""
        if entity is None:
            return self.star
        return union(self.final.get(entity, ()), subtract(self.star, self.prov.get(entity, ())))

    def provisional_for(self, entity: Optional[str]) -> Intervals:
        if entity is None:
            return self.prov_star
        return subtract(union(self.prov.get(entity, ()), self.prov_star), self.final_for(entity))

    def is_empty(self) -> bool:
        return not (self.star or self.final or self.prov_star or self.prov)

    # -- persistence ------------------------------------------------------

    def to_json(self) -> Dict[str, Any]:
        """Canonical: entities that share an interval set are one group,
        ids sorted, groups sorted by their first id."""
        def groups(table: Dict[str, Intervals]) -> List[Dict[str, Any]]:
            by: Dict[Intervals, List[str]] = {}
            for e, iv in table.items():
                by.setdefault(iv, []).append(e)
            out = [{"entities": sorted(es), "iv": [list(x) for x in iv]} for iv, es in by.items()]
            out.sort(key=lambda g: g["entities"][0])
            return out
        return {"v": 2, "star": [list(x) for x in self.star],
                "prov_star": [list(x) for x in self.prov_star],
                "final": groups(self.final), "prov": groups(self.prov)}

    @classmethod
    def from_json(cls, data: Any) -> "Coverage":
        bad = CoverError("bad_coverage", "Unreadable coverage record.")
        if not isinstance(data, dict) or data.get("v") != 2:
            raise bad

        def ivs(raw: Any) -> Intervals:
            if raw is None:
                return ()
            if not isinstance(raw, list):
                raise bad
            out: List[Interval] = []
            for item in raw:
                if (not isinstance(item, (list, tuple)) or len(item) != 2
                        or any(isinstance(x, bool) or not isinstance(x, int) for x in item)
                        or item[0] >= item[1] or (out and item[0] <= out[-1][1])):
                    raise bad
                out.append((item[0], item[1]))
            return tuple(out)

        def table(raw: Any) -> Dict[str, Intervals]:
            if raw is None:
                return {}
            if not isinstance(raw, list):
                raise bad
            out: Dict[str, Intervals] = {}
            for g in raw:
                if not isinstance(g, dict) or not isinstance(g.get("entities"), list):
                    raise bad
                iv = ivs(g.get("iv"))
                for e in g["entities"]:
                    if not isinstance(e, str):
                        raise bad
                    out[e] = iv
            return out
        return cls(star=ivs(data.get("star")), final=table(data.get("final")),
                   prov_star=ivs(data.get("prov_star")), prov=table(data.get("prov")))


def replay(covers: Iterable[Cover]) -> Coverage:
    """Coverage from covers in the order they were written."""
    cov = Coverage()
    for c in covers:
        cov.apply(c)
    return cov


# --------------------------------------------------------------------------- #
# Questions
# --------------------------------------------------------------------------- #

def _emit(groups: Sequence[Tuple[Any, Intervals]], timeless: bool, max_groups: int,
          max_ids: int, max_windows: int) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Reply groups ``{entities, windows}`` from ``(entities or "all", intervals)``.

    Each entity list appears once, with all its windows, so a reply's size
    follows the ids and the windows, not their product.
    """
    ordered = sorted(groups, key=lambda g: (g[1][0][0] if g[1] else 0,
                                            "" if g[0] == ALL else str(g[0][0])))
    out: List[Dict[str, Any]] = []
    cut: Dict[str, int] = {}
    ids_left = max_ids
    for ents, iv in ordered:
        if len(out) >= max_groups or ids_left <= 0:
            cut["groups"] = len(ordered)
            break
        item: Dict[str, Any] = {}
        if ents == ALL:
            item["entities"] = ALL
        else:
            item["entities"] = list(ents[:ids_left])
            if len(ents) > ids_left:
                item["entities_total"] = len(ents)
                cut.setdefault("groups", len(ordered))
            ids_left -= len(item["entities"])
        if not timeless:
            item["windows"] = [[format_time(s), format_time(e)] for s, e in iv[:max_windows]]
            if len(iv) > max_windows:
                item["windows_total"] = len(iv)
                cut.setdefault("groups", len(ordered))
        out.append(item)
    return out, cut


def answer(cov: Coverage, t0: int, t1: int, entities: Optional[Sequence[str]], *,
           timeless: bool = False, max_groups: int = MAX_REPLY_GROUPS,
           max_ids: int = MAX_REPLY_IDS, max_windows: int = MAX_REPLY_WINDOWS) -> Dict[str, Any]:
    """What ``cov`` holds of a request for window ``[t0, t1)`` and ``entities``
    (``None`` = every entity, which only an all-entity cover answers).

    ``missing``      not held, or held provisionally: fetch these
    ``covered``      held, final
    ``provisional``  the part of ``missing`` that is held provisionally
    ``covered_fraction``  covered entity-time / requested entity-time, rounded down
    Each list is ``[{entities, windows: [[t0, t1], …]}]``: entities that share
    the same windows are one group.  ``truncated`` says a cap was hit.
    With ``timeless`` (no time column) a group has no ``windows``.
    """
    if t1 <= t0:
        raise CoverError("bad_window", "t1 must be later than t0; the window is [t0, t1).")
    req: Intervals = ((t0, t1),)
    by: Dict[str, Dict[Intervals, List[str]]] = {"missing": {}, "covered": {}, "provisional": {}}
    everyone: Dict[str, Intervals] = {}
    held = 0
    if entities is None:
        n = 1
        fin = clip(cov.star, t0, t1)
        everyone = {"covered": fin, "missing": subtract(req, fin),
                    "provisional": clip(cov.prov_star, t0, t1)}
        held = duration(fin)
    else:
        names = list(dict.fromkeys(entities))
        if not names:
            raise CoverError("bad_entities", "entities must name at least one id, or be \"all\".")
        n = len(names)
        memo: Dict[Tuple[Intervals, Intervals], Tuple[Intervals, Intervals, Intervals]] = {}
        for e in names:
            key = (cov.final.get(e, ()), cov.prov.get(e, ()))
            hit = memo.get(key)
            if hit is None:
                fin = clip(cov.final_for(e), t0, t1)
                hit = memo[key] = (fin, subtract(req, fin), clip(cov.provisional_for(e), t0, t1))
            for name, iv in zip(("covered", "missing", "provisional"), hit):
                if iv:
                    by[name].setdefault(iv, []).append(e)
            held += duration(hit[0])
    out: Dict[str, Any] = {}
    truncated = False
    for name in ("missing", "covered", "provisional"):
        groups: List[Tuple[Any, Intervals]] = [(tuple(es), iv) for iv, es in by[name].items()]
        if everyone.get(name):
            groups.append((ALL, everyone[name]))
        items, cut = _emit(groups, timeless, max_groups, max_ids, max_windows)
        out[name] = items
        if cut:
            truncated = True
            out[f"{name}_groups"] = cut["groups"]
    out["covered_fraction"] = (held * 1_000_000 // ((t1 - t0) * n)) / 1_000_000
    if truncated:
        out["truncated"] = True
    return out


def _tables(cov: Coverage, t0: int, t1: int) -> Tuple[List[Tuple[Any, Intervals]],
                                                      List[Tuple[Any, Intervals]]]:
    def named(table: Dict[str, Intervals]) -> List[Tuple[Any, Intervals]]:
        by: Dict[Intervals, List[str]] = {}
        for e, iv in table.items():
            c = clip(iv, t0, t1)
            if c:
                by.setdefault(c, []).append(e)
        return [(tuple(sorted(es)), iv) for iv, es in by.items()]
    final = named(cov.final)
    prov = named(cov.prov)
    star, prov_star = clip(cov.star, t0, t1), clip(cov.prov_star, t0, t1)
    if star:
        final.append((ALL, star))
    if prov_star:
        prov.append((ALL, prov_star))
    return final, prov


def held(cov: Coverage, t0: Optional[int], t1: Optional[int], *, timeless: bool = False,
         max_groups: int = MAX_REPLY_GROUPS, max_ids: int = MAX_REPLY_IDS,
         max_windows: int = MAX_REPLY_WINDOWS) -> Dict[str, Any]:
    """What is held inside ``[t0, t1)`` (``None``: any time), for whichever
    entities there are: ``{covered, provisional}`` as reply groups.

    The stored state as written: an entry that names entities takes
    precedence, for them, over an ``"all"`` entry for the same window.
    ``answer`` is the authority for a request that names entities.
    """
    final, prov = _tables(cov, T_MIN if t0 is None else t0, T_MAX if t1 is None else t1)
    out: Dict[str, Any] = {}
    truncated = False
    for name, groups in (("covered", final), ("provisional", prov)):
        out[name], cut = _emit(groups, timeless, max_groups, max_ids, max_windows)
        truncated = truncated or bool(cut)
    if truncated:
        out["truncated"] = True
    return out


def describe(cov: Coverage, *, timeless: bool = False, max_groups: int = MAX_REPLY_GROUPS,
             max_ids: int = MAX_REPLY_IDS, max_windows: int = MAX_REPLY_WINDOWS) -> Dict[str, Any]:
    """The merged covers, for display: ``[{entities, windows, provisional}]``."""
    h = held(cov, None, None, timeless=timeless, max_groups=max_groups, max_ids=max_ids,
             max_windows=max_windows)
    covers = [{**g, "provisional": False} for g in h["covered"]]
    covers += [{**g, "provisional": True} for g in h["provisional"]]
    covers.sort(key=lambda g: ((g.get("windows") or [[""]])[0][0], g["provisional"]))
    reply: Dict[str, Any] = {"covers": covers, "entities_named": cov.entity_count()}
    if h.get("truncated"):
        reply["truncated"] = True
    return reply
