"""Tamper-evident audit ledger.

Every decision step (and every human review action) is persisted as a row whose
MAC covers its own content **and the previous row's MAC** (HMAC-SHA256). Editing,
deleting, inserting or re-ordering any row breaks every MAC after it, which
:meth:`AuditLedger.verify` detects.

What this does and does not guarantee (see ``SECURITY.md``):

* The MAC is keyed (``AUDIT_HMAC_KEY``), so someone who can only edit the SQLite
  file cannot recompute a valid chain — a plain hash chain would not give that.
* Someone who also steals the key can forge history. Keep the key outside the
  database host (secret manager / environment) and, for stronger guarantees,
  periodically publish the latest MAC (the "head") somewhere append-only.
* It detects tampering; it does not prevent deletion of the *tail* unless the
  head is anchored elsewhere (``GET /api/audit/verify`` returns the head).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any

from live_underwriter.db import DEFAULT_DB_PATH
from live_underwriter.logging_conf import get_logger

logger = get_logger(__name__)

GENESIS = "0" * 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_chain (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id   TEXT NOT NULL,
    stage     TEXT NOT NULL,
    payload   TEXT NOT NULL,      -- canonical JSON of the entry
    prev_mac  TEXT NOT NULL,
    mac       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_chain_case ON audit_chain(case_id);
"""

_write_lock = threading.Lock()


def _load_key(db_path: Path) -> bytes:
    """Return the HMAC key from ``AUDIT_HMAC_KEY`` or a generated local key file."""
    env = os.getenv("AUDIT_HMAC_KEY", "")
    if env:
        if len(env) < 32:
            raise ValueError("AUDIT_HMAC_KEY must be at least 32 characters")
        return env.encode()
    key_file = db_path.parent / "audit.key"
    if key_file.exists():
        return key_file.read_bytes().strip()
    logger.warning(
        "AUDIT_HMAC_KEY not set: generated a local key at %s. Set AUDIT_HMAC_KEY in "
        "production and keep it separate from the database.", key_file.name,
    )
    key = secrets.token_hex(32).encode()
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


def _canonical(entry: dict[str, Any]) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


class AuditLedger:
    """Append-only, HMAC-chained audit log stored next to the main database."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._key = _load_key(self.db_path)
        self._conn = sqlite3.connect(str(self.db_path), timeout=10, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def _mac(self, prev_mac: str, case_id: str, stage: str, payload: str) -> str:
        msg = f"{prev_mac}\x1f{case_id}\x1f{stage}\x1f{payload}".encode()
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def append(self, case_id: str, entries: list[dict[str, Any]]) -> str:
        """Append ``entries`` for ``case_id``; returns the new head MAC."""
        with _write_lock:
            self._conn.execute("BEGIN IMMEDIATE")  # serialise writers across processes
            try:
                row = self._conn.execute("SELECT mac FROM audit_chain ORDER BY id DESC LIMIT 1").fetchone()
                prev = row["mac"] if row else GENESIS
                for entry in entries:
                    payload = _canonical(entry)
                    stage = str(entry.get("stage", ""))
                    mac = self._mac(prev, case_id, stage, payload)
                    self._conn.execute(
                        "INSERT INTO audit_chain (case_id, stage, payload, prev_mac, mac) VALUES (?,?,?,?,?)",
                        (case_id, stage, payload, prev, mac),
                    )
                    prev = mac
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return prev

    def trail(self, case_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, payload, mac FROM audit_chain WHERE case_id = ? ORDER BY id", (case_id,)
        ).fetchall()
        return [{"id": r["id"], "mac": r["mac"], **json.loads(r["payload"])} for r in rows]

    def verify(self) -> dict[str, Any]:
        """Recompute the whole chain. Returns ``{ok, checked, head, first_bad_id}``."""
        prev = GENESIS
        checked = 0
        for r in self._conn.execute("SELECT * FROM audit_chain ORDER BY id"):
            expected = self._mac(prev, r["case_id"], r["stage"], r["payload"])
            if r["prev_mac"] != prev or not hmac.compare_digest(r["mac"], expected):
                return {"ok": False, "checked": checked, "head": prev, "first_bad_id": r["id"]}
            prev = r["mac"]
            checked += 1
        return {"ok": True, "checked": checked, "head": prev, "first_bad_id": None}
