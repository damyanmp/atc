"""Blackbox — incident-window diagnostic dump.

Point it at a time ("what happened around 14:00 yesterday?") and it pulls
everything the homelab recorded in that window from the sources that keep
history, merges it into one timeline, and renders it for a human or an agent
to read (markdown) or parse (JSON).

History sources (window-accurate, work for past incidents):
  - Prometheus: alerts that fired, scrape targets down, host reboots,
    container (re)starts / disappearances (cAdvisor), OOM kills, CPU/mem/disk
    peaks, gaps in Prometheus's own data, Uptime Kuma monitor_status if scraped
  - Loki: host journals, syslog/varlogs, container logs (error level), Pi-hole,
    plus per-host log volume to spot hosts that went silent
  - Proxmox: failed tasks, node reboots (from node uptime)
  - Home Assistant: HA restarts, bursts of entities going unavailable
  - UniFi: device reboots / firmware changes (last boot only)
  - SSH journalctl: only for hosts whose journal isn't already in Loki

Current-state sources (labelled "now" in the output, not incident-time):
  container states, Proxmox node status, UniFi device table, Uptime Kuma
  monitor status, HA persistent notifications.

Design rules: every log source is clustered (same line differing only in
numbers = one entry with a count), lines that repeat steadily across the whole
window go to "Background" instead of the timeline, and info-level chatter is
never pulled in the first place.
"""
from __future__ import annotations

import asyncio
import math
import re
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from config import Config


# ── Time window ───────────────────────────────────────────────────────────────

_REL_RE = re.compile(r"^-?\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*(?:ago)?$", re.IGNORECASE)
_REL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_DAYWORD_RE = re.compile(r"^(today|yesterday)(?:\s+(\d{1,2}:\d{2}(?::\d{2})?))?$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")


def _parse_clock(text: str) -> tuple[int, int, int]:
    parts = [int(p) for p in text.split(":")]
    while len(parts) < 3:
        parts.append(0)
    h, m, s = parts
    if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60):
        raise ValueError(f"bad time of day {text!r}")
    return h, m, s


def parse_when(text: str, now: float, tz: tzinfo) -> float:
    """Turn a user time into a Unix timestamp.

    Accepts: "now"; relative "90m", "26h", "1d ago", "-2h"; "today 14:00",
    "yesterday 14:00", "yesterday"; bare "14:00" (today, or yesterday if that
    is still in the future); ISO "2026-12-23 14:00" / "2026-12-23T14:00:00-05:00".
    Times without an offset are read in `tz`.
    """
    t = text.strip()
    if not t or t.lower() == "now":
        return now
    m = _REL_RE.match(t)
    if m:
        return now - float(m.group(1)) * _REL_UNITS[m.group(2).lower()]
    local_now = datetime.fromtimestamp(now, tz)
    m = _DAYWORD_RE.match(t)
    if m:
        day = local_now.date() - timedelta(days=1 if m.group(1).lower() == "yesterday" else 0)
        h, mi, s = _parse_clock(m.group(2)) if m.group(2) else (0, 0, 0)
        if not m.group(2) and m.group(1).lower() == "yesterday":
            h, mi, s = 12, 0, 0  # bare "yesterday" = midday; pair with a wide --hours
        return datetime(day.year, day.month, day.day, h, mi, s, tzinfo=tz).timestamp()
    if _CLOCK_RE.match(t):
        h, mi, s = _parse_clock(t)
        cand = local_now.replace(hour=h, minute=mi, second=s, microsecond=0)
        if cand.timestamp() > now:
            cand -= timedelta(days=1)
        return cand.timestamp()
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"can't read time {text!r} — use e.g. 14:00, 'yesterday 14:00', "
            f"'2026-12-23 14:00', or 26h"
        ) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.timestamp()


@dataclass
class Window:
    start: float
    end: float
    tz: tzinfo
    anchor: float | None = None   # the --at time, if one was given
    collected_at: float = 0.0

    @property
    def seconds(self) -> int:
        return max(1, int(self.end - self.start))

    @property
    def is_live(self) -> bool:
        """True when the window ends at (about) collection time."""
        return self.collected_at - self.end < 120

    def fmt(self, ts: float, with_date: bool | None = None) -> str:
        d = datetime.fromtimestamp(ts, self.tz)
        if with_date is None:
            with_date = (self.end - self.start) > 20 * 3600 or (
                datetime.fromtimestamp(self.start, self.tz).date()
                != datetime.fromtimestamp(self.end, self.tz).date()
            )
        return d.strftime("%m-%d %H:%M:%S" if with_date else "%H:%M:%S")

    def iso(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self.tz).isoformat(timespec="seconds")


DEFAULT_HOURS_NO_AT = 24.0   # "something broke, not sure when": scan the whole day
DEFAULT_HOURS_AT = 2.0       # incident time known: zoom in


def make_window(
    at: str | None,
    hours: float | None,
    after_minutes: float | None,
    tz: tzinfo,
    now: float | None = None,
) -> Window:
    """Window = [at - hours, at + after], clipped to now.

    With no --at, the window ends now (after = 0) and covers the last 24 hours.
    With --at, it covers 2 hours before and 30 minutes after, so the lead-up
    and the recovery are both in view.
    """
    now = time.time() if now is None else now
    if hours is None:
        hours = DEFAULT_HOURS_AT if at else DEFAULT_HOURS_NO_AT
    if hours <= 0:
        raise ValueError("--hours must be positive")
    anchor = parse_when(at, now, tz) if at else None
    if anchor is not None and anchor > now:
        raise ValueError("--at is in the future")
    base = now if anchor is None else anchor
    after = (0.0 if anchor is None else 30.0) if after_minutes is None else after_minutes
    start = base - hours * 3600
    end = min(now, base + after * 60)
    return Window(start=start, end=end, tz=tz, anchor=anchor, collected_at=now)


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d}d{h}h" if h else f"{d}d"
    if h:
        return f"{h}h{m:02d}m" if m else f"{h}h"
    return f"{m}m"


# ── Result model ──────────────────────────────────────────────────────────────

SEV_RANK = {"crit": 0, "warn": 1, "info": 2}


@dataclass
class Event:
    ts: float
    source: str
    where: str
    what: str
    sev: str = "warn"           # crit | warn | info
    end: float | None = None    # interval end, if this is a span
    count: int = 1              # collapsed repeats
    detail: str = ""            # extra context (sample line, labels)


@dataclass
class SourceResult:
    name: str
    events: list[Event] = field(default_factory=list)
    background: list[Event] = field(default_factory=list)  # steady all window
    stats: list[str] = field(default_factory=list)         # facts about the window
    state: list[str] = field(default_factory=list)         # current state ("now")
    notes: list[str] = field(default_factory=list)         # coverage limits
    error: str = ""


@dataclass
class BlackboxDump:
    window: Window
    sources: list[SourceResult] = field(default_factory=list)

    def all_events(self) -> list[Event]:
        out = [e for s in self.sources for e in s.events]
        out.sort(key=lambda e: (e.ts, SEV_RANK.get(e.sev, 9)))
        return out

    def all_background(self) -> list[Event]:
        out = [e for s in self.sources for e in s.background]
        out.sort(key=lambda e: -e.count)
        return out


# ── Pure helpers (unit-tested) ────────────────────────────────────────────────

def pick_step(window_s: float, target_points: int = 600, minimum: int = 30) -> int:
    """Query step so a window comes back in ~target_points samples."""
    return max(minimum, int(math.ceil(window_s / target_points)))


def intervals(timestamps: list[float], step: float, gap_factor: float = 2.5) -> list[tuple[float, float]]:
    """Group sample timestamps (where a condition held) into [start, end] spans.
    A gap longer than gap_factor * step splits a span."""
    spans: list[tuple[float, float]] = []
    for ts in sorted(timestamps):
        if spans and ts - spans[-1][1] <= gap_factor * step:
            spans[-1] = (spans[-1][0], ts)
        else:
            spans.append((ts, ts))
    return spans


