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
from typing import Iterable, Iterator, Sequence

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

-- 标签版册：一次成功的成批换签生成一个新版（整册快照）。
-- version_no 在每张交付单内从 1 递增；version_code 是可印在票面上的全局版号。
CREATE TABLE IF NOT EXISTS label_versions (
    version_id   TEXT PRIMARY KEY,
    delivery_id  TEXT NOT NULL REFERENCES deliveries(delivery_id) ON DELETE CASCADE,
    version_no   INTEGER NOT NULL,
    version_code TEXT NOT NULL UNIQUE,
    source       TEXT NOT NULL DEFAULT 'relabel'
                 CHECK (source IN ('initial', 'relabel', 'swap')),
    operator     TEXT,
    note         TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE (delivery_id, version_no)
);

-- 版册中的每一行是“一套原件”（交付时配好的盖件/器身原件号，永不变）
-- 在该版中分别贴的盖签号、器身签号。
CREATE TABLE IF NOT EXISTS label_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id       TEXT NOT NULL REFERENCES label_versions(version_id) ON DELETE CASCADE,
    kit_seq          INTEGER NOT NULL,
    original_lid_no  TEXT NOT NULL,
    original_body_no TEXT NOT NULL,
    lid_label_no     TEXT NOT NULL,
    body_label_no    TEXT NOT NULL,
    UNIQUE (version_id, kit_seq),
    UNIQUE (version_id, original_lid_no),
    UNIQUE (version_id, original_body_no)
);

-- 盖签、器身签各自查重：同一版内同类标签号不得重复（数据库层兜底）。
CREATE UNIQUE INDEX IF NOT EXISTS uq_label_items_lid_label
    ON label_items(version_id, lid_label_no);
CREATE UNIQUE INDEX IF NOT EXISTS uq_label_items_body_label
    ON label_items(version_id, body_label_no);
CREATE INDEX IF NOT EXISTS idx_label_items_pair
    ON label_items(lid_label_no, body_label_no);
