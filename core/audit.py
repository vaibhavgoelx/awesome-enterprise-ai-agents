"""Append-only, hash-chained audit log stored as JSONL (standard library only).

Each line is one JSON record. ``hash`` is the SHA-256 of the record as canonical
JSON (sorted keys, ``hash`` excluded); ``prev_hash`` is the previous record's
``hash`` (``"GENESIS"`` for the first). Editing, removing or reordering a line
breaks the chain, which ``verify()`` detects. The file is only ever appended to.

Known limits:
- Truncation at the end goes undetected: the shortened chain is still valid.
- A full rewrite with recomputed hashes passes ``verify()``.
Fix (planned): anchor the latest hash in a separate store or a signed checkpoint.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "GENESIS"


def _canonical(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


class AuditLog:
    """Append-only JSONL audit log with a SHA-256 hash chain."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._seq = 0
        self._last_hash = GENESIS
        for record in self._read():  # resume the chain from an existing log
            self._seq = record.get("seq", self._seq)
            self._last_hash = record.get("hash", self._last_hash)

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def record(
        self,
        run_id: str,
        agent: str,
        event: str,
        tool: str | None = None,
        input: Any = None,
        output: Any = None,
        decision: Any = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        """Append one record and return it. Values must be JSON-serialisable."""
        with self._lock:
            rec: dict[str, Any] = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "seq": self._seq + 1,
                "run_id": run_id,
                "agent": agent,
                "event": event,
                "tool": tool,
                "input": input,
                "output": output,
                "decision": decision,
                "actor": actor,
                "prev_hash": self._last_hash,
            }
            rec["hash"] = _hash(rec)
            line = _canonical(rec) + "\n"  # serialise before touching the file
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            self._seq, self._last_hash = rec["seq"], rec["hash"]
            return rec

    def verify(self) -> tuple[bool, int | None]:
        """Return ``(True, None)`` if the chain is intact, else ``(False, n)``
        where ``n`` is the 1-based position of the first record that breaks it
        (altered, deleted, reordered or unparsable)."""
        if not self.path.exists():
            return True, None
        prev = GENESIS
        with self.path.open("r", encoding="utf-8") as f:
            lines = [line for line in f if line.strip()]
        for expected_seq, line in enumerate(lines, start=1):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                return False, expected_seq
            if (
                not isinstance(rec, dict)
                or rec.get("seq") != expected_seq
                or rec.get("prev_hash") != prev
                or rec.get("hash") != _hash(rec)
            ):
                return False, expected_seq
            prev = rec["hash"]
        return True, None

    def replay(self, run_id: str) -> list[dict[str, Any]]:
        """Return all records for ``run_id`` in the order they were written."""
        return sorted(
            (r for r in self._read() if r.get("run_id") == run_id),
            key=lambda r: r["seq"],
        )
