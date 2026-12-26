"""Beszel hub API client — system health metrics.

Beszel is built on PocketBase. Auth uses a Bearer token (API key).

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
  t, ct, sv, pu – thread count, connection type, services, pending updates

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

import re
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


async def _resolve_token(cfg: BeszelConfig, client: httpx.AsyncClient) -> str:
    """Get a bearer token for this call.

    Prefers minting a fresh one via PocketBase's auth-with-password using
    stored email+password — this never expires because a new token is
    obtained on every single call, so there's nothing sitting around to go
    stale. Falls back to the legacy static api_key (a pre-generated JWT that
    WILL eventually expire) only if no login creds are configured.
    """
    if cfg.has_login:
        resp = await client.post(
            f"{cfg.base_url}/api/collections/users/auth-with-password",
            json={"identity": cfg.email, "password": cfg.password},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()["token"]
    return cfg.api_key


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

    @property
    def online(self) -> bool:
        return self.status == "up"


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
    )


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


async def fetch_systems(cfg: BeszelConfig) -> list[BeszelSystem]:
    """Fetch all systems from the Beszel hub API."""
    try:
        async with httpx.AsyncClient(verify=cfg.verify_ssl) as client:
            token = await _resolve_token(cfg, client)
            headers = {"Authorization": f"Bearer {token}"}
            resp = await client.get(
                f"{cfg.base_url}/api/collections/systems/records",
                headers=headers,
                params={"perPage": 500},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            stats_by_id = await _fetch_latest_stats(cfg, client, headers)

            systems = [
                parse_system(item, stats_by_id.get(item.get("id", "")))
                for item in data.get("items", [])
            ]
            return sorted(systems, key=lambda s: s.name)

    except Exception as e:
        return [BeszelSystem(name="beszel", host=cfg.host, status="down", error=str(e))]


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
            return [
                {"name": item.get("name", "?"), "info": item.get("info") or {}}
                for item in data.get("items", [])
            ]
    except Exception as e:
        return [{"error": str(e)}]
