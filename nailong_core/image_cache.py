from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .converter import detect_image_format, is_animated_gif, maybe_convert_to_gif
from .index_store import atomic_write
from .models import MemeEntry, PreparedMedia
from .network import AsyncHttpClient, MediaTooLargeError, build_raw_url

if TYPE_CHECKING:
    if __package__ == "nailong_core":
        from config import NailongConfig
    else:
        from ..config import NailongConfig


class InvalidImageError(ValueError):
    pass


def validate_image(data: bytes, max_bytes: int) -> str:
    if len(data) > max_bytes:
        raise MediaTooLargeError("图片体积超过上限")
    fmt = detect_image_format(data)
    if not fmt:
        raise InvalidImageError("未识别到图片文件头")
    return fmt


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

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            self._generation += 1

    def _prune(self, inspect: bool = False) -> dict:
        self.directory.mkdir(parents=True, exist_ok=True)
        files = []
        for path in self.directory.iterdir():
            if path.is_symlink():
                path.unlink()
                continue
            if not path.is_file():
                continue
            stat = path.stat()
            if not re.fullmatch(r"[0-9a-f]{64}\.img", path.name) or not 0 < stat.st_size <= self.max_bytes:
                path.unlink()
                continue
            if inspect:
                with path.open("rb") as file:
                    header = file.read(16)
                if not detect_image_format(header):
                    path.unlink()
                    continue
            files.append((stat.st_mtime_ns, path, stat.st_size))
        total = sum(size for _, _, size in files)
        count = len(files)
        for _, path, size in sorted(files):
            if count <= self.max_entries and total <= self.max_bytes:
                break
            path.unlink()
            count -= 1
            total -= size
        self._initialized = True
        return {"file_count": count, "total_bytes": total, "total_mb": total / 1024 / 1024}

    def _lookup(self, path: Path, maximum: int) -> bytes | None:
        if not self._initialized:
            self._prune(inspect=True)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            data = _read_image(path, min(maximum, self.max_bytes))
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            return None
        os.utime(path)
        return data

    def _store(self, path: Path, data: bytes) -> None:
        atomic_write(path, data)
        self._prune()

    async def get_or_fetch(self, url: str, client: AsyncHttpClient, max_bytes: int, *,
                           proxy_url: str = "", revision: str = "") -> tuple[bytes, bool]:
        digest = hashlib.sha256(f"{url}\n{revision}".encode()).hexdigest()
        path = self.directory / f"{digest}.img"
        async with self._downloads[int(digest[:2], 16) % len(self._downloads)]:
            async with self._lock:
                if self._closed:
                    raise RuntimeError("图片缓存已停用")
                generation = self._generation
                data = await asyncio.to_thread(self._lookup, path, max_bytes)
                if data is not None:
                    return data, True
            if proxy_url and proxy_url != url:
                try:
                    data = await client.download_bytes(proxy_url, max_bytes)
                    validate_image(data, max_bytes)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                    data = None
            if data is None:
                data = await client.download_bytes(url, max_bytes)
                validate_image(data, max_bytes)
            async with self._lock:
                if generation == self._generation and len(data) <= self.max_bytes:
                    await asyncio.to_thread(self._store, path, data)
            return data, False

    async def stats(self) -> dict:
        async with self._lock:
            return await asyncio.to_thread(self._prune, True)

    def _clear(self) -> int:
        released = 0
        if self.directory.exists():
            for path in self.directory.iterdir():
                if path.is_symlink() or path.is_file():
                    released += path.lstat().st_size
                    path.unlink()
        return released

    async def clear(self) -> int:
        async with self._lock:
            self._generation += 1
            return await asyncio.to_thread(self._clear)

    async def prepare(self, entry: MemeEntry, config: NailongConfig, client: AsyncHttpClient, *,
                      fallback_random: bool = False) -> PreparedMedia:
        start = time.monotonic()
        sources = config.sources
        maximum = sources.max_file_size_mb * 1024 * 1024
        settings = config.send
        url = ""
        cached = False
        if entry.origin == "local":
            raw = await asyncio.to_thread(_read_local, entry, maximum)
        else:
            repo = getattr(sources, f"{entry.source}_repo")
            branch = getattr(sources, f"{entry.source}_branch")
            url = build_raw_url(repo, branch, entry.path)
            accelerated = build_raw_url(repo, branch, entry.path, config.network.github_proxy_prefix)
            raw, cached = await self.get_or_fetch(url, client, maximum, proxy_url=accelerated,
                                                  revision=entry.revision or str(entry.size_bytes))
        if settings.only_gif and not await asyncio.to_thread(is_animated_gif, raw):
            raise InvalidImageError("仅允许原生多帧动图")
        final, converted = raw, False
        if settings.convert_static_to_gif and not settings.only_gif:
            final, converted = await maybe_convert_to_gif(raw, settings.static_gif_max_side)
            if len(final) > maximum:
                final, converted = raw, False
        ext = validate_image(final, maximum)
        return PreparedMedia(entry, raw, final, ext, f"image/{ext}", converted, cached,
                             round((time.monotonic() - start) * 1000), url, fallback_random)
