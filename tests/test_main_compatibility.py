from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


class _Filter:
    @staticmethod
    def command(_name):
        return lambda function: function

    @staticmethod
    def on_astrbot_loaded():
        return lambda function: function


class _Star:
    def __init__(self, context):
        self.context = context


class _Context:
    async def send_message(self, target, chain):
        return None


class _Event:
    def __init__(self, message: str) -> None:
        self.message_str = message

    def get_sender_id(self):
        return "123456"

    def get_sender_name(self):
        return "Tester"

    def plain_result(self, text):
        return text


def _register(*_args, **_kwargs):
    return lambda plugin_class: plugin_class


def _load_main_module():
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event = types.ModuleType("astrbot.api.event")
    star = types.ModuleType("astrbot.api.star")
    event.AstrMessageEvent = _Event
    event.MessageChain = object
    event.filter = _Filter()
    star.Context = _Context
    star.Star = _Star
    star.register = _register

    injected = {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.star": star,
    }
    previous = {name: sys.modules.get(name) for name in injected}
    sys.modules.update(injected)
    try:
        spec = importlib.util.spec_from_file_location(
            "bzss_bot_plugin_main_test",
            REPOSITORY_ROOT / "main.py",
        )
        if spec is None or spec.loader is None:
            raise ImportError("cannot load main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, old_value in previous.items():
            if old_value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_value


class MainCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.main = _load_main_module()

    def make_plugin(self):
        return self.main.MyPlugin(
            _Context(),
            {
                "base_url": "http://127.0.0.1:12864/api/astrbot",
                "api_token": "test-token",
                "websocket_enabled": False,
            },
        )

    def test_existing_command_methods_remain_available(self) -> None:
        plugin = self.make_plugin()
        for command_name in (
            "help_command",
            "bind_steam",
            "query_my_info",
            "server_info",
            "unbind_my_info",
        ):
            self.assertTrue(callable(getattr(plugin, command_name)))

    async def test_bind_steam_binds_directly_from_qq_group(self) -> None:
        plugin = self.make_plugin()
        calls = []

        async def bind_steam(qq, nickname, steam64):
            calls.append((qq, nickname, steam64))
            return {
                "ok": True,
                "body": {"data": {"data": {"player": {
                    "gameName": "Test Player",
                    "steam64": steam64,
                }}}},
            }

        plugin.bridge.bind_steam = bind_steam
        outputs = [
            item
            async for item in plugin.bind_steam(_Event("/绑定Steam 76561198000000000"))
        ]
        self.assertEqual(
            calls,
            [("123456", "Tester", "76561198000000000")],
        )
        self.assertEqual(len(outputs), 1)
        self.assertIn("76561198000000000", outputs[0])

    async def test_disabled_listener_lifecycle_is_safe(self) -> None:
        plugin = self.make_plugin()
        await plugin.initialize()
        await plugin.on_astrbot_loaded()
        self.assertIsNone(plugin.event_listener.task)
        await plugin.terminate()

    async def test_initialize_and_core_hook_do_not_duplicate_task(self) -> None:
        plugin = self.main.MyPlugin(
            _Context(),
            {
                "base_url": "http://127.0.0.1:12864/api/astrbot",
                "api_token": "test-token",
                "websocket_enabled": True,
            },
        )
        blocker = asyncio.Event()

        async def wait_forever():
            await blocker.wait()

        plugin.event_listener._run = wait_forever
        await plugin.initialize()
        first_task = plugin.event_listener.task
        await plugin.on_astrbot_loaded()
        self.assertIs(first_task, plugin.event_listener.task)
        await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
