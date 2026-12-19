"""Structured diagnostics.

Every failure that reaches the agent is an envelope, never a traceback and
never a free-text stderr blob.  The envelope answers four questions the agent
actually needs: what kind of failure, what was observed, what probably caused
it, and what to try next.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ------------------------------------------------------------------ taxonomy

OK = "ok"
DEGRADED = "degraded"           # partial data, usable
FAILED = "failed"               # no data from this endpoint
NOT_FOUND = "not_found"         # post/account genuinely unavailable
UPSTREAM_CHANGED = "upstream_changed"
RATE_LIMITED = "rate_limited"
BLOCKED = "blocked"             # bot wall / challenge
NETWORK = "network"             # transport-level
BUDGET = "budget"               # ran out of time, not a failure of the endpoint
NO_CREDENTIALS = "no_credentials"  # an optional channel is not configured


@dataclass
class Attempt:
    """One request against one endpoint."""

    endpoint: str
    url_host: str = ""
    started: float = field(default_factory=time.time)
    latency_ms: int = 0
    http_status: Optional[int] = None
    circuit_id: Optional[str] = None
    kind: str = OK
    detail: str = ""

    def finish(self, kind=OK, http_status=None, detail=""):
        self.latency_ms = int((time.time() - self.started) * 1000)
        self.kind = kind
        self.http_status = http_status
        self.detail = detail[:400]
        return self

    def to_dict(self):
        out = {
            "endpoint": self.endpoint,
            "kind": self.kind,
            "latency_ms": self.latency_ms,
        }
        if self.url_host:
            out["host"] = self.url_host
        if self.http_status is not None:
            out["http_status"] = self.http_status
        if self.circuit_id:
            out["circuit_id"] = self.circuit_id
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class Diag:
    """The envelope attached to every command result."""

    kind: str = OK
    endpoint: str = ""
    attempts: List[Attempt] = field(default_factory=list)
    likely_causes: List[str] = field(default_factory=list)
    next_actions: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    partial: bool = False
    coverage: Optional[str] = None   # complete | partial | floor

    # ------------------------------------------------------------- recording
    def add(self, attempt: Attempt):
        self.attempts.append(attempt)
        return attempt

    def note(self, text: str):
        if text and text not in self.notes:
            self.notes.append(text)
        return self

    def cause(self, text: str):
        if text and text not in self.likely_causes:
            self.likely_causes.append(text)
        return self

    def action(self, text: str):
        if text and text not in self.next_actions:
            self.next_actions.append(text)
        return self

    # ---------------------------------------------------------------- verdict
    @property
    def ok(self) -> bool:
        return self.kind in (OK, DEGRADED)

    def worst(self):
        order = {
            OK: 0, DEGRADED: 1, BUDGET: 2, NOT_FOUND: 3,
            RATE_LIMITED: 4, BLOCKED: 5, NETWORK: 6, UPSTREAM_CHANGED: 7, FAILED: 8,
        }
        return max((a.kind for a in self.attempts), key=lambda k: order.get(k, 9), default=OK)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"kind": self.kind}
        if self.endpoint:
            out["endpoint"] = self.endpoint
        if self.attempts:
            out["attempts"] = [a.to_dict() for a in self.attempts]
        if self.partial:
            out["partial"] = True
        if self.coverage:
            out["coverage"] = self.coverage
        if self.notes:
            out["notes"] = self.notes
        if self.likely_causes:
            out["likely_causes"] = self.likely_causes
        if self.next_actions:
            out["next_actions"] = self.next_actions
        return out


def failure(endpoint, kind=FAILED, observed="", causes=None, actions=None) -> Diag:
    """Build a ready-to-return failure envelope with actionable guidance."""
    d = Diag(kind=kind, endpoint=endpoint)
    if observed:
        d.note(observed)
    for c in causes or ():
        d.cause(c)
    for a in actions or ():
        d.action(a)
    return d


def classify_http(status: int) -> str:
    if status == 404:
        return NOT_FOUND
    if status in (401, 403):
        return BLOCKED
    if status == 429:
        return RATE_LIMITED
    if status == 202:
        return BLOCKED          # bot challenge convention
    if status in (410, 451):
        return NOT_FOUND
    if 500 <= status < 600:
        return FAILED
    return FAILED


def explain(kind: str, endpoint: str) -> Dict[str, List[str]]:
    """Default cause/action hints per failure kind."""
    table = {
        UPSTREAM_CHANGED: (
            ["the upstream endpoint changed shape, path or field names",
             "the endpoint may have been retired by the platform"],
            ["run `musex status` to see which endpoints still parse",
             "fall back to another source for the same capability",
             "report the attempt list above; it carries host, status and latency"],
        ),
        RATE_LIMITED: (
            ["the endpoint throttles by exit IP or by key",
             "too many parallel legs hit the same host"],
            ["wait for the Retry-After window and retry once",
             "switch Tor circuit (set MUSEX_TOR) to get a different exit",
             "narrow the query or lower --count"],
        ),
        BLOCKED: (
            ["a bot wall or proof-of-work challenge is in front of the endpoint",
             "the exit IP is on a blocklist"],
            ["switch Tor circuit and retry once",
             "disable this leg for this run",
             "use a different endpoint for the same capability"],
        ),
        NOT_FOUND: (
            ["the post was deleted, is protected, or is age-gated",
             "the account does not exist or was renamed"],
            ["do not retry; the content is not publicly readable",
             "try a mirror URL or an archived copy if you have one"],
        ),
        NETWORK: (
            ["DNS, TLS or socket failure",
             "no egress from this environment, or the proxy is down"],
            ["check MUSEX_TOR / HTTPS_PROXY settings",
             "retry once; if it persists the network path is the problem"],
        ),
        BUDGET: (
            ["the wall-clock budget for this command ran out",
             "this is a time limit, not an endpoint failure"],
            ["raise --budget to allow more time",
             "the result is marked partial and is safe to use as far as it goes"],
        ),
        FAILED: (
            ["the endpoint answered but the payload was unusable",
             "transient upstream error"],
            ["retry once, then fall back to another source"],
        ),
        NO_CREDENTIALS: (
            ["this channel is optional and needs a credential the operator has not provided",
             "this project never asks for or stores a password; the operator supplies it"],
            ["export the credential named in the message and retry",
             "the other channels keep working without it"],
        ),
    }
    causes, actions = table.get(kind, ([], []))
    return {"causes": list(causes), "actions": list(actions)}
