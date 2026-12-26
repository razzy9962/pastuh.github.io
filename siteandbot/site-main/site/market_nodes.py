"""Placement helper for spreading market data over several Neon databases.

A symbol (or cache key) is pinned to one database for good: the pin is stored in the
terminal_market_locator table on the primary DB. Adding a database only changes where
*new* keys go, so existing history is never hidden or moved.
"""
from __future__ import annotations


def pick_new_node(counts: dict[str, int], candidates: list[str]) -> str:
    """Return the candidate that currently holds the fewest pinned keys (ties: earlier candidate wins)."""
    if not candidates:
        raise ValueError('no candidate nodes')
    best = candidates[0]
    for label in candidates[1:]:
        if int(counts.get(label, 0)) < int(counts.get(best, 0)):
            best = label
    return best
