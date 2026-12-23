"""SQLite-backed translation and reverse-mapping cache (fail-open)."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from pathlib import Path

from . import config


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def translation_key(namespace: str, direction: str, text: str) -> str:
    return f"tr:{namespace}:{direction}:{sha256_hex(text)}"


def reverse_key(translated_text: str) -> str:
    return f"rev:{sha256_hex(translated_text)}"


class TranslationCache:
    """In-memory + optional SQLite key/value cache.

    Cache failures (read-only DB, locked DB, bad path) never break the
    translation pipeline; they silently degrade to in-memory/no cache.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self._mem: dict[str, str] = {}
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                conn = sqlite3.connect(str(self.path), timeout=5, check_same_thread=False)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, ts REAL NOT NULL)"
                )
                conn.commit()
                try:
                    os.chmod(self.path, 0o600)
                except Exception:
                    pass
                self._conn = conn
            except Exception:
                self._conn = None

    @classmethod
    def default(cls) -> "TranslationCache":
        return cls(config.cache_path())

    def get(self, key: str) -> str | None:
        with self._lock:
            if key in self._mem:
                return self._mem[key]
            if self._conn is not None:
                try:
                    row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
                    if row is not None:
                        self._mem[key] = row[0]
                        return row[0]
                except Exception:
                    pass
            return None

    def put(self, key: str, value: str) -> None:
        with self._lock:
            self._mem[key] = value
            if self._conn is not None:
                try:
                    self._conn.execute(
                        "INSERT INTO kv(k,v,ts) VALUES(?,?,?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v, ts=excluded.ts",
                        (key, value, time.time()),
                    )
                    self._conn.commit()
                except Exception:
                    pass

    # Convenience helpers -------------------------------------------------
    def get_translation(self, namespace: str, direction: str, text: str) -> str | None:
        return self.get(translation_key(namespace, direction, text))

    def put_translation(self, namespace: str, direction: str, text: str, translated: str) -> None:
        self.put(translation_key(namespace, direction, text), translated)

    def get_original(self, translated_text: str) -> str | None:
        return self.get(reverse_key(translated_text))

    def put_original(self, translated_text: str, original_text: str) -> None:
        self.put(reverse_key(translated_text), original_text)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
