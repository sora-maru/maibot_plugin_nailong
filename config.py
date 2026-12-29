import re
from typing import Literal
from urllib.parse import urlsplit

import httpx
from maibot_sdk import Field, PluginConfigBase
from pydantic import ValidationInfo, field_validator, model_validator


class PluginSettings(PluginConfigBase):
    """管理总开关和配置格式。"""

    __ui_label__ = "插件基础设置"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True, description="控制指令和模型工具是否可用。",
        json_schema_extra={"label": "启用插件", "hint": "关闭后宿主将停用插件及其管理页。"},
    )
    config_version: str = Field(
        default="1.0.0", description="记录当前配置格式。",
        json_schema_extra={"label": "配置版本", "hint": "由插件维护，请勿手动修改。", "disabled": True},
    )


class TriggerSettings(PluginConfigBase):
    """管理指令格式和模型调用。"""

    __ui_label__ = "触发与指令设置"
    __ui_order__ = 1

    enable_command: bool = Field(
        default=True, description="允许直接发送触发词。",
        json_schema_extra={"label": "启用硬指令", "hint": "关闭后状态查询也不可用。"},
    )
    require_prefix: bool = Field(
        default=True, description="默认仅响应带前缀的命令（如 /奶龙）或 @机器人 奶龙，避免误拦截普通群聊。",
        json_schema_extra={"label": "必须带前缀", "hint": "仅在主动关闭后，才允许不带前缀且不提及机器人直接触发。"},
    )
    prefix: str = Field(
        default="/", description="设置紧贴触发词的指令标记。",
        json_schema_extra={"label": "指令前缀", "hint": "例如斜杠或感叹号。"},
    )
    nailong_aliases: list[str] = Field(
        default_factory=lambda: ["奶龙", "来个奶龙", "来只奶龙", "龙来"], min_length=1, max_length=32, description="设置奶龙的触发词。",
        json_schema_extra={"label": "奶龙别名", "hint": "逐项填写，不含前缀和空格。"},
    )
    naiwa_aliases: list[str] = Field(
        default_factory=lambda: ["奶蛙", "来个奶蛙", "来只奶蛙", "蛙来"], min_length=1, max_length=32, description="设置奶蛙的触发词。",
        json_schema_extra={"label": "奶蛙别名", "hint": "逐项填写，不含前缀和空格。"},
    )
    random_aliases: list[str] = Field(
        default_factory=lambda: ["随机表情", "来个随机表情"], min_length=1, max_length=32, description="设置随机的触发词。",
        json_schema_extra={"label": "随机别名", "hint": "逐项填写，不含前缀和空格。"},
    )
    status_aliases: list[str] = Field(
        default_factory=lambda: ["奶龙状态", "奶蛙状态"], min_length=1, max_length=32, description="设置状态查询的触发词。",
        json_schema_extra={"label": "状态查询别名", "hint": "逐项填写，不含前缀和空格。"},
    )
    enable_tool: bool = Field(
        default=False, description="允许麦麦在当前会话调用表情工具。",
        json_schema_extra={"label": "启用模型工具", "hint": "按需开启，不影响硬指令。"},
    )

    @field_validator("prefix")
    @classmethod
    def normalize_prefix(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"\S{1,8}", value):
            raise ValueError("指令前缀应为一至八个非空白字符")
        return value

    @model_validator(mode="after")
    def validate_aliases(self):
        seen = set()
        for aliases in (self.nailong_aliases, self.naiwa_aliases, self.random_aliases, self.status_aliases):
            for alias in aliases:
                if not re.fullmatch(r"\S{1,32}", alias) or alias.startswith(self.prefix) or alias in seen:
                    raise ValueError("指令别名不能重复、含空白、带前缀或超过三十二个字符")
                seen.add(alias)
        return self


