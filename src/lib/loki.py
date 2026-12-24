"""Loki log-query client.

Minimal wrapper around Loki's HTTP query API — no auth, no pagination
machinery needed (unlike unifi.py); query_range()/count_over_window() cover it.

The filter vocabulary (NETWORK_LOG_TERMS / PIHOLE_LOG_TERMS) lives here rather
than in blackbox.py because both `atc blackbox` (historical dump, hours-scale
window) and `atc acars` (live alert scan, minutes-scale window) need the exact
same filter — tuned live against a real incident (see notes/changes/2026-08-18-
blackbox-loki-syslog-pihole.md): bare "timeout" and "gravity" are too broad
(routine WiFi-roaming retries / routine ad-blocking), and Ubiquiti's own
"(not an error)" self-annotation is excluded to avoid a substring false-positive
on "error".
"""
from __future__ import annotations

import re
import time
from datetime import UTC, datetime

import httpx

from config import LokiConfig

NETWORK_LOG_TERMS = (
    r"error|critical|crit|fatal|panic|exception|denied|dropped"
    r"|reboot|rebooting|going down|shutting down"
    r"|link down|link up|no address|carrier"
    r"|upgrad(?:e|ing)|firmware|flashing"
    r"|moving from \w+ to (?:Blocking|Disabled)"
    r"|no route to host|network is unreachable|connection refused"
    r"|dhcp.*(?:fail|nak|decline)"
)
NETWORK_LOG_EXCLUDE_TERM = r"not an error"
PIHOLE_LOG_TERMS = r"error|err|critical|crit|fatal|panic|exception|warn|ftl"

_NETWORK_LOG_PATTERN = re.compile(rf"\b(?:{NETWORK_LOG_TERMS})\b", re.IGNORECASE)
_NETWORK_LOG_EXCLUDE = re.compile(NETWORK_LOG_EXCLUDE_TERM, re.IGNORECASE)
_PIHOLE_LOG_PATTERN = re.compile(rf"\b(?:{PIHOLE_LOG_TERMS})\b", re.IGNORECASE)


