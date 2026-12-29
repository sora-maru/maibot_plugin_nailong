import random
import re
import unicodedata
from collections import OrderedDict, deque

from .models import MemeEntry


MOODS = {
    "开心": ("开心", "高兴", "快乐", "笑", "happy", "joy", "smile", "laugh"),
    "难过": ("难过", "伤心", "哭", "sad", "cry", "tears"),
    "生气": ("生气", "愤怒", "气愤", "angry", "mad", "rage"),
    "喜欢": ("喜欢", "爱心", "比心", "love", "like"),
    "惊讶": ("惊讶", "震惊", "惊喜", "surprise", "shock"),
    "困倦": ("困倦", "困了", "睡觉", "sleep", "tired"),
    "疑惑": ("疑惑", "迷惑", "问号", "confused", "question"),
}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _terms(word: str) -> tuple[str, ...]:
    for synonyms in MOODS.values():
        if word in synonyms:
            return synonyms
    return (word,)


class MemeSelector:
    def __init__(self, dedup_window_size: int = 10):
        self.window = dedup_window_size
        self._recent = OrderedDict()

    def inherit(self, previous: "MemeSelector") -> None:
        if self.window:
            self._recent = OrderedDict((stream, deque(recent, maxlen=self.window))
                                       for stream, recent in previous._recent.items())

    @staticmethod
    def _key(entry: MemeEntry) -> tuple:
        return entry.source, entry.origin, entry.id

    def mark_sent(self, stream_id: str, entry: MemeEntry) -> None:
        if not self.window:
            return
        recent = self._recent.setdefault(stream_id, deque(maxlen=self.window))
        recent.append(self._key(entry))
        self._recent.move_to_end(stream_id)
        if len(self._recent) > 2048:
            self._recent.popitem(last=False)

    def candidates(self, entries: list[MemeEntry], stream_id: str, character: str = "random",
                   keyword_or_mood: str = "", *, only_gif: bool = False, fallback_random_on_miss: bool = True,
                   limit: int = 3) -> tuple[list[MemeEntry], bool]:
        pool = {self._key(entry): entry for entry in entries
                if (character == "random" or character == entry.source) and (not only_gif or entry.is_gif)}
        words = [_terms(word) for word in re.split(r"[\s,，]+", _normalize(keyword_or_mood)) if word]
        fallback = False
        if words:
            hits = {}
            for key, entry in pool.items():
                text = _normalize(" ".join((entry.search_text, entry.title, entry.mood, entry.series, *entry.tags)))
                if all(any(term in text for term in group) for group in words):
                    hits[key] = entry
            if hits or not fallback_random_on_miss:
                pool = hits
            else:
                fallback = bool(pool)
        recent = self._recent.get(stream_id, ())
        fresh = list(pool.keys() - set(recent))
        random.shuffle(fresh)
        older = list(dict.fromkeys(reversed(recent)))
        fresh.extend(key for key in reversed(older) if key in pool)
        return [pool[key] for key in fresh[:max(0, limit)]], fallback

    def select(self, entries: list[MemeEntry], stream_id: str, **filters) -> MemeEntry | None:
        choices, _ = self.candidates(entries, stream_id, limit=1, **filters)
        return choices[0] if choices else None
