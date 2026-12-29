import asyncio
import os
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock
from io import BytesIO

import httpx
import pytest
from PIL import Image

from config import GuardSettings, NailongConfig
from nailong_core.converter import (InvalidMediaError, convert_static_to_single_frame_gif, detect_image_format,
                                    maybe_convert_to_gif, verify_image_bytes)
from nailong_core.image_cache import ImageCache, InvalidImageError
from nailong_core.index_store import IndexStore, parse_nailong_tree, parse_naiwa_metadata, scan_local_dir
from nailong_core.models import MemeEntry
from nailong_core.network import AsyncHttpClient, MediaTooLargeError, build_raw_url, build_trees_api_url
from nailong_core.rate_limit import AccessAndRateLimiter
from nailong_core.selector import MemeSelector


MAX = 5 * 1024 * 1024
BASE = "https://example.org/"


def picture(fmt="PNG", mode="RGB"):
    output = BytesIO()
    image = Image.new(mode, (80, 40), 0)
    if mode == "P":
        image.putpalette([0, 0, 0, 255, 0, 0])
        image.info["transparency"] = 0
        image.paste(1, (40, 0, 80, 40))
    else:
        image.paste("white", (40, 0, 80, 40))
    image.save(output, format=fmt)
    return output.getvalue()


def animation():
    output = BytesIO()
    frames = [Image.new("RGB", (10, 10), color) for color in ("blue", "red")]
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    return output.getvalue()


def blob(path="gif/龙.gif", size=100, **extras):
    return {"path": path, "size": size, "type": "blob", **extras}


def asset(**extras):
    return {"stableID": "frog", "file": "assets/表情.png", "type": "image", "format": "png", "bytes": 80,
            "title": {"zh": "开怀", "en": "delight"}, "description": {"zh": "蹦跳", "en": "jump"},
            "mood": {"id": "haha", "zh": "开心", "en": "happy"}, "tags": {"zh": ["绿色"], "en": ["green"]},
            "series": {"id": "first", "label": {"zh": "日常", "en": "daily"}}, **extras}


def test_url_encoding_and_prefix():
    raw = build_raw_url("owner/project", "main", "gif/奶 龙#?%.gif")
    assert raw == "https://raw.githubusercontent.com/owner/project/main/gif/%E5%A5%B6%20%E9%BE%99%23%3F%25.gif"
    assert build_raw_url("owner/project", "main", "gif/奶 龙#?%.gif", BASE + "/") == BASE + raw
    assert build_raw_url("owner/project", "main", "gif/奶 龙#?%.gif", "file:///tmp") == raw
    direct = "https://api.github.com/repos/owner/project/git/trees/main?recursive=1"
    assert build_trees_api_url("owner/project", "main", BASE) == direct
    assert build_trees_api_url("owner/project", "main", BASE, True) == BASE + direct


def test_tree_boundaries_and_serialization():
    records = [blob("GIF/龙.GIF", MAX), blob("images/a/b.BMP"), blob("images/1.jpg"), blob("images/2.JPEG"),
               blob("Images/3.webp"), blob("images/4.png"), blob(size=MAX + 1), blob(size=0), blob(size=True),
               blob(type="tree"), blob(mode="120000"), blob("other/龙.png"), blob("images/../a.jpg"),
               blob("/gif/a.png"), blob("gif/C:/file.jpg"), blob("gif/..\\img.gif"), blob("gif/f.txt"), None]
    entries = parse_nailong_tree({"tree": records}, MAX)
    assert [entry.ext for entry in entries] == ["gif", "bmp", "jpg", "jpeg", "webp", "png"]
    assert entries[0].is_gif and entries[0].size_bytes == MAX
    assert MemeEntry.model_validate_json(entries[0].model_dump_json()) == entries[0]


