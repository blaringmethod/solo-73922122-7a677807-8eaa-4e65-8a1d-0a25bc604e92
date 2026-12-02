"""Bipartite maximum-matching helpers for lid/body pairing.

A "pair" is ``(lid_id, body_id)``.  Every candidate pair is an edge in a
bipartite graph; a matching is a set of edges that shares no lid and no body.
"""

from __future__ import annotations

from collections import deque
from typing import Callable, Iterable, Sequence

Pair = tuple[str, str]
Priority = Callable[[Pair], tuple]


def maximum_matching(
    edges: Iterable[Pair], priority: Priority | None = None
) -> list[Pair]:
    """Return one maximum-cardinality matching of the given edges.

    Kuhn's augmenting-path algorithm, with each augmenting-path search done
    by BFS over an explicit queue (no recursion, so large batches cannot hit
    the Python recursion limit).  Edges are explored in ``priority(edge)``
    order, defaulting to ``(lid_id, body_id)``; matching order therefore
    determines *which* of several maximum matchings is returned, never its
    size.

    The returned list is sorted by ``(lid_id, body_id)``.
    """
    edge_set = {(str(lid), str(body)) for lid, body in edges}
    if not edge_set:
        return []

    order = priority if priority is not None else (lambda e: e)
    lids: list[str] = sorted({lid for lid, _ in edge_set})
    adjacency: dict[str, list[str]] = {lid: [] for lid in lids}
    for edge in sorted(edge_set, key=order):
        adjacency[edge[0]].append(edge[1])

    pair_u: dict[str, str] = {}  # lid  -> body
    pair_v: dict[str, str] = {}  # body -> lid

    def try_augment(root: str) -> bool:
        prev: dict[str, str] = {}  # body -> lid that first reached it
        seen_bodies: set[str] = set()
        seen_lids: set[str] = {root}
        queue: deque[str] = deque([root])

        while queue:
            lid = queue.popleft()
            for body in adjacency[lid]:
                if body in seen_bodies:
                    continue
                seen_bodies.add(body)
                prev[body] = lid
                if body not in pair_v:
                    # Free body found: walk backwards re-linking the path.
                    # ``lid`` becomes matched to ``body``; the body it was
                    # matched to before (if any) is freed and re-matched to
                    # the lid that reached it, and so on up to the root.
                    current_body = body
                    while True:
                        current_lid = prev[current_body]
                        old_body = pair_u.get(current_lid)
                        pair_v[current_body] = current_lid
                        pair_u[current_lid] = current_body
                        if current_lid == root:
                            return True
                        assert old_body is not None
                        current_body = old_body
                else:
                    matched_lid = pair_v[body]
                    if matched_lid not in seen_lids:
                        seen_lids.add(matched_lid)
                        queue.append(matched_lid)
        return False

    for lid in lids:
        if lid in pair_u:
            continue
        try_augment(lid)

    return sorted((lid, body) for lid, body in pair_u.items())


def matching_size(edges: Iterable[Pair]) -> int:
    return len(maximum_matching(edges))


def assert_valid_matching(pairs: Sequence[Pair]) -> None:
    """Raise if a proposed set reuses a lid or a body."""
    lids = [lid for lid, _ in pairs]
    bodies = [body for _, body in pairs]
    if len(set(lids)) != len(lids) or len(set(bodies)) != len(bodies):
        raise ValueError("matching reuses a lid or a body")
