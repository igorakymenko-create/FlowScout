"""Requests that carry an app's OWN telemetry (a browser SDK exporting its
spans to a collector) are not part of the app's behaviour: tagging them
with a trace context would make FlowScout decorate the monitoring
system's traffic, and recording them as "API calls" would clutter every
step's endpoint list. Found on the OpenTelemetry demo, whose browser SDK
POSTs to /otlp-http/v1/traces through the same origin as the shop.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
from urllib.parse import urlsplit

# OTLP/HTTP's fixed signal paths. A proxy may put a prefix in front, but
# only one that names the thing (/otlp-http/v1/traces): "/api/v1/logs" is
# far more likely to be an app's own "create a log entry" API than an
# export, and wrongly skipping a real call would make a step read as
# "caused no backend call". Anything else is the operator's `telemetry_paths`.
_OTLP_SIGNALS = ("traces", "metrics", "logs", "profiles")
_PREFIX_HINTS = ("otlp", "otel", "telemetry", "opentelemetry")


def as_pattern_list(value) -> list[str]:
    """A config value that should be a list of patterns. A bare string
    becomes a one-item list: list("/rum/*") would be six one-character
    patterns, one of which ("*") matches every path."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)]


def is_telemetry_export(method: str, url: str, extra_patterns: list[str] | None = None) -> bool:
    """True for an OTLP/HTTP export (a non-GET to .../v1/{traces|metrics|
    logs|profiles}) or a path matching one of the operator's
    `telemetry_paths` fnmatch patterns. The built-in rule is deliberately
    narrow: a non-GET (a GET to /v1/traces is a tracing UI's real API) on
    a path with no prefix or one naming otlp/otel/telemetry. The operator's
    own patterns apply to any method."""
    try:
        path = urlsplit(url).path
    except Exception:
        return False
    if any(fnmatchcase(path, p) for p in (extra_patterns or [])):
        return True
    if (method or "GET").upper() == "GET":
        return False
    parts = [p for p in path.lower().split("/") if p]
    if len(parts) < 2 or parts[-2] != "v1" or parts[-1] not in _OTLP_SIGNALS:
        return False
    prefix = parts[:-2]
    return not prefix or any(h in seg for seg in prefix for h in _PREFIX_HINTS)
