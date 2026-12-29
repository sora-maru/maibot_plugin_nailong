from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import httpx

from .models import MemeEntry, Source, SourceSyncState
from .network import AsyncHttpClient, build_raw_url, build_trees_api_url

if TYPE_CHECKING:
    if __package__ == "nailong_core":
        from config import NailongConfig
    else:
        from ..config import NailongConfig


FORMATS = {"png", "gif", "jpg", "jpeg", "webp", "bmp"}


def _format(path: str, declared: str | None = None) -> str:
    if not isinstance(path, str) or any(char in path for char in ("\\", ":", "\x00")):
        return ""
    if any(part in {"", ".", ".."} for part in path.split("/")):
        return ""
    ext = PurePosixPath(path).suffix.lower().lstrip(".")
    if ext not in FORMATS:
        return ""
    if declared is not None:
        if not isinstance(declared, str):
            return ""
        fmt = declared.lower().lstrip(".")
        if fmt != ext and {fmt, ext} != {"jpg", "jpeg"}:
            return ""
        return fmt
    return ext


def _valid_size(size: int, maximum: int) -> bool:
    return type(size) is int and 0 < size <= maximum


def _items(payload: dict, key: str) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ValueError("索引缺少列表字段")
    return [item for item in payload[key] if isinstance(item, dict)]


def parse_nailong_tree(payload: dict, max_bytes: int) -> list[MemeEntry]:
    records = []
    for item in _items(payload, "tree"):
        path = item.get("path")
        ext = _format(path)
        if (item.get("type") != "blob" or item.get("mode") == "120000" or not ext
                or not path.lower().startswith(("gif/", "images/")) or not _valid_size(item.get("size"), max_bytes)):
            continue
        records.append(MemeEntry(
            id=path, source="nailong", origin="remote", path=path, ext=ext, is_gif=ext == "gif",
            size_bytes=item["size"], title=PurePosixPath(path).stem, search_text=path,
            revision=str(item.get("sha") or ""),
        ))
    return records


def _words(value) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        value = [value.get(key) for key in ("id", "zh", "en", "label")]
    if isinstance(value, list):
        return [word for item in value for word in _words(item)]
    return []


def parse_naiwa_metadata(payload: dict, max_bytes: int, prefer_restored: bool = True) -> list[MemeEntry]:
    records = []
    for asset in _items(payload, "assets"):
        path = asset.get("file")
        if str(asset.get("type")).strip().lower() == "video" or not _format(path, asset.get("format") or ""):
            continue
        chosen = asset
        restored = asset.get("restoredCopy")
        if (prefer_restored and isinstance(restored, dict) and _valid_size(restored.get("bytes"), max_bytes)
                and _format(restored.get("file"), restored.get("format") or "")):
            chosen = restored
        if not _valid_size(chosen.get("bytes"), max_bytes):
            continue
        ext = _format(chosen["file"], chosen["format"])
        title, description, mood, series, tags = (
            _words(asset.get(key)) for key in ("title", "description", "mood", "series", "tags")
        )
        terms = [path, *title, *description, *mood, *series, *tags]
        records.append(MemeEntry(
            id=str(asset.get("stableID") or path), source="naiwa", origin="remote", path=chosen["file"],
            ext=ext, is_gif=ext == "gif", size_bytes=chosen["bytes"], title=" ".join(title),
            mood=" ".join(mood), series=" ".join(series), tags=tags, search_text=" ".join(dict.fromkeys(terms)),
        ))
    return records


