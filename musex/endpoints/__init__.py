"""Endpoint adapters.

Read sources, search legs and the auxiliary endpoints (trends, hot lists,
profiles) are plain modules that declare NAME / CAPABILITY / NEEDS_TOR and
implement the functions for their capability.  They are grouped here rather
than auto-discovered so the default chain is visible and reviewable in one
place.
"""
from __future__ import annotations

from . import base  # noqa: F401  (contracts, re-exported for convenience)
from . import (  # noqa: F401
    fxembed,
    fxtwitter,
    oembed,
    page,
    syndication,
    vxtwitter,
)

READ_SOURCES = (syndication, fxembed, fxtwitter, vxtwitter, oembed)

__all__ = ["base", "READ_SOURCES", "syndication", "fxembed", "fxtwitter",
           "vxtwitter", "oembed", "page"]
