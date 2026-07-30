from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import aiohttp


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


def websocket_url_from_base(base_url: object) -> str:
    raw = _clean_text(base_url) or "http://127.0.0.1:12864/api/astrbot"
    parsed = urlsplit(raw)
    scheme = "wss" if parsed.scheme.lower() in {"https", "wss"} else "ws"
    path = parsed.path.rstrip("/").removesuffix("/api/astrbot")
    path = f"{path.rstrip('/')}/ws/astrbot"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


class BridgeAuthenticationError(RuntimeError):
    pass


class BridgeEventListener:
    def __init__(
        self,
        context,
        config,
        notification_service,
        deduplicator,
        bridge_client,
    ) -> None:
        self.context = context
        self.config = config
        self.notification_service = notification_service
        self.deduplicator = deduplicator
        self.bridge_client = bridge_client
        self.running = False
        self.task: asyncio.Task | None = None
        self.session: aiohttp.ClientSession | None = None
        self.websocket: aiohttp.ClientWebSocketResponse | None = None
        self.connected = False
        self.connected_at: str | None = None
        self.last_message_at: str | None = None
        self.last_event_id: str | None = None
        self.reconnect_count = 0
        self.last_error: str | None = None

    def _log(self, level: str, message: str) -> None:
        self.bridge_client.log(level, f"[websocket] {message}")

    def _websocket_url(self) -> str:
        configured = _clean_text(self.config.get("websocket_url"))
        return configured or websocket_url_from_base(
            self.config.get("base_url", self.bridge_client.base_url)
        )

    def _max_reconnect_seconds(self) -> float:
        try:
            return max(1.0, float(self.config.get("reconnect_max_seconds", 30) or 30))
        except (TypeError, ValueError):
            return 30.0

    async def start(self) -> None:
        if not _as_bool(self.config.get("websocket_enabled", True), True):
            self._log("INFO", "WebSocket 监听已由配置关闭")
            return
        if self.task is not None and not self.task.done():
            self._log("INFO", "监听任务已在运行，跳过重复启动")
            return
        self.running = True
        self.task = asyncio.create_task(self._run(), name="bzss-match-event-listener")
        self._log("INFO", "监听任务已启动")

    async def stop(self) -> None:
        self.running = False
        websocket = self.websocket
        self.websocket = None
        if websocket is not None and not websocket.closed:
            try:
                await websocket.close()
            except Exception as error:
                self._log("WARN", f"关闭 WebSocket 失败: {error}")

        task = self.task
        self.task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as error:
                self._log("WARN", f"等待监听任务关闭失败: {error}")

        session = self.session
        self.session = None
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception as error:
                self._log("WARN", f"关闭 HTTP Session 失败: {error}")
        self.connected = False
        self._log("INFO", "监听任务已停止")

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            timeout = aiohttp.ClientTimeout(
                total=None,
                connect=float(self.bridge_client.timeout_seconds),
                sock_connect=float(self.bridge_client.timeout_seconds),
            )
            self.session = aiohttp.ClientSession(timeout=timeout)
        return self.session

    async def _run(self) -> None:
        delays = [1.0, 2.0, 5.0, 10.0]
        delay_index = 0
        try:
            while self.running:
                auth_failure = False
                was_connected = False
                previous_connected_at = self.connected_at
                try:
                    await self._connect_and_listen()
                except asyncio.CancelledError:
                    raise
                except BridgeAuthenticationError as error:
                    auth_failure = True
                    self.last_error = str(error)
                    self._log("ERROR", str(error))
                except Exception as error:
                    self.last_error = str(error)
                    self._log("WARN", f"连接断开: {error}")
                finally:
                    was_connected = self.connected_at != previous_connected_at
                    self.connected = False
                    self.websocket = None

                if not self.running:
                    break
                if was_connected and not auth_failure:
                    delay_index = 0
                maximum = self._max_reconnect_seconds()
                if auth_failure:
                    delay = maximum
                elif delay_index < len(delays):
                    delay = min(delays[delay_index], maximum)
                    delay_index += 1
                else:
                    delay = maximum
                self.reconnect_count += 1
                self._log(
                    "INFO",
                    f"准备重连 count={self.reconnect_count} delay={delay:g}s",
                )
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        finally:
            self.connected = False

    async def _connect_and_listen(self) -> None:
        session = await self._ensure_session()
        websocket_url = self._websocket_url()
        token = _clean_text(self.config.get("api_token"))
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._log("INFO", f"正在连接 {websocket_url}")
        try:
            websocket = await session.ws_connect(
                websocket_url,
                headers=headers,
                heartbeat=30,
                autoping=True,
            )
        except aiohttp.WSServerHandshakeError as error:
            if error.status in {401, 403}:
                raise BridgeAuthenticationError(
                    f"Token 鉴权失败 status={error.status}"
                ) from error
            raise

        self.websocket = websocket
        self.connected = True
        self.connected_at = datetime.now(timezone.utc).isoformat()
        self.last_error = None
        self._log("INFO", f"连接成功 {websocket_url}")
        try:
            async for message in websocket:
                if not self.running:
                    break
                if message.type == aiohttp.WSMsgType.TEXT:
                    self.last_message_at = datetime.now(timezone.utc).isoformat()
                    try:
                        payload = json.loads(message.data)
                    except (TypeError, json.JSONDecodeError) as error:
                        self._log("WARN", f"JSON 解析失败: {error}")
                        continue
                    try:
                        await self._handle_message(payload)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        self._log("ERROR", f"单条事件处理失败: {error}")
                elif message.type == aiohttp.WSMsgType.ERROR:
                    error = websocket.exception()
                    raise RuntimeError(f"WebSocket 错误: {error}")
                elif message.type in {
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                }:
                    break
        finally:
            self.connected = False
            if not websocket.closed:
                await websocket.close()
            if self.websocket is websocket:
                self.websocket = None
            self._log("INFO", "WebSocket 已断开")

    async def _handle_message(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        if payload.get("type") != "match.finished":
            return
        self.last_event_id = _clean_text(payload.get("eventId")) or None
        self._log(
            "INFO",
            f"收到 match.finished eventId={self.last_event_id or '兼容生成'}",
        )
        await self.notification_service.handle_match_finished(payload)