"""


class RelabelError(ValueError):
    """A relabel batch failed its coverage / per-kind duplicate checks.

    The caller's transaction is rolled back by ``Store._transaction``, so the
    whole entry is rejected ("整笔退回") and no new label version is issued.
    ``errors`` is a list of machine-readable validation problems.
    """

    def __init__(self, message: str, errors: list[dict] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.errors = errors or []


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
        # Deliveries written by older code (or created in a previous run) have
        # no label edition yet: materialise their v1 booklet from the delivery
        # pairs so "首版标签沿用交付单上的盖号和器身号" holds for every record.
        self._backfill_initial_versions()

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
            # 首版标签：盖签/器身签号直接沿用交付单上的盖号、器身号（即原件号）。
            self._create_initial_version(conn, delivery_id, pairs)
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

    # ----------------------------------------------------- label versions (换签)

    LID_KIND = "lid"
    BODY_KIND = "body"
    _KIND_ORIGINAL_COLUMN = {"lid": "original_lid_no", "body": "original_body_no"}
    _KIND_LABEL_COLUMN = {"lid": "lid_label_no", "body": "body_label_no"}
    _KIND_CN = {"lid": "盖签", "body": "器身签"}

    def list_deliveries(self) -> list[dict]:
        """All delivery notes (交付单), newest first, with edition summary."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM deliveries ORDER BY created_at DESC, delivery_id DESC"
            ).fetchall()
            result: list[dict] = []
            for row in rows:
                item = self._delivery_dict_row(conn, row)
                latest = conn.execute(
                    """
                    SELECT version_no, version_code, COUNT(li.id) AS kit_count
                      FROM label_versions lv
                      LEFT JOIN label_items li ON li.version_id = lv.version_id
                     WHERE lv.delivery_id = ?
                     GROUP BY lv.version_id
                     ORDER BY lv.version_no DESC LIMIT 1
                    """,
                    (row["delivery_id"],),
                ).fetchone()
                version_count = conn.execute(
                    "SELECT COUNT(*) AS n FROM label_versions WHERE delivery_id = ?",
                    (row["delivery_id"],),
                ).fetchone()["n"]
                item["label_version_count"] = version_count
                item["latest_label_version_no"] = latest["version_no"] if latest else None
                item["latest_version_code"] = latest["version_code"] if latest else None
                result.append(item)
            return result

    def get_delivery(self, delivery_id: str) -> dict:
        """Delivery note with its original pairs and every label edition."""
        with self._read() as conn:
            row = self._delivery_by_id(conn, delivery_id)
            if row is None:
                raise KeyError(f"delivery {delivery_id!r} not found")
            delivery = self._delivery_dict_row(conn, row)
            version_rows = conn.execute(
                "SELECT * FROM label_versions WHERE delivery_id = ? ORDER BY version_no",
                (delivery_id,),
            ).fetchall()
            delivery["label_versions"] = [self._version_summary(conn, v) for v in version_rows]
            latest = version_rows[-1] if version_rows else None
            delivery["latest_label_version"] = (
                self._version_dict(conn, latest) if latest is not None else None
            )
            return delivery

    def delivery_id_for_batch(self, batch_id: str) -> str:
        """Resolve a delivered batch to its (single, latest) delivery note."""
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT delivery_id FROM deliveries
                 WHERE batch_id = ? ORDER BY created_at DESC LIMIT 1
                """,
                (batch_id,),
            ).fetchone()
            if row is not None:
                return row["delivery_id"]
            batch = conn.execute("SELECT 1 FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
            if batch is None:
                raise KeyError(f"batch {batch_id!r} not found")
            raise LookupError(f"batch {batch_id!r} has no delivery note yet")

    def list_label_versions(self, delivery_id: str) -> list[dict]:
        with self._read() as conn:
            if self._delivery_by_id(conn, delivery_id) is None:
                raise KeyError(f"delivery {delivery_id!r} not found")
            rows = conn.execute(
                "SELECT * FROM label_versions WHERE delivery_id = ? ORDER BY version_no",
                (delivery_id,),
            ).fetchall()
            return [self._version_summary(conn, row) for row in rows]

    def get_label_version(
        self,
        delivery_id: str | None = None,
        version_no: int | None = None,
        version_code: str | None = None,
        version_id: str | None = None,
    ) -> dict:
        """Fetch one complete edition booklet (整册) for reprinting."""
        with self._read() as conn:
            if version_code is not None or version_id is not None:
                row = None
                if version_code is not None:
                    row = conn.execute(
                        "SELECT * FROM label_versions WHERE version_code = ?",
                        (version_code.strip(),),
                    ).fetchone()
                if row is None and version_id is not None:
                    row = conn.execute(
                        "SELECT * FROM label_versions WHERE version_id = ?",
                        (version_id,),
                    ).fetchone()
                if row is None:
                    raise KeyError(f"label version {version_code or version_id!r} not found")
                return self._version_dict(conn, row)

            if delivery_id is None or version_no is None:
                raise ValueError("provide version_code/version_id or delivery_id and version_no")
            row = conn.execute(
                "SELECT * FROM label_versions WHERE delivery_id = ? AND version_no = ?",
                (delivery_id, int(version_no)),
            ).fetchone()
            if row is None:
                raise KeyError(
                    f"label version #{version_no} of delivery {delivery_id!r} not found"
                )
            return self._version_dict(conn, row)

    def create_relabel(
        self,
        delivery_id: str,
        assignments: Iterable[tuple[str, str, str] | dict],
        operator: str | None = None,
        note: str | None = None,
        source: str = "relabel",
    ) -> dict:
        """Submit one complete batch relabel sheet and issue a new edition.

        ``assignments`` is the full new booklet expressed per physical piece:
        ``(piece_kind, original_no, label_no)`` with ``piece_kind`` in
        ``{'lid', 'body'}``.  The sheet must cover every original lid/body of
        the delivery exactly once.  Lid labels and body labels are each
        checked for uniqueness; any problem raises :class:`RelabelError` and
        the whole transaction is rolled back ("整笔退回").
        """
        normalized = [self._coerce_assignment(item) for item in assignments]
        with self._transaction() as conn:
            delivery = self._delivery_by_id(conn, delivery_id)
            if delivery is None:
                raise KeyError(f"delivery {delivery_id!r} not found")
            return self._apply_relabel(
                conn,
                delivery,
                normalized,
                operator=operator,
                note=note,
                source=source,
            )

    def swap_piece_labels(
        self,
        delivery_id: str,
        piece_kind: str,
        original_no_a: str,
        original_no_b: str,
        operator: str | None = None,
        note: str | None = None,
    ) -> dict:
        """Interchange the current labels of two same-kind original pieces.

        Same-type pieces are interchangeable: the two pieces must be both lid
        pieces or both body pieces of this delivery.  The swap is derived from
        the latest edition and then goes through the same full-sheet validation
        and atomic edition creation as a manual relabel batch.
        """
        kind = str(piece_kind).strip().lower()
        if kind not in self._KIND_ORIGINAL_COLUMN:
            raise RelabelError(
                "piece_kind must be 'lid' (盖) or 'body' (器身)",
                [
                    {
                        "code": "unknown_piece_kind",
                        "piece_kind": piece_kind,
                        "message": "件类只能是 lid（盖）或 body（器身）",
                    }
                ],
            )
        a = str(original_no_a).strip()
        b = str(original_no_b).strip()
        if not a or not b:
            raise RelabelError(
                "互换双方的原件号都不能为空",
                [{"code": "empty_original", "piece_kind": kind}],
            )
        if a == b:
            raise RelabelError(
                "互换的两个原件号不能相同",
                [
                    {
                        "code": "same_original",
                        "piece_kind": kind,
                        "original_no": a,
                        "message": f"{self._KIND_CN[kind]}件 {a} 与自身互换没有意义",
                    }
                ],
            )

        with self._transaction() as conn:
            delivery = self._delivery_by_id(conn, delivery_id)
            if delivery is None:
                raise KeyError(f"delivery {delivery_id!r} not found")
            latest = conn.execute(
                "SELECT * FROM label_versions WHERE delivery_id = ? ORDER BY version_no DESC LIMIT 1",
                (delivery_id,),
            ).fetchone()
            if latest is None:  # pragma: no cover - backfill makes this unreachable
                raise RuntimeError(f"delivery {delivery_id} has no initial label version")
            items = conn.execute(
                "SELECT * FROM label_items WHERE version_id = ?", (latest["version_id"],)
            ).fetchall()
            orig_col = self._KIND_ORIGINAL_COLUMN[kind]
            label_col = self._KIND_LABEL_COLUMN[kind]
            current = {item[orig_col]: item[label_col] for item in items}
            missing = [value for value in (a, b) if value not in current]
            if missing:
                raise KeyError(
                    f"{self._KIND_CN[kind]}原件号 {missing} 不属于交付单 {delivery_id}"
                )

            assignments: list[tuple[str, str, str]] = []
            for item in items:
                assignments.append(
                    (self.LID_KIND, item["original_lid_no"], item["lid_label_no"])
                )
                assignments.append(
                    (self.BODY_KIND, item["original_body_no"], item["body_label_no"])
                )
            swapped: list[tuple[str, str, str]] = []
            for entry_kind, original, label in assignments:
                if entry_kind == kind and original == a:
                    label = current[b]
                elif entry_kind == kind and original == b:
                    label = current[a]
                swapped.append((entry_kind, original, label))

            return self._apply_relabel(
                conn,
                delivery,
                swapped,
                operator=operator,
                note=note or f"同类互换：{self._KIND_CN[kind]}原件 {a} ↔ {b}",
                source="swap",
            )

    def lookup_kits(
        self,
        lid_no: str,
        body_no: str,
        *,
        version_no: int | None = None,
        version_code: str | None = None,
        delivery_id: str | None = None,
    ) -> dict:
        """Counter lookup by the two numbers printed on the old receipt.

        A ticket pair matches a kit only when both numbers occur on the same
        booklet row of the same edition ("同一版里曾配在一起的标签").  With a
        version filter only that edition scope is searched; otherwise every
        edition of every delivery is searched.
        """
        lid_no = str(lid_no).strip()
        body_no = str(body_no).strip()
        scope_labels = []
        if version_code:
            scope_labels.append(f"版号 {version_code.strip()}")
        if version_no is not None:
            scope_labels.append(f"第 {int(version_no)} 版")
        if delivery_id:
            scope_labels.append(f"交付单 {delivery_id.strip()}")
        scope = "、".join(scope_labels) if scope_labels else "各版"

        sql = [
            "SELECT li.kit_seq, li.original_lid_no, li.original_body_no,",
            "       li.lid_label_no, li.body_label_no, li.version_id,",
            "       lv.delivery_id AS lv_delivery_id, lv.version_no, lv.version_code,",
            "       lv.source, lv.operator, lv.note, lv.created_at AS version_created_at,",
            "       d.batch_id AS batch_id",
            "  FROM label_items li",
            "  JOIN label_versions lv ON lv.version_id = li.version_id",
            "  JOIN deliveries d ON d.delivery_id = lv.delivery_id",
            " WHERE li.lid_label_no = ? AND li.body_label_no = ?",
        ]
        params: list = [lid_no, body_no]
        if version_code:
            sql.append(" AND lv.version_code = ?")
            params.append(version_code.strip())
        if version_no is not None:
            sql.append(" AND lv.version_no = ?")
            params.append(int(version_no))
        if delivery_id:
            sql.append(" AND lv.delivery_id = ?")
            params.append(delivery_id.strip())
        sql.append(" ORDER BY lv.delivery_id, lv.version_no, li.kit_seq")

        with self._read() as conn:
            rows = conn.execute("\n".join(sql), params).fetchall()
            matches = [self._kit_match_dict(conn, row) for row in rows]

        query = {
            "lid_no": lid_no,
            "body_no": body_no,
            "version_no": version_no,
            "version_code": version_code,
            "delivery_id": delivery_id,
        }
        if not matches:
            return {
                "query": query,
                "scope": scope,
                "found": False,
                "outcome": "none",
                "match_count": 0,
                "message": (
                    f"查无此套：票面盖号 {lid_no}、器身号 {body_no} 在{scope}中"
                    "没有同一版次内配在一起的标签。"
                ),
                "matches": [],
                "kit": None,
            }

        if len(matches) == 1:
            match = matches[0]
            current = match["current_labels"]
            return {
                "query": query,
                "scope": scope,
                "found": True,
                "outcome": "unique",
                "match_count": 1,
                "message": (
                    f"查到一套：原件盖号 {match['original_lid_no']}、"
                    f"原件器身号 {match['original_body_no']}；"
                    f"当前标签为盖签 {current['lid_label_no']}"
                    f"（{current['version_code']}）、"
                    f"器身签 {current['body_label_no']}"
                    f"（{current['version_code']}）。"
                ),
                "matches": matches,
                "kit": {
                    "original_lid_no": match["original_lid_no"],
                    "original_body_no": match["original_body_no"],
                    "current_labels": current,
                },
            }

        return {
            "query": query,
            "scope": scope,
            "found": True,
            "outcome": "multiple",
            "match_count": len(matches),
            "message": (
                f"查到 {len(matches)} 套候选：同一组票面号码在不同版次/交付单中"
                "曾配在一起，请按各套所列版号翻票核对。"
            ),
            "matches": matches,
            "kit": None,
        }

    # ------------------------------------------------- label version internals

    @staticmethod
    def _coerce_assignment(item: tuple[str, str, str] | dict) -> tuple[str, str, str]:
        if isinstance(item, dict):
            kind = item.get("piece_kind", item.get("kind"))
            original = item.get("original_no", item.get("original"))
            label = item.get("label_no", item.get("label"))
        else:
            kind, original, label = item
        if kind is None or original is None or label is None:
            raise RelabelError(
                "换签条目必须包含 piece_kind、original_no、label_no",
                [{"code": "malformed_assignment", "item": str(item)[:200]}],
            )
        return str(kind).strip().lower(), str(original).strip(), str(label).strip()

    def _apply_relabel(
        self,
        conn: sqlite3.Connection,
        delivery: sqlite3.Row,
        assignments: list[tuple[str, str, str]],
        *,
        operator: str | None,
        note: str | None,
        source: str,
    ) -> dict:
        delivery_id = delivery["delivery_id"]
        pairs = [
            (row["lid_id"], row["body_id"])
            for row in conn.execute(
                "SELECT lid_id, body_id FROM delivered_pairs WHERE delivery_id = ?"
                " ORDER BY lid_id, body_id",
                (delivery_id,),
            )
        ]
        expected = {
            self.LID_KIND: [lid for lid, _ in pairs],
            self.BODY_KIND: [body for _, body in pairs],
        }
        errors: list[dict] = []
        entries_by_kind: dict[str, list[tuple[str, str]]] = {
            self.LID_KIND: [],
            self.BODY_KIND: [],
        }
        seen_original: dict[tuple[str, str], int] = {}

        for index, (kind, original, label) in enumerate(assignments):
            if kind not in self._KIND_ORIGINAL_COLUMN:
                errors.append(
                    {
                        "code": "unknown_piece_kind",
                        "index": index,
                        "piece_kind": kind,
                        "message": f"第 {index + 1} 条的件类 {kind!r} 非法，只能是 lid（盖）或 body（器身）",
                    }
                )
                continue
            if not original:
                errors.append(
                    {
                        "code": "empty_original",
                        "index": index,
                        "piece_kind": kind,
                        "message": f"第 {index + 1} 条原件号为空",
                    }
                )
            if not label:
                errors.append(
                    {
                        "code": "empty_label",
                        "index": index,
                        "piece_kind": kind,
                        "original_no": original,
                        "message": f"第 {index + 1} 条标签号为空",
                    }
                )
            if original:
                key = (kind, original)
                if key in seen_original:
                    errors.append(
                        {
                            "code": "duplicate_original",
                            "piece_kind": kind,
                            "original_no": original,
                            "occurrences": [seen_original[key], index],
                            "message": f"{self._KIND_CN[kind]}原件号 {original} 在同一笔换签中出现多次",
                        }
                    )
                else:
                    seen_original[key] = index
            if original and label:
                entries_by_kind[kind].append((original, label))

        parsed: dict[str, dict[str, str]] = {}
        for kind in (self.LID_KIND, self.BODY_KIND):
            submitted = entries_by_kind[kind]
            submitted_originals = [original for original, _ in submitted]
            submitted_set = set(submitted_originals)
            expected_set = set(expected[kind])

            for original in sorted(submitted_set - expected_set):
                errors.append(
                    {
                        "code": "unknown_original",
                        "piece_kind": kind,
                        "original_no": original,
                        "message": (
                            f"{self._KIND_CN[kind]}原件号 {original} 不属于交付单 "
                            f"{delivery_id} 的已交付件"
                        ),
                    }
                )
            for original in sorted(expected_set - submitted_set):
                errors.append(
                    {
                        "code": "missing_original",
                        "piece_kind": kind,
                        "original_no": original,
                        "message": (
                            f"缺少{self._KIND_CN[kind]}原件 {original} 的换签结果；"
                            "整册换签必须覆盖该交付单的全部盖件与器身件"
                        ),
                    }
                )

            label_owners: dict[str, list[str]] = {}
            for original, label in submitted:
                label_owners.setdefault(label, []).append(original)
            for label, owners in sorted(label_owners.items()):
                if len(owners) > 1:
                    errors.append(
                        {
                            "code": "duplicate_label",
                            "piece_kind": kind,
                            "label_no": label,
                            "original_nos": owners,
                            "message": (
                                f"{self._KIND_CN[kind]}号 {label} 被分配给多个原件"
                                f"（{', '.join(owners)}）；{self._KIND_CN[kind]}签必须各自唯一，"
                                "换完有重号整笔退回"
                            ),
                        }
                    )
            parsed[kind] = dict(submitted)

        if errors:
            raise RelabelError("换签校验未通过，整笔已退回，未生成新版", errors)

        # Map the per-piece assignments onto the immutable original kits.
        kit_rows = [
            (
                seq,
                original_lid,
                original_body,
                parsed[self.LID_KIND][original_lid],
                parsed[self.BODY_KIND][original_body],
            )
            for seq, (original_lid, original_body) in enumerate(sorted(pairs), start=1)
        ]

        version_no = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) + 1 AS n FROM label_versions"
            " WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()["n"]
        version_id = _new_id("lv")
        version_code = self._new_version_code(version_no)
        operator_value = operator.strip() if isinstance(operator, str) and operator.strip() else None
        note_value = note.strip() if isinstance(note, str) and note.strip() else None
        conn.execute(
            """
            INSERT INTO label_versions
                (version_id, delivery_id, version_no, version_code, source,
                 operator, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                delivery_id,
                version_no,
                version_code,
                source,
                operator_value,
                note_value,
                utc_now(),
            ),
        )
        conn.executemany(
            """
            INSERT INTO label_items
                (version_id, kit_seq, original_lid_no, original_body_no,
                 lid_label_no, body_label_no)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (version_id, seq, o_lid, o_body, lid_label, body_label)
                for seq, o_lid, o_body, lid_label, body_label in kit_rows
            ],
        )
        row = conn.execute(
            "SELECT * FROM label_versions WHERE version_id = ?", (version_id,)
        ).fetchone()
        return self._version_dict(conn, row)

    def _create_initial_version(
        self, conn: sqlite3.Connection, delivery_id: str, pairs: Sequence[Pair]
    ) -> str:
        """Materialise edition 1: labels are exactly the delivery note numbers."""
        version_id = _new_id("lv")
        version_code = self._new_version_code(1)
        conn.execute(
            """
            INSERT INTO label_versions
                (version_id, delivery_id, version_no, version_code, source,
                 operator, note, created_at)
            VALUES (?, ?, 1, ?, 'initial', NULL,
                    '首版标签沿用交付单上的盖号和器身号', ?)
            """,
            (version_id, delivery_id, version_code, utc_now()),
        )
        conn.executemany(
            """
            INSERT INTO label_items
                (version_id, kit_seq, original_lid_no, original_body_no,
                 lid_label_no, body_label_no)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (version_id, seq, lid, body, lid, body)
                for seq, (lid, body) in enumerate(sorted(pairs), start=1)
            ],
        )
        return version_id

    def _backfill_initial_versions(self) -> None:
        with self._transaction() as conn:
            missing = conn.execute(
                """
                SELECT d.delivery_id AS delivery_id FROM deliveries d
                 WHERE NOT EXISTS (
                       SELECT 1 FROM label_versions lv
                        WHERE lv.delivery_id = d.delivery_id
                   )
                """
            ).fetchall()
            for row in missing:
                delivery_id = row["delivery_id"]
                pairs = [
                    (item["lid_id"], item["body_id"])
                    for item in conn.execute(
                        "SELECT lid_id, body_id FROM delivered_pairs WHERE delivery_id = ?",
                        (delivery_id,),
                    )
                ]
                self._create_initial_version(conn, delivery_id, pairs)

    @staticmethod
    def _new_version_code(version_no: int) -> str:
        # Human-readable per-delivery edition number plus a short global token
        # so a ticket can carry a globally resolvable 版号.
        return f"V{version_no:02d}-{uuid.uuid4().hex[:6].upper()}"

    def _version_summary(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        kit_count = conn.execute(
            "SELECT COUNT(*) AS n FROM label_items WHERE version_id = ?",
            (row["version_id"],),
        ).fetchone()["n"]
        return {
            "version_id": row["version_id"],
            "delivery_id": row["delivery_id"],
            "version_no": row["version_no"],
            "version_code": row["version_code"],
            "source": row["source"],
            "operator": row["operator"],
            "note": row["note"],
            "created_at": row["created_at"],
            "kit_count": kit_count,
        }

    def _version_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        kits = [
            {
                "kit_seq": item["kit_seq"],
                "original_lid_no": item["original_lid_no"],
                "original_body_no": item["original_body_no"],
                "lid_label_no": item["lid_label_no"],
                "body_label_no": item["body_label_no"],
            }
            for item in conn.execute(
                "SELECT * FROM label_items WHERE version_id = ? ORDER BY kit_seq",
                (row["version_id"],),
            )
        ]
        summary = self._version_summary(conn, row)
        summary["kits"] = kits
        return summary

    def _kit_match_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        current = conn.execute(
            """
            SELECT li.lid_label_no, li.body_label_no, lv.version_id,
                   lv.version_no, lv.version_code
              FROM label_items li
              JOIN label_versions lv ON lv.version_id = li.version_id
             WHERE lv.delivery_id = ?
               AND li.original_lid_no = ?
               AND li.original_body_no = ?
             ORDER BY lv.version_no DESC
             LIMIT 1
            """,
            (row["lv_delivery_id"], row["original_lid_no"], row["original_body_no"]),
        ).fetchone()
        return {
            "delivery_id": row["lv_delivery_id"],
            "batch_id": row["batch_id"],
            "original_lid_no": row["original_lid_no"],
            "original_body_no": row["original_body_no"],
            "ticket_labels": {
                "lid_label_no": row["lid_label_no"],
                "body_label_no": row["body_label_no"],
            },
            "matched_version": {
                "version_id": row["version_id"],
                "version_no": row["version_no"],
                "version_code": row["version_code"],
                "source": row["source"],
                "operator": row["operator"],
                "note": row["note"],
                "created_at": row["version_created_at"],
            },
            "current_labels": {
                "version_id": current["version_id"],
                "version_no": current["version_no"],
                "version_code": current["version_code"],
                "lid_label_no": current["lid_label_no"],
                "body_label_no": current["body_label_no"],
            },
        }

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

    def _delivery_by_id(self, conn: sqlite3.Connection, delivery_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()

    def _delivery_dict(self, conn: sqlite3.Connection, batch_id: str) -> dict | None:
        row = self._delivery_row(conn, batch_id)
        if row is None:
            return None
        return self._delivery_dict_row(conn, row)

    def _delivery_dict_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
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
