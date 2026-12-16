"""Media download for one post.

Scope: a post record knows it carries images, but the operator still has to
open a browser to get them.  Photos alone are an incomplete answer — a video
post has a poster frame, and a photo may be delivered at a thumbnail size.

What this does differently:

  * video and GIF entries are reported with their poster frame and the fact
    that the bytes are a stream, instead of being silently treated as photos
  * the original-resolution URL is preferred over the ``?name=small`` variant
    that the embed endpoints return
  * every write is bounded (per file and per run), confined to the output
    directory, and reported in a manifest
  * nothing is re-uploaded, re-hosted or shared: files land on local disk
"""
from __future__ import annotations

import os
import re
import urllib.parse
from typing import Any, Dict, List, Optional

from . import diag
from .endpoints.base import Ctx
from .model import Post
from .transport import TransportError

NAME = "media"
CAPABILITY = "media"
NEEDS_TOR = False

MAX_FILES = 40
MAX_BYTES = 80 * 1024 * 1024      # per file
DEFAULT_DIR = "xread-media"

_SAFE_EXT = re.compile(r"^[a-z0-9]{2,5}$")
_RESIZE = re.compile(r"\?(.*)$")


def original_url(url: str) -> str:
    """Prefer the original-resolution asset over embed resize variants."""
    if not url:
        return url
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host != "pbs.twimg.com":
        return url
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    param_map = dict(params)
    ext = ""
    leaf = parsed.path.rsplit("/", 1)[-1]
    if "." in leaf:
        ext = leaf.rsplit(".", 1)[-1].lower()
    if "name" in param_map or "format" in param_map:
        param_map["name"] = "orig"
        if "format" not in param_map and ext in ("jpg", "jpeg", "png", "webp"):
            param_map["format"] = "jpg" if ext == "jpeg" else ext
        query = urllib.parse.urlencode(list(param_map.items()))
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))
    return url


def _is_video_stream(url: str, ext: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return ext in ("mp4", "m4v", "webm", "mov") or host == "video.twimg.com"


def plan(post: Post) -> List[Dict[str, Any]]:
    """Turn a post's media list into download jobs, de-duplicated by URL."""
    jobs: List[Dict[str, Any]] = []
    seen = set()
    for i, item in enumerate(post.media or []):
        url = (item or {}).get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        kind = (item.get("type") or "photo").lower()
        target = original_url(url)
        ext = _extension(target, kind)
        note = ""
        if kind in ("video", "gif") and not _is_video_stream(target, ext):
            note = "poster frame; the video stream itself is not downloaded"
        jobs.append({
            "index": i,
            "kind": kind,
            "url": target,
            "filename": f"{post.id}_{i:02d}.{ext}",
            "note": note,
        })
        if len(jobs) >= MAX_FILES:
            break
    return jobs


def _extension(url: str, kind: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    params = dict(urllib.parse.parse_qsl(parsed.query))
    fmt = (params.get("format") or "").lower()
    if fmt and _SAFE_EXT.match(fmt):
        return fmt
    leaf = parsed.path.rsplit("/", 1)[-1]
    ext = leaf.rsplit(".", 1)[-1].lower() if "." in leaf else ""
    if ext and _SAFE_EXT.match(ext):
        return ext
    return {"video": "mp4", "gif": "mp4", "photo": "jpg"}.get(kind, "jpg")


def download(ctx: Ctx, post: Post, outdir: str = DEFAULT_DIR, *,
             limit: int = MAX_FILES) -> Dict[str, Any]:
    """Download a post's media into `outdir`; returns a manifest."""
    jobs = plan(post)[: max(1, limit)]
    root = os.path.abspath(os.path.expanduser(outdir))
    if not jobs:
        return {
            "post_id": post.id,
            "author": post.author,
            "directory": root,
            "saved": [],
            "failed": [],
            "requested": 0,
            "coverage": "complete",
            "note": "post has no media attachments",
        }
    os.makedirs(root, exist_ok=True)

    from concurrent.futures import ThreadPoolExecutor

    saved: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    def _one(job):
        path = os.path.join(root, job["filename"])
        # Never let a crafted filename escape the directory.
        if os.path.dirname(os.path.abspath(path)) != root:
            return None, {"url": job["url"], "error": "filename escaped the output directory"}
        try:
            resp = ctx.transport.get(job["url"], endpoint=NAME, timeout=ctx.slice(30),
                                     retries=1, same_host_only=True, max_bytes=MAX_BYTES)
        except TransportError as exc:
            return None, {"url": job["url"], "error": f"{exc.kind}: {exc.detail}"[:200]}
        if not resp.ok:
            return None, {"url": job["url"], "error": f"HTTP {resp.status}"}
        size = len(resp.body)
        if size > MAX_BYTES:
            return None, {"url": job["url"], "error": f"{size} bytes exceeds the {MAX_BYTES} cap"}
        if not size:
            return None, {"url": job["url"], "error": "empty body"}
        with open(path, "wb") as fh:
            fh.write(resp.body)
        return {
            "path": path,
            "bytes": size,
            "kind": job["kind"],
            "url": job["url"],
            "note": job["note"],
        }, None

    workers = max(1, min(4, len(jobs)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ok_row, err_row in pool.map(_one, jobs):
            if ok_row is not None:
                saved.append(ok_row)
            if err_row is not None:
                failed.append(err_row)

    return {
        "post_id": post.id,
        "author": post.author,
        "directory": root,
        "saved": saved,
        "failed": failed,
        "requested": len(jobs),
        "coverage": "complete" if saved and not failed else ("partial" if saved else "floor"),
        "note": "local copies only; do not re-host or redistribute fetched media",
    }


def probe(ctx: Ctx) -> Dict[str, Any]:
    """Liveness check: pbs.twimg.com answers."""
    try:
        resp = ctx.transport.get("https://pbs.twimg.com/media/HZZDJY3WgAAr_ZC.jpg?name=small",
                                 endpoint=NAME, timeout=ctx.slice(10), retries=0,
                                 same_host_only=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
    return {"ok": bool(resp.ok and resp.body),
            "detail": "pbs.twimg.com reachable" if resp.ok else f"HTTP {resp.status}"}
