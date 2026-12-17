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
import threading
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
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MEDIA_HOSTS = {"pbs.twimg.com", "video.twimg.com"}
MAX_BYTES = 80 * 1024 * 1024      # per file
DEFAULT_DIR = "xread-media"

_SAFE_EXT = re.compile(r"^[a-z0-9]{2,5}$")
_RESIZE = re.compile(r"\?(.*)$")


def allowed_media_url(url):
    if not isinstance(url, str) or any(ord(c) <= 32 for c in url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme == "https" and parts.hostname in MEDIA_HOSTS
                and parts.port in (None, 443) and not parts.username
                and not parts.password and not parts.fragment)
    except ValueError:
        return False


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
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        kind = str(item.get("type") or "photo").lower()
        target = original_url(url) if allowed_media_url(url) else url
        ext = _extension(target, kind) if allowed_media_url(target) else "bin"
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
    if not re.fullmatch(r"[0-9]{1,25}", post.id):
        raise ValueError("invalid media post id")
    if type(limit) is not int or not 1 <= limit <= MAX_FILES:
        raise ValueError("media limit must be 1–40")
    jobs = plan(post)[:limit]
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
    if os.path.islink(root):
        raise ValueError("media output directory must not be a symlink")

    from concurrent.futures import ThreadPoolExecutor

    saved: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    total = 0
    total_lock = threading.Lock()

    def _one(job):
        nonlocal total
        if not allowed_media_url(job["url"]):
            return None, {"url": job["url"], "error": "untrusted media URL rejected"}
        path = os.path.join(root, job["filename"])
        # Never let a crafted filename escape the directory.
        if os.path.dirname(os.path.abspath(path)) != root:
            return None, {"url": job["url"], "error": "filename escaped the output directory"}
        if os.path.lexists(path):
            return None, {"url": job["url"], "error": "destination already exists; not overwritten"}
        try:
            resp = ctx.transport.get(job["url"], endpoint=NAME, timeout=ctx.slice(30),
                                     retries=1, same_host_only=True, allow_redirect=False, max_bytes=MAX_BYTES)
        except TransportError as exc:
            return None, {"url": job["url"], "error": f"{exc.kind}: {exc.detail}"[:200]}
        if not resp.ok:
            return None, {"url": job["url"], "error": f"HTTP {resp.status}"}
        size = len(resp.body)
        if size > MAX_BYTES:
            return None, {"url": job["url"], "error": f"{size} bytes exceeds the {MAX_BYTES} cap"}
        if not size:
            return None, {"url": job["url"], "error": "empty body"}
        content_type = (resp.header("Content-Type") or "").split(";", 1)[0].lower()
        if content_type not in {"image/jpeg", "image/png", "image/webp", "image/gif",
                                "video/mp4", "video/webm", "video/quicktime"}:
            return None, {"url": job["url"], "error": "unexpected media content type"}
        with total_lock:
            if total + size > MAX_TOTAL_BYTES:
                return None, {"url": job["url"], "error": "aggregate download budget exceeded"}
            total += size
        # Exclusive creation is atomic and never follows an existing symlink.
        # Use dir_fd on POSIX to anchor writes to the opened directory.
        dirfd = None
        try:
            if os.open in os.supports_dir_fd:
                dirfd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                                getattr(os, "O_NOFOLLOW", 0))
                fd = os.open(job["filename"], os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dirfd)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(resp.body)
            else:
                with open(path, "xb") as fh:
                    fh.write(resp.body)
        except OSError:
            return None, {"url": job["url"], "error": "exclusive media write failed"}
        finally:
            if dirfd is not None:
                os.close(dirfd)
        return {
            "path": path,
            "bytes": size,
            "kind": job["kind"],
            "url": job["url"],
            "note": job["note"],
        }, None

    workers = max(1, min(2, len(jobs)))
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
