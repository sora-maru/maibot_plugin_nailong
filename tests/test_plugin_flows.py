import asyncio
import base64
import json
import re
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF
from PIL import Image

import plugin as module
from nailong_core.network import AsyncHttpClient


pytestmark = pytest.mark.asyncio
IGNORED = (False, "", 0)


def png(noisy=False):
    image = Image.effect_noise((800, 700), 100).convert("RGB") if noisy else Image.new("RGB", (20, 15), "red")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def tree(*names):
    return {"tree": [{"path": "images/" + name, "size": 200, "type": "blob"} for name in names]}


def metadata():
    return {"assets": [{"file": "images/happy.png", "stableID": "frog-happy", "title": {"zh": "笑脸"},
                         "mood": {"en": "happy"}, "type": "image", "format": "png", "bytes": 200}]}


@pytest_asyncio.fixture
async def setup_plugin(tmp_path, monkeypatch):
    calls = []
    image = png()
    plugins = []

    async def create(handler=None, **updates):
        async def transport(request):
            calls.append(request)
            if handler:
                return await handler(request)
            if request.url.host == "api.github.com":
                return httpx.Response(200, json=tree("dragon.png"))
            if request.url.path.endswith("metadata.json"):
                return httpx.Response(200, json=metadata())
            return httpx.Response(200, content=image)

        monkeypatch.setattr(module, "AsyncHttpClient", lambda *args: AsyncHttpClient(*args, transport=httpx.MockTransport(transport)))
        plugin = module.create_plugin()
        plugins.append(plugin)
        settings = plugin.get_default_config()
        for section, changes in updates.items():
            settings[section].update(changes)
        plugin.set_plugin_config(settings)
        paths = SimpleNamespace(data_dir=tmp_path / "data", runtime_dir=tmp_path / "runtime")
        send = SimpleNamespace(**{key: AsyncMock(return_value=True) for key in ("emoji", "image", "text")})
        plugin._set_context(SimpleNamespace(paths=paths, send=send))
        await plugin.on_load()
        return plugin, send, calls

    yield create
    for plugin in plugins:
        if plugin.services:
            await plugin.on_unload()


@pytest.mark.parametrize("text", ["/奶蛙 开心", "/来只奶蛙 开心", "/蛙来", "/随机表情", "/龙来", "/奶龙"])
async def test_command_and_sdk_context(setup_plugin, text):
    plugin, send, calls = await setup_plugin(send={"fallback_random_on_miss": False})
    assert not calls
    message = {"session_id": "session", "processed_plain_text": text,
               "message_info": {"group_info": {"group_id": 123}, "user_info": {"user_id": 456}}}
    assert await plugin.handle_nailong(message=message) == (True, "", 2)
    encoded, target = send.emoji.await_args.args
    assert target == "session" and not encoded.startswith("data:")
    with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as result:
        assert result.format == "GIF" and result.n_frames == 1
    assert not plugin.services.limiter.check_and_acquire("123", "other", commit=False).allowed
    assert not plugin.services.limiter.check_and_acquire("other", "456", commit=False).allowed
    assert await plugin.handle_nailong("session", text="/奶蛙 今天不存在的词") != IGNORED
    assert send.emoji.await_count == 1
    assert "没有符合" in send.text.await_args.args[0]
    status = await plugin.handle_nailong("session", text="/奶龙状态")
    assert status[0] and status[2] == 2
    assert all(term in status[1] for term in ("奶龙", "奶蛙", "GIF", "静态", "本地", "缓存", "最近同步"))


async def test_prefix_and_permissions(setup_plugin):
    plugin, send, calls = await setup_plugin(trigger={"prefix": "+", "require_prefix": True, "naiwa_aliases": ["小蛙"]},
                                             guard={"group_mode": "whitelist", "group_list": ["42"]})
    for text in ("小蛙", "/小蛙", "+奶蛙", "我喜欢小蛙", "+小蛙开心", "聊天"):
        assert await plugin.handle_nailong("chat", text=text, group_id="42", matched_groups={"alias": "小蛙"}) == IGNORED
    assert await plugin.handle_nailong("chat", text="+小蛙", group_id="43") == IGNORED
    assert await plugin.handle_nailong("chat", text="+小蛙", scope="group") == IGNORED
    assert not calls and send.text.await_count == 0
    groups = {"prefix": "+", "alias": "小蛙", "keyword": "开心"}
    assert await plugin.handle_nailong("chat", matched_groups=groups, group_id=42) == (True, "", 2)
    send.emoji.assert_awaited_once()


