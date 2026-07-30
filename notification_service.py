from __future__ import annotations

from collections.abc import Callable
from typing import Any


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
    payload = event if isinstance(event, dict) else {}
    data = _event_data(payload)
    simulated = _as_bool(data.get("simulated", payload.get("simulated", False)))
    server = _clean_text(data.get("serverName") or data.get("serverId"))
    map_name = _clean_text(data.get("map")) or "未知地图"
    layer = _clean_text(data.get("layer")) or "未知图层"
    mode = _clean_text(data.get("mode")) or "未知模式"
    winner = _clean_text(data.get("winner")) or "结果待确认"

    lines: list[str] = []
    if simulated:
        lines.append("【测试消息 / 非真实对局】")
    lines.extend(
        [
            "【BZSS 对局结束】",
            "",
            f"服务器：{server or '未知服务器'}",
            f"地图：{map_name}",
            f"图层：{layer}",
            f"模式：{mode}",
            f"胜利方：{winner}",
        ]
    )

    players = data.get("players")
    if isinstance(players, (int, float)) and not isinstance(players, bool):
        lines.append(f"参战人数：{int(players)}")
    elif isinstance(players, str) and players.strip().isdigit():
        lines.append(f"参战人数：{int(players.strip())}")

    lines.extend(
        [
            "",
            "结束快照已生成。"
            if _as_bool(data.get("snapshotReady"))
            else "结束快照正在生成。",
        ]
    )
    return "\n".join(lines)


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

    def _message_chain(self, text: str):
        if self.message_chain_factory is not None:
            return self.message_chain_factory(text)
        from astrbot.api.event import MessageChain

        return MessageChain().message(text)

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
            # Empty targets are terminal configuration skips, not retryable failures.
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
        results: list[dict[str, Any]] = []
        for target in targets:
            try:
                await self.context.send_message(target, self._message_chain(message))
                target_result = {"target": target, "ok": True, "error": None}
                self._log("INFO", f"发送成功 eventId={event_id} target={target}")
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
            # Delivery is already persisted; ACK failure must never trigger a resend.
            self._log("WARN", f"ACK 异常 eventId={event_id} error={ack_error}")
