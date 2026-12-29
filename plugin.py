import asyncio
import base64
import logging
import math
import re
import time
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from functools import wraps
from io import BytesIO
from pathlib import Path
from typing import Any

from maibot_sdk import API, CONFIG_RELOAD_SCOPE_SELF, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo

if __package__:
    from .config import NailongConfig, TriggerSettings
    from .nailong_core.image_cache import ImageCache, MAX_RPC_MEDIA_BYTES
    from .nailong_core.index_store import IndexStore
    from .nailong_core.network import AsyncHttpClient, build_raw_url, build_trees_api_url
    from .nailong_core.rate_limit import AccessAndRateLimiter
    from .nailong_core.selector import MemeSelector
else:
    from config import NailongConfig, TriggerSettings
    from nailong_core.image_cache import ImageCache, MAX_RPC_MEDIA_BYTES
    from nailong_core.index_store import IndexStore
    from nailong_core.network import AsyncHttpClient, build_raw_url, build_trees_api_url
    from nailong_core.rate_limit import AccessAndRateLimiter
    from nailong_core.selector import MemeSelector


logger = logging.getLogger(__name__)
SOURCES = {"nailong": "奶龙", "naiwa": "奶蛙"}
CHARACTERS = ["random", *SOURCES]
IGNORED = (False, "", 0)
WEB_BUDGET = 8.0
CHAT_BUDGET = 22.0
DRAIN_SECONDS = 0.75
LINE_BREAKS = r"\r\n\v\f\x1c-\x1e\x85\u2028\u2029"
HORIZONTAL = rf"[^\S{LINE_BREAKS}]"


def command_pattern(trigger: TriggerSettings) -> str:
    prefix = f"(?P<prefix>{re.escape(trigger.prefix)})"
    if not trigger.require_prefix:
        prefix = f"(?:{prefix})?"
    aliases = trigger.nailong_aliases + trigger.naiwa_aliases + trigger.random_aliases
    names = "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
    statuses = "|".join(map(re.escape, trigger.status_aliases))
    draw = rf"(?P<alias>{names})(?:{HORIZONTAL}+(?P<keyword>\S[^{LINE_BREAKS}]{{0,79}}))?"
    return rf"\A{HORIZONTAL}*{prefix}(?:(?P<status>{statuses})|{draw}){HORIZONTAL}*\Z"


def _field(component: Any, name: str) -> Any:
    return component.get(name) if isinstance(component, dict) else getattr(component, name, None)


def _component_type(component: Any) -> str | None:
    return _field(component, "type") or _field(component, "format_name") or {
        "AtComponent": "at", "TextComponent": "text",
    }.get(type(component).__name__)


def _bot_identifiers(message: dict) -> set[str]:
    values = [message.get(key) for key in ("account_id", "self_id", "bot_name", "bot_nickname")]
    aliases = message.get("bot_aliases")
    if isinstance(aliases, str):
        values.append(aliases)
    elif isinstance(aliases, (list, tuple, set)):
        values.extend(aliases)
    return {
        str(value).strip().removeprefix("@").casefold()
        for value in values if isinstance(value, (str, int)) and not isinstance(value, bool)
    }


