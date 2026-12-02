"""SQLite-backed seed data, operational state, and append-only audit events."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from backend.config import DATABASE_PATH
from backend.rules_config import DEFAULT_RULES

DEFAULT_SEED: dict[str, Any] = {
    "operators": [
        {"operator_id": "OP-101", "name": "Aarav", "clearance": 2, "department": "prototyping", "priority": 1},
        {"operator_id": "OP-202", "name": "Mira", "clearance": 3, "department": "electronics", "priority": 2},
        {"operator_id": "OP-303", "name": "Dev", "clearance": 1, "department": "prototyping", "priority": 1},
    ],
    "parts": [
        {"name": "Acrylic Sheet", "tier": "basic", "stock": 8, "borrowable": True, "unit_price_inr": 750, "orderable": True, "substitutes": ["PETG Sheet"]},
        {"name": "PETG Sheet", "tier": "basic", "stock": 6, "borrowable": True, "unit_price_inr": 820, "orderable": True, "substitutes": ["Acrylic Sheet"]},
        {"name": "Aluminum Rod", "tier": "supervised", "stock": 4, "borrowable": True, "unit_price_inr": 400, "orderable": True, "substitutes": ["Steel Rod"]},
        {"name": "Steel Rod", "tier": "basic", "stock": 10, "borrowable": True, "unit_price_inr": 520, "orderable": True, "substitutes": ["Aluminum Rod"]},
        {"name": "Servo Motor", "tier": "supervised", "stock": 3, "borrowable": True, "unit_price_inr": 1850, "orderable": True, "substitutes": ["Stepper Motor"]},
        {"name": "Stepper Motor", "tier": "basic", "stock": 8, "borrowable": True, "unit_price_inr": 1500, "orderable": True, "substitutes": ["Servo Motor"]},
        {"name": "Copper Wire", "tier": "basic", "stock": 20, "borrowable": True, "unit_price_inr": 110, "orderable": True, "substitutes": []},
        {"name": "Safety Cutter", "tier": "restricted", "stock": 5, "borrowable": True, "unit_price_inr": 250, "orderable": True, "substitutes": []},
    ],
    "bays": [
        {"bay_id": "BAY-A", "priority": 1},
        {"bay_id": "BAY-B", "priority": 2},
        {"bay_id": "BAY-C", "priority": 1},
    ],
    "budgets": [
        {"department": "prototyping", "total_inr": 12000, "spent_inr": 0},
        {"department": "electronics", "total_inr": 18000, "spent_inr": 0},
    ],
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LabStore:
    """Small transactional repository used by the tools and API."""

    def __init__(self, path: Path = DATABASE_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 20000")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS operators (
                    operator_id TEXT PRIMARY KEY, name TEXT NOT NULL, clearance INTEGER NOT NULL,
                    department TEXT NOT NULL, priority INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS parts (
                    name TEXT PRIMARY KEY COLLATE NOCASE, tier TEXT NOT NULL, stock INTEGER NOT NULL,
                    borrowable INTEGER NOT NULL, unit_price_inr INTEGER NOT NULL,
                    orderable INTEGER NOT NULL, substitutes_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bays (
                    bay_id TEXT PRIMARY KEY, priority INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bookings (
                    booking_id TEXT PRIMARY KEY, bay_id TEXT NOT NULL REFERENCES bays(bay_id),
                    slot TEXT NOT NULL, start_minute INTEGER NOT NULL, end_minute INTEGER NOT NULL,
                    hours INTEGER NOT NULL, operator_id TEXT NOT NULL, priority INTEGER NOT NULL,
                    thread_id TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bookings_bay_time ON bookings(bay_id, start_minute, end_minute);
                CREATE TABLE IF NOT EXISTS budgets (
                    department TEXT PRIMARY KEY COLLATE NOCASE, total_inr INTEGER NOT NULL, spent_inr INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS borrowings (
                    operator_id TEXT NOT NULL, part_name TEXT NOT NULL COLLATE NOCASE,
                    quantity INTEGER NOT NULL, PRIMARY KEY(operator_id, part_name)
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY, department TEXT NOT NULL, part_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL, unit_price_inr INTEGER NOT NULL,
                    total_inr INTEGER NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    order_id TEXT PRIMARY KEY, approved INTEGER NOT NULL, approver TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
                    thread_id TEXT NOT NULL, created_at TEXT NOT NULL, event_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rule_values (
                    rule_key TEXT PRIMARY KEY, value_json TEXT NOT NULL
                );
                """
            )
            count = connection.execute("SELECT COUNT(*) FROM operators").fetchone()[0]
            if count == 0:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    self._insert_seed(connection, DEFAULT_SEED)
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise

    @staticmethod
    def _validate_seed(seed: dict[str, Any]) -> None:
        expected = {"operators", "parts", "bays", "budgets"}
        if set(seed) != expected:
            raise ValueError(f"A seed must contain exactly: {', '.join(sorted(expected))}")
        if not all(isinstance(seed[key], list) for key in expected):
            raise ValueError("Each seed collection must be a list")
        if not seed["operators"] or not seed["parts"] or not seed["bays"] or not seed["budgets"]:
            raise ValueError("Operators, parts, bays, and budgets must each contain at least one record")
        for operator in seed["operators"]:
            if not operator.get("operator_id") or not operator.get("department") or int(operator.get("clearance", 0)) < 1:
                raise ValueError("Every operator needs an ID, department, and positive clearance level")
        for part in seed["parts"]:
            if not part.get("name") or int(part.get("stock", -1)) < 0 or int(part.get("unit_price_inr", -1)) < 0:
                raise ValueError("Every part needs a name, non-negative stock, and non-negative price")
            if part.get("tier", "basic") not in {"basic", "supervised", "restricted"}:
                raise ValueError("Part tiers must be basic, supervised, or restricted")
            if not isinstance(part.get("substitutes", []), list):
                raise ValueError("Part substitutes must be a list of part names")
        for budget in seed["budgets"]:
            if not budget.get("department") or int(budget.get("total_inr", -1)) < 0 or not 0 <= int(budget.get("spent_inr", 0)) <= int(budget.get("total_inr", -1)):
                raise ValueError("Every budget needs a department and valid total/spent amounts")

    @staticmethod
    def _insert_seed(connection: sqlite3.Connection, seed: dict[str, Any]) -> None:
        connection.executemany(
            "INSERT INTO operators VALUES (?, ?, ?, ?, ?)",
            [(o["operator_id"], o.get("name", o["operator_id"]), int(o["clearance"]), o["department"], int(o.get("priority", 1))) for o in seed["operators"]],
        )
        connection.executemany(
            "INSERT INTO parts VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(p["name"], p.get("tier", "basic"), int(p["stock"]), int(bool(p.get("borrowable", True))), int(p.get("unit_price_inr", 0)), int(bool(p.get("orderable", True))), _json(p.get("substitutes", []))) for p in seed["parts"]],
        )
        connection.executemany(
            "INSERT INTO bays VALUES (?, ?)",
            [(b["bay_id"], int(b.get("priority", 1))) for b in seed["bays"]],
        )
        connection.executemany(
            "INSERT INTO budgets VALUES (?, ?, ?)",
            [(b["department"], int(b["total_inr"]), int(b.get("spent_inr", 0))) for b in seed["budgets"]],
        )

    def reset_seed(self, custom_seed: dict[str, Any] | None = None) -> dict[str, Any]:
        seed = custom_seed if custom_seed is not None else DEFAULT_SEED
        self._validate_seed(seed)
        with self._transaction() as connection:
            for table in ("bookings", "borrowings", "orders", "approvals", "operators", "parts", "bays", "budgets"):
                connection.execute(f"DELETE FROM {table}")
            self._insert_seed(connection, seed)
        self.record_audit("seed.reset", "system", {"custom_seed": custom_seed is not None})
        return self.get_state()

    def get_state(self) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN")
            operators = [dict(row) for row in connection.execute("SELECT * FROM operators ORDER BY operator_id")]
            parts = []
            for row in connection.execute("SELECT * FROM parts ORDER BY name"):
                part = dict(row)
                part["borrowable"] = bool(part["borrowable"])
                part["orderable"] = bool(part["orderable"])
                part["substitutes"] = json.loads(part.pop("substitutes_json"))
                parts.append(part)
            bays = [dict(row) for row in connection.execute("SELECT * FROM bays ORDER BY bay_id")]
            bookings = [dict(row) for row in connection.execute("SELECT * FROM bookings ORDER BY start_minute")]
            for bay in bays:
                bay["bookings"] = [booking for booking in bookings if booking["bay_id"] == bay["bay_id"]]
            budgets = [dict(row) for row in connection.execute("SELECT * FROM budgets ORDER BY department")]
            borrowings = [dict(row) for row in connection.execute("SELECT * FROM borrowings ORDER BY operator_id, part_name")]
            orders = [dict(row) for row in connection.execute("SELECT * FROM orders ORDER BY created_at DESC")]
        return {"operators": operators, "parts": parts, "bays": bays, "budgets": budgets, "borrowings": borrowings, "orders": orders}

    def get_operator(self, operator_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM operators WHERE operator_id = ?", (operator_id,)).fetchone()
            return dict(row) if row else None

    def get_part(self, part_name: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM parts WHERE name = ? COLLATE NOCASE", (part_name,)).fetchone()
            return self._part_from_row(row) if row else None

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def get_booking(self, booking_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)).fetchone()
            return dict(row) if row else None

    def get_audit_event(self, event_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT event_json FROM audit_log WHERE event_id = ?", (event_id,)).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _part_from_row(row: sqlite3.Row) -> dict[str, Any]:
        part = dict(row)
        part["borrowable"] = bool(part["borrowable"])
        part["orderable"] = bool(part["orderable"])
        part["substitutes"] = json.loads(part.pop("substitutes_json"))
        return part

    def inventory(self) -> list[dict[str, Any]]:
        return self.get_state()["parts"]

    def budget(self, department: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM budgets WHERE department = ? COLLATE NOCASE", (department,)).fetchone()
            return dict(row) if row else None

    def mutate_part(self, part_name: str, quantity: int, action: str, operator_id: str, event_id: str, thread_id: str) -> dict[str, Any]:
        if quantity <= 0:
            return {"status": "REFUSED", "reason": "Quantity must be a positive integer."}
        with self._transaction() as connection:
            existing = connection.execute("SELECT event_json FROM audit_log WHERE event_id = ?", (event_id,)).fetchone()
            if existing:
                return json.loads(existing[0])
            part_row = connection.execute("SELECT * FROM parts WHERE name = ? COLLATE NOCASE", (part_name,)).fetchone()
            if not part_row:
                result = {"status": "REFUSED", "reason": f"Unknown inventory item: {part_name}."}
            elif action == "borrow":
                operator = connection.execute("SELECT * FROM operators WHERE operator_id = ?", (operator_id,)).fetchone()
                if not operator:
                    result = {"status": "REFUSED", "reason": f"Unknown operator: {operator_id}."}
                elif not bool(part_row["borrowable"]):
                    result = {"status": "REFUSED", "reason": f"{part_name} cannot be borrowed."}
                elif part_row["stock"] < quantity:
                    result = {"status": "REFUSED", "reason": f"Only {part_row['stock']} {part_name} remain in stock."}
                else:
                    connection.execute("UPDATE parts SET stock = stock - ? WHERE name = ? COLLATE NOCASE", (quantity, part_name))
                    connection.execute(
                        "INSERT INTO borrowings(operator_id, part_name, quantity) VALUES (?, ?, ?) ON CONFLICT(operator_id, part_name) DO UPDATE SET quantity = quantity + excluded.quantity",
                        (operator_id, part_name, quantity),
                    )
                    result = {"status": "SUCCESS", "action": "borrow", "part_name": part_name, "quantity": quantity, "remaining_stock": part_row["stock"] - quantity}
            elif action == "return":
                holding = connection.execute("SELECT quantity FROM borrowings WHERE operator_id = ? AND part_name = ? COLLATE NOCASE", (operator_id, part_name)).fetchone()
                held = int(holding[0]) if holding else 0
                if quantity > held:
                    result = {"status": "REFUSED", "reason": f"{operator_id} has only borrowed {held} {part_name}."}
                else:
                    connection.execute("UPDATE parts SET stock = stock + ? WHERE name = ? COLLATE NOCASE", (quantity, part_name))
                    if quantity == held:
                        connection.execute("DELETE FROM borrowings WHERE operator_id = ? AND part_name = ? COLLATE NOCASE", (operator_id, part_name))
                    else:
                        connection.execute("UPDATE borrowings SET quantity = quantity - ? WHERE operator_id = ? AND part_name = ? COLLATE NOCASE", (quantity, operator_id, part_name))
                    result = {"status": "SUCCESS", "action": "return", "part_name": part_name, "quantity": quantity, "remaining_stock": part_row["stock"] + quantity}
            else:
                result = {"status": "REFUSED", "reason": "Action must be borrow or return."}
            self._insert_audit(connection, event_id, thread_id, {"tool": "borrow_or_return_part", "operator_id": operator_id, **result})
            return result

    def check_booking(self, bay_id: str, slot: str, start_minute: int, end_minute: int, exclude_booking_id: str | None = None) -> list[dict[str, Any]] | None:
        with self._lock, self._connect() as connection:
            bay = connection.execute("SELECT * FROM bays WHERE bay_id = ? COLLATE NOCASE", (bay_id,)).fetchone()
            if not bay:
                return None
            sql = "SELECT * FROM bookings WHERE bay_id = ? COLLATE NOCASE AND start_minute < ? AND end_minute > ?"
            params: list[Any] = [bay_id, end_minute, start_minute]
            if exclude_booking_id:
                sql += " AND booking_id != ?"
                params.append(exclude_booking_id)
            conflicts = [dict(row) for row in connection.execute(sql, params)]
            return conflicts

    def record_booking(self, operator_id: str, bay_id: str, slot: str, start_minute: int, end_minute: int, hours: int, priority: int, booking_id: str, thread_id: str) -> dict[str, Any]:
        with self._transaction() as connection:
            existing_booking = connection.execute("SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)).fetchone()
            if existing_booking:
                return {"status": "SUCCESS", "booking_id": booking_id, "bay_id": existing_booking["bay_id"], "slot": existing_booking["slot"], "hours": existing_booking["hours"], "priority": existing_booking["priority"], "idempotent_replay": True}
            if not connection.execute("SELECT 1 FROM operators WHERE operator_id = ?", (operator_id,)).fetchone():
                result = {"status": "REFUSED", "reason": f"Unknown operator: {operator_id}."}
            elif not connection.execute("SELECT 1 FROM bays WHERE bay_id = ? COLLATE NOCASE", (bay_id,)).fetchone():
                result = {"status": "REFUSED", "reason": f"Unknown bay: {bay_id}."}
            else:
                conflicts = connection.execute(
                    "SELECT booking_id, bay_id, slot, hours, operator_id, priority FROM bookings WHERE bay_id = ? COLLATE NOCASE AND start_minute < ? AND end_minute > ?",
                    (bay_id, end_minute, start_minute),
                ).fetchall()
                if conflicts:
                    result = {"status": "CONTENTION", "reason": "The requested time overlaps an existing booking.", "conflicts": [dict(row) for row in conflicts]}
                else:
                    connection.execute(
                        "INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (booking_id, bay_id, slot, start_minute, end_minute, hours, operator_id, priority, thread_id, _utc_now()),
                    )
                    result = {"status": "SUCCESS", "booking_id": booking_id, "bay_id": bay_id, "slot": slot, "hours": hours, "priority": priority}
            self._insert_audit(connection, f"{booking_id}:{uuid.uuid4()}", thread_id, {"tool": "book_bay", "operator_id": operator_id, **result})
            return result

    def relocate_booking(self, booking_id: str, slot: str, start_minute: int, end_minute: int) -> dict[str, Any]:
        with self._transaction() as connection:
            booking = connection.execute("SELECT * FROM bookings WHERE booking_id = ?", (booking_id,)).fetchone()
            if not booking:
                return {"status": "REFUSED", "reason": "The booking selected for relocation no longer exists."}
            conflicts = connection.execute(
                "SELECT booking_id FROM bookings WHERE bay_id = ? AND booking_id != ? AND start_minute < ? AND end_minute > ?",
                (booking["bay_id"], booking_id, end_minute, start_minute),
            ).fetchall()
            if conflicts:
                return {"status": "CONTENTION", "reason": "The alternative slot is already occupied."}
            connection.execute(
                "UPDATE bookings SET slot = ?, start_minute = ?, end_minute = ? WHERE booking_id = ?",
                (slot, start_minute, end_minute, booking_id),
            )
            return {"status": "SUCCESS", "booking_id": booking_id, "bay_id": booking["bay_id"], "slot": slot}

    def place_order(self, department: str, part_name: str, quantity: int, unit_price_inr: int, order_id: str, thread_id: str) -> dict[str, Any]:
        if quantity <= 0 or unit_price_inr < 0:
            return {"status": "REFUSED", "reason": "Quantity must be positive and unit price cannot be negative."}
        total = quantity * unit_price_inr
        with self._transaction() as connection:
            existing_order = connection.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing_order:
                return {"status": "SUCCESS", "order_id": order_id, "part_name": existing_order["part_name"], "quantity": existing_order["quantity"], "total_inr": existing_order["total_inr"], "idempotent_replay": True}
            budget = connection.execute("SELECT * FROM budgets WHERE department = ? COLLATE NOCASE", (department,)).fetchone()
            from backend.rules_config import snapshot_rules

            threshold = snapshot_rules()["APPROVAL_THRESHOLD_INR"]
            if not budget:
                result = {"status": "REFUSED", "reason": f"No budget exists for department {department}."}
            elif total > threshold and not connection.execute("SELECT approved FROM approvals WHERE order_id = ? AND approved = 1", (order_id,)).fetchone():
                result = {"status": "APPROVAL_REQUIRED", "reason": f"Chief approval is required for an order above ₹{threshold:,}.", "total_inr": total, "threshold_inr": threshold}
            elif budget["total_inr"] - budget["spent_inr"] < total:
                result = {"status": "REFUSED", "reason": f"The {department} budget has insufficient remaining funds for ₹{total:,}."}
            else:
                connection.execute("UPDATE budgets SET spent_inr = spent_inr + ? WHERE department = ? COLLATE NOCASE", (total, department))
                connection.execute(
                    "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (order_id, department, part_name, quantity, unit_price_inr, total, _utc_now()),
                )
                result = {"status": "SUCCESS", "order_id": order_id, "part_name": part_name, "quantity": quantity, "total_inr": total}
            event_id = order_id if result["status"] == "SUCCESS" else f"{order_id}:{result['status']}:{uuid.uuid4()}"
            self._insert_audit(connection, event_id, thread_id, {"tool": "place_order", "department": department, **result})
            return result

    def record_approval(self, order_id: str, approved: bool, approver: str, thread_id: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO approvals(order_id, approved, approver, created_at) VALUES (?, ?, ?, ?) ON CONFLICT(order_id) DO UPDATE SET approved = excluded.approved, approver = excluded.approver, created_at = excluded.created_at",
                (order_id, int(approved), approver, _utc_now()),
            )
            self._insert_audit(connection, f"approval:{order_id}:{uuid.uuid4()}", thread_id, {"tool": "chief_approval", "order_id": order_id, "approved": approved, "approver": approver})

    def record_audit(self, tool: str, thread_id: str, result: dict[str, Any], event_id: str | None = None) -> None:
        with self._transaction() as connection:
            self._insert_audit(connection, event_id or str(uuid.uuid4()), thread_id, {"tool": tool, **result})

    @staticmethod
    def _insert_audit(connection: sqlite3.Connection, event_id: str, thread_id: str, event: dict[str, Any]) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO audit_log(event_id, thread_id, created_at, event_json) VALUES (?, ?, ?, ?)",
            (event_id, thread_id, _utc_now(), _json(event)),
        )

    def audit_log(self, limit: int = 100, thread_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            if thread_id:
                rows = connection.execute("SELECT sequence, created_at, thread_id, event_json FROM audit_log WHERE thread_id = ? ORDER BY sequence DESC LIMIT ?", (thread_id, limit)).fetchall()
            else:
                rows = connection.execute("SELECT sequence, created_at, thread_id, event_json FROM audit_log ORDER BY sequence DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in reversed(rows):
            entry = dict(row)
            entry["event"] = json.loads(entry.pop("event_json"))
            result.append(entry)
        return result

    def save_rules(self, rules: dict[str, Any]) -> None:
        with self._transaction() as connection:
            connection.execute("DELETE FROM rule_values")
            connection.executemany("INSERT INTO rule_values(rule_key, value_json) VALUES (?, ?)", [(key, _json(value)) for key, value in rules.items()])

    def load_rules(self) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            rows = connection.execute("SELECT rule_key, value_json FROM rule_values").fetchall()
        return {row["rule_key"]: json.loads(row["value_json"]) for row in rows} or dict(DEFAULT_RULES)


@lru_cache(maxsize=1)
def get_store() -> LabStore:
    """Share one store object and its process lock across the app."""
    return LabStore()

