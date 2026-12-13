"""Endpoint contracts.

An endpoint is a plain module, not a class hierarchy.  Each one declares:

    NAME        unique identifier, used in diagnostics and provenance
    CAPABILITY  read | search | trends | hot | profile | conversation
    NEEDS_TOR   True when the endpoint only works through Tor

and implements the functions for its capability, taking a `Ctx` as first
argument.  Stateless by construction: everything a call needs (transport,
budget, store) is in the context, so endpoints are trivially testable and
safe to run from a thread pool.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .. import diag, safety
from ..model import Post
from ..store import Store
from ..transport import Budget, Transport, TransportError


@dataclass
class Ctx:
    """Everything an endpoint call needs."""

    transport: Transport
    budget: Optional[Budget] = None
    store: Optional[Store] = None
    timeout: float = 15.0
    # legs disabled for this run (env switches, explicit --no-leg)
    disabled: set = field(default_factory=set)

    def enabled(self, name: str) -> bool:
        return name not in self.disabled

    def remaining(self) -> Optional[float]:
        return self.budget.remaining() if self.budget else None

    def expired(self) -> bool:
        return self.budget.expired() if self.budget else False

    def slice(self, cap: float = 15.0) -> float:
        return self.budget.slice(cap) if self.budget else cap


class EndpointError(Exception):
    """Raised by an endpoint when it cannot produce a result.

    `kind` uses the diag taxonomy so the command layer can build an envelope
    without knowing which endpoint failed.
    """

    def __init__(self, kind: str, detail: str = "", status: Optional[int] = None,
                 endpoint: str = ""):
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail
        self.status = status
        self.endpoint = endpoint


def raise_for(resp, endpoint: str, *, expect_json: bool = True):
    """Convert a non-2xx response into an EndpointError with the right kind."""
    if resp.ok:
        return
    kind = diag.classify_http(resp.status)
    raise EndpointError(kind, f"HTTP {resp.status}", resp.status, endpoint)


def json_body(resp, endpoint: str):
    """Parse a JSON body, classifying an unparseable payload as upstream drift."""
    try:
        return resp.json()
    except (ValueError, AttributeError) as exc:
        raise EndpointError(diag.UPSTREAM_CHANGED,
                            f"payload was not JSON ({exc})", None, endpoint) from exc


def attempt_for(ctx: Ctx, endpoint: str, url: str = "") -> diag.Attempt:
    return diag.Attempt(endpoint=endpoint, url_host=_host_of(url))


def _host_of(url: str) -> str:
    import urllib.parse

    try:
        return urllib.parse.urlsplit(url).hostname or ""
    except (ValueError, AttributeError):
        return ""


def record_parse(ctx: Ctx, endpoint: str, produced: bool):
    """Feed the parse-rate monitor.

    HTTP 200 with zero parsed rows is the signature of an upstream redesign,
    and it is invisible unless it is counted.
    """
    store = ctx.store or ctx.transport.store
    try:
        store.record_parse(endpoint, produced)
    except Exception:
        pass


def tor_ready(ctx: Ctx) -> bool:
    """True only when a SOCKS port actually answers.

    Checking `tor_address()` alone reports Tor as configured even when
    nothing is listening on 9050 — the default address makes that the common
    case.  Four search legs were then skipped as if the user had no Tor, while
    `status` still printed "configured".  Probe the port instead.
    """
    from ..transport import tor_reachable

    return tor_reachable()


def egress(ctx: Ctx, endpoint: str = "") -> Optional[str]:
    """Pick the egress for one attempt: Tor when it is actually usable.

    The legs used to hard-code ``proxy="tor"``, so a machine without Tor lost
    legs that work perfectly well on a direct connection (Tavily's keyless
    channel and You.com's free MCP both answer 200 direct).  Callers that need
    a fresh circuit pass ``isolation=True`` only when this returns "tor".
    """
    return "tor" if tor_ready(ctx) else None


def skip_without_tor(ctx: Ctx, endpoint: str):
    if not tor_ready(ctx):
        raise EndpointError(diag.BUDGET, "no reachable Tor endpoint; leg skipped",
                            None, endpoint)


#: Some public endpoints (the newsnow hot-list API, a few mirror hosts)
#: answer 403 to a bot-shaped user agent and 200 to an ordinary browser one.
#: It is sent only to the endpoints that need it; everywhere else the client
#: identifies itself as `xread`.
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ------------------------------------------------------------------- cookies



def cookies_from(resp) -> Dict[str, str]:
    """Collect Set-Cookie pairs from a response into a plain dict.

    Enough for the challenge flows that need a cookie to survive across three
    requests on one circuit; not a general cookie jar.
    """
    jar: Dict[str, str] = {}
    for key, value in resp.headers:
        if key.lower() != "set-cookie":
            continue
        pair = value.split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        name, _, val = pair.partition("=")
        name = name.strip()
        if name and len(name) <= 64:
            jar[name] = val.strip()
    return jar


def cookie_header(jar: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def merge_cookies(jar: Dict[str, str], resp) -> Dict[str, str]:
    jar.update(cookies_from(resp))
    return jar
