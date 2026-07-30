from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge_event_listener import BridgeEventListener, websocket_url_from_base
from event_deduplicator import EventDeduplicator
from notification_service import (
    MatchEndNotificationService,
    build_match_end_text,
    resolve_event_id,
)


def match_event(event_id: str = "match:1", *, simulated: bool = False) -> dict:
    return {
        "type": "match.finished",
        "eventId": event_id,
        "time": "2026-07-30T10:17:00.000Z",
        "data": {
            "serverId": "BZSS_Main",
            "serverName": "BZSS Main Server",
            "roundKey": "round-key",
            "map": "Yehorivka",
            "layer": "Yehorivka_RAAS_v2",
            "mode": "RAAS",
            "winner": "Team 1",
            "players": 96,
            "snapshotId": "snapshot-id",
            "snapshotReady": True,
            "simulated": simulated,
        },
    }


class FakeContext:
    def __init__(self, failing_targets: set[str] | None = None) -> None:
        self.failing_targets = failing_targets or set()
        self.sent: list[tuple[str, object]] = []

    async def send_message(self, target: str, chain: object) -> None:
        if target in self.failing_targets:
            raise RuntimeError(f"cannot send to {target}")
        self.sent.append((target, chain))


class FakeBridge:
    def __init__(self, *, fail_ack: bool = False) -> None:
        self.base_url = "http://127.0.0.1:12864/api/astrbot"
        self.timeout_seconds = 1
        self.fail_ack = fail_ack
        self.acks: list[dict] = []
        self.logs: list[tuple[str, str]] = []

    def log(self, level: str, message: str) -> None:
        self.logs.append((level, message))

    async def send_event_ack(self, **payload):
        self.acks.append(payload)
        if self.fail_ack:
            raise RuntimeError("ack unavailable")
        return {"ok": True}


class MatchEndParsingTests(unittest.TestCase):
    def test_websocket_url_conversion(self) -> None:
        self.assertEqual(
            websocket_url_from_base("http://127.0.0.1:12864/api/astrbot"),
            "ws://127.0.0.1:12864/ws/astrbot",
        )
        self.assertEqual(
            websocket_url_from_base("https://panel.example/api/astrbot"),
            "wss://panel.example/ws/astrbot",
        )

    def test_match_finished_normal_format(self) -> None:
        text = build_match_end_text(match_event())
        self.assertIn("【BZSS 对局结束】", text)
        self.assertIn("地图：Yehorivka", text)
        self.assertIn("参战人数：96", text)
        self.assertIn("结束快照已生成。", text)

    def test_missing_data_does_not_crash(self) -> None:
        text = build_match_end_text({"type": "match.finished"})
        self.assertIn("未知地图", text)
        self.assertIn("结果待确认", text)

    def test_missing_event_id_uses_compatibility_id(self) -> None:
        event = match_event()
        event.pop("eventId")
        self.assertEqual(
            resolve_event_id(event),
            "match.finished:BZSS_Main:round-key:2026-07-30T10:17:00.000Z",
        )

    def test_simulated_message_is_clearly_marked(self) -> None:
        text = build_match_end_text(match_event(simulated=True))
        self.assertTrue(text.startswith("【测试消息 / 非真实对局】"))


class MatchEndServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_dir.name) / "processed_events.json"

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_service(
        self,
        *,
        context: FakeContext | None = None,
        bridge: FakeBridge | None = None,
        targets: list[str] | None = None,
    ):
        context = context or FakeContext()
        bridge = bridge or FakeBridge()
        deduplicator = EventDeduplicator(self.state_path)
        config = {
            "match_end_notification_enabled": True,
            "match_end_targets": (
                ["aiocqhttp:GroupMessage:100"] if targets is None else targets
            ),
        }
        service = MatchEndNotificationService(
            context,
            config,
            deduplicator,
            bridge,
            message_chain_factory=lambda text: text,
        )
        return service, context, bridge, deduplicator

    async def test_same_event_is_sent_once(self) -> None:
        service, context, _, _ = self.make_service()
        await service.handle_match_finished(match_event("same-id"))
        second = await service.handle_match_finished(match_event("same-id"))
        self.assertEqual(len(context.sent), 1)
        self.assertTrue(second["duplicate"])

    async def test_corrupt_state_file_is_recovered(self) -> None:
        self.state_path.write_text("{not-json", encoding="utf-8")
        deduplicator = EventDeduplicator(self.state_path)
        await deduplicator.load()
        self.assertEqual(deduplicator.events, {})
        self.assertTrue(list(self.state_path.parent.glob("*.corrupt.*")))

    async def test_restart_still_deduplicates(self) -> None:
        service, context, bridge, _ = self.make_service()
        await service.handle_match_finished(match_event("persistent-id"))

        restarted_deduplicator = EventDeduplicator(self.state_path)
        restarted_service = MatchEndNotificationService(
            context,
            {
                "match_end_notification_enabled": True,
                "match_end_targets": ["aiocqhttp:GroupMessage:100"],
            },
            restarted_deduplicator,
            bridge,
            message_chain_factory=lambda text: text,
        )
        result = await restarted_service.handle_match_finished(
            match_event("persistent-id")
        )
        self.assertTrue(result["duplicate"])
        self.assertEqual(len(context.sent), 1)

    async def test_one_target_failure_does_not_block_another(self) -> None:
        failed = "aiocqhttp:GroupMessage:100"
        success = "aiocqhttp:GroupMessage:200"
        context = FakeContext({failed})
        service, _, _, deduplicator = self.make_service(
            context=context,
            targets=[failed, success],
        )
        result = await service.handle_match_finished(match_event("partial-id"))
        self.assertTrue(result["delivered"])
        self.assertEqual(result["successCount"], 1)
        self.assertEqual(result["failureCount"], 1)
        self.assertEqual(context.sent[0][0], success)
        self.assertEqual(
            deduplicator.events["partial-id"]["status"],
            "partially_delivered",
        )

    async def test_empty_targets_is_terminal_without_crashing(self) -> None:
        service, context, bridge, deduplicator = self.make_service(targets=[])
        result = await service.handle_match_finished(match_event("empty-id"))
        duplicate = await service.handle_match_finished(match_event("empty-id"))
        self.assertEqual(result["skipped"], "no_targets")
        self.assertEqual(context.sent, [])
        self.assertTrue(duplicate["duplicate"])
        self.assertTrue(deduplicator.is_processed("empty-id"))
        self.assertEqual(len(bridge.acks), 1)

    async def test_ack_failure_does_not_cause_resend(self) -> None:
        bridge = FakeBridge(fail_ack=True)
        service, context, _, deduplicator = self.make_service(bridge=bridge)
        first = await service.handle_match_finished(match_event("ack-id"))
        second = await service.handle_match_finished(match_event("ack-id"))
        self.assertTrue(first["delivered"])
        self.assertTrue(second["duplicate"])
        self.assertTrue(deduplicator.is_processed("ack-id"))
        self.assertEqual(len(context.sent), 1)


class ListenerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def make_listener(self) -> BridgeEventListener:
        bridge = FakeBridge()
        deduplicator = object()
        notification_service = object()
        return BridgeEventListener(
            object(),
            {
                "websocket_enabled": True,
                "reconnect_max_seconds": 30,
            },
            notification_service,
            deduplicator,
            bridge,
        )

    async def test_disconnect_enters_reconnect_delay(self) -> None:
        listener = self.make_listener()
        listener.running = True
        attempts = 0
        delays: list[float] = []

        async def fail_connect():
            nonlocal attempts
            attempts += 1
            raise RuntimeError("panel unavailable")

        async def stop_after_delay(delay: float):
            delays.append(delay)
            listener.running = False

        listener._connect_and_listen = fail_connect
        with patch("bridge_event_listener.asyncio.sleep", stop_after_delay):
            await listener._run()
        self.assertEqual(attempts, 1)
        self.assertEqual(delays, [1.0])

    async def test_successful_connection_resets_reconnect_delay(self) -> None:
        listener = self.make_listener()
        listener.running = True
        attempts = 0
        delays: list[float] = []

        async def connect_then_drop():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                listener.connected_at = "2026-07-30T10:17:00+00:00"
            raise RuntimeError("connection dropped")

        async def collect_delay(delay: float):
            delays.append(delay)
            if len(delays) == 2:
                listener.running = False

        listener._connect_and_listen = connect_then_drop
        with patch("bridge_event_listener.asyncio.sleep", collect_delay):
            await listener._run()
        self.assertEqual(attempts, 2)
        self.assertEqual(delays, [1.0, 1.0])

    async def test_stop_prevents_further_work(self) -> None:
        listener = self.make_listener()
        blocker = __import__("asyncio").Event()

        async def wait_forever():
            await blocker.wait()

        listener._run = wait_forever
        await listener.start()
        await listener.stop()
        self.assertFalse(listener.running)
        self.assertIsNone(listener.task)


if __name__ == "__main__":
    unittest.main()
