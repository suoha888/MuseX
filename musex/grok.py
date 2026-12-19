"""Grok channel: ask Grok about X, with the cited posts resolved locally.

Two backends, chosen by ``MUSEX_GROK_BACKEND`` (default: whichever is
configured, ``xai`` first):

``xai``
    The official xAI API.  Requires a key, so it is *opt-in by credential*:
    set ``MUSEX_XAI_API_KEY`` (or ``XAI_API_KEY``).  The request calls the
    Responses API (``/v1/responses``) with the built-in ``x_search`` tool,
    which is xAI's current documented way to have Grok search X on your
    behalf (the legacy chat-completions ``search_parameters`` field was
    retired by xAI).

``session``
    A Grok web session the user is already signed in to.  Requires the
    ``grok.com`` cookie string (``MUSEX_GROK_COOKIES``) or a file holding it
    (``MUSEX_GROK_COOKIE_FILE``).  This calls the same endpoint the web client
    calls, so it can break without notice; it is marked unverified until a
    real session is supplied.

Neither backend is ever used to log in.  This project never asks for a
password, never performs an OAuth flow and never stores a credential: the
operator exports it in their own environment.

The answer is untrusted text from a model that has read untrusted posts; it
goes through the same safety layer as everything else, and every X link it
cites is fetched through the normal read chain so the caller gets the posts
themselves rather than a paraphrase.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from . import diag, safety, util
from .model import Post
from .parsers_search import RESERVED_HANDLES
from .transport import TransportError
from .endpoints.base import Ctx, EndpointError, record_parse

NAME = "grok"
CAPABILITY = "grok"
NEEDS_TOR = False

XAI_URL = "https://api.x.ai/v1/responses"
XAI_MODELS_URL = "https://api.x.ai/v1/models"
XAI_DEFAULT_MODEL = "grok-4"
GROK_WEB_URL = "https://grok.com/rest/app-chat/conversations/new"
GROK_WEB_DEFAULT_MODEL = "grok-4"
MAX_PROMPT = 2000

#: Credential variable names, in the order they are consulted.  The values are
#: never echoed, logged or put in a diagnostic.
XAI_ENV = ("MUSEX_XAI_API_KEY", "XAI_API_KEY")
COOKIE_ENV = "MUSEX_GROK_COOKIES"
COOKIE_FILE_ENV = "MUSEX_GROK_COOKIE_FILE"
MODEL_ENV = "MUSEX_GROK_MODEL"
BACKEND_ENV = "MUSEX_GROK_BACKEND"

#: X status links (including x.com/i/status/<id> and x.com/i/web/status/<id>,
#: which xAI's x_search citations frequently emit).
_STATUS_URL_RE = re.compile(
    r"https?://(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/"
    r"(?:i/web/|([A-Za-z0-9_]{1,15})/)?status(?:es)?/(\d{1,25})",
    re.I,
)
_BARE_STATUS_RE = re.compile(r"(?<![\w/])(\d{15,25})(?![\w/])")


# ------------------------------------------------------------- credentials


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def xai_key() -> Optional[str]:
    """The xAI key, or None.  Never log the return value."""
    for name in XAI_ENV:
        value = _env(name)
        if value:
            return value
    return None


def grok_cookie() -> Optional[str]:
    """The grok.com cookie string, from the environment or a user-owned file."""
    inline = _env(COOKIE_ENV)
    if inline:
        return inline
    path = _env(COOKIE_FILE_ENV)
    if not path:
        return None
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            text = fh.read().strip()
    except OSError:
        return None
    if not text:
        return None
    # A cookie file may be a bare "k=v; k2=v2" line, a Netscape cookies.txt
    # export, or one "name=value" per line.  All three are accepted.
    if "\t" in text:
        pairs = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) >= 7:
                pairs.append(f"{cols[5]}={cols[6]}")
        return "; ".join(pairs) or None
    if ";" in text:
        return " ".join(text.split())
    pairs = []
    for line in text.splitlines():
        line = line.strip()
        if line and "=" in line and not line.startswith("#"):
            pairs.append(line)
    return "; ".join(pairs) or None


def backend() -> Optional[str]:
    """Which backend to use: "xai", "session", or None when unconfigured."""
    explicit = _env(BACKEND_ENV).lower()
    if explicit in ("xai", "session"):
        if explicit == "xai":
            return "xai" if xai_key() else None
        return "session" if grok_cookie() else None
    if xai_key():
        return "xai"
    if grok_cookie():
        return "session"
    return None


def setup_hint() -> str:
    """What the operator must provide, without revealing any value."""
    return (
        "Grok is not configured. Provide ONE of: "
        "export MUSEX_XAI_API_KEY=<your xAI API key> (official API, recommended), or "
        f"export {COOKIE_ENV}='<grok.com cookie string from your own signed-in "
        f"browser>' / export {COOKIE_FILE_ENV}=/path/to/cookies.txt (web session). "
        "Note: the xAI API is paid; the session backend uses your existing Grok login."
    )


def model_name() -> str:
    return _env(MODEL_ENV) or (XAI_DEFAULT_MODEL if backend() == "xai" else GROK_WEB_DEFAULT_MODEL)


# ------------------------------------------------------------------ parsing


def parse_xai(payload: Any) -> Dict[str, Any]:
    """Pull the answer and citations out of an xAI Responses or Chat payload.

    Supports both the current Responses API shape (``output_text``,
    ``output[].content[].text`` + ``annotations[].url`` + top-level
    ``citations``) and the legacy chat-completions shape (``choices[]`` +
    ``citations``).
    """
    out = {"answer": "", "citations": [], "raw_citations": []}
    if not isinstance(payload, dict):
        return out

    raw_urls: List[str] = []
    top_cites = payload.get("citations")
    if isinstance(top_cites, list):
        raw_urls.extend(c for c in top_cites if isinstance(c, str))

    # 1. Responses API shape: output[] + optional output_text convenience field
    text_parts: List[str] = []
    output = payload.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") in ("output_text", "text", None) and isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                annotations = part.get("annotations")
                if isinstance(annotations, list):
                    for ann in annotations:
                        if not isinstance(ann, dict):
                            continue
                        url = ann.get("url")
                        if not url and isinstance(ann.get("url_citation"), dict):
                            url = ann["url_citation"].get("url")
                        if isinstance(url, str) and url:
                            raw_urls.append(url)
    if text_parts:
        out["answer"] = "\n".join(p for p in text_parts if p).strip()
    elif isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        out["answer"] = payload["output_text"]

    # 2. Legacy chat-completions fallback shape
    if not out["answer"]:
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            message = (choices[0] or {}).get("message") if isinstance(choices[0], dict) else None
            if isinstance(message, dict):
                content = message.get("content")
                if isinstance(content, str):
                    out["answer"] = content
                elif isinstance(content, list):
                    out["answer"] = "".join(
                        part.get("text", "") for part in content if isinstance(part, dict)
                    )

    out["raw_citations"] = util.dedupe_keep_order(raw_urls)
    out["citations"] = extract_status_links(out["answer"], out["raw_citations"])
    return out


def parse_grok_stream(body: str) -> Dict[str, Any]:
    """Parse the newline-delimited stream the Grok web client consumes.

    The stream carries incremental ``token`` fields plus, at the end, a
    ``modelResponse`` with the whole message.  Both shapes are accepted; the
    assembled text is the longest of the two so a truncated stream still
    yields the part that arrived.
    """
    out = {"answer": "", "citations": [], "raw_citations": [], "warnings": []}
    if not body:
        out["warnings"].append("empty response body")
        return out

    tokens: List[str] = []
    messages: List[str] = []
    errors: List[str] = []
    for line in body.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        result = row.get("result") if isinstance(row, dict) else None
        if isinstance(result, dict):
            response = result.get("response")
            if isinstance(response, dict):
                token = response.get("token")
                if isinstance(token, str):
                    tokens.append(token)
                model_response = response.get("modelResponse")
                if isinstance(model_response, dict):
                    message = model_response.get("message")
                    if isinstance(message, str) and message:
                        messages.append(message)
                if response.get("isSoftStop") is False and response.get("error"):
                    errors.append(str(response.get("error"))[:200])
            if isinstance(result.get("error"), dict):
                message = result["error"].get("message")
                if isinstance(message, str):
                    errors.append(message[:200])

    joined_tokens = "".join(tokens)
    joined_messages = messages[-1] if messages else ""
    answer = joined_messages if len(joined_messages) >= len(joined_tokens) else joined_tokens
    out["answer"] = answer
    out["warnings"].extend(errors)
    out["citations"] = extract_status_links(answer)
    return out


def extract_status_links(answer: Optional[str],
                         citations: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Every distinct X post the answer cites, as {id, author, url}.

    Bare ids are only accepted when they look like status ids and the answer
    has no explicit link, because a free-floating number is usually a count.
    """
    found: List[Dict[str, str]] = []
    seen = set()

    def add(post_id: str, author: Optional[str], url: Optional[str]):
        if not post_id or post_id in seen:
            return
        seen.add(post_id)
        handle = safety.safe_handle(author) if author else None
        if handle and handle.lower() in RESERVED_HANDLES:
            handle = None
        found.append({
            "id": post_id,
            "author": handle or "",
            "url": safety.safe_url(url or util.status_url(handle, post_id)) or "",
        })

    for text in [answer or ""] + [c for c in (citations or []) if isinstance(c, str)]:
        for m in _STATUS_URL_RE.finditer(text):
            add(m.group(2), m.group(1), m.group(0))
    if not found:
        for m in _BARE_STATUS_RE.finditer(answer or ""):
            add(m.group(1), None, None)
    return found


