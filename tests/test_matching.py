"""Unit tests for the matching core."""

from __future__ import annotations

import itertools
import random

import pytest

from app.matching import assert_valid_matching, matching_size, maximum_matching


def brute_force_size(edges, lids, bodies):
    best = 0
    for k in range(min(len(lids), len(bodies)) + 1):
        for lid_subset in itertools.combinations(lids, k):
            for body_subset in itertools.combinations(bodies, k):
                for permuted in itertools.permutations(body_subset):
                    if all((l, b) in edges for l, b in zip(lid_subset, permuted)):
                        best = max(best, k)
    return best


def test_empty_graph():
    assert maximum_matching([]) == []
    assert matching_size([]) == 0


def test_simple_chain():
    edges = [("l1", "b1"), ("l2", "b1"), ("l2", "b2")]
    assert matching_size(edges) == 2
    pairs = maximum_matching(edges)
    assert_valid_matching(pairs)


def test_matching_uses_each_endpoint_once():
    # 3 lids and 3 bodies: a size-3 matching exists; the result must still use
    # every endpoint at most once.  (The archived fixture only declared b1/b2,
    # making the asserted size 3 impossible for a bipartite matching.)
    edges = [
        ("l1", "b1"), ("l1", "b2"),
        ("l2", "b1"), ("l2", "b2"),
        ("l3", "b2"), ("l3", "b3"),
    ]
    pairs = maximum_matching(edges)
    assert len(pairs) == 3
    assert_valid_matching(pairs)


def test_priority_changes_choice_not_size():
    edges = [("l1", "b1"), ("l1", "b2"), ("l2", "b1")]
    assert matching_size(edges) == 2
    by_body_first = maximum_matching(edges, priority=lambda e: (e[1], e[0]))
    assert len(by_body_first) == 2
    assert_valid_matching(by_body_first)


@pytest.mark.parametrize("seed", range(60))
def test_matches_brute_force_on_random_graphs(seed):
    rng = random.Random(seed)
    lids = [f"l{i}" for i in range(rng.randint(1, 4))]
    bodies = [f"b{i}" for i in range(rng.randint(1, 4))]
    edges = [
        (lid, body)
        for lid in lids
        for body in bodies
        if rng.random() < 0.45
    ]
    expected = brute_force_size(set(edges), lids, bodies)
    pairs = maximum_matching(edges)
    assert len(pairs) == expected
    assert_valid_matching(pairs)