def test_naiwa_metadata():
    restored = {"file": "restored/高清.webp", "format": "webp", "bytes": MAX}
    sample = asset(restoredCopy=restored)
    invalid = [asset(type="video", restoredCopy=restored), asset(file="a.mp4"), asset(format="webm"),
               asset(file="../frog.png"), asset(file="/frog.png"), asset(bytes=MAX + 1), asset(bytes=-1),
               asset(file="a.webm", format="webm", restoredCopy=restored)]
    entry, = parse_naiwa_metadata({"assets": [sample, *invalid]}, MAX)
    assert (entry.id, entry.path, entry.ext, entry.size_bytes) == ("frog", "restored/高清.webp", "webp", MAX)
    assert all(word in entry.search_text for word in "开怀 delight 蹦跳 jump haha 开心 happy 绿色 green first 日常 daily".split())
    assert parse_naiwa_metadata({"assets": [sample]}, MAX, False)[0].path == sample["file"]
    assert parse_naiwa_metadata({"assets": [asset(bytes=MAX + 1, restoredCopy=restored)]}, MAX)[0].ext == "webp"
    for override in ({"bytes": 0}, {"bytes": MAX + 1}, {"file": "../bad.webp"}, {"format": "mp4"}, {"file": "a.webm"}):
        original, = parse_naiwa_metadata({"assets": [asset(restoredCopy=restored | override)]}, MAX)
        assert (original.path, original.ext, original.size_bytes) == (sample["file"], "png", 80)


@pytest.fixture
def client_factory():
    clients = []

    def create(handler):
        client = AsyncHttpClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return client

    yield create
    for client in clients:
        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_ttl_persistence_singleflight_and_stale(tmp_path, monkeypatch, client_factory):
    now = [100000.0]
    monkeypatch.setattr("nailong_core.index_store.time.time", lambda: now[0])
    requests = []

    async def handler(request):
        requests.append(request)
        await asyncio.sleep(0)
        if len(requests) == 1:
            return httpx.Response(200, json={"tree": [blob()]})
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"tree": [blob("images/new.jpg")]})

    client = client_factory(handler)
    config = NailongConfig()
    store = IndexStore(tmp_path, config, client)
    results = await asyncio.gather(*(store.get_entries("nailong") for _ in range(5)))
    entries, initial = results[0]
    assert initial.gif_count == initial.total_count == 1 and not initial.stale and len(requests) == 1
    index_path = tmp_path / "index/nailong_index.json"
    original = index_path.read_bytes()
    store = IndexStore(tmp_path, config, client)
    assert (await store.get_entries("nailong"))[0] == entries and len(requests) == 1
    now[0] += 24 * 3600
    stale_entries, stale = await store.get_entries("nailong")
    assert stale_entries == entries and stale.stale and stale.last_error and stale.synced_at == initial.synced_at
    assert len(requests) == 2 and index_path.read_bytes() == original

    def fail_replace(source, target):
        assert source.parent == target.parent and target == index_path
        raise OSError("模拟落盘失败")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        old, failed = await store.get_entries("nailong", force=True)
        assert old == entries and failed.stale and index_path.read_bytes() == original
        assert not list(index_path.parent.glob("*.tmp"))
    refreshed, state = await store.get_entries("nailong", force=True)
    assert not state.stale and not state.last_error and refreshed[0].ext == "jpg"
    assert index_path.read_bytes() != original


@pytest.mark.asyncio
async def test_local_and_accelerator_fallback(tmp_path, client_factory):
    requests = []

    def handler(request):
        requests.append(request.url.host)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"tree": [blob()]})
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, json={"assets": []})
        return httpx.Response(502)

    directory = tmp_path / "custom"
    directory.mkdir()
    (directory / "dragon.png").write_bytes(picture())
    (directory / "wrong.mp4").write_bytes(b"video")
    local = tmp_path / "local/naiwa/nested"
    local.mkdir(parents=True)
    (local / "frog.gif").write_bytes(animation())
    config = NailongConfig(sources={"local_nailong_dir": str(directory)},
                           network={"github_proxy_prefix": BASE, "proxy_for_api": True})
    client = client_factory(handler)
    store = IndexStore(tmp_path, config, client)
    dragons, state = await store.get_entries("nailong")
    assert state.total_count == 2 and state.local_count == state.static_count == 1
    assert dragons[-1].origin == "local" and not scan_local_dir(directory, "nailong", 1)
    frogs, state = await store.get_entries("naiwa")
    assert state.local_count == state.total_count == 1 and frogs[0].origin == "local" and not state.stale
    assert requests == ["example.org", "api.github.com", "example.org", "raw.githubusercontent.com"]
    config.sources.naiwa_branch = "offline"
    offline = IndexStore(tmp_path, config, client_factory(lambda request: httpx.Response(503)))
    backup, failed = await offline.get_entries("naiwa")
    assert backup == frogs and failed.last_error and failed.stale
    config.sources.enable_nailong = False
    assert (await store.get_entries("nailong"))[0] == dragons[1:]