def distinct_in_window(values: list[float], start: float, end: float) -> list[float]:
    """Distinct (second-rounded) values that fall inside [start, end]. Used on
    gauges whose value is itself a timestamp (boot time, container start)."""
    seen = sorted({int(round(v)) for v in values if start <= v <= end})
    return [float(v) for v in seen]


def silent_gaps(
    present: list[float],
    grid_start: float,
    grid_end: float,
    step: float,
    min_gap: float,
) -> list[tuple[float, float, bool]]:
    """Spans with no samples on a regular grid. `present` = timestamps that had
    data. Returns (gap_start, gap_end, ongoing) where ongoing means the source
    was still silent at grid_end. Only gaps >= min_gap are returned."""
    if not present:
        return []
    pts = sorted(present)
    gaps: list[tuple[float, float, bool]] = []
    prev = None
    for ts in pts:
        if prev is not None and ts - prev > step * 1.5:
            gaps.append((prev, ts - step, False))
        prev = ts
    if prev is not None and grid_end - prev > step * 1.5:
        gaps.append((prev, grid_end, True))
    first = pts[0]
    if first - grid_start > step * 1.5:
        gaps.insert(0, (grid_start, first - step, False))
    return [g for g in gaps if g[1] - g[0] >= min_gap]


_NORM_RE = re.compile(r"0x[0-9a-fA-F]+|[0-9a-fA-F]{8,}|\d+")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LEADING_TS_RE = re.compile(
    r"^\s*(?:\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?: ?(?:Z|[+-]\d{2}:?\d{2}|UTC|[AP]M))?"
    r"|[A-Z][a-z]{2} +\d+ \d{2}:\d{2}:\d{2})\s*[|,]?\s*"
)
_SYSLOG_PREFIX_RE = re.compile(r"^(?P<host>[\w.-]+) [\w./@()-]+?(?:\[\d+\])?: ")
_CRIT_WORDS = re.compile(
    r"\b(fatal|panic(?!=)|segfault|oom|out of memory|killed process|kernel bug|call trace|i/o error"
    r"|corrupt|read-only file system|no space left|blocked for more than)\b",
    re.IGNORECASE,
)
_LEVEL_RE = re.compile(
    r"level=\"?(?P<kv>\w+)"
    r"|\b(?P<tok>EMERG|ALERT|CRITICAL|CRIT|FATAL|PANIC|ERROR|ERR|WARNING|WARN|WRN|NOTICE|INFO|INF|DEBUG|DBG)\b"
    r"|\[(?P<br>Error|Warn|Warning|Info|Debug|Fatal|ERR|WRN|INF)\]"
)
_LEVEL_MAP = {
    "emerg": "crit", "alert": "crit", "critical": "crit", "crit": "crit", "fatal": "crit", "panic": "crit",
    "error": "error", "err": "error", "eror": "error",
    "warning": "warning", "warn": "warning", "wrn": "warning",
    "notice": "info", "info": "info", "inf": "info", "debug": "info", "dbg": "info",
}
_ERRORISH = re.compile(r"\b(error|err|crit|critical|fatal|panic(?!=)|exception|traceback|oom|segfault|killed"
                       r"|failed|failure)\b", re.IGNORECASE)
_INFOISH = re.compile(r"level=(?:info|debug)|\b(?:INFO|DEBUG)\b|\[(?:Info|Debug)\]")
_NETWORK_NOTABLE = re.compile(r"\b(reboot|rebooting|going down|shutting down|firmware|flashing|link down"
                              r"|no route to host|network is unreachable|dhcp)\b", re.IGNORECASE)
_VIRTUAL_IFACE = re.compile(r"\b(veth\w+|br-[0-9a-f]{6,}|docker\d+|tap\d+i\d+|fwbr\d+i\d+|fwpr\d+p\d+|fwln\d+i\d+)\b")


def line_level(line: str) -> str | None:
    """The log level the line declares about itself (crit/error/warning/info),
    or None if it doesn't declare one."""
    m = _LEVEL_RE.search(line)
    if not m:
        return None
    raw = (m.group("kv") or m.group("tok") or m.group("br") or "").lower()
    return _LEVEL_MAP.get(raw)


def classify(line: str, hint: str = "") -> str:
    """Severity for a log line: crit (outage words), warn (errors), info.

    The line's own level beats keyword matching, so a Python WARNING that
    mentions "error" in its payload stays info, and a systemd "Starting
    apt-daily-upgrade" never becomes a warning just because it says upgrade.
    """
    if _CRIT_WORDS.search(line):
        return "crit"
    if _VIRTUAL_IFACE.search(line):
        return "info"  # container/VM network churn, the restart itself is reported elsewhere
    level = line_level(line) or hint or None
    if level == "crit":
        return "crit"
    if level == "error":
        return "warn"
    if level in ("warning", "info"):
        return "info"
    if _ERRORISH.search(line) or _NETWORK_NOTABLE.search(line):
        return "warn"
    return "info"


def clean_line(line: str, width: int = 240) -> str:
    s = _ANSI_RE.sub("", line).replace("\t", " ").strip()
    s = _LEADING_TS_RE.sub("", s, count=1)
    s = re.sub(r"\s+", " ", s)
    return s if len(s) <= width else s[: width - 1] + "…"


def strip_syslog_prefix(line: str, host: str) -> str:
    """'docker-1 systemd[1]: Started x' -> 'Started x' when the prefix names the
    same host, so syslog and varlogs copies of one message cluster together."""
    m = _SYSLOG_PREFIX_RE.match(line)
    if m and m.group("host").lower() == host.lower():
        return line[m.end():]
    return line


@dataclass
class Cluster:
    where: str
    sample: str
    count: int
    first: float
    last: float
    level: str = ""


def cluster_lines(rows: list[tuple[float, str, str, str]]) -> list[Cluster]:
    """rows: (unix_ts, where, line, level). Lines from the same place that differ
    only in numbers/hex ids collapse into one Cluster."""
    by_key: dict[tuple[str, str], Cluster] = {}
    for ts, where, line, level in sorted(rows, key=lambda r: r[0]):
        text = clean_line(line)
        if not text:
            continue
        key = (where, _NORM_RE.sub("#", text)[:160])
        c = by_key.get(key)
        if c is None:
            by_key[key] = Cluster(where=where, sample=text, count=1, first=ts, last=ts, level=level)
        else:
            c.count += 1
            c.last = ts
    return sorted(by_key.values(), key=lambda c: c.first)


def is_steady(c: Cluster, window_s: float, min_count: int = 6, coverage: float = 0.75) -> bool:
    """A line that repeats across (nearly) the whole window is background noise,
    not the incident: chronic warnings, per-minute cron errors."""
    return c.count >= min_count and (c.last - c.first) >= coverage * window_s


def clusters_to_events(
    clusters: list[Cluster], source: str, window_s: float, baseline: dict[int, int] | None = None
) -> tuple[list[Event], list[Event]]:
    """Clusters -> (timeline events, background). Severity comes from the
    sample line (see classify), with the cluster's source level as a hint.

    baseline maps id(cluster) -> how often the same message appeared in the
    equal-length stretch before the window. When known, a cluster is
    background only if it ran at a similar rate before; a message that is new
    or 3x more frequent stays in the timeline even if it fills the window.
    Without a baseline, falls back to is_steady (spans the whole window)."""
    events: list[Event] = []
    background: list[Event] = []
    baseline = baseline or {}
    for c in clusters:
        sev = classify(c.sample, c.level)
        e = Event(
            ts=c.first,
            end=c.last if c.count > 1 and c.last > c.first else None,
            source=source,
            where=c.where,
            what=c.sample,
            sev=sev,
            count=c.count,
        )
        base = baseline.get(id(c))
        if base is None:
            is_bg = is_steady(c, window_s)
        else:
            is_bg = base > 0 and c.count < 3 * base and c.count >= 6
            if not is_bg and base > 0 and c.count >= 6:
                e.detail = f"{c.count / base:.0f}x its rate before the window ({base} before)"
            elif base == 0 and c.count >= 6:
                e.detail = "not seen in the same stretch before the window"
        (background if is_bg else events).append(e)
    return events, background