# ------------------------------------------------------------------- asking


def ask(ctx: Ctx, prompt: str, *, limit_posts: int = 0, model: Optional[str] = None,
        timeout: float = 60.0, d: Optional[diag.Diag] = None) -> Dict[str, Any]:
    """Ask Grok about X and return the answer plus its cited posts.

    Raises EndpointError when no backend is configured or the request failed;
    the diagnostic says what to configure, never what was configured.
    """
    text = str(prompt or "").strip()
    if not text:
        raise EndpointError(diag.FAILED, "the prompt is empty", None, NAME)
    if len(text) > MAX_PROMPT:
        raise EndpointError(diag.FAILED, f"the prompt is longer than {MAX_PROMPT} characters",
                            None, NAME)

    which = backend()
    if not which:
        raise EndpointError(diag.NO_CREDENTIALS, setup_hint(), None, NAME)

    chosen_model = model or model_name()
    attempt = diag.Attempt(endpoint=NAME, url_host="api.x.ai" if which == "xai" else "grok.com")
    try:
        if which == "xai":
            result = _ask_xai(ctx, text, chosen_model, timeout)
        else:
            result = _ask_session(ctx, text, chosen_model, timeout)
    except EndpointError as exc:
        if d is not None:
            attempt.finish(exc.kind, exc.status, exc.detail)
            d.add(attempt)
        raise

    if d is not None:
        attempt.finish(diag.OK, 200, f"{which}/{chosen_model}")
        d.add(attempt)
        for w in result.get("warnings") or []:
            d.note(w)

    result["backend"] = which
    result["model"] = chosen_model
    result["prompt"] = text
    result["posts"] = []

    if limit_posts and result.get("citations"):
        posts, failed_ids = _resolve_posts(ctx, result["citations"][:limit_posts])
        result["posts"] = posts
        if failed_ids and d is not None:
            d.note(f"could not resolve {len(failed_ids)} cited post(s): {', '.join(failed_ids)}")
            d.kind = diag.DEGRADED
    return result


