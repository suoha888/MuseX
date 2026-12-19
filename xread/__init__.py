"""MuseX — read-only X (Twitter) access for AI agents.

Login-free and quota-free by default.  Every capability is built on several
independent public sources with field-level merging, so one source going dark
costs a capability's quality rather than the command itself.  The one optional
credentialed channel is Grok (`XREAD_XAI_API_KEY`, or the operator's own
Grok web session); it is opt-in and never required.

All output passes through `xread.safety`; nothing fetched from X reaches the
caller unwrapped.
"""

__version__ = "1.2.0"
__all__ = ["safety", "diag", "model", "util", "transport", "store", "read", "graph",
           "article", "search", "grok", "media", "mcp", "daemon"]
