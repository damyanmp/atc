"""UniFi Network API client.

Supports two auth modes:
  - API key  (UniFi Network Application 8.x+, recommended)
    Generate: Network UI → Settings → Control Plane → Integrations → Create API Key
    Set  `api_key: keychain:unifi-api-key`  in config.yaml.

  - Username / password  (legacy — all controller versions)
    Set  `username`  and  `password: keychain:unifi-password`  in config.yaml.

UDM / UniFi OS devices expose the Network API under the  /proxy/network/  prefix.
Older standalone controllers use direct  /api/  paths.
Set  `udm: true`  (default) or  `udm: false`  in config.yaml accordingly.

Two API generations are supported:
  - Legacy  /proxy/network/api/s/{site}/rest/  — Network <8.x, returns {"data": [...]}
  - Integration  /proxy/network/integration/v1/sites/{siteId}/  — Network 8.x+, zone-based
    firewall model.  Use fetch_sites_v1() to resolve the siteId UUID first.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
import time
from pathlib import Path

import httpx

from config import UniFiConfig

# ── Errors ────────────────────────────────────────────────────────────────────


class UniFiError(RuntimeError):
    """A failed controller request. Subclasses RuntimeError so existing
    `except RuntimeError` callers keep working. `hint` is a short, human
    next-step line (may be empty); `status` is the HTTP code (None for
    transport errors)."""

    def __init__(self, message: str, *, status: int | None = None, hint: str = ""):
        super().__init__(message)
        self.status = status
        self.hint = hint


_STATUS_HINTS = {
    401: "Auth rejected: check the UniFi api_key / username+password in config.yaml.",
    403: "Auth accepted but not allowed: the API key/user lacks permission for this endpoint.",
    404: "Endpoint not found: check `site` and `udm` in config.yaml, or the Network app version.",
    502: "UniFi OS is up but the Network application behind it isn't answering "
         "(hung, restarting or updating). Restart Network or reboot the console.",
    503: "Network application is starting or unavailable. Retry in a minute.",
    504: "Network application timed out answering UniFi OS. It's likely overloaded or hung.",
}


def _error_detail(r: httpx.Response, limit: int) -> str:
    """Pull a readable message out of an error body (JSON `error.message` /
    `meta.msg` / `message`), falling back to the truncated raw text."""
    try:
        body = r.json()
    except ValueError:
        return r.text[:limit].strip()
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        meta = body.get("meta")
        if isinstance(meta, dict) and meta.get("msg"):
            return str(meta["msg"])
        if body.get("message"):
            return str(body["message"])
    return r.text[:limit].strip()


def _http_error(label: str, method: str, path: str, r: httpx.Response, limit: int = 200) -> UniFiError:
    detail = _error_detail(r, limit)
    msg = f"{label} {method} {path} HTTP {r.status_code}"
    if detail:
        msg += f": {detail}"
    return UniFiError(msg, status=r.status_code, hint=_STATUS_HINTS.get(r.status_code, ""))


# ── Internal helpers ──────────────────────────────────────────────────────────

def _api_prefix(cfg: UniFiConfig) -> str:
    return "/proxy/network" if cfg.udm else ""


def _client(cfg: UniFiConfig) -> httpx.Client:
    return httpx.Client(verify=cfg.verify_ssl, timeout=15)


def _auth_headers(cfg: UniFiConfig) -> dict:
    if cfg.api_key:
        return {"X-API-KEY": cfg.api_key}
    return {}


def _login(client: httpx.Client, cfg: UniFiConfig) -> None:
    """Perform cookie-based login for username/password auth."""
    path = "/api/auth/login" if cfg.udm else "/api/login"
    r = client.post(f"{cfg.base_url}{path}", json={"username": cfg.username, "password": cfg.password})
    if not r.is_success:
        raise _http_error("UniFi login", "POST", path, r)


def _get(cfg: UniFiConfig, path: str) -> dict:
    """GET a legacy UniFi API path.  Returns the parsed JSON (dict or list)."""
    url = f"{cfg.base_url}{_api_prefix(cfg)}{path}"
    if cfg.api_key:
        with _client(cfg) as client:
            r = client.get(url, headers=_auth_headers(cfg))
            if not r.is_success:
                raise _http_error("UniFi", "GET", path, r)
            return r.json()
    else:
        with _client(cfg) as client:
            _login(client, cfg)
            r = client.get(url)
            if not r.is_success:
                raise _http_error("UniFi", "GET", path, r)
            return r.json()


def _get_v1(cfg: UniFiConfig, path: str):
    """GET an integration v1 API path, auto-paginating list endpoints.

    Base: /proxy/network/integration/v1{path}
    List endpoints return {"offset", "limit", "count", "totalCount", "data": [...]}.
    This transparently pages through offset until all totalCount items are fetched
    and returns the dict with a fully-populated "data" list. Non-paginated responses
    (single-resource GETs, or a bare list) are returned as-is.
    """
    base = f"{cfg.base_url}/proxy/network/integration/v1" if cfg.udm else f"{cfg.base_url}/integration/v1"

    def _one_page(offset: int):
        sep = "&" if "?" in path else "?"
        url = f"{base}{path}{sep}offset={offset}" if offset else f"{base}{path}"
        with _client(cfg) as client:
            r = client.get(url, headers=_auth_headers(cfg))
            if not r.is_success:
                raise _http_error("UniFi v1", "GET", path, r)
            return r.json()

    result = _one_page(0)
    if isinstance(result, dict) and "totalCount" in result and "data" in result:
        all_data = list(result["data"])
        while len(all_data) < result["totalCount"]:
            page = _one_page(len(all_data))
            page_data = page.get("data", [])
            if not page_data:
                break
            all_data.extend(page_data)
        result["data"] = all_data
        result["count"] = len(all_data)
    return result


# ── Write guard ───────────────────────────────────────────────────────────────
#
# Every helper that mutates controller state (PUT/POST/DELETE) is dry-run by
# default: it builds a UniFiWritePlan describing the exact request it would
# send and returns that instead of sending anything.  Sending requires the
# caller to pass dry_run=False explicitly (or hand a plan to
# execute_write_plan()).  This makes an accidental firewall/port-forward
# change impossible from a careless call site.

@dataclass(frozen=True)
class UniFiWritePlan:
    """A fully-resolved write request that has NOT been sent."""
    method: str
    api: str            # "v1" (integration API) or "legacy"
    path: str           # API path relative to the api's base
    url: str            # absolute URL the request would hit
    body: dict | None = None

    def describe(self) -> str:
        """Human-readable preview: method, endpoint and JSON body."""
        lines = [f"{self.method} {self.url}"]
        if self.body is not None:
            lines.append(json.dumps(self.body, indent=2, sort_keys=True, default=str))
        return "\n".join(lines)

    def as_dict(self) -> dict:
        return {"method": self.method, "api": self.api, "path": self.path,
                "url": self.url, "body": self.body}


def _v1_base(cfg: UniFiConfig) -> str:
    return f"{cfg.base_url}/proxy/network/integration/v1" if cfg.udm else f"{cfg.base_url}/integration/v1"


def _plan_v1(cfg: UniFiConfig, method: str, path: str, json_body: dict | None = None) -> UniFiWritePlan:
    return UniFiWritePlan(method=method.upper(), api="v1", path=path,
                          url=f"{_v1_base(cfg)}{path}", body=json_body)


def _plan_legacy(cfg: UniFiConfig, method: str, path: str, json_body: dict | None = None) -> UniFiWritePlan:
    return UniFiWritePlan(method=method.upper(), api="legacy", path=path,
                          url=f"{cfg.base_url}{_api_prefix(cfg)}{path}", body=json_body)


def execute_write_plan(cfg: UniFiConfig, plan: UniFiWritePlan):
    """Send a previously-built UniFiWritePlan. This is the only code path that
    issues a mutating request to the controller."""
    if plan.api not in ("v1", "legacy"):
        raise ValueError(f"Unknown UniFi API kind: {plan.api!r}")
    with _client(cfg) as client:
        if plan.api == "legacy" and not cfg.api_key:
            _login(client, cfg)
        r = client.request(plan.method, plan.url, headers=_auth_headers(cfg), json=plan.body)
        if not r.is_success:
            label = "UniFi v1" if plan.api == "v1" else "UniFi"
            raise _http_error(label, plan.method, plan.path, r, limit=300)
        return r.json() if r.text else None


def _write_v1(cfg: UniFiConfig, method: str, path: str, json_body: dict | None = None,
              *, dry_run: bool = True):
    """PUT/POST/DELETE against the integration v1 API. Requires api_key auth.

    dry_run=True (default) returns the UniFiWritePlan without sending.
    """
    plan = _plan_v1(cfg, method, path, json_body)
    if dry_run:
        return plan
    return execute_write_plan(cfg, plan)


def _write_legacy(cfg: UniFiConfig, method: str, path: str, json_body: dict | None = None,
                  *, dry_run: bool = True):
    """PUT/POST/DELETE against a legacy UniFi API path (cookie or api_key auth).

    dry_run=True (default) returns the UniFiWritePlan without logging in or sending.
    """
    plan = _plan_legacy(cfg, method, path, json_body)
    if dry_run:
        return plan
    return execute_write_plan(cfg, plan)


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class UniFiFirewallRule:
    id: str
    name: str
    enabled: bool
    ruleset: str        # e.g. "WAN_IN", "LAN_IN", "GUEST_IN", "LAN_LOCAL", etc.
    rule_index: int
    action: str         # "accept", "drop", "reject"
    protocol: str       # "all", "tcp", "udp", "tcp_udp", "icmp"
    src_firewallgroup_ids: list[str]
    dst_firewallgroup_ids: list[str]
    src_address: str    # single IP or CIDR, empty if using groups
    dst_address: str
    src_net_id: str     # network ID for source, empty if not set
    dst_net_id: str
    icmp_typename: str
    logging: bool
    state_new: bool
    state_established: bool
    state_invalid: bool
    state_related: bool
    ipsec: str          # "match-ipsec", "match-none", "" (any)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def direction_label(self) -> str:
        """Human-readable direction from the ruleset name."""
        mapping = {
            "WAN_IN": "WAN → LAN",
            "WAN_OUT": "LAN → WAN",
            "WAN_LOCAL": "WAN → Router",
            "LAN_IN": "LAN → LAN",
            "LAN_OUT": "LAN → Egress",
            "LAN_LOCAL": "LAN → Router",
            "GUEST_IN": "Guest → LAN",
            "GUEST_OUT": "LAN → Guest",
            "GUEST_LOCAL": "Guest → Router",
        }
        return mapping.get(self.ruleset, self.ruleset)

    @property
    def state_flags(self) -> str:
        """Comma-separated list of tracked state flags."""
        flags = []
        if self.state_new:
            flags.append("new")
        if self.state_established:
            flags.append("established")
        if self.state_related:
            flags.append("related")
        if self.state_invalid:
            flags.append("invalid")
        return ",".join(flags) if flags else "any"


@dataclass
class UniFiFirewallGroup:
    id: str
    name: str
    group_type: str     # "address-group", "port-group", "ipv6-address-group"
    members: list[str]  # IPs/CIDRs or ports depending on group_type


@dataclass
class UniFiClient:
    mac: str
    ip: str
    hostname: str       # device-reported hostname
    name: str           # user-assigned alias, falls back to hostname
    network: str        # network/VLAN name this client is on
    is_wired: bool
    essid: str          # empty when wired
    last_seen: int
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def display_name(self) -> str:
        return self.name or self.hostname or self.mac


@dataclass
class UniFiClientStats:
    mac: str
    ip: str
    name: str            # user alias, falls back to hostname
    is_wired: bool
    link_mbps: int        # negotiated link speed (wired only, 0 if unknown/wifi)
    tx_bps: float          # current transmit rate, bytes/sec (client -> network)
    rx_bps: float          # current receive rate, bytes/sec (network -> client)
    tx_bytes_total: int    # cumulative bytes transmitted this session
    rx_bytes_total: int    # cumulative bytes received this session
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def tx_mbps(self) -> float:
        return self.tx_bps * 8 / 1_000_000

    @property
    def rx_mbps(self) -> float:
        return self.rx_bps * 8 / 1_000_000


@dataclass
class UniFiSwitchPort:
    device_name: str       # switch this port belongs to
    port_idx: int
    port_name: str          # e.g. "Port 15", "SFP 2"
    up: bool
    speed_mbps: int          # negotiated link speed, 0 if down
    tx_bps: float            # current transmit rate, bytes/sec
    rx_bps: float            # current receive rate, bytes/sec
    lag_member: bool         # part of a link-aggregation group
    lag_idx: int             # LAG group index, 0 if not a member
    aggregate_members: list  # port indices in this LAG (only set on the "primary" member)
    aggregated_by: object    # port_idx of the primary member, or False if this IS the primary
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def tx_mbps(self) -> float:
        return self.tx_bps * 8 / 1_000_000

    @property
    def rx_mbps(self) -> float:
        return self.rx_bps * 8 / 1_000_000

    @property
    def util_pct(self) -> float:
        """Percent of negotiated link speed currently used by the busier direction."""
        if not self.speed_mbps:
            return 0.0
        return max(self.tx_mbps, self.rx_mbps) / self.speed_mbps * 100


@dataclass
class UniFiDevice:
    name: str
    model: str
    type: str                          # "usw", "uap", "udm", "usg", ...
    state: int                         # 1 = connected/online
    version: str
    previous_firmware_version: str     # empty if never upgraded
    uptime: int                        # seconds
    startup_timestamp: int             # epoch seconds — device boot time (0 if unknown)
    upgrade_duration: int              # seconds; 0 unless a firmware upgrade just ran
    uplink_device_name: str            # empty for the gateway itself
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class UniFiNetwork:
    id: str
    name: str
    purpose: str        # "corporate", "guest", "vlan-only", "wan", etc.
    vlan_id: int        # 0 = no VLAN tag (native)
    subnet: str         # e.g. "192.168.10.0/24", empty for WAN
    ip_subnet: str      # gateway CIDR e.g. "192.168.10.1/24"
    dhcp_enabled: bool
    dhcp_start: str
    dhcp_stop: str
    enabled: bool
    raw: dict = field(default_factory=dict, repr=False)


# ── Integration v1 data models (zone-based firewall, Network 8.x+) ────────────

@dataclass
class UniFiSite:
    id: str             # UUID used in v1 API paths
    name: str
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class UniFiFirewallZone:
    id: str
    name: str
    network_ids: list[str]
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class UniFiFirewallPolicy:
    id: str
    name: str
    enabled: bool
    action: str                 # "ALLOW", "BLOCK", "REJECT" (from action.type)
    allow_return_traffic: bool  # stateful: allow established/related reply traffic
    src_zone_id: str
    dst_zone_id: str
    src_zone_name: str          # resolved from zone map
    dst_zone_name: str
    src_traffic_filter: dict    # raw trafficFilter object from source
    dst_traffic_filter: dict    # raw trafficFilter object from destination
    ip_version: str             # "IPV4", "IPV6", "BOTH"
    logging: bool
    index: int                  # display/priority order
    origin: str                 # "USER_DEFINED", "SYSTEM", etc.
    raw: dict = field(default_factory=dict, repr=False)


# ── Fetch functions ───────────────────────────────────────────────────────────

def fetch_firewall_rules(cfg: UniFiConfig, site: str = "default") -> list[UniFiFirewallRule]:
    """Return all firewall rules for the given site, ordered by ruleset and index."""
    data = _get(cfg, f"/api/s/{site}/rest/firewallrule")
    rules = []
    for r in data.get("data", []):
        rules.append(UniFiFirewallRule(
            id=r.get("_id", ""),
            name=r.get("name", ""),
            enabled=r.get("enabled", True),
            ruleset=r.get("ruleset", ""),
            rule_index=int(r.get("rule_index", 0)),
            action=r.get("action", ""),
            protocol=r.get("protocol", "all"),
            src_firewallgroup_ids=r.get("src_firewallgroup_ids", []),
            dst_firewallgroup_ids=r.get("dst_firewallgroup_ids", []),
            src_address=r.get("src_address", ""),
            dst_address=r.get("dst_address", ""),
            src_net_id=r.get("src_networkconf_id", ""),
            dst_net_id=r.get("dst_networkconf_id", ""),
            icmp_typename=r.get("icmp_typename", ""),
            logging=r.get("logging", False),
            state_new=r.get("state_new", False),
            state_established=r.get("state_established", False),
            state_invalid=r.get("state_invalid", False),
            state_related=r.get("state_related", False),
            ipsec=r.get("ipsec", ""),
            raw=r,
        ))
    return sorted(rules, key=lambda x: (x.ruleset, x.rule_index))


def fetch_firewall_groups(cfg: UniFiConfig, site: str = "default") -> list[UniFiFirewallGroup]:
    """Return all firewall groups (address-groups and port-groups)."""
    data = _get(cfg, f"/api/s/{site}/rest/firewallgroup")
    return [
        UniFiFirewallGroup(
            id=g.get("_id", ""),
            name=g.get("name", ""),
            group_type=g.get("group_type", ""),
            members=g.get("group_members", []),
        )
        for g in data.get("data", [])
    ]


def fetch_port_forwards(cfg: UniFiConfig, site: str = "default") -> list[dict]:
    """Return all port-forward rules (raw dicts) for the given site (legacy REST API)."""
    data = _get(cfg, f"/api/s/{site}/rest/portforward")
    return data.get("data", [])


def delete_port_forward(cfg: UniFiConfig, site: str, forward_id: str, *, dry_run: bool = True):
    """Delete a port-forward rule by its _id (legacy REST API).

    Dry-run by default: returns a UniFiWritePlan. Pass dry_run=False to send.
    """
    return _write_legacy(cfg, "DELETE", f"/api/s/{site}/rest/portforward/{forward_id}", dry_run=dry_run)


def update_port_forward(cfg: UniFiConfig, site: str, current: dict, updated_fields: dict,
                        *, dry_run: bool = True):
    """Update a port-forward rule. `current` is a raw dict from fetch_port_forwards();
    the legacy REST API expects the full object (including _id) on PUT.

    Dry-run by default: returns a UniFiWritePlan. Pass dry_run=False to send.
    """
    body = dict(current)
    body.update(updated_fields)
    return _write_legacy(cfg, "PUT", f"/api/s/{site}/rest/portforward/{body['_id']}", body,
                         dry_run=dry_run)


def fetch_networks(cfg: UniFiConfig, site: str = "default") -> list[UniFiNetwork]:
    """Return all configured networks (VLANs, WAN, etc.)."""
    data = _get(cfg, f"/api/s/{site}/rest/networkconf")
    networks = []
    for n in data.get("data", []):
        networks.append(UniFiNetwork(
            id=n.get("_id", ""),
            name=n.get("name", ""),
            purpose=n.get("purpose", ""),
            vlan_id=int(n.get("vlan", 0)),
            subnet=n.get("ip_subnet", ""),
            ip_subnet=n.get("ip_subnet", ""),
            dhcp_enabled=n.get("dhcpd_enabled", False),
            dhcp_start=n.get("dhcpd_start", ""),
            dhcp_stop=n.get("dhcpd_stop", ""),
            enabled=n.get("enabled", True),
            raw=n,
        ))
    return sorted(networks, key=lambda x: (x.purpose, x.vlan_id))


def fetch_clients(cfg: UniFiConfig, site: str = "default") -> list[UniFiClient]:
    """Return all currently-connected (active session) clients for the given site."""
    data = _get(cfg, f"/api/s/{site}/stat/sta")
    clients = []
    for c in data.get("data", []):
        clients.append(UniFiClient(
            mac=c.get("mac", ""),
            ip=c.get("ip", ""),
            hostname=c.get("hostname", ""),
            name=c.get("name") or c.get("hostname", ""),
            network=c.get("network", ""),
            is_wired=bool(c.get("is_wired", False)),
            essid=c.get("essid", ""),
            last_seen=int(c.get("last_seen", 0) or 0),
            raw=c,
        ))
    return sorted(clients, key=lambda x: (x.network, x.display_name.lower()))


def fetch_client_stats(cfg: UniFiConfig, site: str = "default") -> list[UniFiClientStats]:
    """Return live throughput stats (bytes/sec + cumulative totals) for every connected client.

    Backed by the same stat/sta endpoint as fetch_clients() — UniFi's controller computes
    the `-r` (rate) fields itself as a smoothed bytes/sec figure, no polling/derivation needed
    on our end. Wired clients report under `wired-*` keys; wifi clients under bare `tx_bytes`/
    `rx_bytes`/`tx_bytes-r`/`rx_bytes-r` — this normalizes both into one shape.
    """
    data = _get(cfg, f"/api/s/{site}/stat/sta")
    out = []
    for c in data.get("data", []):
        is_wired = bool(c.get("is_wired", False))
        prefix = "wired-" if is_wired else ""
        out.append(UniFiClientStats(
            mac=c.get("mac", ""),
            ip=c.get("ip", ""),
            name=c.get("name") or c.get("hostname", "") or c.get("mac", ""),
            is_wired=is_wired,
            link_mbps=int(c.get("wired_rate_mbps", 0) or 0) if is_wired else 0,
            tx_bps=float(c.get(f"{prefix}tx_bytes-r", 0) or 0),
            rx_bps=float(c.get(f"{prefix}rx_bytes-r", 0) or 0),
            tx_bytes_total=int(c.get(f"{prefix}tx_bytes", 0) or 0),
            rx_bytes_total=int(c.get(f"{prefix}rx_bytes", 0) or 0),
            raw=c,
        ))
    return sorted(out, key=lambda x: x.name.lower())


def fetch_switch_ports(cfg: UniFiConfig, site: str = "default") -> list[UniFiSwitchPort]:
    """Return live per-port throughput + LAG membership for every switch's ports.

    Source: stat/device port_table, same endpoint fetch_devices() uses for uptime/firmware —
    this just pulls the per-port sub-objects instead. LAG members share a `lag_idx`; the
    "primary" member of the pair carries `aggregate_members` (all port indices in the group)
    and `aggregated_by = False`, while other members carry `aggregated_by = <primary port_idx>`.
    Useful for confirming whether LACP hashing is actually spreading a flow across both
    physical links, or dumping it all on one (visible as a large tx/rx-r gap between members
    sharing the same lag_idx).
    """
    data = _get(cfg, f"/api/s/{site}/stat/device")
    out = []
    for d in data.get("data", []):
        if d.get("type") != "usw":
            continue
        dev_name = d.get("name") or d.get("model", "")
        for p in d.get("port_table", []):
            out.append(UniFiSwitchPort(
                device_name=dev_name,
                port_idx=int(p.get("port_idx", 0) or 0),
                port_name=p.get("name", ""),
                up=bool(p.get("up", False)),
                speed_mbps=int(p.get("speed", 0) or 0),
                tx_bps=float(p.get("tx_bytes-r", 0) or 0),
                rx_bps=float(p.get("rx_bytes-r", 0) or 0),
                lag_member=bool(p.get("lag_member", False)),
                lag_idx=int(p.get("lag_idx", 0) or 0),
                aggregate_members=p.get("aggregate_members", []) or [],
                aggregated_by=p.get("aggregated_by", False),
                raw=p,
            ))
    return sorted(out, key=lambda x: (x.device_name, x.port_idx))


def fetch_devices(cfg: UniFiConfig, site: str = "default") -> list[UniFiDevice]:
    """Return all adopted UniFi devices (switches, APs, gateway) for the given site.

    Includes uptime/boot-time and firmware-version fields, which is enough to detect
    recent reboots and firmware auto-updates without a true event-log endpoint — the
    legacy stat/event and stat/alarm endpoints return 404 under API-key auth on
    current Network app versions.
    """
    data = _get(cfg, f"/api/s/{site}/stat/device")
    devices = []
    for d in data.get("data", []):
        uplink = d.get("uplink") or {}
        devices.append(UniFiDevice(
            name=d.get("name") or d.get("model", ""),
            model=d.get("model", ""),
            type=d.get("type", ""),
            state=int(d.get("state", 0) or 0),
            version=d.get("version", ""),
            previous_firmware_version=d.get("previous_firmware_version", ""),
            uptime=int(d.get("uptime", 0) or 0),
            startup_timestamp=int(d.get("startup_timestamp", 0) or 0),
            upgrade_duration=int(d.get("upgrade_duration", 0) or 0),
            uplink_device_name=uplink.get("uplink_device_name", ""),
            raw=d,
        ))
    return sorted(devices, key=lambda x: x.name.lower())


# ── Integration v1 fetch functions ───────────────────────────────────────────

def fetch_sites_v1(cfg: UniFiConfig) -> list[UniFiSite]:
    """Return all sites from the integration v1 API (needed to resolve siteId UUIDs)."""
    data = _get_v1(cfg, "/sites")
    items = data if isinstance(data, list) else data.get("data", [])
    return [
        UniFiSite(
            id=s.get("siteId") or s.get("id", ""),
            name=s.get("name", ""),
            raw=s,
        )
        for s in items
    ]


def fetch_firewall_zones_v1(cfg: UniFiConfig, site_id: str) -> list[UniFiFirewallZone]:
    """Return all firewall zones for the given site (integration v1 API)."""
    data = _get_v1(cfg, f"/sites/{site_id}/firewall/zones")
    items = data if isinstance(data, list) else data.get("data", [])
    return [
        UniFiFirewallZone(
            id=z.get("id", ""),
            name=z.get("name", ""),
            network_ids=z.get("networkIds", []),
            raw=z,
        )
        for z in items
    ]


def update_firewall_zone_v1(cfg: UniFiConfig, site_id: str, zone_id: str, updated_fields: dict,
                            *, dry_run: bool = True):
    """Fetch the current zone, merge updated_fields (shallow) into it, PUT the full object back.

    Dry-run by default: the current zone is still read (GET) so the plan shows the
    exact body, but nothing is written. Pass dry_run=False to send the PUT.
    """
    current = _get_v1(cfg, f"/sites/{site_id}/firewall/zones/{zone_id}")
    current.pop("id", None)
    current.pop("metadata", None)
    current.update(updated_fields)
    return _write_v1(cfg, "PUT", f"/sites/{site_id}/firewall/zones/{zone_id}", current, dry_run=dry_run)


def fetch_firewall_policies_v1(
    cfg: UniFiConfig,
    site_id: str,
    zones: list[UniFiFirewallZone] | None = None,
) -> list[UniFiFirewallPolicy]:
    """Return all firewall policies for the given site (integration v1 API).

    Pass `zones` to resolve zone IDs to names; otherwise zone names are left empty.
    """
    data = _get_v1(cfg, f"/sites/{site_id}/firewall/policies")
    items = data if isinstance(data, list) else data.get("data", [])

    zone_map = {z.id: z.name for z in (zones or [])}

    policies = []
    for i, p in enumerate(items):
        src = p.get("source", {})
        dst = p.get("destination", {})
        action_obj = p.get("action", {})
        src_id = src.get("zoneId", "")
        dst_id = dst.get("zoneId", "")
        policies.append(UniFiFirewallPolicy(
            id=p.get("id", ""),
            name=p.get("name", ""),
            enabled=p.get("enabled", True),
            action=action_obj.get("type", ""),
            allow_return_traffic=action_obj.get("allowReturnTraffic", False),
            src_zone_id=src_id,
            dst_zone_id=dst_id,
            src_zone_name=zone_map.get(src_id, src_id),
            dst_zone_name=zone_map.get(dst_id, dst_id),
            src_traffic_filter=src.get("trafficFilter", {}),
            dst_traffic_filter=dst.get("trafficFilter", {}),
            ip_version=p.get("ipProtocolScope", {}).get("ipVersion", "IPV4"),
            logging=p.get("loggingEnabled", False),
            index=p.get("index", i),
            origin=p.get("metadata", {}).get("origin", ""),
            raw=p,
        ))
    return sorted(policies, key=lambda x: (x.src_zone_name, x.dst_zone_name, x.index))


def update_firewall_policy_v1(cfg: UniFiConfig, site_id: str, policy_id: str, updated_fields: dict,
                              *, dry_run: bool = True):
    """Fetch the current policy, merge updated_fields (shallow) into it, PUT the full object back.

    The integration v1 API expects the full policy object on PUT, not a partial patch.
    Dry-run by default: the current policy is still read (GET) so the plan shows the
    exact body, but nothing is written. Pass dry_run=False to send the PUT.
    """
    current = _get_v1(cfg, f"/sites/{site_id}/firewall/policies/{policy_id}")
    current.pop("id", None)
    current.pop("index", None)
    current.pop("metadata", None)
    current.update(updated_fields)
    return _write_v1(cfg, "PUT", f"/sites/{site_id}/firewall/policies/{policy_id}", current,
                     dry_run=dry_run)


def delete_firewall_policy_v1(cfg: UniFiConfig, site_id: str, policy_id: str, *, dry_run: bool = True):
    """Delete a firewall policy by its id (integration v1 API).

    Dry-run by default: returns a UniFiWritePlan. Pass dry_run=False to send.
    """
    return _write_v1(cfg, "DELETE", f"/sites/{site_id}/firewall/policies/{policy_id}", dry_run=dry_run)


def create_firewall_policy_v1(cfg: UniFiConfig, site_id: str, body: dict, *, dry_run: bool = True):
    """Create a new firewall policy (integration v1 API).

    Dry-run by default: returns a UniFiWritePlan. With dry_run=False, sends the
    POST and returns the created policy.
    """
    return _write_v1(cfg, "POST", f"/sites/{site_id}/firewall/policies", body, dry_run=dry_run)


# ── Export ────────────────────────────────────────────────────────────────────

def export_firewall_config(
    cfg: UniFiConfig,
    output_path: Path,
    site: str = "default",
) -> dict:
    """Fetch all firewall rules, groups, and networks and write to a JSON file.

    Returns the exported dict so the caller can inspect counts without re-reading.
    """
    rules = fetch_firewall_rules(cfg, site)
    groups = fetch_firewall_groups(cfg, site)
    networks = fetch_networks(cfg, site)

    group_map = {g.id: g.name for g in groups}

    export = {
        "site": site,
        "networks": [n.raw for n in networks],
        "firewall_groups": [
            {"id": g.id, "name": g.name, "type": g.group_type, "members": g.members}
            for g in groups
        ],
        "firewall_rules": [
            {
                "id": r.id,
                "name": r.name,
                "enabled": r.enabled,
                "ruleset": r.ruleset,
                "direction": r.direction_label,
                "index": r.rule_index,
                "action": r.action,
                "protocol": r.protocol,
                "src_groups": [group_map.get(gid, gid) for gid in r.src_firewallgroup_ids],
                "dst_groups": [group_map.get(gid, gid) for gid in r.dst_firewallgroup_ids],
                "src_address": r.src_address,
                "dst_address": r.dst_address,
                "states": r.state_flags,
                "logging": r.logging,
                "ipsec": r.ipsec,
            }
            for r in rules
        ],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(export, f, indent=2)

    return export


def print_firewall_summary(
    rules: list[UniFiFirewallRule],
    groups: list[UniFiFirewallGroup],
    networks: list[UniFiNetwork],
) -> None:
    """Print a human-readable summary of the firewall config to stdout."""
    group_map = {g.id: g.name for g in groups}
    net_map = {n.id: n.name for n in networks}

    # Group rules by ruleset
    by_ruleset: dict[str, list[UniFiFirewallRule]] = {}
    for r in rules:
        by_ruleset.setdefault(r.ruleset, []).append(r)

    print(f"\n{'─'*70}")
    print(f"  UniFi Firewall Rules  ({len(rules)} total)")
    print(f"{'─'*70}")

    for ruleset, rs in sorted(by_ruleset.items()):
        direction = rs[0].direction_label if rs else ruleset
        print(f"\n  [{ruleset}]  {direction}")
        for r in rs:
            status = "✓" if r.enabled else "✗"
            src_parts = []
            if r.src_address:
                src_parts.append(r.src_address)
            if r.src_net_id:
                src_parts.append(f"net:{net_map.get(r.src_net_id, r.src_net_id)}")
            for gid in r.src_firewallgroup_ids:
                src_parts.append(f"grp:{group_map.get(gid, gid)}")
            src = ", ".join(src_parts) or "any"

            dst_parts = []
            if r.dst_address:
                dst_parts.append(r.dst_address)
            if r.dst_net_id:
                dst_parts.append(f"net:{net_map.get(r.dst_net_id, r.dst_net_id)}")
            for gid in r.dst_firewallgroup_ids:
                dst_parts.append(f"grp:{group_map.get(gid, gid)}")
            dst = ", ".join(dst_parts) or "any"

            proto = r.protocol if r.protocol != "all" else "*"
            log = " [log]" if r.logging else ""
            print(
                f"    {status} {r.rule_index:>4}  {r.action:<6}  "
                f"{proto:<8}  {src:<30}  →  {dst}{log}"
            )
            print(f"           name: {r.name}")

    print(f"\n  Networks ({len(networks)})")
    for n in networks:
        vlan = f"VLAN {n.vlan_id}" if n.vlan_id else "untagged"
        print(f"    {n.name:<25} {vlan:<10} {n.subnet or '(no subnet)'}  [{n.purpose}]")

    print(f"\n  Firewall Groups ({len(groups)})")
    for g in groups:
        mcount = len(g.members)
        preview = ", ".join(g.members[:3])
        if mcount > 3:
            preview += f", … (+{mcount-3})"
        print(f"    {g.name:<30} {g.group_type:<20} {preview}")

    print()


def export_firewall_config_v1(
    cfg: UniFiConfig,
    output_path: Path,
    site_name: str = "default",
) -> dict:
    """Fetch zone-based firewall config via integration v1 API and write to JSON.

    Resolves the siteId UUID automatically by matching `site_name` against /sites.
    Returns the exported dict.
    """
    sites = fetch_sites_v1(cfg)
    site = next((s for s in sites if s.name.lower() == site_name.lower()), None)
    if site is None and sites:
        site = sites[0]  # fall back to first site
    if site is None:
        raise RuntimeError("No sites returned from UniFi integration API")

    zones = fetch_firewall_zones_v1(cfg, site.id)
    policies = fetch_firewall_policies_v1(cfg, site.id, zones)
    networks = fetch_networks(cfg, site_name)
    groups = fetch_firewall_groups(cfg, site_name)

    export = {
        "site": {"id": site.id, "name": site.name},
        "zones": [z.raw for z in zones],
        "firewall_policies": [
            {
                "id": p.id,
                "name": p.name,
                "enabled": p.enabled,
                "action": p.action,
                "allow_return_traffic": p.allow_return_traffic,
                "src_zone": p.src_zone_name,
                "dst_zone": p.dst_zone_name,
                "src_traffic_filter": p.src_traffic_filter,
                "dst_traffic_filter": p.dst_traffic_filter,
                "ip_version": p.ip_version,
                "logging": p.logging,
                "index": p.index,
                "origin": p.origin,
            }
            for p in policies
        ],
        "networks": [n.raw for n in networks],
        "firewall_groups": [
            {"id": g.id, "name": g.name, "type": g.group_type, "members": g.members}
            for g in groups
        ],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(export, f, indent=2)

    return export


def print_firewall_policy_summary(
    policies: list[UniFiFirewallPolicy],
    zones: list[UniFiFirewallZone],
) -> None:
    """Print a human-readable summary of zone-based firewall policies."""
    # Group by source→destination zone pair
    by_pair: dict[tuple[str, str], list[UniFiFirewallPolicy]] = {}
    for p in policies:
        key = (p.src_zone_name, p.dst_zone_name)
        by_pair.setdefault(key, []).append(p)

    print(f"\n{'─'*70}")
    print(f"  UniFi Zone-Based Firewall Policies  ({len(policies)} total)")
    print(f"{'─'*70}")

    for (src, dst), ps in sorted(by_pair.items()):
        print(f"\n  {src}  →  {dst}")
        for p in sorted(ps, key=lambda x: x.index):
            status = "✓" if p.enabled else "✗"
            log = " [log]" if p.logging else ""
            ret = " [+ret]" if p.allow_return_traffic else ""
            origin = f" [{p.origin}]" if p.origin and p.origin != "USER_DEFINED" else ""
            print(f"    {status} {p.index:>6}  {p.action:<6}  {p.name}{log}{ret}{origin}")

    print(f"\n  Zones ({len(zones)})")
    for z in sorted(zones, key=lambda x: x.name):
        net_count = len(z.network_ids)
        print(f"    {z.name:<30} {net_count} network(s)")

    print()


# ── Read-only summaries for agent/scripting use (`atc unifi vpn|client`) ──────
#
# Both replace inline scripts that kept getting rewritten in chat sessions.
# They return plain dicts with secrets stripped: WireGuard keys are reduced to
# a fingerprint, and the x_* fields on networkconf (private keys, PSKs) are
# never copied out.

def key_fingerprint(key: str | None) -> str:
    """Short, non-reversible-enough display form of a WireGuard public key."""
    if not key:
        return ""
    return f"{key[:6]}…{key[-4:]}" if len(key) > 12 else key


def summarize_vpn(networkconf: list[dict], peers_by_net: dict[str, list[dict]],
                  connections: list[dict], health: dict | None) -> dict:
    servers = []
    for n in networkconf:
        if n.get("vpn_type") != "wireguard-server":
            continue
        peers = [
            {
                "name": u.get("name", ""),
                "interface_ip": u.get("interface_ip", ""),
                "allowed_ips": u.get("allowed_ips") or [],
                "key_fp": key_fingerprint(u.get("public_key")),
                "public_key": u.get("public_key", ""),  # public by definition
            }
            for u in peers_by_net.get(n.get("_id", ""), [])
        ]
        servers.append({
            "id": n.get("_id", ""),
            "name": n.get("name", ""),
            "enabled": bool(n.get("enabled")),
            "port": n.get("local_port"),
            "subnet": n.get("ip_subnet", ""),
            "interface": n.get("wireguard_interface", ""),
            "server_key_fp": key_fingerprint(n.get("wireguard_public_key")),
            "peers": peers,
        })
    h = health or {}
    return {
        "servers": servers,
        "active_connections": connections,
        "remote_users_active": h.get("remote_user_num_active"),
        "remote_users_inactive": h.get("remote_user_num_inactive"),
        "status": h.get("status"),
    }


def match_peer(vpn: dict, key_or_name: str) -> list[dict]:
    """Peers whose public key starts with / equals the arg, or whose name contains it."""
    q = key_or_name.strip()
    out = []
    for srv in vpn.get("servers", []):
        for p in srv["peers"]:
            if (q and p["public_key"].startswith(q)) or q.lower() in p["name"].lower():
                out.append({**p, "server": srv["name"]})
    return out


def fetch_vpn_status(cfg: UniFiConfig, site: str = "default") -> dict:
    """WireGuard server(s), registered peers, live connections, health counters."""
    nets = _get(cfg, f"/api/s/{site}/rest/networkconf").get("data", [])
    peers: dict[str, list[dict]] = {}
    for n in nets:
        if n.get("vpn_type") == "wireguard-server" and n.get("_id"):
            r = _get(cfg, f"/v2/api/site/{site}/wireguard/{n['_id']}/users")
            peers[n["_id"]] = r if isinstance(r, list) else r.get("data", [])
    conns = _get(cfg, f"/v2/api/site/{site}/vpn/connections")
    conns = conns.get("connections", []) if isinstance(conns, dict) else (conns or [])
    health = next((x for x in _get(cfg, f"/api/s/{site}/stat/health").get("data", [])
                   if x.get("subsystem") == "vpn"), None)
    return summarize_vpn(nets, peers, conns, health)


_CLIENT_FIELDS = ("name", "hostname", "mac", "ip", "network", "is_wired", "essid",
                  "oui", "os_name", "dev_vendor", "last_uplink_name", "ap_mac", "radio_proto",
                  "channel", "signal", "rssi", "satisfaction", "tx_rate", "rx_rate",
                  "uptime", "first_seen", "last_seen", "use_fixedip", "fixed_ip", "blocked", "noted")


def summarize_client(raw: dict, online: bool, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    d = {k: raw.get(k) for k in _CLIENT_FIELDS if raw.get(k) not in (None, "")}
    d["online"] = online
    if raw.get("last_seen"):
        d["last_seen_ago_s"] = max(0, int(now - int(raw["last_seen"])))
    if not online and not d.get("ip") and raw.get("last_ip"):
        d["last_ip"] = raw["last_ip"]
    return d


def client_matches(raw: dict, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return False
    hay = [raw.get(k) or "" for k in ("name", "hostname", "mac", "ip", "last_ip", "oui")]
    return any(q in str(h).lower() for h in hay)


def find_clients(cfg: UniFiConfig, query: str, site: str = "default",
                 include_offline: bool = False) -> list[dict]:
    """Clients matching name/hostname/MAC/IP/vendor substring. Online first."""
    online = _get(cfg, f"/api/s/{site}/stat/sta").get("data", [])
    seen = set()
    out = []
    for c in online:
        if client_matches(c, query):
            out.append(summarize_client(c, True))
            seen.add(c.get("mac"))
    if include_offline:
        for c in _get(cfg, f"/api/s/{site}/rest/user").get("data", []):
            if c.get("mac") not in seen and client_matches(c, query):
                out.append(summarize_client(c, False))
    out.sort(key=lambda d: (not d["online"], d.get("last_seen_ago_s", 0)))
    return out
