"""Deliberate deviations: names the user keeps although the templates differ.

An entity is keyed by its registry ID, which survives renames; a device,
and a device's Zigbee2MQTT name, by its device ID. The planner keeps a
deviated entity's ID and name, and a deviated device's name, unless the user
edits that very name; a kept Zigbee2MQTT name is no longer synced. Each entry
records what the name was when it was marked and an optional note.
"""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
from typing import Any, Optional

from atomic_json import write_json_atomic

logger = logging.getLogger(__name__)

KINDS = ("entities", "devices", "z2m")
MAX_NOTE_LENGTH = 500


class DeviationStore:
    """Persistent set of deliberately deviating entities and devices.

    Without ``storage_path`` the store lives in memory only (tests, tools).
    """

    def __init__(self, storage_path: Optional[str] = None) -> None:
        self.storage_path = Path(storage_path) if storage_path else None
        self._lock = threading.RLock()
        self.data = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        data: dict[str, dict[str, Any]] = {kind: {} for kind in KINDS}
        if self.storage_path and self.storage_path.exists():
            try:
                with open(self.storage_path, "r", encoding="utf-8") as file:
                    stored = json.load(file)
                for kind in KINDS:
                    if isinstance(stored.get(kind), dict):
                        data[kind] = stored[kind]
            except (json.JSONDecodeError, OSError, AttributeError) as error:
                logger.error("Error loading deviations: %s", error)
        return data

    def _write(self, candidate: dict[str, dict[str, Any]]) -> None:
        if self.storage_path:
            write_json_atomic(self.storage_path, candidate)
        self.data = candidate

    def has(self, kind: str, key: Optional[str]) -> bool:
        return bool(key) and key in self.data.get(kind, {})

    def has_entity(self, registry_id: Optional[str]) -> bool:
        return self.has("entities", registry_id)

    def has_device(self, device_id: Optional[str]) -> bool:
        return self.has("devices", device_id)

    def has_z2m(self, device_id: Optional[str]) -> bool:
        return self.has("z2m", device_id)

    def mark(self, kind: str, key: str, details: Optional[dict[str, Any]] = None) -> None:
        """Mark ``key`` as deliberate, recording ``details`` such as its name."""
        self.mark_many(kind, {key: details or {}})

    def mark_many(self, kind: str, entries: dict[str, dict[str, Any]]) -> None:
        """Mark several keys at once; a note given earlier is kept."""
        self._check_kind(kind)
        marked_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            current = self.data[kind]
            updated = dict(current)
            for key, details in entries.items():
                note = current.get(key, {}).get("note")
                updated[key] = {**({"note": note} if note else {}), **details, "marked_at": marked_at}
            self._write({**self.data, kind: updated})

    def set_note(self, kind: str, key: str, note: str) -> bool:
        """Store a note explaining why ``key`` is kept; return whether it is marked."""
        self._check_kind(kind)
        note = (note or "").strip()[:MAX_NOTE_LENGTH]
        with self._lock:
            if key not in self.data[kind]:
                return False
            entry = {k: v for k, v in self.data[kind][key].items() if k != "note"}
            if note:
                entry["note"] = note
            self._write({**self.data, kind: {**self.data[kind], key: entry}})
        return True

    @staticmethod
    def _check_kind(kind: str) -> None:
        if kind not in KINDS:
            raise ValueError(f"Unknown deviation kind {kind!r}")

    def unmark(self, kind: str, key: str) -> bool:
        """Forget one deviation; return whether it existed."""
        return self.unmark_many(kind, [key]) == 1

    def unmark_many(self, kind: str, keys: list[str]) -> int:
        """Forget several deviations; return how many existed."""
        self._check_kind(kind)
        with self._lock:
            remaining = {k: v for k, v in self.data[kind].items() if k not in set(keys)}
            removed = len(self.data[kind]) - len(remaining)
            if removed:
                self._write({**self.data, kind: remaining})
        return removed

    def clear(self) -> int:
        """Forget every deviation; return how many there were."""
        with self._lock:
            count = sum(len(self.data[kind]) for kind in KINDS)
            self._write({kind: {} for kind in KINDS})
        return count

    def all(self) -> dict[str, dict[str, Any]]:
        return {kind: dict(self.data[kind]) for kind in KINDS}