@pytest.mark.parametrize("notify", [True, False])
async def test_cooldowns_and_concurrent_requests(setup_plugin, notify):
    plugin, send, _ = await setup_plugin(guard={"notify_on_cooldown": notify, "group_mode": "blacklist", "group_list": ["9"]},
                                          trigger={"enable_tool": True})
    assert await plugin.handle_nailong("room", text="/奶龙", group_id="9") == IGNORED
    tool = plugin.send_nailong_or_naiwa_meme
    assert (await tool(stream_id="room", group_id="9"))["code"] == "PERMISSION_DENIED"
    first, second = await asyncio.gather(*(plugin.handle_nailong("room", text="/奶龙", group_id="1", user_id=user)
                                           for user in ("alice", "bob")))
    assert first == (True, "", 2) and second[0] and second[2] == 2
    if notify:
        assert "秒" in second[1]
        send.text.assert_awaited_once_with(second[1], "room")
    else:
        assert second[1] == "" and not send.text.await_count
    assert (await tool(chat_id="other", group_id="2", user_id="alice"))["code"] == "COOLDOWN"
    assert send.emoji.await_count == 1


@pytest.mark.parametrize("mode,emoji_result,fallback,method", [
    ("emoji", True, True, "emoji"), ("emoji", False, True, "image"),
    ("emoji", RuntimeError("failure"), True, "image"), ("image", False, False, "image"),
])
async def test_tool_result_and_send_modes(setup_plugin, mode, emoji_result, fallback, method):
    plugin, send, _ = await setup_plugin(trigger={"enable_tool": True}, send={"mode": mode, "fallback_to_image": fallback})
    if isinstance(emoji_result, Exception):
        send.emoji.side_effect = emoji_result
    else:
        send.emoji.return_value = emoji_result
    tool = plugin.send_nailong_or_naiwa_meme
    assert (await tool("unknown", stream_id="here"))["code"] == "INVALID_ARGUMENT"
    assert (await tool())["code"] == "NO_SESSION"
    result = await tool("naiwa", "高兴", chat_id="here")
    assert result["success"] and result["character"] == "naiwa" and result["entry_id"] == "frog-happy"
    assert result["send_method"] == method and result["converted_to_gif"] and result["format"] == "gif"
    assert result["title"] == "笑脸" and not result["fallback_random"] and result["message"]
    assert send.emoji.await_count == int(mode == "emoji") and send.image.await_count == int(method == "image")
    assert getattr(send, method).await_args.args[1] == "here"
    if mode != method:
        assert send.emoji.await_args == send.image.await_args
    miss = await tool("naiwa", "不存在的词", message={"session_id": "session"})
    assert miss["success"] and miss["fallback_random"] and miss["from_cache"]


async def test_send_failure_does_not_charge(setup_plugin):
    plugin, send, _ = await setup_plugin(send={"fallback_to_image": False}, trigger={"enable_tool": True})
    send.emoji.return_value = False
    kwargs = {"stream_id": "here", "group_id": "123", "user_id": "456"}
    assert (await plugin.send_nailong_or_naiwa_meme("nailong", **kwargs))["code"] == "SEND_FAILED"
    assert not plugin.services.selector._recent and not plugin.services.limiter._expires
    send.image.assert_not_awaited()
    send.emoji.return_value = True
    assert await plugin.handle_nailong(text="/奶龙", **kwargs) == (True, "", 2)
    assert plugin.services.selector._recent and plugin.services.limiter._expires


@pytest.mark.parametrize("failure", ["404", "timeout", "too_large", "html", "all"])
async def test_retry_bad_candidates(setup_plugin, failure):
    downloads = []

    async def handler(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=tree("1.png", "2.png", "3.png", "4.png"))
        downloads.append(request.url)
        if len(downloads) > 1 and failure != "all":
            return httpx.Response(200, content=png())
        if failure == "timeout":
            raise httpx.ReadTimeout("模拟超时")
        if failure == "too_large":
            return httpx.Response(200, headers={"Content-Length": str(6 * 1024**2)})
        if failure == "html":
            return httpx.Response(200, content=b"<html>not an image</html>")
        return httpx.Response(404)

    plugin, send, _ = await setup_plugin(handler, trigger={"enable_tool": True})
    result = await plugin.send_nailong_or_naiwa_meme("nailong", stream_id="session")
    assert len(set(downloads)) == len(downloads) == (3 if failure == "all" else 2)
    if failure == "all":
        assert result["code"] == "MEDIA_FAILED" and not send.emoji.await_count
    else:
        assert result["success"] and send.emoji.await_count == 1


