from __future__ import annotations

from collections.abc import Callable
from typing import Any


MATCH_END_MESSAGE = "对局已经结束啦。"


def _clean_text(value: object) -> str:
    return str(value or "").strip()


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    if value is None:
        return default
    return bool(value)


def _event_data(event: object) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {}
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def resolve_event_id(event: object) -> str:
    if not isinstance(event, dict):
        return "match.finished:::"
    direct = _clean_text(event.get("eventId"))
    if direct:
        return direct
    data = _event_data(event)
    return ":".join(
        [
            _clean_text(event.get("type") or "match.finished"),
            _clean_text(data.get("serverId")),
            _clean_text(data.get("roundKey")),
            _clean_text(event.get("time") or data.get("time")),
        ]
    )


def build_match_end_text(event: object) -> str:
    del event
    return MATCH_END_MESSAGE


class MatchEndNotificationService:
    def __init__(
        self,
        context,
        config,
        deduplicator,
        bridge_client,
        *,
        message_chain_factory: Callable[[str], object] | None = None,
    ) -> None:
        self.context = context
        self.config = config
        self.deduplicator = deduplicator
        self.bridge_client = bridge_client
        self.message_chain_factory = message_chain_factory

    def _log(self, level: str, message: str) -> None:
        self.bridge_client.log(level, f"[notification] {message}")

    def _targets(self) -> list[str]:
        configured = self.config.get("match_end_targets", [])
        if not isinstance(configured, list):
            return []
        targets: list[str] = []
        for value in configured:
            target = _clean_text(value)
            if target and target not in targets:
                targets.append(target)
        return targets

    def _message_chain(self, text: str, image_path: str | None = None):
        if self.message_chain_factory is not None:
            return self.message_chain_factory(text)

        from astrbot.api.event import MessageChain

        chain = MessageChain().message(text)
        if image_path:
            chain.file_image(image_path)
        return chain

    async def _download_snapshot_image(
        self,
        event_id: str,
        snapshot_id: str,
        snapshot_ready: bool,
    ) -> str | None:
        if not _as_bool(self.config.get("match_end_send_image", False), False):
            return None
        if not snapshot_ready or not snapshot_id:
            self._log(
                "WARN",
                f"结束快照未就绪，图片发送已跳过 eventId={event_id}",
            )
            return None

        try:
            snapshot = await self.bridge_client.download_end_snapshot(
                snapshot_id,
                combined=False,
                page=0,
            )
        except Exception as error:
            self._log(
                "ERROR",
                f"结束快照下载异常 eventId={event_id} snapshotId={snapshot_id} error={error}",
            )
            return None

        image_path = _clean_text(snapshot.get("file_path")) if isinstance(snapshot, dict) else ""
        if image_path:
            self._log(
                "INFO",
                f"结束快照首图下载成功 eventId={event_id} snapshotId={snapshot_id} path={image_path}",
            )
            return image_path

        self._log(
            "ERROR",
            "结束快照首图下载失败 "
            f"eventId={event_id} snapshotId={snapshot_id} "
            f"status={snapshot.get('status') if isinstance(snapshot, dict) else '-'} "
            f"error={snapshot.get('message') if isinstance(snapshot, dict) else snapshot}",
        )
        return None

    async def handle_match_finished(self, event: object) -> dict[str, Any]:
        if not _as_bool(self.config.get("match_end_notification_enabled", True), True):
            return {"ok": False, "skipped": "disabled"}
        if not isinstance(event, dict) or event.get("type") != "match.finished":
            return {"ok": False, "skipped": "unsupported_event"}

        event_id = resolve_event_id(event)
        data = _event_data(event)
        simulated = _as_bool(data.get("simulated", event.get("simulated", False)))
        claimed = await self.deduplicator.claim(event_id)
        if not claimed:
            self._log("INFO", f"重复事件已跳过 eventId={event_id}")
            return {"ok": True, "duplicate": True, "eventId": event_id}

        self._log(
            "INFO",
            f"开始处理 match.finished eventId={event_id} simulated={simulated}",
        )
        targets = self._targets()
        snapshot_id = _clean_text(data.get("snapshotId"))
        if not targets:
            result = {
                "eventId": event_id,
                "delivered": False,
                "successCount": 0,
                "failureCount": 0,
                "targets": [],
                "snapshotId": snapshot_id,
                "skipped": "no_targets",
            }
            await self.deduplicator.mark_delivered(event_id, result)
            self._log("WARN", f"未配置主动播报目标 eventId={event_id}")
            await self._send_ack(
                event_id,
                delivered=False,
                targets=[],
                error="match_end_targets is empty",
            )
            return {"ok": False, **result}

        message = build_match_end_text(event)
        image_path = await self._download_snapshot_image(
            event_id,
            snapshot_id,
            _as_bool(data.get("snapshotReady", False)),
        )
        results: list[dict[str, Any]] = []
        for target in targets:
            try:
                await self.context.send_message(
                    target,
                    self._message_chain(message, image_path),
                )
                target_result = {"target": target, "ok": True, "error": None}
                self._log(
                    "INFO",
                    f"发送成功 eventId={event_id} target={target} image={'yes' if image_path else 'no'}",
                )
            except Exception as error:
                target_result = {
                    "target": target,
                    "ok": False,
                    "error": str(error),
                }
                self._log(
                    "ERROR",
                    f"发送失败 eventId={event_id} target={target} error={error}",
                )
            results.append(target_result)

        success_count = sum(1 for item in results if item["ok"])
        failure_count = len(results) - success_count
        delivered = success_count > 0
        result = {
            "eventId": event_id,
            "delivered": delivered,
            "successCount": success_count,
            "failureCount": failure_count,
            "targets": results,
            "snapshotId": snapshot_id,
            "imageSent": bool(image_path),
        }
        if delivered:
            await self.deduplicator.mark_delivered(
                event_id,
                result,
                partial=failure_count > 0,
            )
        else:
            await self.deduplicator.mark_failed(
                event_id, "all notification targets failed"
            )

        await self._send_ack(
            event_id,
            delivered=delivered,
            targets=results,
            error=None if delivered else "all notification targets failed",
        )
        return {"ok": delivered, **result}

    async def _send_ack(
        self,
        event_id: str,
        *,
        delivered: bool,
        targets: list[dict[str, Any]],
        error: str | None,
    ) -> None:
        try:
            ack = await self.bridge_client.send_event_ack(
                event_id=event_id,
                event_type="match.finished",
                received=True,
                delivered=delivered,
                targets=targets,
                error=error,
            )
            if ack.get("ok"):
                self._log("INFO", f"ACK 成功 eventId={event_id}")
            else:
                self._log(
                    "WARN",
                    f"ACK 失败 eventId={event_id} error={ack.get('message') or ack.get('error')}",
                )
        except Exception as ack_error:
            self._log("WARN", f"ACK 异常 eventId={event_id} error={ack_error}")
