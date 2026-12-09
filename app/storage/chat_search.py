"""
Server-side chat search.

Chats are stored as per-project JSON files on disk (``<ziya_home>/projects/
<pid>/chats/*.json``), optionally ALE-encrypted.  Search scans those files,
but it does so **once on the server, one file at a time**, instead of shipping
every message body of every conversation to the browser and scanning in JS.
Peak memory is a single chat record: each file is read, matched, and released
before the next is opened.

The response shape mirrors the frontend ``SearchResult[]`` contract
(see frontend/src/utils/types.ts) so the client can swap its local IndexedDB
scan for a fetch without changing any rendering code.

Scope:
  * ``all_projects=False`` — strictly the requested project's chats.
  * ``all_projects=True``  — every project's chats.

Read-only: this module never mutates or deletes files.  Inactive chats
(isActive == False) are skipped to match the sidebar list.
"""

import math
import json
import re
import time
from itertools import islice
from pathlib import Path
from typing import Callable, List, Optional

from app.utils.logging_utils import logger

# Relevance weighting.  Raw occurrence count was the old score, which let a
# long conversation that mentions the term incidentally a dozen times outrank
# the conversation whose *title* is the term.  Three corrections: a title hit
# is worth many body hits, because a title is a short deliberate label; the
# opening messages that establish a conversation's subject count double; and
# repeated hits inside one message saturate, so no single verbose message can
# dominate however many times it repeats the term.
TITLE_WEIGHT = 8.0
OPENING_MESSAGE_COUNT = 2
OPENING_MULTIPLIER = 2.0
# BM25-style term-frequency saturation constant.  A message's contribution
# asymptotes at TF_K1 + 1 (~2.2), so 100 hits in one message is worth barely
# more than 10.
TF_K1 = 1.2
# Conversations up to this length are not length-penalised at all.
LENGTH_NORM_FREE_MESSAGES = 10

SORT_MODES = ("relevance", "newest", "oldest")

# Bounds on what one message contributes to a result.  A one- or two-letter
# query matches almost every character run: "e" over a 486 MB project produced
# 26.7 million highlight positions and a 730 MB response, which the browser
# could not hold.  Occurrences are counted up to MAX_OCCURRENCES_PER_MESSAGE,
# where the score has already saturated (50 hits score 2.15 against a limit
# of 2.2), and only the first WIRE_HIGHLIGHTS positions are kept.  The local
# fallback in frontend/src/utils/db.ts uses the same two values.
MAX_OCCURRENCES_PER_MESSAGE = 50
WIRE_HIGHLIGHTS = 5

# Characters outside ASCII that re.IGNORECASE treats as equal to an ASCII
# letter (KELVIN SIGN, LONG S, dotted and dotless I), keyed by that letter,
# as UTF-8 and as lower-cased JSON escapes.  When the query has the letter,
# a file holding one of its characters is never skipped by the raw-bytes
# filter below.
_FOLD_MARKERS = {
    "k": (b"\xe2\x84\xaa", b"\\u212a"),
    "s": (b"\xc5\xbf", b"\\u017f"),
    "i": (b"\xc4\xb0", b"\xc4\xb1", b"\\u0130", b"\\u0131"),
}
_NEEDLE_RE = re.compile(r"[a-z0-9_]+")
# How a whitespace run between two words can be written inside a JSON
# string: bytes outside [a-z0-9_] (a space, UTF-8 of a Unicode space), a
# two-character escape such as \n, or a \uXXXX escape.
_RAW_GAP = rb"(?:[^a-z0-9_]|\\u[0-9a-f]{4}|\\[a-z])+"
# The same, optional, and not running past the end of the string.
_RAW_WS = rb'(?:[^a-z0-9_"\\]|\\u[0-9a-f]{4}|\\[a-z])*'


class SearchCancelled(Exception):
    """Raised by search_chats when its ``should_stop`` callback says so."""