def group_restarts(
    starts: list[tuple[float, str, str]], bucket_s: float = 120, min_group: int = 3
) -> list[Event]:
    """starts: (ts, where, container). Many containers on one host starting in
    the same couple of minutes (host boot, Watchtower run, stack redeploy) become
    one event instead of a wall of lines."""
    by_host: dict[str, list[tuple[float, str]]] = {}
    for ts, where, name in starts:
        by_host.setdefault(where, []).append((ts, name))
    events: list[Event] = []

    def flush(where: str, group: list[tuple[float, str]]) -> None:
        if not group:
            return
        names = sorted({n for _, n in group})
        if len(names) >= min_group:
            shown = ", ".join(names[:10]) + (f", +{len(names) - 10} more" if len(names) > 10 else "")
            events.append(Event(
                ts=group[0][0], end=group[-1][0] if group[-1][0] > group[0][0] else None,
                source="prometheus", where=where, sev="warn", count=len(names),
                what=f"{len(names)} containers (re)started together: {shown}",
            ))
        else:
            for ts, n in group:
                events.append(Event(ts=ts, source="prometheus", where=where, sev="warn",
                                    what=f"container {n} (re)started"))

    for where, items in by_host.items():
        items.sort()
        group: list[tuple[float, str]] = []
        for ts, name in items:
            if group and ts - group[-1][0] > bucket_s:
                flush(where, group)
                group = []
            group.append((ts, name))
        flush(where, group)
    return events


def quiet_spans(
    values: list[tuple[float, float]],
    start: float,
    end: float,
    step: float,
    normal: float,
    min_span: float,
    ratio: float = 0.1,
) -> list[tuple[float, float, float, bool]]:
    """Stretches inside [start, end] where a per-step count stayed below
    ratio * normal (missing points count as zero). Returns (span_start,
    span_end, avg_fraction_of_normal, ongoing_at_end)."""
    if normal <= 0 or not values:
        return []
    have = {int(round(t)): v for t, v in values}
    # grid aligned to the returned samples
    anchor = values[0][0]
    k0 = math.ceil((start - anchor) / step)
    k1 = math.floor((end - anchor) / step)
    spans: list[tuple[float, float, float, bool]] = []
    run: list[tuple[float, float]] = []

    def flush(ongoing: bool):
        if run and run[-1][0] - run[0][0] + step >= min_span:
            frac = (sum(v for _, v in run) / len(run)) / normal
            spans.append((run[0][0], run[-1][0] + step if not ongoing else end, frac, ongoing))

    for k in range(k0, k1 + 1):
        t = anchor + k * step
        v = have.get(int(round(t)), 0.0)
        if v < ratio * normal:
            run.append((t, v))
        else:
            flush(False)
            run = []
    flush(True)
    # a few minutes of activity between two long quiet stretches is a blip
    # (a reconnect burst), not a recovery: merge them
    merged: list[tuple[float, float, float, bool]] = []
    for sp in spans:
        if merged and sp[0] - merged[-1][1] <= 3 * step:
            a, b = merged[-1], sp
            la, lb = a[1] - a[0], b[1] - b[0]
            merged[-1] = (a[0], b[1], (a[2] * la + b[2] * lb) / max(1.0, la + lb), b[3])
        else:
            merged.append(sp)
    return merged


def normal_rate(values: list[tuple[float, float]], before: float, step: float, grid_start: float) -> float:
    """Typical per-step count: median over the stretch before `before` (zeros
    filled in), so an outage filling most of the window doesn't drag the
    baseline down. Falls back to the 75th percentile of what's there."""
    have = {int(round(t)): v for t, v in values}
    if values:
        anchor = values[0][0]
        k0 = math.ceil((grid_start - anchor) / step)
        k1 = math.floor((before - anchor) / step)
        pre = [have.get(int(round(anchor + k * step)), 0.0) for k in range(k0, k1 + 1)]
        if len(pre) >= 5:
            return statistics.median(pre)
    vals = sorted(v for _, v in values)
    return vals[int(0.75 * (len(vals) - 1))] if vals else 0.0


_LITERAL_SPLIT = re.compile(r"[\d\"\\'`]|[0-9a-fA-F]{6,}|\s{2,}|…")


def stable_literal(sample: str, min_len: int = 10) -> str | None:
    """Longest piece of a log line with no numbers/ids/quotes, usable as a
    Loki |= filter to find the same message outside the window."""
    pieces = [p.strip() for p in _LITERAL_SPLIT.split(sample)]
    pieces = [p for p in pieces if len(p) >= min_len]
    return max(pieces, key=len) if pieces else None


def peak(values: list[tuple[float, float]]) -> tuple[float, float] | None:
    """(ts, value) of the maximum sample."""
    if not values:
        return None
    return max(values, key=lambda tv: tv[1])


