import asyncio
import importlib.util
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, get_args, get_origin
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, MaiBotPlugin
from PIL import Image
from pydantic import ValidationError

from config import NailongConfig
from plugin import create_plugin


ROOT = Path(__file__).resolve().parents[1]
HAN = re.compile(r"[\u4e00-\u9fff]")
TOOL = "send_nailong_or_naiwa_meme"


def test_manifest():
    manifest = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 2
    assert manifest["id"] == "github.sora-maru.nailong"
    assert manifest["version"] == "0.1.2"
    assert manifest["name"] == "召唤奶龙"
    assert HAN.search(manifest["description"])
    assert manifest["author"] == {"name": "sora-maru", "url": "https://github.com/sora-maru"}
    assert manifest["license"] == "MIT"
    repo = "https://github.com/sora-maru/maibot_plugin_nailong"
    assert manifest["urls"] == {
        "repository": repo, "homepage": repo, "issues": repo + "/issues", "documentation": repo + "#readme",
    }
    assert manifest["host_application"] == {"min_version": "1.4.8", "max_version": "1.5.99"}
    assert manifest["sdk"] == {"min_version": "2.23.0", "max_version": "2.99.99"}
    assert manifest["display"] == {"icon": {"type": "local", "value": "assets/icon.png", "fallback": "smile"}}
    assert manifest["plugin_type"] == "media"
    assert manifest["i18n"] == {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]}
    assert set(manifest["capabilities"]) == {"send.text", "send.image", "send.emoji"}
    assert all(dep["type"] == "python_package" for dep in manifest["dependencies"])
    dependencies = [dep["name"] + dep["version_spec"] for dep in manifest["dependencies"]]
    assert dependencies == (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert dependencies == ["httpx>=0.27.0", "Pillow>=10.0.0"]


def test_local_icon():
    icon = ROOT / "assets/icon.png"
    assert icon.is_file() and icon.stat().st_size <= 512 * 1024
    with Image.open(icon) as image:
        assert image.format == "PNG" and image.size == (512, 512)
        image.load()


def test_webui_links():
    class LinkChecker(HTMLParser):
        def handle_starttag(self, tag, attrs):
            assert tag != "iframe"
            for name, value in attrs:
                if name not in {"href", "src", "action", "formaction", "xlink:href"} or not value:
                    continue
                url = urlsplit(value.strip())
                if url.scheme or url.netloc:
                    assert url.scheme in {"http", "https"} and url.hostname, value

    checker = LinkChecker()
    checker.feed((ROOT / "webui/index.html").read_text(encoding="utf-8"))
    checker.close()


def test_defaults_and_chinese_schema():
    plugin = create_plugin()
    plugin.set_plugin_config({})
    defaults = plugin.get_default_config()
    assert plugin.config.model_dump() == defaults == NailongConfig().model_dump()
    assert defaults["plugin"] == {"enabled": True, "config_version": "1.0.0"}
    assert plugin.config.trigger.enable_command and not plugin.config.trigger.enable_tool
    assert plugin.config.trigger.prefix == "/" and plugin.config.trigger.require_prefix is True
    assert plugin.config.send.mode == "emoji" and plugin.config.send.fallback_to_image
    assert not plugin.config.send.only_gif and plugin.config.send.dedup_window_size == 10
    sources = plugin.config.sources
    assert sources.nailong_repo == "GeorgeNaNN/nailong-memes" and sources.naiwa_repo == "fisher-byte/NaiwaHub"
    assert sources.nailong_branch == sources.naiwa_branch == "main"
    assert sources.prefer_restored and sources.max_file_size_mb == 5 and sources.index_ttl_hours == 24
    assert plugin.config.network.cache_max_entries == 200 and plugin.config.network.cache_max_mb == 256
    assert plugin.config.guard.group_mode == "off" and plugin.config.guard.group_list == []
    sections = plugin.get_webui_config_schema()["sections"]
    assert list(sections) == ["plugin", "trigger", "send", "sources", "network", "guard"]
    assert sections["plugin"]["fields"]["config_version"]["disabled"] is True
    assert "停用插件及其管理页" in sections["plugin"]["fields"]["enabled"]["hint"]
    for source in ("nailong", "naiwa"):
        assert f"local/{source}" in sections["sources"]["fields"][f"local_{source}_dir"]["hint"]
    for order, (key, section) in enumerate(sections.items()):
        root_field = NailongConfig.model_fields[key]
        model = root_field.annotation
        assert section["title"] == model.__ui_label__ == root_field.json_schema_extra["label"]
        assert section["order"] == model.__ui_order__ == order
        assert HAN.search(section["description"]) and HAN.search(section["title"])
        assert set(section["fields"]) == set(model.model_fields)
        for field in (root_field, *model.model_fields.values()):
            assert HAN.search(field.description)
            assert HAN.search(field.json_schema_extra["label"]) and HAN.search(field.json_schema_extra["hint"])
        for name, definition in model.model_fields.items():
            if get_origin(definition.annotation) is Literal:
                labels = definition.json_schema_extra["i18n"]["zh-CN"]
                for choice in get_args(definition.annotation):
                    assert HAN.search(labels["choice:" + choice])
                assert section["fields"][name]["i18n"]["zh-CN"] == labels
        for field in section["fields"].values():
            assert all(HAN.search(field[attr]) for attr in ("label", "hint", "description"))


@pytest.mark.parametrize("invalid", [
    {"sources": {"max_file_size_mb": 21}},
    *({"sources": {"nailong_repo": repo}} for repo in ("-a/b", "a-/b", "a_b/c", "a/..", "a/!", "a" * 40 + "/a")),
    *({"sources": {"naiwa_branch": ref}} for ref in ("main.", "main.lock", "a.lock/b", "a//b", "a\tb", "abc\n", "-x")),
    *({"network": {field: address}} for field in ("http_proxy", "github_proxy_prefix")
      for address in ("https://a:0", "http://a:", "http://a:99999", "https://a:bad", "http://a..b", "http://[bad]", "http://a\n")),
    {"trigger": {"prefix": " "}}, {"trigger": {"naiwa_aliases": ["奶龙"]}},
    {"trigger": {"random_aliases": []}}, {"send": {"mode": "video"}},
    {"send": {"static_gif_max_side": 0}}, {"send": {"dedup_window_size": -1}},
    {"sources": {"max_file_size_mb": 0}}, {"sources": {"index_ttl_hours": 0}},
    {"sources": {"nailong_repo": "bad"}}, {"sources": {"naiwa_branch": "../main"}},
    {"sources": {"local_naiwa_dir": "../other"}}, {"network": {"http_proxy": "file:///test"}},
    {"network": {"github_proxy_prefix": "https://"}}, {"network": {"request_timeout_seconds": 121}},
    {"network": {"cache_max_entries": 0}}, {"network": {"cache_max_mb": -1}},
    {"guard": {"user_cooldown_seconds": -1}}, {"guard": {"group_mode": "unknown"}},
    {"guard": {"group_list": ["非群号"]}},
])
def test_invalid_config(invalid):
    with pytest.raises(ValidationError):
        NailongConfig.model_validate(invalid)


def test_normalization_and_patterns():
    config = NailongConfig.model_validate({
        "sources": {"nailong_repo": " author/name.git ", "local_nailong_dir": r" D:\图片 "},
        "network": {"github_proxy_prefix": " https://example.org/// "},
        "guard": {"group_list": [" 123 ", "123"]},
    })
    assert config.sources.nailong_repo == "author/name" and config.sources.local_nailong_dir == "D:/图片"
    assert config.network.github_proxy_prefix == "https://example.org/" and config.guard.group_list == ["123"]
    plugin = create_plugin()

    def pattern():
        component = next(item for item in plugin.get_components() if item["type"] == "COMMAND")
        return re.compile(component["metadata"]["command_pattern"])

    default = pattern()
    for alias in ("奶龙", "来个奶龙", "来只奶龙", "龙来", "奶蛙", "来个奶蛙", "来只奶蛙", "蛙来", "随机表情", "奶龙状态", "奶蛙状态"):
        assert not default.fullmatch(alias) and default.fullmatch("/" + alias)
    assert default.fullmatch("/奶蛙 开心")["keyword"] == "开心"
    assert not default.fullmatch("我喜欢奶蛙")
    assert not default.fullmatch("奶龙状态 怎么样") and not default.fullmatch("/奶蛙状态 开心")
    settings = plugin.get_default_config()
    settings["trigger"].update(prefix=" + ", require_prefix=True, nailong_aliases=["龙."])
    plugin.set_plugin_config(settings)
    custom = pattern()
    assert custom.fullmatch("+龙.") and not custom.fullmatch("+龙来") and not custom.fullmatch("奶蛙")


def test_isolated_runner_and_webui(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("isolated_nailong", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "config", None)
    try:
        spec.loader.exec_module(module)
        plugin = module.create_plugin()
        assert isinstance(plugin, MaiBotPlugin)
        assert plugin.config_model.__module__ == spec.name + ".config"
        plugin.set_plugin_config({})
        components = plugin.get_components()
        registered = {item["name"]: item for item in components}
        assert len(registered) == len(components) == 8
        assert registered["nailong"]["metadata"]["aliases"] == []
        hook = registered["nailong_at_command"]
        assert hook["type"] == "HOOK_HANDLER"
        assert hook["metadata"]["hook"] == "chat.receive.after_process"
        assert hook["metadata"]["mode"] == "blocking"
        assert registered["nailong"]["type"] == "COMMAND" and registered[TOOL]["type"] == "TOOL"
        params = registered[TOOL]["metadata"]["parameters"]
        assert {param["name"]: param["default"] for param in params} == {"character": "random", "keyword_or_mood": ""}
        declaration = json.loads((ROOT / "webui.json").read_text(encoding="utf-8"))
        assert declaration["schema_version"] == 2
        page, = declaration["pages"]
        assert page["mode"] == "custom" and page["entry"] == "webui/index.html" and page["icon"] == "puzzle"
        html = (ROOT / page["entry"]).read_text(encoding="utf-8")
        assert "window.maibot.ready" in html and not re.search(r"\b(?:alert|confirm)\s*\(", html)
        assert set(page["queries"]) == {"get_status"}
        assert set(page["actions"]) == {"refresh_index", "test_draw", "check_connectivity", "clear_cache"}
        bindings = page["queries"] | page["actions"]
        assert {binding["api"] for binding in bindings.values()} == {
            name for name, item in registered.items() if item["type"] == "API"
        }
        for name, binding in bindings.items():
            api = registered[binding["api"]]
            assert binding["api"] == name
            assert api["type"] == "API" and api["metadata"]["public"] is False
        asyncio.run(exercise_lifecycle(plugin, tmp_path))
    finally:
        for name in list(sys.modules):
            if name.startswith(spec.name + "."):
                sys.modules.pop(name)


async def exercise_lifecycle(plugin, tmp_path):
    send = SimpleNamespace(text=AsyncMock(return_value=True))
    paths = SimpleNamespace(data_dir=tmp_path, runtime_dir=tmp_path)
    plugin._set_context(SimpleNamespace(send=send, paths=paths))
    await plugin.on_load()
    status = await plugin.get_status()
    assert status["loaded"] and status["generation"] == 0
    assert (await plugin.send_nailong_or_naiwa_meme())["code"] == "PERMISSION_DENIED"
    await plugin.on_config_update("bot", {}, "1")
    assert plugin.config_generation == 0
    updated = plugin.get_default_config()
    updated["trigger"]["enable_tool"] = True
    updated["sources"].update(enable_nailong=False, enable_naiwa=False)
    updated["guard"].update(group_mode="whitelist", group_list=["123"])
    plugin.set_plugin_config(updated)
    await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, updated, "2")
    assert plugin.config_generation == 1
    assert (await plugin.send_nailong_or_naiwa_meme())["code"] == "NO_SESSION"
    for context in ({"stream_id": "one"}, {"chat_id": "two"}, {"message": {"session_id": "three"}}):
        assert (await plugin.send_nailong_or_naiwa_meme(**context))["code"] == "NO_MATCH"
    assert (await plugin.test_draw())["code"] == "NO_MATCH"
    assert (await plugin.refresh_index())["success"]
    assert (await plugin.clear_cache())["success"]
    assert not (await plugin.handle_nailong("chat", text="/奶龙", group_id="456"))[0]
    send.text.assert_not_awaited()
    success, reply, level = await plugin.handle_nailong("chat", text="/奶蛙状态", group_id="123")
    assert success and "已加载" in reply and level == 2
    send.text.assert_awaited_once_with(reply, "chat")

    async def unload_during_send(*args):
        await plugin.on_unload()
        return True

    send.text.side_effect = unload_during_send
    assert not (await plugin.handle_nailong("chat", text="/奶蛙 开心"))[0]
    assert not (await plugin.get_status())["loaded"] and plugin.config_generation == 2
    assert not (await plugin.handle_nailong("chat", text="/奶龙"))[0]
    assert send.text.await_count == 2