class LimitedStream(httpx.AsyncByteStream):
    def __init__(self):
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in (b"123", b"456"):
            self.reads += 1
            yield chunk
        pytest.fail("超出限制后不应继续读取")

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_download_limits_and_probe(client_factory):
    streams = []

    def handler(request):
        streams.append(LimitedStream())
        headers = {"Content-Length": "500"} if request.url.path == "/large" else {}
        return httpx.Response(200, stream=streams[-1], headers=headers)

    client = client_factory(handler)
    for name in ("large", "chunked"):
        with pytest.raises(MediaTooLargeError):
            await client.download_bytes(BASE + name, 5)
    probe = await client.probe_url(BASE)
    assert probe["ok"] and probe["status_code"] == 200 and probe["url"] == BASE
    assert probe["latency_ms"] >= 0 and not probe["error"]
    assert [stream.reads for stream in streams] == [0, 2, 0] and all(stream.closed for stream in streams)


@pytest.mark.asyncio
@pytest.mark.parametrize("by_volume", [False, True])
async def test_lru_limits_and_corruption(tmp_path, client_factory, by_volume):
    image = picture()
    hits = []

    def handler(request):
        hits.append(request.url.path)
        return httpx.Response(200, content=b"<html>bad</html>" if request.url.path == "/bad" else image)

    client = client_factory(handler)
    cache = ImageCache(tmp_path, 10 if by_volume else 2, len(image) * 2 / 1024**2 if by_volume else 1)

    async def fetch(key):
        return await cache.get_or_fetch(BASE + key, client, MAX)

    with pytest.raises(InvalidImageError):
        await fetch("bad")
    assert (await cache.stats())["file_count"] == 0
    results = await asyncio.gather(fetch("first"), fetch("first"))
    assert results == [(image, False), (image, True)] and hits.count("/first") == 1
    await fetch("second")
    await asyncio.sleep(0.02)
    assert (await fetch("first"))[1]
    await asyncio.sleep(0.02)
    await fetch("third")
    assert (await fetch("first"))[1] and not (await fetch("second"))[1]
    stats = await cache.stats()
    assert stats == {"file_count": 2, "total_bytes": 2 * len(image), "total_mb": len(image) * 2 / 1024**2}
    (cache.directory / "orphan.tmp").write_bytes(b"bad")
    next(cache.directory.glob("*.img")).write_bytes(b"{}")
    assert (await cache.stats())["file_count"] == 1 and len(list(cache.directory.iterdir())) == 1
    assert await cache.clear() == len(image) and not (await cache.stats())["total_bytes"]


@pytest.mark.asyncio
async def test_clear_during_download(tmp_path, client_factory):
    started = asyncio.Event()
    resume = asyncio.Event()
    image = picture()

    async def handler(request):
        started.set()
        await resume.wait()
        return httpx.Response(200, content=image)

    cache = ImageCache(tmp_path)
    client = client_factory(handler)
    pending = asyncio.create_task(cache.get_or_fetch(BASE, client, MAX))
    await asyncio.wait_for(started.wait(), 2)
    await cache.clear()
    resume.set()
    assert await pending == (image, False)
    assert (await cache.stats())["file_count"] == 0


@pytest.mark.asyncio
async def test_prepare_remote_and_local(tmp_path, client_factory):
    image = picture()
    config = NailongConfig(network={"github_proxy_prefix": BASE})
    client = client_factory(lambda request: httpx.Response(
        200, content=b"<html>invalid" if request.url.host == "example.org" else image))
    cache = ImageCache(tmp_path)
    entry, = parse_nailong_tree({"tree": [blob("images/静态.png", len(image))]}, MAX)
    media = await cache.prepare(entry, config, client, fallback_random=True)
    assert media.raw_bytes == image and media.final_ext == "gif" and media.mime_type == "image/gif"
    assert media.converted_to_gif and media.fallback_random and not media.from_cache
    assert (await cache.prepare(entry, config, client)).from_cache
    config.send.only_gif = True
    with pytest.raises(InvalidImageError):
        await cache.prepare(entry, config, client)
    local = tmp_path / "custom"
    local.mkdir()
    target = local / "test.gif"
    target.write_bytes(animation())
    entry, = scan_local_dir(local, "naiwa", MAX)
    result = await cache.prepare(entry, config, client)
    assert not result.from_cache and not result.converted_to_gif and result.final_bytes == target.read_bytes()
    await cache.clear()
    assert target.is_file()
    target.write_bytes(b"<html>changed</html>")
    with pytest.raises(InvalidImageError):
        await cache.prepare(entry, config, client)


