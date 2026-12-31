"""Beszel hub API client — system health metrics.

Beszel is built on PocketBase. Auth uses a Bearer token. Preferred: a static
API key (hub 0.22+ Settings > API Keys, or a PocketBase "Impersonate" token on
older hubs). Deprecated fallback: email+password, logged in on every call.
A bad, expired or revoked token gets no 401 on the list endpoints — the hub
just returns 0 systems — so an empty systems list is treated as an error.

Two collections are read:

GET /api/collections/systems/records — one record per system. Its `info`
object carries the headline numbers (keys as of agent 0.21):
  cpu   – CPU usage %
  mp    – memory used %
  dp    – disk used %
  u     – uptime seconds
  bb    – network bytes/s, sent + received combined (no split)
  la    – load average [1, 5, 15]
  dt    – dashboard temperature (°C) — NOT disk total
  v     – agent version string
  t, ct – thread count, connection type
Added in agent 0.22 (absent from older agents — read as unknown, never zero):
  pu    – package updates [installable, security, phased] (security omitted
          when unknown, phased only for apt when > 0; installable excludes phased)
  ip    – root filesystem inode used %
  sv    – systemd services [total, failed]
  cn    – containers [running, with issues]
  ls    – last seen (unix seconds)

fetch_health() also reads the 0.22 per-item collections, one request each:
containers (failing health checks + crashed), systemd_services (failed units,
inactive timers), smart_devices (FAILED/WARNING, incl. Linux MD RAID) and
zfs_pools (health, scrub, vdev errors).

GET /api/collections/system_stats/records — time series. The newest
type="1m" record per system has the detail (`stats` keys as of agent 0.21):
  m, mu, mb – memory total / used / buff+cache (GiB)
  s, su     – swap total / used (GiB); absent when there is no swap
  d, du     – disk total / used (GiB)
  b         – network [sent, recv] bytes/s, summed over EVERY interface
  ni        – {iface: [sent/s, recv/s, total_sent, total_recv]}
  dio       – disk I/O [read, write] bytes/s
Agents before 0.13 reported network and disk I/O as ns/nr and dr/dw in MB/s.

`b` double counts on hosts with bonds/bridges/tunnels (a bond and its member
NICs are all listed), so network rates prefer the sum of physical NICs from
`ni` and only fall back to `b`.
"""
from __future__ import annotations

import asyncio
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from config import BeszelConfig

_GIB = 1024 ** 3
_MIB = 1024 ** 2
# Physical NICs: enp3s0/eno1/eth0/wlan0/wlp2s0/wwan0. Excludes bonds, bridges,
# OVS, veth, docker, tailscale and tun, which repeat traffic already counted.
_PHYS_NIC = re.compile(r"^(en|eth|wl|ww)")
# How far back to look for the newest 1-minute stats record.
_STATS_WINDOW = timedelta(minutes=3)


_EMPTY_SYSTEMS_ERROR = (
    "hub returned 0 systems — API key invalid, expired or revoked, "
    "or the key's user isn't added to any system"
)
_login_warned = False


def _warn_login_deprecated() -> None:
    """One stderr line per process. Never stdout — `-o json` output must stay clean."""
    global _login_warned
    if _login_warned:
        return
    _login_warned = True
    print(
        "beszel: email/password auth is deprecated — switch to an API key; "
        "see `atc config validate`",
        file=sys.stderr,
    )


