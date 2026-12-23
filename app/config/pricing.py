"""
List-price catalog for model usage.

Design: ``design/CostModel.md``.  Summary of the rules this module obeys:

* Prices live here as DATA, not in ``MODEL_CONFIGS``.  They change on a
  different cadence and by different people than capability flags, and one
  entry (a ``model_pattern`` glob) serves several aliases and regional ids.
* Keys are ``provider`` (the billing endpoint: bedrock / anthropic / openai /
  google / zai / meta / local / openrouter) + resolved ``model_id`` glob +
  optional ``region``.  The same weights cost different amounts on Bedrock
  than on Anthropic-direct, so aliases are never priced.
* Entries are DATED (``effective_from`` / ``effective_to``).  A usage record
  is priced against the entry in force at ``record.ts``, so history reprices
  correctly when a card revises and a corrected entry heals old rows.  The
  catalog is therefore append-only in spirit: supersede, do not edit.
* Never guess.  A model with no matching entry prices as ``unknown``; a
  dimension a matching entry does not list prices as ``unknown`` for that
  dimension.  Zero is a real price (local models) and is spelled ``0.0``.

User overlay: ``~/.ziya/pricing.json`` (``ZIYA_HOME`` honoured) with the
same entry shape.  User entries win over built-ins when both match.  This
is where internal transfer prices, negotiated rates, and prices for models
newer than this file go.  Shape::

    {
      "revision": "internal-2026-09",
      "entries": [
        {"provider": "bedrock", "model_pattern": "*anthropic.claude-opus-4-7*",
         "region": null, "effective_from": "2026-06-01",
         "unit_prices": {"input": 5.0, "output": 25.0,
                         "cache_read": 0.5, "cache_write_5m": 6.25},
         "tier_factors": {"standard": 1.0, "flex": 0.5}}
      ],
      "plan": {"type": "public"}            # see app/cost/rate_plans.py
    }

Unit prices are USD per million tokens for token dimensions and USD per
unit for the non-token dimensions (``cache_storage_token_hours``,
``provisioned_unit_hours``, ``image_input``).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.utils.logging_utils import logger

# Canonical usage dimensions.  Providers map native usage fields onto
# these in app/cost/meter.py; anything not in this tuple is preserved under
# its native name and priced as unknown.
DIMENSIONS: Tuple[str, ...] = (
    "input",                     # uncached prompt tokens
    "output",                    # completion tokens (includes reasoning
                                 #   for every provider Ziya ships today)
    "cache_read",                # prompt-cache hits
    "cache_write_5m",            # default-TTL cache creation
    "cache_write_1h",            # extended-TTL cache creation
    "cache_storage_token_hours", # Gemini explicit caching (storage-billed)
    "reasoning",                 # recorded separately; see pricer fold rule
    "image_input",               # where billed per image, not per token
    "provisioned_unit_hours",    # Bedrock provisioned throughput
)

TOKEN_DIMENSIONS = frozenset({
    "input", "output", "cache_read", "cache_write_5m", "cache_write_1h",
    "reasoning",
})

SERVICE_TIERS: Tuple[str, ...] = ("standard", "priority", "flex", "batch")

# Revision of the BUILT-IN table below.  Bump when a price changes.  The
# effective catalog version reported on every priced line combines this
# with a content hash of the user overlay (see PricingCatalog.version).
CATALOG_REVISION = "2026-12-21"

PRICING_FILENAME = "pricing.json"


@dataclass(frozen=True)
class CatalogEntry:
    provider: str
    model_pattern: str
    unit_prices: Dict[str, float]
    region: Optional[str] = None
    effective_from: str = "2020-01-01"
    effective_to: Optional[str] = None
    tier_factors: Dict[str, float] = field(default_factory=lambda: {"standard": 1.0})
    # Request-size step-up (Anthropic 1M context, Gemini >200k): when the
    # request's total prompt tokens exceed ``above_input_tokens`` these
    # unit prices replace the base ones for the whole request.
    long_context: Optional[Dict[str, Any]] = None
    # builtin | user — feeds cost provenance (list vs custom).
    source: str = "builtin"
    note: str = ""

    def matches(self, provider: str, model_id: str, region: Optional[str], ts: float) -> bool:
        if self.provider != provider:
            return False
        if not fnmatch.fnmatchcase(model_id or "", self.model_pattern):
            return False
        if self.region is not None and self.region != region:
            return False
        day = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
        if day < self.effective_from:
            return False
        if self.effective_to is not None and day > self.effective_to:
            return False
        return True

    def specificity(self) -> Tuple[int, int, str]:
        """Sort key: user before builtin, region-specific before global,
        later effective_from before earlier."""
        return (
            1 if self.source == "user" else 0,
            1 if self.region is not None else 0,
            self.effective_from,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider, "model_pattern": self.model_pattern,
            "region": self.region, "effective_from": self.effective_from,
            "effective_to": self.effective_to, "unit_prices": dict(self.unit_prices),
            "tier_factors": dict(self.tier_factors), "long_context": self.long_context,
            "source": self.source, "note": self.note,
        }


def _entry_from_dict(d: Dict[str, Any], source: str) -> Optional[CatalogEntry]:
    """Validate one JSON entry; return None (and log) if unusable."""
    try:
        provider = str(d["provider"])
        pattern = str(d["model_pattern"])
        prices = d.get("unit_prices") or {}
        if not isinstance(prices, dict):
            raise ValueError("unit_prices must be an object")
        clean_prices: Dict[str, float] = {}
        for k, v in prices.items():
            if v is None:
                continue  # explicit null = unknown for that dimension
            clean_prices[str(k)] = float(v)
        tiers = d.get("tier_factors") or {"standard": 1.0}
        tiers = {str(k): float(v) for k, v in tiers.items()}
        tiers.setdefault("standard", 1.0)
        eff_from = str(d.get("effective_from") or "2020-01-01")
        eff_to = d.get("effective_to")
        for s in (eff_from, eff_to):
            if s is not None:
                date.fromisoformat(s)  # raises on bad format
        lc = d.get("long_context")
        if lc is not None:
            if not isinstance(lc, dict) or "above_input_tokens" not in lc:
                raise ValueError("long_context needs above_input_tokens")
            lc = {
                "above_input_tokens": int(lc["above_input_tokens"]),
                "unit_prices": {str(k): float(v) for k, v in (lc.get("unit_prices") or {}).items() if v is not None},
            }
        return CatalogEntry(
            provider=provider, model_pattern=pattern, unit_prices=clean_prices,
            region=d.get("region"), effective_from=eff_from,
            effective_to=str(eff_to) if eff_to else None, tier_factors=tiers,
            long_context=lc, source=source, note=str(d.get("note", "")),
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning(f"pricing: ignoring malformed {source} catalog entry {d!r}: {e}")
        return None


# ─── Built-in public list prices ─────────────────────────────────────────────
# USD per million tokens.  Public on-demand rates as published on the
# providers' pricing pages.  ONLY rates known with confidence are listed;
# models absent here price as unknown by design — add them to
# ~/.ziya/pricing.json rather than guessing here.  See Docs/CostAccounting.md
# for the list of shipped models that are currently unpriced.

def _anthropic_card(inp, out, cr, cw5, cw1, note="") -> Dict[str, Any]:
    return {
        "unit_prices": {"input": inp, "output": out, "cache_read": cr,
                        "cache_write_5m": cw5, "cache_write_1h": cw1},
        "tier_factors": {"standard": 1.0, "batch": 0.5},
        "note": note,
    }


_CLAUDE_CARDS = [
    # (patterns, card)
    # Source: platform.claude.com/docs/en/about-claude/pricing, read
    # 2026-09-28.  Claude 4.6 and later bill the full 1M context at the
    # standard rate (no >200k step-up); only the Sonnet 4.5-and-earlier
    # entry below keeps a long_context block.  Globs for the "-5" and
    # "-5-5" / "-5-1" generations are kept disjoint on purpose: candidates
    # of equal specificity tie-break on list order, which is fragile.
    # Fable/Mythos 5.2 (pricing page, read 2026-11-10): $8 / $40, cache
    # read 0.025x like the 5.1 models.
    (["*claude-fable-5-2*", "*claude-mythos-5-2*"],
     _anthropic_card(8.0, 40.0, 0.20, 10.0, 16.0, "cache read 0.025x on the 5.2 models")),
    (["*claude-fable-5-1*", "*claude-mythos-5-1*"],
     _anthropic_card(10.0, 50.0, 0.25, 12.50, 20.0, "cache read 0.025x on the 5.1 models")),
    (["*claude-fable-5", "*claude-fable-5-20*", "*claude-fable-5-v*",
      "*claude-mythos-5", "*claude-mythos-5-20*", "*claude-mythos-5-v*"],
     _anthropic_card(10.0, 50.0, 1.0, 12.50, 20.0)),
    # Opus 5.6 and Sonnet 5.6 (pricing page, read 2026-12-21) list the same
    # rates as their 5.5 predecessors, cache read 0.05x included.
    (["*claude-opus-5-5*", "*claude-opus-5-6*"],
     _anthropic_card(4.0, 20.0, 0.20, 5.0, 8.0, "cache read 0.05x on Opus 5.5 and 5.6")),
    (["*claude-opus-4-1*", "*claude-opus-4-2025*"], _anthropic_card(15.0, 75.0, 1.5, 18.75, 30.0)),
    (["*claude-opus-4-5*", "*claude-opus-4-6*", "*claude-opus-4-7*", "*claude-opus-4-8*",
      "*claude-opus-5", "*claude-opus-5-20*", "*claude-opus-5-v*"],
     _anthropic_card(5.0, 25.0, 0.5, 6.25, 10.0)),
    # Sonnet 5 and 5.5 share one card.  Sonnet 5 base rates are derived
    # from the official batch table (50%: $1 / $5) and corroborated by its
    # listed 5m cache write ($2.50 = 1.25 x $2.00); the base cells did not
    # render on the page the day this was read.
    # Sonnet 5.5 has its own card: cache read is 0.05x (pricing page, read
    # 2026-10-09).  Globs kept disjoint as for Opus.
    (["*claude-sonnet-5-5*", "*claude-sonnet-5-6*"],
     _anthropic_card(2.0, 10.0, 0.10, 2.50, 4.0, "cache read 0.05x on Sonnet 5.5 and 5.6")),
    (["*claude-sonnet-5", "*claude-sonnet-5-20*", "*claude-sonnet-5-v*"],
     _anthropic_card(2.0, 10.0, 0.20, 2.50, 4.0)),
    # Haiku 5.5 (platform.claude.com pricing, read 2026-10-09): every rate
    # is 5x above 100k prompt tokens per request; cache tokens count.
    (["*claude-haiku-5-5*"],
     dict(_anthropic_card(0.10, 0.50, 0.01, 0.125, 0.20),
          long_context={"above_input_tokens": 100_000,
                        "unit_prices": {"input": 0.50, "output": 2.50, "cache_read": 0.05,
                                        "cache_write_5m": 0.625, "cache_write_1h": 1.0}})),
    (["*claude-sonnet-4-6*"], _anthropic_card(3.0, 15.0, 0.30, 3.75, 6.0)),
    (["*claude-sonnet-4-5*", "*claude-sonnet-4-2025*", "*claude-3-7-sonnet*", "*claude-3-5-sonnet*"],
     dict(_anthropic_card(3.0, 15.0, 0.30, 3.75, 6.0),
          long_context={"above_input_tokens": 200_000,
                        "unit_prices": {"input": 6.0, "output": 22.5, "cache_read": 0.60,
                                        "cache_write_5m": 7.5, "cache_write_1h": 12.0}})),
    (["*claude-haiku-4-5*"], _anthropic_card(1.0, 5.0, 0.10, 1.25, 2.0)),
    (["*claude-3-5-haiku*"], _anthropic_card(0.80, 4.0, 0.08, 1.0, 1.6)),
    (["*claude-3-haiku*"], _anthropic_card(0.25, 1.25, 0.03, 0.30, 0.50)),
    (["*claude-3-sonnet*"], _anthropic_card(3.0, 15.0, 0.30, 3.75, 6.0, "legacy")),
]


def _expand(provider: str, cards: Iterable[Tuple[List[str], Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for patterns, card in cards:
        for p in patterns:
            out.append(dict(card, provider=provider, model_pattern=p))
    return out


def _simple(inp, out, cache_read=None, tiers=None, note="", **extra) -> Dict[str, Any]:
    prices = {"input": inp, "output": out}
    if cache_read is not None:
        prices["cache_read"] = cache_read
    d = {"unit_prices": prices, "tier_factors": tiers or {"standard": 1.0}, "note": note}
    d.update(extra)
    return d


_OPENAI_TIERS = {"standard": 1.0, "priority": 2.0, "flex": 0.5, "batch": 0.5}


def _openai_card(inp, out, cache_read, note="") -> Dict[str, Any]:
    """OpenAI 5.4+ cards (platform.openai.com/docs/pricing, read
    2026-10-01): 5m cache write is 1.25x input; prompts over 272k tokens
    (uncached + cached together) bill input and cache at 2x, output at
    1.5x.  The step-up is verified on the gpt-6 line and assumed uniform
    across the 5.4+ cards."""
    return {
        "unit_prices": {"input": inp, "output": out, "cache_read": cache_read,
                        "cache_write_5m": inp * 1.25},
        "tier_factors": _OPENAI_TIERS,
        "long_context": {"above_input_tokens": 272_000,
                         "unit_prices": {"input": inp * 2, "output": out * 1.5,
                                         "cache_read": cache_read * 2,
                                         "cache_write_5m": inp * 2.5}},
        "note": note,
    }


# Gemini: Batch and Flex are half of standard, Priority is 1.8x, on every
# 2.5 and 3.x text model (ai.google.dev/gemini-api/docs/pricing, read
# 2026-10-01).  One known gap: Google does not halve the cache-read rate on
# the 3.1 Pro Batch tier ($0.20 either way), which a uniform factor cannot
# express; Batch cache reads on 3.1 Pro therefore price slightly low.
_GOOGLE_TIERS = {"standard": 1.0, "batch": 0.5, "flex": 0.5, "priority": 1.8}

# Gemini 3.6 / 3.7 / 3.8 Flash share one card and an introductory period:
# $0.75 / $3.75 / $0.075 through 2026-12-31, doubling on 2027-01-01.
_GEMINI_3X_FLASH_PATTERNS = [
    "gemini-3.8-flash", "gemini-3.8-flash-[!lt]*",   # not -lite-tts / -tts
    "gemini-3.7-flash", "gemini-3.7-flash-[!lt]*",
    "gemini-3.6-flash", "gemini-3.6-flash-[!lt]*",
]

BUILTIN_CATALOG: List[Dict[str, Any]] = (
    # Claude on Anthropic direct and on Bedrock (same public list).  Bedrock
    # ids carry us./eu./global. prefixes and -vN:0 suffixes; the globs absorb
    # both.  Bedrock "batch" is 0.5 like Anthropic's Batch API.
    _expand("anthropic", _CLAUDE_CARDS)
    + _expand("bedrock", _CLAUDE_CARDS)
    # Amazon Nova.  Cache-read rates deliberately omitted (unknown).
    + _expand("bedrock", [
        (["*amazon.nova-micro*"], _simple(0.035, 0.14)),
        (["*amazon.nova-lite*"], _simple(0.06, 0.24)),
        (["*amazon.nova-pro*"], _simple(0.80, 3.20)),
        (["*amazon.nova-premier*"], _simple(2.50, 12.50)),
        (["*deepseek.r1*"], _simple(1.35, 5.40)),
        (["*openai.gpt-oss-120b*"], _simple(0.15, 0.60)),
        (["*openai.gpt-oss-20b*"], _simple(0.07, 0.30)),
        (["*meta.llama3-3-70b*"], _simple(0.72, 0.72)),
        (["*meta.llama4-maverick*"], _simple(0.24, 0.97)),
        (["*meta.llama4-scout*"], _simple(0.17, 0.66)),
        (["*qwen.qwen3-coder-480b*"], _simple(0.22, 1.80)),
        # Amazon Ergo 1.0, Bedrock model card read 2026-12-01 (launch day).
        # The Global and US Geo profiles are the only invocable ids and bill
        # at different rates, so each is priced by its exact id.  The card's
        # one cache-write rate (30-minute TTL) is recorded under
        # cache_write_5m, the dimension every cache write is metered as.
        # Flex and Batch are "at the same rate"; no Priority rate is listed.
        (["global.amazon.ergo-1.0"], {
            "unit_prices": {"input": 1.00, "output": 3.00,
                            "cache_read": 0.03, "cache_write_5m": 1.25},
            "tier_factors": {"standard": 1.0, "flex": 1.0, "batch": 1.0},
            "effective_from": "2026-12-01", "note": "Global cross-Region inference"}),
        (["us.amazon.ergo-1.0"], {
            "unit_prices": {"input": 1.10, "output": 3.30,
                            "cache_read": 0.033, "cache_write_5m": 1.375},
            "tier_factors": {"standard": 1.0, "flex": 1.0, "batch": 1.0},
            "effective_from": "2026-12-01", "note": "US Geo cross-Region inference"}),
    ])
    + _expand("openai", [
        # Exact names (plus dated snapshots) so "gpt-5.5" does not price
        # "gpt-5.5-pro" and "gpt-6-sol" does not price "gpt-6.1-sol".
        (["gpt-6-astra", "gpt-6-astra-2*"], _openai_card(10.0, 50.0, 1.0)),
        (["gpt-6.1-sol", "gpt-6.1-sol-2*"], _openai_card(2.0, 10.0, 0.10)),
        (["gpt-6-sol", "gpt-6-sol-2*"], _openai_card(2.0, 10.0, 0.20)),
        (["gpt-6-luna", "gpt-6-luna-2*"], _openai_card(0.10, 0.50, 0.01)),
        (["gpt-5.6-sol", "gpt-5.6-sol-2*"], _openai_card(4.0, 20.0, 0.40)),
        (["gpt-5.6-terra", "gpt-5.6-terra-2*"], _openai_card(2.0, 12.0, 0.20)),
        (["gpt-5.6-luna", "gpt-5.6-luna-2*"], _openai_card(0.20, 1.20, 0.02)),
        (["gpt-5.5", "gpt-5.5-2*"], _openai_card(5.0, 30.0, 0.50)),
        (["gpt-5.4", "gpt-5.4-2*"], _openai_card(2.50, 15.0, 0.25)),
        (["gpt-5.4-mini*"], _openai_card(0.75, 4.50, 0.075)),
        # The pro cards publish no cached-input rate: a documented partial.
        (["gpt-5.5-pro*", "gpt-5.4-pro*"],
         _simple(30.0, 180.0, None, _OPENAI_TIERS, note="no cached-input rate published")),
        (["gpt-5", "gpt-5-2*"], _simple(1.25, 10.0, 0.125, _OPENAI_TIERS)),
        (["gpt-5-mini*"], _simple(0.25, 2.0, 0.025, _OPENAI_TIERS)),
        (["gpt-5-nano*"], _simple(0.05, 0.40, 0.005, _OPENAI_TIERS)),
        (["gpt-4.1", "gpt-4.1-2*"], _simple(2.0, 8.0, 0.50, _OPENAI_TIERS)),
        (["gpt-4.1-mini*"], _simple(0.40, 1.60, 0.10, _OPENAI_TIERS)),
        (["gpt-4.1-nano*"], _simple(0.10, 0.40, 0.025, _OPENAI_TIERS)),
        (["gpt-4o", "gpt-4o-2*"], _simple(2.50, 10.0, 1.25, _OPENAI_TIERS)),
        (["gpt-4o-mini*"], _simple(0.15, 0.60, 0.075, _OPENAI_TIERS)),
        (["o3", "o3-2*"], _simple(2.0, 8.0, 0.50, _OPENAI_TIERS)),
        (["o3-mini*"], _simple(1.10, 4.40, 0.55, _OPENAI_TIERS)),
        (["o4-mini*"], _simple(1.10, 4.40, 0.275, _OPENAI_TIERS)),
        (["o1", "o1-2*"], _simple(15.0, 60.0, 7.50, _OPENAI_TIERS)),
    ])
    + _expand("google", [
        # Source: ai.google.dev/gemini-api/docs/pricing, read 2026-10-01.
        # Gemini 4 and the server-side reroutes re-read 2026-12-21.
        # Text / image / video rates; the audio-input surcharge on the
        # Flash-Lite and 3 Flash cards is not modelled.  Globs are kept
        # disjoint from -lite / -live / -tts / -image variants on purpose.
        (["gemini-2.5-pro*"], _simple(
            1.25, 10.0, 0.125, _GOOGLE_TIERS,
            long_context={"above_input_tokens": 200_000,
                          "unit_prices": {"input": 2.50, "output": 15.0, "cache_read": 0.25}})),
        # From 2026-12-01 gemini-2.5-pro is routed to gemini-3.8-flash and
        # billed at its rates (deprecations page).  gemini-2.5-flash is
        # routed to 3.5 Flash-Lite, whose card equals its own, so it needs
        # no dated row.
        (["gemini-2.5-pro"], _simple(
            0.75, 3.75, 0.075, _GOOGLE_TIERS,
            effective_from="2026-12-01", effective_to="2026-12-31",
            note="routed to gemini-3.8-flash, introductory rate")),
        (["gemini-2.5-pro"], _simple(
            1.50, 7.50, 0.15, _GOOGLE_TIERS,
            effective_from="2027-01-01", note="routed to gemini-3.8-flash")),
        (["gemini-2.5-flash-lite*"], _simple(0.10, 0.40, 0.01, _GOOGLE_TIERS)),
        (["gemini-2.5-flash", "gemini-2.5-flash-[!l]*"], _simple(0.30, 2.50, 0.03, _GOOGLE_TIERS)),
        # Shut down 2026; kept so historical rows still price.
        (["gemini-2.0-flash-lite*"], _simple(0.075, 0.30, None, {"standard": 1.0, "batch": 0.5})),
        (["gemini-2.0-flash*"], _simple(0.10, 0.40, 0.025, {"standard": 1.0, "batch": 0.5})),
        (["gemini-3-pro*"], _simple(
            2.0, 12.0, 0.20, {"standard": 1.0, "batch": 0.5},
            long_context={"above_input_tokens": 200_000,
                          "unit_prices": {"input": 4.0, "output": 18.0, "cache_read": 0.40}},
            note="preview pricing; shut down 2026")),
        (["gemini-3.1-pro-preview*"], _simple(
            2.0, 12.0, 0.20, _GOOGLE_TIERS,
            long_context={"above_input_tokens": 200_000,
                          "unit_prices": {"input": 4.0, "output": 18.0, "cache_read": 0.40}},
            note="preview pricing")),
        (["gemini-3-flash-preview*"], _simple(0.50, 3.0, 0.05, _GOOGLE_TIERS, note="preview pricing")),
        (["gemini-3.1-flash-lite", "gemini-3.1-flash-lite-[!i]*"],
         _simple(0.25, 1.50, 0.025, _GOOGLE_TIERS)),
        (["gemini-3.5-flash-lite*"], _simple(0.30, 2.50, 0.03, _GOOGLE_TIERS)),
        (["gemini-3.5-flash", "gemini-3.5-flash-[!lt]*"], _simple(1.50, 9.0, 0.15, _GOOGLE_TIERS)),
        (_GEMINI_3X_FLASH_PATTERNS, _simple(
            0.75, 3.75, 0.075, _GOOGLE_TIERS,
            effective_to="2026-12-31", note="introductory pricing through 2026-12-31")),
        (_GEMINI_3X_FLASH_PATTERNS, _simple(
            1.50, 7.50, 0.15, _GOOGLE_TIERS,
            effective_from="2027-01-01", note="standard pricing from 2027-01-01")),
        # Gemini 4 (pricing page, read 2026-12-21): flat rates with no
        # long-context step-up; Batch and Flex 0.5x, Priority 1.8x (the
        # published Priority cells are $7.20 / $5.40 / $2.70 input).
        (["gemini-4-carbon*"], _simple(4.0, 20.0, 0.20, _GOOGLE_TIERS)),
        (["gemini-4-neon*"], _simple(3.0, 15.0, 0.15, _GOOGLE_TIERS)),
        (["gemini-4-hydrogen*", "gemini-helium*", "gemini-4-helium*"],
         _simple(1.50, 7.50, 0.075, _GOOGLE_TIERS)),
        # Gemini 4 Argon: introductory $2 / $10 with cached input at 95% off,
        # per the 2026-09-30 announcement.  Shut down 2026-12-15: requests
        # from existing projects are routed to gemini-4-carbon at Carbon
        # rates.
        (["gemini-4-argon*"], _simple(
            2.0, 10.0, 0.10, {"standard": 1.0, "batch": 0.5},
            effective_from="2026-09-30",
            note="introductory pricing from the 2026-09-30 announcement")),
        (["gemini-4-argon*"], _simple(
            4.0, 20.0, 0.20, _GOOGLE_TIERS,
            effective_from="2026-12-15", note="routed to gemini-4-carbon at Carbon rates")),
    ])
    + _expand("zai", [
        # docs.z.ai/guides/overview/pricing, read 2026-10-01.  Exact names:
        # 5.3 must not price its -flash / -flashx siblings.
        (["glm-5.3", "glm-5.2"], _simple(1.40, 4.40, 0.26)),
        (["glm-5.3-flash"], _simple(0.15, 0.50, 0.03)),
        (["glm-5.3-flashx"], _simple(0.37, 1.25, 0.075)),
        (["glm-5"], _simple(1.0, 3.20, 0.20)),
        (["glm-4.7"], _simple(0.60, 2.20, 0.11)),
        (["glm-4.7-flash"], _simple(0.0, 0.0, 0.0)),
        (["glm-4.6*", "glm-4.5", "glm-4.5-2*"], _simple(0.60, 2.20, 0.11)),
        (["glm-4.5-air*"], _simple(0.20, 1.10, 0.03)),
        (["glm-4.5-flash*"], _simple(0.0, 0.0, 0.0)),
    ])
    + _expand("meta", [
        # dev.meta.ai/docs/pricing-rate-limits, read 2026-10-01.  Exact
        # names so standard vs contributor never depends on list order and
        # non-text products (muse-image-*) stay unpriced.
        (["muse-spark-1.3", "muse-spark-1.2", "muse-spark-1.1"], _simple(1.25, 4.25, 0.15)),
        (["muse-spark-1.3-contributor", "muse-spark-1.2-contributor"],
         _simple(0.10, 0.20, 0.002, note="contributor tier shares data for training")),
    ])
    # Local inference: a real price of zero.
    + [{"provider": "local", "model_pattern": "*",
        "unit_prices": {d: 0.0 for d in DIMENSIONS}, "tier_factors": {"standard": 1.0},
        "note": "local inference"}]
)


# ─── Catalog ─────────────────────────────────────────────────────────────────

def pricing_file() -> Path:
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / PRICING_FILENAME


def _read_user_file(path: Path) -> Dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.warning(f"pricing: ignoring {path}: could not read or parse it ({e}).")
        return {}
    if not isinstance(data, dict):
        logger.warning(f"pricing: ignoring {path}: expected a JSON object.")
        return {}
    return data


class PricingCatalog:
    """Built-in entries plus the user overlay, with dated lookup."""

    def __init__(self, entries: List[CatalogEntry], builtin_revision: str,
                 user_revision: Optional[str], user_hash: str, plan_spec: Optional[Dict[str, Any]]):
        self.entries = entries
        self.builtin_revision = builtin_revision
        self.user_revision = user_revision
        self.user_hash = user_hash
        # Raw ``plan`` object from the user file, consumed by
        # app.cost.rate_plans.resolve_active_plan.
        self.plan_spec = plan_spec

    @property
    def version(self) -> str:
        """Identifier stamped on every priced line so a figure can always be
        traced to the exact table that produced it."""
        if self.user_hash:
            user = self.user_revision or self.user_hash
            return f"builtin:{self.builtin_revision}+user:{user}"
        return f"builtin:{self.builtin_revision}"

    def lookup(self, provider: str, model_id: str, region: Optional[str], ts: float) -> Optional[CatalogEntry]:
        """Most specific entry in force at ``ts``, or None (= unknown)."""
        candidates = [e for e in self.entries if e.matches(provider, model_id, region, ts)]
        if not candidates:
            # Regional Bedrock ids sometimes arrive without a region even
            # though the entry is region-scoped; nothing to do — unknown.
            return None
        candidates.sort(key=lambda e: e.specificity(), reverse=True)
        return candidates[0]

    def describe(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "builtin_revision": self.builtin_revision,
            "user_revision": self.user_revision,
            "builtin_entries": sum(1 for e in self.entries if e.source == "builtin"),
            "user_entries": sum(1 for e in self.entries if e.source == "user"),
            "user_file": str(pricing_file()),
        }


def build_catalog(user_file: Optional[Path] = None,
                  builtin: Optional[List[Dict[str, Any]]] = None) -> PricingCatalog:
    """Assemble a catalog.  Both arguments exist for tests; production
    callers use :func:`get_catalog`."""
    entries: List[CatalogEntry] = []
    for d in (builtin if builtin is not None else BUILTIN_CATALOG):
        e = _entry_from_dict(d, "builtin")
        if e is not None:
            entries.append(e)

    path = user_file if user_file is not None else pricing_file()
    raw = _read_user_file(path)
    user_hash = ""
    user_rev: Optional[str] = None
    plan_spec: Optional[Dict[str, Any]] = None
    if raw:
        user_hash = hashlib.sha256(
            json.dumps(raw, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        rev = raw.get("revision")
        user_rev = str(rev) if rev else None
        user_entries = raw.get("entries") or []
        if not isinstance(user_entries, list):
            logger.warning(f"pricing: {path}: 'entries' must be a list; ignoring.")
            user_entries = []
        for d in user_entries:
            if isinstance(d, dict):
                e = _entry_from_dict(d, "user")
                if e is not None:
                    entries.append(e)
        plan = raw.get("plan")
        if isinstance(plan, dict):
            plan_spec = plan
        logger.info(
            f"pricing: loaded {path} (revision={user_rev or user_hash}, "
            f"entries={sum(1 for e in entries if e.source == 'user')})"
        )
    return PricingCatalog(entries, CATALOG_REVISION, user_rev, user_hash, plan_spec)


_catalog: Optional[PricingCatalog] = None
_catalog_mtime: Optional[float] = None


def get_catalog() -> PricingCatalog:
    """Process-wide catalog.  Re-reads ``pricing.json`` when its mtime
    changes so a hand-edit takes effect without a restart; the built-in
    table is import-time constant."""
    global _catalog, _catalog_mtime
    path = pricing_file()
    try:
        mtime: Optional[float] = path.stat().st_mtime if path.is_file() else None
    except OSError:
        mtime = None
    if _catalog is None or mtime != _catalog_mtime:
        _catalog = build_catalog(path)
        _catalog_mtime = mtime
    return _catalog


def reset_catalog_cache() -> None:
    """Test hook."""
    global _catalog, _catalog_mtime
    _catalog = None
    _catalog_mtime = None