def scan_local_dir(directory: str | Path, source: Source, max_bytes: int) -> list[MemeEntry]:
    if not directory:
        return []
    root = Path(directory).resolve()
    records = []
    for folder, dirs, files in os.walk(root):
        parent = Path(folder)
        dirs[:] = [name for name in dirs if not (parent / name).is_symlink()
                   and not getattr(os.path, "isjunction", lambda path: False)(parent / name)]
        for name in files:
            path = parent / name
            relative = path.relative_to(root).as_posix()
            ext = _format(relative)
            try:
                if not ext or path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            if _valid_size(size, max_bytes):
                records.append(MemeEntry(
                    id=relative, source=source, origin="local", path=str(path), ext=ext, is_gif=ext == "gif",
                    size_bytes=size, title=path.stem, search_text=relative,
                ))
    return records


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp")
    temporary = Path(file.name)
    try:
        with file:
            file.write(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class IndexStore:
    def __init__(self, data_dir: Path, config: NailongConfig, client: AsyncHttpClient):
        self.data_dir = Path(data_dir)
        self.config = config
        self.client = client
        self.max_bytes = config.sources.max_file_size_mb * 1024 * 1024
        self._locks = {name: asyncio.Lock() for name in ("nailong", "naiwa")}
        self._snapshots = {}
        self._closed = False
        self._writing = asyncio.Lock()

    async def close(self) -> None:
        async with self._writing:
            self._closed = True

    def _read(self, path: Path, fingerprint: list) -> tuple[float, list[MemeEntry]]:
        try:
            data = json.loads(path.read_bytes())
            if not isinstance(data, dict) or data["fingerprint"] != fingerprint:
                return 0, []
            synced_at = float(data["synced_at"])
            if not math.isfinite(synced_at) or synced_at <= 0 or synced_at > time.time() + 3600:
                return 0, []
            entries = [MemeEntry.model_validate(row) for row in data["entries"]]
            for entry in entries:
                if (entry.origin != "remote" or entry.source != fingerprint[0] or entry.size_bytes > self.max_bytes
                        or not _format(entry.path, entry.ext) or entry.is_gif != (entry.ext == "gif")):
                    return 0, []
            return synced_at, entries
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return 0, []

    async def _fetch(self, state: SourceSyncState) -> list[MemeEntry]:
        network = self.config.network
        urls = []
        for prefix in (network.github_proxy_prefix, ""):
            if state.source == "nailong":
                urls.append(build_trees_api_url(state.repo, state.branch, prefix, network.proxy_for_api))
            else:
                urls.append(build_raw_url(state.repo, state.branch, "metadata.json", prefix))
        for url in dict.fromkeys(urls):
            try:
                data = await self.client.get_json(url)
                if state.source == "nailong":
                    if data.get("truncated"):
                        raise ValueError("目录树不完整")
                    return parse_nailong_tree(data, self.max_bytes)
                return parse_naiwa_metadata(data, self.max_bytes, self.config.sources.prefer_restored)
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                if url == urls[-1]:
                    raise

    async def get_entries(
        self, source: Source, *, force: bool = False, offline: bool = False,
    ) -> tuple[list[MemeEntry], SourceSyncState]:
        settings = self.config.sources
        repo = getattr(settings, f"{source}_repo")
        branch = getattr(settings, f"{source}_branch")
        state = SourceSyncState(source, repo=repo, branch=branch)
        path = self.data_dir / "index" / f"{source}_index.json"
        fingerprint = [source, repo, branch, self.max_bytes, settings.prefer_restored, 1]
        remote = []
        previous = self._snapshots.get(source)
        async with self._locks[source]:
            if getattr(settings, f"enable_{source}"):
                snapshot = self._snapshots.get(source)
                if not snapshot or snapshot[0] != fingerprint:
                    state.synced_at, remote = await asyncio.to_thread(self._read, path, fingerprint)
                else:
                    _, state.synced_at, remote, state.last_error = snapshot
                age = time.time() - state.synced_at
                expired = not state.synced_at or not 0 <= age < settings.index_ttl_hours * 3600
                if not offline and not self._closed and (force or expired or state.last_error) and previous is snapshot:
                    try:
                        fresh = await self._fetch(state)
                        timestamp = time.time()
                        payload = {"fingerprint": fingerprint, "synced_at": timestamp,
                                   "entries": [entry.model_dump(exclude_defaults=True) for entry in fresh]}
                        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                        async with self._writing:
                            if self._closed:
                                raise RuntimeError("索引服务已停用")
                            await asyncio.to_thread(atomic_write, path, encoded)
                        state.synced_at, remote, state.last_error = timestamp, fresh, ""
                    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL) as exc:
                        state.last_error = f"索引刷新失败：{type(exc).__name__}"
                state.stale = bool(state.last_error or (state.synced_at and not 0 <= time.time() - state.synced_at < settings.index_ttl_hours * 3600))
                if not offline or snapshot is None:
                    self._snapshots[source] = (fingerprint, state.synced_at, remote, state.last_error)
        directory = getattr(settings, f"local_{source}_dir") or self.data_dir / "local" / source
        try:
            local = await asyncio.to_thread(scan_local_dir, directory, source, self.max_bytes)
        except (OSError, RuntimeError):
            local = []
            state.last_error = state.last_error or "本地目录不可用"
        entries = remote + local
        state.total_count = len(entries)
        state.local_count = len(local)
        state.gif_count = sum(entry.is_gif for entry in entries)
        state.static_count = len(entries) - state.gif_count
        return entries, state