async def _resolve_token(cfg: BeszelConfig, client: httpx.AsyncClient) -> str:
    """Get a bearer token for this call.

    The static api_key wins whenever it is set: no login request is made.
    Without one, falls back to the deprecated email+password login
    (PocketBase auth-with-password, a fresh token per call).
    """
    if cfg.auth_mode == "api_key":
        return cfg.api_key
    _warn_login_deprecated()
    resp = await client.post(
        f"{cfg.base_url}/api/collections/users/auth-with-password",
        json={"identity": cfg.email, "password": cfg.password},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["token"]


@dataclass
class BeszelSystem:
    name: str
    host: str
    status: str              # "up", "down", "paused", "pending"
    cpu_percent: float = 0.0
    mem_percent: float = 0.0
    disk_percent: float = 0.0
    uptime_seconds: int = 0  # from info.u
    # Absolute sizes and rates below are None when the agent didn't report
    # them — never read None as zero.
    # Memory absolute (MiB)
    mem_used_mib: float | None = None
    mem_total_mib: float | None = None
    swap_used_mib: float | None = None
    swap_total_mib: float | None = None
    # Disk absolute (bytes)
    disk_used_bytes: int | None = None
    disk_total_bytes: int | None = None
    # Network rates (bytes/s)
    net_sent_bps: float | None = None
    net_recv_bps: float | None = None
    # Disk I/O rates (bytes/s)
    disk_read_bps: float | None = None
    disk_write_bps: float | None = None
    error: str = ""
    raw_info: dict = field(default_factory=dict)
    raw_stats: dict = field(default_factory=dict)
    # Agent 0.22+ fields; None = the agent didn't report it.
    id: str = ""
    agent_version: str = ""
    pending_updates: int | None = None     # installable, phased excluded
    security_updates: int | None = None
    inode_percent: float | None = None
    last_seen: int | None = None           # unix seconds

    @property
    def online(self) -> bool:
        return self.status == "up"


@dataclass
class BeszelContainerIssue:
    """A container whose health check fails, or that stopped with an error."""
    system_id: str
    name: str
    stack: str
    status: str
    crashed: bool   # False = running but unhealthy


@dataclass
class BeszelServiceIssue:
    """A failed systemd unit, or a timer that is inactive (won't fire)."""
    system_id: str
    name: str
    state: str      # "failed" | "inactive"


@dataclass
class BeszelDiskIssue:
    """A disk/array (SMART, incl. Linux MD RAID) or ZFS pool with a problem."""
    system_id: str
    kind: str       # "disk" | "pool"
    name: str
    detail: str
    severity: str   # "CRIT" | "WARN"


@dataclass
class BeszelHealth:
    systems: list[BeszelSystem]
    containers: list[BeszelContainerIssue] = field(default_factory=list)
    services: list[BeszelServiceIssue] = field(default_factory=list)
    disks: list[BeszelDiskIssue] = field(default_factory=list)
    # collection -> error, for optional reads that failed (older hub = 404)
    unreadable: dict[str, str] = field(default_factory=dict)


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pair(v) -> tuple[float, float] | None:
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        a, b = _num(v[0]), _num(v[1])
        if a is not None and b is not None:
            return a, b
    return None


def _net_rates(stats: dict) -> tuple[float, float] | None:
    """(sent, recv) bytes/s: physical NICs from `ni`, else `b`, else legacy ns/nr."""
    ni = stats.get("ni")
    if isinstance(ni, dict):
        phys = [_pair(v) for k, v in ni.items() if _PHYS_NIC.match(k)]
        phys = [p for p in phys if p is not None]
        if phys:
            return sum(p[0] for p in phys), sum(p[1] for p in phys)
    b = _pair(stats.get("b"))
    if b is not None:
        return b
    ns, nr = _num(stats.get("ns")), _num(stats.get("nr"))
    if ns is not None and nr is not None:
        return ns * _MIB, nr * _MIB
    return None


def _disk_rates(stats: dict) -> tuple[float, float] | None:
    """(read, write) bytes/s from `dio`, else legacy dr/dw (MB/s)."""
    dio = _pair(stats.get("dio"))
    if dio is not None:
        return dio
    dr, dw = _num(stats.get("dr")), _num(stats.get("dw"))
    if dr is not None and dw is not None:
        return dr * _MIB, dw * _MIB
    return None


def _gib_to_mib(v) -> float | None:
    n = _num(v)
    return n * 1024 if n is not None else None


def _gib_to_bytes(v) -> int | None:
    n = _num(v)
    return int(n * _GIB) if n is not None else None


def parse_system(item: dict, stats: dict | None = None) -> BeszelSystem:
    """Build a BeszelSystem from a systems record plus its newest 1m stats."""
    info: dict = item.get("info") or {}
    stats = stats or {}
    net = _net_rates(stats)
    dio = _disk_rates(stats)
    return BeszelSystem(
        name=item.get("name") or item.get("host", "?"),
        host=item.get("host", ""),
        status=item.get("status", "down"),
        cpu_percent=float(info.get("cpu", 0.0)),
        mem_percent=float(info.get("mp", 0.0)),
        disk_percent=float(info.get("dp", 0.0)),
        uptime_seconds=int(info.get("u", 0)),
        mem_used_mib=_gib_to_mib(stats.get("mu")),
        mem_total_mib=_gib_to_mib(stats.get("m")),
        swap_used_mib=_gib_to_mib(stats.get("su")),
        swap_total_mib=_gib_to_mib(stats.get("s")),
        disk_used_bytes=_gib_to_bytes(stats.get("du")),
        disk_total_bytes=_gib_to_bytes(stats.get("d")),
        net_sent_bps=net[0] if net else None,
        net_recv_bps=net[1] if net else None,
        disk_read_bps=dio[0] if dio else None,
        disk_write_bps=dio[1] if dio else None,
        raw_info=info,
        raw_stats=stats,
        id=item.get("id", ""),
        agent_version=str(info.get("v") or ""),
        pending_updates=_list_int(info.get("pu"), 0),
        security_updates=_list_int(info.get("pu"), 1),
        inode_percent=_num(info.get("ip")) if info.get("ip") else None,
        last_seen=int(info["ls"]) if _num(info.get("ls")) else None,
    )


def _list_int(v, i: int) -> int | None:
    if isinstance(v, list) and len(v) > i and _num(v[i]) is not None:
        return int(v[i])
    return None


_CRASHED_EXIT = re.compile(r"^Exited \((\d+)\)")


def is_crashed_status(status: str) -> bool:
    """Beszel's own rule (container.IsCrashedStatus): restarting, dead, or
    exited with a code other than 0 (clean) / 143 (SIGTERM from docker stop)."""
    s = (status or "").strip()
    if s.startswith(("Restarting", "Dead")):
        return True
    m = _CRASHED_EXIT.match(s)
    return bool(m) and m.group(1) not in ("0", "143")


# Server-side prefilters (PocketBase); Python re-checks the exact rule.
_CONTAINER_FILTER = "health=3 || status~'Exited (' || status~'Restarting' || status~'Dead'"
_SERVICE_FILTER = "state=2 || (name~'.timer' && state=1)"
_SMART_FILTER = "state='FAILED' || state='WARNING'"
_POOL_OK = "ONLINE"


def parse_containers(items: list[dict]) -> list[BeszelContainerIssue]:
    out = []
    for it in items:
        status = it.get("status") or ""
        unhealthy = _num(it.get("health")) == 3
        crashed = not unhealthy and is_crashed_status(status)
        if unhealthy or crashed:
            out.append(BeszelContainerIssue(
                it.get("system", ""), it.get("name", "?"), it.get("stack") or "", status, crashed))
    return out


def parse_services(items: list[dict]) -> list[BeszelServiceIssue]:
    out = []
    for it in items:
        name, state = it.get("name", "?"), _num(it.get("state"))
        if state == 2:
            out.append(BeszelServiceIssue(it.get("system", ""), name, "failed"))
        elif state == 1 and name.endswith(".timer"):
            out.append(BeszelServiceIssue(it.get("system", ""), name, "inactive"))
    return out


def parse_smart(items: list[dict]) -> list[BeszelDiskIssue]:
    out = []
    for it in items:
        state = (it.get("state") or "").upper()
        if state not in ("FAILED", "WARNING"):
            continue
        attrs = {a.get("n"): a.get("rs") for a in it.get("attributes") or [] if isinstance(a, dict)}
        detail = f"{it.get('model') or it.get('type') or 'disk'} {state}"
        sync = attrs.get("SyncAction")
        if sync and sync not in ("idle", "none"):
            detail += f" ({sync})"
        out.append(BeszelDiskIssue(it.get("system", ""), "disk", it.get("name", "?"), detail,
                                   "CRIT" if state == "FAILED" else "WARN"))
    return out


def parse_pools(items: list[dict]) -> list[BeszelDiskIssue]:
    out = []
    for it in items:
        sid = it.get("system", "")
        name = it.get("name") or it.get("display_name") or "?"
        health = (it.get("health") or "").upper()
        if health and health != _POOL_OK:
            out.append(BeszelDiskIssue(sid, "pool", name, f"pool {health}", "CRIT"))
        scrub = it.get("scrub") or {}
        if (_num(scrub.get("errors")) or 0) > 0:
            out.append(BeszelDiskIssue(sid, "pool", name,
                                       f"scrub found {int(scrub['errors'])} error(s)", "WARN"))
        errs = sum(int(_num(v.get(k)) or 0) for v in it.get("vdevs") or [] if isinstance(v, dict)
                   for k in ("readErrs", "writeErrs", "checksumErrs"))
        if errs:
            out.append(BeszelDiskIssue(sid, "pool", name, f"{errs} vdev read/write/checksum error(s)", "WARN"))
    return out


async def _fetch_latest_stats(
    cfg: BeszelConfig, client: httpx.AsyncClient, headers: dict,
) -> dict[str, dict]:
    """Newest type="1m" stats per system id. Empty on any failure — the
    systems list still renders, just without rates/sizes."""
    since = (datetime.now(UTC) - _STATS_WINDOW).strftime("%Y-%m-%d %H:%M:%S")
    try:
        resp = await client.get(
            f"{cfg.base_url}/api/collections/system_stats/records",
            headers=headers,
            params={
                "perPage": 500,
                "filter": f'type="1m" && created>="{since}"',
                "sort": "-created",
                "fields": "system,stats,created",
            },
            timeout=10,
        )
        resp.raise_for_status()
    except Exception:
        return {}
    latest: dict[str, dict] = {}
    for rec in resp.json().get("items", []):
        sid = rec.get("system")
        if sid and sid not in latest:   # sorted newest first
            latest[sid] = rec.get("stats") or {}
    return latest


async def _read_systems(cfg: BeszelConfig, client: httpx.AsyncClient, headers: dict) -> list[BeszelSystem]:
    resp = await client.get(
        f"{cfg.base_url}/api/collections/systems/records",
        headers=headers,
        params={"perPage": 500},
        timeout=10,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("items"):
        raise RuntimeError(_EMPTY_SYSTEMS_ERROR)
    stats_by_id = await _fetch_latest_stats(cfg, client, headers)
    systems = [
        parse_system(item, stats_by_id.get(item.get("id", "")))
        for item in data.get("items", [])
    ]
    return sorted(systems, key=lambda s: s.name)


async def fetch_systems(cfg: BeszelConfig) -> list[BeszelSystem]:
    """Fetch all systems from the Beszel hub API."""
    try:
        async with httpx.AsyncClient(verify=cfg.verify_ssl) as client:
            token = await _resolve_token(cfg, client)
            return await _read_systems(cfg, client, {"Authorization": f"Bearer {token}"})
    except Exception as e:
        return [BeszelSystem(name="beszel", host=cfg.host, status="down", error=str(e))]


async def _read_collection(
    cfg: BeszelConfig, client: httpx.AsyncClient, headers: dict, name: str, filt: str | None,
) -> list[dict]:
    params: dict = {"perPage": 500, "skipTotal": 1}
    if filt:
        params["filter"] = filt
    resp = await client.get(f"{cfg.base_url}/api/collections/{name}/records",
                            headers=headers, params=params, timeout=10)
    resp.raise_for_status()
    return resp.json().get("items", [])


async def fetch_health(cfg: BeszelConfig) -> BeszelHealth:
    """Systems plus the 0.22 per-item findings (containers, systemd, SMART/RAID,
    ZFS pools). Raises when the systems list itself can't be read; an optional
    collection that fails (e.g. 404 on a pre-0.22 hub) lands in `unreadable`."""
    async with httpx.AsyncClient(verify=cfg.verify_ssl) as client:
        token = await _resolve_token(cfg, client)
        headers = {"Authorization": f"Bearer {token}"}
        systems = await _read_systems(cfg, client, headers)
        reads = {
            "containers": (_CONTAINER_FILTER, parse_containers),
            "systemd_services": (_SERVICE_FILTER, parse_services),
            "smart_devices": (_SMART_FILTER, parse_smart),
            "zfs_pools": (None, parse_pools),
        }
        results = await asyncio.gather(
            *(_read_collection(cfg, client, headers, n, f) for n, (f, _) in reads.items()),
            return_exceptions=True,
        )
    health = BeszelHealth(systems=systems)
    for (name, (_, parse)), res in zip(reads.items(), results, strict=True):
        if isinstance(res, BaseException):
            health.unreadable[name] = str(res) or type(res).__name__
            continue
        parsed = parse(res)
        if name == "containers":
            health.containers = parsed
        elif name == "systemd_services":
            health.services = parsed
        else:
            health.disks.extend(parsed)
    return health


async def fetch_raw_info(cfg: BeszelConfig) -> list[dict]:
    """Return the raw `info` dict per system — use this to discover available fields."""
    try:
        async with httpx.AsyncClient(verify=cfg.verify_ssl) as client:
            token = await _resolve_token(cfg, client)
            resp = await client.get(
                f"{cfg.base_url}/api/collections/systems/records",
                headers={"Authorization": f"Bearer {token}"},
                params={"perPage": 500},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            if not data.get("items"):
                return [{"error": _EMPTY_SYSTEMS_ERROR}]
            return [
                {"name": item.get("name", "?"), "info": item.get("info") or {}}
                for item in data.get("items", [])
            ]
    except Exception as e:
        return [{"error": str(e)}]