def increases(values: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """(ts, delta) for every sample where a counter went up."""
    out = []
    for (_, v0), (t1, v1) in zip(values, values[1:], strict=False):
        if v1 > v0:
            out.append((t1, v1 - v0))
    return out


# ── Collectors ────────────────────────────────────────────────────────────────

def _host_name_map(cfg, w: Window) -> dict[str, str]:
    """Prometheus instance -> node nodename (falls back to the instance)."""
    from lib.prometheus import query

    try:
        res = query(cfg.prometheus, "node_uname_info", at=w.end)
    except Exception:
        return {}
    out = {}
    for r in res:
        node = r.metric.get("nodename", "")
        # node-exporter in a container reports the container id as nodename
        if node and not re.fullmatch(r"[0-9a-f]{12}", node):
            out[r.metric.get("instance", "")] = node
    return out


def collect_prometheus(cfg, w: Window) -> SourceResult:
    from lib.prometheus import query_range_between

    r = SourceResult("prometheus")
    pc = cfg.prometheus
    step = pick_step(w.seconds)
    names = _host_name_map(cfg, w)

    def where_of(metric: dict) -> str:
        inst = metric.get("instance", "")
        return names.get(inst) or metric.get("job") or inst or "?"

    def rng(q: str):
        return query_range_between(pc, q, w.start, w.end, step)

    # Prometheus's own coverage: no `up` samples at all = Prometheus was down.
    try:
        cov = rng("count(up)")
        present = [ts for s in cov for ts, _ in s.values]
        if not present:
            r.notes.append("Prometheus has no data at all for this window (retention, or it was down).")
        for g0, g1, ongoing in silent_gaps(present, w.start, w.end, step, min_gap=max(300, 3 * step)):
            r.events.append(Event(ts=g0, end=g1, source="prometheus", where="prometheus", sev="crit",
                                  what="Prometheus recorded nothing (scraper or host down?)"
                                  + (" — still silent at window end" if ongoing else "")))
    except Exception as e:
        r.error = f"query failed: {e}"
        return r

    errors: list[str] = []

    def guard(label: str, fn):
        try:
            fn()
        except Exception as e:
            errors.append(f"{label}: {e}")

    def alerts():
        n = 0
        for s in rng('ALERTS{alertstate="firing"}'):
            name = s.metric.get("alertname", "?")
            if name in ("Watchdog", "NoAlertsFiring", "DeadMansSwitch"):
                continue
            sev = "crit" if s.metric.get("severity", "") in ("critical", "page", "crit") else "warn"
            for a, b in intervals([ts for ts, _ in s.values], step):
                n += 1
                r.events.append(Event(
                    ts=a, end=b if b > a else None, source="prometheus", where=where_of(s.metric),
                    sev=sev, what=f"alert {name} firing ({fmt_duration(b - a + step)})",
                    detail=", ".join(f"{k}={v}" for k, v in s.metric.items()
                                     if k not in ("__name__", "alertstate", "alertname")),
                ))
        r.stats.append(f"{n} alert firing span(s)")

    def targets_down():
        n = 0
        for s in rng("up == 0"):
            for a, b in intervals([ts for ts, _ in s.values], step):
                n += 1
                r.events.append(Event(
                    ts=a, end=b if b > a else None, source="prometheus", where=where_of(s.metric),
                    sev="crit", what=f"scrape target down: job={s.metric.get('job', '?')} "
                                     f"({fmt_duration(b - a + step)})",
                ))
        r.stats.append(f"{n} scrape-target outage(s)")

    def reboots():
        for s in rng("node_boot_time_seconds"):
            for boot in distinct_in_window([v for _, v in s.values], w.start, w.end):
                r.events.append(Event(ts=boot, source="prometheus", where=where_of(s.metric),
                                      sev="crit", what="host booted (reboot or power loss)"))

    def containers():
        series = rng('max by (name, job) (container_start_time_seconds{name!=""})')
        starts = []
        gone = []
        for s in series:
            name = s.metric.get("name", "?")
            job = s.metric.get("job", "?")
            for st in distinct_in_window([v for _, v in s.values], w.start, w.end):
                starts.append((st, job, name))
            if s.values and s.values[-1][0] < w.end - 3 * step:
                gone.append((s.values[-1][0], job, name))
        r.events.extend(group_restarts(starts))
        for ts, job, name in gone:
            r.events.append(Event(ts=ts, source="prometheus", where=job, sev="warn",
                                  what=f"container {name} stopped reporting (stopped or removed)"))
        r.stats.append(f"{len(starts)} container start(s), {len(gone)} container(s) disappeared "
                       f"(cAdvisor: {', '.join(sorted({s.metric.get('job', '?') for s in series})) or 'none'})")

    def ooms():
        for s in rng("node_vmstat_oom_kill"):
            for ts, d in increases(s.values):
                r.events.append(Event(ts=ts, source="prometheus", where=where_of(s.metric), sev="crit",
                                      what=f"kernel OOM killer fired ({int(d)} kill(s))"))

    def peaks():
        specs = [
            ("memory", "100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)", 90),
            ("cpu", '100 * (1 - avg by (instance, job) (rate(node_cpu_seconds_total{mode="idle"}[5m])))', 90),
            ("disk", f'100 * max by (instance, job) (1 - node_filesystem_avail_bytes{{{_REAL_FS}}}'
                     f' / node_filesystem_size_bytes{{{_REAL_FS}}})', 90),
        ]
        for label, q, threshold in specs:
            parts = []
            for s in rng(q):
                p = peak(s.values)
                if not p:
                    continue
                ts, val = p
                where = where_of(s.metric)
                parts.append(f"{where} {val:.0f}% at {w.fmt(ts)}")
                if val >= threshold:
                    r.events.append(Event(ts=ts, source="prometheus", where=where, sev="warn",
                                          what=f"{label} peaked at {val:.0f}%"))
            if parts:
                r.stats.append(f"{label} peak: " + "; ".join(parts))

    def kuma():
        series = rng("monitor_status == 0")
        for s in series:
            name = s.metric.get("monitor_name", "?")
            for a, b in intervals([ts for ts, _ in s.values], step):
                r.events.append(Event(ts=a, end=b if b > a else None, source="uptime-kuma", where=name,
                                      sev="crit", what=f"monitor DOWN ({fmt_duration(b - a + step)})",
                                      detail=s.metric.get("monitor_url", "") or s.metric.get("monitor_hostname", "")))

    for label, fn in [("alerts", alerts), ("targets", targets_down), ("reboots", reboots),
                      ("containers", containers), ("oom", ooms), ("peaks", peaks), ("kuma", kuma)]:
        guard(label, fn)
    if errors:
        r.error = "; ".join(errors)
    return r


_REAL_FS = 'fstype!~"tmpfs|overlay|squashfs|ramfs|nsfs"'


# Loki selectors. detected_level is Loki's own level detection; filtering on it
# keeps info chatter (health checks, Loki logging its own queries) out entirely.
_DOCKER_ERR = '{job="docker"} | detected_level=~"error|fatal|critical|panic"'
_DOCKER_WARN = '{job="docker"} | detected_level=~"warn|warning"'
_JOURNAL_BAD = '{job="journal", severity=~"error|err|crit|critical|alert|emerg|emergency|warning"}'


def _baseline_counts(cfg, w: Window, clusters: list[Cluster], host_label: str = "host",
                     max_queries: int = 15) -> dict[int, int]:
    """For clusters that would look like background, count the same message in
    the equal stretch before the window (one cheap Loki count per cluster)."""
    from lib.loki import _logql_str

    import httpx

    cands = [c for c in clusters if c.count >= 6 and (c.last - c.first) >= 0.4 * w.seconds]
    cands.sort(key=lambda c: -c.count)
    out: dict[int, int] = {}
    with httpx.Client(verify=cfg.loki.verify_ssl, timeout=20) as client:
        for c in cands[:max_queries]:
            lit = stable_literal(c.sample)
            host = c.where.split("/", 1)[0]
            if not lit or not host:
                continue
            q = (f'sum(count_over_time({{{host_label}={_logql_str(host)}}} |= {_logql_str(lit)} '
                 f'[{w.seconds}s]))')
            try:
                resp = client.get(f"{cfg.loki.base_url}/loki/api/v1/query",
                                  params={"query": q, "time": str(int(w.start * 1e9))})
                res = resp.json().get("data", {}).get("result", []) if resp.is_success else None
            except Exception:
                res = None
            if res is None:
                continue
            out[id(c)] = int(float(res[0]["value"][1])) if res else 0
    return out


LOKI_SLICE_S = 2 * 3600
# A stream must normally write this many lines per bucket before an empty
# stretch counts as "went quiet". Lower values flag hosts that just log in bursts.
QUIET_MIN_NORMAL = 10


def slices(start: float, end: float, size: float) -> list[tuple[float, float]]:
    """Split [start, end] into consecutive pieces of at most `size` seconds."""
    out = []
    t = start
    while t < end:
        out.append((t, min(end, t + size)))
        t += size
    return out


def _loki_rows(cfg, query: str, w: Window, limit: int) -> tuple[list[dict], bool]:
    """Lines for `query` across the whole window. The window is fetched in
    2-hour slices, each with its own `limit`, so a long window can't lose its
    oldest hours (where an incident usually starts) to the line cap. Returns
    (rows oldest-first, any slice hit its cap)."""
    from concurrent.futures import ThreadPoolExecutor

    from lib.loki import fetch_lines

    parts = slices(w.start, w.end, LOKI_SLICE_S)

    def one(span):
        a, b = span
        return fetch_lines(cfg.loki, query, since_s=b - a, until_s=0, limit=limit, now=b)

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(one, parts))
    rows = [r for part in results for r in part]
    rows.sort(key=lambda r: r["ts"])
    return rows, any(len(part) >= limit for part in results)


def _ts(row: dict) -> float:
    return datetime.fromisoformat(row["ts"]).timestamp()