@pytest.mark.parametrize("fmt,mode", [("PNG", "RGBA"), ("PNG", "LA"), ("PNG", "P"), ("PNG", "RGB"), ("JPEG", "RGB")])
def test_static_conversion(fmt, mode):
    image = picture(fmt, mode)
    assert detect_image_format(image) == fmt.lower()
    converted, changed = convert_static_to_single_frame_gif(image, 40)
    assert changed and detect_image_format(converted) == "gif"
    with Image.open(BytesIO(converted)) as result:
        assert result.n_frames == 1 and result.size == (40, 20)
        if mode in {"RGBA", "LA", "P"}:
            rgba = result.convert("RGBA")
            assert rgba.getpixel((0, 0))[3] == 0 and rgba.getpixel((39, 0))[3] == 255


@pytest.mark.asyncio
async def test_animation_and_decode_fallback(monkeypatch, caplog):
    raw = animation()
    result, changed = await maybe_convert_to_gif(raw, 1)
    assert result is raw and not changed
    with Image.open(BytesIO(result)) as decoded:
        assert decoded.n_frames == 2
    assert detect_image_format(picture("BMP")) == "bmp"
    assert detect_image_format(b"RIFF\x00\x00\x00\x00WEBP") == "webp"
    assert detect_image_format(b"{}") is None
    assert await maybe_convert_to_gif(b"bad") == (b"bad", False)
    png = picture()
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert await maybe_convert_to_gif(png) == (png, False)
    assert len(caplog.records) >= 2


def test_selection_and_relaxation():
    dragon, static = parse_nailong_tree({"tree": [blob(), blob("images/静态.png")]}, MAX)
    frog, = parse_naiwa_metadata({"assets": [asset()]}, MAX)
    pool = [dragon, static, frog]
    selector = MemeSelector(dedup_window_size=2)
    assert selector.select(pool, "chat", only_gif=True) == dragon
    assert selector.select(pool, "chat", character="naiwa", only_gif=True) is None
    assert selector.select(pool, "chat", keyword_or_mood="高兴 GREEN", fallback_random_on_miss=False) == frog
    assert selector.candidates(pool, "chat", "naiwa", "未知") == ([frog], True)
    assert selector.candidates(pool, "chat", "naiwa", "未知", fallback_random_on_miss=False) == ([], False)
    selector.mark_sent("chat", dragon)
    assert selector.select(pool, "chat", character="nailong") == static
    selector.mark_sent("chat", static)
    assert selector.select(pool, "chat") == frog
    assert selector.select(pool, "chat", character="nailong") == dragon
    assert selector.candidates(pool, "chat", limit=2)[0] == [frog, dragon]
    assert selector.select([dragon], "other") == dragon
    assert len(selector.candidates(pool + [frog], "chat")[0]) == 3


def test_access_and_cooldowns():
    now = [0.0]
    guard = GuardSettings(group_mode="whitelist", group_list=["1", "2"], group_cooldown_seconds=5, user_cooldown_seconds=10)
    limiter = AccessAndRateLimiter(guard, clock=lambda: now[0])
    assert limiter.check_and_acquire("3", "alice").reason == "forbidden"
    assert not limiter.allows_group("", is_group=True) and limiter.allows_group("")
    assert limiter.check_and_acquire("1", "alice").allowed
    now[0] = 2
    assert limiter.check_and_acquire("1", "bob").retry_after == 3
    assert limiter.check_and_acquire("2", "alice").retry_after == 8
    now[0] = 5
    assert limiter.check_and_acquire("1", "bob").allowed
    now[0] = 10
    assert limiter.check_and_acquire("2", "alice").allowed
    guard.group_mode = "blacklist"
    assert not limiter.allows_group("1") and limiter.allows_group("3")
    guard.group_mode = "off"
    now[0] = 61
    assert limiter.check_and_acquire("1", "alice").allowed and len(limiter._expires) == 2
    guard.group_cooldown_seconds = guard.user_cooldown_seconds = 0
    assert limiter.check_and_acquire("1", "alice").allowed


