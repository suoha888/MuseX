"""Local, source-independent search filters. Unknown values never pass a filter."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, asdict
from typing import Optional

from . import safety, util


def time_boundary(value: Optional[str], now: float) -> Optional[int]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("use a UTC ISO date/time or a duration such as 1h, 7d")
    match = re.fullmatch(r"([1-9]\d{0,5})([mhdw])", value.strip().lower())
    if match:
        return int(now - int(match[1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2]])
    ts = util.parse_timestamp(value)
    if ts is None or not 0 < ts < 253402300800:
        raise ValueError("invalid time boundary; use UTC ISO date/time or 1h, 7d")
    return ts


@dataclass
class SearchFilters:
    since: Optional[str] = None
    until: Optional[str] = None
    author: Optional[str] = None
    lang: Optional[str] = None
    min_likes: Optional[int] = None
    min_views: Optional[int] = None
    min_reposts: Optional[int] = None
    min_bookmarks: Optional[int] = None
    exclude_replies: bool = False
    has_media: bool = False
    exact: bool = False

    def __post_init__(self):
        if self.author is not None:
            self.author = safety.safe_handle(self.author)
            if not self.author:
                raise ValueError("invalid author handle")
            self.author = self.author.lower()
        if self.lang is not None:
            if not isinstance(self.lang, str) or not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,8})?", self.lang):
                raise ValueError("invalid language code")
            self.lang = self.lang.lower()
        for key in ("min_likes", "min_views", "min_reposts", "min_bookmarks"):
            value = getattr(self, key)
            if value is not None and (type(value) is not int or not 0 <= value <= 10**12):
                raise ValueError(f"{key} must be an integer between 0 and 10^12")
        for key in ("exclude_replies", "has_media", "exact"):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f"{key} must be a boolean")

    def active(self):
        return any(v is not None and v is not False for v in asdict(self).values())

    def bounds(self, now):
        since, until = time_boundary(self.since, now), time_boundary(self.until, now)
        if since is not None and until is not None and since >= until:
            raise ValueError("since must be earlier than until")
        return since, until

    def required_fields(self):
        fields = []
        for name in ("likes", "views", "reposts", "bookmarks"):
            if getattr(self, "min_" + name) is not None:
                fields.append(name)
        for condition, name in ((self.since or self.until, "timestamp"), (self.author, "author"),
                                (self.lang, "lang"), (self.exclude_replies, "is_reply"),
                                (self.has_media, "media"), (self.exact, "text")):
            if condition:
                fields.append(name)
        return fields

    def rejection(self, post, query, bounds):
        """Return (reason, missing evidence); None means the post passes."""
        since, until = bounds
        for bound, relation, label in ((since, lambda t, b: t >= b, "since"),
                                       (until, lambda t, b: t < b, "until")):
            if bound is not None:
                if not post.timestamp:
                    return label, True
                if not relation(post.timestamp, bound):
                    return label, False
        if self.author:
            if not post.author:
                return "author", True
            if post.author.lower() != self.author:
                return "author", False
        if self.lang:
            if not post.lang:
                return "lang", True
            if not (post.lang == self.lang or post.lang.startswith(self.lang + "-")):
                return "lang", False
        for field in ("likes", "views", "reposts", "bookmarks"):
            threshold = getattr(self, "min_" + field)
            if threshold is not None:
                value = getattr(post, field)
                if value is None:
                    return "min_" + field, True
                if value < threshold:
                    return "min_" + field, False
        if self.exclude_replies:
            if post.is_reply is None:
                return "exclude_replies", True
            if post.is_reply:
                return "exclude_replies", False
        if self.has_media:
            if not post.media:
                return "has_media", True
        if self.exact:
            if not post.text:
                return "exact", True
            if " ".join(query.casefold().split()) not in " ".join(post.text.casefold().split()):
                return "exact", False
        return None


FILTER_KEYS = tuple(SearchFilters.__dataclass_fields__)