async def test_local_offline_and_disabled_tool(setup_plugin, tmp_path):
    async def offline(request):
        return httpx.Response(503)

    local = tmp_path / "custom"
    local.mkdir()
    (local / "dragon.png").write_bytes(png())
    plugin, send, calls = await setup_plugin(offline, sources={"local_nailong_dir": str(local)})
    assert (await plugin.send_nailong_or_naiwa_meme(stream_id="abc"))["code"] == "PERMISSION_DENIED"
    assert (await plugin.get_status())["sources"]["nailong"]["local_count"] == 1 and not calls
    assert await plugin.handle_nailong("room", text="/奶龙") == (True, "", 2)
    assert send.emoji.await_count == 1
    result = await plugin.refresh_index("nailong")
    assert not result["success"] and result["sources"]["nailong"]["stale"]
    assert all(request.url.host == "api.github.com" for request in calls)


async def test_admin_endpoints_and_bounded_preview(setup_plugin):
    raw = png(noisy=True)

    async def handler(request):
        if request.headers.get("range"):
            return httpx.Response(206)
        if "api.github.com" in str(request.url):
            return httpx.Response(200, json=tree("big.png"))
        return httpx.Response(200, content=raw)

    plugin, send, calls = await setup_plugin(handler, network={"github_proxy_prefix": "https://example.org/"},
                                             send={"convert_static_to_gif": False})
    status = await plugin.get_status()
    assert not calls and status["cache"]["max_entries"] == 200 and status["config"]["send_mode"] == "emoji"
    assert not (await plugin.refresh_index("unknown"))["success"]
    updated = await plugin.refresh_index("nailong")
    assert updated["success"] and updated["elapsed_ms"] >= 0 and len(calls) == 1
    assert updated["sources"]["nailong"]["static_count"] == 1
    assert not updated["sources"]["naiwa"]["synced_at"]
    draw = await plugin.test_draw("nailong")
    assert draw["success"] and not draw["from_cache"] and draw["format"] == "png" and draw["size_bytes"] == len(raw)
    assert len(json.dumps(draw).encode()) < 56000
    prefix, encoded = draw["preview_data_url"].split(",")
    assert prefix == "data:image/png;base64"
    with Image.open(BytesIO(base64.b64decode(encoded, validate=True))) as preview:
        assert max(preview.size) <= 420 and preview.format == "PNG"
    assert (await plugin.test_draw("nailong"))["from_cache"]
    assert not send.image.await_count and not send.emoji.await_count and not plugin.services.selector._recent
    assert not plugin.services.limiter._expires
    checks = (await plugin.check_connectivity())["results"]
    assert len(checks) == 4 and all(item["ok"] for item in checks)
    assert all(set(item) == {"name", "url", "ok", "status_code", "latency_ms", "error"} for item in checks)
    cleared = await plugin.clear_cache()
    assert cleared["released_bytes"] == len(raw) and cleared["cache"]["file_count"] == 0


async def test_reload_while_downloading(setup_plugin):
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=tree("dragon.png"))
        started.set()
        await release.wait()
        return httpx.Response(200, content=png())

    plugin, send, _ = await setup_plugin(handler)
    old = plugin.services
    await plugin.on_config_update("bot", {}, "1")
    assert plugin.services is old and plugin.config_generation == 0
    pending = asyncio.create_task(plugin.handle_nailong("chat", text="/奶龙"))
    await asyncio.wait_for(started.wait(), 2)
    updated = plugin.get_default_config()
    updated["send"]["mode"] = "image"
    plugin.set_plugin_config(updated)
    await asyncio.wait_for(plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, updated, "2"), 2)
    current = plugin.services
    assert old.client._client.is_closed and current is not old and current.config.send.mode == "image"
    release.set()
    assert await pending == IGNORED
    assert not send.emoji.await_count and not send.image.await_count and not send.text.await_count
    assert not current.selector._recent and not current.limiter._expires and not (await current.cache.stats())["file_count"]
    assert plugin.config_generation == 1
    await plugin.on_unload()
    assert current.client._client.is_closed and plugin.services is None
    assert await plugin.handle_nailong("chat", text="/奶蛙") == IGNORED


