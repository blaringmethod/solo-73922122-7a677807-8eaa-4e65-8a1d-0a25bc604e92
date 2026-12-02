"""SQLite persistence and the pairing workflow.

Only three pieces of state really matter:

* the candidate pairs accepted for a batch (the bipartite graph),
* the actual trial result (pass/fail) recorded for pairs that were tried,
* the kit/order history, kept for auditability and idempotent re-reports.

The workflow logic itself lives in :meth:`Store._advance`, which is the single
place that decides between "issue a trial order" and "deliver a kit".
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .matching import Pair, assert_valid_matching, maximum_matching, matching_size

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id   TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'delivered')),
    max_possible_kits INTEGER,
    delivered_kits    INTEGER
);

CREATE TABLE IF NOT EXISTS candidates (
    batch_id TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    lid_id   TEXT NOT NULL,
    body_id  TEXT NOT NULL,
    UNIQUE (batch_id, lid_id, body_id)
);

CREATE TABLE IF NOT EXISTS trial_orders (
    order_id  TEXT PRIMARY KEY,
    batch_id  TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    seq       INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    status    TEXT NOT NULL DEFAULT 'open'
              CHECK (status IN ('open', 'complete', 'consumed')),
    max_kits_at_issue     INTEGER NOT NULL,
    achieved_kits_at_issue INTEGER NOT NULL,
    rationale TEXT NOT NULL,
    UNIQUE (batch_id, seq)
);

CREATE TABLE IF NOT EXISTS trial_pairs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES trial_orders(order_id) ON DELETE CASCADE,
    lid_id      TEXT NOT NULL,
    body_id     TEXT NOT NULL,
    result      TEXT CHECK (result IN ('pass', 'fail')),
    reported_at TEXT,
    UNIQUE (order_id, lid_id, body_id)
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    batch_id    TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL,
    size        INTEGER NOT NULL,
    max_kits_possible_at_delivery INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS delivered_pairs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id) ON DELETE CASCADE,
    lid_id      TEXT NOT NULL,
    body_id     TEXT NOT NULL,
    UNIQUE (delivery_id, lid_id, body_id)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class Store:
    """A tiny, lock-serialised SQLite-backed store.

    A single connection is kept for the process.  Uvicorn is run with one
    worker (see Dockerfile), and all write paths take ``BEGIN IMMEDIATE``
    under a process lock, so state transitions cannot interleave.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    # ------------------------------------------------------------------ batch

    def create_batch(self, candidates: Iterable[Pair]) -> dict:
        unique_pairs = sorted({(str(lid), str(body)) for lid, body in candidates})
        batch_id = _new_id("batch")
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO batches (batch_id, created_at, status) VALUES (?, ?, 'open')",
                (batch_id, utc_now()),
            )
            conn.executemany(
                "INSERT INTO candidates (batch_id, lid_id, body_id) VALUES (?, ?, ?)",
                [(batch_id, lid, body) for lid, body in unique_pairs],
            )
            return self._advance(conn, batch_id, include_candidates=True)

    def get_batch(self, batch_id: str) -> dict:
        with self._read() as conn:
            if not self._batch_exists(conn, batch_id):
                raise KeyError(f"batch {batch_id!r} not found")
            return self._state(conn, batch_id, include_candidates=True)

    def list_batches(self) -> list[dict]:
        with self._read() as conn:
            ids = [
                row["batch_id"]
                for row in conn.execute("SELECT batch_id FROM batches ORDER BY created_at DESC")
            ]
            return [self._state(conn, bid, include_candidates=False) for bid in ids]

    # ------------------------------------------------------------ trial order

    def get_order(self, order_id: str) -> dict:
        with self._read() as conn:
            row = self._order_row(conn, order_id)
            if row is None:
                raise KeyError(f"trial order {order_id!r} not found")
            return self._order_dict(conn, row)

    def report(
        self, order_id: str, lid_id: str, body_id: str, result: str
    ) -> dict:
        """Record a result, idempotently.

        The first recorded result for (order, pair) is authoritative forever.
        A repeated report with the same or a different value returns the
        first-recorded result; it never overwrites it or moves counters.
        """
        with self._transaction() as conn:
            order = self._order_row(conn, order_id)
            if order is None:
                raise KeyError(f"trial order {order_id!r} not found")
            pair = conn.execute(
                """
                SELECT result, reported_at FROM trial_pairs
                 WHERE order_id = ? AND lid_id = ? AND body_id = ?
                """,
                (order_id, str(lid_id), str(body_id)),
            ).fetchone()
            if pair is None:
                raise LookupError(
                    f"pair ({lid_id}, {body_id}) is not on trial order {order_id}"
                )

            if pair["result"] is not None:
                # Re-report: the first answer wins.  Never overwrite it.
                refreshed = self._order_row(conn, order_id)
                assert refreshed is not None
                order_dict = self._order_dict(conn, refreshed)
                return {
                    "order_id": order_id,
                    "lid_id": str(lid_id),
                    "body_id": str(body_id),
                    "result": pair["result"],
                    "submitted_result": result,
                    "duplicate": True,
                    "recorded": True,
                    "first_reported_at": pair["reported_at"],
                    "order_status": refreshed["status"],
                    "pending_pairs": order_dict["pending_pairs"],
                    "order": order_dict,
                }

            now = utc_now()
            conn.execute(
                """
                UPDATE trial_pairs SET result = ?, reported_at = ?
                 WHERE order_id = ? AND lid_id = ? AND body_id = ?
                """,
                (result, now, order_id, str(lid_id), str(body_id)),
            )
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM trial_pairs WHERE order_id = ? AND result IS NULL",
                (order_id,),
            ).fetchone()["n"]
            if pending == 0 and order["status"] == "open":
                conn.execute(
                    "UPDATE trial_orders SET status = 'complete' WHERE order_id = ?",
                    (order_id,),
                )
            refreshed = self._order_row(conn, order_id)
            assert refreshed is not None
            order_dict = self._order_dict(conn, refreshed)
            return {
                "order_id": order_id,
                "lid_id": str(lid_id),
                "body_id": str(body_id),
                "result": result,
                "submitted_result": result,
                "duplicate": False,
                "recorded": True,
                "first_reported_at": now,
                "order_status": refreshed["status"],
                "pending_pairs": order_dict["pending_pairs"],
                "order": order_dict,
            }

    def claim(self, order_id: str) -> dict:
        """Claim a trial order.

        * still open -> the same order is handed back;
        * complete and not yet processed -> consume it and re-pair from the
          measured results (delivery or a fresh trial order);
        * already processed -> report the batch's current work item.

        The operation is safe to retry.
        """
        with self._transaction() as conn:
            order = self._order_row(conn, order_id)
            if order is None:
                raise KeyError(f"trial order {order_id!r} not found")
            batch_id = order["batch_id"]

            if order["status"] == "open":
                order_dict = self._order_dict(conn, order)
                if order_dict["pending_pairs"] == 0:
                    # Defensive: all pairs were answered but the status update
                    # was missed.  Treat it as complete.
                    conn.execute(
                        "UPDATE trial_orders SET status = 'complete' WHERE order_id = ?",
                        (order_id,),
                    )
                    order = self._order_row(conn, order_id)
                    assert order is not None
                else:
                    return {
                        "outcome": "resume_order",
                        "order": order_dict,
                        "trial_order": order_dict,
                        "delivery": self._delivery_dict(conn, batch_id),
                    }

            if order["status"] == "complete":
                conn.execute(
                    "UPDATE trial_orders SET status = 'consumed' WHERE order_id = ?",
                    (order_id,),
                )
                state = self._advance(conn, batch_id, include_candidates=False)
                delivered = state["delivery"] is not None
                return {
                    "outcome": "delivered" if delivered else "new_trial_order",
                    "order": self._order_dict(conn, order),
                    "trial_order": state["trial_order"],
                    "delivery": state["delivery"],
                }

            # Already consumed: do not run the workflow a second time.
            state = self._state(conn, batch_id, include_candidates=False)
            return {
                "outcome": "already_claimed",
                "order": self._order_dict(conn, order),
                "trial_order": state["trial_order"],
                "delivery": state["delivery"],
            }

    # --------------------------------------------------------------- workflow

    def _advance(self, conn: sqlite3.Connection, batch_id: str, include_candidates: bool) -> dict:
        """Run the pairing decision and persist its consequence, if any.

        Decision rule from the brief:
          M_tested = max kits using only pass pairs
          M_all    = max kits counting untried pairs as usable
        If equal, deliver a kit of that size made exclusively of pass pairs.
        Otherwise issue one trial order with 1-2 untried pairs drawn from a
        maximum matching of the pass+untried graph.
        """
        analysis = self._analysis(conn, batch_id)
        batch = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if batch is None:
            raise KeyError(f"batch {batch_id!r} not found")

        if batch["status"] == "delivered" or self._delivery_row(conn, batch_id) is not None:
            return self._state(conn, batch_id, include_candidates)

        if analysis["m_tested"] == analysis["m_all"]:
            pairs = maximum_matching(analysis["passed"])
            if len(pairs) != analysis["m_tested"]:
                raise RuntimeError("internal ledger inconsistency: delivered matching size drift")
            assert_valid_matching(pairs)
            delivery_id = _new_id("delivery")
            conn.execute(
                """
                INSERT INTO deliveries
                    (delivery_id, batch_id, created_at, size, max_kits_possible_at_delivery)
                VALUES (?, ?, ?, ?, ?)
                """,
                (delivery_id, batch_id, utc_now(), len(pairs), analysis["m_all"]),
            )
            conn.executemany(
                "INSERT INTO delivered_pairs (delivery_id, lid_id, body_id) VALUES (?, ?, ?)",
                [(delivery_id, lid, body) for lid, body in pairs],
            )
            conn.execute(
                """
                UPDATE batches SET status = 'delivered', max_possible_kits = ?,
                                  delivered_kits = ?
                 WHERE batch_id = ?
                """,
                (analysis["m_all"], len(pairs), batch_id),
            )
            return self._state(conn, batch_id, include_candidates)

        existing = conn.execute(
            """
            SELECT order_id FROM trial_orders
             WHERE batch_id = ? AND status IN ('open', 'complete')
             ORDER BY seq DESC LIMIT 1
            """,
            (batch_id,),
        ).fetchone()
        if existing is not None:
            # Never stack a second outstanding order on the same batch.
            return self._state(conn, batch_id, include_candidates)

        in_flight = {
            (row["lid_id"], row["body_id"])
            for row in conn.execute(
                """
                SELECT tp.lid_id, tp.body_id FROM trial_pairs tp
                  JOIN trial_orders o ON o.order_id = tp.order_id
                 WHERE o.batch_id = ? AND tp.result IS NULL
                """,
                (batch_id,),
            )
        }
        pickable = analysis["untried"] - in_flight

        matching_all = maximum_matching(analysis["passed"] | pickable)
        untried_in_matching = sorted(
            pair for pair in matching_all if pair in pickable
        )
        if untried_in_matching:
            chosen = untried_in_matching[:2]
        else:
            # Should be unreachable when m_tested < m_all.  Keep a defensive
            # deterministic fallback rather than silently issuing no order.
            chosen = sorted(pickable)[:2]
        if not chosen:
            raise RuntimeError(
                "no untried pair available although tested kit count is below maximum"
            )

        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM trial_orders WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()["n"]
        order_id = _new_id("order")
        rationale = (
            f"{len(untried_in_matching)} untried pair(s) in a maximum matching of "
            f"{analysis['m_all']} kit(s); tested-only maximum is {analysis['m_tested']}."
        )
        conn.execute(
            """
            INSERT INTO trial_orders
                (order_id, batch_id, seq, created_at, status,
                 max_kits_at_issue, achieved_kits_at_issue, rationale)
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?)
            """,
            (
                order_id,
                batch_id,
                seq,
                utc_now(),
                analysis["m_all"],
                analysis["m_tested"],
                rationale,
            ),
        )
        conn.executemany(
            "INSERT INTO trial_pairs (order_id, lid_id, body_id) VALUES (?, ?, ?)",
            [(order_id, lid, body) for lid, body in chosen],
        )
        return self._state(conn, batch_id, include_candidates)

    # ------------------------------------------------------------------ reads

    def _analysis(self, conn: sqlite3.Connection, batch_id: str) -> dict:
        candidates = [
            (row["lid_id"], row["body_id"])
            for row in conn.execute(
                "SELECT lid_id, body_id FROM candidates WHERE batch_id = ? ORDER BY lid_id, body_id",
                (batch_id,),
            )
        ]
        result_map: dict[Pair, str] = {}
        for row in conn.execute(
            """
            SELECT tp.lid_id, tp.body_id, tp.result FROM trial_pairs tp
              JOIN trial_orders o ON o.order_id = tp.order_id
             WHERE o.batch_id = ? AND tp.result IS NOT NULL
            """,
            (batch_id,),
        ):
            result_map[(row["lid_id"], row["body_id"])] = row["result"]

        passed = {pair for pair in candidates if result_map.get(pair) == "pass"}
        failed = {pair for pair in candidates if result_map.get(pair) == "fail"}
        untried = {pair for pair in candidates if pair not in result_map}
        return {
            "candidates": candidates,
            "passed": passed,
            "failed": failed,
            "untried": untried,
            "m_tested": matching_size(passed),
            "m_all": matching_size(passed | untried),
        }

    def _state(
        self, conn: sqlite3.Connection, batch_id: str, include_candidates: bool
    ) -> dict:
        batch = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if batch is None:
            raise KeyError(f"batch {batch_id!r} not found")
        analysis = self._analysis(conn, batch_id)
        current_order = conn.execute(
            """
            SELECT * FROM trial_orders
             WHERE batch_id = ? AND status IN ('open', 'complete')
             ORDER BY seq DESC LIMIT 1
            """,
            (batch_id,),
        ).fetchone()
        delivery = self._delivery_dict(conn, batch_id)
        state = {
            "batch_id": batch_id,
            "created_at": batch["created_at"],
            "status": batch["status"],
            "candidate_count": len(analysis["candidates"]),
            "passed_count": len(analysis["passed"]),
            "failed_count": len(analysis["failed"]),
            "untried_count": len(analysis["untried"]),
            "max_possible_kits": analysis["m_all"],
            "achieved_kits": analysis["m_tested"],
            "trial_order": self._order_dict(conn, current_order) if current_order else None,
            "delivery": delivery,
        }
        if include_candidates:
            state["candidates"] = [
                {"lid_id": lid, "body_id": body} for lid, body in analysis["candidates"]
            ]
        return state

    def _order_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        pairs = [
            {
                "lid_id": p["lid_id"],
                "body_id": p["body_id"],
                "result": p["result"],
                "reported_at": p["reported_at"],
            }
            for p in conn.execute(
                """
                SELECT lid_id, body_id, result, reported_at FROM trial_pairs
                 WHERE order_id = ? ORDER BY lid_id, body_id
                """,
                (row["order_id"],),
            )
        ]
        return {
            "order_id": row["order_id"],
            "batch_id": row["batch_id"],
            "seq": row["seq"],
            "status": row["status"],
            "created_at": row["created_at"],
            "rationale": row["rationale"],
            "max_kits_at_issue": row["max_kits_at_issue"],
            "achieved_kits_at_issue": row["achieved_kits_at_issue"],
            "pending_pairs": sum(1 for p in pairs if p["result"] is None),
            "pairs": pairs,
        }

    def _delivery_row(self, conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM deliveries WHERE batch_id = ? ORDER BY created_at DESC LIMIT 1",
            (batch_id,),
        ).fetchone()

    def _delivery_dict(self, conn: sqlite3.Connection, batch_id: str) -> dict | None:
        row = self._delivery_row(conn, batch_id)
        if row is None:
            return None
        pairs = [
            {"lid_id": p["lid_id"], "body_id": p["body_id"]}
            for p in conn.execute(
                "SELECT lid_id, body_id FROM delivered_pairs WHERE delivery_id = ? ORDER BY lid_id, body_id",
                (row["delivery_id"],),
            )
        ]
        return {
            "delivery_id": row["delivery_id"],
            "batch_id": row["batch_id"],
            "created_at": row["created_at"],
            "size": row["size"],
            "max_kits_possible_at_delivery": row["max_kits_possible_at_delivery"],
            "pairs": pairs,
        }

    def _order_row(self, conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM trial_orders WHERE order_id = ?", (order_id,)
        ).fetchone()

    def _batch_exists(self, conn: sqlite3.Connection, batch_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)
        ).fetchone() is not None