def _mentioned_body(message: dict) -> str | None:
    text = message.get("processed_plain_text")
    if not isinstance(text, str) or re.search(rf"[{LINE_BREAKS}]", text):
        return None
    text = text.strip()
    if not text.startswith("@"):
        return None
    raw = message.get("raw_message")
    parts = raw if isinstance(raw, (list, tuple)) else _field(raw, "components") or []
    if not isinstance(parts, (list, tuple)):
        return None
    if not any(_component_type(part) == "at" for part in parts):
        direct = message.get("is_at") is True
        if not direct and message.get("is_mentioned") is not True:
            return None
        mentions = re.match(rf"(?:@\S+{HORIZONTAL}+)+", text)
        if not mentions:
            return None
        if not direct:
            identifiers = _bot_identifiers(message)
            if any(token[1:].casefold() not in identifiers for token in mentions.group().split()):
                return None
        return text[mentions.end():]

    account = message.get("account_id")
    mentioned = False
    for part in parts:
        kind = _component_type(part)
        data = _field(part, "data")
        fields = data if isinstance(data, dict) else part
        if kind == "text":
            content = data if isinstance(data, str) else _field(fields, "text")
            if isinstance(content, str) and re.fullmatch(rf"{HORIZONTAL}*", content):
                continue
            break
        if kind != "at":
            break
        if not account or _field(fields, "target_user_id") != account:
            return None
        name = _field(fields, "target_user_cardname") or _field(fields, "target_user_nickname") or account
        token = f"@{name}"
        if not text.startswith(token) or not text[len(token):len(token) + 1].isspace():
            return None
        text = text[len(token):].lstrip()
        mentioned = True
    return text if mentioned else None


def _command_match(trigger, groups, args):
    if groups:
        alias = groups.get("alias") or groups.get("status")
        prefix = groups.get("prefix") or ""
        keyword = groups.get("keyword") or ""
        if not all(isinstance(value, str) for value in (alias, prefix, keyword)):
            return None
        if not alias or prefix not in ("", trigger.prefix) or re.search(r"\s", alias):
            return None
        raw = prefix + alias + (" " + keyword if keyword else "")
    else:
        message = _dict(args.get("message"))
        raw = args.get("text") or message.get("processed_plain_text") or message.get("text")
    return re.fullmatch(command_pattern(trigger), raw) if isinstance(raw, str) else None


def failure(code: str, message: str) -> dict:
    return {"success": False, "code": code, "message": message}


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Session:
    stream: str
    group: str
    user: str
    is_group: bool

    @classmethod
    def resolve(cls, args: dict):
        message = _dict(args.get("message"))
        info = _dict(message.get("message_info"))

        def identifier(kind: str) -> str:
            key = kind + "_id"
            for container in (args, message, info):
                value = container.get(key) or _dict(container.get(kind + "_info")).get(key)
                if value:
                    return str(value)
            return ""

        stream = args.get("stream_id") or args.get("chat_id") or message.get("session_id") or ""
        group = identifier("group")
        return cls(str(stream), group, identifier("user"), bool(group or (args.get("scope") or message.get("scope")) == "group"))


