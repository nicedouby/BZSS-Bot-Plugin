from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_PATH = PLUGIN_DIR / "data" / "processed_events.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _positive_int(value: object, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _positive_float(value: object, default: float) -> float:
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return default


class EventDeduplicator:
    """Persist terminal event states so reconnects cannot duplicate broadcasts."""

    TERMINAL_STATUSES: ClassVar[set[str]] = {
        "delivered",
        "partially_delivered",
    }

    def __init__(
        self,
        state_path: str | Path = DEFAULT_STATE_PATH,
        *,
        limit: int = 500,
        ttl_hours: float = 168,
        processing_timeout_seconds: float = 600,
        logger: Callable[[str, str], None] | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.limit = _positive_int(limit, 500)
        self.ttl_hours = _positive_float(ttl_hours, 168.0)
        self.processing_timeout_seconds = max(
            30.0, _positive_float(processing_timeout_seconds, 600.0)
        )
        self.logger = logger
        self.events: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._loaded = False

    def _log(self, level: str, message: str) -> None:
        if callable(self.logger):
            self.logger(level, f"[deduplicator] {message}")

    async def load(self) -> None:
        async with self._lock:
            if self._loaded:
                return
            await asyncio.to_thread(self._load_sync)
            self._loaded = True
            changed = self._prune_unlocked()
            if changed:
                await asyncio.to_thread(self._save_sync)

    def _load_sync(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.state_path.exists():
            self.events = {}
            self._save_sync()
            return
        try:
            parsed = json.loads(self.state_path.read_text(encoding="utf-8"))
            events = parsed.get("events") if isinstance(parsed, dict) else None
            self.events = events if isinstance(events, dict) else {}
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            timestamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
            backup = self.state_path.with_name(
                f"{self.state_path.name}.corrupt.{timestamp}"
            )
            try:
                os.replace(self.state_path, backup)
                self._log("WARN", f"损坏状态文件已备份到 {backup.name}")
            except OSError:
                self._log("WARN", "状态文件损坏且无法备份，将重新创建")
            self.events = {}
            self._save_sync()
            self._log("WARN", f"状态文件解析失败: {error}")

    def _save_sync(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(f"{self.state_path.name}.tmp")
        payload = {"events": self.events}
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temporary, self.state_path)

    def _is_processing_fresh(self, record: dict[str, Any]) -> bool:
        if record.get("status") != "processing":
            return False
        updated_at = _parse_datetime(
            record.get("updatedAt") or record.get("processedAt")
        )
        if updated_at is None:
            return False
        age = (_utc_now() - updated_at).total_seconds()
        return age < self.processing_timeout_seconds

    def is_processed(self, event_id: str) -> bool:
        record = self.events.get(str(event_id or ""))
        return bool(
            isinstance(record, dict) and record.get("status") in self.TERMINAL_STATUSES
        )

    async def claim(self, event_id: str) -> bool:
        """Atomically claim an event unless it is complete or actively processing."""
        normalized = str(event_id or "").strip()
        if not normalized:
            return False
        await self.load()
        async with self._lock:
            record = self.events.get(normalized)
            if isinstance(record, dict):
                if record.get("status") in self.TERMINAL_STATUSES:
                    return False
                if self._is_processing_fresh(record):
                    return False
            now = _utc_now().isoformat()
            self.events[normalized] = {
                "status": "processing",
                "processedAt": now,
                "updatedAt": now,
            }
            self._prune_unlocked()
            await asyncio.to_thread(self._save_sync)
            return True

    async def mark_processing(self, event_id: str) -> None:
        normalized = str(event_id or "").strip()
        if not normalized:
            return
        await self.load()
        async with self._lock:
            now = _utc_now().isoformat()
            self.events[normalized] = {
                "status": "processing",
                "processedAt": now,
                "updatedAt": now,
            }
            self._prune_unlocked()
            await asyncio.to_thread(self._save_sync)

    async def mark_delivered(
        self,
        event_id: str,
        result: dict[str, Any] | None = None,
        *,
        partial: bool = False,
    ) -> None:
        await self._mark(
            event_id,
            "partially_delivered" if partial else "delivered",
            result=result,
        )

    async def mark_failed(self, event_id: str, error: object) -> None:
        await self._mark(event_id, "failed", error=str(error or "unknown error"))

    async def _mark(
        self,
        event_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        normalized = str(event_id or "").strip()
        if not normalized:
            return
        await self.load()
        async with self._lock:
            now = _utc_now().isoformat()
            record: dict[str, Any] = {
                "status": status,
                "processedAt": now,
                "updatedAt": now,
            }
            if result is not None:
                record["result"] = result
            if error:
                record["error"] = error
            self.events[normalized] = record
            self._prune_unlocked()
            await asyncio.to_thread(self._save_sync)

    async def prune(self) -> None:
        await self.load()
        async with self._lock:
            if self._prune_unlocked():
                await asyncio.to_thread(self._save_sync)

    def _prune_unlocked(self) -> bool:
        changed = False
        cutoff = _utc_now() - timedelta(hours=self.ttl_hours)
        for event_id, record in list(self.events.items()):
            if not isinstance(record, dict):
                self.events.pop(event_id, None)
                changed = True
                continue
            processed_at = _parse_datetime(
                record.get("updatedAt") or record.get("processedAt")
            )
            if processed_at is not None and processed_at < cutoff:
                self.events.pop(event_id, None)
                changed = True

        if len(self.events) > self.limit:
            ordered = sorted(
                self.events.items(),
                key=lambda item: (
                    _parse_datetime(
                        item[1].get("updatedAt") or item[1].get("processedAt")
                    )
                    or datetime.min.replace(tzinfo=timezone.utc)
                ),
            )
            for event_id, _ in ordered[: len(self.events) - self.limit]:
                self.events.pop(event_id, None)
                changed = True
        return changed
