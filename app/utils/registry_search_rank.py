"""Name-match tier for MCP registry search results.

A search for a server by name must list that server first, whatever a
provider's own relevance score says: providers score a description hit above
a name hit in places (github: 10 against 5), and scores from different
providers are not comparable.

    0  the query IS the server's name or id
    1  the name or id contains the query
    2  anything else (description, tag or tool hit)

Callers sort by this tier first and keep their existing order within a tier.
Same rule as ``app/services/bench_find._match_rank`` (the Bench Find column)
and ``frontend/src/utils/registrySearchRank.ts`` (the registry panel).
"""
from typing import Any

EXACT, CONTAINS, OTHER = 0, 1, 2


def name_match_tier(query: str, service: Any) -> int:
    """Tier of ``service`` (anything with service_id / service_name) for ``query``."""
    needle = (query or "").strip().lower()
    if not needle:
        return OTHER
    sid = str(getattr(service, "service_id", "") or "").strip().lower()
    name = str(getattr(service, "service_name", "") or "").strip().lower()
    if needle in (sid, name):
        return EXACT
    if needle in sid or needle in name:
        return CONTAINS
    return OTHER
