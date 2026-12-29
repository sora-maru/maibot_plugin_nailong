from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .converter import InvalidMediaError, detect_image_format, is_animated_gif, maybe_convert_to_gif, verify_image_bytes
from .disk import finish_thread
from .index_store import atomic_write
from .models import MemeEntry, PreparedMedia
from .network import AsyncHttpClient, MediaTooLargeError, build_raw_url

if TYPE_CHECKING:
    if __package__ == "nailong_core":
        from config import NailongConfig
    else:
        from ..config import NailongConfig


InvalidImageError = InvalidMediaError
logger = logging.getLogger(__name__)
MAX_RPC_MEDIA_BYTES = (32 * 1024 * 1024 - 65536) // 4 * 3


def _attempt(operation, *args) -> bool:
    for delay in (0, 0.02, 0.05):
        if delay:
            time.sleep(delay)
        try:
            operation(*args)
            return True
        except OSError as exc:
            if delay == 0.05:
                logger.warning("缓存操作失败：%s / %s", getattr(operation, "__name__", "文件操作"), type(exc).__name__)
    return False


def _digest(url: str, revision: str) -> str:
    return hashlib.sha256(f"{url}\n{revision}".encode()).hexdigest()


def _variants(entry, config):
    sources = config.sources
    repo = getattr(sources, f"{entry.source}_repo")
    branch = getattr(sources, f"{entry.source}_branch")
    for path, size, revision in ((entry.path, entry.size_bytes, entry.revision),
                                 (entry.fallback_path, entry.fallback_size, entry.fallback_revision)):
        if not path or not 0 < size <= min(sources.max_file_size_mb * 1024**2, MAX_RPC_MEDIA_BYTES):
            continue
        if config.send.only_gif and not path.lower().endswith(".gif"):
            continue
        url = build_raw_url(repo, branch, path)
        accelerated = build_raw_url(repo, branch, path, config.network.github_proxy_prefix)
        yield url, accelerated, revision or str(size)


def validate_image(data: bytes, max_bytes: int) -> str:
    if len(data) > max_bytes:
        raise MediaTooLargeError("图片体积超过上限")
    return verify_image_bytes(data)


def _read_image(path: Path, max_bytes: int) -> bytes:
    with path.open("rb") as file:
        data = file.read(max_bytes + 1)
    validate_image(data, max_bytes)
    return data


def _read_local(entry: MemeEntry, max_bytes: int) -> bytes:
    path = Path(entry.path)
    if not path.is_absolute() or path.is_symlink() or path.resolve(strict=True) != path or not path.is_file():
        raise InvalidImageError("本地图片路径已失效")
    return _read_image(path, max_bytes)


