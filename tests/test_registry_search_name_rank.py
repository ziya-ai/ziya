"""Registry search lists name matches first: exact, then containing, then the
existing order (provider relevance).

The helper is tested on its own, and through ``search_unified``: a provider
that scores a description hit above the exact-name hit must not be able to
push the named server down, or off the end of the max_results cut.
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.mcp.registry.aggregator import RegistryAggregator
from app.mcp.registry.interface import (
    RegistryServiceInfo, RegistryTool, ToolSearchResult,
    ServiceStatus, SupportLevel, InstallationType,
)
from app.utils.registry_search_rank import CONTAINS, EXACT, OTHER, name_match_tier


def _svc(sid: str, name: str, desc: str = "", provider: str = "p") -> RegistryServiceInfo:
    now = datetime.now()
    return RegistryServiceInfo(
        service_id=sid, service_name=name, service_description=desc, version=1,
        status=ServiceStatus.ACTIVE, support_level=SupportLevel.SUPPORTED,
        created_at=now, last_updated_at=now, installation_instructions={},
        installation_type=InstallationType.UNKNOWN, tags=[],
        provider_metadata={"provider_id": provider},
    )


def _hit(svc: RegistryServiceInfo, score: float) -> ToolSearchResult:
    return ToolSearchResult(
        service=svc,
        matching_tools=[RegistryTool(tool_name="t", service_id=svc.service_id)],
        relevance_score=score)


class _Provider:
    def __init__(self, identifier: str, hits):
        self.identifier = identifier
        self.supports_search = True
        self._hits = hits

    async def search_tools(self, query: str, max_results: int = 10):
        return list(self._hits)


def _aggregator(*providers) -> RegistryAggregator:
    agg = RegistryAggregator()

    class _Reg:
        def get_available_providers(self, include_internal: bool = True):
            return list(providers)

    agg.provider_registry = _Reg()
    return agg


# ── the tier ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("sid, name, expected", [
    ("slack", "Slack connector", EXACT),          # id is the query
    ("acme/x", "Slack", EXACT),                   # name is the query, case aside
    ("acme/slack-mcp", "Chat bridge", CONTAINS),  # id contains it
    ("acme/x", "Slack MCP Server", CONTAINS),     # name contains it
    ("acme/x", "Chat bridge", OTHER),             # only the description could match
])
def test_tier(sid, name, expected):
    assert name_match_tier("  SLACK ", _svc(sid, name, "posts to slack")) == expected


def test_empty_query_promotes_nothing():
    assert name_match_tier("", _svc("slack", "slack")) == OTHER
    assert name_match_tier("   ", _svc("slack", "slack")) == OTHER


# ── through search_unified ────────────────────────────────────────────────

def _names(results):
    return [r.service.service_name for r in results]


@pytest.mark.asyncio
async def test_exact_then_containing_then_provider_order():
    hits = [
        _hit(_svc("a/notifier", "Notifier", "sends slack messages"), 90),
        _hit(_svc("a/pager", "Pager", "slack and email"), 80),
        _hit(_svc("a/slack-tools", "Slack Tools"), 20),
        _hit(_svc("a/slack-archive", "Slack Archive"), 30),
        _hit(_svc("a/slack", "Slack"), 10),
    ]
    out = await _aggregator(_Provider("p", hits)).search_unified("slack", max_results=20)
    assert _names(out) == ["Slack", "Slack Archive", "Slack Tools", "Notifier", "Pager"]


@pytest.mark.asyncio
async def test_the_named_server_survives_the_max_results_cut():
    hits = [_hit(_svc(f"a/d{i}", f"Other {i}", "uses slack"), 90 - i) for i in range(5)]
    hits.append(_hit(_svc("a/slack", "Slack"), 1))
    out = await _aggregator(_Provider("p", hits)).search_unified("slack", max_results=3)
    assert _names(out) == ["Slack", "Other 0", "Other 1"]


@pytest.mark.asyncio
async def test_no_name_match_leaves_the_provider_order_alone():
    hits = [_hit(_svc("a/x", "X", "slack"), 5), _hit(_svc("a/y", "Y", "slack"), 50),
            _hit(_svc("a/z", "Z", "slack"), 20)]
    out = await _aggregator(_Provider("p", hits)).search_unified("slack", max_results=20)
    assert _names(out) == ["Y", "Z", "X"]


@pytest.mark.asyncio
async def test_a_name_match_from_a_low_scoring_provider_still_leads():
    high = _Provider("high", [_hit(_svc("h/desc", "Bridge", "slack bridge", "high"), 100)])
    low = _Provider("low", [_hit(_svc("l/slack", "slack", "", "low"), 5)])
    out = await _aggregator(high, low).search_unified("Slack", max_results=20)
    assert _names(out) == ["slack", "Bridge"]


def test_bench_find_uses_the_same_two_name_tiers():
    """The Bench Find column has its own ranker; the name tiers must agree."""
    from app.services.bench_find import _match_rank
    for sid, name in [("slack", "x"), ("a/slack-mcp", "x"), ("a/x", "Slack")]:
        s = _svc(sid, name, "slack")
        assert _match_rank("slack", s) == name_match_tier("slack", s)