def _ask_xai(ctx: Ctx, prompt: str, model: str, timeout: float) -> Dict[str, Any]:
    key = xai_key()
    if not key:
        raise EndpointError(diag.NO_CREDENTIALS, setup_hint(), None, NAME)
    payload = {
        "model": model,
        "instructions": (
            "You answer using X (Twitter) posts retrieved via x_search. "
            "Cite the exact X post URLs you relied on. Be concrete and brief."
        ),
        "input": [
            {"role": "user", "content": prompt},
        ],
        # Responses API built-in X search tool: replaces the retired
        # chat-completions `search_parameters` field.
        "tools": [{"type": "x_search"}],
        "store": False,
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
    }
    try:
        resp = ctx.transport.request("POST", XAI_URL, endpoint=NAME, headers=headers,
                                     body=body, timeout=ctx.slice(timeout), retries=1)
    except TransportError as exc:
        raise EndpointError(exc.kind, f"xAI request failed ({exc.kind})", exc.status, NAME) from exc
    if resp.status in (401, 403):
        raise EndpointError(diag.NO_CREDENTIALS,
                            "the xAI API rejected the key (401/403); check the key and that "
                            "x_search is enabled for your account", resp.status, NAME)
    if resp.status == 410:
        raise EndpointError(diag.UPSTREAM_CHANGED,
                            "the xAI endpoint returned HTTP 410 (deprecated API shape)",
                            resp.status, NAME)
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status), f"xAI API answered HTTP {resp.status}",
                            resp.status, NAME)
    try:
        data = resp.json()
    except (ValueError, AttributeError) as exc:
        record_parse(ctx, NAME, False)
        raise EndpointError(diag.UPSTREAM_CHANGED, f"xAI payload was not JSON ({exc})",
                            resp.status, NAME) from exc
    parsed = parse_xai(data)
    record_parse(ctx, NAME, bool(parsed["answer"]))
    if not parsed["answer"]:
        raise EndpointError(diag.UPSTREAM_CHANGED, "the xAI response carried no message content",
                            resp.status, NAME)
    return parsed