@pytest.mark.parametrize("data", [b"GIF89a" + bytes(50), b"\x89PNG\r\n\x1a\n" + bytes(50), b"\xff\xd8\xffbad", b"BMbad"])
def test_magic_alone_is_not_an_image(data):
    with pytest.raises(InvalidMediaError):
        verify_image_bytes(data)
    assert verify_image_bytes(animation()) == "gif"


@pytest.mark.asyncio
async def test_corrupt_cache_is_refetched_and_bad_download_not_stored(tmp_path, client_factory):
    cache = ImageCache(tmp_path)
    bad = b"GIF89a" + bytes(20)
    good = picture()
    responses = iter([bad, good, good])
    client = client_factory(lambda request: httpx.Response(200, content=next(responses)))
    with pytest.raises(InvalidMediaError):
        await cache.get_or_fetch(BASE, client, MAX)
    assert not list(cache.directory.glob("*.img"))
    assert await cache.get_or_fetch(BASE, client, MAX) == (good, False)
    next(cache.directory.glob("*.img")).write_bytes(bad)
    assert await cache.get_or_fetch(BASE, client, MAX) == (good, False)
    assert await cache.get_or_fetch(BASE, client, MAX) == (good, True)


@pytest.mark.asyncio
async def test_restored_download_fallback_and_revision(tmp_path, client_factory):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(404) if request.url.path.endswith("fixed.png") else httpx.Response(200, content=picture())

    cache = ImageCache(tmp_path)
    client = client_factory(handler)
    fixed = {"file": "fixed.png", "format": "png", "bytes": 111, "sha256": "rev1"}
    sample = asset(restoredCopy=fixed, sha256="rev2")
    entry, = parse_naiwa_metadata({"assets": [sample]}, MAX)
    assert entry.revision == "rev1" and entry.fallback_revision == "rev2"
    assert entry.fallback_path == sample["file"] and entry.fallback_size == sample["bytes"]
    result = await cache.prepare(entry, NailongConfig(), client)
    assert result.entry.id == entry.id and not result.from_cache and paths[1].endswith(sample["file"])
    assert (await cache.prepare(entry, NailongConfig(), client)).from_cache
    changed = entry.model_copy(update={"fallback_revision": "rev3"})
    assert not (await cache.prepare(changed, NailongConfig(), client)).from_cache
    oversized, = parse_naiwa_metadata({"assets": [sample | {"bytes": MAX + 1}]}, MAX)
    assert not oversized.fallback_path and not oversized.fallback_size


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["naiwa", "nailong"])
async def test_reject_filtered_refresh_and_backoff(tmp_path, client_factory, source):
    healthy = {"assets": [asset()]} if source == "naiwa" else {"tree": [blob()]}
    broken = {"assets": [asset(type="video")]} if source == "naiwa" else {"tree": [blob(size=0)]}
    replies = iter([healthy, broken, healthy])
    store = IndexStore(tmp_path, NailongConfig(), client_factory(lambda request: httpx.Response(200, json=next(replies))))
    records, first = await store.get_entries(source)
    path = tmp_path / "index" / f"{source}_index.json"
    original = path.read_bytes()
    for force in (True, False, False):
        cached, state = await store.get_entries(source, force=force)
        assert cached == records and state.stale and state.synced_at == first.synced_at
        assert "不合规" in state.last_error and path.read_bytes() == original
    assert not (await store.get_entries(source, force=True))[1].stale


