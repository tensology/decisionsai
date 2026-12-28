"""Coordinator-owned Relay reservations in the project DB. All amounts are micro-USD."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class BudgetExceeded(ValueError):
    pass


def amount(n):
    if type(n) is not int or not 0 <= n < 2**63:
        raise ValueError("missing or invalid micro-USD bound")
    return n


class RelayBudget:
    def __init__(self, db_path, account, cap):
        self.path = Path(db_path)
        self.account = account
        self.cap = amount(cap)
        if not account:
            raise ValueError("missing budget identity")
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS relay_caps (
                account TEXT PRIMARY KEY, cap INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_calls (
                account TEXT, call_id TEXT, maximum INTEGER NOT NULL, quote TEXT NOT NULL,
                settled INTEGER, outcome TEXT, PRIMARY KEY(account,call_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS relay_candidates (
                account TEXT, attempt TEXT, manifest TEXT, patch BLOB, PRIMARY KEY(account,attempt))""")
            db.execute("INSERT OR IGNORE INTO relay_caps VALUES (?,?)", (account, self.cap))
            if db.execute("SELECT cap FROM relay_caps WHERE account=?", (account,)).fetchone()[0] != self.cap:
                raise ValueError("budget cap is immutable")

    @contextmanager
    def _write(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def reserve(self, call_id, maximum, **quote):
        """A duplicate ID never authorizes another invocation, even after settlement."""
        maximum = amount(maximum)
        if not call_id:
            raise ValueError("missing call ID")
        with self._write() as db:
            used = db.execute("""SELECT COALESCE(SUM(COALESCE(settled,maximum)),0)
                FROM relay_calls WHERE account=?""", (self.account,)).fetchone()[0]
            if used + maximum > self.cap:
                raise BudgetExceeded("insufficient budget after active reservations")
            if "experiment_cap" in quote:
                spent = db.execute("""SELECT COALESCE(SUM(COALESCE(settled,maximum)),0)
                    FROM relay_calls WHERE account=? AND json_extract(quote,'$.attempt')=?
                    AND json_extract(quote,'$.experiment_cap') IS NOT NULL""",
                    (self.account, quote["attempt"])).fetchone()[0]
                if spent + maximum > amount(quote["experiment_cap"]):
                    raise BudgetExceeded("experiment cap exceeded")
            try:
                db.execute("INSERT INTO relay_calls VALUES (?,?,?,?,NULL,NULL)",
                           (self.account, call_id, maximum, json.dumps(quote, sort_keys=True)))
            except sqlite3.IntegrityError as exc:
                raise ValueError("duplicate invocation") from exc

    def settle(self, call_id, cost, **outcome):
        cost = amount(cost)
        payload = json.dumps(outcome, sort_keys=True)
        with self._write() as db:
            row = db.execute("""SELECT maximum,settled,outcome FROM relay_calls
                WHERE account=? AND call_id=?""", (self.account, call_id)).fetchone()
            if not row or cost > row[0]:
                raise ValueError("unknown reservation or charge exceeds quote")
            if row[1] is not None:
                if row[1:] != (cost, payload):
                    raise ValueError("conflicting provider callback")
                return False
            db.execute("UPDATE relay_calls SET settled=?,outcome=? WHERE account=? AND call_id=?",
                       (cost, payload, self.account, call_id))
            return True

    def receipt(self, attempt=None):
        with self._write() as db:
            rows = db.execute("""SELECT call_id,maximum,quote,settled,outcome FROM relay_calls
                WHERE account=? ORDER BY rowid""", (self.account,)).fetchall()
        calls = [{"call_id": key, "max_microusd": maximum, "quote": json.loads(quote),
                  "cost_microusd": cost, "outcome": json.loads(outcome) if outcome else None}
                 for key, maximum, quote, cost, outcome in rows]
        reserved = sum(row[1] for row in rows if row[3] is None)
        spent = sum(row[3] or 0 for row in rows)
        return dict(account=self.account, cap_microusd=self.cap, spent_microusd=spent,
                    reserved_microusd=reserved, available_microusd=self.cap - spent - reserved,
                    calls=[c for c in calls if not attempt or c["quote"].get("attempt") == attempt])

    def save_candidate(self, attempt, manifest, patch):
        with self._write() as db:
            db.execute("INSERT INTO relay_candidates VALUES (?,?,?,?)",
                       (self.account, attempt, json.dumps(manifest, sort_keys=True), patch))

    def candidate(self, attempt):
        with self._write() as db:
            row = db.execute("SELECT manifest,patch FROM relay_candidates WHERE account=? AND attempt=?",
                             (self.account, attempt)).fetchone()
        if row is None:
            raise KeyError(attempt)
        return json.loads(row[0]), row[1]
