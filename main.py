from importlib import util
from pathlib import Path

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

PLUGIN_DIR = Path(__file__).resolve().parent


def _load_symbol(file_name: str, symbol_name: str):
    module_path = PLUGIN_DIR / file_name
    module_name = f"bzss_bot_plugin.{Path(file_name).stem}"
    spec = util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {symbol_name} from {module_path}")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, symbol_name)


ManualBridgeClient = _load_symbol("manual_bridge.py", "ManualBridgeClient")
EventDeduplicator = _load_symbol("event_deduplicator.py", "EventDeduplicator")
MatchEndNotificationService = _load_symbol(
    "notification_service.py", "MatchEndNotificationService"
)
BridgeEventListener = _load_symbol(
    "bridge_event_listener.py", "BridgeEventListener"
)


@register("bzss_bot_plugin", "Antigravity", "BZSS Bot Plugin", "1.6.1")
class MyPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.bridge = ManualBridgeClient(
            base_url=self.config.get(
                "base_url", "http://127.0.0.1:12864/api/astrbot"
            ),
            api_token=self.config.get("api_token", ""),
            timeout_seconds=self.config.get("timeout_seconds", 10.0),
        )
        self.deduplicator = EventDeduplicator(
            limit=self.config.get("event_deduplicate_limit", 500),
            ttl_hours=self.config.get("event_deduplicate_ttl_hours", 168),
            logger=self.bridge.log,
        )
        self.notification_service = MatchEndNotificationService(
            self.context,
            self.config,
            self.deduplicator,
            self.bridge,
        )
        self.event_listener = BridgeEventListener(
            self.context,
            self.config,
            self.notification_service,
            self.deduplicator,
            self.bridge,
        )

    async def _start_background_services(self):
        try:
            await self.deduplicator.load()
            await self.event_listener.start()
        except Exception as error:
            self.bridge.log(
                "ERROR", f"[bridge] 后台监听器启动失败 error={error}"
            )

    async def initialize(self):
        # AstrBot invokes initialize() for both initial load and plugin hot reload.
        await self._start_background_services()

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        # start() is idempotent, so the core-ready hook cannot create a second task.
        await self._start_background_services()

    async def terminate(self):
        try:
            await self.event_listener.stop()
        except Exception as error:
            self.bridge.log(
                "WARN", f"[bridge] 后台监听器关闭失败 error={error}"
            )

    def _sender(self, event: AstrMessageEvent) -> tuple[str, str]:
        qq = str(event.get_sender_id() or "").strip()
        nickname = str(event.get_sender_name() or "").strip() or qq
        return qq, nickname

    def _extract_tail(self, text: str, prefix: str) -> str:
        text = str(text or "").strip().lstrip("/")
        if text.startswith(prefix):
            return text[len(prefix):].strip()
        return text

    def _help_text(self) -> str:
        return (
            "BZSS Bot Plugin command usage:\n"
            "1. /绑定Steam <17位 Steam64>\n"
            "   在 QQ 群内直接绑定玩家账号，无需游戏内操作。\n"
            "2. /查询我的信息\n"
            "   查询我的个人信息\n"
            "3. /服务器信息\n"
            "   获取服务器信息.\n"
            "4. /解绑\n"
            "   解绑账号.\n"
            "5. /帮助\n"
            "   Show this usage help.\n"
            "\n对局结束播报由机器人自动推送，无需手动执行命令。\n"
        )

    @filter.command("帮助")
    async def help_command(self, event: AstrMessageEvent):
        qq, nickname = self._sender(event)
        self.bridge.log("INFO", f"astrbot help command qq={qq} nickname={nickname}")
        yield event.plain_result(self._help_text())

    @filter.command("绑定Steam")
    async def bind_steam(self, event: AstrMessageEvent):
        qq, nickname = self._sender(event)
        steam64 = self._extract_tail(event.message_str, "绑定Steam")
        if not steam64:
            yield event.plain_result("用法：/绑定Steam <17位 Steam64>")
            return

        self.bridge.log("INFO", f"astrbot bind command qq={qq} nickname={nickname} steam64={steam64}")
        result = await self.bridge.bind_steam(qq, nickname, steam64)
        if result.get("ok"):
            self.bridge.log("INFO", f"astrbot bind success qq={qq} nickname={nickname} steam64={steam64}")
            yield event.plain_result(self.bridge.format_bind_result(qq, nickname, result))
            return

        self.bridge.log("WARN", f"astrbot bind failed qq={qq} nickname={nickname} steam64={steam64} result={result}")
        yield event.plain_result(self.bridge.format_error("绑定 Steam", result))

    @filter.command("查询我的信息")
    async def query_my_info(self, event: AstrMessageEvent):
        qq, nickname = self._sender(event)
        self.bridge.log("INFO", f"astrbot query-me command qq={qq} nickname={nickname}")
        snapshot = await self.bridge.download_my_snapshot(qq, nickname)
        if snapshot.get("ok") and snapshot.get("file_path"):
            self.bridge.log("INFO", f"astrbot query-me snapshot success qq={qq} nickname={nickname} path={snapshot.get('file_path')} sending=image_result")
            yield event.image_result(snapshot["file_path"])
            return

        self.bridge.log("WARN", f"astrbot query-me snapshot failed qq={qq} nickname={nickname} result={snapshot}")
        result = await self.bridge.query_me(qq, nickname)
        if result.get("ok"):
            self.bridge.log("INFO", f"astrbot query-me success qq={qq} nickname={nickname}")
            yield event.plain_result(self.bridge.format_my_info(qq, nickname, result))
            return

        self.bridge.log("WARN", f"astrbot query-me failed qq={qq} nickname={nickname} result={result}")
        yield event.plain_result(self.bridge.format_error("query my info", result))

    @filter.command("服务器信息")
    async def server_info(self, event: AstrMessageEvent):
        qq, nickname = self._sender(event)
        self.bridge.log("INFO", f"astrbot server-info command qq={qq} nickname={nickname}")
        snapshot = await self.bridge.download_server_info_snapshot()
        if snapshot.get("ok") and snapshot.get("file_path"):
            self.bridge.log("INFO", f"astrbot server-info snapshot success qq={qq} nickname={nickname} path={snapshot.get('file_path')} sending=image_result")
            yield event.image_result(snapshot["file_path"])
            return

        self.bridge.log("WARN", f"astrbot server-info snapshot failed qq={qq} nickname={nickname} result={snapshot}")
        yield event.plain_result(self.bridge.format_error("server info", snapshot))

    @filter.command("解绑")
    async def unbind_my_info(self, event: AstrMessageEvent):
        qq, nickname = self._sender(event)
        self.bridge.log("INFO", f"astrbot unbind command qq={qq} nickname={nickname}")
        result = await self.bridge.unbind_me(qq, nickname)
        if result.get("ok"):
            self.bridge.log("INFO", f"astrbot unbind success qq={qq} nickname={nickname}")
            yield event.plain_result(self.bridge.format_unbind_result(qq, nickname, result))
            return

        self.bridge.log("WARN", f"astrbot unbind failed qq={qq} nickname={nickname} result={result}")
        yield event.plain_result(self.bridge.format_error("unbind", result))
