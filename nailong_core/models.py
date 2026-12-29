from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


Source = Literal["nailong", "naiwa"]


class MemeEntry(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    id: str
    source: Source
    origin: Literal["remote", "local"]
    path: str
    ext: str
    is_gif: bool
    size_bytes: int = Field(gt=0)
    title: str = ""
    mood: str = ""
    series: str = ""
    tags: list[str] = Field(default_factory=list)
    search_text: str = ""
    revision: str = ""
    fallback_path: str = ""
    fallback_size: int = 0
    fallback_revision: str = ""


@dataclass(slots=True)
class SourceSyncState:
    source: Source
    total_count: int = 0
    gif_count: int = 0
    static_count: int = 0
    local_count: int = 0
    synced_at: float = 0
    last_error: str = ""
    repo: str = ""
    branch: str = ""
    stale: bool = False


@dataclass(slots=True)
class PreparedMedia:
    entry: MemeEntry
    raw_bytes: bytes
    final_bytes: bytes
    final_ext: str
    mime_type: str
    converted_to_gif: bool = False
    from_cache: bool = False
    elapsed_ms: int = 0
    url: str = ""
    fallback_random: bool = False