def _ask_session(ctx: Ctx, prompt: str, model: str, timeout: float) -> Dict[str, Any]:
    cookie = grok_cookie()
    if not cookie:
        raise EndpointError(diag.NO_CREDENTIALS, setup_hint(), None, NAME)
    payload = {
        "message": prompt,
        "modelName": model,
        "fileAttachments": [],
        "imageAttachments": [],
        "disableSearch": False,
        "enableImageGeneration": False,
        "returnImageBytes": False,
        "returnRawGrokInXaiRequest": False,
        "enableImageStreaming": False,
        "imageGenerationCount": 2,
        "forceConcise": False,
        "toolOverrides": {"xSearch": True, "webSearch": False},
        "enableSideBySide": False,
        "sendFinalMetadata": True,
        "isReasoning": False,
        "disableTextFollowUps": True,
        "responseMetadata": {"requestModelDetails": {"modelId": model}},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Cookie": cookie,
        "Origin": "https://grok.com",
        "Referer": "https://grok.com/",
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    }
    statsig = _env("MUSEX_GROK_STATSIG_ID")
    if statsig:
        headers["x-statsig-id"] = statsig
    body = json.dumps(payload).encode("utf-8")
    try:
        resp = ctx.transport.request("POST", GROK_WEB_URL, endpoint=NAME, headers=headers,
                                     body=body, timeout=ctx.slice(timeout), retries=0)
    except TransportError as exc:
        raise EndpointError(exc.kind, f"grok.com request failed ({exc.kind})",
                            exc.status, NAME) from exc
    if resp.status in (401, 403):
        raise EndpointError(diag.NO_CREDENTIALS,
                            "grok.com rejected the session cookie (401/403); sign in again in "
                            "your own browser and re-export the cookie", resp.status, NAME)
    if resp.status == 404:
        raise EndpointError(diag.UPSTREAM_CHANGED,
                            "grok.com moved its conversation endpoint (404); the session "
                            "backend needs an update", resp.status, NAME)
    if not resp.ok:
        raise EndpointError(diag.classify_http(resp.status),
                            f"grok.com answered HTTP {resp.status}", resp.status, NAME)
    parsed = parse_grok_stream(resp.text())
    record_parse(ctx, NAME, bool(parsed["answer"]))
    if not parsed["answer"]:
        detail = "; ".join(parsed["warnings"]) or "the stream carried no message"
        raise EndpointError(diag.UPSTREAM_CHANGED,
                            f"grok.com stream could not be read ({detail})", resp.status, NAME)
    return parsed


def _resolve_posts(ctx: Ctx, citations: List[Dict[str, str]]) -> Tuple[List[Post], List[str]]:
    """Fetch the cited posts through the normal read chain."""
    from .read import ReadError, fetch_post

    out: List[Post] = []
    failed: List[str] = []
    seen = set()
    for cite in citations:
        post_id = cite.get("id")
        if not post_id or post_id in seen:
            continue
        seen.add(post_id)
        try:
            out.append(fetch_post(ctx, post_id, cite.get("author") or None))
        except ReadError:
            failed.append(post_id)
            continue
        except Exception:  # noqa: BLE001 - a citation is a bonus, never a failure
            failed.append(post_id)
            continue
    return out, failed


# -------------------------------------------------------------------- probe


def probe(ctx: Ctx) -> Dict[str, Any]:
    """Report configuration and, when configured, whether the backend is reachable.

    A missing credential is not a failure: the channel is optional, so it is
    reported as skipped instead of DOWN.  For the xAI API backend, ``probe``
    uses ``GET /v1/models`` so running ``musex status`` checks auth and
    connectivity without spending paid x_search credits.
    """
    which = backend()
    if not which:
        return {"ok": False, "skipped": True,
                "detail": "not configured (set MUSEX_XAI_API_KEY or a Grok session cookie)"}
    if which == "xai":
        key = xai_key()
        try:
            resp = ctx.transport.get(
                XAI_MODELS_URL,
                endpoint=NAME,
                headers={"Authorization": "Bearer " + (key or ""), "Accept": "application/json"},
                timeout=ctx.slice(10),
                retries=0,
                cache_ttl=0,
                same_host_only=True,
            )
        except TransportError as exc:
            return {"ok": False, "detail": f"xai: {exc.kind}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        if resp.status in (401, 403):
            return {"ok": False, "detail": "xai: key rejected (401/403)"}
        if not resp.ok:
            return {"ok": False, "detail": f"xai: HTTP {resp.status}"}
        return {"ok": True, "detail": f"xai API authenticated (model={model_name()})"}

    # session backend: avoid opening a real conversation just for a status ping
    return {"ok": True,
            "detail": f"session cookie configured (model={model_name()}; run `musex grok` to verify live)"}