@pytest.mark.asyncio
@pytest.mark.parametrize("retry,delay", [("10", 60), ("120", 120), ("5000", 300)])
async def test_backoff_retry_after(tmp_path, monkeypatch, client_factory, retry, delay):
    now = [50.0]
    clock = type("Clock", (), {"time": staticmethod(lambda: 1000), "monotonic": staticmethod(lambda: now[0])})
    monkeypatch.setattr("nailong_core.index_store.time", clock)
    responses = iter([httpx.Response(429, headers={"Retry-After": retry}), httpx.Response(200, json={"tree": [blob()]})])
    store = IndexStore(tmp_path, NailongConfig(), client_factory(lambda request: next(responses)))
    assert (await store.get_entries("nailong"))[1].stale
    now[0] += delay - 1
    assert (await store.get_entries("nailong"))[1].stale
    now[0] += 1
    assert not (await store.get_entries("nailong"))[1].stale


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["index", "store", "clear", "prune"])
async def test_cancelled_disk_work_remains_locked(tmp_path, client_factory, monkeypatch, operation):
    client = client_factory(lambda request: httpx.Response(200, json={"tree": [blob()]})
                            if request.url.host == "api.github.com" else httpx.Response(200, content=picture()))
    started, release = threading.Event(), threading.Event()
    service = IndexStore(tmp_path, NailongConfig(), client) if operation == "index" else ImageCache(tmp_path)

    def blocking(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    if operation == "index":
        import nailong_core.index_store as index_module
        original = index_module.atomic_write
        monkeypatch.setattr(index_module, "atomic_write", blocking)
        work = service.get_entries("nailong")
    else:
        method = "_" + operation
        original = getattr(service, method)
        monkeypatch.setattr(service, method, blocking)
        if operation == "store":
            work = service.get_or_fetch(BASE, client, MAX)
        elif operation == "clear":
            work = service.clear()
        else:
            work = service.stats()
    task = asyncio.create_task(work)
    assert await asyncio.to_thread(started.wait, 1)
    task.cancel()
    closing = asyncio.create_task(service.close())
    await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.sleep(0.02)
    try:
        assert not task.done() and not closing.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await closing


@pytest.mark.asyncio
async def test_cache_errors_are_nonfatal(tmp_path, monkeypatch, caplog):
    cache = ImageCache(tmp_path, cache_max_entries=1)
    raw = picture()
    client = AsyncMock()
    client.download_bytes.return_value = raw
    attempts = []

    def deny(*args):
        attempts.append(args)
        raise PermissionError("占用")

    with monkeypatch.context() as patch:
        patch.setattr("nailong_core.image_cache.atomic_write", deny)
        assert await cache.get_or_fetch(BASE, client, MAX) == (raw, False)
        assert len(attempts) == 3 and not (await cache.stats())["file_count"]
    assert await cache.get_or_fetch(BASE, client, MAX) == (raw, False)
    with monkeypatch.context() as patch:
        patch.setattr(os, "utime", deny)
        assert await cache.get_or_fetch(BASE, client, MAX) == (raw, True)
    with monkeypatch.context() as patch:
        unlink = Path.unlink
        patch.setattr(Path, "unlink", lambda path, **kwargs: deny(path) if path.suffix == ".img" else unlink(path, **kwargs))
        assert await cache.get_or_fetch(BASE + "other", client, MAX) == (raw, False)
        stats = await cache.stats()
        assert stats["file_count"] == 2 and stats["total_bytes"] == 2 * len(raw)
    assert (await cache.stats())["file_count"] == 1 and "缓存操作失败" in caplog.text


@pytest.mark.asyncio
async def test_stale_source_prefers_cached_original(tmp_path, client_factory):
    config = NailongConfig()
    cache = ImageCache(tmp_path)
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(200, content=picture())

    client = client_factory(handler)
    sample = asset(restoredCopy={"file": "fixed.png", "format": "png", "bytes": 120})
    original, = parse_naiwa_metadata({"assets": [sample]}, MAX, False)
    restored, = parse_naiwa_metadata({"assets": [sample]}, MAX)
    await cache.prepare(original, config, client)
    remote = parse_nailong_tree({"tree": [blob(f"gif/{number}.gif") for number in range(5)]}, MAX)
    choices = await cache.prioritize(remote + [restored], config, degraded=True)
    assert choices[0] == restored
    assert (await cache.prepare(choices[0], config, client)).from_cache
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_index_timeout_falls_back_before_outer_deadline(tmp_path, client_factory):
    async def slow(request):
        await asyncio.sleep(5)

    directory = tmp_path / "local/nailong"
    directory.mkdir(parents=True)
    (directory / "local.png").write_bytes(picture())
    store = IndexStore(tmp_path, NailongConfig(), client_factory(slow))
    entries, state = await store.get_entries("nailong", fetch_budget=0.02)
    assert state.stale and "超时" in state.last_error and entries[0].origin == "local"
    assert (await asyncio.wait_for(store.get_entries("nailong"), 1))[0] == entries