class SendSettings(PluginConfigBase):
    """设置图片发送和抽取策略。"""

    __ui_label__ = "发送与格式优化"
    __ui_order__ = 2

    mode: Literal["emoji", "image"] = Field(
        default="emoji", description="选择以表情或普通图片发送。",
        json_schema_extra={"label": "发送方式", "hint": "默认使用表情，显示异常可改用图片。",
                           "i18n": {"zh-CN": {"choice:emoji": "表情包（推荐）", "choice:image": "普通图片"}}},
    )
    fallback_to_image: bool = Field(
        default=True, description="表情发送明确失败后改发图片。",
        json_schema_extra={"label": "失败转普通图片", "hint": "仅对表情方式生效。"},
    )
    convert_static_to_gif: bool = Field(
        default=True, description="发送前临时转换静态图片。",
        json_schema_extra={"label": "静态图转单帧动图", "hint": "不覆盖原图，不处理已有动图。"},
    )
    only_gif: bool = Field(
        default=False, description="只选原生多帧动图。",
        json_schema_extra={"label": "仅发送动态图", "hint": "单帧转换结果不参与筛选。"},
    )
    static_gif_max_side: int = Field(
        default=512, ge=64, le=2048, description="限制转换时的最长边。",
        json_schema_extra={"label": "转换最大边长（像素）", "hint": "等比缩小，不放大原图。"},
    )
    dedup_window_size: int = Field(
        default=10, ge=0, le=500, description="尽量避开当前会话最近发送的图片。",
        json_schema_extra={"label": "近期去重张数", "hint": "设为零关闭去重。"},
    )
    fallback_random_on_miss: bool = Field(
        default=True, description="关键词无匹配时改为随机抽取。",
        json_schema_extra={"label": "未命中时随机抽取", "hint": "仅在指定角色的可用图库中选择。"},
    )


