"""Tests for delivered-batch label editions (换签) and old-ticket lookup (查件)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import RelabelError, Store

PAIRS = [("G-001", "S-001"), ("G-002", "S-002"), ("G-003", "S-003")]


def deliver_batch(store: Store, pairs=PAIRS) -> tuple[str, str]:
    """Drive the original trial workflow all the way to a delivery."""
    batch = store.create_batch([(lid, body) for lid, body in pairs])
    batch_id = batch["batch_id"]
    for _ in range(12):
        state = store.get_batch(batch_id)
        if state["delivery"] is not None:
            return batch_id, state["delivery"]["delivery_id"]
        order = state["trial_order"]
        assert order is not None
        for pair in order["pairs"]:
            if pair["result"] is None:
                store.report(order["order_id"], pair["lid_id"], pair["body_id"], "pass")
        store.claim(order["order_id"])
    raise AssertionError("workflow did not reach delivery")


def sheet_v2_scrambled() -> list[tuple[str, str, str]]:
    """v2: swap G-001/G-002 lid labels and S-001/S-003 body labels."""
    return [
        ("lid", "G-001", "G-002"),
        ("lid", "G-002", "G-001"),
        ("lid", "G-003", "G-003"),
        ("body", "S-001", "S-003"),
        ("body", "S-002", "S-002"),
        ("body", "S-003", "S-001"),
    ]


@pytest.fixture
def store() -> Store:
    s = Store(":memory:")
    yield s
    s.close()


# ----------------------------------------------------------------- first edition

def test_v1_booklet_is_seeded_from_delivery_numbers(store: Store):
    _, delivery_id = deliver_batch(store)
    versions = store.list_label_versions(delivery_id)
    assert len(versions) == 1
    assert versions[0]["version_no"] == 1
    assert versions[0]["source"] == "initial"
    assert versions[0]["kit_count"] == 3

    v1 = store.get_label_version(delivery_id=delivery_id, version_no=1)
    assert [
        (k["original_lid_no"], k["original_body_no"], k["lid_label_no"], k["body_label_no"])
        for k in v1["kits"]
    ] == [
        ("G-001", "S-001", "G-001", "S-001"),
        ("G-002", "S-002", "G-002", "S-002"),
        ("G-003", "S-003", "G-003", "S-003"),
    ]
    # version_code is globally resolvable
    again = store.get_label_version(version_code=v1["version_code"])
    assert again["version_id"] == v1["version_id"]


def test_initial_version_is_backfilled_when_reopening_file_db(tmp_path):
    db_path = tmp_path / "pairs.db"
    first = Store(db_path)
    _, delivery_id = deliver_batch(first, pairs=[("L1", "B1")])
    first.close()

    second = Store(db_path)
    try:
        versions = second.list_label_versions(delivery_id)
        assert len(versions) == 1
        assert versions[0]["version_no"] == 1
        second.close()

        third = Store(db_path)
        try:
            assert len(third.list_label_versions(delivery_id)) == 1
        finally:
            third.close()
    finally:
        # second may already be closed above on success path; close defensively
        try:
            second.close()
        except Exception:
            pass


# ----------------------------------------------------------------- relabel rules

def test_full_sheet_relabel_issues_v2_with_mapped_kits(store: Store):
    _, delivery_id = deliver_batch(store)
    v2 = store.create_relabel(delivery_id, sheet_v2_scrambled(), operator="li", note="退件")
    assert v2["version_no"] == 2
    assert v2["source"] == "relabel"
    assert v2["operator"] == "li"
    by_original = {
        (k["original_lid_no"], k["original_body_no"]): k for k in v2["kits"]
    }
    assert (by_original[("G-001", "S-001")]["lid_label_no"],
            by_original[("G-001", "S-001")]["body_label_no"]) == ("G-002", "S-003")
    assert (by_original[("G-002", "S-002")]["lid_label_no"],
            by_original[("G-002", "S-002")]["body_label_no"]) == ("G-001", "S-002")
    assert (by_original[("G-003", "S-003")]["lid_label_no"],
            by_original[("G-003", "S-003")]["body_label_no"]) == ("G-003", "S-001")
    assert [v["version_no"] for v in store.list_label_versions(delivery_id)] == [1, 2]


def test_duplicate_lid_labels_roll_back_entire_batch(store: Store):
    _, delivery_id = deliver_batch(store)
    bad = [
        ("lid", "G-001", "DUP"),
        ("lid", "G-002", "DUP"),
        ("lid", "G-003", "G-003"),
        ("body", "S-001", "S-001"),
        ("body", "S-002", "S-002"),
        ("body", "S-003", "S-003"),
    ]
    with pytest.raises(RelabelError) as exc_info:
        store.create_relabel(delivery_id, bad)
    codes = [e["code"] for e in exc_info.value.errors]
    assert "duplicate_label" in codes
    dup_error = next(e for e in exc_info.value.errors if e["code"] == "duplicate_label")
    assert dup_error["piece_kind"] == "lid"
    assert set(dup_error["original_nos"]) == {"G-001", "G-002"}

    # Nothing was persisted: only v1 remains and it is still the latest booklet.
    assert [v["version_no"] for v in store.list_label_versions(delivery_id)] == [1]
    latest = store.get_delivery(delivery_id)["latest_label_version"]
    assert latest["version_no"] == 1


def test_duplicate_body_labels_are_checked_separately(store: Store):
    _, delivery_id = deliver_batch(store)
    bad = [
        ("lid", "G-001", "G-001"),
        ("lid", "G-002", "G-002"),
        ("lid", "G-003", "G-003"),
        ("body", "S-001", "DUP-S"),
        ("body", "S-002", "DUP-S"),
        ("body", "S-003", "S-003"),
    ]
    with pytest.raises(RelabelError) as exc_info:
        store.create_relabel(delivery_id, bad)
    body_dups = [
        e for e in exc_info.value.errors
        if e["code"] == "duplicate_label" and e["piece_kind"] == "body"
    ]
    assert len(body_dups) == 1
    assert [v["version_no"] for v in store.list_label_versions(delivery_id)] == [1]


def test_same_label_number_across_kinds_is_allowed(store: Store):
    _, delivery_id = deliver_batch(store, pairs=[("L1", "B1")])
    # A lid label and a body label may share the same string: checks are per kind.
    v2 = store.create_relabel(
        delivery_id,
        [("lid", "L1", "SAME-NO"), ("body", "B1", "SAME-NO")],
    )
    kit = v2["kits"][0]
    assert kit["lid_label_no"] == "SAME-NO"
    assert kit["body_label_no"] == "SAME-NO"
    assert v2["version_no"] == 2


def test_missing_unknown_and_duplicate_originals_are_rejected(store: Store):
    _, delivery_id = deliver_batch(store, pairs=[("L1", "B1"), ("L2", "B2")])

    missing = [
        ("lid", "L1", "X1"),  # L2 lid missing
        ("body", "B1", "Y1"),
        ("body", "B2", "Y2"),
    ]
    with pytest.raises(RelabelError) as exc:
        store.create_relabel(delivery_id, missing)
    assert "missing_original" in {e["code"] for e in exc.value.errors}

    unknown = [
        ("lid", "L1", "X1"),
        ("lid", "L2", "X2"),
        ("lid", "L9", "X9"),  # not part of the delivery
        ("body", "B1", "Y1"),
        ("body", "B2", "Y2"),
    ]
    with pytest.raises(RelabelError) as exc:
        store.create_relabel(delivery_id, unknown)
    assert "unknown_original" in {e["code"] for e in exc.value.errors}

    dup_original = [
        ("lid", "L1", "X1"),
        ("lid", "L1", "X2"),  # same original twice
        ("lid", "L2", "X2"),
        ("body", "B1", "Y1"),
        ("body", "B2", "Y2"),
    ]
    with pytest.raises(RelabelError) as exc:
        store.create_relabel(delivery_id, dup_original)
    assert "duplicate_original" in {e["code"] for e in exc.value.errors}
    assert [v["version_no"] for v in store.list_label_versions(delivery_id)] == [1]


def test_relabel_unknown_delivery_is_key_error(store: Store):
    with pytest.raises(KeyError):
        store.create_relabel("delivery_nope", [("lid", "L1", "X")])


# ----------------------------------------------------------------- swap endpoint logic

def test_swap_exchanges_current_labels_between_same_kind_pieces(store: Store):
    _, delivery_id = deliver_batch(store)
    store.create_relabel(delivery_id, sheet_v2_scrambled())
    # v2 lid labels by original: G-001->G-002, G-002->G-001, G-003->G-003.
    v3 = store.swap_piece_labels(delivery_id, "lid", "G-001", "G-003")
    assert v3["version_no"] == 3
    assert v3["source"] == "swap"
    lid_labels = {k["original_lid_no"]: k["lid_label_no"] for k in v3["kits"]}
    assert lid_labels == {"G-001": "G-003", "G-002": "G-001", "G-003": "G-002"}


def test_swap_same_piece_and_unknown_piece_rejected(store: Store):
    _, delivery_id = deliver_batch(store)
    with pytest.raises(RelabelError):
        store.swap_piece_labels(delivery_id, "lid", "G-001", "G-001")
    with pytest.raises(KeyError):
        store.swap_piece_labels(delivery_id, "body", "S-001", "S-999")
    with pytest.raises(RelabelError):
        store.swap_piece_labels(delivery_id, "wrong-kind", "G-001", "G-002")


# ----------------------------------------------------------------- lookup

def test_lookup_unique_returns_original_numbers_and_current_labels(store: Store):
    _, delivery_id = deliver_batch(store)
    store.create_relabel(delivery_id, sheet_v2_scrambled())

    result = store.lookup_kits("G-001", "S-001")
    assert result["found"] is True
    assert result["outcome"] == "unique"
    assert result["match_count"] == 1
    assert result["kit"]["original_lid_no"] == "G-001"
    assert result["kit"]["original_body_no"] == "S-001"
    assert result["kit"]["current_labels"]["version_no"] == 2
    assert result["kit"]["current_labels"]["lid_label_no"] == "G-002"
    assert result["kit"]["current_labels"]["body_label_no"] == "S-003"
    assert "查" in result["message"]


def test_lookup_only_matches_pair_within_same_edition_row(store: Store):
    _, delivery_id = deliver_batch(store)
    store.create_relabel(delivery_id, sheet_v2_scrambled())
    # v2 has (G-001, S-002) on kit K2 -> matches the original K2.
    hit = store.lookup_kits("G-001", "S-002")
    assert hit["outcome"] == "unique"
    assert hit["kit"]["original_lid_no"] == "G-002"
    assert hit["kit"]["original_body_no"] == "S-002"

    # G-001 and S-003 both exist as labels in v2 but never on the same row
    # ((G-002,S-003) is K1).  Across all editions they are never paired.
    miss = store.lookup_kits("G-001", "S-003")
    assert miss["outcome"] == "none"
    assert miss["found"] is False
    assert "查无此套" in miss["message"]


def test_lookup_version_scoped_and_code_scoped(store: Store):
    _, delivery_id = deliver_batch(store)
    v2 = store.create_relabel(delivery_id, sheet_v2_scrambled())

    v1_hit = store.lookup_kits("G-001", "S-001", version_no=1)
    assert v1_hit["outcome"] == "unique"
    assert v1_hit["matches"][0]["matched_version"]["version_no"] == 1

    v2_miss = store.lookup_kits("G-001", "S-001", version_no=2)
    assert v2_miss["outcome"] == "none"
    assert "查无此套" in v2_miss["message"]

    code_hit = store.lookup_kits("G-002", "S-003", version_code=v2["version_code"])
    assert code_hit["outcome"] == "unique"
    assert code_hit["matches"][0]["matched_version"]["version_code"] == v2["version_code"]


def test_lookup_multiple_editions_lists_sets_and_versions(store: Store):
    _, delivery_id = deliver_batch(store)
    store.create_relabel(delivery_id, sheet_v2_scrambled())
    v3_sheet = [
        ("lid", "G-001", "G-002"),
        ("lid", "G-002", "G-001"),
        ("lid", "G-003", "G-003"),
        ("body", "S-001", "S-002"),
        ("body", "S-002", "S-001"),
        ("body", "S-003", "S-003"),
    ]
    store.create_relabel(delivery_id, v3_sheet)

    result = store.lookup_kits("G-001", "S-001")
    assert result["outcome"] == "multiple"
    assert result["match_count"] == 2
    listed = {
        (m["original_lid_no"], m["original_body_no"], m["matched_version"]["version_no"])
        for m in result["matches"]
    }
    assert listed == {("G-001", "S-001", 1), ("G-002", "S-002", 3)}
    # Every match carries the current labels of its original kit.
    for match in result["matches"]:
        assert match["current_labels"]["version_no"] == 3


def test_lookup_across_two_deliveries(store: Store):
    _, d1 = deliver_batch(store, pairs=[("A1", "a1")])
    _, d2 = deliver_batch(store, pairs=[("B1", "b1")])
    # Same ticket numbers exist as v1 labels in both delivery notes.
    result = store.lookup_kits("A1", "a1")
    assert result["outcome"] == "unique"
    assert result["matches"][0]["delivery_id"] == d1
    assert store.lookup_kits("A1", "a1", delivery_id=d2)["outcome"] == "none"
    global_multi = store.lookup_kits("B1", "b1")
    assert global_multi["matches"][0]["delivery_id"] == d2


# ----------------------------------------------------------------- HTTP API

@pytest.fixture
def client(tmp_path):
    app = create_app(str(tmp_path / "api.db"))
    with TestClient(app) as test_client:
        yield test_client


def deliver_via_api(client: TestClient) -> tuple[str, str]:
    response = client.post(
        "/batches",
        json={"pairs": [{"lid_id": lid, "body_id": body} for lid, body in PAIRS]},
    )
    assert response.status_code == 201, response.text
    batch_id = response.json()["batch_id"]
    for _ in range(12):
        state = client.get(f"/batches/{batch_id}").json()
        if state["delivery"] is not None:
            return batch_id, state["delivery"]["delivery_id"]
        order = state["trial_order"]
        for pair in order["pairs"]:
            if pair["result"] is None:
                report = client.post(
                    f"/trial-orders/{order['order_id']}/report",
                    json={
                        "lid_id": pair["lid_id"],
                        "body_id": pair["body_id"],
                        "result": "pass",
                    },
                )
                assert report.status_code == 200, report.text
        claimed = client.post(f"/trial-orders/{order['order_id']}/claim")
        assert claimed.status_code == 200, claimed.text
    raise AssertionError("API workflow did not deliver")


def test_docs_and_openapi_expose_new_routes(client: TestClient):
    docs = client.get("/docs")
    assert docs.status_code == 200
    schema = client.get("/openapi.json").json()
    for path in [
        "/lookup",
        "/kits/lookup",
        "/deliveries",
        "/deliveries/{delivery_id}",
        "/deliveries/{delivery_id}/label-versions",
        "/deliveries/{delivery_id}/label-versions/{version_no}",
        "/deliveries/{delivery_id}/relabel",
        "/deliveries/{delivery_id}/swap-labels",
        "/label-versions/{version_code}",
        "/batches/{batch_id}/label-versions",
        "/batches/{batch_id}/relabel",
    ]:
        assert path in schema["paths"], path


def test_api_relabel_duplicate_returns_409_and_rolls_back(client: TestClient):
    _, delivery_id = deliver_via_api(client)
    bad = {
        "operator": "w",
        "assignments": [
            {"piece_kind": "lid", "original_no": "G-001", "label_no": "DUP"},
            {"piece_kind": "lid", "original_no": "G-002", "label_no": "DUP"},
            {"piece_kind": "lid", "original_no": "G-003", "label_no": "G-003"},
            {"piece_kind": "body", "original_no": "S-001", "label_no": "S-001"},
            {"piece_kind": "body", "original_no": "S-002", "label_no": "S-002"},
            {"piece_kind": "body", "original_no": "S-003", "label_no": "S-003"},
        ],
    }
    response = client.post(f"/deliveries/{delivery_id}/label-versions", json=bad)
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["rollback"] is True
    assert any(e["code"] == "duplicate_label" for e in detail["errors"])

    versions = client.get(f"/deliveries/{delivery_id}/label-versions").json()
    assert [v["version_no"] for v in versions] == [1]


def test_api_full_relabel_reprint_and_lookup(client: TestClient):
    batch_id, delivery_id = deliver_via_api(client)

    response = client.post(
        f"/deliveries/{delivery_id}/label-versions",
        json={"assignments": [
            {"piece_kind": k, "original_no": o, "label_no": l}
            for k, o, l in sheet_v2_scrambled()
        ]},
    )
    assert response.status_code == 201, response.text
    v2 = response.json()
    assert v2["version_no"] == 2

    reprint = client.get(f"/deliveries/{delivery_id}/label-versions/2")
    assert reprint.status_code == 200
    assert len(reprint.json()["kits"]) == 3

    by_code = client.get(f"/label-versions/{v2['version_code']}")
    assert by_code.status_code == 200
    assert by_code.json()["version_id"] == v2["version_id"]

    lookup = client.get("/lookup", params={"lid_no": "G-001", "body_no": "S-001"})
    assert lookup.status_code == 200
    data = lookup.json()
    assert data["outcome"] == "unique"
    assert data["kit"]["original_lid_no"] == "G-001"
    assert data["kit"]["current_labels"]["lid_label_no"] == "G-002"

    alias = client.get("/kits/lookup", params={"lid_no": "G-001", "body_no": "S-001"})
    assert alias.status_code == 200
    assert alias.json()["outcome"] == "unique"

    # Batch-scoped alias for reprinting the first edition.
    batch_v1 = client.get(f"/batches/{batch_id}/label-versions/1")
    assert batch_v1.status_code == 200
    assert batch_v1.json()["version_no"] == 1

    # The /relabel action alias reaches the same handler and issues v3.
    relabel_alias = client.post(
        f"/deliveries/{delivery_id}/relabel",
        json={"assignments": [
            {"piece_kind": k, "original_no": o, "label_no": l}
            for k, o, l in sheet_v2_scrambled()
        ]},
    )
    assert relabel_alias.status_code == 201, relabel_alias.text
    assert relabel_alias.json()["version_no"] == 3

    batch_relabel_alias = client.post(
        f"/batches/{batch_id}/relabel",
        json={"assignments": [
            {"piece_kind": "lid", "original_no": "G-001", "label_no": "G-001"},
            {"piece_kind": "lid", "original_no": "G-002", "label_no": "G-002"},
            {"piece_kind": "lid", "original_no": "G-003", "label_no": "G-003"},
            {"piece_kind": "body", "original_no": "S-001", "label_no": "S-001"},
            {"piece_kind": "body", "original_no": "S-002", "label_no": "S-002"},
            {"piece_kind": "body", "original_no": "S-003", "label_no": "S-003"},
        ]},
    )
    assert batch_relabel_alias.status_code == 201, batch_relabel_alias.text
    assert batch_relabel_alias.json()["version_no"] == 4


def test_api_swap_endpoint(client: TestClient):
    _, delivery_id = deliver_via_api(client)
    response = client.post(
        f"/deliveries/{delivery_id}/swap-labels",
        json={"piece_kind": "body", "original_no_a": "S-001", "original_no_b": "S-003"},
    )
    assert response.status_code == 201, response.text
    v2 = response.json()
    assert v2["version_no"] == 2 and v2["source"] == "swap"
    body_labels = {k["original_body_no"]: k["body_label_no"] for k in v2["kits"]}
    assert body_labels == {"S-001": "S-003", "S-002": "S-002", "S-003": "S-001"}


def test_api_lookup_none_and_validation_errors(client: TestClient):
    deliver_via_api(client)
    miss = client.get("/lookup", params={"lid_no": "X", "body_no": "Y"})
    assert miss.status_code == 200
    assert miss.json()["found"] is False
    assert "查无此套" in miss.json()["message"]

    assert client.get("/lookup", params={"lid_no": "G-001"}).status_code == 422
    bad_kind = client.post(
        "/deliveries/delivery_x/label-versions",
        json={"assignments": [{"piece_kind": "crown", "original_no": "L1", "label_no": "X"}]},
    )
    assert bad_kind.status_code == 422
    empty_sheet = client.post(
        "/deliveries/delivery_x/label-versions", json={"assignments": []}
    )
    assert empty_sheet.status_code == 422


def test_api_404s_and_legacy_batch_query(client: TestClient):
    batch_id, delivery_id = deliver_via_api(client)
    assert client.get("/deliveries/delivery_nope").status_code == 404
    assert client.get(f"/deliveries/{delivery_id}/label-versions/99").status_code == 404
    unknown_relabel = client.post(
        "/deliveries/delivery_nope/label-versions",
        json={"assignments": [
            {"piece_kind": "lid", "original_no": "G-001", "label_no": "X"}
        ]},
    )
    assert unknown_relabel.status_code == 404
    assert client.post(
        "/deliveries/delivery_nope/swap-labels",
        json={"piece_kind": "lid", "original_no_a": "G-001", "original_no_b": "G-002"},
    ).status_code == 404
    # A batch that exists but has no delivery yet resolves to 404 on alias routes.
    fresh = client.post(
        "/batches",
        json={"pairs": [{"lid_id": "Z1", "body_id": "z1"}]},
    ).json()
    assert client.get(f"/batches/{fresh['batch_id']}/label-versions/1").status_code == 404

    # Existing delivery order still queried by the original numbers.
    batch = client.get(f"/batches/{batch_id}")
    assert batch.status_code == 200
    pairs = {(p["lid_id"], p["body_id"]) for p in batch.json()["delivery"]["pairs"]}
    assert pairs == set(PAIRS)

    deliveries = client.get("/deliveries").json()
    assert any(d["delivery_id"] == delivery_id and d["label_version_count"] == 1 for d in deliveries)
