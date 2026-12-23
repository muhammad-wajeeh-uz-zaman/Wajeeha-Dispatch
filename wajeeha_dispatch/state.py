from __future__ import annotations

import json
import threading

from .util import atomic_write_text, read_json


class State:
    """Small persistent state: processed Message-IDs and the IMAP UID baseline."""

    MAX_IDS = 3000

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.data = read_json(path, {}) or {}
        self.data.setdefault("seen_ids", [])
        self.data.setdefault("imap", {})

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps(self.data))

    def seen(self, message_id: str) -> bool:
        with self._lock:
            return bool(message_id) and message_id in self.data["seen_ids"]

    def mark_seen(self, message_id: str) -> None:
        if not message_id:
            return
        with self._lock:
            ids = self.data["seen_ids"]
            if message_id not in ids:
                ids.append(message_id)
                if len(ids) > self.MAX_IDS:
                    del ids[: len(ids) - self.MAX_IDS]
                self._save()

    def get_imap(self, mailbox: str) -> dict:
        with self._lock:
            return dict(self.data["imap"].get(mailbox, {}))

    def set_imap(self, mailbox: str, **fields) -> None:
        with self._lock:
            cur = self.data["imap"].setdefault(mailbox, {})
            cur.update(fields)
            self._save()