class SourceSettings(PluginConfigBase):
    """管理云端索引和本地补充目录。"""

    __ui_label__ = "双源与本地图库设置"
    __ui_order__ = 3

    enable_nailong: bool = Field(
        default=True, description="允许从云端获取奶龙索引与图片。",
        json_schema_extra={"label": "启用奶龙云端源", "hint": "本地目录独立生效。"},
    )
    nailong_repo: str = Field(
        default="GeorgeNaNN/nailong-memes", description="指定奶龙公开仓库。",
        json_schema_extra={"label": "奶龙仓库", "hint": "填写所有者和仓库名，以斜杠分隔。"},
    )
    nailong_branch: str = Field(
        default="main", description="指定读取索引和图片的分支。",
        json_schema_extra={"label": "奶龙分支", "hint": "请确认仓库中存在该分支。"},
    )
    enable_naiwa: bool = Field(
        default=True, description="允许从云端获取奶蛙索引与图片。",
        json_schema_extra={"label": "启用奶蛙云端源", "hint": "本地目录独立生效。"},
    )
    naiwa_repo: str = Field(
        default="fisher-byte/NaiwaHub", description="指定奶蛙公开仓库。",
        json_schema_extra={"label": "奶蛙仓库", "hint": "填写所有者和仓库名，以斜杠分隔。"},
    )
    naiwa_branch: str = Field(
        default="main", description="指定读取索引和图片的分支。",
        json_schema_extra={"label": "奶蛙分支", "hint": "请确认仓库中存在该分支。"},
    )
    prefer_restored: bool = Field(
        default=True, description="优先选择格式和大小均合规的修复图片。",
        json_schema_extra={"label": "优先使用奶蛙修复版", "hint": "修复版不可用时重新检查原图。"},
    )
    max_file_size_mb: int = Field(
        default=5, ge=1, le=20, description="限制索引候选和实际下载体积。",
        json_schema_extra={"label": "单张体积上限（兆字节）", "hint": "过大的动图会被跳过。"},
    )
    index_ttl_hours: int = Field(
        default=24, ge=1, le=720, description="指定索引重新获取间隔。",
        json_schema_extra={"label": "索引有效期（小时）", "hint": "过短可能触发云端限流。"},
    )
    local_nailong_dir: str = Field(
        default="", description="追加用户提供的奶龙图片。",
        json_schema_extra={"label": "本地奶龙目录", "hint": "留空时自动扫描插件数据目录下的默认本地图库（local/nailong）。"},
    )
    local_naiwa_dir: str = Field(
        default="", description="追加用户提供的奶蛙图片。",
        json_schema_extra={"label": "本地奶蛙目录", "hint": "留空时自动扫描插件数据目录下的默认本地图库（local/naiwa）。"},
    )

    @field_validator("nailong_repo", "naiwa_repo")
    @classmethod
    def normalize_repo(cls, value: str) -> str:
        value = value.strip(" ").removesuffix(".git")
        owner, _, repo = value.partition("/")
        if (not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", owner)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo) or repo in {".", ".."}):
            raise ValueError("请填写所有者和仓库名，以斜杠分隔")
        return value

    @field_validator("nailong_branch", "naiwa_branch")
    @classmethod
    def normalize_branch(cls, value: str) -> str:
        value = value.strip(" ")
        if (value.startswith("-") or ".." in value or value.endswith(".")
                or any(part.endswith(".lock") for part in value.split("/"))
                or not re.fullmatch(r"[\w-][\w.-]*(?:/[\w-][\w.-]*)*", value)):
            raise ValueError("分支名不合法")
        return value

    @field_validator("local_nailong_dir", "local_naiwa_dir")
    @classmethod
    def normalize_directory(cls, value: str) -> str:
        value = value.strip().replace("\\", "/")
        if re.search(r"[\x00-\x1f]|://", value) or ".." in value.split("/"):
            raise ValueError("请填写本地目录，不支持网址或上级目录跳转")
        return value


class NetworkSettings(PluginConfigBase):
    """设置下载链路和磁盘预算。"""

    __ui_label__ = "网络与缓存设置"
    __ui_order__ = 4
    model_config = {"hide_input_in_errors": True}

    github_proxy_prefix: str = Field(
        default="", max_length=512, description="将加速服务地址拼接在原始链接之前。",
        json_schema_extra={"label": "仓库加速前缀", "hint": "仅使用可信服务，留空不加速。"},
    )
    proxy_for_api: bool = Field(
        default=False, description="允许目录树接口尝试加速前缀。",
        json_schema_extra={"label": "接口请求也尝试加速", "hint": "加速服务不支持接口时请关闭。"},
    )
    http_proxy: str = Field(
        default="", max_length=512, description="为网络请求设置独立代理。",
        json_schema_extra={"label": "网络代理地址", "hint": "例如：http://127.0.0.1:7890，留空不用。"},
    )
    request_timeout_seconds: int = Field(
        default=15, ge=1, le=120, description="限制单次网络请求的等待时间。",
        json_schema_extra={"label": "请求超时（秒）", "hint": "网络不稳定时可适当调大。"},
    )
    cache_max_entries: int = Field(
        default=200, ge=1, le=10000, description="限制本地下载缓存的条目数。",
        json_schema_extra={"label": "缓存最大张数", "hint": "超限先删除最久未使用的缓存。"},
    )
    cache_max_mb: int = Field(
        default=256, ge=1, le=10240, description="限制下载缓存占用的总空间。",
        json_schema_extra={"label": "缓存容量（兆字节）", "hint": "张数或容量任一超限即淘汰。"},
    )

    @field_validator("github_proxy_prefix", "http_proxy")
    @classmethod
    def normalize_endpoint(cls, value: str, info: ValidationInfo) -> str:
        value = value.strip(" ")
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            endpoint = httpx.URL(value)
            valid = (parsed.scheme in {"http", "https"} and parsed.hostname and endpoint.host
                     and parsed.port != 0 and not parsed.netloc.endswith(":") and parsed.netloc.count("@") <= 1
                     and not re.search(r"[\s\\?#\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", value))
            if valid and ":" not in endpoint.host:
                valid = all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                            for label in endpoint.raw_host.decode().rstrip(".").split("."))
        except (ValueError, httpx.InvalidURL, UnicodeError):
            valid = False
        if not valid:
            raise ValueError("请输入有效的网页服务地址，不带查询或片段")
        if info.field_name == "github_proxy_prefix":
            if parsed.username is not None:
                raise ValueError("加速前缀不能带账号信息")
            return value.rstrip("/") + "/"
        if parsed.path not in {"", "/"}:
            raise ValueError("代理地址不能含路径")
        return value.rstrip("/")