def query_range(
    cfg: LokiConfig, query: str, window_minutes: int, limit: int = 2000
) -> list[tuple[str, str, str]]:
    """Return (iso_timestamp, host_label, line) tuples for `query` over the last
    window_minutes, oldest first.

    Fetches the most recent `limit` lines (direction=backward) so a noisy
    window is capped at the API level rather than truncated after the fact —
    combined with a query that already has the interesting-lines filter
    pushed into it (see fetch_network_events/fetch_pihole_events), the cap
    applies to matches, not raw chatter.
    """
    now_ns = int(time.time() * 1e9)
    start_ns = now_ns - (window_minutes * 60 * 10**9)

    url = f"{cfg.base_url}/loki/api/v1/query_range"
    params = {
        "query": query,
        "start": str(start_ns),
        "end": str(now_ns),
        "limit": str(limit),
        "direction": "backward",
    }
    with httpx.Client(verify=cfg.verify_ssl, timeout=15) as client:
        r = client.get(url, params=params)
        if not r.is_success:
            raise RuntimeError(f"Loki query_range HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()

    rows: list[tuple[str, str, str]] = []
    for stream in data.get("data", {}).get("result", []):
        host = stream.get("stream", {}).get("host", "")
        for ts_ns, line in stream.get("values", []):
            iso = datetime.fromtimestamp(int(ts_ns) / 1e9, tz=UTC).isoformat()[:19]
            rows.append((iso, host, line))

    rows.sort(key=lambda row: row[0])
    return rows


def count_over_window(cfg: LokiConfig, stream_selector: str, window_minutes: int) -> int:
    """Cheap total line count for `stream_selector` (e.g. `{job="syslog"}`) over the
    window, via an instant count_over_time query — same aggregation the Grafana
    dashboards use. Used only for the "N lines scanned" context stat.
    """
    url = f"{cfg.base_url}/loki/api/v1/query"
    params = {"query": f"sum(count_over_time({stream_selector}[{window_minutes}m]))"}
    with httpx.Client(verify=cfg.verify_ssl, timeout=15) as client:
        r = client.get(url, params=params)
        if not r.is_success:
            raise RuntimeError(f"Loki query HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()

    result = data.get("data", {}).get("result", [])
    if not result:
        return 0
    return int(float(result[0]["value"][1]))


def fetch_network_events(
    cfg: LokiConfig, window_minutes: int, limit: int = 2000
) -> list[tuple[str, str, str]]:
    """(iso_ts, host, line) tuples for flagged `job="syslog"` lines, oldest first.

    The filter is pushed into the LogQL query itself (RE2, same syntax as the
    compiled Python pattern) so the volume cap applies to matching lines, not
    raw chatter — a busy multi-host stream can otherwise exhaust the cap on
    routine noise long before reaching the line that actually matters.
    """
    query = f'{{job="syslog"}} |~ `(?i)(?:{NETWORK_LOG_TERMS})` !~ `(?i){NETWORK_LOG_EXCLUDE_TERM}`'
    rows = query_range(cfg, query, window_minutes, limit)
    # Re-check client-side: RE2 vs Python re can diverge at the edges.
    return [
        (ts, host, line) for ts, host, line in rows
        if _NETWORK_LOG_PATTERN.search(line) and not _NETWORK_LOG_EXCLUDE.search(line)
    ]


def fetch_pihole_events(
    cfg: LokiConfig, window_minutes: int, limit: int = 2000
) -> list[tuple[str, str, str]]:
    """(iso_ts, host, line) tuples for flagged `job="pihole"` lines, oldest first."""
    query = f'{{job="pihole"}} |~ `(?i)(?:{PIHOLE_LOG_TERMS})`'
    rows = query_range(cfg, query, window_minutes, limit)
    return [(ts, host, line) for ts, host, line in rows if _PIHOLE_LOG_PATTERN.search(line)]


# ── Generic log fetch (backs `atc logs`) ──────────────────────────────────────
#
# Agents and humans kept hand-rolling the same curl/LogQL against Loki to grab
# "the last hour of container X" or "errors on host Y". These helpers turn the
# common filters into LogQL so the fetch is one command; reading the lines is
# still the caller's job.

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.IGNORECASE)
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# Loki rejects selectors with no non-empty matcher; this matches every stream.
ALL_STREAMS = '{job=~".+"}'


def parse_duration(text: str) -> int:
    """'90' / '90s' / '15m' / '2h' / '3d' / '1w' -> seconds. Raises ValueError."""
    m = _DURATION_RE.match(str(text))
    if not m:
        raise ValueError(f"bad duration {text!r} (use e.g. 30s, 15m, 2h, 3d)")
    return int(float(m.group(1)) * _DURATION_UNITS[m.group(2).lower()])


def _logql_str(value: str) -> str:
    """Quote a value as a LogQL double-quoted string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _re_escape(value: str) -> str:
    # RE2 metacharacters; keeps user filters literal unless they opt into regex.
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", value)


def build_selector(
    host: str | None = None,
    job: str | None = None,
    container: str | None = None,
    labels: dict[str, str] | None = None,
) -> str:
    """Stream selector from friendly filters.

    host: case-insensitive exact match (the same host can arrive as "NAS" and
    "nas" from different shippers). container: case-insensitive
    substring, so compose prefixes/suffixes ("myapp-api-1") still match "api".
    job and labels: exact.
    """
    parts: list[str] = []
    if host:
        parts.append(f"host=~{_logql_str('(?i)' + _re_escape(host))}")
    if job:
        parts.append(f"job={_logql_str(job)}")
    if container:
        parts.append(f"container=~{_logql_str('(?i).*' + _re_escape(container) + '.*')}")
    for k, v in (labels or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            raise ValueError(f"bad label name {k!r}")
        parts.append(f"{k}={_logql_str(v)}")
    return "{" + ", ".join(parts) + "}" if parts else ALL_STREAMS


def build_query(
    selector: str,
    grep: list[str] | None = None,
    exclude: list[str] | None = None,
    regex: bool = False,
    case_sensitive: bool = False,
) -> str:
    """Append line filters. Each --grep must match (AND); each --exclude drops."""
    flag = "" if case_sensitive else "(?i)"
    q = selector
    for g in grep or []:
        pat = g if regex else _re_escape(g)
        q += f" |~ {_logql_str(flag + pat)}"
    for x in exclude or []:
        pat = x if regex else _re_escape(x)
        q += f" !~ {_logql_str(flag + pat)}"
    return q


def fetch_lines(
    cfg: LokiConfig,
    query: str,
    since_s: int,
    until_s: int = 0,
    limit: int = 200,
    now: float | None = None,
) -> list[dict]:
    """Most recent `limit` lines in [now-since, now-until], returned oldest first.

    Each row: {"ts": ISO-8601 UTC, "labels": {...}, "line": str}.
    """
    now = time.time() if now is None else now
    end_ns = int((now - until_s) * 1e9)
    start_ns = int((now - since_s) * 1e9)
    if start_ns >= end_ns:
        raise ValueError("--since must be further back than --until")
    params = {
        "query": query,
        "start": str(start_ns),
        "end": str(end_ns),
        "limit": str(limit),
        "direction": "backward",
    }
    with httpx.Client(verify=cfg.verify_ssl, timeout=30) as client:
        r = client.get(f"{cfg.base_url}/loki/api/v1/query_range", params=params)
        if not r.is_success:
            raise RuntimeError(f"Loki query_range HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
    return parse_streams(data)


def parse_streams(data: dict) -> list[dict]:
    rows: list[dict] = []
    for stream in data.get("data", {}).get("result", []):
        labels = stream.get("stream", {}) or {}
        for ts_ns, line in stream.get("values", []):
            rows.append({
                "_ns": int(ts_ns),
                "ts": datetime.fromtimestamp(int(ts_ns) / 1e9, tz=UTC).isoformat(timespec="seconds"),
                "labels": labels,
                "line": line,
            })
    rows.sort(key=lambda r: r["_ns"])
    for r in rows:
        del r["_ns"]
    return rows


def count_by(cfg: LokiConfig, query: str, since_s: int, by: str = "host,container",
             now: float | None = None) -> list[dict]:
    """Line counts per label set over the window (cheap; no lines transferred)."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(,[A-Za-z_][A-Za-z0-9_]*)*", by):
        raise ValueError(f"bad --by {by!r}")
    now = time.time() if now is None else now
    q = f"sum by ({by}) (count_over_time({query} [{int(since_s)}s]))"
    with httpx.Client(verify=cfg.verify_ssl, timeout=30) as client:
        r = client.get(f"{cfg.base_url}/loki/api/v1/query",
                       params={"query": q, "time": str(int(now * 1e9))})
        if not r.is_success:
            raise RuntimeError(f"Loki query HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
    out = [
        {"labels": res.get("metric", {}), "count": int(float(res["value"][1]))}
        for res in data.get("data", {}).get("result", [])
    ]
    out.sort(key=lambda x: -x["count"])
    return out


def label_values(cfg: LokiConfig, label: str | None, since_s: int,
                 now: float | None = None) -> list[str]:
    """Label names (label=None) or the values seen for one label in the window."""
    now = time.time() if now is None else now
    params = {"start": str(int((now - since_s) * 1e9)), "end": str(int(now * 1e9))}
    path = "/loki/api/v1/labels" if not label else f"/loki/api/v1/label/{label}/values"
    with httpx.Client(verify=cfg.verify_ssl, timeout=15) as client:
        r = client.get(f"{cfg.base_url}{path}", params=params)
        if not r.is_success:
            raise RuntimeError(f"Loki labels HTTP {r.status_code}: {r.text[:300]}")
        return sorted(r.json().get("data") or [], key=str.lower)


def metric_range(
    cfg: LokiConfig, query: str, start: float, end: float, step_s: int
) -> list[dict]:
    """Run a LogQL metric query (e.g. sum by (host) (count_over_time(...[5m])))
    over an absolute [start, end] window. Returns [{"labels": {...},
    "values": [(unix_ts, float), ...]}]. Loki omits points where the range had
    no lines, so a missing timestamp means zero.
    """
    params = {
        "query": query,
        "start": str(int(start * 1e9)),
        "end": str(int(end * 1e9)),
        "step": f"{int(step_s)}s",
    }
    with httpx.Client(verify=cfg.verify_ssl, timeout=60) as client:
        r = client.get(f"{cfg.base_url}/loki/api/v1/query_range", params=params)
        if not r.is_success:
            raise RuntimeError(f"Loki query_range HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
    out = []
    for res in data.get("data", {}).get("result", []):
        out.append({
            "labels": res.get("metric", {}) or {},
            "values": [(float(ts), float(v)) for ts, v in res.get("values", [])],
        })
    return out


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_NORM_RE = re.compile(r"0x[0-9a-fA-F]+|[0-9a-fA-F]{8,}|\d+")


def strip_ansi(line: str) -> str:
    return _ANSI_RE.sub("", line)


def collapse_repeats(rows: list[dict]) -> list[dict]:
    """Merge consecutive lines from the same stream that differ only in numbers/
    hex ids (timestamps, ports, request ids). Keeps the first line and adds
    "repeat" (total count) and "last_ts". Order is preserved, nothing reordered,
    so a burst of identical health checks costs one line instead of hundreds.
    """
    out: list[dict] = []
    prev_key = None
    for r in rows:
        key = (tuple(sorted(r["labels"].items())), _NORM_RE.sub("#", r["line"]))
        if out and key == prev_key:
            out[-1]["repeat"] = out[-1].get("repeat", 1) + 1
            out[-1]["last_ts"] = r["ts"]
            continue
        out.append(dict(r))
        prev_key = key
    return out