async def test_reload_during_index_refresh(setup_plugin, tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        started.set()
        await release.wait()
        return httpx.Response(200, json=tree("old.png"))

    plugin, send, _ = await setup_plugin(handler)
    pending = asyncio.create_task(plugin.refresh_index("nailong"))
    await asyncio.wait_for(started.wait(), 2)
    settings = plugin.get_default_config()
    settings["sources"]["nailong_branch"] = "new"
    plugin.set_plugin_config(settings)
    await asyncio.wait_for(plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, settings, "3"), 2)
    release.set()
    assert (await pending)["code"] == "STALE"
    assert not (tmp_path / "data/index/nailong_index.json").exists()
    assert not (await plugin.get_status())["sources"]["nailong"]["total_count"]
    send.emoji.assert_not_awaited()


def registered_pattern(plugin):
    command = next(item for item in plugin.get_components() if item["type"] == "COMMAND")
    assert command["metadata"]["aliases"] == []
    return re.compile(command["metadata"]["command_pattern"])


async def test_all_command_forms(setup_plugin):
    plugin, _, _ = await setup_plugin()
    pattern = registered_pattern(plugin)
    trigger = plugin.config.trigger
    for alias in trigger.nailong_aliases + trigger.naiwa_aliases + trigger.random_aliases + trigger.status_aliases:
        status = alias in trigger.status_aliases
        for suffix in ("",) if status else ("", " 开心"):
            body = alias + suffix
            direct = "/" + body
            assert await plugin.nailong_at_command({"processed_plain_text": direct}) == {"action": "continue"}
            match = pattern.search(direct)
            assert match["status" if status else "alias"] == alias
            assert match["keyword"] == (suffix.strip() or None)
            for prefix in ("@bot ", "@bot /", "@bot @bot ", "@bot ///"):
                text = prefix + body
                message = {"processed_plain_text": text, "is_at": True, "session_id": "chat"}
                result = await plugin.nailong_at_command(message, hook_name="chat.receive.after_process")
                assert result == {"action": "continue", "modified_kwargs": {
                    "message": {**message, "processed_plain_text": direct}}}
                assert message["processed_plain_text"] == text


async def test_structured_mention_identity(setup_plugin):
    plugin, _, _ = await setup_plugin()
    bot = {"type": "at", "data": {"target_user_id": "1", "target_user_cardname": "bot"}}
    other = {"type": "at", "target_user_id": "2", "target_user_nickname": "其他群友"}
    space = {"type": "text", "data": "\t "}
    message = {"account_id": "1", "processed_plain_text": " @bot\t@bot 奶龙",
               "raw_message": {"components": [space, bot, space, bot]}}
    result = await plugin.nailong_at_command(message)
    assert result["modified_kwargs"]["message"]["processed_plain_text"] == "/奶龙"
    for parts, text in (
        ([other], "@其他群友 奶龙"), ([other, bot], "@其他群友 @bot 奶龙"),
        ([bot, other], "@bot @其他群友 奶龙"), ([bot], "@bot2 奶龙"),
        ([bot], "@其他群友 奶龙"), ([bot], "@bot @bot 奶龙"),
        ([{"type": "text", "data": "正文"}, bot], "@bot 奶龙"),
        ([{"type": "text", "data": "\n"}, bot], "@bot 奶龙"),
    ):
        payload = {**message, "raw_message": parts, "processed_plain_text": text, "is_at": True}
        assert await plugin.nailong_at_command(payload) == {"action": "continue"}


async def test_no_interception_or_multiline(setup_plugin):
    plugin, _, _ = await setup_plugin()
    pattern = registered_pattern(plugin)
    for text in ("奶龙 好可爱", "奶蛙 表情包", "随机表情 真多", "奶龙状态 怎么样", "@其他群友 奶龙"):
        assert pattern.search(text) is None
        message = {"processed_plain_text": text, "is_at": False, "is_mentioned": False}
        assert await plugin.nailong_at_command(message) == {"action": "continue"}
        assert await plugin.handle_nailong("chat", text=text) == IGNORED
    for separator in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029":
        for body in (f"奶龙 开心{separator}继续", f"奶龙{separator}", f"{separator}奶龙"):
            assert pattern.search("/" + body) is None
            for prefix in ("@bot ", "@bot /"):
                message = {"processed_plain_text": prefix + body, "is_mentioned": True, "bot_name": "bot"}
                assert await plugin.nailong_at_command(message) == {"action": "continue"}
    for text in ("@bot 奶龙状态 怎么样", "@bot /奶蛙状态 开心", "@bot 其他", "奶龙"):
        assert await plugin.nailong_at_command({"processed_plain_text": text, "is_at": True}) == {"action": "continue"}