class GuardSettings(PluginConfigBase):
    """控制群聊范围和发送频率。"""

    __ui_label__ = "防刷屏与群组控制"
    __ui_order__ = 5

    group_cooldown_seconds: int = Field(
        default=5, ge=0, le=3600, description="限制同群两次发送的最小间隔。",
        json_schema_extra={"label": "群聊冷却（秒）", "hint": "设为零关闭群聊冷却。"},
    )
    user_cooldown_seconds: int = Field(
        default=10, ge=0, le=3600, description="限制同一用户连续请求的频率。",
        json_schema_extra={"label": "用户冷却（秒）", "hint": "设为零关闭用户冷却。"},
    )
    notify_on_cooldown: bool = Field(
        default=False, description="冷却期内是否提示稍后重试。",
        json_schema_extra={"label": "冷却时提示", "hint": "默认静默，避免重复打扰。"},
    )
    group_mode: Literal["off", "whitelist", "blacklist"] = Field(
        default="off", description="选择不限制、仅白名单或排除黑名单。",
        json_schema_extra={"label": "群聊访问模式", "hint": "不影响私聊。",
                           "i18n": {"zh-CN": {"choice:off": "关闭限制", "choice:whitelist": "仅白名单群",
                                              "choice:blacklist": "排除黑名单群"}}},
    )
    group_list: list[str] = Field(
        default_factory=list, description="设置访问规则使用的群号。",
        json_schema_extra={"label": "群聊名单", "hint": "每项一个群号，空白名单禁止所有群聊。"},
    )

    @field_validator("group_list")
    @classmethod
    def normalize_groups(cls, values: list[str]) -> list[str]:
        groups = list(dict.fromkeys(value.strip() for value in values))
        if any(not re.fullmatch(r"[0-9]+", group) for group in groups):
            raise ValueError("群号只能包含数字")
        return groups


class NailongConfig(PluginConfigBase):
    """召唤奶龙插件配置。"""

    model_config = {"hide_input_in_errors": True}

    plugin: PluginSettings = Field(
        default_factory=PluginSettings, description="管理总开关和配置格式。",
        json_schema_extra={"label": "插件基础设置", "hint": "通常只需调整总开关。"},
    )
    trigger: TriggerSettings = Field(
        default_factory=TriggerSettings, description="管理指令格式和模型调用。",
        json_schema_extra={"label": "触发与指令设置", "hint": "修改别名后请重新加载插件。"},
    )
    send: SendSettings = Field(
        default_factory=SendSettings, description="设置图片发送和抽取策略。",
        json_schema_extra={"label": "发送与格式优化", "hint": "仅动态图模式优先于静态转换。"},
    )
    sources: SourceSettings = Field(
        default_factory=SourceSettings, description="管理云端索引和本地补充目录。",
        json_schema_extra={"label": "双源与本地图库设置", "hint": "关闭云端来源仍可使用本地目录。"},
    )
    network: NetworkSettings = Field(
        default_factory=NetworkSettings, description="设置下载链路和磁盘预算。",
        json_schema_extra={"label": "网络与缓存设置", "hint": "加速前缀与网络代理分别配置。"},
    )
    guard: GuardSettings = Field(
        default_factory=GuardSettings, description="控制群聊范围和发送频率。",
        json_schema_extra={"label": "防刷屏与群组控制", "hint": "两种入口共用限制。"},
    )
