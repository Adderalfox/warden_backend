"""Per-request flags shared across layers (set by the auth dependency, read by the services)."""
from __future__ import annotations

from contextvars import ContextVar

# True while handling a request from the built-in demo account: metrics are synthetic and
# real incidents are hidden, regardless of the server-wide WARDEN_METRICS_SOURCE.
demo_mode: ContextVar[bool] = ContextVar("warden_demo_mode", default=False)