def _relevance_score(matches: List[dict], title_matches: bool,
                     total_messages: int) -> float:
    """Score one conversation against the query.

    A matching message contributes occ*(k+1)/(occ+k), which rises from 1.0 at
    one occurrence towards an asymptote of k+1 - so repetition inside a single
    message is collapsed rather than counted linearly.  The body total is then
    divided by sqrt(messages / 10) for conversations longer than ten messages,
    so a sprawling thread must be proportionally on-topic to outrank a short
    one.  The title term is added outside that normalisation: a title hit
    describes the conversation, not its volume.
    """
    body = 0.0
    for m in matches:
        occ = max(1, m.get("occurrences")
                  or len(m.get("highlightPositions") or ()))
        weight = occ * (TF_K1 + 1.0) / (occ + TF_K1)
        if m.get("messageIndex", 0) < OPENING_MESSAGE_COUNT:
            weight *= OPENING_MULTIPLIER
        body += weight
    norm = max(1.0, math.sqrt(max(1, total_messages) / LENGTH_NORM_FREE_MESSAGES))
    return (TITLE_WEIGHT if title_matches else 0.0) + body / norm


def _to_searchable_text(content) -> str:
    """Coerce a message's ``content`` to a searchable string.

    Content is typed as a string but at runtime can be an array of content
    blocks (multimodal / tool / image messages) or ``None``.  Mirrors the
    frontend ``toSearchableText`` helper: concatenate the ``text`` of block
    entries, drop everything else.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return " ".join(parts)
    return ""


def compile_query(query: str, case_sensitive: bool = False) -> "re.Pattern[str]":
    """Turn a search string into the pattern the scan matches with.

    Each whitespace run in the query matches any whitespace run in the text,
    so ``⏱️ STALL`` finds a log line written ``⏱️  STALL`` (two spaces, as the
    stall warning is formatted) and a phrase typed on one line finds the same
    words wrapped across a newline.  Everything else is literal: no wildcards,
    no word stemming.  The frontend fallback (frontend/src/utils/searchPattern.ts)
    builds the identical pattern so local and server results agree.
    """
    tokens = query.split()
    if not tokens:
        return re.compile(r"(?!x)x")  # matches nothing
    body = r"\s+".join(re.escape(t) for t in tokens)
    return re.compile(body, 0 if case_sensitive else re.IGNORECASE)


def _build_match(content_str: str, pattern: "re.Pattern[str]",
                 index: int, role: str, timestamp: int,
                 max_snippet_length: int) -> Optional[dict]:
    """Build one MessageMatch dict, or None if the term isn't present.

    Snippet/highlight construction mirrors the original client logic so the
    rendered result matches what users saw with the old local search.  Each
    highlight carries its own length because a whitespace-tolerant match can
    span more characters than the query itself.
    """
    occurrences = [
        {"start": m.start(), "length": m.end() - m.start()}
        for m in islice(pattern.finditer(content_str),
                        MAX_OCCURRENCES_PER_MESSAGE)
        if m.end() > m.start()
    ]

    if not occurrences:
        return None

    first = occurrences[0]["start"]
    term_len = occurrences[0]["length"]
    snippet_start = max(0, first - 50)
    snippet_end = min(len(content_str), first + term_len + 100)
    snippet = content_str[snippet_start:snippet_end]
    if snippet_start > 0:
        snippet = "..." + snippet
    if snippet_end < len(content_str):
        snippet = snippet + "..."
    if len(snippet) > max_snippet_length:
        snippet = snippet[:max_snippet_length] + "..."

    return {
        "messageIndex": index,
        "messageRole": role,
        "snippet": snippet,
        # fullContent is in the type but unused by the UI; send the snippet
        # window rather than the whole body to keep responses small.
        "fullContent": snippet,
        "timestamp": timestamp,
        "highlightPositions": occurrences[:WIRE_HIGHLIGHTS],
        # Capped count; the relevance score reads this, not the list above.
        "occurrences": len(occurrences),
    }


def raw_needles(query: str) -> List[bytes]:
    """Byte strings every matching chat file must contain.

    One per query token: its longest run of ``[a-z0-9_]`` after case folding.
    The pattern (compile_query) matches each token as contiguous text, and a
    JSON encoder writes those characters as themselves, so the run appears
    verbatim in the file's bytes once they are lower-cased.
    """
    from app.utils.chat_search_index import _fold
    needles = []
    for token in (query or "").split():
        runs = _NEEDLE_RE.findall(_fold(token))
        if runs:
            needles.append(max(runs, key=len).encode("ascii"))
    return needles


def raw_pairs(query: str) -> list:
    """For each pair of adjacent query words, what the file bytes must hold.

    The pattern requires word A, a whitespace run, then word B.  Where A
    ends and B starts with ``[a-z0-9_]`` characters, the file therefore
    holds A's ending, an encoded whitespace run and B's beginning, in that
    order (``adjacent``).  The one exception is a message whose content is a
    list of text blocks, which are joined with a space before matching: A
    can end one block and B start the next, so the bytes hold A's ending at
    the end of a string and B's beginning at the start of one (``at_end``
    and ``at_start``).
    """
    from app.utils.chat_search_index import _fold
    tokens = [_fold(t) for t in (query or "").split()]
    pairs = []
    for a, b in zip(tokens, tokens[1:]):
        tail = re.search(r"[a-z0-9_]+\Z", a)
        head = re.match(r"[a-z0-9_]+", b)
        if not tail or not head:
            continue
        s = re.escape(tail.group().encode("ascii"))
        p = re.escape(head.group().encode("ascii"))
        pairs.append((re.compile(s + _RAW_GAP + p),
                      re.compile(s + _RAW_WS + b'"'),
                      re.compile(b'"' + _RAW_WS + p)))
    return pairs


def raw_filter(query: str) -> tuple:
    """(needles, pairs, markers) for _raw_may_match."""
    from app.utils.chat_search_index import _fold
    letters = set(_fold(query or ""))
    markers = tuple(m for letter, forms in _FOLD_MARKERS.items()
                    if letter in letters for m in forms)
    return raw_needles(query), raw_pairs(query), markers


def _raw_may_match(raw, flt: tuple) -> bool:
    """False only when the decrypted file bytes cannot contain a match.

    This runs before json.loads and the per-message regex, which together
    cost about 120 MB/s; lower-casing the bytes and searching them runs at
    over 2 GB/s.  It only ever skips work: anything it cannot rule out is
    parsed and matched as before.
    """
    needles, pairs, markers = flt
    if not needles or not isinstance(raw, (bytes, bytearray)):
        return True
    # UTF-8 JSON object only; json.loads also accepts UTF-16/32 bytes.
    if raw[:1] != b"{" or raw[1:2] == b"\x00":
        return True
    low = raw.lower()
    if all(n in low for n in needles) and all(
            adjacent.search(low) or (at_end.search(low) and at_start.search(low))
            for adjacent, at_end, at_start in pairs):
        return True
    if not markers:
        return False
    ascii_only = raw.isascii()
    return any(m in low for m in markers
               if not (ascii_only and m[0] >= 0x80))


def _read_chat_data(chat_file: Path,
                    flt: Optional[tuple] = None) -> Optional[dict]:
    """Read + decrypt a chat file to a raw dict, or None on any failure.

    With ``flt`` (see raw_filter), a file whose bytes cannot contain the
    query is not parsed and None is returned.
    """
    try:
        raw = chat_file.read_bytes()
        if not raw:
            return None
        from app.utils.encryption import is_encrypted, get_encryptor
        from app.utils.background_pace import loads
        if is_encrypted(raw):
            raw = get_encryptor().decrypt(raw)
        if flt and not _raw_may_match(raw, flt):
            return None
        # Paced on the warm-up thread only (app/utils/background_pace.py).
        data = loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug(f"chat_search: skipping {chat_file}: {exc}")
        return None


def _search_one_chat(data: dict, project_id: str, pattern: "re.Pattern[str]",
                     max_snippet_length: int) -> Optional[dict]:
    """Search a single chat dict; return a SearchResult dict or None."""
    if data.get("isActive") is False:
        return None

    title = data.get("title") if isinstance(data.get("title"), str) else ""
    title_matches = pattern.search(title) is not None

    matches: List[dict] = []
    messages = data.get("messages") or []
    total_messages = len(messages) if isinstance(messages, list) else 0
    newest_msg_ts = 0
    if isinstance(messages, list):
        for index, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            raw_ts = msg.get("_timestamp") or msg.get("timestamp") or 0
            if isinstance(raw_ts, (int, float)) and raw_ts > newest_msg_ts:
                newest_msg_ts = int(raw_ts)
            content_str = _to_searchable_text(msg.get("content"))
            if not content_str:
                continue
            ts = (raw_ts or data.get("lastActiveAt")
                  or data.get("lastAccessedAt") or 0)
            match = _build_match(
                content_str, pattern, index,
                msg.get("role") or "assistant", ts, max_snippet_length,
            )
            if match:
                matches.append(match)

    if not matches and not title_matches:
        return None

    # Age is last *activity*, not last access.  lastAccessedAt moves when a
    # chat is merely opened to skim, which made a two-year-old thread the
    # "freshest" result the moment you looked at it.  lastActiveAt is when
    # the chat was last written to; the newest message stamp covers records
    # written before that field existed.
    last_activity = (data.get("lastActiveAt") or newest_msg_ts
                     or data.get("lastAccessedAt") or 0)
    return {
        "conversationId": data.get("id"),
        "conversationTitle": title,
        "folderId": data.get("folderId") or data.get("groupId"),
        "projectId": data.get("projectId") or project_id,
        "matches": matches,
        "totalMatches": len(matches) + (1 if title_matches else 0),
        "relevanceScore": _relevance_score(matches, title_matches, total_messages),
        "lastActivityAt": last_activity,
        "lastAccessedAt": data.get("lastAccessedAt") or data.get("lastActiveAt") or 0,
    }


def _iter_chat_files(chats_dir: Path):
    """Yield non-meta chat files in a chats directory."""
    if not chats_dir.exists():
        return
    for chat_file in chats_dir.glob("*.json"):
        if chat_file.name.startswith("_"):
            continue
        if chat_file.name.endswith(".bindings.json"):
            continue
        yield chat_file


def _candidate_files(ziya_home: Path, projects_dir: Path, project_id: str,
                     all_projects: bool, id_filter: Optional[set],
                     query: str = ""):
    """Yield (project_id, chat_file) pairs to scan.

    Listed ids name specific conversations, so they are resolved directly
    through the cross-project chat index (the file stem is the id) and only
    those files are opened, whatever the project scope.  Scanning the scope
    and filtering afterwards decrypted every chat file in it (7-22 s per
    call with all_projects), and an id owned by another project was never
    reached without all_projects (case 606f5f05).
    """
    if id_filter is not None:
        from app.storage import chat_index
        resolved, missing = chat_index.lookup_many(ziya_home, sorted(id_filter))
        if missing:
            # Possibly written by another process since the index was built.
            chat_index.invalidate()
            more, _ = chat_index.lookup_many(ziya_home, missing)
            resolved.update(more)
        for path in resolved.values():
            yield path.parent.parent.name, path
        return
    # Otherwise the in-memory trigram filter narrows the scan to chats that
    # can contain the query (app/utils/chat_search_index.py); None means the
    # query has no usable trigram, or the index is off, so scan everything.
    from app.utils import chat_search_index
    hits = chat_search_index.candidate_files(ziya_home, project_id,
                                             all_projects, query)
    if hits is not None:
        yield from hits
        return
    for proj_dir in projects_dir.iterdir():
        if not proj_dir.is_dir():
            continue
        if not all_projects and proj_dir.name != project_id:
            continue
        for chat_file in _iter_chat_files(proj_dir / "chats"):
            yield proj_dir.name, chat_file


def search_chats(ziya_home: Path, project_id: str, query: str,
                 all_projects: bool = False, case_sensitive: bool = False,
                 max_snippet_length: int = 150,
                 sort: str = "relevance",
                 conversation_ids: Optional[List[str]] = None,
                 limit: Optional[int] = None,
                 max_matches_per_chat: Optional[int] = None,
                 stats: Optional[dict] = None,
                 should_stop: Optional[Callable[[], bool]] = None) -> List[dict]:
    """Scan chat files for *query* and return SearchResult dicts.

    Streams one file at a time so peak memory is a single chat record
    regardless of history size.  ``all_projects=False`` scans strictly the
    requested project; ``True`` scans every project directory.

    ``sort`` is one of ``relevance`` (weighted score, see _relevance_score),
    ``newest`` or ``oldest`` (by last activity).  An unrecognised value falls
    back to ``relevance`` rather than erroring, so a stale client that sends
    a mode this server does not know still gets usable results.

    ``conversation_ids``, when given and non-empty, restricts hits to those
    conversations, wherever they live: the ids are resolved across projects
    and ``all_projects`` / ``project_id`` do not apply.  This is what lets a
    caller ask "where in *this* thread did we decide X" — without it every
    search is project-wide.

    ``limit`` keeps the first that many conversations after sorting and
    ``max_matches_per_chat`` the first that many matching messages of each;
    ``totalMatches`` and the score still describe all of them.  ``stats``,
    when given, receives ``total``: the number of matching conversations
    before ``limit``.  ``should_stop`` is called before each file is read;
    when it returns true the scan ends with SearchCancelled.
    """
    if not query or not query.strip():
        return []
    if sort not in SORT_MODES:
        sort = "relevance"
    id_filter = set(conversation_ids) if conversation_ids else None

    t0 = time.perf_counter()
    pattern = compile_query(query, case_sensitive)
    projects_dir = ziya_home / "projects"
    if not projects_dir.exists():
        return []

    results: List[dict] = []
    seen_ids = set()
    n_files = 0
    flt = raw_filter(query)

    for proj_name, chat_file in _candidate_files(
            ziya_home, projects_dir, project_id, all_projects, id_filter,
            query):
        if should_stop is not None and should_stop():
            raise SearchCancelled(query)
        data = _read_chat_data(chat_file, flt)
        if not data:
            continue
        chat_id = data.get("id")
        if not chat_id or chat_id in seen_ids:
            continue
        if id_filter is not None and chat_id not in id_filter:
            continue
        n_files += 1
        result = _search_one_chat(data, proj_name, pattern, max_snippet_length)
        if result:
            seen_ids.add(chat_id)
            results.append(result)

    if sort == "newest":
        results.sort(key=lambda r: (r["lastActivityAt"], r["relevanceScore"]),
                     reverse=True)
    elif sort == "oldest":
        # A 0 timestamp means "unknown", so push those last instead of letting
        # them pose as the oldest conversations in the project.
        results.sort(key=lambda r: (r["lastActivityAt"] or float("inf"),
                                    -r["relevanceScore"]))
    else:
        results.sort(key=lambda r: (r["relevanceScore"], r["lastActivityAt"]),
                     reverse=True)
    total = len(results)
    if limit is not None:
        del results[max(0, limit):]
    if max_matches_per_chat is not None:
        for r in results:
            del r["matches"][max(0, max_matches_per_chat):]
    if stats is not None:
        stats["total"] = total
    logger.debug(
        f"search_chats[{project_id[:8]}] q={query!r} all={all_projects} sort={sort}: "
        f"{total} hits over {n_files} parsed files in "
        f"{(time.perf_counter()-t0)*1000:.0f}ms"
    )
    return results