class ImageCache:
    def __init__(self, runtime_dir: Path, cache_max_entries: int = 200, cache_max_mb: float = 256):
        self.directory = Path(runtime_dir) / "cache"
        self.max_entries = cache_max_entries
        self.max_bytes = int(cache_max_mb * 1024 * 1024)
        self._lock = asyncio.Lock()
        self._downloads = [asyncio.Lock() for _ in range(32)]
        self._generation = 0
        self._initialized = False
        self._closed = False
        self._prefer_disk_until = 0

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._generation += 1

    @property
    def prefer_disk(self) -> bool:
        return time.monotonic() < self._prefer_disk_until

    def _names(self):
        try:
            return {path.stem for path in self.directory.glob("*.img") if path.is_file() and not path.is_symlink()}
        except OSError:
            return set()

    async def prioritize(self, choices, config, degraded=False):
        if not choices:
            return []
        if degraded:
            self._prefer_disk_until = time.monotonic() + 60
        return await asyncio.to_thread(self._prioritize, choices, config)

    def _prioritize(self, choices, config):
        names = self._names()
        ready, remote = [], []
        for entry in choices:
            available = entry.origin == "local" or (names and any(
                _digest(url, revision) in names for url, _, revision in _variants(entry, config)
            ))
            (ready if available else remote).append(entry)
        if self.prefer_disk:
            return (ready + remote)[:3]
        if ready and choices[0] is not ready[0]:
            return [choices[0], ready[0], *[item for item in choices[1:3] if item is not ready[0]]][:3]
        return choices[:3]

    def _prune(self, inspect: bool = False) -> dict:
        self.directory.mkdir(parents=True, exist_ok=True)
        files = []
        for path in self.directory.iterdir():
            if not path.is_symlink() and not path.is_file():
                continue
            stat = path.lstat()
            invalid = (path.is_symlink() or not re.fullmatch(r"[0-9a-f]{64}\.img", path.name)
                       or not 0 < stat.st_size <= self.max_bytes)
            if inspect and not invalid:
                try:
                    with path.open("rb") as file:
                        invalid = not detect_image_format(file.read(16))
                except OSError:
                    logger.warning("缓存文件暂时不可读")
            if invalid and _attempt(path.unlink):
                continue
            files.append((stat.st_mtime_ns, path, stat.st_size))
        total = sum(size for _, _, size in files)
        count = len(files)
        for _, path, size in sorted(files):
            if count <= self.max_entries and total <= self.max_bytes:
                break
            if _attempt(path.unlink):
                count -= 1
                total -= size
        self._initialized = True
        return {"file_count": count, "total_bytes": total, "total_mb": total / 1024 / 1024}

    def _lookup(self, path: Path, maximum: int) -> bytes | None:
        if not self._initialized:
            _attempt(self._prune, True)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            data = _read_image(path, min(maximum, self.max_bytes))
        except OSError:
            return None
        except ValueError:
            _attempt(path.unlink)
            return None
        _attempt(os.utime, path)
        return data

    def _store(self, path: Path, data: bytes) -> None:
        if _attempt(atomic_write, path, data):
            _attempt(self._prune)

    async def get_or_fetch(self, url: str, client: AsyncHttpClient, max_bytes: int, *,
                           proxy_url: str = "", revision: str = "") -> tuple[bytes, bool]:
        digest = _digest(url, revision)
        path = self.directory / f"{digest}.img"
        async with self._downloads[int(digest[:2], 16) % len(self._downloads)]:
            async with self._lock:
                if self._closed:
                    raise RuntimeError("图片缓存已停用")
                generation = self._generation
                data = await finish_thread(self._lookup, path, max_bytes)
                if data is not None:
                    return data, True
            if proxy_url and proxy_url != url:
                try:
                    data = await client.download_bytes(proxy_url, max_bytes)
                    await asyncio.to_thread(validate_image, data, max_bytes)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                    data = None
            if data is None:
                data = await client.download_bytes(url, max_bytes)
                await asyncio.to_thread(validate_image, data, max_bytes)
            async with self._lock:
                if generation == self._generation and len(data) <= self.max_bytes:
                    await finish_thread(self._store, path, data)
            return data, False

    async def stats(self) -> dict:
        async with self._lock:
            if self._closed:
                raise RuntimeError("图片缓存已停用")
            return await finish_thread(self._prune, True)

    def _clear(self) -> int:
        released = 0
        if self.directory.exists():
            for path in self.directory.iterdir():
                if path.is_symlink() or path.is_file():
                    size = path.lstat().st_size
                    if _attempt(path.unlink):
                        released += size
        return released

    async def clear(self) -> int:
        async with self._lock:
            self._generation += 1
            if self._closed:
                raise RuntimeError("图片缓存已停用")
            return await finish_thread(self._clear)

    async def prepare(self, entry: MemeEntry, config: NailongConfig, client: AsyncHttpClient, *,
                      fallback_random: bool = False) -> PreparedMedia:
        start = time.monotonic()
        sources = config.sources
        maximum = min(MAX_RPC_MEDIA_BYTES, sources.max_file_size_mb * 1024**2)
        settings = config.send
        url = ""
        cached = False
        if entry.origin == "local":
            raw = await asyncio.to_thread(_read_local, entry, maximum)
        else:
            variants = list(_variants(entry, config))
            if not variants:
                raise InvalidMediaError("没有符合发送限制的图片")
            if len(variants) > 1 and self.prefer_disk:
                names = await finish_thread(self._names)
                variants.sort(key=lambda item: _digest(item[0], item[2]) not in names)
            for index, (url, accelerated, revision) in enumerate(variants):
                try:
                    raw, cached = await self.get_or_fetch(url, client, maximum, proxy_url=accelerated, revision=revision)
                    break
                except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
                    self._prefer_disk_until = time.monotonic() + 60
                    if index == len(variants) - 1:
                        raise
        if settings.only_gif and not await asyncio.to_thread(is_animated_gif, raw):
            raise InvalidImageError("仅允许原生多帧动图")
        final, converted = raw, False
        if settings.convert_static_to_gif and not settings.only_gif:
            final, converted = await maybe_convert_to_gif(raw, settings.static_gif_max_side)
            if len(final) > maximum:
                final, converted = raw, False
        if converted:
            try:
                ext = await asyncio.to_thread(validate_image, final, maximum)
                if ext != "gif":
                    raise InvalidMediaError("转换结果不是动图")
            except ValueError:
                final, converted = raw, False
        ext = detect_image_format(final)
        return PreparedMedia(entry, raw, final, ext, f"image/{ext}", converted, cached,
                             round((time.monotonic() - start) * 1000), url, fallback_random)