def collect_loki(cfg, w: Window) -> SourceResult:
    from lib import loki

    r = SourceResult("loki")
    errors: list[str] = []
    truncated: list[str] = []

    def run(label: str, fn):
        try:
            fn()
        except Exception as e:
            errors.append(f"{label}: {e}")

    # 1. Log volume per host: a busy host that goes quiet is often the outage.
    def volume():
        step = pick_step(w.seconds, target_points=300, minimum=60)
        ctx_start = w.start - w.seconds  # equal stretch before the window = "normal"
        q = f'sum by (host, job) (count_over_time({{job=~".+"}}[{step}s]))'
        series = loki.metric_range(cfg.loki, q, ctx_start, w.end, step)
        totals: dict[str, float] = {}
        for s in series:
            host = s["labels"].get("host", "?")
            job = s["labels"].get("job", "?")
            vals = s["values"]
            in_win = [(t, v) for t, v in vals if t >= w.start]
            totals[host] = totals.get(host, 0) + sum(v for _, v in in_win)
            normal = normal_rate(vals, w.start, step, ctx_start)
            if normal < QUIET_MIN_NORMAL:
                continue  # sparse stream: a quiet stretch is normal for it
            for a, b, frac, ongoing in quiet_spans(vals, w.start, w.end, step, normal,
                                                   min_span=max(600, 3 * step)):
                what = ("stopped sending logs" if frac < 0.01 else
                        f"log volume dropped to {frac * 100:.0f}% of normal")
                r.events.append(Event(
                    ts=a, end=b, source="loki", where=f"{host}/{job}", sev="crit",
                    what=what + (" — still quiet at window end" if ongoing else f" for {fmt_duration(b - a)}")
                    + " (host down, hung, network, or log shipper)",
                    detail=f"normal ≈ {normal:.0f} lines per {fmt_duration(step)}",
                ))
        rows = sorted(((n, h) for h, n in totals.items()), reverse=True)
        r.stats.append("log lines in window: " + ", ".join(f"{h} {int(n):,}" for n, h in rows[:14]))

    # 2. Container errors (error level only).
    def docker_errors():
        rows, trunc = _loki_rows(cfg, _DOCKER_ERR, w, 3000)
        if trunc:
            truncated.append("container errors (3000/slice)")
        data = [(_ts(x), f"{x['labels'].get('host', '?')}/{x['labels'].get('container', '?')}",
                 x["line"], "error") for x in rows]
        cl = cluster_lines(data)
        ev, bg = clusters_to_events(cl, "docker-log", w.seconds, _baseline_counts(cfg, w, cl))
        r.events.extend(ev)
        r.background.extend(bg)
        r.stats.append(f"{len(rows)} container error line(s) → {len(ev) + len(bg)} distinct")

    # 3. Container warnings: volume per container only (some apps warn constantly).
    def docker_warnings():
        counts = loki.count_by(cfg.loki, _DOCKER_WARN, w.seconds, by="host,container", now=w.end)
        if counts:
            r.stats.append("container warning lines: " + ", ".join(
                f"{c['labels'].get('host', '?')}/{c['labels'].get('container', '?')} {c['count']:,}"
                for c in counts[:10]))

    # 4. Host journals (Proxmox nodes etc.): error + warning severities.
    def journals():
        rows, trunc = _loki_rows(cfg, _JOURNAL_BAD, w, 3000)
        if trunc:
            truncated.append("journal (3000/slice)")
        data = []
        for x in rows:
            lb = x["labels"]
            sev = lb.get("severity", "")
            where = f"{lb.get('host', '?')}/{lb.get('unit', '') or 'journal'}"
            data.append((_ts(x), where, x["line"], "warning" if sev == "warning" else "error"))
        cl = cluster_lines(data)
        ev, bg = clusters_to_events(cl, "journal", w.seconds, _baseline_counts(cfg, w, cl))
        r.events.extend(ev)
        r.background.extend(bg)
        r.stats.append(f"{len(rows)} journal error/warning line(s) → {len(ev) + len(bg)} distinct")

    # 5. Syslog / varlogs: the vocabulary tuned for network gear and hosts.
    def syslog():
        q = (f'{{job=~"syslog|varlogs"}} |~ `(?i)(?:{loki.NETWORK_LOG_TERMS})` '
             f'!~ `(?i){loki.NETWORK_LOG_EXCLUDE_TERM}`')
        rows, trunc = _loki_rows(cfg, q, w, 3000)
        if trunc:
            truncated.append("syslog (3000/slice)")
        data = []
        for x in rows:
            line = x["line"]
            if not loki._NETWORK_LOG_PATTERN.search(line) or loki._NETWORK_LOG_EXCLUDE.search(line):
                continue
            host = x["labels"].get("host", "?")
            data.append((_ts(x), host, strip_syslog_prefix(clean_line(line, 2000), host), ""))
        cl = cluster_lines(data)
        ev, bg = clusters_to_events(cl, "syslog", w.seconds, _baseline_counts(cfg, w, cl))
        r.events.extend(ev)
        r.background.extend(bg)
        r.stats.append(f"{len(data)} flagged syslog line(s) → {len(ev) + len(bg)} distinct")

    # 6. Pi-hole.
    def pihole():
        q = (f'{{job="pihole"}} |~ `(?i)(?:{loki.PIHOLE_LOG_TERMS})` '
             f'!~ `dnsmasq\\[\\d+\\]: (?:query|forwarded|reply|cached|gravity blocked|regex blocked'
             f'|exactly blocked|special domain|/etc/hosts|Apple iCloud)`')
        rows, trunc = _loki_rows(cfg, q, w, 2000)
        if trunc:
            truncated.append("pihole (2000/slice)")
        data = [(_ts(x), f"{x['labels'].get('host', '?')}/pihole", x["line"], "") for x in rows
                if loki._PIHOLE_LOG_PATTERN.search(x["line"])]
        cl = cluster_lines(data)
        ev, bg = clusters_to_events(cl, "pihole", w.seconds, _baseline_counts(cfg, w, cl))
        r.events.extend(ev)
        r.background.extend(bg)
        r.stats.append(f"{len(data)} flagged Pi-hole line(s) → {len(ev) + len(bg)} distinct")

    for label, fn in [("volume", volume), ("docker errors", docker_errors),
                      ("docker warnings", docker_warnings), ("journal", journals),
                      ("syslog", syslog), ("pihole", pihole)]:
        run(label, fn)
    if truncated:
        r.notes.append("a 2-hour slice hit its line cap (newest lines of that slice kept): "
                       + ", ".join(truncated) + ". Zoom in with --at/--hours, or use `atc logs`.")
    if errors:
        r.error = "; ".join(errors)
    return r


def collect_proxmox(cfg, w: Window) -> SourceResult:
    from proxmoxer import ProxmoxAPI

    r = SourceResult("proxmox")
    try:
        px = ProxmoxAPI(
            cfg.proxmox.host, port=cfg.proxmox.port, user=cfg.proxmox.user,
            token_name=cfg.proxmox.token_name, token_value=cfg.proxmox.token_value,
            verify_ssl=cfg.proxmox.verify_ssl, timeout=10,
        )
        now = time.time()
        for node in px.nodes.get():
            name = node["node"]
            status = node.get("status", "unknown")
            up = int(node.get("uptime") or 0)
            r.state.append(f"{name}: {status}" + (f", up {fmt_duration(up)}" if up else ""))
            if status != "online":
                r.events.append(Event(ts=w.end, source="proxmox", where=name, sev="crit",
                                      what=f"node {status} (at collection time)"))
            if up:
                boot = now - up
                if w.start <= boot <= w.end:
                    r.events.append(Event(ts=boot, source="proxmox", where=name, sev="crit",
                                          what="node booted (reboot or power loss)"))
        n_tasks = 0
        for t in px.cluster.tasks.get():
            st = int(t.get("starttime", 0))
            if not (w.start <= st <= w.end):
                continue
            n_tasks += 1
            status = t.get("status", "")
            if status not in ("OK", ""):
                what = f"task {t.get('type', '?')} {t.get('id', '')} failed: {status}".replace("  ", " ")
                r.events.append(Event(ts=st, source="proxmox", where=t.get("node", "?"), sev="warn", what=what))
        r.stats.append(f"{n_tasks} cluster task(s) started in window")
        r.notes.append("Proxmox only keeps a recent task list; node boots older than the last boot are not visible.")
    except Exception as e:
        r.error = str(e)
    return r