@pytest.mark.parametrize("text,identity", [
    ("@其他群友 奶龙 麦麦", {"bot_name": "麦麦"}),
    ("@其他群友 奶龙 麦麦", {}),
    ("@麦麦 奶龙", {}),
    ("@麦麦2 奶龙", {"bot_name": "麦麦"}),
    ("@麦麦 @其他群友 奶龙", {"bot_name": "麦麦"}),
    ("@其他群友 @麦麦 奶龙", {"bot_name": "麦麦"}),
])
async def test_text_mention_without_verified_identity(setup_plugin, text, identity):
    plugin, send, _ = await setup_plugin()
    message = {"processed_plain_text": text, "is_at": False, "is_mentioned": True,
               "raw_message": [{"type": "text", "data": text}], **identity}
    assert await plugin.nailong_at_command(message) == {"action": "continue"}
    assert registered_pattern(plugin).search(text) is None
    assert await plugin.handle_nailong("chat", message=message) == IGNORED
    send.emoji.assert_not_awaited()


@pytest.mark.parametrize("text,is_at,identity,expected", [
    ("@10000 奶龙", False, {"account_id": "10000"}, "/奶龙"),
    ("@麦麦 奶蛙 开心", False, {"bot_name": "麦麦"}, "/奶蛙 开心"),
    ("@10000 @BOT @Mai 奶蛙 开心", False,
     {"self_id": 10000, "bot_nickname": "bot", "bot_aliases": ["@mai"]}, "/奶蛙 开心"),
    ("@麦麦 奶龙", True, {}, "/奶龙"),
    ("@麦麦 @麦麦 奶蛙 开心", True, {"account_id": "10000"}, "/奶蛙 开心"),
])
async def test_text_mention_with_verified_identity(setup_plugin, text, is_at, identity, expected):
    plugin, send, _ = await setup_plugin()
    message = {"processed_plain_text": text, "is_at": is_at, "is_mentioned": not is_at, **identity}
    result = await plugin.nailong_at_command(message)
    updated = result["modified_kwargs"]["message"]
    assert updated["processed_plain_text"] == expected
    assert await plugin.handle_nailong("chat", message=updated) == (True, "", 2)
    send.emoji.assert_awaited_once()


async def test_hook_switches_and_optional_prefix(setup_plugin):
    plugin, _, _ = await setup_plugin()
    message = {"processed_plain_text": "@bot 奶蛙状态", "is_mentioned": True, "bot_name": "bot"}
    assert await plugin.nailong_at_command("invalid") == {"action": "continue"}
    assert await plugin.nailong_at_command({**message, "is_mentioned": 1}) == {"action": "continue"}
    for section, key in (("trigger", "enable_command"), ("plugin", "enabled")):
        config = plugin.get_default_config()
        config[section][key] = False
        plugin.set_plugin_config(config)
        assert await plugin.nailong_at_command(message) == {"action": "continue"}
    config = plugin.get_default_config()
    config["trigger"].update(require_prefix=False, prefix="++")
    plugin.set_plugin_config(config)
    await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, config, "5")
    pattern = registered_pattern(plugin)
    assert pattern.search("奶蛙状态") and pattern.search("++奶蛙状态")
    assert await plugin.handle_nailong("chat", text="奶蛙状态") != IGNORED
    result = await plugin.nailong_at_command(message)
    assert result["modified_kwargs"]["message"]["processed_plain_text"] == "++奶蛙状态"


async def test_structured_mention_and_stale_groups(setup_plugin):
    plugin, send, _ = await setup_plugin(send={"fallback_random_on_miss": False})
    text = "@机器人 奶蛙 开心"
    groups = {"prefix": "/", "alias": "奶蛙", "keyword": "开心"}
    assert await plugin.handle_nailong("chat", text=text) == IGNORED
    assert await plugin.handle_nailong("chat", text=text, matched_groups=groups) == (True, "", 2)
    assert await plugin.handle_nailong("chat", text="/奶蛙", matched_groups={"alias": "失效别名"}) == IGNORED
    assert await plugin.handle_nailong("chat", text="/奶龙状态 怎么样") == IGNORED
    assert await plugin.handle_nailong("chat", text="@机器人 奶蛙状态", matched_groups={"prefix": "/", "status": "奶蛙状态"}) != IGNORED
    send.emoji.assert_awaited_once()