def _preview(data: bytes) -> str:
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        image.thumbnail((420, 420), Image.Resampling.LANCZOS)
        frame = image.convert("RGBA")
    frame.info.clear()
    while True:
        output = BytesIO()
        frame.save(output, format="PNG")
        if output.tell() <= 36 * 1024:
            return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        frame.thumbnail((max(1, frame.width * 2 // 3), max(1, frame.height * 2 // 3)), Image.Resampling.LANCZOS)


async def _join(*requests):
    results = await asyncio.gather(*requests, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


def _budget(kind):
    def decorate(handler):
        @wraps(handler)
        async def run(self, *args, **kwargs):
            service = self.services
            if not service or not self._current(service):
                return IGNORED if kind == "command" else {**failure("NOT_READY", "助手未加载。"), "loaded": False}
            task = asyncio.create_task(handler(self, *args, **kwargs))
            service.track(task)
            try:
                done, _ = await asyncio.wait({task}, timeout=WEB_BUDGET if kind == "web" else CHAT_BUDGET)
            except asyncio.CancelledError:
                task.cancel()
                raise
            if not done:
                task.cancel()
                message = "操作超时，请稍后重试，或检查网络与加速设置。"
                return (True, message, 2) if kind == "command" else failure("TIMEOUT", message)
            if task.cancelled() or not self._current(service):
                return IGNORED if kind == "command" else failure("STALE", "配置已更新，请重试。")
            return task.result()
        return run
    return decorate


class Services:
    def __init__(self, config: NailongConfig, paths):
        self.config = config
        self._inflight = set()
        self.stopping = False
        network = config.network
        self.client = AsyncHttpClient(network.request_timeout_seconds, network.http_proxy)
        self.index = IndexStore(Path(paths.data_dir), config, self.client)
        self.cache = ImageCache(Path(paths.runtime_dir), network.cache_max_entries, network.cache_max_mb)
        self.selector = MemeSelector(config.send.dedup_window_size)
        self.limiter = AccessAndRateLimiter(config.guard)
        self.locks = [asyncio.Lock() for _ in range(128)]

    def track(self, task):
        self._inflight.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task):
        self._inflight.discard(task)
        if not task.cancelled():
            task.exception()

    async def close(self, caller=None):
        self.stopping = True
        await _join(self.index.close(), self.cache.close())
        active = self._inflight - {caller}
        if active:
            _, pending = await asyncio.wait(active, timeout=DRAIN_SECONDS)
            for task in pending:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
        await self.client.aclose()

    async def status(self) -> dict:
        sources = {}
        for source in SOURCES:
            _, state = await self.index.get_entries(source, offline=True)
            sources[source] = {**asdict(state), "enabled": getattr(self.config.sources, f"enable_{source}")}
        network = self.config.network
        cache = await self.cache.stats()
        cache.update(max_entries=network.cache_max_entries, max_mb=network.cache_max_mb)
        send = self.config.send
        return {"sources": sources, "cache": cache, "config": {
            "send_mode": send.mode, "only_gif": send.only_gif, "convert_static_to_gif": send.convert_static_to_gif,
            "fallback_to_image": send.fallback_to_image, "dedup_window_size": send.dedup_window_size,
            "enable_tool": self.config.trigger.enable_tool, "enable_command": self.config.trigger.enable_command,
            "index_ttl_hours": self.config.sources.index_ttl_hours, "max_file_size_mb": self.config.sources.max_file_size_mb,
            "accelerated": bool(network.github_proxy_prefix), "proxy_for_api": network.proxy_for_api,
        }}


class NailongPlugin(MaiBotPlugin):
    config_model = NailongConfig

    def __init__(self) -> None:
        super().__init__()
        self.config_generation = 0
        self.services: Services | None = None
        self._lifecycle = asyncio.Lock()

    def get_components(self) -> list[dict[str, Any]]:
        components = super().get_components()
        trigger = TriggerSettings.model_validate(self.get_plugin_config_data().get("trigger", {}))
        for component in components:
            if component["name"] == "nailong":
                component["metadata"]["command_pattern"] = command_pattern(trigger)
                component["metadata"]["aliases"] = []
        return components

    async def _start(self, previous=None):
        service = Services(self.config, self.ctx.paths)
        if previous:
            service.selector.inherit(previous.selector)
            service.limiter.inherit(previous.limiter)
        try:
            for source in SOURCES:
                try:
                    await service.index.get_entries(source, offline=True)
                except (OSError, ValueError, RuntimeError) as exc:
                    logger.warning("本地索引预加载失败：%s / %s", source, type(exc).__name__)
        except BaseException:
            await service.close()
            raise
        self.services = service

    async def on_load(self) -> None:
        async with self._lifecycle:
            if self.services is None:
                await self._start()

    async def _stop(self):
        self.config_generation += 1
        old, self.services = self.services, None
        if old:
            closing = asyncio.create_task(old.close(asyncio.current_task()))
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await closing
                raise
        return old

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            async with self._lifecycle:
                previous = await self._stop()
                if previous:
                    await self._start(previous)

    async def on_unload(self) -> None:
        async with self._lifecycle:
            await self._stop()

    def _current(self, service: Services) -> bool:
        return self.services is service and not service.stopping and self.config is service.config

    async def _send(self, service: Services, data: bytes, stream: str) -> str:
        if len(data) > min(MAX_RPC_MEDIA_BYTES, service.config.sources.max_file_size_mb * 1024**2):
            return ""
        encoded = base64.b64encode(data).decode("ascii")
        settings = service.config.send
        methods = [settings.mode]
        if settings.mode == "emoji" and settings.fallback_to_image:
            methods.append("image")
        for method in methods:
            if not self._current(service):
                break
            try:
                if await getattr(self.ctx.send, method)(encoded, stream):
                    return method
            except Exception as exc:
                logger.warning("图片发送失败：%s / %s", method, type(exc).__name__)
        return ""

    async def _draw(self, character: str, keyword: str, session: Session | None = None) -> dict:
        service = self.services
        if not service or not self._current(service):
            return failure("NOT_READY", "助手未加载或正在更新。")
        if character not in CHARACTERS or not isinstance(keyword, str) or len(keyword) > 80:
            return failure("INVALID_ARGUMENT", "角色或关键词无效。")
        start = time.monotonic()
        async with AsyncExitStack() as stack:
            if session:
                if not service.config.plugin.enabled:
                    return failure("PERMISSION_DENIED", "插件未启用。")
                if not session.stream:
                    return failure("NO_SESSION", "缺少当前会话。")
                keys = [("stream", session.stream), ("group", session.group), ("user", session.user)]
                for slot in sorted({hash(key) % len(service.locks) for key in keys if key[1]}):
                    await stack.enter_async_context(service.locks[slot])
                decision = service.limiter.check_and_acquire(session.group, session.user, is_group=session.is_group, commit=False)
                if decision.reason == "forbidden":
                    return failure("PERMISSION_DENIED", "当前群聊未获得授权。")
                if not decision.allowed:
                    return failure("COOLDOWN", f"请在 {math.ceil(decision.retry_after)} 秒后再试。")
            try:
                if not self._current(service):
                    return failure("STALE", "配置已更新，请重试。")
                sources = SOURCES if character == "random" else [character]
                fetch_budget = 15.0 if session else 5.0
                groups = await _join(*(service.index.get_entries(source, fetch_budget=fetch_budget) for source in sources))
                entries = [entry for pool, _ in groups for entry in pool]
                settings = service.config.send
                choices, fallback = await asyncio.to_thread(
                    service.selector.candidates, entries, session.stream if session else "", character, keyword.strip(), only_gif=settings.only_gif,
                    fallback_random_on_miss=settings.fallback_random_on_miss, limit=len(entries),
                )
                degraded = any(state.stale or state.last_error for _, state in groups)
                choices = await service.cache.prioritize(choices, service.config, degraded)
                for entry in choices:
                    if not self._current(service):
                        return failure("STALE", "配置已更新，请重试。")
                    try:
                        media = await service.cache.prepare(entry, service.config, service.client, fallback_random=fallback)
                        preview = "" if session else await asyncio.to_thread(_preview, media.final_bytes)
                        break
                    except Exception as exc:
                        logger.warning("候选图片不可用：%s", type(exc).__name__)
                else:
                    if not choices:
                        return failure("NO_MATCH", "没有符合条件的表情，请检查图库或更换关键词。")
                    return failure("MEDIA_FAILED", "候选图片均不可用，请稍后再试。")
            except Exception as exc:
                logger.warning("图库读取失败：%s", type(exc).__name__)
                return failure("INDEX_FAILED", "图库读取失败，请检查索引状态。")
            if not self._current(service):
                return failure("STALE", "配置已更新，请重试。")
            result = {"success": True, "character": entry.source, "entry_id": entry.id if session else entry.id[:200],
                      "title": entry.title if session else entry.title[:160],
                      "format": media.final_ext, "converted_to_gif": media.converted_to_gif, "fallback_random": fallback,
                      "from_cache": media.from_cache, "origin": entry.origin, "size_bytes": len(media.final_bytes),
                      "elapsed_ms": round((time.monotonic() - start) * 1000)}
            if not session:
                return {**result, "preview_data_url": preview, "message": "预览成功，未发送到聊天。"}
            method = await self._send(service, media.final_bytes, session.stream)
            if not self._current(service):
                return failure("STALE", "配置已更新，请重试。")
            if not method:
                return failure("SEND_FAILED", "表情发送失败，请检查平台支持和发送权限。")
            service.selector.mark_sent(session.stream, entry)
            service.limiter.check_and_acquire(session.group, session.user, is_group=session.is_group)
            return {**result, "send_method": method, "message": f"已发送{SOURCES[entry.source]}表情。"}

    async def _reply(self, service, stream, text):
        if not self._current(service):
            return IGNORED
        try:
            sent = await self.ctx.send.text(text, stream)
        except Exception as exc:
            logger.warning("文字发送失败：%s", type(exc).__name__)
            return IGNORED
        return (True, text, 2) if sent and self._current(service) else IGNORED

    @HookHandler("chat.receive.after_process", name="nailong_at_command", mode=HookMode.BLOCKING)
    async def nailong_at_command(self, message: dict | None = None, **kwargs: Any) -> dict:
        trigger = self.config.trigger
        if not self.config.plugin.enabled or not trigger.enable_command or not isinstance(message, dict):
            return {"action": "continue"}
        body = _mentioned_body(message)
        if not body:
            return {"action": "continue"}
        body = re.sub(rf"^(?:{re.escape(trigger.prefix)})+", "", body)
        rewritten = trigger.prefix + body
        if rewritten == message["processed_plain_text"] or not re.fullmatch(command_pattern(trigger), rewritten):
            return {"action": "continue"}
        updated = dict(message)
        updated["processed_plain_text"] = rewritten
        return {"action": "continue", "modified_kwargs": {"message": updated}}

    @Command("nailong", description="点选奶龙、奶蛙或查询状态", pattern=command_pattern(TriggerSettings()), aliases=[])
    @_budget("command")
    async def handle_nailong(
        self, stream_id: str = "", matched_groups: dict | None = None, **kwargs: Any,
    ) -> tuple[bool, str, int]:
        service = self.services
        if not service or not self._current(service) or not service.config.plugin.enabled:
            return IGNORED
        trigger = service.config.trigger
        session = Session.resolve(dict(kwargs, stream_id=stream_id))
        if not trigger.enable_command or not session.stream or not service.limiter.allows_group(session.group, is_group=session.is_group):
            return IGNORED
        match = _command_match(trigger, matched_groups, kwargs)
        if not match:
            return IGNORED
        alias, keyword = match["status"] or match["alias"], match["keyword"] or ""
        if alias in trigger.status_aliases:
            if keyword:
                return IGNORED
            status = await self._status()
            if not status["success"]:
                return await self._reply(service, session.stream, status["message"])
            lines = ["召唤奶龙已加载"]
            for source, label in SOURCES.items():
                item = status["sources"][source]
                stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(item["synced_at"])) if item["synced_at"] else "未同步"
                lines.append(f"{label}：共 {item['total_count']} 张，GIF {item['gif_count']}，静态 {item['static_count']}，"
                             f"本地 {item['local_count']}，最近同步：{stamp}" + ("（已过期）" if item["stale"] else ""))
            cache = status["cache"]
            lines.append(f"缓存：{cache['file_count']} 张，{cache['total_mb']:.2f} / {cache['max_mb']} MB")
            return await self._reply(service, session.stream, "\n".join(lines))
        character = "nailong" if alias in trigger.nailong_aliases else "naiwa" if alias in trigger.naiwa_aliases else "random"
        result = await self._draw(character, keyword, session)
        if not self._current(service) or result.get("code") == "PERMISSION_DENIED":
            return IGNORED
        if result["success"] or (result["code"] == "COOLDOWN" and not service.config.guard.notify_on_cooldown):
            return True, "", 2
        return await self._reply(service, session.stream, result["message"])

    @Tool(
        "send_nailong_or_naiwa_meme", description="在当前会话按角色和心情点选表情包。",
        parameters=[
            ToolParameterInfo(name="character", description="随机、奶龙或奶蛙。", enum_values=CHARACTERS,
                              required=False, default="random"),
            ToolParameterInfo(name="keyword_or_mood", description="关键词或心情，留空随机。", required=False, default=""),
        ],
    )
    @_budget("tool")
    async def send_nailong_or_naiwa_meme(
        self, character: str = "random", keyword_or_mood: str = "", **kwargs: Any,
    ) -> dict:
        if not self.config.trigger.enable_tool or not self.config.plugin.enabled:
            return failure("PERMISSION_DENIED", "当前未允许调用表情工具。")
        return await self._draw(character, keyword_or_mood, Session.resolve(kwargs))

    @API("get_status", description="查看图库、缓存和发送设置", public=False)
    @_budget("web")
    async def get_status(self) -> dict:
        return await self._status()

    async def _status(self) -> dict:
        service = self.services
        if not service:
            return {**failure("NOT_READY", "助手尚未加载。"), "loaded": False}
        try:
            status = await service.status()
        except OSError:
            return failure("STORAGE_ERROR", "读取失败，请检查缓存目录权限。")
        if not self._current(service):
            return failure("STALE", "配置已更新，请重试。")
        return {**status, "success": True, "loaded": True, "enabled": service.config.plugin.enabled,
                "generation": self.config_generation}

    @API("refresh_index", description="刷新指定图库索引", public=False)
    @_budget("web")
    async def refresh_index(self, source: str = "all") -> dict:
        service = self.services
        if not service:
            return failure("NOT_READY", "助手未加载。")
        if source not in ("all", *SOURCES):
            return failure("INVALID_ARGUMENT", "图库选择无效。")
        start = time.monotonic()
        targets = SOURCES if source == "all" else [source]
        try:
            states = await _join(*(service.index.get_entries(name, force=True, fetch_budget=7.0) for name in targets))
        except RuntimeError:
            return failure("STALE", "配置已更新，请重试。")
        if not self._current(service):
            return failure("STALE", "配置已更新，请重试。")
        result = await self._status()
        if any("超时" in state.last_error for _, state in states):
            result.update(failure("TIMEOUT", "索引刷新超时，已保留可用图库。"))
        elif any(state.last_error for _, state in states):
            result.update(failure("REFRESH_FAILED", "部分图库刷新失败，已保留可用索引。"))
        result["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        return result

    @API("test_draw", description="抽取一张测试预览，不发消息", public=False)
    @_budget("web")
    async def test_draw(self, character: str = "random", keyword_or_mood: str = "") -> dict:
        return await self._draw(character, keyword_or_mood)

    @API("check_connectivity", description="检查仓库加速连通性", public=False)
    @_budget("web")
    async def check_connectivity(self) -> dict:
        service = self.services
        if not service:
            return failure("NOT_READY", "助手未加载。")
        sources = service.config.sources
        prefix = service.config.network.github_proxy_prefix
        probes = []
        for label, address in (("直连", ""), ("加速", prefix)):
            if label == "加速" and not address:
                continue
            probes.extend([
                ("目录树接口 · " + label, build_trees_api_url(sources.nailong_repo, sources.nailong_branch, address, True)),
                ("原始文件 · " + label, build_raw_url(sources.naiwa_repo, sources.naiwa_branch, "metadata.json", address)),
            ])
        try:
            results = await _join(*(service.client.probe_url(url) for _, url in probes))
        except RuntimeError:
            return failure("STALE", "配置已更新，请重试。")
        if not self._current(service):
            return failure("STALE", "配置已更新，请重试。")
        return {"success": True, "results": [{"name": name, **result} for (name, _), result in zip(probes, results)]}

    @API("clear_cache", description="只清空下载图片缓存", public=False)
    @_budget("web")
    async def clear_cache(self) -> dict:
        service = self.services
        if not service:
            return failure("NOT_READY", "助手未加载。")
        try:
            released = await service.cache.clear()
            cache = await service.cache.stats()
        except OSError:
            return failure("STORAGE_ERROR", "清理失败，请检查缓存目录权限。")
        if not self._current(service):
            return failure("STALE", "配置已更新，请重试。")
        return {"success": True, "released_bytes": released, "cache": cache}


def create_plugin() -> NailongPlugin:
    return NailongPlugin()
