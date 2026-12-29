import json
import time
from urllib.parse import quote, urlsplit

import httpx


class MediaTooLargeError(ValueError):
    pass


def _accelerate(url: str, prefix: str) -> str:
    prefix = prefix.strip()
    if not prefix:
        return url
    try:
        parsed = urlsplit(prefix)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0
                or parsed.username is not None or any(char.isspace() or char in "?#\\" for char in prefix)):
            return url
    except ValueError:
        return url
    return prefix.rstrip("/") + "/" + url


def build_raw_url(repo: str, branch: str, rel_path: str, proxy_prefix: str = "") -> str:
    url = f"https://raw.githubusercontent.com/{repo}/{quote(branch)}/{quote(rel_path, safe='/')}"
    return _accelerate(url, proxy_prefix)


def build_trees_api_url(repo: str, branch: str, proxy_prefix: str = "", proxy_for_api: bool = False) -> str:
    url = f"https://api.github.com/repos/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"
    return _accelerate(url, proxy_prefix) if proxy_for_api else url


class AsyncHttpClient:
    def __init__(self, request_timeout_seconds: float = 15, http_proxy: str = "", *, transport=None):
        self._client = httpx.AsyncClient(
            timeout=request_timeout_seconds, proxy=http_proxy or None, transport=transport,
            trust_env=False, follow_redirects=True, max_redirects=3,
            headers={"User-Agent": "maibot-plugin-nailong", "Accept-Encoding": "identity"},
        )

    async def _read(self, url: str, max_bytes: int, headers=None) -> bytes:
        async with self._client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            length = response.headers.get("content-length")
            if length and int(length) > max_bytes:
                raise MediaTooLargeError("响应声明体积超过上限")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > max_bytes:
                    raise MediaTooLargeError("响应实际体积超过上限")
                data.extend(chunk)
            return bytes(data)

    async def get_json(self, url: str, headers=None) -> dict:
        result = json.loads(await self._read(url, 32 * 1024 * 1024, headers))
        if not isinstance(result, dict):
            raise ValueError("索引不是对象")
        return result

    async def download_bytes(self, url: str, max_bytes: int) -> bytes:
        return await self._read(url, max_bytes)

    async def probe_url(self, url: str) -> dict:
        start = time.monotonic()
        status = None
        error = ""
        try:
            async with self._client.stream("GET", url, headers={"Range": "bytes=0-0"}) as response:
                status = response.status_code
                response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            error = type(exc).__name__
        return {"ok": not error, "status_code": status, "latency_ms": round((time.monotonic() - start) * 1000),
                "error": error, "url": url}

    async def aclose(self) -> None:
        await self._client.aclose()
