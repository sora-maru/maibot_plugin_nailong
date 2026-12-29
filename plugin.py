import re
from typing import Any

from maibot_sdk import API, CONFIG_RELOAD_SCOPE_SELF, Command, MaiBotPlugin, Tool
from maibot_sdk.types import ToolParameterInfo

if __package__:
    from .config import NailongConfig, TriggerSettings
else:
    from config import NailongConfig, TriggerSettings


NOT_READY = "当前为开发骨架，尚未接入图库和发图服务。"
CHARACTERS = ["random", "nailong", "naiwa"]


def command_pattern(trigger: TriggerSettings) -> str:
    prefix = re.escape(trigger.prefix)
    if not trigger.require_prefix:
        prefix = f"(?:{prefix})?"
    aliases = trigger.nailong_aliases + trigger.naiwa_aliases + trigger.random_aliases + trigger.status_aliases
    names = "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
    return rf"\A\s*{prefix}(?P<alias>{names})(?:[ \t]+(?P<keyword>\S[^\r\n]{{0,79}}))?\s*\Z"


def unavailable(code: str = "NOT_READY", message: str = NOT_READY) -> dict:
    return {"success": False, "code": code, "message": message}


class NailongPlugin(MaiBotPlugin):
    config_model = NailongConfig

    def __init__(self) -> None:
        super().__init__()
        self.config_generation = 0
        self._loaded = False

    def get_components(self) -> list[dict[str, Any]]:
        components = super().get_components()
        trigger = TriggerSettings.model_validate(self.get_plugin_config_data().get("trigger", {}))
        for component in components:
            if component["name"] == "nailong":
                component["metadata"]["command_pattern"] = command_pattern(trigger)
        return components

    async def on_load(self) -> None:
        self._loaded = True

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            self.config_generation += 1

    async def on_unload(self) -> None:
        self._loaded = False
        self.config_generation += 1

    def _current(self, generation: int) -> bool:
        return self._loaded and generation == self.config_generation and self.config.plugin.enabled

    def _allowed(self, context: dict) -> bool:
        message = context.get("message") or {}
        info = message.get("message_info") or {}
        group = message.get("group_info") or info.get("group_info") or {}
        group_id = context.get("group_id") or message.get("group_id") or group.get("group_id")
        guard = self.config.guard
        if guard.group_mode == "off":
            return True
        if not group_id:
            return (context.get("scope") or message.get("scope")) != "group"
        return (str(group_id) in guard.group_list) == (guard.group_mode == "whitelist")

    @Command("nailong", description="点选奶龙、奶蛙或查询状态", pattern=command_pattern(TriggerSettings()))
    async def handle_nailong(
        self, stream_id: str = "", matched_groups: dict | None = None, **kwargs: Any,
    ) -> tuple[bool, str, int]:
        generation = self.config_generation
        if not self._current(generation) or not self.config.trigger.enable_command or not self._allowed(kwargs):
            return False, "", 0
        message = kwargs.get("message") or {}
        stream_id = stream_id or message.get("session_id")
        trigger = self.config.trigger
        raw = kwargs.get("text") or message.get("processed_plain_text")
        if raw and not matched_groups:
            match = re.fullmatch(command_pattern(trigger), raw)
            matched_groups = match.groupdict() if match else None
        alias = (matched_groups or {}).get("alias")
        if not stream_id or alias not in (
            trigger.nailong_aliases + trigger.naiwa_aliases + trigger.random_aliases + trigger.status_aliases
        ):
            return False, "", 0
        reply = NOT_READY
        if alias in trigger.status_aliases:
            reply = f"奶龙奶蛙助手已加载，配置代次 {generation}。{NOT_READY}"
        sent = await self.ctx.send.text(reply, stream_id)
        if not self._current(generation) or not sent:
            return False, "", 0
        return True, reply, 2

    @Tool(
        "send_nailong_or_naiwa_meme", description="在当前会话按角色和心情点选表情包（开发中，暂不发送）。",
        parameters=[
            ToolParameterInfo(name="character", description="随机、奶龙或奶蛙。", enum_values=CHARACTERS,
                              required=False, default="random"),
            ToolParameterInfo(name="keyword_or_mood", description="关键词或心情，留空随机。", required=False, default=""),
        ],
    )
    async def send_nailong_or_naiwa_meme(
        self, character: str = "random", keyword_or_mood: str = "", **kwargs: Any,
    ) -> dict:
        if not self._current(self.config_generation) or not self.config.trigger.enable_tool or not self._allowed(kwargs):
            return unavailable("PERMISSION_DENIED", "当前未允许调用表情工具。")
        message = kwargs.get("message") or {}
        stream_id = kwargs.get("stream_id") or kwargs.get("chat_id") or message.get("session_id")
        if not stream_id:
            return unavailable("NO_SESSION", "缺少当前会话。")
        if character not in CHARACTERS or not isinstance(keyword_or_mood, str) or len(keyword_or_mood) > 80:
            return unavailable("INVALID_ARGUMENT", "角色或关键词无效。")
        return unavailable()

    @API("nailong_web_status", description="查看加载状态和来源开关", public=False)
    async def nailong_web_status(self) -> dict:
        sources = self.config.sources
        return {
            "success": True, "loaded": self._loaded, "enabled": self.config.plugin.enabled,
            "generation": self.config_generation, "nailong": sources.enable_nailong, "naiwa": sources.enable_naiwa,
        }

    @API("nailong_web_refresh", description="手动刷新双源索引", public=False)
    async def nailong_web_refresh(self) -> dict:
        return unavailable()

    @API("nailong_web_preview", description="抽取一张测试预览，不发消息", public=False)
    async def nailong_web_preview(self, character: str = "random", keyword_or_mood: str = "") -> dict:
        return unavailable()

    @API("nailong_web_probe", description="检查仓库加速连通性", public=False)
    async def nailong_web_probe(self) -> dict:
        return unavailable()

    @API("nailong_web_clear_cache", description="清空下载缓存", public=False)
    async def nailong_web_clear_cache(self) -> dict:
        return unavailable()


def create_plugin() -> NailongPlugin:
    return NailongPlugin()