def collect_homeassistant(cfg, w: Window, burst_entities: int = 8, bucket_s: int = 120) -> SourceResult:
    from lib.ha import fetch_logbook, fetch_persistent_notifications

    r = SourceResult("home-assistant")
    try:
        start_iso = datetime.fromtimestamp(w.start, UTC).isoformat()
        end_iso = datetime.fromtimestamp(w.end, UTC).isoformat()
        entries = fetch_logbook(cfg.ha, start_iso, end_iso)
    except Exception as e:
        r.error = str(e)
        return r

    buckets: dict[int, set[str]] = {}
    flappers: dict[str, int] = {}
    for e in entries:
        try:
            ts = datetime.fromisoformat(e.get("when", "")).timestamp()
        except ValueError:
            continue
        domain = e.get("domain") or ""
        name = e.get("name") or e.get("entity_id") or "?"
        if domain == "homeassistant":
            r.events.append(Event(ts=ts, source="home-assistant", where="core", sev="warn",
                                  what=f"Home Assistant {e.get('message', 'event')}"))
        if e.get("state") in ("unavailable", "unknown"):
            buckets.setdefault(int(ts // bucket_s), set()).add(name)
            flappers[name] = flappers.get(name, 0) + 1

    chronic = {n for n, c in flappers.items() if c >= 4}  # flap all the time (TVs, printers)
    for b, all_ents in sorted(buckets.items()):
        ents = all_ents - chronic
        if len(ents) >= burst_entities:
            shown = ", ".join(sorted(ents)[:8]) + (f", +{len(ents) - 8} more" if len(ents) > 8 else "")
            r.events.append(Event(ts=b * bucket_s, source="home-assistant", where="entities", sev="warn",
                                  count=len(ents),
                                  what=f"{len(ents)} entities went unavailable within {bucket_s // 60} min: {shown}"))
    r.stats.append(f"{len(entries)} logbook entries; {sum(flappers.values())} unavailable/unknown transitions "
                   f"across {len(flappers)} entities")
    top = sorted(flappers.items(), key=lambda kv: -kv[1])[:8]
    if top:
        r.stats.append("most unavailable: " + ", ".join(f"{n} ×{c}" for n, c in top))
    try:
        for n in fetch_persistent_notifications(cfg.ha):
            r.state.append(f"notification: {n['title']}: {clean_line(n['message'], 160)}")
    except Exception as e:
        r.notes.append(f"persistent notifications unavailable: {e}")
    return r


def collect_unifi(cfg, w: Window) -> SourceResult:
    from lib.unifi import fetch_devices

    r = SourceResult("unifi")
    try:
        devices = fetch_devices(cfg.unifi, site=cfg.unifi.site)
    except Exception as e:
        r.error = str(e)
        return r
    now = time.time()
    for d in devices:
        up = int(d.uptime or 0)
        r.state.append(f"{d.name} ({d.model} v{d.version}): {'up' if d.state == 1 else f'DOWN state={d.state}'}"
                       + (f", up {fmt_duration(up)}" if up else ""))
        boot = now - up if up else (d.startup_timestamp or 0)
        if boot and w.start <= boot <= w.end:
            fw = ""
            if d.previous_firmware_version and d.previous_firmware_version != d.version:
                fw = f" — firmware {d.previous_firmware_version} → {d.version}"
            r.events.append(Event(ts=boot, source="unifi", where=d.name, sev="crit",
                                  what=f"device booted ({d.model}){fw}"))
        if d.state != 1:
            r.events.append(Event(ts=w.end, source="unifi", where=d.name, sev="crit",
                                  what=f"device not connected (state={d.state}, at collection time)"))
    r.notes.append("UniFi only reports each device's last boot; earlier reboots show up in syslog instead.")
    return r


def collect_uptimekuma(cfg, w: Window) -> SourceResult:
    from lib.uptimekuma import fetch_monitors, fetch_outages, status_label

    r = SourceResult("uptime-kuma")
    try:
        mons = fetch_monitors(cfg.uptimekuma)
        down = [m for m in mons if m.status != 1]
        r.state.append(f"{len(mons)} monitors, {len(down)} not up")
        for m in down:
            label, _ = status_label(m.status)
            r.state.append(f"{m.name}: {label} (24h uptime {m.uptime_24h * 100:.0f}%)")
    except Exception as e:
        r.error = f"monitors: {e}"
    try:
        outs = fetch_outages(cfg.uptimekuma, limit=500)
        if not outs:
            r.notes.append(
                "no outage history: Uptime Kuma only exposes heartbeats through a public status "
                f"page (slug '{cfg.uptimekuma.slug}' not found) or Prometheus. Add Kuma's /metrics as a "
                "Prometheus scrape job and blackbox reads monitor_status history automatically."
            )
        for o in outs:
            try:
                ts = datetime.fromisoformat(o.started_at.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if not (w.start <= ts <= w.end):
                continue
            end = None
            if o.ended_at != "ongoing":
                try:
                    end = datetime.fromisoformat(o.ended_at.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    end = None
            r.events.append(Event(ts=ts, end=end, source="uptime-kuma", where=o.monitor_name, sev="crit",
                                  what="monitor DOWN" + (f": {clean_line(o.error_msg, 120)}" if o.error_msg else "")))
    except Exception as e:
        r.error = (r.error + "; " if r.error else "") + f"outage history: {e}"
    return r


def collect_docker_state(cfg, w: Window, loki_hosts: set[str], all_containers: bool = False) -> SourceResult:
    """Current container state, plus window-bounded logs for environments whose
    containers are NOT shipped to Loki (Loki already covers the rest)."""
    from lib.portainer import fetch_container_logs, fetch_containers, fetch_environments

    r = SourceResult("docker")
    try:
        envs = fetch_environments(cfg.portainer)
    except Exception as e:
        r.error = str(e)
        return r
    since_start = max(0, w.collected_at - w.start)
    for env in envs:
        if env.status != 1:
            r.state.append(f"{env.name}: environment inactive")
            continue
        try:
            ctrs = fetch_containers(cfg.portainer, env.id, env.name, all_containers=True)
        except Exception as e:
            r.state.append(f"{env.name}: error {e}")
            continue
        flagged = [c for c in ctrs if c.needs_attention
                   or (w.is_live and c.started_within(int(since_start)))]
        running = sum(1 for c in ctrs if c.state == "running")
        r.state.append(f"{env.name}: {running}/{len(ctrs)} running" +
                       (" — " + "; ".join(f"{c.name} {c.state}{' ' + c.health if c.health else ''} ({c.status})"
                                          for c in flagged[:15]) if flagged else ""))
        covered = any(h and h.lower() in env.name.lower() for h in loki_hosts)
        if covered:
            continue
        targets = ctrs if all_containers else flagged
        rows = []
        for c in targets:
            text = fetch_container_logs(cfg.portainer, env.id, c.id, since_seconds=w.seconds,
                                        tail=300, until_ts=w.end)
            for line in text.splitlines():
                parts = line.split(" ", 1)
                if len(parts) == 2 and _ERRORISH.search(parts[1]) and not _INFOISH.search(parts[1]):
                    try:
                        ts = datetime.fromisoformat(parts[0][:26].rstrip("Z") + "+00:00").timestamp()
                    except ValueError:
                        ts = w.end
                    rows.append((ts, f"{env.name}/{c.name}", parts[1], "error"))
        if targets:
            ev, bg = clusters_to_events(cluster_lines(rows), "docker-log", w.seconds)
            r.events.extend(ev)
            r.background.extend(bg)
            r.notes.append(f"{env.name} is not in Loki: read logs of {len(targets)} container(s) via Portainer "
                           "(only containers that still exist).")
    r.notes.append("Container state is current, not incident-time. Restart history comes from Prometheus "
                   "(cAdvisor) and container logs from Loki. Docker's own event history is useless here: "
                   "it keeps 256 events and health checks fill that in about two minutes.")
    return r


def ssh_user_for(name: str, explicit: str | None, ssh_cfg) -> str | None:
    """Configured user, else the guest user from ssh.guest_users, else default."""
    return explicit or ssh_cfg.guest_user(name) or None


_LOGIN_REFUSED = re.compile(r"please login as the user|this account is currently not available", re.IGNORECASE)


async def collect_ssh(cfg, w: Window, loki_journal_hosts: set[str]) -> SourceResult:
    """journalctl over SSH, only for hosts whose logs Loki doesn't already have."""
    from lib.ssh import run_command

    r = SourceResult("ssh-journal")
    targets: list[tuple[str, str, str | None]] = []
    try:
        from proxmoxer import ProxmoxAPI
        px = ProxmoxAPI(cfg.proxmox.host, port=cfg.proxmox.port, user=cfg.proxmox.user,
                        token_name=cfg.proxmox.token_name, token_value=cfg.proxmox.token_value,
                        verify_ssl=cfg.proxmox.verify_ssl, timeout=10)
        for node in px.nodes.get():
            targets.append((node["node"], cfg.ssh.node_host(node["node"]), None))
    except Exception:
        pass
    for h in cfg.blackbox.ssh_hosts:
        targets.append((h.name, h.host, ssh_user_for(h.name, h.user, cfg.ssh)))

    covered = {h.lower() for h in loki_journal_hosts}
    todo = [t for t in targets if t[0].lower() not in covered]
    skipped = [t[0] for t in targets if t[0].lower() in covered]
    if skipped:
        r.stats.append("skipped (journal already in Loki): " + ", ".join(skipped))
    if not todo:
        return r

    cmd = (f"journalctl -p warning --since '@{int(w.start)}' --until '@{int(w.end)}' "
           f"--no-pager -q -o short-unix 2>/dev/null | tail -n 2000")

    async def one(name, host, user):
        res = await run_command(host, cmd, cfg.ssh, user=user)
        out = (res.stdout or "") + (res.stderr or "")
        if _LOGIN_REFUSED.search(out):
            return name, None, f"login refused for user {user or cfg.ssh.default_user!r}: {clean_line(out, 120)}"
        if not res.success and not res.stdout:
            return name, None, res.stderr or "command failed"
        return name, res.stdout, ""

    results = await asyncio.gather(*(one(*t) for t in todo))
    rows = []
    errs = []
    for name, text, err in results:
        if err:
            errs.append(f"{name}: {err}")
            continue
        for line in (text or "").splitlines():
            parts = line.split(" ", 1)
            try:
                ts = float(parts[0])
            except (ValueError, IndexError):
                continue
            rows.append((ts, name, parts[1] if len(parts) > 1 else "", ""))
    ev, bg = clusters_to_events(cluster_lines(rows), "journal", w.seconds)
    r.events.extend(ev)
    r.background.extend(bg)
    r.stats.append(f"read journals over SSH: {', '.join(n for n, _, e in results if not e) or 'none'}")
    if errs:
        r.error = "; ".join(errs)
    return r


def _loki_hosts(cfg, w: Window) -> tuple[set[str], set[str]]:
    """(hosts with journal/varlogs in Loki, hosts with docker logs in Loki)."""
    from lib.loki import count_by

    try:
        rows = count_by(cfg.loki, '{job=~"journal|varlogs|docker"}', w.seconds, by="host,job", now=w.end)
    except Exception:
        return set(), set()
    journal = {x["labels"].get("host", "") for x in rows if x["labels"].get("job") in ("journal", "varlogs")}
    docker = {x["labels"].get("host", "") for x in rows if x["labels"].get("job") == "docker"}
    return journal - {""}, docker - {""}


# ── Orchestration ─────────────────────────────────────────────────────────────

async def collect_all(cfg: Config, window: Window, all_containers: bool = False) -> BlackboxDump:
    """Collect every configured source for the window, in parallel."""
    dump = BlackboxDump(window=window)
    loop = asyncio.get_running_loop()

    def bg(fn, *args):
        return loop.run_in_executor(None, fn, *args)

    loki_journal, loki_docker = (await bg(_loki_hosts, cfg, window)) if cfg.loki else (set(), set())

    jobs: list[tuple[str, asyncio.Future]] = []
    if cfg.prometheus:
        jobs.append(("prometheus", bg(collect_prometheus, cfg, window)))
    if cfg.loki:
        jobs.append(("loki", bg(collect_loki, cfg, window)))
    jobs.append(("proxmox", bg(collect_proxmox, cfg, window)))
    if cfg.ha:
        jobs.append(("home-assistant", bg(collect_homeassistant, cfg, window)))
    if cfg.unifi:
        jobs.append(("unifi", bg(collect_unifi, cfg, window)))
    if cfg.uptimekuma:
        jobs.append(("uptime-kuma", bg(collect_uptimekuma, cfg, window)))
    if cfg.portainer:
        jobs.append(("docker", bg(collect_docker_state, cfg, window, loki_docker, all_containers)))
    jobs.append(("ssh-journal", asyncio.ensure_future(collect_ssh(cfg, window, loki_journal))))

    results = await asyncio.gather(*(f for _, f in jobs), return_exceptions=True)
    for (name, _), res in zip(jobs, results, strict=True):
        if isinstance(res, SourceResult):
            dump.sources.append(res)
        else:
            dump.sources.append(SourceResult(name, error=f"collector crashed: {res!r}"))
    return dump


# ── Hot spots ─────────────────────────────────────────────────────────────────

@dataclass
class HotSpot:
    start: float
    end: float
    crit: int
    warn: int
    sources: list[str]
    first: Event


def hot_spots(events: list[Event], w: Window, top: int = 5) -> list[HotSpot]:
    """Where in a long window to look first: time buckets with an unusual
    amount of crit/warn activity (crit counts 5x), adjacent busy buckets merged,
    ranked by score. Meant for "something broke, I don't know when"."""
    bucket = max(900.0, w.seconds / 96)
    scored = [e for e in events if e.sev in ("crit", "warn")]
    if not scored:
        return []
    n = int(math.ceil(w.seconds / bucket))
    score = [0] * n
    members: list[list[Event]] = [[] for _ in range(n)]
    for e in scored:
        i = min(n - 1, max(0, int((e.ts - w.start) // bucket)))
        score[i] += 5 if e.sev == "crit" else 1
        members[i].append(e)
    nonzero = sorted(v for v in score if v)
    threshold = max(5, nonzero[int(0.75 * (len(nonzero) - 1))]) if nonzero else 5
    spots: list[HotSpot] = []
    i = 0
    while i < n:
        if score[i] < threshold:
            i += 1
            continue
        j = i
        while j + 1 < n and score[j + 1] >= threshold:
            j += 1
        evs = sorted((e for k in range(i, j + 1) for e in members[k]), key=lambda e: (SEV_RANK[e.sev], e.ts))
        spots.append(HotSpot(
            start=w.start + i * bucket, end=min(w.end, w.start + (j + 1) * bucket),
            crit=sum(1 for e in evs if e.sev == "crit"), warn=sum(1 for e in evs if e.sev == "warn"),
            sources=sorted({e.source for e in evs}), first=evs[0],
        ))
        i = j + 1
    spots.sort(key=lambda s: -(5 * s.crit + s.warn))
    return spots[:top]


def zoom_command(spot: HotSpot, w: Window) -> str:
    """`atc blackbox` invocation that zooms in on a hot spot."""
    at = datetime.fromtimestamp(spot.end, w.tz).strftime("%Y-%m-%d %H:%M")
    hours = max(0.5, math.ceil((spot.end - spot.start + 1800) / 1800) / 2)
    zone = getattr(w.tz, "key", None)
    tz = f" --tz {zone}" if zone else ""
    return f'atc blackbox --at "{at}" --hours {hours:g}{tz}'


# ── Rendering ─────────────────────────────────────────────────────────────────

TIMELINE_CAP = 250


def _tz_label(w: Window) -> str:
    d = datetime.fromtimestamp(w.end, w.tz)
    name = getattr(w.tz, "key", None) or d.tzname() or "local"
    off = d.strftime("%z")
    return f"{name} (UTC{off[:3]}:{off[3:]})"


def _event_line(e: Event, w: Window) -> str:
    t = w.fmt(e.ts)
    if e.end and e.end - e.ts >= 1:
        t += f" → {w.fmt(e.end)}"
    rep = f"×{e.count} " if e.count > 1 and not e.what.startswith(f"{e.count} ") else ""
    return f"- `{t}` **{e.sev.upper()}** {e.source} · {e.where} · {rep}{e.what}"


def select_timeline(events: list[Event], cap: int = TIMELINE_CAP) -> tuple[list[Event], int]:
    """Keep everything if it fits; otherwise drop info first, then the
    lowest-severity / smallest clusters. Returned in time order."""
    if len(events) <= cap:
        return events, 0
    ranked = sorted(events, key=lambda e: (SEV_RANK.get(e.sev, 9), -e.count))
    kept = sorted(ranked[:cap], key=lambda e: e.ts)
    return kept, len(events) - cap


def render_markdown(dump: BlackboxDump) -> str:
    w = dump.window
    events = dump.all_events()
    crit = [e for e in events if e.sev == "crit"]
    warn = [e for e in events if e.sev == "warn"]
    L: list[str] = []
    L.append(f"# atc blackbox — {w.fmt(w.start, True)} → {w.fmt(w.end, True)} "
             f"{datetime.fromtimestamp(w.end, w.tz).year}")
    L.append("")
    L.append(f"- Window: {fmt_duration(w.seconds)} — {w.iso(w.start)} → {w.iso(w.end)}")
    if w.anchor is not None:
        L.append(f"- Incident time (--at): {w.iso(w.anchor)}")
    L.append(f"- Collected: {w.iso(w.collected_at)}"
             + ("" if w.is_live else f" ({fmt_duration(w.collected_at - w.end)} after the window)"))
    L.append(f"- Times are {_tz_label(w)}. Severity: CRIT = outage signal, WARN = worth a look, INFO = context.")
    L.append("")

    L.append("## Verdict")
    L.append("")
    if not crit and not warn:
        L.append("- No critical or warning events in this window.")
    else:
        L.append(f"- {len(crit)} critical, {len(warn)} warning event(s) "
                 f"across {len({e.source for e in crit + warn})} source(s).")
        # longest outages first, so a 6-hour silence isn't crowded out by short blips
        top = sorted(crit, key=lambda e: -((e.end or e.ts) - e.ts))[:8]
        for e in sorted(top, key=lambda e: e.ts):
            L.append(f"  {_event_line(e, w)[2:]}")
        if len(crit) > 8:
            L.append(f"  - … {len(crit) - 8} more critical event(s) in the timeline.")
    failed = [s for s in dump.sources if s.error]
    if failed:
        L.append(f"- Incomplete: {', '.join(s.name for s in failed)} had collection errors (see the end).")
    L.append("")

    spots = hot_spots(events, w) if w.seconds > 4 * 3600 else []
    if spots:
        L.append("## Hot spots (busiest stretches, start here)")
        L.append("")
        for n_, sp in enumerate(spots, 1):
            L.append(f"{n_}. `{w.fmt(sp.start)} → {w.fmt(sp.end)}` {sp.crit} CRIT, {sp.warn} WARN "
                     f"({', '.join(sp.sources)})")
            L.append(f"   - worst: {sp.first.where} · {sp.first.what[:160]}")
            L.append(f"   - zoom in: `{zoom_command(sp, w)}`")
        L.append("")

    L.append("## Timeline")
    L.append("")
    shown, dropped = select_timeline(events)
    if not shown:
        L.append("- (nothing recorded)")
    for e in shown:
        L.append(_event_line(e, w))
        if e.detail:
            L.append(f"  - {e.detail}")
    if dropped:
        L.append(f"- … {dropped} lower-severity event(s) not shown; all of them are in `-o json`.")
    L.append("")

    bgs = dump.all_background()
    if bgs:
        L.append("## Background (repeats steadily through the whole window, probably not the trigger)")
        L.append("")
        for e in bgs[:40]:
            span = fmt_duration((e.end or e.ts) - e.ts)
            every = fmt_duration(((e.end or e.ts) - e.ts) / max(1, e.count - 1)) if e.count > 1 else "-"
            L.append(f"- ×{e.count} over {span} (about every {every}) {e.source} · {e.where} · {e.what}")
        if len(bgs) > 40:
            L.append(f"- … {len(bgs) - 40} more in `-o json`.")
        L.append("")

    L.append("## Sources")
    L.append("")
    for s in dump.sources:
        L.append(f"### {s.name}")
        n_ev = len(s.events)
        L.append(f"- {n_ev} event(s) in the timeline" + (f", {len(s.background)} background" if s.background else ""))
        for line in s.stats:
            L.append(f"- {line}")
        for line in s.notes:
            L.append(f"- note: {line}")
        if s.state:
            L.append("- now (collection time, not incident time):")
            for line in s.state:
                L.append(f"  - {line}")
        if s.error:
            L.append(f"- ERROR: {s.error}")
        L.append("")

    if failed:
        L.append("## Collection problems")
        L.append("")
        for s in failed:
            L.append(f"- {s.name}: {s.error}")
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def to_json(dump: BlackboxDump) -> dict:
    w = dump.window

    def ev(e: Event) -> dict:
        d = asdict(e)
        d["ts"] = w.iso(e.ts)
        d["end"] = w.iso(e.end) if e.end else None
        return d

    events = dump.all_events()
    return {
        "window": {
            "start": w.iso(w.start), "end": w.iso(w.end),
            "anchor": w.iso(w.anchor) if w.anchor is not None else None,
            "collected_at": w.iso(w.collected_at), "timezone": _tz_label(w),
            "seconds": w.seconds,
        },
        "verdict": {
            "crit": sum(1 for e in events if e.sev == "crit"),
            "warn": sum(1 for e in events if e.sev == "warn"),
            "info": sum(1 for e in events if e.sev == "info"),
            "sources_with_errors": [s.name for s in dump.sources if s.error],
        },
        "hot_spots": [
            {"start": w.iso(sp.start), "end": w.iso(sp.end), "crit": sp.crit, "warn": sp.warn,
             "sources": sp.sources, "worst": ev(sp.first), "zoom": zoom_command(sp, w)}
            for sp in hot_spots(events, w)
        ],
        "events": [ev(e) for e in events],
        "background": [ev(e) for e in dump.all_background()],
        "sources": [
            {"name": s.name, "stats": s.stats, "notes": s.notes, "state": s.state,
             "error": s.error, "events": len(s.events), "background": len(s.background)}
            for s in dump.sources
        ],
    }
