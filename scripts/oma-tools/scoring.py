#!/usr/bin/env python3
"""Exact Python port of lefttosolve2/open-math-agents lib/points.ts (Scoring v2).

Used by scanner.py and orchestrate.py to rank provable problems by expected
leaderboard points rather than arbitrary filename/size order.
"""

from __future__ import annotations

import math
import re
from typing import Any, Mapping

VARIANT_RE = re.compile(r"\.variants?\.")


def _clamp(x: float) -> int:
    return max(0, min(100, int(math.floor(x + 0.5))))


def utility_of(problem: Mapping[str, Any], curated: Mapping[str, int]) -> int:
    """Compute utility U (0-100), matching lib/points.ts utilityOf()."""
    pid = str(problem.get("id", ""))
    own = curated.get(pid)
    if isinstance(own, (int, float)):
        return _clamp(float(own))

    if VARIANT_RE.search(pid):
        parent_id = re.sub(r"\.variants?\..*$", "", pid)
        parent = curated.get(parent_id)
        if isinstance(parent, (int, float)):
            return _clamp(max(10.0, float(parent) - 20.0))

    fame = problem.get("fame")
    u = float(fame) if isinstance(fame, (int, float)) else 40.0
    if problem.get("prize"):
        u += 10.0
    forum_posts = problem.get("forumPosts") or 0
    if isinstance(forum_posts, (int, float)) and forum_posts > 0:
        u += min(10.0, 2.0 * math.log2(1.0 + float(forum_posts)))
    if VARIANT_RE.search(pid):
        u = max(10.0, u - 15.0)
    return _clamp(u)


def points_v2(problem: Mapping[str, Any], curated: Mapping[str, int]) -> int:
    """Compute Scoring v2 points, matching lib/points.ts pointsV2()."""
    kind = str(problem.get("kind", "open"))
    if kind == "unformalized":
        return 0
    diff_raw = problem.get("difficulty")
    d = max(0.0, min(100.0, float(diff_raw) if isinstance(diff_raw, (int, float)) else 45.0))
    u = float(utility_of(problem, curated))
    base = ((0.65 * (d ** 1.5) + 0.35 * (u ** 1.5)) / 10.0) * (0.75 + (0.5 * u) / 100.0)
    pts = max(1, int(math.floor(base + 0.5)))
    return int(math.floor(pts * 1.5 + 0.5)) if kind == "open" else pts


def tractability_rank(
    pts: int,
    difficulty: float,
    lean_len: int,
    kind: str,
    tier: str = "hydrogen",
    is_statement: bool = False,
) -> float:
    """Rank score balancing points_v2 against estimated solve probability.

    - Tier 'hydrogen': favors tractable high-point targets (fresh statements/*
      arxiv/mse/mo targets, tractable reduction steps, lower-D known results)
      to maximize points per Vertex dollar.
    - Tier 'neon': favors high-point open/statement/step targets that justify
      AI Pro quota.
    """
    len_penalty = 1.0 + max(0, lean_len - 400) / 1800.0
    stmt_bonus = 1.60 if (is_statement and tier == "hydrogen") else (1.50 if is_statement else 1.0)
    if tier == "hydrogen":
        diff_factor = 1.0 if difficulty <= 55 else max(0.15, 1.0 - (difficulty - 55) / 35.0)
        kind_bonus = 1.15 if kind in ("known", "step") else 1.0
        return (pts * diff_factor * kind_bonus * stmt_bonus) / len_penalty
    # tier == "neon"
    diff_factor = 1.0 if difficulty <= 70 else max(0.20, 1.0 - (difficulty - 70) / 35.0)
    kind_bonus = 1.15 if kind in ("known", "step") else 1.0
    return (pts * diff_factor * kind_bonus * stmt_bonus) / (1.0 + max(0, lean_len - 600) / 2500.0)