async def test_reload_carries_history_and_guard(setup_plugin):
    plugin, send, _ = await setup_plugin()
    assert await plugin.handle_nailong("room", text="/奶龙", group_id="11", user_id="22") == (True, "", 2)
    assert await plugin.handle_nailong("room", text="/奶蛙") == (True, "", 2)
    old = plugin.services
    old.limiter._expires[("user", "expired")] = -1
    config = plugin.get_default_config()
    config["send"]["dedup_window_size"] = 1
    config["network"]["cache_max_entries"] = 9
    plugin.set_plugin_config(config)
    await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, config, "4")
    service = plugin.services
    assert ("user", "expired") not in service.limiter._expires
    assert list(service.selector._recent["room"]) == [old.selector._recent["room"][-1]]
    assert service.selector._recent["room"].maxlen == 1
    assert await plugin.handle_nailong("other", text="/奶龙", user_id="22") == (True, "", 2)
    assert await plugin.handle_nailong("room", text="/奶龙", group_id="11") == (True, "", 2)
    assert send.emoji.await_count == 2


@pytest.mark.parametrize("action", ["refresh_index", "test_draw", "check_connectivity", "send_nailong_or_naiwa_meme", "handle_nailong"])
async def test_end_to_end_deadline(setup_plugin, monkeypatch, action):
    monkeypatch.setattr(module, "WEB_BUDGET", 0.08)
    monkeypatch.setattr(module, "CHAT_BUDGET", 0.08)

    async def slow(request):
        await asyncio.sleep(0.05)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=tree("slow.png"))
        await asyncio.sleep(10)

    plugin, send, _ = await setup_plugin(slow, trigger={"enable_tool": True})
    args = {"test_draw": {"character": "nailong"}, "handle_nailong": {"stream_id": "here", "text": "/奶龙"},
            "send_nailong_or_naiwa_meme": {"stream_id": "here", "character": "nailong"}}
    result = await asyncio.wait_for(getattr(plugin, action)(**args.get(action, {})), 0.6)
    if action == "handle_nailong":
        assert result[0] and "超时" in result[1]
    else:
        assert result["code"] == "TIMEOUT" and "超时" in result["message"]
    assert not send.emoji.await_count and not plugin.services.limiter._expires


async def test_stream_closed_before_client_on_reload(setup_plugin, monkeypatch):
    started = asyncio.Event()
    events = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.sleep(10)
            yield png()

        async def aclose(self):
            await asyncio.sleep(0.01)
            events.append("stream")

    async def handler(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=tree("slow.png"))
        return httpx.Response(200, stream=Stream())

    monkeypatch.setattr(module, "DRAIN_SECONDS", 0.05)
    plugin, send, _ = await setup_plugin(handler)
    old = plugin.services.client
    close = old.aclose

    async def record_close():
        events.append("client")
        await close()

    monkeypatch.setattr(old, "aclose", record_close)
    pending = asyncio.create_task(plugin.test_draw("nailong"))
    await asyncio.wait_for(started.wait(), 1)
    await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, plugin.get_default_config(), "4")
    assert events == ["stream", "client"] and (await pending)["code"] == "STALE"
    assert not send.emoji.await_count


async def test_rpc_limit_and_converted_expansion(setup_plugin, monkeypatch):
    plugin, send, _ = await setup_plugin(sources={"max_file_size_mb": 1})
    with monkeypatch.context() as patch:
        patch.setattr(module, "MAX_RPC_MEDIA_BYTES", 8)
        assert not await plugin._send(plugin.services, b"123456789", "room")
        send.emoji.assert_not_awaited()

    async def expanded(*args):
        return bytes(1024**2 + 1), True

    monkeypatch.setattr("nailong_core.image_cache.maybe_convert_to_gif", expanded)
    result = await plugin.test_draw("nailong")
    assert result["format"] == "png" and not result["converted_to_gif"]


async def test_offline_cached_choice_wins(setup_plugin):
    failed = False

    async def handler(request):
        if failed:
            return httpx.Response(503)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=tree("target.png", "1.png", "2.png", "3.png", "4.png"))
        return httpx.Response(200, content=png())

    plugin, send, calls = await setup_plugin(handler)
    assert (await plugin.test_draw("nailong", "target"))["success"]
    failed = True
    assert not (await plugin.refresh_index("nailong"))["success"]
    before = len(calls)
    draw = await plugin.test_draw("nailong")
    assert draw["success"] and draw["from_cache"] and len(calls) == before
    assert await plugin.handle_nailong("room", text="/奶龙") == (True, "", 2)
    send.emoji.assert_awaited_once()
