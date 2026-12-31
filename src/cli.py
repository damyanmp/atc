"""atc CLI — non-interactive subcommands via Typer + Rich."""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import getpass
import json as _json
import os
import subprocess
import sys
import time
from datetime import datetime, UTC
from enum import Enum
from pathlib import Path

import click
import typer
from rich.console import Console
from rich.table import Table
from rich import box
from rich.prompt import Confirm, Prompt
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, MofNCompleteColumn, TimeElapsedColumn, TaskID
from rich.text import Text
from rich.markup import escape as rich_escape

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "lib"))

from config import (
    Config, load_config, default_config_path,
    secret_set, secret_delete, secret_verify, secret_repair, secrets_scan_config, secrets_list,
    secrets_migrate_encryption, keyring_backend_status, encrypted_keyring_init,
    secret_is_local_only, secret_set_local_only,
    save_guest_user, save_guest_update_cmd, remove_guest_update_cmd,
    KEYCHAIN_SERVICE,
)
from lib.pihole import (
    fetch_all_status as pihole_fetch_all,
    set_blocking_all,
    list_custom_dns,
    add_custom_dns,
    remove_custom_dns,
    trigger_gravity_all,
    fetch_seen_ips_all,
)
from lib.reboot import REBOOT_CHECK_CMD, parse_reboot_check
from lib.unifi import fetch_clients as unifi_fetch_clients
from lib.unifi import fetch_client_stats as unifi_fetch_client_stats
from lib.unifi import fetch_switch_ports as unifi_fetch_switch_ports
from lib.unifi import UniFiWritePlan, execute_write_plan as unifi_execute_write_plan
from lib.influxdb import write_points as influx_write_points
from lib.nginx_proxy_manager import (
    list_proxy_hosts as npm_list_proxy_hosts,
    find_proxy_host as npm_find_proxy_host,
    create_proxy_host as npm_create_proxy_host,
    update_proxy_host as npm_update_proxy_host,
    delete_proxy_host as npm_delete_proxy_host,
    list_certificates as npm_list_certificates,
)
from lib.ha import (
    get_status as ha_get_status,
    get_entity_state,
    call_service as ha_call_service,
    get_stats as ha_get_stats,
    list_updates as ha_list_updates,
)
from lib.proxmox import (
    fetch_cluster_status, fetch_guest_ips, fetch_node_loads,
    ClusterStatus, GuestInfo, NodeStatus,
    fetch_guest_detail, GuestDetail,
    get_node_ip,
    start_guest, stop_guest, restart_guest,
    list_backups, BackupFile,
    list_backup_jobs, run_backup_job, backup_guest, find_backup_storage,
    push_ssh_key_qemu, ssh_key_inject_script,
    fetch_storage_status_async, StorageStatus,
)
from lib.beszel import fetch_systems as fetch_beszel
from lib.hosts import NormalizedHost, merge_hosts
from lib.tls import check_all_certs, CertStatus
from lib.ssh import (
    UpdateTarget,
    auth_failure_hint,
    client_key_files,
    is_auth_failure,
    run_command,
    stream_command,
)
from lib.prometheus import query as prom_query, query_range as prom_query_range, list_metric_names as prom_list_names
from screens.scripts import _find_scripts, _get_script_description

console = Console()

# ── Output format enum ────────────────────────────────────────────────────────

class _Out(str, Enum):
    table = "table"   # compact, no borders (default)
    wide  = "wide"    # full columns with metrics
    json  = "json"    # raw JSON for scripting


# ── AliasedGroup (ported from pepper) ────────────────────────────────────────

class AliasedGroup(click.Group):
    """Click group that supports per-command aliases shown inline in help."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._aliases: dict[str, str] = {}   # alias -> canonical

    def add_alias(self, alias: str, canonical: str) -> None:
        self._aliases[alias] = canonical

    def get_command(self, ctx, cmd_name):
        rv = super().get_command(ctx, cmd_name)
        if rv is not None:
            return rv
        canonical = self._aliases.get(cmd_name)
        if canonical:
            return super().get_command(ctx, canonical)
        return None

    def list_commands(self, ctx):
        return [c for c in super().list_commands(ctx) if c not in self._aliases]

    def format_commands(self, ctx, formatter):
        alias_for = {v: k for k, v in self._aliases.items()}
        commands = []
        for name in self.list_commands(ctx):
            cmd = self.commands.get(name)
            if cmd is None or cmd.hidden:
                continue
            alias = alias_for.get(name)
            display = f"{name} ({alias})" if alias else name
            commands.append((display, cmd.get_short_help_str(limit=formatter.width)))
        if commands:
            with formatter.section("Commands"):
                formatter.write_dl(commands)


app = typer.Typer(
    name="atc",
    help="Air Traffic Control — homelab management CLI",
    no_args_is_help=True,
    rich_markup_mode="rich",
    add_completion=False,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _load(cfg_path: Path | None = None) -> Config:
    try:
        return load_config(cfg_path)
    except FileNotFoundError as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)


def _fmt_bytes(b: int) -> str:
    if b >= 1024 ** 3:
        return f"{b / 1024**3:.1f}G"
    if b >= 1024 ** 2:
        return f"{b / 1024**2:.0f}M"
    return f"{b / 1024:.0f}K"


def _fmt_pct(val: float, warn: float = 0.75, crit: float = 0.90) -> str:
    pct = val * 100
    color = "red" if val >= crit else ("yellow" if val >= warn else "green")
    return f"[{color}]{pct:.0f}%[/]"


def _fmt_uptime(s: int) -> str:
    if s <= 0:
        return "—"
    d, r = divmod(s, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def _pct_color(val: float, warn: float = 0.75, crit: float = 0.90) -> str:
    return "red" if val >= crit else ("yellow" if val >= warn else "green")


def _bar_pct(val: float, width: int = 24) -> str:
    filled = round(min(val, 1.0) * width)
    return "█" * filled + "░" * (width - filled)


def _guest_tags(guest) -> list[str]:
    raw = guest.tags or ""
    return [t.strip().lower() for t in raw.replace(",", ";").split(";") if t.strip()]


def _shell_quote(s: str) -> str:
    """Wrap a string in single quotes, escaping any embedded single quotes."""
    return "'" + s.replace("'", "'\\''") + "'"


def _resolve_guests(
    cluster: ClusterStatus,
    selector: str,
    label: str | None = None,
    require_status: str | None = None,
) -> list[GuestInfo]:
    """Resolve guests matching selector (name substring, tag, VMID, or '*').

    `require_status`: if set, pre-filters by 'running' / 'stopped' / etc.
    `label`: applied on top of the selector as an additional tag filter.
    """
    pool = cluster.guests
    if require_status:
        pool = [g for g in pool if g.status == require_status]

    if selector == "*":
        matched = list(pool)
    elif selector.isdigit():
        vmid = int(selector)
        matched = [g for g in pool if g.vmid == vmid]
    else:
        sel = selector.lower()
        by_tag  = [g for g in pool if sel in _guest_tags(g)]
        by_name = [g for g in pool if sel in g.name.lower()]
        seen: set[int] = set()
        matched = []
        for g in by_tag + by_name:
            if g.vmid not in seen:
                seen.add(g.vmid)
                matched.append(g)

    if label:
        lf = label.lower()
        matched = [g for g in matched if lf in _guest_tags(g)]

    return matched


# ── JSON serializers ──────────────────────────────────────────────────────────

def _nodes_to_json(cluster: ClusterStatus) -> list[dict]:
    return [
        {
            "name": n.name,
            "online": n.online,
            "cpu": round(n.cpu, 4),
            "mem_used": n.mem_used,
            "mem_total": n.mem_total,
            "disk_used": n.disk_used,
            "disk_total": n.disk_total,
            "uptime": n.uptime,
        }
        for n in cluster.nodes
    ]


def _storage_to_json(storages: list[StorageStatus]) -> list[dict]:
    return [
        {
            "node": s.node,
            "storage": s.storage,
            "type": s.type,
            "used": s.used,
            "total": s.total,
            "avail": s.avail,
            "pct": round(s.used / s.total * 100, 2) if s.total else None,
            "shared": s.shared,
            "enabled": s.enabled,
            "active": s.active,
        }
        for s in storages
    ]


def _guests_to_json(
    cluster: ClusterStatus,
    guest_type: str | None = None,
    ip_map: dict[int, str] | None = None,
) -> list[dict]:
    guests = [
        g for g in cluster.guests
        if guest_type is None or g.type == guest_type
    ]
    return [
        {
            "vmid": g.vmid,
            "name": g.name,
            "type": g.type,
            "node": g.node,
            "status": g.status,
            "ip": (ip_map or {}).get(g.vmid, ""),
            "cpu": round(g.cpu, 4),
            "mem": g.mem,
            "maxmem": g.maxmem,
            "uptime": g.uptime,
            "tags": g.tags,
        }
        for g in guests
    ]



def _hosts_to_json(hosts: list[NormalizedHost]) -> list[dict]:
    return [
        {
            "name": h.name,
            "type": h.type,
            "node": h.node or None,
            "vmid": h.vmid or None,
            "status": h.status,
            "ip": h.ip or None,
            "cpu_pct": round(h.cpu_pct, 2),
            "mem_pct": round(h.mem_pct, 2),
            "disk_pct": round(h.disk_pct, 2) if h.disk_available else None,
            "uptime": h.uptime or None,
            "tags": h.tags or None,
            "source": h.source,
        }
        for h in hosts
    ]


# ── Table renderers (wide) ────────────────────────────────────────────────────

def _render_nodes_wide(cluster: ClusterStatus) -> None:
    guest_counts: dict[str, tuple[int, int]] = {}
    for g in cluster.guests:
        vm_c, lxc_c = guest_counts.get(g.node, (0, 0))
        guest_counts[g.node] = (vm_c + 1, lxc_c) if g.type == "qemu" else (vm_c, lxc_c + 1)

    t = Table(title="Proxmox Nodes", box=box.ROUNDED, show_lines=False)
    t.add_column("Node", style="bold")
    t.add_column("Status")
    t.add_column("CPU", justify="right")
    t.add_column("Memory", justify="right")
    t.add_column("Disk", justify="right")
    t.add_column("VMs", justify="right")
    t.add_column("LXCs", justify="right")
    t.add_column("Uptime")

    for node in cluster.nodes:
        if node.online:
            status = "[green]● online[/]"
            cpu = _fmt_pct(node.cpu)
            mem_pct = node.mem_used / node.mem_total if node.mem_total else 0
            mem = f"{_fmt_pct(mem_pct)} {_fmt_bytes(node.mem_used)}/{_fmt_bytes(node.mem_total)}"
            disk_pct = node.disk_used / node.disk_total if node.disk_total else 0
            disk = f"{_fmt_pct(disk_pct)} {_fmt_bytes(node.disk_used)}/{_fmt_bytes(node.disk_total)}"
            vms, lxcs = guest_counts.get(node.name, (0, 0))
            uptime = _fmt_uptime(node.uptime)
        else:
            status = "[red]● offline[/]"
            cpu = mem = disk = uptime = "—"
            vms = lxcs = 0
        t.add_row(node.name, status, cpu, mem, disk, str(vms), str(lxcs), uptime)

    console.print(t)


def _render_guests_wide(
    cluster: ClusterStatus,
    guest_type: str | None,
    ip_map: dict[int, str] | None = None,
) -> None:
    guests = sorted(
        [g for g in cluster.guests if guest_type is None or g.type == guest_type],
        key=lambda g: (g.status != "running", g.type, g.name),
    )
    if guest_type == "qemu":
        label, icon = "Virtual Machines", "🖥 "
    elif guest_type == "lxc":
        label, icon = "LXC Containers", "📦"
    else:
        label, icon = "Guests", "🖥 "

    t = Table(title=f"{icon} {label}", box=box.ROUNDED, show_lines=False)
    t.add_column("", width=2)
    t.add_column("Name", style="bold")
    t.add_column("Type", width=4)
    t.add_column("VMID", justify="right")
    t.add_column("Node")
    t.add_column("IP")
    t.add_column("Status")
    t.add_column("CPU", justify="right")
    t.add_column("Memory", justify="right")
    t.add_column("Uptime")
    t.add_column("Tags", style="dim")

    for g in guests:
        dot = "[green]●[/]" if g.status == "running" else "[dim]●[/]"
        kind = "lxc" if g.type == "lxc" else "vm "
        status = f"[green]{g.status}[/]" if g.status == "running" else f"[dim]{g.status}[/]"
        cpu = f"{g.cpu * 100:.0f}%" if g.status == "running" else "—"
        mem = (
            f"{_fmt_bytes(g.mem)}/{_fmt_bytes(g.maxmem)}"
            if g.status == "running" and g.maxmem > 0 else "—"
        )
        uptime = _fmt_uptime(g.uptime) if g.status == "running" else "—"
        tags = g.tags.replace(";", " ") if g.tags else "—"
        ip = (ip_map or {}).get(g.vmid, "[dim]—[/]") or "[dim]—[/]"
        t.add_row(dot, g.name, kind, str(g.vmid), g.node, ip, status, cpu, mem, uptime, tags)

    console.print(t)



def _render_hosts_wide(hosts: list[NormalizedHost]) -> None:
    t = Table(title="🖥  All Hosts", box=box.ROUNDED, show_lines=False)
    t.add_column("", width=2)
    t.add_column("Name", style="bold")
    t.add_column("Type", width=4)
    t.add_column("ID", justify="right", style="dim")
    t.add_column("Node")
    t.add_column("IP")
    t.add_column("Status")
    t.add_column("CPU", justify="right")
    t.add_column("Mem", justify="right")
    t.add_column("Disk", justify="right")
    t.add_column("Uptime")
    t.add_column("Tags", style="dim")

    for h in hosts:
        dot = "[green]●[/]" if h.online else "[dim]●[/]"
        kind = {"vm": "[blue]vm [/]", "lxc": "[cyan]lxc[/]"}.get(h.type, "[dim]host[/]")
        vmid_str = str(h.vmid) if h.vmid else "[dim]—[/]"
        node = h.node or "[dim]—[/]"
        ip = h.ip or "[dim]—[/]"
        status = f"[green]{h.status}[/]" if h.online else f"[dim]{h.status}[/]"
        cpu = _fmt_pct(h.cpu_pct / 100) if h.online else "[dim]—[/]"
        mem = _fmt_pct(h.mem_pct / 100) if h.online else "[dim]—[/]"
        disk = _fmt_pct(h.disk_pct / 100) if h.disk_available else "[dim]—[/]"
        uptime = _fmt_uptime(h.uptime) if h.uptime > 0 else "[dim]—[/]"
        tags = h.tags.replace(";", " ") if h.tags else "[dim]—[/]"
        t.add_row(dot, h.name, kind, vmid_str, node, ip, status, cpu, mem, disk, uptime, tags)

    console.print(t)


def _render_hosts_table(hosts: list[NormalizedHost]) -> None:
    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("", width=2)
    t.add_column("Name", style="bold", min_width=20)
    t.add_column("Type", width=4)
    t.add_column("Node", min_width=10)
    t.add_column("IP", min_width=15)
    t.add_column("CPU", justify="right", min_width=6)
    t.add_column("Mem", justify="right", min_width=6)
    t.add_column("Disk", justify="right", min_width=6)
    t.add_column("Tags", style="dim", min_width=8)

    for h in hosts:
        dot = "[green]●[/]" if h.online else "[dim]●[/]"
        kind = {"vm": "[blue]vm [/]", "lxc": "[cyan]lxc[/]"}.get(h.type, "[dim]hst[/]")
        node = h.node or "[dim]—[/]"
        ip = h.ip or "[dim]—[/]"
        name = h.name if h.online else f"[dim]{h.name}[/]"
        cpu = _fmt_pct(h.cpu_pct / 100) if h.online else "[dim]—[/]"
        mem = _fmt_pct(h.mem_pct / 100) if h.online else "[dim]—[/]"
        disk = _fmt_pct(h.disk_pct / 100) if h.disk_available else "[dim]—[/]"
        tags = h.tags.replace(";", " ") if h.tags else "[dim]—[/]"
        t.add_row(dot, name, kind, node, ip, cpu, mem, disk, tags)

    console.print(t)


def _fmt_io(read: int, write: int) -> str:
    """Format cumulative disk or net I/O as 'Xr Xw'."""
    if read == 0 and write == 0:
        return "[dim]—[/]"
    return f"{_fmt_bytes(read)}r {_fmt_bytes(write)}w"


def _fmt_bps(recv: float | None, sent: float | None, *, rx_label: str = "↓", tx_label: str = "↑") -> str:
    """Format bytes-per-second rates as 'X↓ X↑'. '?' if not reported, '—' if both zero."""
    if recv is None or sent is None:
        return "[dim]?[/]"
    if recv == 0.0 and sent == 0.0:
        return "[dim]—[/]"
    return f"{_fmt_bytes(int(recv))}{rx_label} {_fmt_bytes(int(sent))}{tx_label}"


def _render_cluster_grouped(
    cluster: ClusterStatus,
    hosts: list[NormalizedHost],
    node_loads: dict[str, tuple[float, float, int]],
) -> None:
    """Single grouped table: Proxmox nodes with guests nested underneath,
    followed by standalone Beszel-only hosts (NAS, bare-metal Docker, etc.).

    Node columns:  ● Name | node | CPU | Load/nproc | IOWait | Mem | Disk | Uptime
    Guest columns: ● Name | type | CPU |     —      |   —    | Mem | Disk | DiskIO | NetIO | Uptime
    """
    by_node: dict[str, list[NormalizedHost]] = {}
    for h in hosts:
        if h.type in ("vm", "lxc"):
            by_node.setdefault(h.node, []).append(h)
    standalone = [h for h in hosts if h.type == "host"]

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False, show_edge=False)
    t.add_column("", width=2)
    t.add_column("ID", justify="right", style="dim", min_width=4)
    t.add_column("Name", min_width=22)
    t.add_column("Type", width=5)
    t.add_column("CPU", justify="right", min_width=5)
    t.add_column("Load", justify="right", min_width=8)    # "0.42/4" or "—"
    t.add_column("IOWait", justify="right", min_width=7)
    t.add_column("Mem", justify="right", min_width=5)
    t.add_column("Disk", justify="right", min_width=5)
    t.add_column("Disk I/O", justify="right", min_width=14)   # "12Gr 3Gw"
    t.add_column("Net I/O", justify="right", min_width=14)    # "2Gr 800Mw"
    t.add_column("Uptime", min_width=8)

    def _guest_rows(guests: list[NormalizedHost]) -> None:
        running = [h for h in guests if h.online]
        stopped = [h for h in guests if not h.online]
        ordered = sorted(running, key=lambda h: h.name) + sorted(stopped, key=lambda h: h.name)
        for i, h in enumerate(ordered):
            is_last = i == len(ordered) - 1
            prefix = "  └ " if is_last else "  ├ "
            dot = "[green]●[/]" if h.online else "[dim]●[/]"
            kind = "[cyan]lxc[/]" if h.type == "lxc" else "[blue]vm [/]"
            name = f"{prefix}{h.name}" if h.online else f"{prefix}[dim]{h.name}[/]"
            cpu = _fmt_pct(h.cpu_pct / 100) if h.online else "[dim]—[/]"
            mem = _fmt_pct(h.mem_pct / 100) if h.online else "[dim]—[/]"
            disk = _fmt_pct(h.disk_pct / 100) if h.disk_available else "[dim]—[/]"
            # Prefer Beszel rate data; fall back to Proxmox cumulative
            if h.online and h.source == "merged" and h.bz_net_recv_bps is not None:
                diskio = _fmt_bps(h.bz_disk_read_bps, h.bz_disk_write_bps, rx_label="r", tx_label="w")
                netio = _fmt_bps(h.bz_net_recv_bps, h.bz_net_sent_bps)
            elif h.online:
                diskio = _fmt_io(h.disk_read, h.disk_write)
                netio = _fmt_io(h.net_in, h.net_out)
            else:
                diskio = netio = "[dim]—[/]"
            uptime = _fmt_uptime(h.uptime) if h.uptime > 0 else "[dim]—[/]"
            vmid_str = str(h.vmid) if h.vmid else "[dim]—[/]"
            t.add_row(dot, vmid_str, name, kind, cpu, "[dim]—[/]", "[dim]—[/]", mem, disk, diskio, netio, uptime)

    for node in cluster.nodes:
        dot = "[green]●[/]" if node.online else "[red]●[/]"
        if node.online:
            cpu = _fmt_pct(node.cpu)
            load_val, wait_val, nproc = node_loads.get(node.name, (-1.0, -1.0, 0))
            if load_val >= 0:
                load = f"{load_val:.2f}/{nproc}" if nproc > 0 else f"{load_val:.2f}"
            else:
                load = "[dim]—[/]"
            wait = _fmt_pct(wait_val) if wait_val >= 0 else "[dim]—[/]"
            mem = _fmt_pct(node.mem_used / node.mem_total if node.mem_total else 0)
            disk = _fmt_pct(node.disk_used / node.disk_total if node.disk_total else 0)
            uptime = _fmt_uptime(node.uptime)
        else:
            cpu = load = wait = mem = disk = uptime = "[dim]—[/]"
        t.add_row(dot, "[dim]—[/]", f"[bold]{node.name}[/]", "[dim]node[/]",
                  cpu, load, wait, mem, disk, "[dim]—[/]", "[dim]—[/]", uptime)
        _guest_rows(by_node.get(node.name, []))

    for h in standalone:
        dot = "[green]●[/]" if h.online else "[red]●[/]"
        cpu = _fmt_pct(h.cpu_pct / 100) if h.online else "[dim]—[/]"
        mem = _fmt_pct(h.mem_pct / 100) if h.online else "[dim]—[/]"
        disk = _fmt_pct(h.disk_pct / 100) if h.disk_available else "[dim]—[/]"
        diskio = _fmt_bps(h.bz_disk_read_bps, h.bz_disk_write_bps, rx_label="r", tx_label="w") if h.online else "[dim]—[/]"
        netio = _fmt_bps(h.bz_net_recv_bps, h.bz_net_sent_bps) if h.online else "[dim]—[/]"
        uptime = _fmt_uptime(h.uptime) if h.uptime > 0 else "[dim]—[/]"
        t.add_row(dot, "[dim]—[/]", f"[bold]{h.name}[/]", "[dim]host[/]",
                  cpu, "[dim]—[/]", "[dim]—[/]", mem, disk, diskio, netio, uptime)

    console.print(t)


# ── Table renderers (compact / table) ────────────────────────────────────────

def _render_nodes_table(cluster: ClusterStatus) -> None:
    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("", width=2)
    t.add_column("Node", style="bold", min_width=16)
    t.add_column("CPU", justify="right", min_width=6)
    t.add_column("Mem", justify="right", min_width=6)
    t.add_column("Uptime", min_width=8)

    for n in cluster.nodes:
        if n.online:
            dot = "[green]●[/]"
            cpu = _fmt_pct(n.cpu)
            mem_pct = n.mem_used / n.mem_total if n.mem_total else 0
            mem = _fmt_pct(mem_pct)
            uptime = _fmt_uptime(n.uptime)
        else:
            dot = "[red]●[/]"
            cpu = mem = uptime = "[dim]—[/]"
        t.add_row(dot, n.name, cpu, mem, uptime)

    console.print(t)


def _render_storage_table(storages: list[StorageStatus], wide: bool = False) -> None:
    t = Table(
        title="Proxmox Storage Pools" if wide else None,
        box=box.ROUNDED if wide else box.SIMPLE,
        show_header=True,
        pad_edge=False,
    )
    t.add_column("Node", style="bold", min_width=14)
    t.add_column("Storage", min_width=12)
    t.add_column("Type", min_width=8)
    t.add_column("Used", justify="right")
    if wide:
        t.add_column("Used/Total", justify="right")
    else:
        t.add_column("Total", justify="right")
    t.add_column("Shared", justify="center")

    if not storages:
        console.print("[dim]No storage pools found (or all nodes offline).[/]")
        return

    for s in storages:
        if not s.enabled:
            used = "[dim]disabled[/]"
        elif not s.active:
            used = "[dim]inactive[/]"
        else:
            pct = s.used / s.total if s.total else 0
            used = _fmt_pct(pct, warn=0.70, crit=0.90)
        shared = "[cyan]●[/]" if s.shared else "[dim]—[/]"
        if wide:
            total_col = f"{_fmt_bytes(s.used)}/{_fmt_bytes(s.total)}"
            t.add_row(s.node, s.storage, s.type, used, total_col, shared)
        else:
            t.add_row(s.node, s.storage, s.type, used, _fmt_bytes(s.total), shared)

    console.print(t)


def _render_guests_table(
    cluster: ClusterStatus,
    guest_type: str | None,
    label_filter: str | None = None,
    ip_map: dict[int, str] | None = None,
) -> None:
    guests = [
        g for g in cluster.guests
        if guest_type is None or g.type == guest_type
    ]
    if label_filter:
        lf = label_filter.lower()
        guests = [g for g in guests if lf in _guest_tags(g)]
    guests.sort(key=lambda g: (g.status != "running", g.type, g.name))

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("", width=2)
    t.add_column("ID", justify="right", style="dim", min_width=4)
    t.add_column("Name", style="bold", min_width=20)
    t.add_column("Type", width=4)
    t.add_column("Node", min_width=10)
    t.add_column("IP", min_width=15)
    t.add_column("Tags", style="dim", min_width=10)

    for g in guests:
        dot = "[green]●[/]" if g.status == "running" else "[dim]●[/]"
        kind = "[cyan]lxc[/]" if g.type == "lxc" else "[blue]vm[/] "
        tags = g.tags.replace(";", " ") if g.tags else "[dim]—[/]"
        name = g.name if g.status == "running" else f"[dim]{g.name}[/]"
        ip = (ip_map or {}).get(g.vmid, "[dim]—[/]") or "[dim]—[/]"
        t.add_row(dot, str(g.vmid), name, kind, g.node, ip, tags)

    console.print(t)


# ── init ──────────────────────────────────────────────────────────────────────

def _run_keyring_hardening_step() -> None:
    """p10k-'configure'-style interactive step: explain what's happening,
    show the current state plainly, ask one clear yes/no question, act on
    the answer, confirm the result. Runs once at the top of `atc init`'s
    interactive menu mode (skipped in non-interactive single-section mode).

    Safe to run every time `atc init` is invoked — a no-op with a short
    confirmation line once the encrypted backend is already active, so
    re-running `atc init` doesn't nag.
    """
    status = keyring_backend_status()

    if status["encrypted"]:
        console.print(f"[dim]Keyring: {status['backend']} (encrypted) — good.[/]\n")
        return

    if status["init_available"]:
        # Plaintext fallback with nothing stored yet: create the encrypted
        # store now so the secrets this wizard is about to ask for never
        # touch the plaintext file. Nothing to lose, so no question asked.
        if encrypted_keyring_init() == "created":
            console.print("[dim]Keyring: no OS keychain — created atc's AES-256 encrypted "
                          "keyring; secrets you enter are stored encrypted.[/]\n")
            return

    if not status["upgrade_available"]:
        console.print(f"[dim]Keyring: {status['backend']}.[/]\n")
        return

    console.rule("[bold]Secrets storage[/]", style="cyan", align="left")
    console.print()
    console.print(
        "  atc is currently storing secrets via a [yellow]plaintext, base64-encoded[/]\n"
        "  file — not real encryption. Anyone who can read that file (or a stolen\n"
        "  backup/disk copy of it) can decode every stored secret trivially.\n"
    )
    console.print(
        "  This usually happens on headless Linux boxes with no OS Secret Service\n"
        "  daemon (GNOME Keyring / KWallet) for 'keyring' to use instead.\n"
    )
    console.print(
        "  atc can migrate everything to a real [cyan]AES-256-GCM encrypted[/] backend:\n"
        "    • Reads the old plaintext file [bold]read-only[/] — never modifies or deletes it\n"
        "    • Writes to a brand-new file, protected by a freshly generated,\n"
        "      machine-random master password (saved 0600, only your user can read it)\n"
        "    • Verifies every value byte-for-byte before switching over\n"
        "    • The old plaintext file is left in place afterward as a fallback\n"
        "      (safe to delete by hand once you've confirmed everything still works)\n"
    )
    console.print(
        "  [dim]Honest caveat: this protects against cold/offline theft of the secrets\n"
        "  file alone (a stolen backup, a copied disk). It does NOT add protection\n"
        "  against a live process already running as your own user on this box —\n"
        "  that process can read the same master-password file you can. For that\n"
        "  threat model, restrict who/what can get shell access to this box, rather\n"
        "  than swap the keyring backend.[/]\n"
    )

    if not Confirm.ask("  Migrate to the encrypted backend now?", default=True):
        console.print("  [dim]Skipped — still using the plaintext fallback. Run "
                       "'atc secrets migrate-encryption' any time to upgrade.[/]\n")
        return

    count, mismatches = secrets_migrate_encryption()
    if mismatches:
        console.print(f"  [red]✗ Verification failed for {len(mismatches)} key(s):[/] {mismatches}")
        console.print("  [dim]Old plaintext backend was not touched. Continuing init without the upgrade.[/]\n")
        return

    console.print(f"  [green]✓[/] Migrated and verified {count} entries to an AES-256 encrypted keyring.\n")


def _prompt_field(f, instance_name: str = "") -> object:
    """Prompt for one FieldSpec's value, storing secrets in the keychain."""
    from lib.config_sections import resolve_secret_key

    if f.kind == "bool":
        return Confirm.ask(f"  {f.label}?", default=bool(f.default))

    default_str = str(f.default) if f.default != "" else None
    while True:
        raw = Prompt.ask(f"  {f.label}", default=default_str) if default_str is not None \
            else Prompt.ask(f"  {f.label}")
        raw = (raw or "").strip()
        if not raw and not f.required:
            return ""
        if not raw and f.required:
            console.print("    [red]Required — please enter a value.[/]")
            continue
        break

    if f.kind == "int":
        try:
            return int(raw)
        except ValueError:
            console.print("    [yellow]Not a number, storing as-is.[/]")
            return raw

    if f.secret:
        key_name = resolve_secret_key(f, instance_name)
        secret_set(key_name, raw)
        console.print(f"    [dim]stored in keychain as '{key_name}'[/]")
        return f"keychain:{key_name}"

    return raw


def _run_section_wizard(spec, progress: str = "") -> object:
    """Prompt through one SectionSpec, returning a dict (scalar) or list[dict] (list section).

    `progress` is an optional "2/5"-style counter shown in the section header.
    """
    from lib.config_sections import build_list_section, build_scalar_section

    console.print()
    counter = f"[dim]{progress}[/] " if progress else ""
    console.rule(f"{counter}[bold cyan]{spec.title}[/]", style="cyan", align="left")
    if spec.help:
        console.print(f"[dim]{spec.help}[/]")

    if not spec.is_list:
        answers = {f.name: _prompt_field(f) for f in spec.fields}
        return build_scalar_section(spec, answers)

    instances: list[dict] = []
    while True:
        console.print(f"\n[bold]Instance #{len(instances) + 1}[/]")
        answers = {}
        instance_name = ""
        for f in spec.fields:
            val = _prompt_field(f, instance_name)
            answers[f.name] = val
            if f.name == "name":
                instance_name = str(val)
        instances.append(answers)
        if not Confirm.ask("Add another instance?", default=False):
            break
    return build_list_section(spec, instances)


def _print_init_banner(cfg_path: Path, exists: bool) -> None:
    """8-bit tower banner + where the config is going. Banner is skipped on
    no-colour or too-narrow terminals, where half-block art turns to noise."""
    from lib import banner

    console.print()
    if console.color_system and console.width >= banner.WIDTH:
        console.print(banner.render())
        console.print()
    console.print("[bold yellow]atc init[/]  [dim]·  air traffic control for your homelab — Proxmox, Docker, media & more[/]")
    state = "updating" if exists else "creating"
    console.print(f"[dim]{state} {cfg_path}[/]")
    if not exists:
        console.print("[dim]Moving from another machine? Ctrl-C and run "
                      "[/][cyan]atc import <file>[/][dim] instead.[/]")
    console.print()


@app.command("init")
def cmd_init(
    section: str | None = typer.Argument(
        None, help="Add/update a single section non-interactively selected upfront "
                    "(e.g. 'beszel'). Omit to pick from a menu."
    ),
    config_path_opt: Path | None = typer.Option(
        None, "--config", help="Path to config.yaml (default: $ATC_CONFIG, else ~/.config/atc/config.yaml, else alongside this install)"
    ),
) -> None:
    """Interactive setup wizard — pick which integrations to configure.

    Safe to re-run: existing config.yaml is preserved, you choose which
    sections to add or update, and nothing is overwritten without asking.
    Secrets are stored in the system keychain, never written to config.yaml
    in plaintext.
    """
    import yaml as _yaml

    from config import default_config_path
    from lib.config_sections import SECTIONS, merge_config, section_by_key

    cfg_path = (config_path_opt or default_config_path()).resolve()

    existing: dict = {}
    if cfg_path.exists():
        with open(cfg_path) as f:
            existing = _yaml.safe_load(f) or {}

    # Non-interactive single-section mode
    if section:
        console.print(f"[dim]{'Updating' if existing else 'Creating'} {cfg_path}[/]")
        spec = section_by_key(section)
        if spec is None:
            console.print(f"[red]Unknown section '{section}'.[/] Run 'atc init' with no argument to see the menu.")
            raise typer.Exit(1)
        result = _run_section_wizard(spec)
        merged = merge_config(existing, {spec.key: result})
        with open(cfg_path, "w") as f:
            _yaml.dump(merged, f, sort_keys=False, default_flow_style=False)
        console.print(f"\n[green]✓[/] Wrote [cyan]{spec.key}[/] to {cfg_path}")
        return

    # Interactive menu mode
    _print_init_banner(cfg_path, cfg_path.exists())
    _run_keyring_hardening_step()

    console.rule("[bold]Integrations[/]", style="cyan", align="left")
    console.print("[dim]Proxmox is required for atc to run at all; everything else is optional.[/]\n")

    menu = Table(box=box.SIMPLE_HEAD, show_header=True, header_style="dim", pad_edge=False)
    menu.add_column("#", justify="right", style="bold yellow")
    menu.add_column("Integration", min_width=24)
    menu.add_column("Status")
    choices: list[tuple] = []  # (index, spec, already_configured)
    configured = 0
    for i, spec in enumerate(SECTIONS, start=1):
        already = spec.key in existing
        configured += already
        marker = "[green]● configured[/]" if already else "[dim]○ not set[/]"
        req = " [red]required[/]" if spec.required_for_core else ""
        menu.add_row(str(i), f"{spec.title}{req}", marker)
        choices.append((i, spec, already))
    console.print(menu)
    console.print(f"[dim]{configured}/{len(SECTIONS)} configured.[/]")

    console.print(
        "[dim]Enter numbers separated by commas (e.g. 1,3,7), 'all', or 'q' to quit.[/]"
    )
    raw = Prompt.ask("Sections to configure")
    if raw.strip().lower() in ("q", "quit", ""):
        console.print("[dim]Aborted — no changes made.[/]")
        raise typer.Exit(0)

    if raw.strip().lower() == "all":
        selected = [spec for _, spec, _ in choices]
    else:
        selected = []
        for tok in raw.split(","):
            tok = tok.strip()
            if not tok.isdigit():
                continue
            idx = int(tok)
            match = next((spec for i, spec, _ in choices if i == idx), None)
            if match:
                selected.append(match)

    if not selected:
        console.print("[yellow]Nothing selected — no changes made.[/]")
        raise typer.Exit(0)

    updates: dict = {}
    for n, spec in enumerate(selected, start=1):
        updates[spec.key] = _run_section_wizard(spec, progress=f"{n}/{len(selected)}")

    merged = merge_config(existing, updates)
    with open(cfg_path, "w") as f:
        _yaml.dump(merged, f, sort_keys=False, default_flow_style=False)

    console.print()
    console.rule("[bold green]Cleared for takeoff[/]", style="green", align="left")
    console.print(f"[green]✓[/] Configured {len(selected)} section(s): "
                  f"{', '.join(s.title for s in selected)}")
    console.print(f"[dim]  → {cfg_path}[/]")
    console.print("[dim]Next: [/][cyan]atc get hosts[/][dim] to verify, [/][cyan]atc acars[/]"
                  "[dim] for the alert digest.[/]")


# ── config ────────────────────────────────────────────────────────────────────

config_app = typer.Typer(
    help="Check config.yaml without starting anything.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(config_app, name="config")


@config_app.command("validate")
def config_validate(
    config_path_opt: Path | None = typer.Option(
        None, "--config",
        help="Path to config.yaml (default: $ATC_CONFIG, else ~/.config/atc/config.yaml, else alongside this install)",
    ),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 on warnings too, not just errors."),
    output: str = typer.Option("table", "-o", "--output", help="table | json"),
    no_keyring: bool = typer.Option(
        False, "--no-keyring", help="Don't check keychain: references against the keyring.",
    ),
) -> None:
    """Which config.yaml atc uses, what it made of each section, and what it ignores.

    Finds keys atc doesn't recognise (dropped silently at runtime), missing
    required keys, bad values, keychain: references missing from the keyring
    (which otherwise surface as a `Secret needed:` prompt mid-command),
    plaintext secrets, and a world-readable file. Never prints secret values.

    Exit 1 on errors; with --strict, on warnings too.
    """
    from config import resolve_config_path, secrets_list
    from lib.config_validate import validate

    if output not in ("table", "json"):
        console.print(f"[red]Unknown --output '{output}' (expected table | json)[/]")
        raise typer.Exit(2)

    path, rule = resolve_config_path(config_path_opt)
    names: set[str] | None = None
    if not no_keyring:
        try:
            names = set(secrets_list())
        except Exception as e:  # keyring backend unavailable — say so, don't guess
            console.print(f"[yellow]⚠  keyring not readable ({e}); secret references not checked[/]",
                          highlight=False)
    rep = validate(path, rule, names)

    if output == "json":
        console.print_json(_json.dumps(rep.to_dict()))
        raise typer.Exit(rep.exit_code(strict))

    console.print(f"\n[bold]Config[/]  {rich_escape(rep.config_path)}  [dim](picked by {rule})[/]")
    if rep.sections:
        console.print("\n[bold]Sections[/]")
        marks = {"ok": "[green]✓[/]", "not set": "[dim]·[/]", "error": "[red]✗[/]",
                 "unknown": "[yellow]?[/]", "not checked": "[yellow]–[/]"}
        for s in rep.sections:
            detail = s.detail if s.status == "ok" else f"{s.status}" + (f" ({s.detail})" if s.detail else "")
            console.print(f"   {marks.get(s.status, ' ')} {s.name:<22} [dim]{rich_escape(detail)}[/]")

    if rep.findings:
        console.print("\n[bold]Findings[/]")
        icons = {"error": "[red]✗[/]", "warning": "[yellow]⚠[/]", "info": "[dim]i[/]"}
        for f in rep.findings:
            loc = f"line {f.line}: " if f.line else ""
            console.print(f"   {icons[f.level]} {loc}{rich_escape(f.message)}")
            if f.hint:
                console.print(f"      [dim]→ {rich_escape(f.hint)}[/]")
    else:
        console.print("\n[green]✓[/]  No findings.")

    console.print(f"\n[dim]{rep.errors} error(s) · {rep.warnings} warning(s)[/]\n")
    raise typer.Exit(rep.exit_code(strict))


# ── get ───────────────────────────────────────────────────────────────────────

get_app = typer.Typer(help="Query cluster state — nodes, VMs, LXCs, and all hosts", no_args_is_help=False, rich_markup_mode="rich")
app.add_typer(get_app, name="get")


@get_app.callback(invoke_without_command=True)
def get_all(
    ctx: typer.Context,
    tag: str | None = typer.Option(None, "-t", "--tag", help="Show detail for all hosts with this tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Show everything: Proxmox nodes and all hosts (VMs, LXCs, standalone).

    Use [cyan]-t <tag>[/] to show detail panels for all hosts matching a tag.
    """
    if ctx.invoked_subcommand is not None:
        return
    if json_flag:
        output = _Out.json

    # -t without a selector: detail panels for all matching guests
    if tag:
        run_get_detail("*", tag, output.value)
        return

    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    async def _fetch_all():
        ip_task = fetch_guest_ips(cfg.proxmox, cluster.guests)
        load_task = fetch_node_loads(cfg.proxmox, [n.name for n in cluster.nodes if n.online])
        beszel_task = fetch_beszel(cfg.beszel) if cfg.beszel else asyncio.sleep(0)
        ip_map, node_loads, beszel_raw = await asyncio.gather(ip_task, load_task, beszel_task)
        return ip_map, node_loads, beszel_raw or []

    with console.status("[bold]Fetching metrics…[/]"):
        ip_map, node_loads, beszel_systems = asyncio.run(_fetch_all())

    hosts = merge_hosts(cluster, beszel_systems, ip_map)

    if output == _Out.json:
        console.print_json(_json.dumps({
            "nodes": _nodes_to_json(cluster),
            "hosts": _hosts_to_json(hosts),
        }))
    elif output == _Out.wide:
        _render_cluster_grouped(cluster, hosts, node_loads)
    else:
        _render_cluster_grouped(cluster, hosts, node_loads)


@get_app.command("nodes")
def get_nodes(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List Proxmox hypervisor nodes."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching node status…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    if output == _Out.json:
        console.print_json(_json.dumps(_nodes_to_json(cluster)))
    elif output == _Out.wide:
        _render_nodes_wide(cluster)
    else:
        _render_nodes_table(cluster)


@get_app.command("vms")
def get_vms(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List virtual machines."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching VM status…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    with console.status("[bold]Fetching guest IPs…[/]"):
        ip_map = asyncio.run(fetch_guest_ips(cfg.proxmox, cluster.guests))

    if output == _Out.json:
        guests = _guests_to_json(cluster, "qemu", ip_map=ip_map)
        if label:
            guests = [g for g in guests if label.lower() in [t.lower() for t in (g.get("tags") or "").replace(",", ";").split(";") if t.strip()]]
        console.print_json(_json.dumps(guests))
    elif output == _Out.wide:
        _render_guests_wide(cluster, "qemu", ip_map=ip_map)
    else:
        _render_guests_table(cluster, "qemu", label_filter=label, ip_map=ip_map)


@get_app.command("lxcs")
def get_lxcs(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List LXC containers."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching LXC status…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    with console.status("[bold]Fetching guest IPs…[/]"):
        ip_map = asyncio.run(fetch_guest_ips(cfg.proxmox, cluster.guests))

    if output == _Out.json:
        guests = _guests_to_json(cluster, "lxc", ip_map=ip_map)
        if label:
            guests = [g for g in guests if label.lower() in [t.lower() for t in (g.get("tags") or "").replace(",", ";").split(";") if t.strip()]]
        console.print_json(_json.dumps(guests))
    elif output == _Out.wide:
        _render_guests_wide(cluster, "lxc", ip_map=ip_map)
    else:
        _render_guests_table(cluster, "lxc", label_filter=label, ip_map=ip_map)


@get_app.command("storage")
def get_storage(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List Proxmox storage pool capacity/usage (the datastores backing VM/LXC disks).

    Unlike the Disk column on [cyan]atc get nodes[/], which reflects the node's
    root filesystem, this shows the actual storage pools (local-lvm, ZFS, NFS, etc.)
    where guest virtual disks live — the thing that fills up when VMs run out of space.
    """
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    online_nodes = [n.name for n in cluster.nodes if n.online]
    with console.status("[bold]Fetching storage pools…[/]"):
        storages = asyncio.run(fetch_storage_status_async(cfg.proxmox, online_nodes))

    if output == _Out.json:
        console.print_json(_json.dumps(_storage_to_json(storages)))
    elif output == _Out.wide:
        _render_storage_table(storages, wide=True)
    else:
        _render_storage_table(storages, wide=False)


def _do_get_hosts(label: str | None, output: _Out) -> None:
    """Shared logic for 'get hosts', 'get ls', and 'ps' — avoids Typer OptionInfo default issue."""
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    async def _fetch_all():
        ip_task = fetch_guest_ips(cfg.proxmox, cluster.guests)
        load_task = fetch_node_loads(cfg.proxmox, [n.name for n in cluster.nodes if n.online])
        beszel_task = fetch_beszel(cfg.beszel) if cfg.beszel else asyncio.sleep(0)
        ip_map, node_loads, beszel_raw = await asyncio.gather(ip_task, load_task, beszel_task)
        return ip_map, node_loads, beszel_raw or []

    with console.status("[bold]Fetching metrics…[/]"):
        ip_map, node_loads, beszel_systems = asyncio.run(_fetch_all())

    hosts = merge_hosts(cluster, beszel_systems, ip_map)

    if label:
        lf = label.lower()
        hosts = [h for h in hosts if lf in [t for t in h.tags.replace(";", " ").split() if t]]

    if output == _Out.json:
        console.print_json(_json.dumps(_hosts_to_json(hosts)))
    elif output == _Out.wide:
        _render_hosts_wide(hosts)
    else:
        _render_cluster_grouped(cluster, hosts, node_loads)


@get_app.command("hosts")
def get_hosts(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List all hosts — Proxmox VMs, LXCs, and standalone Beszel-only hosts."""
    if json_flag:
        output = _Out.json
    _do_get_hosts(label, output)


@get_app.command("ls", hidden=True)
def get_ls(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Alias for 'get hosts'."""
    if json_flag:
        output = _Out.json
    _do_get_hosts(label, output)


# ── get <selector> — detail view (guests and nodes) ──────────────────────────

def _render_node_detail(node: NodeStatus) -> None:
    BAR_W = 24
    console.print()
    console.rule(f"[bold]⬡  {node.name}  ·  node[/]")
    console.print()

    dot_c = "green" if node.online else "red"
    status_str = "online" if node.online else "offline"
    status_c = "green" if node.online else "red"
    uptime_part = f"   [dim]up[/] {_fmt_uptime(node.uptime)}" if node.online else ""
    console.print(f"   [{dot_c}]●[/] [{status_c}]{status_str}[/]{uptime_part}")
    console.print()

    if node.online:
        cpu_c = _pct_color(node.cpu)
        console.print(
            f"   CPU    [{cpu_c}]{_bar_pct(node.cpu, BAR_W)}[/]"
            f"  [{cpu_c}]{node.cpu * 100:>3.0f}%[/]"
        )
        if node.mem_total:
            mem_pct = node.mem_used / node.mem_total
            mem_c = _pct_color(mem_pct)
            console.print(
                f"   Mem    [{mem_c}]{_bar_pct(mem_pct, BAR_W)}[/]"
                f"  [{mem_c}]{mem_pct * 100:>3.0f}%[/]"
                f"  [dim]{_fmt_bytes(node.mem_used)} / {_fmt_bytes(node.mem_total)}[/]"
            )
        if node.disk_total:
            disk_pct = node.disk_used / node.disk_total
            disk_c = _pct_color(disk_pct)
            console.print(
                f"   Disk   [{disk_c}]{_bar_pct(disk_pct, BAR_W)}[/]"
                f"  [{disk_c}]{disk_pct * 100:>3.0f}%[/]"
                f"  [dim]{_fmt_bytes(node.disk_used)} / {_fmt_bytes(node.disk_total)}[/]"
            )

    if node.error:
        console.print(f"\n   [red]Error: {node.error}[/]")

    console.print()
    console.rule()
    console.print()


def _render_guest_detail(detail: GuestDetail) -> None:
    BAR_W = 24
    kind = "LXC" if detail.type == "lxc" else "VM"
    icon = "📦" if detail.type == "lxc" else "🖥 "

    console.print()
    console.rule(f"[bold]{icon} {detail.name}  ·  {kind} #{detail.vmid}[/]")
    console.print()

    # ── Status line ───────────────────────────────────────────────────────────
    dot_c = "green" if detail.status == "running" else "dim"
    status_c = "green" if detail.status == "running" else "dim"
    console.print(
        f"   [{dot_c}]●[/] [{status_c}]{detail.status}[/]"
        f"   [dim]node[/] {detail.node}"
        f"   [dim]up[/] {_fmt_uptime(detail.uptime)}"
    )
    console.print()

    # ── Metrics with bars ─────────────────────────────────────────────────────
    cores_label = f"{detail.cpu_cores} core{'s' if detail.cpu_cores != 1 else ''}"
    cpu_c = _pct_color(detail.cpu_usage)
    console.print(
        f"   CPU    [{cpu_c}]{_bar_pct(detail.cpu_usage, BAR_W)}[/]"
        f"  [{cpu_c}]{detail.cpu_usage * 100:>3.0f}%[/]"
        f"  [dim]({cores_label})[/]"
    )

    if detail.mem_total:
        mem_pct = detail.mem_used / detail.mem_total
        mem_c = _pct_color(mem_pct)
        console.print(
            f"   Mem    [{mem_c}]{_bar_pct(mem_pct, BAR_W)}[/]"
            f"  [{mem_c}]{mem_pct * 100:>3.0f}%[/]"
            f"  [dim]{_fmt_bytes(detail.mem_used)} / {_fmt_bytes(detail.mem_total)}[/]"
        )

    if detail.disk_total:
        disk_pct = detail.disk_used / detail.disk_total
        disk_c = _pct_color(disk_pct)
        console.print(
            f"   Disk   [{disk_c}]{_bar_pct(disk_pct, BAR_W)}[/]"
            f"  [{disk_c}]{disk_pct * 100:>3.0f}%[/]"
            f"  [dim]{_fmt_bytes(detail.disk_used)} / {_fmt_bytes(detail.disk_total)}[/]"
        )

    console.print()

    # ── Network / info ────────────────────────────────────────────────────────
    if detail.ips:
        console.print(f"   [dim]IP(s)[/]  {'  '.join(detail.ips)}")
    else:
        console.print("   [dim]IP(s)[/]  [dim]—[/]")

    if detail.ostype:
        console.print(f"   [dim]OS[/]     {detail.ostype}")

    if detail.tags:
        console.print(f"   [dim]Tags[/]   {detail.tags.replace(';', ' ')}")

    if detail.error:
        console.print(f"\n   [red]Error: {detail.error}[/]")

    console.print()
    console.rule()
    console.print()


def _guest_detail_to_json(detail: GuestDetail) -> dict:
    return {
        "vmid": detail.vmid,
        "name": detail.name,
        "node": detail.node,
        "type": detail.type,
        "status": detail.status,
        "cpu_usage": round(detail.cpu_usage, 4),
        "cpu_cores": detail.cpu_cores,
        "mem_used": detail.mem_used,
        "mem_total": detail.mem_total,
        "disk_used": detail.disk_used,
        "disk_total": detail.disk_total,
        "ips": detail.ips,
        "uptime": detail.uptime,
        "tags": detail.tags,
        "ostype": detail.ostype,
        **({"error": detail.error} if detail.error else {}),
    }


def run_get_detail(selector: str, tag: str | None, output: str = "table") -> None:
    """Resolve selector → node or guest(s) and render detail panel(s).

    Called from main.py's patched 'get' group for unknown subcommand names,
    and also from the get_all callback when -t is used without a subcommand.
    """
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    # Node match takes priority (nodes have no VMID)
    sel_lower = selector.lower()
    node_match = next((n for n in cluster.nodes if n.name.lower() == sel_lower), None)
    if node_match:
        if output == "json":
            console.print_json(_json.dumps({
                "name": node_match.name, "online": node_match.online,
                "cpu": round(node_match.cpu, 4),
                "mem_used": node_match.mem_used, "mem_total": node_match.mem_total,
                "disk_used": node_match.disk_used, "disk_total": node_match.disk_total,
                "uptime": node_match.uptime,
            }))
        else:
            _render_node_detail(node_match)
        return

    # Guest match
    matched = _resolve_guests(cluster, selector, label=tag)
    if not matched:
        hint = f" with tag '{tag}'" if (tag and not selector) else f" matching '{selector}'"
        console.print(f"[yellow]No hosts found{hint}.[/]")
        raise SystemExit(1)

    results: list[GuestDetail] = []
    for g in matched:
        with console.status(f"[bold]Fetching details for {g.name}…[/]"):
            results.append(fetch_guest_detail(cfg.proxmox, g.node, g.vmid, g.type))

    if output == "json":
        console.print_json(_json.dumps([_guest_detail_to_json(d) for d in results]))
    else:
        for detail in results:
            _render_guest_detail(detail)


def run_update_hosts(
    selector: str,
    tag: str | None,
    yes: bool = False,
    verbose: bool = False,
) -> None:
    """Resolve selector → running guest(s) and run apt upgrade via SSH.

    Called from main.py's patched 'update' group for unknown subcommand names,
    and also from the update_hosts Typer command.
    """
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    matched = _resolve_guests(cluster, selector, tag, require_status="running")
    if not matched:
        hint = f" with tag {repr(tag)}" if tag else ""
        console.print(f"[yellow]No running guests found matching '{selector}'{hint}[/]")
        raise SystemExit(1)

    with console.status("[bold]Resolving guest IPs…[/]"):
        # Keyed by vmid, not name — Proxmox guest names aren't unique across a
        # cluster (e.g. every community-script Pi-hole LXC is named "pihole"),
        # so a name-keyed dict silently collapses distinct guests onto one IP.
        ips = {g.vmid: get_node_ip(cfg.proxmox, g.node, g.vmid, g.type) for g in matched}

    # Separate HA OS guest (matched by IP) from regular apt targets
    ha_guest: GuestInfo | None = None
    ssh_guests: list[GuestInfo] = []
    for g in matched:
        if cfg.ha and ips.get(g.vmid) == cfg.ha.host:
            ha_guest = g
        else:
            ssh_guests.append(g)

    targets = []
    for g in ssh_guests:
        user = cfg.ssh.guest_user(g.name)
        if user is None:
            user = Prompt.ask(
                f"SSH user for [cyan]{g.name}[/]",
                default=cfg.ssh.default_user,
            )
            save_guest_user(cfg.config_path, g.name, user)
            cfg.ssh.guest_users[g.name] = user
        custom = cfg.ssh.guest_update_cmd(g.name)
        targets.append(UpdateTarget(
            name=f"{g.name} [dim]({'lxc' if g.type == 'lxc' else 'vm'} #{g.vmid} @ {g.node})[/dim]",
            host=ips[g.vmid] or g.name,
            user=user,
            update_cmd=custom.cmd if custom else None,
            update_cmd_headless=custom.headless if custom else False,
            update_cmd_use_sudo=custom.use_sudo if custom else True,
        ))

    if targets:
        _confirm_and_update(targets, cfg, yes, verbose=verbose)

    if ha_guest:
        _update_ha_via_api(ha_guest, cfg, yes)


def run_backup_run(
    selector: str,
    tag: str | None,
    storage: str | None = None,
    yes: bool = False,
) -> None:
    """Resolve selector → running guest(s) and trigger vzdump backups.

    Called from main.py's patched 'backup' group for unknown subcommand names,
    and also from the backup_run Typer command.
    """
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    matched = _resolve_guests(cluster, selector, tag, require_status="running")
    if not matched:
        console.print(f"[yellow]No running guests found matching '{selector}'[/]")
        raise SystemExit(1)

    console.print("\nGuests to back up:")
    for g in matched:
        kind = "lxc" if g.type == "lxc" else "vm"
        console.print(f"  [cyan]•[/] {g.name} [dim]({kind} #{g.vmid} @ {g.node})[/]")

    if not yes and not Confirm.ask(f"\nBack up {len(matched)} guest(s)?"):
        raise SystemExit(0)

    for g in matched:
        stor = storage
        if not stor:
            with console.status(f"[bold]Finding backup storage on {g.node}…[/]"):
                stor = find_backup_storage(cfg.proxmox, g.node)
            if not stor:
                console.print(f"[red]✗[/] {g.name} — no backup storage found on {g.node}")
                continue

        with console.status(f"[bold]Backing up {g.name} → {stor}…[/]"):
            upid = backup_guest(cfg.proxmox, g.node, g.vmid, stor)
        if upid:
            console.print(f"[green]✓[/] {g.name} — task started [dim]({upid})[/]")
        else:
            console.print(f"[red]✗[/] {g.name} — failed to start backup")


# ── ps (alias: get hosts) ─────────────────────────────────────────────────────

@app.command("ps", hidden=False)
def ps_cmd(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List all hosts — VMs, LXCs, and standalone hosts. [dim](alias: get hosts)[/dim]"""
    if json_flag:
        output = _Out.json
    _do_get_hosts(label, output)


# ── start / stop / restart ────────────────────────────────────────────────────

def _power_action(
    selector: str,
    label: str | None,
    yes: bool,
    require_status: str | None,
    verb: str,
    action_fn,
) -> None:
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    matched = _resolve_guests(cluster, selector, label, require_status)
    if not matched:
        hint = f" with status '{require_status}'" if require_status else ""
        console.print(f"[yellow]No guests found matching '{selector}'{hint}[/]")
        raise typer.Exit(1)

    if verb in ("restart", "stop"):
        pihole_label_by_node = {p.name.lower(): p.name for p in cfg.pihole_instances}
        dns_hits = [
            pihole_label_by_node.get(g.node.lower(), f"{g.name} @ {g.node}")
            for g in matched
            if "pihole" in g.name.lower() or "pihole" in _guest_tags(g) or "adblock" in _guest_tags(g)
        ]
        if dns_hits:
            console.print(
                f"\n[bold red]⚠  DNS server(s) in this batch: {', '.join(dns_hits)}[/] — "
                "clients pointed at it will lose DNS resolution while it's down."
            )

    console.print(f"\nGuests to {verb}:")
    for g in matched:
        kind = "lxc" if g.type == "lxc" else "vm"
        console.print(f"  [cyan]•[/] {g.name} [dim]({kind} #{g.vmid} @ {g.node})[/]")

    if not yes and not Confirm.ask(f"\n{verb.capitalize()} {len(matched)} guest(s)?"):
        raise typer.Exit(0)

    for g in matched:
        with console.status(f"[bold]{verb.capitalize()}ing {g.name}…[/]"):
            ok = action_fn(cfg.proxmox, g.node, g.vmid, g.type)
        icon = "[green]✓[/]" if ok else "[red]✗[/]"
        result = f"{verb} issued" if ok else "failed"
        console.print(f"{icon} {g.name} — {result}")


@app.command("start")
def cmd_start(
    selector: str = typer.Argument(..., help="Name, tag, VMID, or '*'"),
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Start stopped guest(s)."""
    _power_action(selector, label, yes, "stopped", "start", start_guest)


@app.command("stop")
def cmd_stop(
    selector: str = typer.Argument(..., help="Name, tag, VMID, or '*'"),
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Gracefully shut down guest(s)."""
    _power_action(selector, label, yes, "running", "stop", stop_guest)


@app.command("restart")
def cmd_restart(
    selector: str = typer.Argument(..., help="Name, tag, VMID, or '*'"),
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Restart running guest(s)."""
    _power_action(selector, label, yes, "running", "restart", restart_guest)


# ── reboot (rolling node reboots) ─────────────────────────────────────────────

reboot_app = typer.Typer(
    help="Rolling reboots of Proxmox nodes, one at a time",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(reboot_app, name="reboot")


@reboot_app.command("nodes")
def reboot_nodes(
    order: list[str] = typer.Argument(
        None, help="Starting reboot order, e.g. 'pve1 pve2 pve3' or 'pve1,pve2,pve3'. "
                   "Omit to start from all online nodes. You can reorder before starting."),
    wait: str = typer.Option(
        "10m", "--wait", "-w",
        help="Settle time between nodes, after the previous node's guests are all back (e.g. 90s, 10m)"),
    pause: bool = typer.Option(
        True, "--pause/--no-pause",
        help="Ask before each next node (default). --no-pause continues automatically after --wait."),
    boot_timeout: str = typer.Option("20m", "--boot-timeout", help="Give up if a node is not back within this long"),
    guest_timeout: str = typer.Option(
        "15m", "--guest-timeout",
        help="Give up if previously running guests aren't running again within this long"),
    poll: str = typer.Option("15s", "--poll", help="Status poll interval"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan and pre-flight checks, reboot nothing"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the plan editor and start confirmation"),
) -> None:
    """Reboot Proxmox nodes one at a time, interactively.

    Shows the plan and lets you reorder it before anything happens. Then for
    each node: check quorum and that every other node is online, reboot it
    through a [italic]different[/] node's API, wait until it is back, wait until
    every guest that was running before is running again, wait [bold]--wait[/],
    and [bold]ask before the next node[/] (continue, reorder, skip, or stop).
    Any failure stops the rollout and leaves the remaining nodes alone.

    Plan editor commands: [cyan]3 1 2[/] or names (new order), [cyan]up N[/],
    [cyan]down N[/], [cyan]mv N P[/], [cyan]rm N[/], [cyan]add NAME[/],
    [cyan]w 5m[/] (wait), Enter to start, [cyan]q[/] to quit.

    Uses the Proxmox API token (needs Sys.PowerMgmt); no SSH.

    Examples:
      [cyan]atc reboot nodes[/]                          [dim]# edit order, confirm each node[/]
      [cyan]atc reboot nodes pve1 pve2 pve3 -w 5m[/]
      [cyan]atc reboot nodes pve1 pve2 -y --no-pause[/]   [dim]# unattended[/]
      [cyan]atc reboot nodes --dry-run[/]
    """
    from lib.loki import parse_duration
    from lib.node_reboot import (
        ProxmoxNodeApi, RebootError, RebootPlan, api_host_for, apply_edit, fmt_secs,
        preflight, resolve_order, run_rolling_reboot, split_order,
    )
    import socket

    try:
        settle_s, boot_s, guest_s, poll_s = (parse_duration(v) for v in (wait, boot_timeout, guest_timeout, poll))
    except ValueError as e:
        econsole.print(f"[red]{e}[/]")
        raise typer.Exit(2) from None
    if poll_s < 1:
        econsole.print("[red]--poll must be at least 1s[/]")
        raise typer.Exit(2)
    interactive = _interactive()
    if not dry_run and pause and not interactive:
        econsole.print("[yellow]Non-interactive session: pass --no-pause (and -y) to run unattended.[/]")
        raise typer.Exit(2)

    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    if len(cluster.nodes) == 1 and cluster.nodes[0].name == "cluster" and cluster.nodes[0].error:
        econsole.print(f"[red]Proxmox API unreachable:[/] {cluster.nodes[0].error}")
        raise typer.Exit(1)

    known = [n.name for n in cluster.nodes]
    online = {n.name for n in cluster.nodes if n.online}
    uptime = {n.name: n.uptime for n in cluster.nodes}
    running_by_node: dict[str, list[GuestInfo]] = {n: [] for n in known}
    for g in cluster.guests:
        if g.status == "running" and g.node in running_by_node:
            running_by_node[g.node].append(g)

    try:
        nodes = resolve_order(split_order(order or []) or sorted(online), known, online)
    except RebootError as e:
        econsole.print(f"[red]{e}[/]")
        raise typer.Exit(2) from None

    # The machine running atc may itself be a guest on one of these nodes.
    me = socket.gethostname().split(".")[0].lower()
    host_node = next((n for n in known for g in running_by_node[n] if g.name.lower() == me), None)

    def self_last_problem(seq: list[str]) -> str:
        if host_node in seq and seq[-1] != host_node:
            return (f"this machine ({me}) runs on {host_node}; rebooting it mid-rollout kills atc. "
                    f"Put {host_node} last, or run from another machine.")
        return ""

    pihole_names = {p.name.lower() for p in cfg.pihole_instances}

    def show_plan(seq: list[str], title: str = "Rolling reboot plan") -> None:
        t = Table(title=title, box=box.SIMPLE_HEAD, title_justify="left")
        for col in ("#", "Node", "Uptime", "Guests", "Notes"):
            t.add_column(col)
        for i, n in enumerate(seq, 1):
            guests = running_by_node[n]
            notes = []
            if n.lower() in pihole_names or any(
                    "pihole" in g.name.lower() or "pihole" in _guest_tags(g) for g in guests):
                notes.append("[yellow]Pi-hole: DNS blip[/]")
            if n == host_node:
                notes.append(f"[yellow]hosts this machine ({me})[/]")
            names = ", ".join(sorted(g.name for g in guests)) or "none"
            t.add_row(str(i), f"[cyan]{n}[/]", fmt_secs(uptime.get(n, 0)),
                      f"{len(guests)} [dim]{names}[/]", " · ".join(notes))
        console.print(t)
        console.print(f"  [dim]between nodes: guests back + {fmt_secs(settle_s)} settle"
                      f"{', then ask' if pause else ', then continue automatically'}"
                      f" · timeouts boot {fmt_secs(boot_s)}, guests {fmt_secs(guest_s)}[/]")

    edit_help = ("[dim]Enter = start · new order: [cyan]3 1 2[/] or names · [cyan]up N[/] · [cyan]down N[/] · "
                 "[cyan]mv N P[/] · [cyan]rm N[/] · [cyan]add NAME[/] · [cyan]w 5m[/] · [cyan]q[/] = quit[/]")

    # ── plan editor ──
    if interactive and not yes:
        while True:
            show_plan(nodes)
            problem = self_last_problem(nodes)
            if problem:
                console.print(f"  [red]✗ {problem}[/]")
            console.print(edit_help)
            text = Prompt.ask("plan", default="", show_default=False).strip()
            if text.lower() in ("q", "quit", "exit"):
                raise typer.Exit(0)
            if not text:
                if problem:
                    continue
                break
            try:
                if text.lower().split()[0] in ("w", "wait"):
                    settle_s = parse_duration(text.split(None, 1)[1] if len(text.split()) > 1 else "")
                else:
                    nodes = apply_edit(nodes, text, known, online)
            except (RebootError, ValueError) as e:
                console.print(f"  [red]{e}[/]")
    else:
        show_plan(nodes)
        problem = self_last_problem(nodes)
        if problem:
            econsole.print(f"[red]{problem}[/]")
            raise typer.Exit(2)

    def api_for(node: str) -> ProxmoxNodeApi:
        host = api_host_for(node, [k for k in known if k in online], cfg.proxmox.host, cfg.ssh.node_host)
        return ProxmoxNodeApi(cfg.proxmox, host)

    if dry_run:
        try:
            preflight(api_for(nodes[0]), nodes[0], known)
            console.print("\n[green]✓[/] Pre-flight OK (quorate, all nodes online). Dry run: nothing rebooted.")
        except Exception as e:
            console.print(f"\n[red]✗ Pre-flight failed:[/] {e}")
            raise typer.Exit(1) from None
        return

    if not _confirm(f"\nReboot [cyan]{nodes[0]}[/] first ({len(nodes)} node(s) in plan)?", yes):
        raise typer.Exit(0)

    status = console.status("")
    status.start()

    def on_event(node: str, kind: str, d: dict) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        if kind == "rebooting":
            status.update(f"[bold]{node}[/]: reboot requested")
            console.print(f"[dim]{ts}[/] ⟳ {node}: rebooting ({len(d['guests'])} guest(s) to bring back)")
        elif kind == "boot_wait":
            state = "booting" if not d["reachable"] else "shutting down"
            status.update(f"[bold]{node}[/]: {state}… {fmt_secs(d['elapsed'])}")
        elif kind == "booted":
            console.print(f"[dim]{ts}[/] ↑ {node}: back after {fmt_secs(d['seconds'])}")
        elif kind == "guest_wait":
            miss = d["missing"]
            status.update(f"[bold]{node}[/]: waiting for {len(miss)} guest(s): {', '.join(miss[:5])}"
                          f"{'…' if len(miss) > 5 else ''} ({fmt_secs(d['elapsed'])})")
        elif kind == "done":
            console.print(f"[dim]{ts}[/] [green]✓[/] {node}: {d['guests']} guest(s) running "
                          f"(+{fmt_secs(d['guests_s'])})")
        elif kind == "settle":
            status.update(f"Settling before [bold]{d['next']}[/]: {fmt_secs(d['left'])} left "
                          f"[dim](Ctrl-C stops before the next node)[/]")

    def before_next(done_node: str, remaining: list[str]) -> list[str] | None:
        if not pause:
            return remaining
        status.stop()
        try:
            while True:
                show_plan(remaining, title=f"{done_node} done. Remaining")
                problem = self_last_problem(remaining)
                if problem:
                    console.print(f"  [red]✗ {problem}[/]")
                console.print(f"[dim]Enter = reboot [cyan]{remaining[0]}[/] now · reorder: [cyan]2 1[/] or names · "
                              "[cyan]up N[/] · [cyan]mv N P[/] · [cyan]rm N[/] · [cyan]q[/] = stop here[/]")
                text = Prompt.ask("next", default="", show_default=False).strip()
                if text.lower() in ("q", "quit", "stop", "exit"):
                    return None
                if not text:
                    if problem:
                        continue
                    return remaining
                try:
                    if text.lower().startswith("add"):
                        raise RebootError("can't add nodes mid-rollout; run again afterwards")
                    remaining = apply_edit(remaining, text, remaining, set(remaining))
                except RebootError as e:
                    console.print(f"  [red]{e}[/]")
        finally:
            status.start()

    try:
        results = run_rolling_reboot(
            RebootPlan(nodes, settle_s, boot_s, guest_s, poll_s), known, api_for,
            on_event=on_event, before_next=before_next,
        )
    except KeyboardInterrupt:
        status.stop()
        econsole.print("\n[yellow]Interrupted. A reboot already requested keeps going; "
                       "nodes not yet started were left alone. Check with [cyan]atc get nodes[/].[/]")
        raise typer.Exit(130) from None
    status.stop()

    t = Table(title="Rolling reboot", box=box.SIMPLE_HEAD)
    for col in ("Node", "Result", "Boot", "Guests", "Detail"):
        t.add_column(col)
    for r in results:
        res = "[green]✓ done[/]" if r.ok else ("[dim]skipped[/]" if r.stage == "skipped" else f"[red]✗ {r.stage}[/]")
        detail = r.detail + (f": {', '.join(r.missing_guests)}" if r.missing_guests else "")
        t.add_row(r.node, res, fmt_secs(r.boot_s) if r.boot_s else "—",
                  fmt_secs(r.guests_s) if r.ok or r.missing_guests else "—", detail)
    console.print(t)
    if any(not r.ok and r.stage != "skipped" for r in results):
        raise typer.Exit(1)


# ── update ────────────────────────────────────────────────────────────────────

update_app = typer.Typer(
    help="Run apt updates on nodes, VMs, or LXCs",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(update_app, name="update")


@update_app.command("nodes")
def update_nodes(
    name: str = typer.Argument("all", help="Node name or 'all'"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show full apt output"),
) -> None:
    """Run apt upgrade on Proxmox hypervisor nodes.

    SSH hostname resolved via [bold]node_host_pattern[/] in config.yaml
    (default: [cyan]{name}[/], e.g. [cyan]pve-{name}.local.example.com[/]).
    """
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    online = [n for n in cluster.nodes if n.online]

    if name == "all":
        matched = online
    else:
        matched = [n for n in online if n.name.lower() == name.lower()]
        if not matched:
            matched = [n for n in online if name.lower() in n.name.lower()]

    if not matched:
        console.print(f"[yellow]No online node found matching '{name}'[/]")
        raise typer.Exit(1)

    targets = [
        UpdateTarget(name=n.name, host=cfg.ssh.node_host(n.name), user=cfg.ssh.default_user)
        for n in matched
    ]
    _confirm_and_update(targets, cfg, yes, verbose=verbose)
    console.print(
        "\n[dim]Node reboots: one at a time, never overlapping — "
        "[cyan]atc reboot nodes <order> --wait 10m[/][/]"
    )


@update_app.command("hosts")
def update_hosts(
    selector: str = typer.Argument("*", help="Name (substring), tag, VMID, or '*' for all"),
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag (alternative to selector)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show full apt output"),
) -> None:
    """Run apt upgrade on VMs and LXC containers.

    [bold]Selector[/] can be:
      [cyan]*[/]        — all running guests
      [cyan]101[/]      — guest by VMID
      [cyan]pihole[/]   — name substring [dim]or[/] exact tag match

    [bold]-l / --label[/] filters by tag (can combine with [cyan]*[/] selector).
    """
    run_update_hosts(selector, label, yes, verbose)


@update_app.command("set-cmd")
def update_set_cmd(
    guest: str = typer.Argument(..., help="Guest name (must match exactly, e.g. 'pihole')"),
    cmd: str = typer.Argument(..., help="Custom update command to run after apt (e.g. 'update')"),
    headless: bool = typer.Option(False, "--headless", help="Stream output instead of handing off a PTY"),
    no_sudo: bool = typer.Option(False, "--no-sudo", help="Run WITHOUT sudo — required for user-level tools that refuse root (e.g. Homebrew)"),
) -> None:
    """Register a custom post-apt update command for a guest.

    Community-script LXCs (Pi-hole, AdGuard, etc.) ship their own updater
    that refreshes both packages and the project repo. Register it here so
    [bold]atc update hosts[/] runs it after the normal apt pass.

    Use [bold]--headless[/] when the script supports unattended mode (no TUI wizard),
    so atc streams the output inline instead of handing off the terminal.

    By default the command runs via [bold]sudo[/] when the guest's SSH user isn't
    root (matches the apt pass). Pass [bold]--no-sudo[/] for tools like Homebrew
    that refuse to run as root/sudo — the command then runs as the guest's plain
    SSH user instead.

    Example:
      [cyan]atc update set-cmd pihole "pihole updatePihole --unattended" --headless[/]
      [cyan]atc update set-cmd adguard update[/]   [dim]# interactive TUI — no flag[/]
      [cyan]atc update set-cmd hermes-host "brew update && brew upgrade" --headless --no-sudo[/]
    """
    cfg = _load()
    save_guest_update_cmd(cfg.config_path, guest, cmd, headless=headless, use_sudo=not no_sudo)
    mode = "[green]headless[/] (streamed)" if headless else "[yellow]interactive[/] (PTY handoff)"
    sudo_note = "[dim](no sudo)[/]" if no_sudo else "[dim](sudo if non-root user)[/]"
    console.print(f"[green]✓[/] Saved: [cyan]{guest}[/] → [bold]{cmd}[/] ({mode}) {sudo_note}")
    console.print(f"[dim]Next [bold]atc update hosts {guest}[/bold] will run apt, then [bold]{cmd}[/bold].[/]")


@update_app.command("remove-cmd")
def update_remove_cmd(
    guest: str = typer.Argument(..., help="Guest name whose custom update command should be removed"),
) -> None:
    """Remove a guest's custom post-apt update command.

    After removal, [bold]atc update hosts[/] will only run the standard apt pass for that guest.

    Example:
      [cyan]atc update remove-cmd plex[/]
    """
    cfg = _load()
    removed = remove_guest_update_cmd(cfg.config_path, guest)
    if removed:
        console.print(f"[green]✓[/] Removed custom update command for [cyan]{guest}[/].")
    else:
        console.print(f"[yellow]![/] No custom update command found for [cyan]{guest}[/].")


def _parse_exit(lines: list[str]) -> bool:
    """Return True if the update command exited 0 (reads __ATC_EXIT__:N marker)."""
    for line in reversed(lines):
        if line.startswith(_EXIT_MARKER + ":"):
            return line.split(":", 1)[1].strip() == "0"
    return False  # marker missing = SSH error or unexpected termination


def _confirm_and_update(targets: list[UpdateTarget], cfg: Config, yes: bool, verbose: bool = False) -> None:
    console.print("\nTargets to update:")
    for t in targets:
        if t.update_cmd:
            mode = "headless" if t.update_cmd_headless else "interactive"
            extra = f" [dim]+ [cyan]{t.update_cmd}[/cyan] ({mode})[/dim]"
        else:
            extra = ""
        console.print(f"  [cyan]•[/] {t.name}{extra}")

    if not yes:
        if not Confirm.ask(f"\nRun apt upgrade on {len(targets)} target(s)?"):
            raise typer.Exit(0)

    base_cmd = _UPDATE_CMD_VERBOSE if verbose else _UPDATE_CMD_QUIET

    def _cmd_for(target: UpdateTarget) -> str:
        if target.user != "root":
            return f"sudo bash -c '{base_cmd}'"
        return base_cmd

    # (target, success, needs_reboot reason ("" = no), failed_units, output_lines)
    results: list[tuple[UpdateTarget, bool, str, list[str], list[str]]] = []

    async def _post_checks(target: UpdateTarget) -> tuple[str, list[str]]:
        # Kernel-vs-running compare + Ubuntu flag; the flag alone misses Proxmox/Debian.
        reboot_r = await run_command(target.host, REBOOT_CHECK_CMD, cfg.ssh, user=target.user)
        failed_r = await run_command(
            target.host,
            "systemctl --failed --no-legend 2>/dev/null | awk '{print ($1~/\\./) ? $1 : $2}'",
            cfg.ssh, user=target.user,
        )
        needs_reboot = parse_reboot_check(reboot_r.stdout)
        _NOISE_UNITS = {"motd-news.service", "apt-news.service", "ua-timer.service"}
        failed_units = [
            u for u in failed_r.stdout.strip().splitlines()
            if u and u not in _NOISE_UNITS
        ]
        return needs_reboot, failed_units

    async def _run_all() -> None:
        if verbose:
            for target in targets:
                guest_name = Text.from_markup(target.name).plain
                console.rule(f"[bold]{guest_name}[/] [dim]({target.host})[/]")
                lines: list[str] = []
                async for line in stream_command(target.host, _cmd_for(target), cfg.ssh, user=target.user):
                    lines.append(line)
                    if line.startswith(_EXIT_MARKER):
                        break
                    console.print(f"  {line}")
                success = _parse_exit(lines)
                needs_reboot, failed_units = await _post_checks(target)
                icon = "❌" if not success or failed_units else ("⚠️ " if needs_reboot else "✅")
                console.print(f"\n{icon} {guest_name} ({target.host}) done\n")
                results.append((target, success, needs_reboot, failed_units, lines))
        else:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(bar_width=20),
                MofNCompleteColumn(),
                TextColumn("[dim]{task.fields[status]}"),
                console=console,
            ) as progress:
                overall = progress.add_task(
                    f"[bold]Updating {len(targets)} host(s)", total=len(targets), status=""
                )
                for target in targets:
                    guest_name = Text.from_markup(target.name).plain
                    htask = progress.add_task(
                        f"  [cyan]{guest_name}[/] [dim]({target.host})[/]", total=None, status="connecting…"
                    )
                    lines2: list[str] = []
                    short = ""
                    async for line in stream_command(target.host, _cmd_for(target), cfg.ssh, user=target.user):
                        lines2.append(line)
                        if line.startswith(_EXIT_MARKER):
                            break
                        short = line.strip()[:70]
                        if short:
                            progress.update(htask, status=short)
                    success = _parse_exit(lines2)
                    needs_reboot, failed_units = await _post_checks(target)
                    icon = "❌" if not success or failed_units else ("⚠️ " if needs_reboot else "✅")
                    # Pull the finished host out of the live region and print it as a
                    # permanent scrollback line — on short terminals the live Progress
                    # region can only render a bounded number of rows, so leaving
                    # completed hosts stacked inside it causes them to disappear/flicker.
                    progress.remove_task(htask)
                    progress.console.print(f"  {icon} [cyan]{guest_name}[/] [dim]({target.host})[/] — {short if not success else 'done'}")
                    progress.advance(overall)
                    results.append((target, success, needs_reboot, failed_units, lines2))

    asyncio.run(_run_all())

    # Phase 2 — run custom update commands (headless streamed or interactive PTY)
    # Maps plain guest name → exit code
    custom_results: dict[str, int] = {}
    custom_targets = [t for t in targets if t.update_cmd]

    async def _run_headless_custom(t: UpdateTarget, cprogress: Progress | None = None, ctask: TaskID | None = None) -> int:
        """Stream a headless custom command, return exit code."""
        cmd = f"{{ TERM=xterm-256color {t.update_cmd}; }} 2>&1; echo {_EXIT_MARKER}:$?"
        if t.user != "root" and t.update_cmd_use_sudo:
            cmd = f"sudo bash -c '{cmd}'"
        lines: list[str] = []
        async for line in stream_command(t.host, cmd, cfg.ssh, user=t.user):
            lines.append(line)
            if line.startswith(_EXIT_MARKER):
                break
            short = line.strip()[:70]
            if short:
                if cprogress is not None and ctask is not None:
                    # Live status line only — printing every line to scrollback
                    # AND updating the live region at once is what made this look
                    # like fast-flickering duplicate output.
                    cprogress.update(ctask, status=short)
                else:
                    console.print(f"  [dim]{short}[/]")
        return 0 if _parse_exit(lines) else 1

    if custom_targets:
        headless = [t for t in custom_targets if t.update_cmd_headless]
        interactive = [t for t in custom_targets if not t.update_cmd_headless]

        if headless:
            console.print(f"\n[bold]Running headless custom update(s) on {len(headless)} host(s)…[/bold]")
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                TimeElapsedColumn(),
                TextColumn("[dim]{task.fields[status]}"),
                console=console,
            ) as cprogress:
                for t in headless:
                    guest_name = Text.from_markup(t.name).plain
                    cprogress.console.rule(f"[bold]{guest_name}[/] — [cyan]{t.update_cmd}[/]")
                    ctask = cprogress.add_task(f"  [cyan]{guest_name}[/]", total=None, status="connecting…")
                    rc = asyncio.run(_run_headless_custom(t, cprogress, ctask))
                    custom_results[guest_name] = rc
                    icon = "✅" if rc == 0 else "❌"
                    # Pull the finished host out of the live region — same reasoning
                    # as the apt phase: a short terminal can only render a bounded
                    # number of live rows, so stacking finished hosts inside the
                    # Progress display causes them to disappear/flicker.
                    cprogress.remove_task(ctask)
                    cprogress.console.rule(f"{icon} [bold]{guest_name}[/] — [cyan]{t.update_cmd}[/] done")

        if interactive:
            console.print(
                f"\n[bold]Running interactive custom update(s) on "
                f"{len(interactive)} host(s) — terminal handed off for each:[/bold]"
            )
            for t in interactive:
                guest_name = Text.from_markup(t.name).plain
                console.rule(f"[bold]{guest_name}[/] — [cyan]{t.update_cmd}[/]")
                ssh_args = ["ssh"]
                key = cfg.ssh.expanded_key_file
                if key:
                    ssh_args += ["-i", key]
                if not cfg.ssh.verify_host_keys:
                    ssh_args += ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
                ssh_args += ["-t", f"{t.user}@{t.host}", f"TERM=xterm-256color {t.update_cmd}"]
                proc = subprocess.run(ssh_args)
                custom_results[guest_name] = proc.returncode
                icon = "✅" if proc.returncode == 0 else "❌"
                console.rule(f"{icon} [bold]{guest_name}[/] — [cyan]{t.update_cmd}[/] done")

    _print_update_summary(results, cfg, custom_results=custom_results)


def _print_update_summary(
    results: list[tuple[UpdateTarget, bool, bool, list[str], list[str]]],
    cfg: Config,
    custom_results: dict[str, int] | None = None,
) -> None:
    custom_results = custom_results or {}
    has_custom = any(t.update_cmd for t, *_ in results)

    table = Table(title="Update Summary", box=box.ROUNDED)
    table.add_column("Guest", style="cyan")
    table.add_column("IP")
    table.add_column("apt", justify="center")
    if has_custom:
        table.add_column("custom cmd", justify="center")
    table.add_column("Reboot", justify="center")
    table.add_column("Failed Units")

    for target, success, needs_reboot, failed_units, _lines in results:
        guest_name = Text.from_markup(target.name).plain
        apt_icon = "✅" if success and not failed_units else "❌"
        row = [guest_name, target.host, apt_icon]
        if has_custom:
            if target.update_cmd:
                rc = custom_results.get(guest_name)
                row.append("✅" if rc == 0 else ("❌" if rc is not None else "—"))
            else:
                row.append("—")
        row += ["⚠️  yes" if needs_reboot else "—", ", ".join(failed_units) if failed_units else "—"]
        table.add_row(*row)

    console.print()
    console.print(table)

    for target, success, needs_reboot, failed_units, output_lines in results:
        guest_name = Text.from_markup(target.name).plain
        user = target.user
        if not success and not failed_units:
            # Show last few non-empty output lines as the error context
            relevant = [l for l in output_lines if l.strip() and not l.startswith(_EXIT_MARKER)][-8:]
            if relevant:
                console.print(f"\n[red]❌  {guest_name} ({target.host}) — last output:[/]")
                for l in relevant:
                    console.print(f"    [dim]{l}[/]")
                if any(is_auth_failure(ln) for ln in relevant):
                    short = guest_name.split(" (")[0]
                    console.print(f"    [yellow]→ {auth_failure_hint(user, short)}[/]")
        if needs_reboot:
            console.print(f"\n[yellow]⚠️  {guest_name} requires a reboot[/] [dim]({needs_reboot})[/]")
            console.print(f"    ssh {user}@{target.host} reboot")
        if failed_units:
            console.print(f"\n[red]❌  {guest_name} — failed units:[/]")
            for unit in failed_units:
                console.print(f"    ssh {user}@{target.host} systemctl status {unit}")
                console.print(f"    ssh {user}@{target.host} journalctl -u {unit} -n 50")


_HA_RESTART_CATEGORIES = {"core", "supervisor", "os"}

def _update_ha_via_api(guest: GuestInfo, cfg: Config, yes: bool) -> None:
    """Update Home Assistant OS VM via the HA REST API."""
    if cfg.ha is None:
        return
    console.rule(f"[bold]Home Assistant[/] [dim](vm #{guest.vmid} @ {guest.node})[/]")
    with console.status("[bold]Fetching pending HA updates…[/]"):
        try:
            pending = ha_list_updates(cfg.ha, pending_only=True)
        except Exception as e:
            console.print(f"[red]✗[/] Could not reach Home Assistant: {e}")
            return

    if not pending:
        console.print("[green]✓[/] Home Assistant — all up to date.")
        return

    # Separate updates HA can't actually install via the API (no INSTALL support —
    # e.g. Pi-hole, most Zigbee firmware) from everything else, and sort restarters
    # (core/os/supervisor) to run last.
    not_installable = [u for u in pending if not u.supports_install]
    restarters = [u for u in pending if u.short_category in _HA_RESTART_CATEGORIES]
    normal = [u for u in pending if u not in not_installable and u not in restarters]
    installable = normal + restarters

    console.print(f"[bold]{len(pending)}[/] update(s) available:")
    for u in sorted(pending, key=lambda x: (x.short_category, x.title)):
        note = " [dim](install via HA UI)[/]" if u in not_installable else ""
        console.print(f"  [dim]•[/] [bold]{u.title}[/]  {u.installed_version} → [yellow]{u.latest_version}[/]  [dim]({u.short_category})[/]{note}")

    if restarters:
        console.print(f"\n[yellow]⚠[/]  {', '.join(u.title for u in restarters)} will restart HA — install last.")
    if not_installable:
        console.print(f"[dim]ℹ  {len(not_installable)} update(s) skipped — no API install support, trigger from the HA UI.[/]")

    if not installable:
        return
    if not yes and not Confirm.ask(f"\nInstall {len(installable)} HA update(s)?"):
        return

    errors = []
    for u in installable:
        will_restart = u.short_category in _HA_RESTART_CATEGORIES
        try:
            ha_call_service(cfg.ha, "update", "install", {"entity_id": u.entity_id})
            console.print(f"  [green]✓[/] {u.title}")
        except Exception as e:
            err_str = str(e)
            if will_restart and ("timed out" in err_str.lower() or "connect" in err_str.lower()):
                console.print(f"  [yellow]↺[/] {u.title} — HA is restarting…")
            elif "500" in err_str:
                console.print(f"  [yellow]⚠[/] {u.title} — not installable via API, use the HA UI")
            else:
                console.print(f"  [red]✗[/] {u.title}: {e}")
                errors.append(u.entity_id)

    if errors:
        console.print(f"[red]{len(errors)} HA update(s) failed.[/]")
    else:
        console.print("[green]✓[/] HA updates initiated.")


_EXIT_MARKER = "__ATC_EXIT__"

_UPDATE_CMD_QUIET = (
    "{ DEBIAN_FRONTEND=noninteractive apt-get update -q && "
    "DEBIAN_FRONTEND=noninteractive apt-get full-upgrade -y -q && "
    f"apt-get autoremove -y -q; }} 2>&1; echo {_EXIT_MARKER}:$?"
)

_UPDATE_CMD_VERBOSE = (
    "{ DEBIAN_FRONTEND=noninteractive apt-get update && "
    "DEBIAN_FRONTEND=noninteractive apt-get full-upgrade -y && "
    f"apt-get autoremove -y; }} 2>&1; echo {_EXIT_MARKER}:$?"
)


# ── push-key ──────────────────────────────────────────────────────────────────

@app.command("push-key")
def push_key(
    selector: str = typer.Argument("*", help="Name (substring), tag, VMID, or '*' for all"),
    key_file: str | None = typer.Option(
        None, "--key-file", "-k",
        help="Public key file (default: ssh.key_file + .pub, the key atc logs in with)",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Push your SSH public key to guests without needing existing SSH access.

    [bold]LXC containers[/] — SSHes to the Proxmox node and runs [cyan]pct exec[/].
    [bold]QEMU VMs[/]       — uses the QEMU guest agent exec API.

    Target user defaults to [cyan]ssh.default_user[/] in config, overridable
    per-guest via [cyan]ssh.guest_users[/] or [bold]atc get push-key[/] --user.
    Run once to unlock [bold]atc update hosts[/] for community-spun LXCs.
    After pushing, atc logs in once to prove the key works.
    """
    cfg = _load()

    # Resolve public key file. Default: the .pub of the first private key
    # atc actually logs in with (ssh.key_file first), so the pushed key and
    # the key atc offers can't drift apart.
    if key_file:
        pub_path = Path(key_file).expanduser()
    else:
        for priv in client_key_files(cfg.ssh):
            pub_path = Path(priv + ".pub")
            if pub_path.exists():
                break
        else:
            console.print(
                f"[red]No public key found next to ssh.key_file ({cfg.ssh.key_file}) "
                "or the default ~/.ssh/id_* keys. Pass --key-file.[/]"
            )
            raise typer.Exit(1)

    if not pub_path.exists():
        console.print(f"[red]Key file not found: {pub_path}[/]")
        raise typer.Exit(1)

    pubkey = pub_path.read_text().strip()
    console.print(f"[dim]Key:[/] {pub_path}")
    console.print(f"[dim]{pubkey[:72]}{'…' if len(pubkey) > 72 else ''}[/]\n")

    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))

    matched = _resolve_guests(cluster, selector, None, require_status="running")
    if not matched:
        console.print(f"[yellow]No running guests found matching '{selector}'[/]")
        raise typer.Exit(1)

    console.print("Guests to receive key:")
    for g in matched:
        kind = "lxc" if g.type == "lxc" else "vm"
        console.print(f"  [cyan]•[/] {g.name} [dim]({kind} #{g.vmid} @ {g.node})[/]")

    if not yes and not Confirm.ask(f"\nPush key to {len(matched)} guest(s)?"):
        raise typer.Exit(0)

    console.print()
    failed = 0
    for g in matched:
        kind = "lxc" if g.type == "lxc" else "vm"
        target_user = cfg.ssh.guest_user(g.name) or cfg.ssh.default_user
        with console.status(f"  [bold]{g.name}[/] [dim]({target_user})[/]…"):
            if g.type == "lxc":
                # SSH to the Proxmox node and run pct exec
                key_script = ssh_key_inject_script(pubkey, target_user)
                node_host = cfg.ssh.node_host(g.node)
                pct_cmd = f"pct exec {g.vmid} -- bash -c {_shell_quote(key_script)}"
                result = asyncio.run(run_command(node_host, pct_cmd, cfg.ssh))
                ok = result.success
                msg = (result.stderr or result.stdout).strip() if not ok else ""
            else:
                # QEMU VM — use guest agent exec API
                ok, msg = push_ssh_key_qemu(cfg.proxmox, g.node, g.vmid, pubkey, user=target_user)
        if not ok:
            console.print(f"  ❌ {g.name} [dim]({kind} #{g.vmid})[/] — [red]{msg}[/]")
            failed += 1
            continue
        # Prove it: log in the way `atc update hosts` will.
        with console.status(f"  [bold]{g.name}[/] [dim]testing login as {target_user}…[/]"):
            ip = get_node_ip(cfg.proxmox, g.node, g.vmid, g.type)
            check = asyncio.run(run_command(ip, "true", cfg.ssh, user=target_user)) if ip else None
        if check is None:
            console.print(
                f"  ⚠️  {g.name} [dim]({kind} #{g.vmid})[/] — key pushed; no IP from Proxmox, login not tested"
            )
        elif check.success:
            console.print(f"  ✅ {g.name} [dim]({kind} #{g.vmid}) — login as {target_user}@{ip} works[/]")
        else:
            err = check.stderr.strip()
            console.print(
                f"  ❌ {g.name} [dim]({kind} #{g.vmid})[/] — key pushed but login as "
                f"{target_user}@{ip} failed: [red]{err}[/]"
            )
            if is_auth_failure(err):
                console.print(
                    f"     [dim]pushed {pub_path}; atc offers: "
                    f"{', '.join(client_key_files(cfg.ssh)) or 'ssh-agent only'}. "
                    "Check sshd's PermitRootLogin / AuthorizedKeysFile on the guest.[/]"
                )
            failed += 1

    console.print()
    if failed:
        console.print(
            f"[red]{failed} guest(s) failed.[/]  "
            "LXCs need SSH access to the Proxmox node (root). "
            "VMs need qemu-guest-agent running inside."
        )
        raise typer.Exit(1)
    else:
        console.print(f"[green]✓[/] Key pushed to {len(matched)} guest(s). You can now run [bold]atc update hosts[/].")


# ── backup ────────────────────────────────────────────────────────────────────

backup_app = typer.Typer(
    help="List and trigger Proxmox backups",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(backup_app, name="backup")


@backup_app.command("list")
def backup_list(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by guest tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List backup files across all cluster nodes.

    [bold]table[/] (default): latest backup per guest.
    [bold]wide[/]: every individual backup file.
    """
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching cluster state…[/]"):
        cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    online_nodes = [n.name for n in cluster.nodes if n.online]
    with console.status("[bold]Fetching backups…[/]"):
        backups = list_backups(cfg.proxmox, online_nodes)

    name_map = {g.vmid: g.name for g in cluster.guests}

    if label:
        lf = label.lower()
        tagged = {g.vmid for g in cluster.guests if lf in _guest_tags(g)}
        backups = [b for b in backups if b.vmid in tagged]

    if output == _Out.json:
        console.print_json(_json.dumps([
            {
                "vmid": b.vmid,
                "name": name_map.get(b.vmid, f"vmid-{b.vmid}"),
                "storage": b.storage,
                "volid": b.volid,
                "size": b.size,
                "ctime": b.ctime,
                "format": b.fmt,
                "notes": b.notes,
            }
            for b in backups
        ]))
        return

    if output == _Out.wide:
        t = Table(title="Backups", box=box.ROUNDED)
        t.add_column("VMID", justify="right", style="dim")
        t.add_column("Name", style="bold")
        t.add_column("Date")
        t.add_column("Size", justify="right")
        t.add_column("Storage")
        t.add_column("Format", style="dim")
        for b in backups:
            dt = datetime.fromtimestamp(b.ctime).strftime("%Y-%m-%d %H:%M") if b.ctime else "—"
            t.add_row(str(b.vmid), name_map.get(b.vmid, f"vmid-{b.vmid}"), dt,
                      _fmt_bytes(b.size), b.storage, b.fmt)
        console.print(t)
        return

    # Compact: latest backup per VM
    grouped: dict[int, list[BackupFile]] = {}
    for b in backups:
        grouped.setdefault(b.vmid, []).append(b)

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("ID", justify="right", style="dim", min_width=4)
    t.add_column("Name", style="bold", min_width=20)
    t.add_column("Latest Backup", min_width=16)
    t.add_column("Size", justify="right", min_width=6)
    t.add_column("Count", justify="right", min_width=5)
    t.add_column("Storage", style="dim")

    for vmid in sorted(grouped):
        files = grouped[vmid]  # sorted by -ctime already
        latest = files[0]
        dt = datetime.fromtimestamp(latest.ctime).strftime("%Y-%m-%d %H:%M") if latest.ctime else "—"
        t.add_row(str(vmid), name_map.get(vmid, f"vmid-{vmid}"), dt,
                  _fmt_bytes(latest.size), str(len(files)), latest.storage)
    console.print(t)


@backup_app.command("ls", hidden=True)
def backup_ls(
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by guest tag"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | wide | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Alias for 'list'."""
    if json_flag:
        output = _Out.json
    backup_list(label=label, output=output)


@backup_app.command("jobs")
def backup_jobs() -> None:
    """List scheduled backup jobs."""
    cfg = _load()
    with console.status("[bold]Fetching backup jobs…[/]"):
        jobs = list_backup_jobs(cfg.proxmox)

    if not jobs:
        console.print("[dim]No scheduled backup jobs found.[/]")
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("", width=2)
    t.add_column("ID", style="bold", min_width=16)
    t.add_column("Schedule", min_width=14)
    t.add_column("Storage", min_width=10)
    t.add_column("VMs")
    t.add_column("Node", style="dim")
    t.add_column("Comment", style="dim")

    for j in jobs:
        dot = "[green]●[/]" if j.enabled else "[dim]●[/]"
        node_str = j.node or "[dim]all[/]"
        t.add_row(dot, j.id, j.schedule, j.storage, j.vmids, node_str, j.comment or "—")
    console.print(t)
    console.print("\n[dim]Run a job now: [bold]atc backup trigger <id>[/][/]")


@backup_app.command("trigger")
def backup_trigger(
    job_id: str = typer.Argument(..., help="Job ID from 'atc backup jobs'"),
) -> None:
    """Trigger an immediate run of a scheduled backup job."""
    cfg = _load()
    with console.status(f"[bold]Triggering job '{job_id}'…[/]"):
        ok = run_backup_job(cfg.proxmox, job_id)
    if ok:
        console.print(f"[green]✓[/] Job [cyan]{job_id}[/] started.")
    else:
        console.print(f"[red]✗[/] Failed to trigger '{job_id}'. Check the ID with [bold]atc backup jobs[/].")
        raise typer.Exit(1)


@backup_app.command("run")
def backup_run(
    selector: str = typer.Argument(..., help="Name, tag, VMID, or '*'"),
    label: str | None = typer.Option(None, "-l", "--label", help="Filter by tag"),
    storage: str | None = typer.Option(None, "--storage", "-s", help="Backup storage (auto-detected if omitted)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Create an immediate backup of guest(s)."""
    run_backup_run(selector, label, storage, yes)


# ── run ───────────────────────────────────────────────────────────────────────

@app.command("run")
def run_script(
    name: str | None = typer.Argument(
        None, help="Script name/partial path, or 'set-dir'/'show-dir'. Omit to list all."
    ),
    path_arg: str | None = typer.Argument(
        None, help="Folder path — only used with 'set-dir'."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Run with bash -v (echo each command)"),
) -> None:
    """Run a script from the configured scripts folder.

    Omit NAME to list available scripts. `atc run set-dir PATH` points atc at
    any folder on disk; `atc run show-dir` prints the folder currently in use.
    """
    if name == "set-dir":
        if not path_arg:
            console.print("[red]Usage:[/] atc run set-dir /path/to/scripts")
            raise typer.Exit(1)
        _run_set_dir(path_arg)
        return

    if name == "show-dir":
        _run_show_dir()
        return

    cfg = _load()
    scripts_dir = cfg.resolved_scripts_dir
    if not scripts_dir.is_dir():
        console.print(f"[red]Scripts folder not found:[/] {scripts_dir}")
        console.print(
            "Set one with [bold]atc run set-dir /path/to/scripts[/] "
            "(see [bold]atc run show-dir[/] for the current value)."
        )
        raise typer.Exit(1)
    scripts = _find_scripts(scripts_dir)

    if not name:
        _list_scripts(scripts, scripts_dir)
        return

    matches = [
        s for s in scripts
        if name.lower() in s.name.lower() or name.lower() in str(s.relative_to(scripts_dir)).lower()
    ]

    if not matches:
        console.print(f"[red]No script found matching '{name}'[/]")
        console.print("Run [bold]atc run[/] (no args) to list available scripts.")
        raise typer.Exit(1)

    if len(matches) > 1:
        console.print("[yellow]Multiple matches:[/]")
        _list_scripts(matches, scripts_dir)
        console.print("Be more specific.")
        raise typer.Exit(1)

    script = matches[0]
    rel = script.relative_to(scripts_dir)
    console.rule(f"[bold]{rel}[/]")

    import subprocess
    cmd = ["bash", "-v", str(script)] if verbose else ["bash", str(script)]
    result = subprocess.run(cmd, cwd=str(script.parent))
    if result.returncode != 0:
        console.print(f"\n[red]Exit code: {result.returncode}[/]")
        raise typer.Exit(result.returncode)


def _run_set_dir(path_str: str) -> None:
    """Point `atc run` at a folder on disk — writes scripts_dir to config.yaml."""
    import yaml as _yaml

    from config import default_config_path

    resolved = Path(path_str).expanduser().resolve()
    if not resolved.is_dir():
        console.print(f"[red]Not a directory:[/] {resolved}")
        raise typer.Exit(1)

    cfg_path = default_config_path()
    existing: dict = {}
    if cfg_path.exists():
        with open(cfg_path) as f:
            existing = _yaml.safe_load(f) or {}

    # Store as an absolute path — no ambiguity about what it's relative to,
    # unlike the old repo-relative "../../" default.
    existing["scripts_dir"] = str(resolved)
    with open(cfg_path, "w") as f:
        _yaml.dump(existing, f, sort_keys=False, default_flow_style=False)

    console.print(f"[green]✓[/] scripts_dir set to [cyan]{resolved}[/] ({cfg_path})")


def _run_show_dir() -> None:
    """Show the folder `atc run` currently scans for scripts."""
    cfg = _load()
    scripts_dir = cfg.resolved_scripts_dir
    exists = "" if scripts_dir.is_dir() else "  [red](does not exist)[/]"
    console.print(f"{scripts_dir}{exists}")


def _list_scripts(scripts: list[Path], scripts_dir: Path) -> None:
    t = Table(title="Available Scripts", box=box.SIMPLE)
    t.add_column("Script", style="cyan")
    t.add_column("Description", style="dim")
    for s in scripts:
        try:
            rel = s.relative_to(scripts_dir)
        except ValueError:
            rel = s
        desc = _get_script_description(s)
        t.add_row(str(rel), desc)
    console.print(t)


# ── secrets ───────────────────────────────────────────────────────────────────

secrets_app = typer.Typer(help="Manage secrets stored in the system keychain", no_args_is_help=False, rich_markup_mode="rich")
app.add_typer(secrets_app, name="secrets")


@secrets_app.callback(invoke_without_command=True)
def secrets_default(ctx: typer.Context) -> None:
    """List all secrets stored for atc."""
    if ctx.invoked_subcommand is None:
        _secrets_list()


@secrets_app.command("list")
def _secrets_list() -> None:
    """List all secret keys stored in the keychain."""
    keys = secrets_list()
    if not keys:
        console.print(f"[dim]No secrets stored yet for service '{KEYCHAIN_SERVICE}'.[/]")
        console.print("Secrets are created automatically on first use of a [bold]keychain:<key>[/] value in config.yaml.")
        return

    t = Table(title=f"Keychain secrets (service: '{KEYCHAIN_SERVICE}')", box=box.ROUNDED)
    t.add_column("Key", style="cyan bold")
    t.add_column("Local Only", justify="center")
    for key in keys:
        flag = "[red]🔒 yes[/]" if secret_is_local_only(key) else "[dim]no[/]"
        t.add_row(key, flag)
    console.print(t)
    console.print(
        "[dim]🔒 local_only secrets must never be printed, decoded, or passed into an AI model/agent turn — "
        "run commands against them directly instead.[/]"
    )


@secrets_app.command("set")
def secrets_set(
    key: str = typer.Argument(..., help="Secret key name"),
    value: str | None = typer.Argument(None, help="Value (prompted securely if omitted)"),
    local_only: bool = typer.Option(
        False,
        "--local-only/--no-local-only",
        help="Mark this secret as never to be surfaced to an AI model/agent (advisory flag, checked by atc's own tooling).",
    ),
) -> None:
    """Set or update a secret in the keychain."""
    if value is None:
        value = getpass.getpass(f"Value for '{key}': ").strip()
        if not value:
            console.print("[red]Empty value — aborted.[/]")
            raise typer.Exit(1)
    secret_set(key, value, local_only=local_only)
    console.print(f"[green]✓[/] Stored [cyan]{key!r}[/] in keychain.")
    if local_only:
        console.print("[dim]🔒 Flagged local_only — will never be surfaced to an AI model/agent.[/]")


@secrets_app.command("flag")
def secrets_flag_cmd(
    key: str = typer.Argument(..., help="Secret key to flag"),
    local_only: bool = typer.Option(
        ...,
        "--local-only/--no-local-only",
        help="Set or clear the local_only flag without re-entering the secret value.",
    ),
) -> None:
    """Set or clear the local_only flag on an existing secret, without touching its value."""
    if key not in secrets_list():
        console.print(f"[red]Key '{key}' not found.[/]")
        raise typer.Exit(1)
    secret_set_local_only(key, local_only)
    state = "[red]🔒 local_only[/]" if local_only else "[dim]not local_only[/]"
    console.print(f"[green]✓[/] [cyan]{key!r}[/] is now {state}.")


@secrets_app.command("delete")
def secrets_delete(
    key: str = typer.Argument(..., help="Secret key to remove"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Delete a secret from the keychain."""
    if not yes:
        if not Confirm.ask(f"Delete secret '{key}'?"):
            raise typer.Exit(0)
    if secret_delete(key):
        console.print(f"[green]✓[/] Deleted [cyan]{key!r}[/].")
    else:
        console.print(f"[red]Key '{key}' not found.[/]")
        raise typer.Exit(1)


@secrets_app.command("verify")
def secrets_verify_cmd(
    key: str = typer.Argument(..., help="Secret key to verify against"),
) -> None:
    """Verify a value matches the stored secret by comparing SHA-256 hashes.

    Prompts for re-entry. Never prints or reveals the stored value.
    """
    candidate = getpass.getpass(f"Enter value to verify for '{key}': ").strip()
    if not candidate:
        console.print("[red]Empty value — aborted.[/]")
        raise typer.Exit(1)
    if secret_verify(key, candidate):
        console.print(f"[green]✓[/] Match — the stored value for [cyan]{key!r}[/] is correct.")
    else:
        console.print(f"[red]✗[/] No match for [cyan]{key!r}[/].")
        raise typer.Exit(1)


@secrets_app.command("scan")
def secrets_scan_cmd() -> None:
    """Scan config.yaml for keychain: references and repair the index.

    Checks which referenced keys are stored in the keychain and adds any
    missing ones to the index. No values are read or displayed.
    """
    repaired, missing = secrets_scan_config()
    if repaired:
        for key in repaired:
            console.print(f"[green]✓[/] Added to index: [cyan]{key}[/]")
    if missing:
        for key in missing:
            console.print(f"[yellow]![/] Not in keychain: [cyan]{key}[/] — run [bold]atc secrets set {key}[/]")
    if not repaired and not missing:
        console.print("[dim]Index is complete — all config.yaml secrets are indexed.[/]")
    elif not repaired:
        console.print("[dim]No new keys added to index.[/]")


@secrets_app.command("repair")
def secrets_repair_cmd(
    key: str = typer.Argument(..., help="Secret key to repair in the index"),
) -> None:
    """Re-index a secret by verifying it matches the stored value via SHA-256 hash.

    Prompts for the value. If the hash matches what is stored in the keychain,
    the key is added to the index so it appears in 'atc secrets list'.
    The stored value is never printed or returned.
    """
    candidate = getpass.getpass(f"Enter value for '{key}' to verify and re-index: ").strip()
    if not candidate:
        console.print("[red]Empty value — aborted.[/]")
        raise typer.Exit(1)
    if secret_repair(key, candidate):
        console.print(f"[green]✓[/] Hash matched — [cyan]{key!r}[/] added to index.")
    else:
        console.print(f"[red]✗[/] Hash did not match for [cyan]{key!r}[/] — index not updated.")
        raise typer.Exit(1)


@secrets_app.command("migrate-encryption")
def secrets_migrate_encryption_cmd() -> None:
    """Migrate secrets from the plaintext keyring to an AES-256 encrypted one.

    On headless Linux boxes with no OS Secret Service daemon, `keyring`
    silently falls back to a base64-encoded (NOT encrypted) file. This
    migrates all stored secrets into a real AES-256-GCM encrypted backend
    (keyrings.cryptfile), protected by a locked-down (0600) master password
    file. Read-only against the old plaintext file — never modifies or
    deletes it. Verifies every value byte-for-byte before reporting success.
    Safe to re-run.
    """
    count, mismatches = secrets_migrate_encryption()
    if mismatches:
        console.print(f"[red]✗ Verification failed for {len(mismatches)} key(s):[/] {mismatches}")
        console.print("[dim]Old plaintext backend was not touched. Investigate before retrying.[/]")
        raise typer.Exit(1)
    if count == 0:
        if encrypted_keyring_init() == "created":
            console.print("[green]✓[/] No secrets yet — created an empty AES-256 encrypted keyring; "
                          "new secrets go straight into it.")
        else:
            console.print("[dim]Nothing to migrate (no old plaintext keyring found, or it's empty).[/]")
        return
    console.print(f"[green]✓[/] Migrated and verified {count} entries to an AES-256 encrypted keyring.")
    console.print("[dim]Old plaintext file left untouched as a fallback.[/]")


@secrets_app.command("ls", hidden=True)
def secrets_ls() -> None:
    """Alias for 'list'."""
    _secrets_list()


@secrets_app.command("rm", hidden=True)
def secrets_rm(
    key: str = typer.Argument(..., help="Secret key to remove"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Alias for 'delete'."""
    secrets_delete(key=key, yes=yes)


# ── export / import (move an install to a new machine) ───────────────────────

def _bundle_config_dir() -> Path:
    """Where import writes config files: $ATC_CONFIG's dir, else ~/.config/atc.

    Deliberately never the legacy repo-root location — a fresh install
    should land in the XDG dir, outside any git working tree.
    """
    env_path = os.environ.get("ATC_CONFIG")
    if env_path:
        return Path(env_path).expanduser().parent
    return Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "atc"


def _prompt_new_passphrase() -> str:
    from lib.bundle import MIN_PASSPHRASE_LEN
    while True:
        p1 = getpass.getpass("Bundle passphrase: ")
        if len(p1) < MIN_PASSPHRASE_LEN:
            console.print(f"[yellow]Too short — use at least {MIN_PASSPHRASE_LEN} characters.[/]")
            continue
        if getpass.getpass("Repeat passphrase: ") != p1:
            console.print("[yellow]Passphrases don't match — try again.[/]")
            continue
        return p1


@app.command("export")
def export_cmd(
    out: Path | None = typer.Argument(None, help="Output file (default: ./atc-export-<host>-<date>.atcbundle)"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing output file"),
) -> None:
    """Export all secrets + config into ONE passphrase-encrypted file.

    For moving atc to a new machine. Bundles every keychain secret (index,
    local_only flags, auth PIN) and config.yaml + guest_users.yaml +
    guest_update_cmds.yaml. scrypt + AES-256-GCM; nothing is written in
    plaintext. Restore with [bold]atc import <file>[/] on the new machine,
    then delete the file.
    """
    import keyring
    import socket
    from lib import bundle as bn

    config_dir = default_config_path().parent
    if out is None:
        out = Path(f"atc-export-{socket.gethostname().split('.')[0]}-{datetime.now():%Y%m%d}.atcbundle")
    out = out.expanduser()
    if out.exists() and not force:
        console.print(f"[red]{out} already exists.[/] Use --force to overwrite.")
        raise typer.Exit(1)

    b, missing = bn.collect(keyring, KEYCHAIN_SERVICE, config_dir)
    if not b.secrets and not b.files:
        console.print(f"[red]Nothing to export[/] (no secrets indexed, no config in {config_dir}).")
        raise typer.Exit(1)

    console.print(f"[bold]Config dir:[/] {config_dir}")
    console.print(f"  files:   {', '.join(b.files) or '[yellow]none[/]'}")
    console.print(f"  secrets: {len(b.secrets)} ({len(b.local_only)} local_only)"
                  f"{'  + auth PIN' if b.pin else ''}")
    if missing:
        console.print(f"[yellow]! {len(missing)} key(s) referenced but not in keychain (not exported):[/] "
                      f"{', '.join(missing)}")

    passphrase = _prompt_new_passphrase()
    with console.status("Encrypting (scrypt)…"):
        sealed = bn.seal(b, passphrase)
        # Prove the file opens before telling the user to rely on it.
        if bn.unseal(sealed, passphrase).secrets != b.secrets:
            console.print("[red]✗ Self-check failed — bundle did not round-trip. Nothing written.[/]")
            raise typer.Exit(1)

    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(sealed + "\n")
    os.chmod(out, 0o600)
    console.print(f"[green]✓[/] Wrote [cyan]{out.resolve()}[/] (0600, encrypted, verified).")
    console.print("[dim]Move it to the new machine, run `atc import <file>`, then delete it on both ends.[/]")


@app.command("import")
def import_cmd(
    src: Path = typer.Argument(..., help="Bundle file from `atc export`"),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace secrets/PIN that already exist with a different value"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Decrypt and show what would change; write nothing"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Restore secrets + config from an `atc export` bundle.

    Secrets go into this machine's keychain backend. Config files land in
    ~/.config/atc (or $ATC_CONFIG's dir); a differing existing file is
    renamed to <name>.bak-<timestamp> first. Existing secrets with a
    different value are kept unless --overwrite.
    """
    import keyring
    from lib import bundle as bn

    src = src.expanduser()
    if not src.is_file():
        console.print(f"[red]{src} not found.[/]")
        raise typer.Exit(1)
    passphrase = getpass.getpass("Bundle passphrase: ")
    try:
        with console.status("Decrypting (scrypt)…"):
            b = bn.unseal(src.read_text(), passphrase)
    except bn.BundleError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1) from None

    config_dir = _bundle_config_dir()
    p = bn.plan(b, keyring, KEYCHAIN_SERVICE, config_dir)
    console.print(f"[bold]Bundle:[/] from [cyan]{b.source_host}[/] at {b.created}")
    console.print(f"[bold]Target:[/] {config_dir}  ·  keyring: {type(keyring.get_keyring()).__name__}")
    console.print(f"  files:   write {p.files_written or '—'}  ·  unchanged {p.files_same or '—'}")
    if p.files_backed_up:
        console.print(f"  [yellow]backup first:[/] {', '.join(p.files_backed_up)}")
    console.print(f"  secrets: {len(p.secrets_added)} new · {len(p.secrets_same)} unchanged · "
                  f"{len(p.secrets_skipped)} differ")
    if p.secrets_skipped:
        verb = "will be REPLACED" if overwrite else "kept as-is (use --overwrite to replace)"
        console.print(f"  [yellow]differ, {verb}:[/] {', '.join(p.secrets_skipped)}")
    if p.pin != "none":
        pin_state = "replaced" if (p.pin == "skipped" and overwrite) else p.pin
        console.print(f"  auth PIN: {pin_state}")

    if dry_run:
        console.print("[dim]Dry run — nothing written.[/]")
        return
    if not yes and not Confirm.ask("Apply?"):
        raise typer.Exit(0)

    if encrypted_keyring_init() == "created":
        console.print("[dim]No OS keychain — created atc's AES-256 encrypted keyring for these secrets.[/]")
    r = bn.apply(b, keyring, KEYCHAIN_SERVICE, config_dir, overwrite=overwrite)
    if r.verify_failed:
        console.print(f"[red]✗ Read-back failed for:[/] {', '.join(r.verify_failed)}")
        raise typer.Exit(1)
    n = len(r.secrets_added) + len(r.secrets_replaced)
    console.print(f"[green]✓[/] {n} secret(s) written and read back, "
                  f"{len(r.files_written)} file(s) written to {config_dir}.")
    console.print("[dim]Next: `atc acars` to confirm everything resolves, then delete the bundle file.[/]")


# ── auth ──────────────────────────────────────────────────────────────────────

from auth import has_pin, cmd_set_pin, cmd_clear_pin

auth_app = typer.Typer(
    help="Manage PIN-based access control for atc.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(auth_app, name="auth")


@auth_app.command("set-pin")
def auth_set_pin() -> None:
    """Set or change the PIN required to run atc."""
    cmd_set_pin()


@auth_app.command("clear")
def auth_clear() -> None:
    """Remove the PIN, disabling auth entirely."""
    cmd_clear_pin()


@auth_app.command("status")
def auth_status() -> None:
    """Show whether a PIN is currently configured."""
    if has_pin():
        console.print("[green]●[/]  PIN is [bold]enabled[/]. Prompted once per terminal session.")
    else:
        console.print("[dim]●[/]  No PIN configured. Run [bold]atc auth set-pin[/] to enable.")


# ── unifi ─────────────────────────────────────────────────────────────────────

unifi_app = typer.Typer(
    help="Query the UniFi Network controller",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(unifi_app, name="unifi")


def _unifi_cfg(cfg):
    if cfg.unifi is None:
        console.print("[red]No unifi config in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.unifi


@contextlib.contextmanager
def _unifi_guard():
    """Turn controller failures into a one-line error + hint on stderr and
    exit 1, instead of a raw traceback. Wrap every UniFi network call."""
    import httpx

    from lib.unifi import UniFiError

    def _fail(msg: str, hint: str = "") -> typer.Exit:
        econsole.print(f"[red]UniFi error:[/] {rich_escape(msg)}", highlight=False, soft_wrap=True)
        if hint:
            econsole.print(f"[dim]{rich_escape(hint)}[/]", highlight=False, soft_wrap=True)
        return typer.Exit(1)

    try:
        yield
    except UniFiError as e:
        raise _fail(str(e), e.hint) from None
    except httpx.TimeoutException as e:
        raise _fail(f"controller timed out ({type(e).__name__})",
                    "Console reachable but slow, or the Network app is hung.") from None
    except httpx.TransportError as e:
        raise _fail(f"can't reach the controller: {e or type(e).__name__}",
                    "Check base_url in config.yaml and that the console is up.") from None


def _unifi_apply(unifi_cfg, plan: UniFiWritePlan, *, yes: bool = False, dry_run: bool = False):
    """Single guarded entry point for any CLI command that mutates UniFi.

    Build the plan with a lib.unifi write helper (they are dry-run by default),
    then hand it here. The exact method/endpoint/body is always printed first.
    Nothing is sent when dry_run is set, or unless the user passes -y/--yes or
    confirms interactively (non-interactive sessions without -y never send).
    Returns the controller response, or None when nothing was sent.
    """
    econsole.print("[bold]UniFi write plan:[/]")
    econsole.print(plan.describe(), markup=False, highlight=False)
    if dry_run:
        econsole.print("[yellow]Dry run — nothing sent.[/]")
        return None
    if not _confirm(f"Send {plan.method} to the UniFi controller?", yes):
        econsole.print("[yellow]Aborted — nothing sent.[/]")
        return None
    with _unifi_guard():
        return unifi_execute_write_plan(unifi_cfg, plan)


def _print_clients_table(clients: list) -> None:
    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("IP", min_width=15)
    t.add_column("Name", style="bold", min_width=20)
    t.add_column("MAC", style="dim", min_width=17)
    t.add_column("Network", min_width=14)
    t.add_column("Link", min_width=6)

    for c in clients:
        link = "wired" if c.is_wired else "wifi"
        t.add_row(c.ip or "—", c.display_name, c.mac, c.network or "—", link)

    console.print(t)


@unifi_app.command("clients")
def unifi_clients(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """List currently-connected UniFi clients."""
    cfg = _load()
    unifi_cfg = _unifi_cfg(cfg)

    with _unifi_guard(), console.status("[bold]Fetching UniFi clients…[/]"):
        clients = unifi_fetch_clients(unifi_cfg, site=unifi_cfg.site)

    if output == _Out.json:
        console.print_json(_json.dumps([
            {"ip": c.ip, "mac": c.mac, "name": c.display_name, "network": c.network, "wired": c.is_wired}
            for c in clients
        ]))
        return

    _print_clients_table(clients)
    console.print(f"\n[dim]{len(clients)} connected client(s)[/]")


@unifi_app.command("stats")
def unifi_stats(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
    min_mbps: float = typer.Option(0.0, "--min-mbps", help="Only show clients above this combined tx+rx rate (Mbps)"),
) -> None:
    """Live per-client throughput (current tx/rx Mbps + link speed) from the UniFi controller.

    Useful for answering "what's actually using the network right now" without SSHing
    anywhere — the controller already tracks this per client, wired or wifi.
    """
    cfg = _load()
    unifi_cfg = _unifi_cfg(cfg)

    with _unifi_guard(), console.status("[bold]Fetching UniFi client stats…[/]"):
        stats = unifi_fetch_client_stats(unifi_cfg, site=unifi_cfg.site)

    if min_mbps:
        stats = [s for s in stats if (s.tx_mbps + s.rx_mbps) >= min_mbps]
    stats = sorted(stats, key=lambda s: s.tx_mbps + s.rx_mbps, reverse=True)

    if output == _Out.json:
        console.print_json(_json.dumps([
            {
                "name": s.name, "ip": s.ip, "mac": s.mac, "wired": s.is_wired,
                "link_mbps": s.link_mbps, "tx_mbps": round(s.tx_mbps, 2), "rx_mbps": round(s.rx_mbps, 2),
                "tx_bytes_total": s.tx_bytes_total, "rx_bytes_total": s.rx_bytes_total,
            }
            for s in stats
        ]))
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("Name", style="bold", min_width=18)
    t.add_column("IP", min_width=14)
    t.add_column("Link", min_width=6)
    t.add_column("Link Mbps", justify="right")
    t.add_column("TX Mbps", justify="right")
    t.add_column("RX Mbps", justify="right")

    for s in stats:
        link = "wired" if s.is_wired else "wifi"
        t.add_row(
            s.name, s.ip or "—", link,
            str(s.link_mbps) if s.link_mbps else "—",
            f"{s.tx_mbps:.2f}", f"{s.rx_mbps:.2f}",
        )

    console.print(t)
    console.print(f"\n[dim]{len(stats)} client(s) shown — rates are the controller's live smoothed bytes/sec[/]")


@unifi_app.command("ports")
def unifi_ports(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
    device: str = typer.Option(None, "--device", help="Only show ports on this switch (name substring match)"),
    up_only: bool = typer.Option(True, "--up-only/--all", help="Only show ports that are currently up"),
) -> None:
    """Live per-switch-port throughput + LAG membership.

    Shows, per physical port: current tx/rx Mbps, negotiated link speed, and utilization %.
    LAG member ports carry lag_idx/aggregate info — compare tx/rx-r between members sharing
    the same lag_idx to see whether LACP hashing is actually spreading traffic across both
    physical links, or dumping it all on one.
    """
    cfg = _load()
    unifi_cfg = _unifi_cfg(cfg)

    with _unifi_guard(), console.status("[bold]Fetching UniFi switch port stats…[/]"):
        ports = unifi_fetch_switch_ports(unifi_cfg, site=unifi_cfg.site)

    if device:
        ports = [p for p in ports if device.lower() in p.device_name.lower()]
    if up_only:
        ports = [p for p in ports if p.up]

    if output == _Out.json:
        console.print_json(_json.dumps([
            {
                "device": p.device_name, "port": p.port_idx, "name": p.port_name, "up": p.up,
                "speed_mbps": p.speed_mbps, "tx_mbps": round(p.tx_mbps, 2), "rx_mbps": round(p.rx_mbps, 2),
                "util_pct": round(p.util_pct, 1), "lag_member": p.lag_member, "lag_idx": p.lag_idx,
                "aggregate_members": p.aggregate_members,
            }
            for p in ports
        ]))
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("Switch", min_width=12)
    t.add_column("Port", min_width=8)
    t.add_column("Speed", justify="right")
    t.add_column("TX Mbps", justify="right")
    t.add_column("RX Mbps", justify="right")
    t.add_column("Util %", justify="right")
    t.add_column("LAG", min_width=10)

    for p in ports:
        lag = f"lag{p.lag_idx}" if p.lag_member else "—"
        if p.aggregate_members:
            lag += f" (members: {p.aggregate_members})"
        t.add_row(
            p.device_name, p.port_name or str(p.port_idx),
            f"{p.speed_mbps}M" if p.speed_mbps else "—",
            f"{p.tx_mbps:.2f}", f"{p.rx_mbps:.2f}", f"{p.util_pct:.1f}", lag,
        )

    console.print(t)
    console.print(f"\n[dim]{len(ports)} port(s) shown[/]")


@unifi_app.command("vpn")
def unifi_vpn(
    key: str = typer.Option(None, "--key", "-k",
                            help="Check whether a peer with this public key (or key prefix / name) is registered"),
    peers: bool = typer.Option(True, "--peers/--no-peers", help="List registered peers"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """WireGuard server status: enabled/port/subnet, registered peers, live connections.

    `--key <pubkey>` answers "is this client's key registered on the server?" — the
    usual cause of a client that shows Connected but passes no traffic.
    Read-only. Private keys are never printed; public keys show as a fingerprint
    (full key only in -o json).
    """
    from lib.unifi import fetch_vpn_status, match_peer
    cfg = _load()
    unifi_cfg = _unifi_cfg(cfg)
    with _unifi_guard():
        vpn = fetch_vpn_status(unifi_cfg, site=unifi_cfg.site)
    hits = match_peer(vpn, key) if key else None

    if output == _Out.json:
        out = dict(vpn)
        if key is not None:
            out["key_query"] = key
            out["key_matches"] = hits
        print(_json.dumps(out, indent=2))
        if key is not None and not hits:
            raise typer.Exit(1)
        return

    if not vpn["servers"]:
        console.print("[yellow]No WireGuard server configured.[/]")
    for srv in vpn["servers"]:
        state = "[green]enabled[/]" if srv["enabled"] else "[red]disabled[/]"
        console.print(f"[bold]{srv['name']}[/]  {state}  udp/{srv['port']}  subnet {srv['subnet']}  "
                      f"iface {srv['interface']}  server key {srv['server_key_fp']}", soft_wrap=True)
        if peers:
            t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
            t.add_column("Peer", style="bold")
            t.add_column("Tunnel IP")
            t.add_column("Key")
            for p in srv["peers"]:
                t.add_row(p["name"], p["interface_ip"] or "—", p["key_fp"])
            console.print(t)
    console.print(f"Active remote users: {vpn['remote_users_active']}   "
                  f"inactive: {vpn['remote_users_inactive']}   "
                  f"live connections: {len(vpn['active_connections'])}")
    for c in vpn["active_connections"]:
        console.print(f"  {_json.dumps(c)}", markup=False, highlight=False)
    if key is not None:
        if hits:
            for h in hits:
                console.print(f"[green]Key/name match:[/] {h['name']} on {h['server']} ({h['key_fp']})")
        else:
            console.print(f"[red]No registered peer matches {key!r}[/] — the server will ignore that client.")
            raise typer.Exit(1)


@unifi_app.command("client")
def unifi_client(
    query: str = typer.Argument(..., help="Name, hostname, MAC, IP or vendor substring"),
    offline: bool = typer.Option(False, "--offline/--online-only", "-a",
                                 help="Also search known-but-disconnected clients"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """Detail for matching clients: IP, network, AP/port, signal, satisfaction, last seen.

    Exit 1 when nothing matches.
    """
    from lib.unifi import find_clients
    cfg = _load()
    unifi_cfg = _unifi_cfg(cfg)
    with _unifi_guard():
        rows = find_clients(unifi_cfg, query, site=unifi_cfg.site, include_offline=offline)
    if output == _Out.json:
        print(_json.dumps(rows, indent=2))
    else:
        if not rows:
            console.print(f"[yellow]No client matches {query!r}[/]"
                          + ("" if offline else " (try --offline)"))
        for r in rows:
            head = r.get("name") or r.get("hostname") or r.get("mac")
            state = "[green]online[/]" if r["online"] else "[dim]offline[/]"
            console.print(f"[bold]{head}[/]  {state}")
            for k, v in r.items():
                if k in ("name", "online"):
                    continue
                if k == "last_seen_ago_s":
                    v = _fmt_ago(v)
                elif k in ("first_seen", "last_seen") and isinstance(v, int):
                    v = datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M")
                elif k == "uptime" and isinstance(v, int):
                    v = _fmt_ago(v).replace(" ago", "")
                console.print(f"  {k:<18} {v}", markup=False, highlight=False)
    if not rows:
        raise typer.Exit(1)


def _fmt_ago(sec: int) -> str:
    sec = int(sec or 0)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if sec >= n:
            return f"{sec // n}{unit} ago"
    return f"{sec}s ago"


# ── logs (Loki) ───────────────────────────────────────────────────────────────

logs_app = typer.Typer(
    help="Fetch logs from Loki by host / container / job, with grep filters",
    rich_markup_mode="rich",
    invoke_without_command=True,
)
app.add_typer(logs_app, name="logs")

_LOGS_MAX_LIMIT = 5000


def _loki_cfg(cfg):
    if cfg.loki is None:
        console.print("[red]No loki config in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.loki


def _parse_label_opts(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for it in items or []:
        if "=" not in it:
            raise typer.BadParameter(f"--label wants key=value, got {it!r}")
        k, v = it.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _stream_tag(labels: dict) -> str:
    host = labels.get("host", "")
    ctr = labels.get("container") or labels.get("unit") or labels.get("service_name") or ""
    job = labels.get("job", "")
    tag = host or job
    if ctr:
        tag = f"{tag}/{ctr}" if tag else ctr
    return tag or "-"


@logs_app.callback()
def logs_fetch(
    ctx: typer.Context,
    host: str = typer.Option(None, "--host", "-H", help="Host label (case-insensitive exact)"),
    container: str = typer.Option(None, "--container", "-c", help="Container name substring"),
    job: str = typer.Option(None, "--job", "-j", help="Job label: docker | journal | syslog | pihole | …"),
    label: list[str] = typer.Option(None, "--label", "-l", help="Extra exact label match key=value (repeatable)"),
    grep: list[str] = typer.Option(None, "--grep", "-g", help="Line must contain this (repeatable = AND)"),
    exclude: list[str] = typer.Option(None, "--exclude", "-x", help="Drop lines containing this (repeatable)"),
    regex: bool = typer.Option(False, "--regex", "-E", help="Treat --grep/--exclude as RE2 regex"),
    case_sensitive: bool = typer.Option(False, "--case-sensitive", "-s"),
    query: str = typer.Option(None, "--query", "-q", help="Raw LogQL; overrides the filters above"),
    since: str = typer.Option("1h", "--since", help="Window start, back from now: 30s 15m 2h 3d"),
    until: str = typer.Option("0", "--until", help="Window end, back from now (default now)"),
    limit: int = typer.Option(200, "-n", "--limit", help=f"Max lines (newest kept), cap {_LOGS_MAX_LIMIT}"),
    max_line: int = typer.Option(400, "--max-line", help="Truncate each line to N chars (0 = no limit)"),
    collapse: bool = typer.Option(True, "--collapse/--no-collapse",
                                  help="Merge consecutive lines that differ only in numbers/ids (×N)"),
    raw: bool = typer.Option(False, "--raw", help="Keep ANSI colour codes"),
    count: bool = typer.Option(False, "--count", help="Only line counts per host/container, no lines"),
    by: str = typer.Option("host,container", "--by", help="Grouping for --count"),
    output: _Out = typer.Option(_Out.table, "-o", help="table (plain text lines) | json"),
) -> None:
    """Grab logs from Loki in one call. Oldest-first; stdout only carries log data.

    Examples:
      atc logs -c api --since 30m -g error
      atc logs -H node1 -j journal --since 6h -g "oom|killed" -E
      atc logs -H nas -c sync --since 2d -n 50
      atc logs -j docker --since 24h --count
      atc logs labels container
    """
    if ctx.invoked_subcommand:
        return
    import httpx

    from lib.loki import (build_query, build_selector, collapse_repeats, count_by, fetch_lines,
                          parse_duration, strip_ansi)
    cfg = _load()
    loki_cfg = _loki_cfg(cfg)
    err = Console(stderr=True, soft_wrap=True)
    try:
        since_s, until_s = parse_duration(since), parse_duration(until)
        q = query or build_query(
            build_selector(host=host, job=job, container=container, labels=_parse_label_opts(label)),
            grep=grep, exclude=exclude, regex=regex, case_sensitive=case_sensitive,
        )
    except ValueError as e:
        err.print(f"[red]{e}[/]")
        raise typer.Exit(2) from None
    if limit < 1 or limit > _LOGS_MAX_LIMIT:
        err.print(f"[red]-n must be 1..{_LOGS_MAX_LIMIT}[/]")
        raise typer.Exit(2)

    try:
        if count:
            rows = count_by(loki_cfg, q, since_s, by=by)
        else:
            rows = fetch_lines(loki_cfg, q, since_s, until_s, limit=limit)
    except (RuntimeError, ValueError, httpx.HTTPError) as e:
        err.print(f"[red]Loki error:[/] {e}", markup=True, highlight=False)
        err.print(f"[dim]query: {q}[/]", highlight=False)
        raise typer.Exit(1) from None

    if count:
        if output == _Out.json:
            print(_json.dumps({"query": q, "since": since, "groups": rows}, indent=2))
        else:
            for r in rows:
                key = " ".join(f"{k}={v}" for k, v in sorted(r["labels"].items())) or "(all)"
                print(f"{r['count']:>8}  {key}")
            err.print(f"[dim]{sum(r['count'] for r in rows)} lines in {since} · {q}[/]", highlight=False)
        return

    fetched = len(rows)
    if not raw:
        for r in rows:
            r["line"] = strip_ansi(r["line"])
    if collapse:
        rows = collapse_repeats(rows)

    def _cut(line: str) -> str:
        line = line.rstrip("\n")
        return line if not max_line or len(line) <= max_line else line[:max_line] + "…"

    if output == _Out.json:
        print(_json.dumps({
            "query": q, "since": since, "until": until, "limit": limit,
            "fetched": fetched, "truncated_by_limit": fetched >= limit,
            # labels listed once per stream; each line refers to its stream tag
            "streams": {_stream_tag(r["labels"]): r["labels"] for r in rows},
            "lines": [
                {"ts": r["ts"], "stream": _stream_tag(r["labels"]), "line": _cut(r["line"]),
                 **({"repeat": r["repeat"], "last_ts": r["last_ts"]} if r.get("repeat") else {})}
                for r in rows
            ],
        }, indent=2))
        return
    for r in rows:
        rep_s = f"  [×{r['repeat']} until {r['last_ts'][11:19]}]" if r.get("repeat") else ""
        print(f"{r['ts'][:19]} {_stream_tag(r['labels'])} | {_cut(r['line'])}{rep_s}")
    note = f" (hit -n {limit}; older lines dropped)" if fetched >= limit else ""
    shown = f", {len(rows)} after collapse" if len(rows) != fetched else ""
    err.print(f"[dim]{fetched} line(s){shown}{note} · {since} · {q}[/]", highlight=False)
    if not rows:
        raise typer.Exit(3)


@logs_app.command("labels")
def logs_labels(
    name: str = typer.Argument(
        None, help="Label to list values for (host, container, job, unit…). Omit for label names."),
    since: str = typer.Option("24h", "--since"),
    output: _Out = typer.Option(_Out.table, "-o", help="table | json"),
) -> None:
    """What can I filter on? Label names, or the values seen for one label."""
    from lib.loki import label_values, parse_duration
    cfg = _load()
    vals = label_values(_loki_cfg(cfg), name, parse_duration(since))
    if output == _Out.json:
        print(_json.dumps(vals))
    else:
        print("\n".join(vals))


# ── pihole ────────────────────────────────────────────────────────────────────

pihole_app = typer.Typer(
    help="Manage Pi-hole instances",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(pihole_app, name="pihole")

pihole_dns_app = typer.Typer(
    help="Manage custom local DNS records (primary instance, sync propagates)",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
pihole_app.add_typer(pihole_dns_app, name="dns")



def _pihole_instances(cfg) -> list:
    if not cfg.pihole_instances:
        console.print("[red]No pihole instances configured in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.pihole_instances


def _pihole_primary(cfg):
    instances = _pihole_instances(cfg)
    primary = next((p for p in instances if p.primary), instances[0])
    return primary


def _fmt_blocking(status) -> str:
    if not status.blocking:
        if status.timer is not None:
            return f"[yellow]paused ({status.timer}s remaining)[/]"
        return "[yellow]paused[/]"
    return "[green]blocking[/]"


@pihole_app.command("status")
def pihole_status() -> None:
    """Show status of all Pi-hole instances."""
    cfg = _load()
    instances = _pihole_instances(cfg)
    with console.status("[bold]Querying Pi-hole instances…[/]"):
        statuses = asyncio.run(pihole_fetch_all(instances))

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("", width=2)
    t.add_column("Instance", style="bold", min_width=14)
    t.add_column("Host", style="dim", min_width=14)
    t.add_column("Blocking", min_width=20)
    t.add_column("Queries", justify="right", min_width=8)
    t.add_column("Blocked", justify="right", min_width=8)
    t.add_column("Block%", justify="right", min_width=6)
    t.add_column("Version", style="dim")

    for s in statuses:
        if s.online:
            dot = "[green]●[/]"
            blocking = _fmt_blocking(s)
            queries = f"{s.queries_today:,}"
            blocked = f"{s.blocked_today:,}"
            pct = f"{s.blocked_pct:.1f}%"
            ver = s.version or "—"
        else:
            dot = "[red]●[/]"
            blocking = "[red]offline[/]"
            queries = blocked = pct = ver = "[dim]—[/]"
        primary_mark = " [dim](primary)[/]" if getattr(next(
            (i for i in instances if i.name == s.name), None), "primary", False
        ) else ""
        t.add_row(dot, f"{s.name}{primary_mark}", s.host, blocking, queries, blocked, pct, ver)

    online = [s for s in statuses if s.online]
    if online:
        total_q = sum(s.queries_today for s in online)
        total_b = sum(s.blocked_today for s in online)
        avg_pct = sum(s.blocked_pct for s in online) / len(online)
        t.add_section()
        t.add_row(
            "", "[bold]TOTAL[/]", "", "",
            f"[bold]{total_q:,}[/]",
            f"[bold]{total_b:,}[/]",
            f"[bold]{avg_pct:.1f}%[/]",
            "",
        )

    console.print(t)


@pihole_app.command("pause")
def pihole_pause(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Pause DNS blocking indefinitely on ALL instances."""
    cfg = _load()
    instances = _pihole_instances(cfg)

    names = ", ".join(i.name for i in instances)
    console.print(f"Pausing blocking on: [bold]{names}[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Pausing…[/]"):
        results = asyncio.run(set_blocking_all(instances, enabled=False))

    for inst, (ok, err) in zip(instances, results):
        icon = "[green]✓[/]" if ok else "[red]✗[/]"
        msg = "blocking paused" if ok else f"failed — {err}"
        console.print(f"{icon} {inst.name} — {msg}")


@pihole_app.command("unpause")
def pihole_unpause(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Re-enable DNS blocking on ALL instances."""
    cfg = _load()
    instances = _pihole_instances(cfg)

    names = ", ".join(i.name for i in instances)
    console.print(f"Enabling blocking on: [bold]{names}[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Enabling…[/]"):
        results = asyncio.run(set_blocking_all(instances, enabled=True))

    for inst, (ok, err) in zip(instances, results):
        icon = "[green]✓[/]" if ok else "[red]✗[/]"
        msg = "blocking enabled" if ok else f"failed — {err}"
        console.print(f"{icon} {inst.name} — {msg}")


@pihole_dns_app.command("list")
def pihole_dns_list(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List custom local DNS records (reads from primary instance)."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    primary = _pihole_primary(cfg)

    try:
        with console.status(f"[bold]Fetching DNS records from {primary.name}…[/]"):
            records = asyncio.run(list_custom_dns(primary))
    except Exception as e:
        console.print(f"[red]Error fetching DNS records from {primary.name}:[/] {e}")
        raise typer.Exit(1)

    if output == _Out.json:
        console.print_json(_json.dumps(records))
        return

    if not records:
        console.print(f"[dim]No custom DNS records on {primary.name}.[/]")
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("Domain", style="bold", min_width=30)
    t.add_column("IP", min_width=15)

    for r in sorted(records, key=lambda x: x.get("domain", "")):
        t.add_row(r.get("domain", "?"), r.get("ip", "?"))

    console.print(t)
    console.print(f"\n[dim]{len(records)} record(s) — source: {primary.name}[/]")


@pihole_dns_app.command("add")
def pihole_dns_add(
    domain: str = typer.Argument(..., help="Fully-qualified domain name, e.g. myhost.local"),
    ip: str = typer.Argument(..., help="IP address to resolve to"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Add a custom local DNS record (primary instance; sync propagates)."""
    cfg = _load()
    primary = _pihole_primary(cfg)

    console.print(f"Adding DNS: [bold]{domain}[/] → [cyan]{ip}[/] on [bold]{primary.name}[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Adding record…[/]"):
        ok, err = asyncio.run(add_custom_dns(primary, domain, ip))

    if ok:
        console.print(f"[green]✓[/] {domain} → {ip} added.")
    else:
        console.print(f"[red]✗[/] Failed — {err}")
        raise typer.Exit(1)


@pihole_dns_app.command("remove")
def pihole_dns_remove(
    domain: str = typer.Argument(..., help="Domain to remove"),
    ip: str = typer.Argument(..., help="IP address of the record to remove"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Remove a custom local DNS record (primary instance)."""
    cfg = _load()
    primary = _pihole_primary(cfg)

    console.print(f"Removing DNS: [bold]{domain}[/] → [cyan]{ip}[/] from [bold]{primary.name}[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Removing record…[/]"):
        ok, err = asyncio.run(remove_custom_dns(primary, domain, ip))

    if ok:
        console.print(f"[green]✓[/] {domain} removed.")
    else:
        console.print(f"[red]✗[/] Failed — {err}")
        raise typer.Exit(1)


@pihole_app.command("gravity")
def pihole_gravity(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Trigger a gravity (blocklist) update on ALL instances."""
    cfg = _load()
    instances = _pihole_instances(cfg)

    names = ", ".join(i.name for i in instances)
    console.print(f"Running gravity update on: [bold]{names}[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Triggering gravity update…[/]"):
        results = asyncio.run(trigger_gravity_all(instances))

    for inst, (ok, err) in zip(instances, results):
        icon = "[green]✓[/]" if ok else "[red]✗[/]"
        msg = "gravity update triggered" if ok else f"failed — {err}"
        console.print(f"{icon} {inst.name} — {msg}")

    console.print("\n[dim]Updates run in the background on each instance.[/]")


# ── nginx proxy manager ─────────────────────────────────────────────────────

npm_app = typer.Typer(
    help="Manage Nginx Proxy Manager (NPM) reverse-proxy hosts",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(npm_app, name="npm")


def _npm_cfg(cfg):
    if not cfg.nginx_proxy_manager:
        console.print("[red]nginx_proxy_manager not configured in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.nginx_proxy_manager


@npm_app.command("list")
def npm_list(
    output: str = typer.Option("table", "-o", "--output", help="table | json"),
) -> None:
    """List all configured proxy hosts."""
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)
    hosts = npm_list_proxy_hosts(npm_cfg)

    if output == "json":
        console.print_json(_json.dumps([
            {
                "id": h.id, "domains": h.domain_names, "forward": f"{h.forward_scheme}://{h.forward_host}:{h.forward_port}",
                "enabled": h.enabled, "ssl_forced": h.ssl_forced, "certificate_id": h.certificate_id,
            }
            for h in hosts
        ]))
        return

    t = Table(box=box.SIMPLE_HEAVY)
    t.add_column("ID", justify="right")
    t.add_column("Domain(s)", style="bold")
    t.add_column("Forward")
    t.add_column("SSL")
    t.add_column("Enabled")
    for h in sorted(hosts, key=lambda x: x.primary_domain):
        ssl = "forced" if h.ssl_forced else ("cert" if h.certificate_id else "—")
        t.add_row(
            str(h.id),
            ", ".join(h.domain_names),
            f"{h.forward_scheme}://{h.forward_host}:{h.forward_port}",
            ssl,
            "[green]yes[/]" if h.enabled else "[red]no[/]",
        )
    console.print(t)
    console.print(f"\n[dim]{len(hosts)} proxy host(s)[/]")


def _resolve_certificate_id(
    npm_cfg,
    certificate_id: int | None,
    certificate_name: str | None,
) -> int:
    """Resolve a --certificate-id / --certificate-name pair to a concrete NPM
    certificate id, or 0 (no cert) if neither was given.

    certificate_name matches against each cert's nice_name or any of its
    domain_names (exact or wildcard, e.g. "local.example.com" matches
    a "*.local.example.com" cert). Prints the known cert list and exits
    on no-match or ambiguous-match, so the caller never silently gets 0.
    """
    if certificate_id is not None and certificate_name is not None:
        console.print("[red]✗[/] Pass only one of --certificate-id / --certificate-name, not both.")
        raise typer.Exit(1)
    if certificate_id is not None:
        return certificate_id
    if certificate_name is None:
        return 0

    certs = npm_list_certificates(npm_cfg)

    def _matches(c) -> bool:
        if certificate_name == c.nice_name:
            return True
        for d in c.domain_names:
            if d == certificate_name:
                return True
            if d.startswith("*.") and certificate_name.endswith(d[1:]):
                return True
        return False

    matches = [c for c in certs if _matches(c)]
    if not matches:
        console.print(f"[red]✗[/] No certificate matches '{certificate_name}'. Known certificates:")
        for c in certs:
            console.print(f"  #{c.id}  {c.nice_name}  ({', '.join(c.domain_names)})")
        raise typer.Exit(1)
    if len(matches) > 1:
        console.print(f"[red]✗[/] '{certificate_name}' matches multiple certificates — use --certificate-id instead:")
        for c in matches:
            console.print(f"  #{c.id}  {c.nice_name}  ({', '.join(c.domain_names)})")
        raise typer.Exit(1)
    return matches[0].id


@npm_app.command("create")
def npm_create(
    domain: str = typer.Argument(..., help="Domain name, e.g. myservice.local.example.com"),
    forward_host: str = typer.Argument(..., help="IP or hostname to forward to"),
    forward_port: int = typer.Argument(..., help="Port to forward to"),
    scheme: str = typer.Option("http", "--scheme", help="http or https"),
    websocket: bool = typer.Option(True, "--websocket/--no-websocket", help="Allow websocket upgrade"),
    block_exploits: bool = typer.Option(True, "--block-exploits/--no-block-exploits"),
    certificate_id: int | None = typer.Option(
        None, "--certificate-id", help="Existing NPM certificate id to attach (see 'atc npm certs'). 0/omitted = no cert.",
    ),
    certificate_name: str | None = typer.Option(
        None, "--certificate-name",
        help="Attach a cert by name/domain instead of id, e.g. '*.local.example.com' (see 'atc npm certs'). Errors out on no/ambiguous match rather than silently leaving the host cert-less.",
    ),
    ssl_forced: bool = typer.Option(
        False, "--ssl-forced/--no-ssl-forced", help="Force SSL (requires a certificate to actually be attached).",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Create a new proxy host. Fails loudly if the domain already exists — use 'update' instead."""
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)

    existing = npm_find_proxy_host(npm_cfg, domain)
    if existing:
        console.print(f"[red]✗[/] {domain} already exists as proxy host #{existing.id}. Use 'atc npm update' instead.")
        raise typer.Exit(1)

    resolved_cert_id = _resolve_certificate_id(npm_cfg, certificate_id, certificate_name)
    if ssl_forced and not resolved_cert_id:
        console.print("[red]✗[/] --ssl-forced requires a certificate — pass --certificate-id or --certificate-name (see 'atc npm certs').")
        raise typer.Exit(1)

    console.print(f"Creating proxy host: [bold]{domain}[/] → [cyan]{scheme}://{forward_host}:{forward_port}[/]")
    if resolved_cert_id:
        console.print(f"  SSL: certificate #{resolved_cert_id}{' (forced)' if ssl_forced else ''}")
    else:
        console.print("  SSL: [yellow]none — plain HTTP, no cert attached[/]")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Creating…[/]"):
        host = npm_create_proxy_host(
            npm_cfg, domain, forward_host, forward_port,
            forward_scheme=scheme, block_exploits=block_exploits, allow_websocket_upgrade=websocket,
            certificate_id=resolved_cert_id, ssl_forced=ssl_forced,
        )
    console.print(f"[green]✓[/] Created proxy host #{host.id}: {domain}")


@npm_app.command("update")
def npm_update(
    domain: str = typer.Argument(..., help="Domain of the existing proxy host to update"),
    forward_host: str | None = typer.Option(None, "--forward-host", help="New forward host/IP"),
    forward_port: int | None = typer.Option(None, "--forward-port", help="New forward port"),
    scheme: str | None = typer.Option(None, "--scheme", help="New forward scheme (http/https)"),
    certificate_id: int | None = typer.Option(
        None, "--certificate-id", help="Attach this existing NPM certificate id (see 'atc npm certs'). Pass 0 to detach.",
    ),
    certificate_name: str | None = typer.Option(
        None, "--certificate-name",
        help="Attach a cert by name/domain instead of id, e.g. '*.local.example.com' (see 'atc npm certs').",
    ),
    ssl_forced: bool | None = typer.Option(None, "--ssl-forced/--no-ssl-forced", help="Force SSL on/off"),
    websocket: bool | None = typer.Option(None, "--websocket/--no-websocket"),
    block_exploits: bool | None = typer.Option(None, "--block-exploits/--no-block-exploits"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Update an existing proxy host (forward target, cert, SSL enforcement, etc).

    Common fix: a host created without a cert (see 'SSL: —' in 'atc npm list')
    is silently served over plain HTTP or falls through to the backend's own
    cert — attach the right one here, e.g.:
      atc npm update mail.local.example.com --certificate-name '*.local.example.com' --ssl-forced
    """
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)

    host = npm_find_proxy_host(npm_cfg, domain)
    if not host:
        console.print(f"[red]✗[/] No proxy host found for {domain}. Use 'atc npm create' instead.")
        raise typer.Exit(1)

    fields: dict = {}
    if forward_host is not None:
        fields["forward_host"] = forward_host
    if forward_port is not None:
        fields["forward_port"] = forward_port
    if scheme is not None:
        fields["forward_scheme"] = scheme
    if websocket is not None:
        fields["allow_websocket_upgrade"] = websocket
    if block_exploits is not None:
        fields["block_exploits"] = block_exploits

    if certificate_id is not None or certificate_name is not None:
        resolved_cert_id = _resolve_certificate_id(npm_cfg, certificate_id, certificate_name)
        fields["certificate_id"] = resolved_cert_id
        fields["http2_support"] = bool(resolved_cert_id)
    if ssl_forced is not None:
        fields["ssl_forced"] = ssl_forced

    if not fields:
        console.print("[yellow]Nothing to update — pass at least one option.[/]")
        raise typer.Exit(0)

    effective_cert_id = fields.get("certificate_id", host.certificate_id)
    if fields.get("ssl_forced", host.ssl_forced) and not effective_cert_id:
        console.print("[red]✗[/] --ssl-forced requires a certificate — pass --certificate-id/--certificate-name too.")
        raise typer.Exit(1)

    console.print(f"Updating proxy host #{host.id}: [bold]{domain}[/]")
    for k, v in fields.items():
        console.print(f"  {k}: {v}")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    with console.status("[bold]Updating…[/]"):
        updated = npm_update_proxy_host(npm_cfg, host.id, fields)
    console.print(f"[green]✓[/] Updated proxy host #{updated.id}: {domain}")


@npm_app.command("delete")
def npm_delete(
    domain: str = typer.Argument(..., help="Domain of the proxy host to delete"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Delete a proxy host by domain."""
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)

    host = npm_find_proxy_host(npm_cfg, domain)
    if not host:
        console.print(f"[red]✗[/] No proxy host found for {domain}")
        raise typer.Exit(1)

    console.print(f"Deleting proxy host #{host.id}: [bold]{domain}[/] → {host.forward_scheme}://{host.forward_host}:{host.forward_port}")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    npm_delete_proxy_host(npm_cfg, host.id)
    console.print("[green]✓[/] Deleted.")


@npm_app.command("certs")
def npm_certs(
    output: str = typer.Option("table", "-o", "--output", help="table | json"),
) -> None:
    """List SSL certificates known to NPM."""
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)
    certs = npm_list_certificates(npm_cfg)

    if output == "json":
        console.print_json(_json.dumps([
            {"id": c.id, "name": c.nice_name, "domains": c.domain_names, "provider": c.provider, "expires": c.expires_on}
            for c in certs
        ]))
        return

    t = Table(box=box.SIMPLE_HEAVY)
    t.add_column("ID", justify="right")
    t.add_column("Name", style="bold")
    t.add_column("Domain(s)")
    t.add_column("Provider")
    t.add_column("Expires")
    for c in certs:
        t.add_row(str(c.id), c.nice_name, ", ".join(c.domain_names), c.provider, c.expires_on or "—")
    console.print(t)


# ── backup freshness reporting (writes to InfluxDB for Grafana) ───────────────
# Read-only against Proxmox — Proxmox owns the actual backup schedule (e.g.
# the weekly Sunday 04:00 vzdump job, see 'atc backup list' above). This just
# snapshots freshness/size into InfluxDB so Grafana can show staleness trends
# and catch things like a VM silently falling out of the backup rotation.


@backup_app.command("snapshot")
def backup_snapshot() -> None:
    """Compute per-VM backup freshness and write it to InfluxDB for Grafana.

    Read-only against Proxmox (just lists existing backup files) — writes
    only to the 'proxmox' InfluxDB bucket, measurement 'backup_freshness'.
    Run this manually whenever you want the dashboard refreshed (no cron
    wired up by default).
    """
    cfg = _load()
    cluster = asyncio.run(fetch_cluster_status(cfg.proxmox))
    online = [n.name for n in cluster.nodes if n.online]
    backups = list_backups(cfg.proxmox, online)

    latest: dict[int, BackupFile] = {}
    for b in backups:
        if b.vmid not in latest or b.ctime > latest[b.vmid].ctime:
            latest[b.vmid] = b

    guest_names = {g.vmid: g.name for g in cluster.guests}
    now = datetime.now(UTC).timestamp()

    points = []
    for vmid, b in latest.items():
        age_hours = (now - b.ctime) / 3600
        points.append({
            "tags": {
                "vmid": str(vmid),
                "name": guest_names.get(vmid, b.notes) or str(vmid),
                "storage": b.storage,
                "node": b.node,
            },
            "fields": {
                "age_hours": round(age_hours, 2),
                "size_bytes": int(b.size),
                "last_backup_epoch": int(b.ctime),
            },
        })

    if not cfg.influxdb:
        console.print("[red]✗[/] influxdb not configured in config.yaml")
        raise typer.Exit(1)

    with console.status(f"[bold]Writing {len(points)} backup-freshness points to InfluxDB…[/]"):
        influx_write_points(cfg.influxdb, "proxmox", "backup_freshness", points)

    console.print(f"[green]✓[/] Wrote freshness data for {len(points)} VM(s)/CT(s) to InfluxDB.")
    stale = [p for p in points if p["fields"]["age_hours"] > 24 * 8]
    if stale:
        console.print(f"[yellow]⚠[/]  {len(stale)} VM(s) with backups older than 8 days:")
        for p in stale:
            console.print(f"    VMID {p['tags']['vmid']} ({p['tags']['name']}): {p['fields']['age_hours']/24:.1f}d ago")


# ── service publish (DNS + NPM combined) ─────────────────────────────────────

service_app = typer.Typer(
    help="Cross-cutting service deployment helpers (DNS + reverse proxy in one step)",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(service_app, name="service")


@service_app.command("publish")
def service_publish(
    domain: str = typer.Argument(..., help="Local domain, e.g. myservice.local.example.com"),
    forward_host: str = typer.Argument(..., help="IP the service actually runs on, e.g. 192.168.1.100"),
    forward_port: int = typer.Argument(..., help="Port the service listens on"),
    dns_ip: str | None = typer.Option(
        None, "--dns-ip",
        help="IP to point the DNS record at. Defaults to forward_host — pass explicitly if NPM and the DNS target differ (e.g. NPM host IP vs. a Docker-internal service IP).",
    ),
    scheme: str = typer.Option("http", "--scheme", help="http or https, for the NPM forward"),
    websocket: bool = typer.Option(True, "--websocket/--no-websocket"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """One-shot: add the local DNS record (Pi-hole) AND the reverse-proxy host (NPM) for a new service.

    This is the two manual steps (pihole dns add + npm create) collapsed into
    one, for the common case of standing up a new internal service with its
    own subdomain. Runs DNS first, then NPM — if NPM fails, the DNS record
    is left in place (rerun 'atc npm create' once the issue is fixed rather
    than re-running this whole command, to avoid a duplicate DNS attempt).
    """
    cfg = _load()
    npm_cfg = _npm_cfg(cfg)
    primary_pihole = _pihole_primary(cfg)
    resolved_dns_ip = dns_ip or forward_host

    console.print(f"[bold]Publishing service:[/] {domain}")
    console.print(f"  DNS:   {domain} → {resolved_dns_ip}  (on {primary_pihole.name})")
    console.print(f"  Proxy: {domain} → {scheme}://{forward_host}:{forward_port}  (NPM)")
    if not yes and not Confirm.ask("Continue?"):
        raise typer.Exit(0)

    existing_host = npm_find_proxy_host(npm_cfg, domain)
    if existing_host:
        console.print(f"[red]✗[/] {domain} already exists as NPM proxy host #{existing_host.id} — aborting before touching DNS. Use 'atc npm update' for changes.")
        raise typer.Exit(1)

    with console.status("[bold]Adding DNS record…[/]"):
        dns_ok, dns_err = asyncio.run(add_custom_dns(primary_pihole, domain, resolved_dns_ip))
    if not dns_ok:
        console.print(f"[red]✗[/] DNS record failed — {dns_err}")
        raise typer.Exit(1)
    console.print("[green]✓[/] DNS record added.")

    with console.status("[bold]Creating NPM proxy host…[/]"):
        try:
            host = npm_create_proxy_host(
                npm_cfg, domain, forward_host, forward_port,
                forward_scheme=scheme, allow_websocket_upgrade=websocket,
            )
        except Exception as e:
            console.print(f"[red]✗[/] NPM proxy host failed — {e}")
            console.print(f"[yellow]![/] DNS record for {domain} was already added and was NOT rolled back. "
                          f"Fix the NPM issue and run 'atc npm create {domain} {forward_host} {forward_port}' "
                          f"directly rather than re-running publish (it would try to re-add the same DNS entry).")
            raise typer.Exit(1)

    console.print(f"[green]✓[/] NPM proxy host #{host.id} created.")
    console.print(f"\n[bold green]{domain}[/] is live — https://{domain} once DNS propagates (Pi-hole is usually instant on your LAN).")


@pihole_app.command("audit")
def pihole_audit(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """Flag connected UniFi clients that Pi-hole has never seen a query from.

    Cross-checks the live UniFi client list against every Pi-hole instance's
    network table (devices that have ever queried it). Anything connected to
    the network but missing from Pi-hole's history is likely using a
    different DNS server — misconfigured DHCP, a hardcoded resolver, or DoH.
    """
    cfg = _load()
    instances = _pihole_instances(cfg)
    unifi_cfg = _unifi_cfg(cfg)

    with console.status("[bold]Fetching UniFi clients and Pi-hole query history…[/]"):
        with _unifi_guard():
            clients = [c for c in unifi_fetch_clients(unifi_cfg, site=unifi_cfg.site) if c.ip]
        seen_ips, errors = asyncio.run(fetch_seen_ips_all(instances))

    for name, err in errors:
        console.print(f"[yellow]⚠[/]  {name}: could not fetch query history — {err}")

    bypassing = [c for c in clients if c.ip not in seen_ips]

    if output == _Out.json:
        console.print_json(_json.dumps([
            {"ip": c.ip, "mac": c.mac, "name": c.display_name, "network": c.network, "wired": c.is_wired}
            for c in bypassing
        ]))
        return

    if not bypassing:
        console.print(f"\n[green]✓[/] All {len(clients)} connected client(s) have been seen by Pi-hole.")
        return

    _print_clients_table(sorted(bypassing, key=lambda x: x.ip))
    console.print(
        f"\n[yellow]{len(bypassing)}[/] of [bold]{len(clients)}[/] connected client(s) "
        f"have not been seen by any Pi-hole instance — check their DNS settings."
    )


# ── ha ────────────────────────────────────────────────────────────────────────

ha_app = typer.Typer(
    help="Manage Home Assistant",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(ha_app, name="ha")


def _ha(cfg) -> object:
    if cfg.ha is None:
        console.print("[red]No homeassistant section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.ha


@ha_app.command("status")
def ha_status() -> None:
    """Show Home Assistant version and state."""
    cfg = _load()
    ha_cfg = _ha(cfg)
    with console.status("[bold]Querying Home Assistant…[/]"):
        s = ha_get_status(ha_cfg)

    if s.online:
        state_color = "green" if s.state == "RUNNING" else "yellow"
        console.print(f"[green]●[/] Home Assistant [bold]{s.version}[/]")
        console.print(f"  State:    [{state_color}]{s.state}[/]")
        if s.location:
            console.print(f"  Location: {s.location}")
        console.print(f"  URL:      [dim]{ha_cfg.base_url}[/]")
    else:
        console.print("[red]●[/] Home Assistant — offline")
        console.print(f"  [dim]{s.error}[/]")
        raise typer.Exit(1)


@ha_app.command("get")
def ha_get(
    entity_id: str = typer.Argument(..., help="Entity ID, e.g. sensor.loft_temperature"),
) -> None:
    """Get the current state and attributes of an entity."""
    cfg = _load()
    ha_cfg = _ha(cfg)
    try:
        s = get_entity_state(ha_cfg, entity_id)
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)

    unit = s.attributes.get("unit_of_measurement", "")
    friendly = s.attributes.get("friendly_name", "")
    state_str = f"{s.state}{(' ' + unit) if unit else ''}"

    console.print(f"[bold]{entity_id}[/]" + (f"  [dim]{friendly}[/]" if friendly else ""))
    console.print(f"  State:   [cyan]{state_str}[/]")

    skip = {"unit_of_measurement", "friendly_name"}
    attrs = {k: v for k, v in s.attributes.items() if k not in skip}
    if attrs:
        console.print("  Attributes:")
        for k, v in attrs.items():
            console.print(f"    [dim]{k}:[/] {v}")

    if s.last_changed:
        console.print(f"  Changed: [dim]{s.last_changed[:19].replace('T', ' ')}[/]")


@ha_app.command("turn-on")
def ha_turn_on(
    entity_id: str = typer.Argument(..., help="Entity ID to turn on"),
) -> None:
    """Turn on an entity (switch, light, fan, etc.)."""
    cfg = _load()
    ha_cfg = _ha(cfg)
    try:
        ha_call_service(ha_cfg, "homeassistant", "turn_on", {"entity_id": entity_id})
        console.print(f"[green]✓[/] Turned on [bold]{entity_id}[/]")
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)


@ha_app.command("turn-off")
def ha_turn_off(
    entity_id: str = typer.Argument(..., help="Entity ID to turn off"),
) -> None:
    """Turn off an entity (switch, light, fan, etc.)."""
    cfg = _load()
    ha_cfg = _ha(cfg)
    try:
        ha_call_service(ha_cfg, "homeassistant", "turn_off", {"entity_id": entity_id})
        console.print(f"[green]✓[/] Turned off [bold]{entity_id}[/]")
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)


@ha_app.command("call")
def ha_call(
    service: str = typer.Argument(..., help="domain.service, e.g. light.turn_on"),
    entity_id: str | None = typer.Argument(None, help="Entity ID (optional)"),
    data: str | None = typer.Option(None, "--data", "-d", help='Extra JSON data, e.g. \'{"brightness": 128}\''),
) -> None:
    """Call a Home Assistant service."""
    cfg = _load()
    ha_cfg = _ha(cfg)

    if "." not in service:
        console.print("[red]Service must be in domain.service format, e.g. light.turn_on[/]")
        raise typer.Exit(1)

    domain, svc = service.split(".", 1)
    payload: dict = {}
    if entity_id:
        payload["entity_id"] = entity_id
    if data:
        try:
            payload.update(_json.loads(data))
        except _json.JSONDecodeError as e:
            console.print(f"[red]Invalid JSON in --data: {e}[/]")
            raise typer.Exit(1)

    try:
        changed = ha_call_service(ha_cfg, domain, svc, payload)
        console.print(f"[green]✓[/] Called [bold]{service}[/]" + (f" on {entity_id}" if entity_id else ""))
        if changed:
            console.print(f"  [dim]{len(changed)} state(s) affected[/]")
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)


@ha_app.command("reload")
def ha_reload(
    domain: str | None = typer.Argument(
        None,
        help="Domain to reload (automation, script, template, …). Omit for all.",
    ),
) -> None:
    """Reload YAML configuration — all or a specific domain."""
    cfg = _load()
    ha_cfg = _ha(cfg)

    if domain:
        svc_domain, svc_name = domain, "reload"
        label = f"{domain} YAML"
    else:
        svc_domain, svc_name = "homeassistant", "reload_all"
        label = "all YAML configuration"

    try:
        ha_call_service(ha_cfg, svc_domain, svc_name)
        console.print(f"[green]✓[/] Reloaded {label}.")
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)


@ha_app.command("stats")
def ha_stats() -> None:
    """Show configured sensor stats (power, temperature, humidity, etc.)."""
    cfg = _load()
    ha_cfg = _ha(cfg)

    if not ha_cfg.stats:
        console.print("[yellow]No stats configured. Add a 'stats' list under 'homeassistant' in config.yaml.[/]")
        raise typer.Exit(1)

    with console.status("[bold]Fetching stats…[/]"):
        results = ha_get_stats(ha_cfg)

    t = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    t.add_column("Name", style="bold", min_width=20)
    t.add_column("Value", min_width=12)
    t.add_column("Entity", style="dim")

    for r in results:
        t.add_row(r.cfg.name, r.display, r.cfg.entity)

    console.print(t)


@ha_app.command("restart")
def ha_restart(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Restart the Home Assistant core."""
    cfg = _load()
    ha_cfg = _ha(cfg)

    console.print("[yellow]⚠[/]  This will restart Home Assistant.")
    if not yes and not Confirm.ask("Restart Home Assistant core?"):
        raise typer.Exit(0)

    try:
        ha_call_service(ha_cfg, "homeassistant", "restart")
        console.print("[green]✓[/] Restart initiated.")
    except Exception as e:
        console.print(f"[red]✗[/] {e}")
        raise typer.Exit(1)


@ha_app.command("updates")
def ha_updates() -> None:
    """List pending updates (core, supervisor, OS, HACS, integrations, add-ons)."""
    cfg = _load()
    ha_cfg = _ha(cfg)
    with console.status("[bold]Fetching update entities…[/]"):
        try:
            updates = ha_list_updates(ha_cfg, pending_only=True)
        except Exception as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1)

    if not updates:
        console.print("[green]✓[/] All up to date.")
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("Category", style="dim", min_width=12)
    t.add_column("Name", style="bold", min_width=24)
    t.add_column("Installed", justify="right", min_width=10)
    t.add_column("Available", justify="right", style="yellow", min_width=10)
    t.add_column("Entity ID", style="dim")

    for u in sorted(updates, key=lambda x: (x.short_category, x.title)):
        t.add_row(u.short_category, u.title, u.installed_version or "—", u.latest_version or "—", u.entity_id)

    console.print(t)
    console.print(f"[dim]{len(updates)} update(s) available. Run [bold]atc ha update --all[/] to install all.[/]")


@ha_app.command("update")
def ha_update(
    entity_id: str | None = typer.Argument(None, help="Specific update entity ID (e.g. update.home_assistant_core_update)"),
    all_: bool = typer.Option(False, "--all", help="Install all pending updates"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Install a specific update or all pending updates."""
    cfg = _load()
    ha_cfg = _ha(cfg)

    if not entity_id and not all_:
        console.print("[yellow]Specify an entity ID or pass --all.[/]  Run [bold]atc ha updates[/] to list pending.")
        raise typer.Exit(1)

    with console.status("[bold]Fetching update entities…[/]"):
        try:
            pending = ha_list_updates(ha_cfg, pending_only=True)
        except Exception as e:
            console.print(f"[red]✗[/] {e}")
            raise typer.Exit(1)

    if all_:
        targets = pending
    else:
        targets = [u for u in pending if u.entity_id == entity_id]
        if not targets:
            # Maybe entity exists but is already up to date — check explicitly
            console.print(f"[yellow]No pending update found for[/] [bold]{entity_id}[/]")
            raise typer.Exit(1)

    if not targets:
        console.print("[green]✓[/] Nothing to update.")
        return

    not_installable = [u for u in targets if not u.supports_install]
    if not_installable:
        targets = [u for u in targets if u.supports_install]
        for u in not_installable:
            console.print(f"[dim]ℹ  {u.title} — no API install support, skipped. Use the HA UI.[/]")
        if not targets:
            raise typer.Exit(0)

    console.print(f"Installing [bold]{len(targets)}[/] update(s):")
    for u in targets:
        console.print(f"  [dim]•[/] [bold]{u.title}[/]  {u.installed_version} → [yellow]{u.latest_version}[/]")

    if not yes and not Confirm.ask("Proceed?"):
        raise typer.Exit(0)

    errors = []
    for u in targets:
        try:
            ha_call_service(ha_cfg, "update", "install", {"entity_id": u.entity_id})
            console.print(f"[green]✓[/] {u.title}")
        except Exception as e:
            console.print(f"[red]✗[/] {u.title}: {e}")
            errors.append(u.entity_id)

    if errors:
        raise typer.Exit(1)


# ── certs ─────────────────────────────────────────────────────────────────────

certs_app = typer.Typer(
    help="Show TLS certificate expiry for all configured endpoints.",
    no_args_is_help=False,
    rich_markup_mode="rich",
)
app.add_typer(certs_app, name="certs")


def _certs_check() -> None:
    cfg = _load()
    if not cfg.tls_checks:
        console.print("[yellow]No TLS checks configured. Add a 'tls:' section to config.yaml.[/]")
        raise typer.Exit(0)

    with console.status("[bold]Checking certificates…[/]"):
        results: list[CertStatus] = asyncio.run(check_all_certs(cfg.tls_checks))

    t = Table(box=box.SIMPLE, pad_edge=False)
    t.add_column("Name", style="cyan", no_wrap=True)
    t.add_column("Host:Port", style="dim")
    t.add_column("Subject")
    t.add_column("Expires")
    t.add_column("Days Left", justify="right")

    for r in results:
        host_port = f"{r.host}:{r.port}"
        if not r.ok:
            t.add_row(r.name, host_port, "—", "—", f"[red]ERR: {r.error[:35]}[/]")
            continue
        expiry_str = r.expiry.strftime("%Y-%m-%d") if r.expiry else "—"
        if r.days_left <= 14:
            days_str = f"[red bold]{r.days_left}d ⚠[/]"
        elif r.days_left <= 30:
            days_str = f"[yellow]{r.days_left}d[/]"
        else:
            days_str = f"[green]{r.days_left}d[/]"
        t.add_row(r.name, host_port, r.subject, expiry_str, days_str)

    console.print(t)


@certs_app.callback(invoke_without_command=True)
def certs_default(ctx: typer.Context) -> None:
    """Show TLS certificate expiry for all configured endpoints."""
    if ctx.invoked_subcommand is None:
        _certs_check()


@certs_app.command("check")
def certs_check() -> None:
    """Show TLS certificate expiry for all configured endpoints. (same as bare 'atc certs')"""
    _certs_check()



# ── metrics (Prometheus) ─────────────────────────────────────────────────────

metrics_app = typer.Typer(
    help="Run ad-hoc PromQL queries against Prometheus.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(metrics_app, name="metrics")


def _require_prometheus(cfg: Config):
    if not cfg.prometheus:
        console.print("[yellow]No Prometheus configured. Add a 'prometheus:' section to config.yaml.[/]")
        raise typer.Exit(0)
    return cfg.prometheus


@metrics_app.command("query")
def metrics_query(
    promql: str = typer.Argument(..., help="PromQL expression, e.g. 'up' or 'node_load1'"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Instant PromQL query — current value(s) of an expression."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    pcfg = _require_prometheus(cfg)

    try:
        with console.status("[bold]Querying Prometheus…[/]"):
            results = prom_query(pcfg, promql)
    except Exception as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)

    if not results:
        console.print("[dim](no results)[/]")
        return

    if output == _Out.json:
        console.print_json(_json.dumps([
            {"metric": r.metric, "value": r.value, "timestamp": r.timestamp}
            for r in results
        ]))
        return

    t = Table(box=box.SIMPLE, pad_edge=False)
    t.add_column("Labels", style="cyan")
    t.add_column("Value", justify="right")
    for r in results:
        labels = ", ".join(f"{k}={v}" for k, v in r.metric.items() if k != "__name__")
        name = r.metric.get("__name__", "")
        label_str = f"{name}{{{labels}}}" if labels else (name or "[dim](scalar)[/]")
        t.add_row(label_str, f"{r.value:g}")
    console.print(t)


@metrics_app.command("range")
def metrics_range(
    promql: str = typer.Argument(..., help="PromQL expression"),
    minutes: int = typer.Option(60, "--minutes", "-m", help="Lookback window in minutes"),
    step: int = typer.Option(60, "--step", "-s", help="Sample step in seconds"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Range PromQL query — samples over a time window (for trend/history, not just a snapshot)."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    pcfg = _require_prometheus(cfg)

    try:
        with console.status("[bold]Querying Prometheus…[/]"):
            results = prom_query_range(pcfg, promql, minutes, step)
    except Exception as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)

    if not results:
        console.print("[dim](no results)[/]")
        return

    if output == _Out.json:
        console.print_json(_json.dumps([
            {"metric": r.metric, "values": r.values}
            for r in results
        ]))
        return

    for r in results:
        labels = ", ".join(f"{k}={v}" for k, v in r.metric.items() if k != "__name__")
        name = r.metric.get("__name__", "")
        label_str = f"{name}{{{labels}}}" if labels else (name or "(scalar)")
        console.print(f"[cyan]{label_str}[/]")
        if not r.values:
            console.print("  [dim](no samples)[/]")
            continue
        vals = [v for _, v in r.values]
        console.print(
            f"  [dim]{len(r.values)} samples · "
            f"min={min(vals):g} max={max(vals):g} last={vals[-1]:g}[/]"
        )
        t = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="dim")
        t.add_column("Time")
        t.add_column("Value", justify="right")
        for ts, val in r.values[-20:]:
            t.add_row(datetime.fromtimestamp(ts).strftime("%H:%M:%S"), f"{val:g}")
        console.print(t)


@metrics_app.command("names")
def metrics_names(
    match: str = typer.Argument("", help="Optional substring filter, e.g. 'cpu'"),
) -> None:
    """List available metric names (discovery — 'what can I query?')."""
    cfg = _load()
    pcfg = _require_prometheus(cfg)

    try:
        with console.status("[bold]Fetching metric names…[/]"):
            names = prom_list_names(pcfg, match)
    except Exception as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)

    if not names:
        console.print("[dim](no matching metric names)[/]")
        return
    for n in names:
        console.print(n)
    console.print(f"\n[dim]{len(names)} metric name(s)[/]")


# ── uptimekuma ────────────────────────────────────────────────────────────────

from lib.uptimekuma import fetch_monitors as _uk_fetch, status_label as _uk_status

uptimekuma_app = typer.Typer(
    help="Show Uptime Kuma monitor statuses. [dim](up)[/dim]",
    no_args_is_help=False,
    rich_markup_mode="rich",
)
app.add_typer(uptimekuma_app, name="uptimekuma")


def _uk_render(failed: bool, output: _Out) -> None:
    cfg = _load()
    if not cfg.uptimekuma:
        console.print(
            "[yellow]No Uptime Kuma configured. "
            "Add an 'uptimekuma:' section to config.yaml.[/]"
        )
        raise typer.Exit(0)

    with console.status("[bold]Fetching Uptime Kuma status…[/]"):
        try:
            monitors = _uk_fetch(cfg.uptimekuma)
        except Exception as e:
            console.print(f"[red]❌  {e}[/]")
            raise typer.Exit(1)

    if not monitors:
        console.print("[yellow]No monitors found.[/]")
        raise typer.Exit(0)

    down        = sum(1 for m in monitors if m.status == 0)
    up          = sum(1 for m in monitors if m.status == 1)
    pending     = sum(1 for m in monitors if m.status == 2)
    maintenance = sum(1 for m in monitors if m.status == 3)
    visible     = [m for m in monitors if m.status == 0] if failed else monitors

    if failed and not visible:
        console.print("[green]✓  All monitors up.[/]")
        return

    if output == _Out.json:
        console.print_json(_json.dumps([
            {
                "id":          m.id,
                "name":        m.name,
                "group":       m.group,
                "status":      m.status,
                "latency_ms":  m.latency_ms,
                "uptime_24h":  round(m.uptime_24h  * 100, 2),
                "uptime_720h": round(m.uptime_720h * 100, 2),
            }
            for m in visible
        ]))
        return

    def _lat_str(m) -> str:
        if m.status != 1 or not m.latency_ms:
            return "[dim]—[/]"
        ms = m.latency_ms
        color = "green" if ms < 100 else ("yellow" if ms < 500 else "red")
        return f"[{color}]{ms}ms[/]"

    def _uptime_str(pct: float) -> str:
        p = pct * 100
        color = "green" if p >= 99.0 else ("yellow" if p >= 95.0 else "red")
        return f"[{color}]{p:.1f}%[/]"

    def _bar(pct: float, width: int = 10) -> str:
        filled = round(pct * width)
        p = pct * 100
        color = "green" if p >= 99.0 else ("yellow" if p >= 95.0 else "red")
        return f"[{color}]{'█' * filled}[/][dim]{'░' * (width - filled)}[/]"

    # Build ordered groups preserving encounter order
    groups: dict[str, list] = {}
    for m in visible:
        key = m.group or ""
        groups.setdefault(key, []).append(m)

    # If all monitors share one unnamed group, skip section headers
    show_groups = not (len(groups) == 1 and "" in groups)

    t = Table(box=box.SIMPLE, pad_edge=False, show_header=True, header_style="dim")
    t.add_column("", width=2)
    t.add_column("Monitor", style="bold", min_width=22)
    t.add_column("Latency", justify="right", min_width=7)
    t.add_column("24h",    justify="right", min_width=6)
    t.add_column("30d",    justify="right", min_width=6)
    t.add_column("",       min_width=11, no_wrap=True)   # bar
    t.add_column("Status", min_width=13)

    first = True
    for group_name, mons in groups.items():
        if show_groups and group_name:
            if not first:
                t.add_row("", "", "", "", "", "", "")
            t.add_row("", f"[dim italic]{group_name}[/]", "", "", "", "", "")
            first = False
        for m in mons:
            label, color = _uk_status(m.status)
            t.add_row(
                f"[{color}]●[/]",
                m.name,
                _lat_str(m),
                _uptime_str(m.uptime_24h),
                _uptime_str(m.uptime_720h),
                _bar(m.uptime_720h),
                f"[{color}]{label}[/]",
            )
            first = False

    console.print(t)

    parts: list[str] = []
    if up:          parts.append(f"[green]● {up} up[/]")
    if down:        parts.append(f"[red bold]● {down} down[/]")
    if pending:     parts.append(f"[yellow]● {pending} pending[/]")
    if maintenance: parts.append(f"[blue]● {maintenance} maintenance[/]")
    parts.append(f"[dim]{len(monitors)} total[/]")
    console.print("  " + "  [dim]·[/]  ".join(parts))


@uptimekuma_app.callback(invoke_without_command=True)
def cmd_uptimekuma(
    ctx: typer.Context,
    failed: bool = typer.Option(False, "-f", "--failed", is_flag=True, help="Show only down monitors."),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """Show all monitor statuses."""
    if ctx.invoked_subcommand is not None:
        return
    _uk_render(failed=failed, output=output)


@uptimekuma_app.command("not")
def cmd_uptimekuma_not(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format: table | json"),
) -> None:
    """Show only down monitors."""
    _uk_render(failed=True, output=output)


# ── acars ────────────────────────────────────────────────────────────────────

def _jwt_exp_days_remaining(token: str) -> float | None:
    """Decode a JWT's `exp` claim (no signature verification — we don't hold
    the secret) and return days remaining until expiry, or None if the token
    isn't a 3-part JWT or has no `exp` claim. Never touches the rest of the
    payload (e.g. subject/user id) beyond what's needed here.
    """
    import base64
    import json as _json
    import time

    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = _json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:
        return None
    exp = payload.get("exp")
    if exp is None:
        return None
    return (exp - time.time()) / 86400


def _acars_beszel_findings(
    health,
    cpu_warn: float, cpu_crit: float,
    mem_warn: float, mem_crit: float,
    disk_warn: float, disk_crit: float,
    inode_warn: float, inode_crit: float,
    now: float | None = None,
) -> list[dict]:
    """Turn a BeszelHealth into acars findings. Pure — tested directly.

    Paused systems are skipped entirely; a down system reports only that it's
    down (its other numbers are stale). 0.22-only fields are skipped when an
    older agent doesn't report them, never read as zero."""
    import time as _time

    now = _time.time() if now is None else now
    result: list[dict] = []

    def add(text: str, sev: str) -> None:
        result.append({"text": text, "severity": sev})

    def ago(ts: int) -> str:
        secs = max(0, now - ts)
        if secs < 3600:
            return f"{secs / 60:.0f}m"
        if secs < 172800:
            return f"{secs / 3600:.0f}h"
        return f"{secs / 86400:.0f}d"

    live: dict[str, str] = {}   # system id -> name, for systems that are up
    for s in health.systems:
        if s.status == "paused":
            # deliberately paused monitoring in Beszel — not an incident
            continue
        if not s.online:
            seen = f", last seen {ago(s.last_seen)} ago" if s.last_seen else ""
            add(f"{s.name} — {s.status}{seen}", "CRIT")
            continue
        live[s.id] = s.name
        for label, val, warn, crit in (
            ("CPU", s.cpu_percent, cpu_warn, cpu_crit),
            ("Mem", s.mem_percent, mem_warn, mem_crit),
            ("Disk", s.disk_percent, disk_warn, disk_crit),
            ("Inodes", s.inode_percent, inode_warn, inode_crit),
        ):
            if val is None:
                continue
            if val >= crit:
                add(f"{s.name} — {label} {val:.0f}%", "CRIT")
            elif val >= warn:
                add(f"{s.name} — {label} {val:.0f}%", "WARN")
        if s.pending_updates:
            if s.security_updates:
                add(f"{s.name} — {s.security_updates} security update(s) pending "
                    f"({s.pending_updates} total)", "WARN")
            else:
                add(f"{s.name} — {s.pending_updates} package update(s) pending", "INFO")

    for c in health.containers:
        host = live.get(c.system_id)
        if host is None:
            continue
        label = f"{c.stack}/{c.name}" if c.stack and c.stack != c.name else c.name
        if c.crashed:
            add(f"{host} — container {label} crashed ({c.status})", "CRIT")
        else:
            add(f"{host} — container {label} unhealthy ({c.status})", "WARN")
    for u in health.services:
        host = live.get(u.system_id)
        if host is None:
            continue
        if u.state == "failed":
            add(f"{host} — service {u.name} failed", "WARN")
        else:
            add(f"{host} — timer {u.name} inactive (won't fire)", "WARN")
    for d in health.disks:
        host = live.get(d.system_id)
        if host is None:
            continue
        add(f"{host} — {d.kind} {d.name}: {d.detail}", d.severity)
    for coll, err in sorted(health.unreadable.items()):
        if "404" in err:
            continue   # pre-0.22 hub: the collection doesn't exist
        add(f"beszel — couldn't read {coll}: {err[:120]}", "INFO")
    return result


def _acars_fetch_beszel(
    cfg,
    cpu_warn: float, cpu_crit: float,
    mem_warn: float, mem_crit: float,
    disk_warn: float, disk_crit: float,
    token_warn_days: int,
    inode_warn: float = 85.0, inode_crit: float = 95.0,
) -> list[dict]:
    """Beszel: down systems, resource thresholds (CPU/Mem/Disk/Inodes),
    pending updates, unhealthy/crashed containers, failed systemd units,
    SMART/RAID and ZFS pool health, and API key expiry. Returns
    [{text, severity}], raises on real fetch errors.

    Note: an expired/invalid Beszel token doesn't raise or 401 — PocketBase
    silently returns zero systems for it (fetch raises on that) — and the
    key's own JWT `exp` claim is checked here as an early warning.
    """
    import asyncio as _asyncio

    from lib.beszel import fetch_health

    result: list[dict] = []

    days_left = _jwt_exp_days_remaining(cfg.api_key) if cfg.auth_mode == "api_key" else None
    if days_left is not None:
        if days_left < 0:
            result.append({
                "text": f"beszel-api-key — EXPIRED {abs(days_left):.1f}d ago (systems silently show empty, not an error)",
                "severity": "CRIT",
            })
        elif days_left <= token_warn_days:
            result.append({
                "text": f"beszel-api-key — expires in {days_left:.1f}d, create a new key in Beszel > Settings > API Keys",
                "severity": "WARN",
            })

    health = _asyncio.run(fetch_health(cfg))
    result += _acars_beszel_findings(
        health, cpu_warn, cpu_crit, mem_warn, mem_crit, disk_warn, disk_crit, inode_warn, inode_crit,
    )
    return result


def _acars_fetch_prometheus(cfg) -> list[dict]:
    """Fetch firing/pending Prometheus alerts. Returns [{text, severity}], raises on error."""
    import httpx
    _SKIP = {"Watchdog", "NoAlertsFiring", "DeadMansSwitch"}
    result = []
    with httpx.Client(verify=cfg.verify_ssl, timeout=10) as client:
        r = client.get(f"{cfg.base_url}/api/v1/alerts")
        r.raise_for_status()
        for alert in r.json().get("data", {}).get("alerts", []):
            if alert.get("state") not in ("firing", "pending"):
                continue
            labels = alert.get("labels", {})
            name = labels.get("alertname", "?")
            if name in _SKIP:
                continue
            annotations = alert.get("annotations", {})
            severity = labels.get("severity", "")
            summary = annotations.get("summary", annotations.get("description", ""))
            state = alert.get("state", "")
            text = name
            if severity:
                text += f" ({severity})"
            if state == "pending":
                text += " [pending]"
            if summary:
                text += f" — {summary}"
            result.append({"text": text, "severity": severity})
    return result


_ACARS_LOG_WINDOW_MINUTES = 15  # "current", not historical — see atc blackbox for the deep dump


_ACARS_PORT_LINKDOWN_WARN = 3   # link-down events within _ACARS_PORT_WINDOW_HOURS — a handful is normal churn
_ACARS_PORT_LINKDOWN_CRIT = 8   # this many flaps points at a flaky link/NIC, not routine churn
_ACARS_PORT_WINDOW_HOURS = 24   # port counter deltas are measured over this rolling window


def _acars_fetch_unifi(cfg, state_file: Path | None = None, now: float | None = None) -> list[dict]:
    """Devices offline/rebooted/firmware-updated, plus per-port link-flap and error
    counter *increases* on switches. Returns [{text, severity}], raises on error.

    Port counters (link_down_count, rx_errors, tx_errors) are cumulative since the
    switch's own last boot and the controller has no reset endpoint, so raw totals
    would keep alerting on a weeks-old flap. Instead each run's counters are stored
    in `state_file` (see lib.acars_state) and we alert on the increase within the
    last _ACARS_PORT_WINDOW_HOURS. First run, or the first run after a switch
    reboot (counter or uptime went down), only records a baseline. With no
    `state_file`, there is no history and no port alerts at all.

    This is the switch-side symptom (e.g. a flapping host NIC) that otherwise only
    surfaces via manual `atc unifi` digging — see the 2026-10-09 incident, where a
    node's switch uplink port logged 9 link-down events during the node's hang and
    acars said nothing about it.
    """
    import time
    from lib import acars_state
    from lib.unifi import fetch_devices

    result = []
    now_f = time.time() if now is None else now
    now = int(now_f)
    since = now - (_ACARS_LOG_WINDOW_MINUTES * 60)
    window_s = _ACARS_PORT_WINDOW_HOURS * 3600
    window = f"{_ACARS_PORT_WINDOW_HOURS}h"

    state = acars_state.load_state(state_file) if state_file else {"switches": {}}
    acars_state.prune(state, now_f, window_s)

    for d in fetch_devices(cfg, site=cfg.site):
        if d.state != 1:
            result.append({"text": f"{d.name} ({d.model}) — offline (state={d.state})", "severity": "CRIT"})
            continue

        boot_time = now - d.uptime if d.uptime else d.startup_timestamp
        if boot_time and boot_time >= since:
            mins_ago = max(0, (now - boot_time) // 60)
            if d.previous_firmware_version and d.previous_firmware_version != d.version:
                text = f"{d.name} ({d.model}) firmware {d.previous_firmware_version} → {d.version}, rebooted {mins_ago}m ago"
            else:
                text = f"{d.name} ({d.model}) rebooted {mins_ago}m ago"
            result.append({"text": text, "severity": "WARN"})

        if d.type != "usw":
            continue
        raw = d.raw or {}
        # Record every port (not just up ones) so a port that comes back up
        # already has a baseline; only alert on enabled+up ports, as before.
        counters: dict[str, tuple[int, int, int]] = {}
        alertable: dict[str, str] = {}
        for p in raw.get("port_table", []):
            idx = p.get("port_idx")
            if idx is None:
                continue
            counters[str(idx)] = (
                int(p.get("link_down_count", 0) or 0),
                int(p.get("rx_errors", 0) or 0),
                int(p.get("tx_errors", 0) or 0),
            )
            if p.get("enable", True) and p.get("up", False):
                alertable[str(idx)] = p.get("name") or f"Port {idx}"

        switch_key = raw.get("mac") or f"name:{d.name}"
        deltas = acars_state.record_and_diff(state, switch_key, now_f, d.uptime, counters, window_s)

        for idx, port_name in alertable.items():
            if idx not in deltas:
                continue
            d_link, d_rx, d_tx = deltas[idx]
            port_label = f"{d.name} {port_name}"
            if d_rx > 0 or d_tx > 0:
                result.append({
                    "text": f"{port_label} — rx_errors +{d_rx} tx_errors +{d_tx} in last {window}",
                    "severity": "CRIT",
                })
            if d_link >= _ACARS_PORT_LINKDOWN_CRIT:
                result.append({
                    "text": f"{port_label} — {d_link} link-down events in last {window}"
                            " (flaky link/NIC on connected device)",
                    "severity": "CRIT",
                })
            elif d_link >= _ACARS_PORT_LINKDOWN_WARN:
                result.append({
                    "text": f"{port_label} — {d_link} link-down events in last {window}",
                    "severity": "WARN",
                })

    if state_file:
        acars_state.save_state(state_file, state)
    return result


def _acars_fetch_loki(cfg) -> list[dict]:
    """Flagged syslog/pihole lines in the last _ACARS_LOG_WINDOW_MINUTES.
    Returns [{text, severity}], raises on error. Always WARN — these are
    heuristic log-line matches, not a clean up/down signal like the other
    sources, so they shouldn't trip acars' CRIT/exit-1 behavior."""
    from lib.loki import fetch_network_events, fetch_pihole_events

    result = []
    for ts, host, line in fetch_network_events(cfg, _ACARS_LOG_WINDOW_MINUTES):
        prefix = f"{host}: " if host else ""
        result.append({"text": f"{prefix}{line.strip()}", "severity": "WARN"})
    for ts, host, line in fetch_pihole_events(cfg, _ACARS_LOG_WINDOW_MINUTES):
        prefix = f"{host}: " if host else ""
        result.append({"text": f"{prefix}{line.strip()}", "severity": "WARN"})
    return result


# Pi-hole's own FTL message `type` -> severity. Anything not listed defaults
# to WARN (informational/cosmetic) — only genuinely service-impacting types
# are promoted to CRIT. See lib.pihole.fetch_messages_all's docstring for
# why this is a separate, more authoritative source than the Loki log scrape
# above (it's FTL's own curated diagnostic feed, not a keyword grep over
# forwarded syslog — confirmed 2026-10-15: RATE_LIMIT/CERTIFICATE_DOMAIN_
# MISMATCH/LOAD/LIST all showed up here but matched NONE of PIHOLE_LOG_TERMS,
# so they were invisible to acars entirely until this was added).
_PIHOLE_MESSAGE_SEVERITY = {
    "DISK_MESSAGE": "CRIT",       # disk full/near-full on the Pi-hole host
    "CONNECTION_ERROR": "CRIT",   # FTL lost DB/upstream connectivity
}

# FTL keeps messages until someone dismisses them in the UI, so acars drops
# ones older than this (still visible in the Pi-hole UI) — except disk
# messages, since disk space doesn't fix itself.
_ACARS_PIHOLE_MSG_MAX_AGE_HOURS = 24
_PIHOLE_MESSAGE_KEEP_ANY_AGE = {"DISK_MESSAGE", "DISK_EXTENDED"}


def _acars_age_label(age_s: float) -> str:
    """Floored age label: "<1m ago", "5m ago", "2h ago", "3d ago"."""
    age_s = max(0.0, age_s)
    if age_s < 60:
        return "<1m ago"
    if age_s < 3600:
        return f"{int(age_s // 60)}m ago"
    if age_s < 86400:
        return f"{int(age_s // 3600)}h ago"
    return f"{int(age_s // 86400)}d ago"


def _acars_msg_timestamp(m: dict) -> float | None:
    """The message's unix timestamp, or None if missing/invalid."""
    import math

    ts = m.get("timestamp")
    if isinstance(ts, bool):
        return None
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    return ts


def _acars_fetch_pihole_messages(cfgs, now: float | None = None) -> list[dict]:
    """Pi-hole FTL's own diagnostic message feed (GET /api/info/messages),
    across ALL configured instances, not just the primary. Returns
    [{text, severity}], raises only if every instance failed (a single bad
    instance is folded into the text as its own WARN-less entry so the
    others still get reported — mirrors fetch_seen_ips_all's pattern).

    Each text ends with the message's age, e.g. "(2h ago)". Messages older
    than _ACARS_PIHOLE_MSG_MAX_AGE_HOURS are dropped, except the disk types
    in _PIHOLE_MESSAGE_KEEP_ANY_AGE. A message with no usable timestamp is
    kept and marked "(age unknown)" rather than silently hidden."""
    import asyncio as _asyncio
    import time

    from lib.pihole import fetch_messages_all

    if now is None:
        now = time.time()
    max_age_s = _ACARS_PIHOLE_MSG_MAX_AGE_HOURS * 3600
    result = []
    per_instance = _asyncio.run(fetch_messages_all(cfgs))
    all_failed = all(isinstance(msgs, BaseException) for _, msgs in per_instance)
    if all_failed and per_instance:
        raise RuntimeError("; ".join(f"{name}: {msgs}" for name, msgs in per_instance))
    for name, msgs in per_instance:
        if isinstance(msgs, BaseException):
            result.append({"text": f"{name} — messages fetch failed: {msgs}", "severity": "WARN"})
            continue
        for m in msgs:
            mtype = m.get("type", "")
            ts = _acars_msg_timestamp(m)
            if ts is None:
                age = "age unknown"
            else:
                if now - ts > max_age_s and mtype not in _PIHOLE_MESSAGE_KEEP_ANY_AGE:
                    continue
                age = _acars_age_label(now - ts)
            sev = _PIHOLE_MESSAGE_SEVERITY.get(mtype, "WARN")
            result.append({"text": f"{name}: [{mtype or '?'}] {m.get('plain', '')} ({age})", "severity": sev})
    return result


def _acars_fetch_media(cfg) -> list[dict]:
    """Media pipeline problems that otherwise sit silently until someone asks:
    stuck Radarr/Sonarr queue items (import blocked/failed, stalled), *arr
    health checks of type "error", auto-search indexers mostly failing, and
    failed Seerr requests. All WARN — nothing here takes the homelab down.
    Raises only if every configured service failed to answer."""
    from lib.arr import get_queue, group_queue, get_health, get_indexer_health
    from lib.seerr import list_requests, enrich_titles

    result: list[dict] = []
    errors: list[str] = []
    attempted = 0
    for label, acfg in (("Radarr", cfg.radarr), ("Sonarr", cfg.sonarr)):
        if acfg is None:
            continue
        attempted += 1
        try:
            for g in group_queue(get_queue(acfg)):
                if not g.stuck:
                    continue
                f = g.first
                n = f" ({len(g.items)} items)" if len(g.items) > 1 else ""
                why = g.hint or f.error_message or ""
                result.append({"text": f"{label} queue: {g.title[:60]}{n} — {f.tracked_state or f.status}"
                                       + (f": {why[:90]}" if why else ""), "severity": "WARN"})
            health = get_health(acfg)
            for h in health:
                if h.type == "error":
                    result.append({"text": f"{label} health: {h.message[:140]}", "severity": "WARN"})
            ih = get_indexer_health(acfg, health)
            if ih.total and ih.ratio * 100 < cfg.media_search.min_healthy_pct:
                result.append({"text": f"{label}: only {ih.healthy}/{ih.total} auto-search indexers healthy "
                                       f"— searches will be throttled/empty", "severity": "WARN"})
        except Exception as e:
            errors.append(f"{label}: {e}")
    if cfg.seerr is not None:
        attempted += 1
        try:
            failed = list_requests(cfg.seerr, filter="failed", fetch_all=True, enrich=False)
            enrich_titles(cfg.seerr, failed)
            for r in failed:
                result.append({"text": f"Seerr request failed: {r.title} ({r.media_type}, #{r.request_id})",
                                "severity": "WARN"})
        except Exception as e:
            errors.append(f"Seerr: {e}")
    if errors and len(errors) == attempted:
        raise RuntimeError("; ".join(errors))
    result.extend({"text": f"{e} — check failed", "severity": "WARN"} for e in errors)
    return result


def _acars_fetch_images(cfg) -> dict:
    """Running containers whose image tag has moved, across every Portainer
    environment (see lib.image_drift). Returns {"alerts": [{text, severity}],
    "not_checked": [{target, reason}]}. All INFO: never sets the exit code.
    Raises only if every environment failed to answer."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from lib import image_drift
    from lib.portainer import fetch_container_config_image, fetch_containers, fetch_environments, fetch_images
    from lib.registry import DockerHubCreds, fetch_manifest_digest, parse_image_ref

    pcfg = cfg.portainer
    envs = [e for e in fetch_environments(pcfg) if e.status == 1]

    def ref_of(e, c) -> str:
        # The list shows the image ID once the host's tag no longer points at
        # it; inspect still knows the reference the container was created from.
        if c.image.startswith("sha256:") or (c.image_id and c.image == c.image_id):
            try:
                return fetch_container_config_image(pcfg, e.id, c.id) or c.image
            except Exception:
                return c.image
        return c.image

    def per_env(e):
        try:
            ctrs = [c for c in fetch_containers(pcfg, e.id, e.name, all_containers=False) if c.state == "running"]
            digests = {i.id: i.repo_digests for i in fetch_images(pcfg, e.id, e.name)}
            return e.name, [image_drift.RunningImage(c.name, e.name, ref_of(e, c), c.image_id,
                                                     digests.get(c.image_id, [])) for c in ctrs], None
        except Exception as ex:
            return e.name, [], ex

    running: list = []
    env_errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, min(6, len(envs)))) as pool:
        for name, items, err in pool.map(per_env, envs):
            if err is not None:
                env_errors.append(f"{name}: {err}")
            running.extend(items)
    if envs and len(env_errors) == len(envs):
        raise RuntimeError("; ".join(env_errors))

    creds = DockerHubCreds(cfg.docker_hub.username, cfg.docker_hub.token) if cfg.docker_hub else None
    cpath = image_drift.cache_path(cfg.config_path)
    cache = image_drift.load_cache(cpath)
    findings = image_drift.check(
        running, cache, time.time(),
        fetch=lambda ref: fetch_manifest_digest(parse_image_ref(ref), creds=creds),
    )
    image_drift.save_cache(cpath, cache)

    alerts: list[dict] = [{"text": f"{e} — containers not checked", "severity": "WARN"} for e in env_errors]
    not_checked: list[dict] = []
    for f in findings:
        if f.kind == "not_checked":
            not_checked.append({"target": f"{f.container} ({f.env}) {f.image}", "reason": f.detail})
        else:
            alerts.append({"text": f"{f.container} ({f.env}) — {f.detail}", "severity": "INFO"})
    return {"alerts": alerts, "not_checked": not_checked}


def _acars_next(source: str, message: str) -> str:
    """The command to run next for one acars finding — so a finding says
    what to do, not just what's wrong. '' when there's nothing better than
    reading the message."""
    import re

    head = message.split(" — ", 1)[0].strip()
    host = head.split(" (", 1)[0].strip()
    if source == "Uptime Kuma":
        return "atc uptimekuma --failed"
    if source == "TLS Certs":
        return "atc certs"
    if source == "Proxmox":
        return "atc get nodes"
    if source == "Prometheus":
        return "atc blackbox --hours 2"
    if source == "Pi-hole":
        return "atc pihole status"
    if source == "Pi-hole Msgs":
        m = re.match(r"([^:]+): \[", message)
        return f"atc logs -H {m.group(1)} --since 2h" if m else "atc pihole status"
    if source == "UniFi":
        if re.search(r"rx_errors|link-down", message):
            return "atc unifi ports"
        return f"atc logs -g {host.split()[0]} --since 2h" if host else ""
    if source == "Beszel":
        if host.startswith("beszel-api-key"):
            return ""   # the message already says how to regenerate it
        if host == "beszel":
            return ""
        m = re.search(r"— container (?:[^/\s]+/)?(\S+) ", message)
        if m:
            return f"atc docker logs {m.group(1)}"
        if re.search(r"update\(s\) pending", message):
            return "atc update hosts"
        if re.search(r"— (CPU|Mem|Disk|Inodes) |— (disk|pool) ", message):
            return f"atc get {host}"
        return f"atc logs -H {host} --since 1h"
    if source == "Loki":
        m = re.match(r"([^:\s]+): ", message)
        return f"atc logs -H {m.group(1)} --since 15m" if m else "atc logs --since 15m"
    if source == "Media":
        if message.startswith(("Radarr queue", "Sonarr queue")):
            return "atc media queue --stuck"
        if message.startswith("Seerr"):
            return "atc media seerr list"
        return "atc media status"
    if source == "Images":
        if "lists only an image ID" in message:
            return "atc docker ls --all"
        return "pull + redeploy its stack, or pin the tag (atc versions list)"
    return ""


_ACARS_SEV_ORDER = {"CRIT": 0, "WARN": 1, "INFO": 2}


def _acars_exit_code(alerts: list[tuple[str, str, str]], source_errors: list[str], strict: bool = False) -> int:
    """1 on any CRIT. With --strict, also on WARN or a source that didn't
    answer (an incomplete check is not an all-clear). INFO never counts."""
    if any(sev == "CRIT" for sev, _, _ in alerts):
        return 1
    if strict and (source_errors or any(sev == "WARN" for sev, _, _ in alerts)):
        return 1
    return 0


def _acars_to_json(
    alerts: list[tuple[str, str, str]],
    source_errors: list[str],
    sources_checked: list[str],
    not_checked: list[dict] | None = None,
) -> dict:
    """Machine-readable acars result for `atc acars -o json`.

    Shape (stable — monitoring wrappers depend on it; fields only ever added):
      {"summary": {"total", "crit", "warn", "info", "incomplete",
                   "sources_checked": [...]},
       "alerts": [{"severity", "source", "message", "next"}, ...],  # CRIT, WARN, INFO, then by source
       "source_errors": ["<source>: <error>", ...],
       "not_checked": [{"source", "target", "reason"}, ...]}

    `incomplete` is true when any source failed to answer: the result is
    missing a section, which is different from that section being fine.
    `next` is the command to run for that finding ('' if none).
    """
    ordered = sorted(alerts, key=lambda x: (_ACARS_SEV_ORDER.get(x[0], 1), x[1]))
    return {
        "summary": {
            "total": len(alerts),
            "crit": sum(1 for sev, _, _ in alerts if sev == "CRIT"),
            "warn": sum(1 for sev, _, _ in alerts if sev not in ("CRIT", "INFO")),
            "info": sum(1 for sev, _, _ in alerts if sev == "INFO"),
            "incomplete": bool(source_errors),
            "sources_checked": list(sources_checked),
        },
        "alerts": [
            {"severity": sev, "source": src, "message": msg, "next": _acars_next(src, msg)}
            for sev, src, msg in ordered
        ],
        "source_errors": list(source_errors),
        "not_checked": list(not_checked or []),
    }


@app.command("acars")
def cmd_acars(
    certs_warn: int = typer.Option(30, "--certs-warn", help="Warn when cert expires within N days"),
    certs_crit: int = typer.Option(14, "--certs-crit", help="Critical when cert expires within N days"),
    beszel_cpu_warn: float = typer.Option(85.0, "--beszel-cpu-warn", help="Warn when Beszel host CPU % ≥ this"),
    beszel_cpu_crit: float = typer.Option(95.0, "--beszel-cpu-crit", help="Critical when Beszel host CPU % ≥ this"),
    beszel_mem_warn: float = typer.Option(85.0, "--beszel-mem-warn", help="Warn when Beszel host Mem % ≥ this"),
    beszel_mem_crit: float = typer.Option(95.0, "--beszel-mem-crit", help="Critical when Beszel host Mem % ≥ this"),
    beszel_disk_warn: float = typer.Option(85.0, "--beszel-disk-warn", help="Warn when Beszel host Disk % ≥ this"),
    beszel_disk_crit: float = typer.Option(95.0, "--beszel-disk-crit", help="Critical when Beszel host Disk % ≥ this"),
    beszel_token_warn_days: int = typer.Option(14, "--beszel-token-warn-days", help="Warn when the Beszel API key expires within N days"),
    beszel_inode_warn: float = typer.Option(
        85.0, "--beszel-inode-warn", help="Warn when Beszel host root inodes % ≥ this (agent 0.22+)"),
    beszel_inode_crit: float = typer.Option(
        95.0, "--beszel-inode-crit", help="Critical when Beszel host root inodes % ≥ this (agent 0.22+)"),
    output: str = typer.Option("table", "-o", "--output", help="table | json"),
    strict: bool = typer.Option(
        False, "--strict",
        help="Exit 1 on WARN or a source that didn't answer, not just CRIT (for cron/CI).",
    ),
    images: bool = typer.Option(
        True, "--images/--no-images",
        help="Check running containers' image tags against their registry (cached 6h, INFO only).",
    ),
) -> None:
    """Active alerts across all configured infrastructure.

    Checks: Uptime Kuma monitors · TLS cert expiry · Proxmox nodes
            · Prometheus · Pi-hole instance up/down · Pi-hole FTL diagnostic
            messages (RATE_LIMIT, CERTIFICATE_DOMAIN_MISMATCH, LOAD, LIST/
            gravity failures, DISK_MESSAGE, NTP, etc — across ALL configured
            instances, not just the primary; older than 24h dropped except
            disk messages) · UniFi device state/firmware + switch port
            link-down/error increases in the last 24h · Beszel host resources (CPU/Mem/Disk) + API token expiry
            · Loki syslog/pihole log events (last 15 min — live, not historical;
            see `atc blackbox` for a deep historical dump)
            · Media: stuck Radarr/Sonarr queue items, *arr health errors,
            indexers mostly failing, failed Seerr requests (all WARN).
            · Images: running containers whose tag now names a different
            image in the registry, or that were pulled but never recreated
            (INFO — never sets the exit code; Portainer envs, cached 6h).

    Every finding carries the command to run next (`next` in JSON, a
    "Next" list under the table). A source that doesn't answer makes the
    result INCOMPLETE — reported as such, never as an all-clear.

    Exit code 1 when any CRIT alerts are present (both output formats);
    with --strict, also on any WARN or failed source. INFO never counts.

    `-o json` prints one machine-readable object (see `_acars_to_json`) for
    scripting / monitoring wrappers — no spinner, no table.
    """
    if output not in ("table", "json"):
        console.print(f"[red]Unknown --output '{output}' (expected table | json)[/]")
        raise typer.Exit(2)

    cfg = _load()

    alerts: list[tuple[str, str, str]] = []   # (sev, source, message)
    source_errors: list[str] = []

    async def _collect_all():
        async def _sync(fn, *args):
            return await asyncio.get_event_loop().run_in_executor(None, fn, *args)

        coros: dict = {}
        if cfg.uptimekuma:
            coros["uk"] = _sync(_uk_fetch, cfg.uptimekuma)
        if cfg.tls_checks:
            coros["certs"] = check_all_certs(cfg.tls_checks)
        coros["proxmox"] = fetch_cluster_status(cfg.proxmox)
        if cfg.prometheus:
            coros["prometheus"] = _sync(_acars_fetch_prometheus, cfg.prometheus)
        if cfg.pihole_instances:
            coros["pihole"] = pihole_fetch_all(cfg.pihole_instances)
        if cfg.pihole_instances:
            coros["pihole_messages"] = _sync(_acars_fetch_pihole_messages, cfg.pihole_instances)
        if cfg.unifi:
            from lib.acars_state import state_path as _acars_state_path
            coros["unifi"] = _sync(_acars_fetch_unifi, cfg.unifi, _acars_state_path(cfg.config_path))
        if cfg.beszel:
            coros["beszel"] = _sync(
                _acars_fetch_beszel, cfg.beszel,
                beszel_cpu_warn, beszel_cpu_crit,
                beszel_mem_warn, beszel_mem_crit,
                beszel_disk_warn, beszel_disk_crit,
                beszel_token_warn_days,
                beszel_inode_warn, beszel_inode_crit,
            )
        if cfg.loki:
            coros["loki"] = _sync(_acars_fetch_loki, cfg.loki)
        if cfg.radarr or cfg.sonarr or cfg.seerr:
            coros["media"] = _sync(_acars_fetch_media, cfg)
        if images and cfg.portainer:
            coros["images"] = _sync(_acars_fetch_images, cfg)

        results = await asyncio.gather(*coros.values(), return_exceptions=True)
        return dict(zip(coros.keys(), results))

    if output == "json":
        result_map = asyncio.run(_collect_all())
    else:
        with console.status("[bold]Checking all sources…[/]"):
            result_map = asyncio.run(_collect_all())

    # ── Uptime Kuma ──────────────────────────────────────────────────────────
    if "uk" in result_map:
        v = result_map["uk"]
        if isinstance(v, Exception):
            source_errors.append(f"Uptime Kuma: {v}")
        else:
            for m in v:
                if m.status != 1:
                    label, _ = _uk_status(m.status)
                    sev = "WARN" if m.status == 3 else "CRIT"  # maintenance=WARN, down/pending=CRIT
                    alerts.append((sev, "Uptime Kuma", f"{m.name} — {label} (24h: {m.uptime_24h*100:.0f}%)"))

    # ── TLS certs ────────────────────────────────────────────────────────────
    if "certs" in result_map:
        v = result_map["certs"]
        if isinstance(v, Exception):
            source_errors.append(f"TLS certs: {v}")
        else:
            for c in v:
                if not c.ok:
                    alerts.append(("CRIT", "TLS Certs", f"{c.name} ({c.host}:{c.port}) — {c.error[:60]}"))
                elif c.days_left <= certs_crit:
                    alerts.append(("CRIT", "TLS Certs", f"{c.name} — {c.days_left}d remaining"))
                elif c.days_left <= certs_warn:
                    alerts.append(("WARN", "TLS Certs", f"{c.name} — {c.days_left}d remaining"))

    # ── Proxmox ──────────────────────────────────────────────────────────────
    if "proxmox" in result_map:
        v = result_map["proxmox"]
        if isinstance(v, Exception):
            source_errors.append(f"Proxmox: {v}")
        else:
            for node in v.nodes:
                if not node.online:
                    alerts.append(("CRIT", "Proxmox", f"Node {node.name} — offline"))

    # ── Prometheus ───────────────────────────────────────────────────────────
    if "prometheus" in result_map:
        v = result_map["prometheus"]
        if isinstance(v, Exception):
            source_errors.append(f"Prometheus: {v}")
        else:
            for a in v:
                sev = "CRIT" if a["severity"] in ("critical", "error") else "WARN"
                alerts.append((sev, "Prometheus", a["text"]))

    # ── Pi-hole ──────────────────────────────────────────────────────────────
    if "pihole" in result_map:
        v = result_map["pihole"]
        if isinstance(v, Exception):
            source_errors.append(f"Pi-hole: {v}")
        else:
            for s in v:
                if not s.online:
                    alerts.append(("CRIT", "Pi-hole", f"{s.name} ({s.host}) — offline"))

    # ── Pi-hole FTL messages (RATE_LIMIT, CERTIFICATE_DOMAIN_MISMATCH, LOAD,
    #    LIST/gravity failures, DISK_MESSAGE, NTP, etc — FTL's own curated
    #    diagnostic feed, all configured instances) ────────────────────────
    if "pihole_messages" in result_map:
        v = result_map["pihole_messages"]
        if isinstance(v, BaseException):
            source_errors.append(f"Pi-hole messages: {v}")
        else:
            for e in v:
                alerts.append((e["severity"], "Pi-hole Msgs", e["text"]))

    # ── UniFi ────────────────────────────────────────────────────────────────
    if "unifi" in result_map:
        v = result_map["unifi"]
        if isinstance(v, Exception):
            source_errors.append(f"UniFi: {v}")
        else:
            for e in v:
                alerts.append((e["severity"], "UniFi", e["text"]))

    # ── Beszel ───────────────────────────────────────────────────────────────
    if "beszel" in result_map:
        v = result_map["beszel"]
        if isinstance(v, Exception):
            source_errors.append(f"Beszel: {v}")
        else:
            for e in v:
                alerts.append((e["severity"], "Beszel", e["text"]))

    # ── Loki (syslog/pihole, live) ───────────────────────────────────────────
    if "loki" in result_map:
        v = result_map["loki"]
        if isinstance(v, Exception):
            source_errors.append(f"Loki: {v}")
        else:
            for e in v:
                alerts.append((e["severity"], "Loki", e["text"]))

    # ── Media (stuck queue, *arr health errors, indexers, failed requests) ──
    if "media" in result_map:
        v = result_map["media"]
        if isinstance(v, Exception):
            source_errors.append(f"Media: {v}")
        else:
            for e in v:
                alerts.append((e["severity"], "Media", e["text"]))

    # ── Images (tag moved upstream / pulled but not recreated) ───────────────
    not_checked: list[dict] = []
    if "images" in result_map:
        v = result_map["images"]
        if isinstance(v, Exception):
            source_errors.append(f"Images: {v}")
        else:
            for e in v["alerts"]:
                alerts.append((e["severity"], "Images", e["text"]))
            not_checked.extend({"source": "Images", **n} for n in v["not_checked"])

    # ── Render ────────────────────────────────────────────────────────────────

    n_sources = len(result_map)
    n_crits = sum(1 for sev, _, _ in alerts if sev == "CRIT")
    exit_code = _acars_exit_code(alerts, source_errors, strict)

    if output == "json":
        console.print_json(_json.dumps(
            _acars_to_json(alerts, source_errors, sorted(result_map.keys()), not_checked)
        ))
        if exit_code:
            raise typer.Exit(exit_code)
        return

    problems = [a for a in alerts if a[0] != "INFO"]
    info = [a for a in alerts if a[0] == "INFO"]
    ordered = sorted(problems, key=lambda x: (_ACARS_SEV_ORDER.get(x[0], 1), x[1])) + sorted(info, key=lambda x: x[1])

    if not problems and not source_errors:
        console.print(f"[green]✓[/]  ACARS — all clear  [dim]({n_sources} source(s) checked)[/]")
    if source_errors:
        n_failed = len(source_errors)
        console.print(f"[yellow bold]INCOMPLETE[/] — {n_failed} of {n_sources} source(s) didn't answer; "
                      "this is not an all-clear for them.")

    if ordered:
        console.print()
        t = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        t.add_column("Sev", width=6)
        t.add_column("Source", min_width=14, style="dim")
        t.add_column("Message")
        for sev, source, msg in ordered:
            sev_str = {"CRIT": f"[red bold]{sev}[/]", "INFO": f"[dim]{sev}[/]"}.get(sev, f"[yellow]{sev}[/]")
            t.add_row(sev_str, source, rich_escape(msg) if sev != "INFO" else f"[dim]{rich_escape(msg)}[/]")
        console.print(t)
        if problems:
            crits_str = f"  [red bold]{n_crits} critical[/]" if n_crits else ""
            info_str = f" · {len(info)} info" if info else ""
            console.print(f"\n[dim]{len(problems)} issue(s){info_str} · {n_sources} source(s) checked{crits_str}[/]")

        # One line per distinct next step, CRIT-first, so 6 Kuma downs give 1 line.
        nexts: list[str] = []
        for _sev, source, msg in ordered:
            n = _acars_next(source, msg)
            if n and n not in nexts:
                nexts.append(n)
        if nexts:
            console.print("\n[bold]Next[/]")
            for n in nexts[:8]:
                console.print(f"  [cyan]→[/] {rich_escape(n)}")
            if len(nexts) > 8:
                console.print(f"  [dim]… {len(nexts) - 8} more in -o json[/]")
        console.print()

    if source_errors:
        for e in source_errors:
            console.print(f"  [yellow]⚠[/]  Source error — [dim]{rich_escape(e)}[/]")
        console.print()

    if exit_code:
        raise typer.Exit(exit_code)


# ── blackbox ──────────────────────────────────────────────────────────────────

from lib import blackbox as _bb  # noqa: E402  (section-local import, matches the old layout)


def _bb_tz(name: str | None):
    if not name:
        return datetime.now().astimezone().tzinfo
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        console.print(f"[red]❌  Unknown time zone {rich_escape(name)!s} (use e.g. America/New_York)[/]")
        raise typer.Exit(2) from None


@app.command("blackbox")
def cmd_blackbox(
    at: str | None = typer.Option(
        None, "--at",
        help="Incident time to look at: 14:00, 'yesterday 14:00', '2026-12-23 14:00', or 26h (ago). "
             "Default: now.",
    ),
    hours: float | None = typer.Option(
        None, "--hours", help="How far back from --at (or now) to look. Default: 24 without --at, 2 with it.",
    ),
    after: float | None = typer.Option(
        None, "--after",
        help="Minutes after --at to include (default 30 with --at, so the recovery is visible; 0 without).",
    ),
    tz: str | None = typer.Option(
        None, "--tz", help="Time zone for reading --at and printing times. Default: this machine's.",
    ),
    output: str = typer.Option("md", "-o", "--output", help="md (human/agent readable) or json."),
    all_containers: bool = typer.Option(
        False, "--all-containers",
        help="For Docker hosts not shipped to Loki, read logs of every container, not just problem ones.",
    ),
    out: Path | None = typer.Option(
        None, "--out",
        help="Output file. '-' prints to stdout. Default: ./blackbox-YYYYMMDD-HHMM.md (or .json).",
    ),
) -> None:
    """Everything the homelab recorded around an incident, as one timeline.

    Pulls history from Prometheus (alerts, targets down, reboots, container
    restarts, OOM, resource peaks), Loki (journals, syslog, container errors,
    Pi-hole, hosts that went silent), Proxmox, Home Assistant, UniFi and
    Uptime Kuma, then clusters repeats and writes a single report.

      atc blackbox                         # last 24h, with hot spots to zoom into
      atc blackbox --at "yesterday 14:00"  # 12:00 → 14:30 yesterday
      atc blackbox --at 26h --hours 4 -o json --out -
    """
    output = output.lower()
    if output not in ("md", "json"):
        console.print("[red]❌  -o must be md or json[/]")
        raise typer.Exit(2)
    zone = _bb_tz(tz)
    try:
        window = _bb.make_window(at, hours, after, zone)
    except ValueError as e:
        console.print(f"[red]❌  {rich_escape(str(e))}[/]")
        raise typer.Exit(2) from None

    cfg = _load()
    to_stdout = out is not None and str(out) == "-"
    if out is None:
        stamp = datetime.fromtimestamp(window.end, zone).strftime("%Y%m%d-%H%M")
        out = Path.cwd() / f"blackbox-{stamp}.{output}"

    err_console = Console(stderr=True)
    err_console.print(
        f"[bold]Blackbox[/] {window.fmt(window.start, True)} → {window.fmt(window.end, True)} "
        f"({_bb.fmt_duration(window.seconds)})"
    )
    with err_console.status("[bold]Collecting from all sources…[/]"):
        try:
            dump = asyncio.run(_bb.collect_all(cfg, window, all_containers=all_containers))
        except Exception as e:
            err_console.print(f"[red]❌  Collection failed: {rich_escape(str(e))}[/]")
            raise typer.Exit(1) from None

    text = (
        _json.dumps(_bb.to_json(dump), indent=2) + "\n" if output == "json" else _bb.render_markdown(dump)
    )
    if to_stdout:
        sys.stdout.write(text)
        return
    try:
        out.write_text(text, encoding="utf-8")
    except Exception as e:
        err_console.print(f"[red]❌  Could not write file: {rich_escape(str(e))}[/]")
        raise typer.Exit(1) from None

    events = dump.all_events()
    n_crit = sum(1 for e in events if e.sev == "crit")
    n_warn = sum(1 for e in events if e.sev == "warn")
    color = "red" if n_crit else ("yellow" if n_warn else "green")
    err_console.print(f"[{color}]{n_crit} critical, {n_warn} warning event(s)[/]")
    for e in [e for e in events if e.sev == "crit"][:6]:
        err_console.print(
            f"  {window.fmt(e.ts)}  {rich_escape(e.source)} · {rich_escape(e.where)} · "
            f"{rich_escape(e.what[:110])}"
        )
    broken = [s.name for s in dump.sources if s.error]
    if broken:
        err_console.print(f"[yellow]Incomplete: {', '.join(broken)} had errors (listed at the end of the file)[/]")
    err_console.print(f"[green]✔[/]  Written → [bold]{out}[/]")


# ── docker ────────────────────────────────────────────────────────────────────

docker_app = typer.Typer(
    help="Manage Docker containers and Compose stacks across all Portainer environments",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(docker_app, name="docker")


def _require_portainer(cfg):
    if not cfg.portainer:
        console.print("[red]❌  No Portainer configured (missing [portainer] in config)[/]")
        raise typer.Exit(1)
    return cfg.portainer


def _fetch_all_containers(pt_cfg):
    """Return (envs, containers) across all active Portainer environments."""
    from lib.portainer import fetch_environments, fetch_containers
    envs = fetch_environments(pt_cfg)
    containers = []
    for env in envs:
        if env.status != 1:
            continue
        containers.extend(fetch_containers(pt_cfg, env.id, env.name, all_containers=True))
    return envs, containers


def _match_containers(containers, selector: str, env_filter: str | None):
    sel = selector.lower()
    matches = [c for c in containers if sel in c.name.lower()]
    if env_filter:
        matches = [c for c in matches if env_filter.lower() in c.env_name.lower()]
    return matches


def _match_stacks(stacks, selector: str, env_filter: str | None):
    sel = selector.lower()
    matches = [s for s in stacks if sel in s.name.lower()]
    if env_filter:
        matches = [s for s in matches if env_filter.lower() in s.env_name.lower()]
    return matches


@docker_app.command("ls")
def docker_ls(
    env: str | None = typer.Option(None, "--env", "-e", help="Filter by environment name"),
    all_: bool = typer.Option(False, "--all", "-a", help="Include stopped containers"),
) -> None:
    """List containers across all Portainer environments."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, fetch_containers
    with console.status("[bold]Fetching containers…[/]"):
        envs = fetch_environments(pt_cfg)
        rows = []
        for e in envs:
            if env and env.lower() not in e.name.lower():
                continue
            if e.status != 1:
                continue
            for c in fetch_containers(pt_cfg, e.id, e.name, all_containers=True):
                if not all_ and c.state not in ("running", "restarting"):
                    continue
                rows.append(c)

    from rich.table import Table
    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("Environment", style="dim")
    table.add_column("Container")
    table.add_column("State")
    table.add_column("Health")
    table.add_column("Status", style="dim")

    _STATE_ICON = {
        "running": "🟢", "restarting": "🟡", "paused": "⚫",
        "exited": "🔴", "dead": "🔴",
    }
    for c in sorted(rows, key=lambda x: (x.env_name, x.name)):
        icon = _STATE_ICON.get(c.state, "⚫")
        health = c.health or "—"
        table.add_row(c.env_name, c.name, f"{icon} {c.state}", health, c.status)

    console.print(table)


@docker_app.command("logs")
def docker_logs(
    selector: str = typer.Argument(..., help="Container name (substring match)"),
    env: str | None = typer.Option(None, "--env", "-e", help="Scope to a specific environment"),
    tail: int = typer.Option(200, "--tail", "-n", help="Number of lines to show"),
    since: int = typer.Option(7200, "--since", help="Look back this many seconds"),
) -> None:
    """Show recent logs for a container."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_container_logs
    with console.status("[bold]Fetching containers…[/]"):
        _, containers = _fetch_all_containers(pt_cfg)
        matches = _match_containers(containers, selector, env)

    if not matches:
        console.print(f"[yellow]No container found matching '{selector}'[/]")
        raise typer.Exit(1)
    if len(matches) > 1:
        names = ", ".join(f"{c.name} ({c.env_name})" for c in matches)
        console.print(f"[red]❌  '{selector}' matches multiple containers: {names}[/]")
        raise typer.Exit(1)
    c = matches[0]

    with console.status(f"[bold]Fetching logs for {c.name}…[/]"):
        logs = fetch_container_logs(pt_cfg, c.env_id, c.id, since_seconds=since, tail=tail)

    console.print(f"[dim]── {c.name} ({c.env_name}) — last {tail} line(s) ──[/]")
    # Raw log text: no Rich markup/highlighting (lines like "[AF_INET]" or
    # "[UNDEF]" otherwise get parsed as markup tags).
    console.print(logs, markup=False, highlight=False)


@docker_app.command("stacks")
def docker_stacks(
    env: str | None = typer.Option(None, "--env", "-e", help="Filter by environment name"),
) -> None:
    """List Compose stacks across all Portainer environments.

    Shows both stacks managed by Portainer and projects inferred from
    docker-compose labels on containers (e.g. stacks deployed via
    Synology Container Manager or plain docker compose).
    """
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import (
        fetch_environments, fetch_containers, fetch_stacks, infer_compose_stacks,
    )
    with console.status("[bold]Fetching stacks…[/]"):
        envs = fetch_environments(pt_cfg)
        portainer_stacks = fetch_stacks(pt_cfg, envs)
        all_containers = []
        for e in envs:
            if e.status != 1:
                continue
            all_containers.extend(fetch_containers(pt_cfg, e.id, e.name, all_containers=True))
        known_names = {s.name for s in portainer_stacks}
        inferred = infer_compose_stacks(all_containers, portainer_stack_names=known_names)

    if env:
        portainer_stacks = [s for s in portainer_stacks if env.lower() in s.env_name.lower()]
        inferred = [s for s in inferred if env.lower() in s.env_name.lower()]

    from rich.table import Table
    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("Environment", style="dim")
    table.add_column("Stack")
    table.add_column("Status")
    table.add_column("Source", style="dim")

    for s in sorted(portainer_stacks, key=lambda x: (x.env_name, x.name)):
        status = "🟢 active" if s.status == 1 else "⚫ inactive"
        table.add_row(s.env_name, s.name, status, "portainer")

    for s in sorted(inferred, key=lambda x: (x.env_name, x.name)):
        status = f"🟢 {s.running}/{s.total} running" if s.running else f"⚫ 0/{s.total} running"
        table.add_row(s.env_name, s.name, status, "compose labels")

    console.print(table)


def _parse_env_file(path: Path) -> list[dict]:
    """Parse a .env file into Portainer's [{name, value}] stack-env format."""
    entries = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        entries.append({"name": key, "value": value})
    return entries


def _resolve_single_env(envs, target: str):
    """Match a single active environment by substring; exit with an error if 0 or 2+ match."""
    matches = [e for e in envs if target.lower() in e.name.lower()]
    if not matches:
        console.print(f"[red]❌  No active environment matching '{target}'[/]")
        raise typer.Exit(1)
    if len(matches) > 1:
        names = ", ".join(e.name for e in matches)
        console.print(f"[red]❌  '{target}' matches multiple environments: {names}[/]")
        raise typer.Exit(1)
    return matches[0]


compose_app = typer.Typer(
    help="Deploy, update, or remove Compose stacks via Portainer",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
docker_app.add_typer(compose_app, name="compose")


@compose_app.command("up")
def docker_compose_up(
    compose_file: Path = typer.Argument(
        ..., exists=True, dir_okay=False, readable=True, help="Path to a docker-compose.yml file",
    ),
    target: str = typer.Option(
        "docker-1", "--target", "-t", help="Environment name to deploy to (substring match)",
    ),
    name: str | None = typer.Option(
        None, "--name", "-n", help="Stack name (defaults to the compose file's parent directory name)",
    ),
    env_file: Path | None = typer.Option(
        None, "--env-file", "-f",
        help="Path to a .env file (default: a .env next to the compose file, if it exists)",
    ),
    pull: bool = typer.Option(
        False, "--pull", help="Force a fresh image pull before redeploying an existing stack",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would change without deploying",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Deploy or update a Compose stack on a Portainer environment.

    Creates a new stack if one with this name doesn't yet exist on the target
    environment (default: docker-1, the local node), otherwise redeploys it
    with the new file content. Variables from .env are passed through to
    Portainer for ${VAR} substitution in the compose file, same as `docker compose`.
    """
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    compose_content = compose_file.read_text()
    stack_name = name or compose_file.resolve().parent.name

    if env_file is not None:
        if not env_file.exists():
            console.print(f"[red]❌  {env_file} not found[/]")
            raise typer.Exit(1)
        resolved_env_file = env_file
    else:
        resolved_env_file = compose_file.resolve().parent / ".env"

    # None (not []) when no .env file exists — [] is reserved to mean "explicitly
    # clear all env vars" per update_stack's safety guard (see portainer.py). A
    # missing .env means "no local vars to apply", not "wipe whatever's already
    # deployed" — None tells update_stack to auto-fetch and preserve the stack's
    # current Env array instead.
    env_vars = _parse_env_file(resolved_env_file) if resolved_env_file.exists() else None

    from lib.portainer import (
        fetch_environments, fetch_containers, fetch_stacks, fetch_stack_file,
        infer_compose_stacks, create_stack, update_stack,
    )
    with console.status("[bold]Resolving target environment…[/]"):
        envs = [e for e in fetch_environments(pt_cfg) if e.status == 1]
        env = _resolve_single_env(envs, target)

    with console.status(f"[bold]Checking existing stacks on {env.name}…[/]"):
        portainer_stacks = fetch_stacks(pt_cfg, envs)
        existing = [s for s in portainer_stacks if s.env_id == env.id and s.name == stack_name]
        if len(existing) > 1:
            # Two stacks with this name means an earlier deploy already went
            # sideways (e.g. a client-side timeout on `up` that actually
            # succeeded server-side, retried into a duplicate create).
            # Silently updating existing[0] would leave the true duplicate
            # in place and risks touching the wrong one. Refuse and point at
            # manual cleanup instead of compounding the ambiguity.
            ids = ", ".join(str(s.id) for s in existing)
            console.print(
                f"[red]❌  {len(existing)} stacks named '{stack_name}' already exist "
                f"on {env.name} (ids: {ids}) — refusing to guess which one to update. "
                f"This usually means a prior deploy timed out client-side but actually "
                f"succeeded server-side, and a retry created a duplicate. Resolve by id "
                f"via the Portainer UI/API before deploying again.[/]"
            )
            raise typer.Exit(1)
        if not existing:
            # Not Portainer-managed by this name — but it might still be running
            # under the same compose project name via a route Portainer doesn't
            # track (e.g. Synology Container Manager on Globemaster/Greyhound).
            # Creating a stack on top of that would either collide on container
            # names or, worse, silently split-brain the same project name across
            # two management systems. Refuse rather than risk either.
            env_containers = fetch_containers(pt_cfg, env.id, env.name, all_containers=True)
            known_names = {s.name for s in portainer_stacks}
            inferred = infer_compose_stacks(env_containers, portainer_stack_names=known_names)
            if any(s.name == stack_name for s in inferred):
                console.print(
                    f"[red]❌  '{stack_name}' already exists as an unmanaged Compose project "
                    f"on {env.name} (not registered in Portainer — likely deployed via Synology "
                    f"Container Manager or plain `docker compose`). Deploying through atc would "
                    f"either collide on container names or split-brain the project across two "
                    f"management systems. Use a different --name, or manage this one outside atc.[/]"
                )
                raise typer.Exit(1)

    if dry_run:
        if existing:
            try:
                current = fetch_stack_file(pt_cfg, existing[0].id)
            except Exception as e:
                console.print(f"[red]❌  Could not fetch current stack file: {e}[/]")
                raise typer.Exit(1)
            diff = list(difflib.unified_diff(
                current.splitlines(keepends=True),
                compose_content.splitlines(keepends=True),
                fromfile=f"{stack_name} (deployed)",
                tofile=f"{compose_file} (local)",
            ))
            if diff:
                console.print("".join(diff), end="")
            else:
                console.print(f"[dim]No changes — {stack_name} is already up to date on {env.name}[/]")
        else:
            console.print(f"[bold]Would create[/] new stack [cyan]{stack_name}[/] on [cyan]{env.name}[/]:\n")
            console.print(compose_content)
        raise typer.Exit(0)

    action = "Update" if existing else "Create"
    console.print(f"\n[bold]{action}[/] stack [cyan]{stack_name}[/] on [cyan]{env.name}[/] from {compose_file}")
    if env_vars:
        console.print(f"[dim]Loaded {len(env_vars)} var(s) from {resolved_env_file}[/]")
    if pull and existing:
        console.print("[dim]Will force a fresh image pull[/]")
    if not yes and not Confirm.ask(f"\n{action} stack '{stack_name}'?"):
        raise typer.Exit(0)

    try:
        with console.status(f"[bold]{action.rstrip('e')}ing stack {stack_name}…[/]"):
            if existing:
                update_stack(pt_cfg, existing[0].id, env.id, compose_content, env_vars, pull_image=pull)
            else:
                create_stack(pt_cfg, env.id, stack_name, compose_content, env_vars)
        console.print(f"[green]✓[/] {stack_name} — {action.lower()}d on {env.name}")
    except Exception as e:
        console.print(f"[red]✗[/] {stack_name} — {e}")
        if not existing:
            # A create call can time out client-side (slow image pull) while
            # still completing server-side — Portainer doesn't cancel the
            # deploy just because our connection dropped. Retrying blind
            # risks creating a second stack of the same name sharing the
            # same underlying Compose project, which silently collides.
            # Always re-check before retrying a failed create.
            console.print(
                f"[yellow]⚠  This was a CREATE — before retrying, run "
                f"`atc docker stacks --env {env.name}` to check whether "
                f"'{stack_name}' actually landed despite the error "
                f"(common with slow first-time image pulls). If it did, "
                f"re-run this command — it will update the existing stack "
                f"instead of creating a duplicate.[/]"
            )
        raise typer.Exit(1)


@compose_app.command("down")
def docker_compose_down(
    name: str = typer.Argument(..., help="Stack name"),
    target: str = typer.Option(
        "docker-1", "--target", "-t", help="Environment the stack lives on (substring match)",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Remove a Portainer-managed Compose stack and its containers."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, fetch_stacks, delete_stack
    with console.status("[bold]Resolving target environment…[/]"):
        envs = [e for e in fetch_environments(pt_cfg) if e.status == 1]
        env = _resolve_single_env(envs, target)

    with console.status(f"[bold]Looking up stack '{name}' on {env.name}…[/]"):
        found = [s for s in fetch_stacks(pt_cfg, envs) if s.env_id == env.id and s.name == name]

    if not found:
        console.print(f"[yellow]No stack named '{name}' found on {env.name}[/]")
        raise typer.Exit(1)
    if len(found) > 1:
        # Two stacks can share a name (e.g. a client-side timeout on `up`
        # that actually succeeded server-side, retried into a duplicate
        # create). Silently taking found[0] risks deleting the wrong one —
        # including one with live, in-use containers. Force the caller to
        # disambiguate by id via the raw Portainer API instead.
        ids = ", ".join(str(s.id) for s in found)
        console.print(
            f"[red]❌  {len(found)} stacks named '{name}' exist on {env.name} "
            f"(ids: {ids}) — refusing to guess which one to remove. Inspect "
            f"each with `atc docker compose up ... --dry-run` (diffs against "
            f"a given stack id isn't exposed here) or delete the unwanted "
            f"one directly via the Portainer UI/API by id.[/]"
        )
        raise typer.Exit(1)
    stack = found[0]

    console.print(
        f"\n[bold red]Remove[/] stack [cyan]{stack.name}[/] on [cyan]{env.name}[/] "
        f"(stops and deletes all its containers)"
    )
    if not yes and not Confirm.ask(f"\nRemove stack '{stack.name}'?"):
        raise typer.Exit(0)

    try:
        with console.status(f"[bold]Removing stack {stack.name}…[/]"):
            delete_stack(pt_cfg, stack.id, env.id)
        console.print(f"[green]✓[/] {stack.name} — removed from {env.name}")
    except Exception as e:
        console.print(f"[red]✗[/] {stack.name} — {e}")
        raise typer.Exit(1)


def _docker_action(
    selector: str,
    env_filter: str | None,
    yes: bool,
    verb: str,
) -> None:
    """Shared logic for start/stop/restart across containers, Portainer stacks, and inferred stacks."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import (
        fetch_environments, fetch_containers, fetch_stacks, infer_compose_stacks,
        container_action, stack_action,
    )
    with console.status("[bold]Fetching Portainer state…[/]"):
        envs = fetch_environments(pt_cfg)
        all_containers = []
        for e in envs:
            if e.status != 1:
                continue
            all_containers.extend(fetch_containers(pt_cfg, e.id, e.name, all_containers=True))
        portainer_stacks = fetch_stacks(pt_cfg, envs)
        known_names = {s.name for s in portainer_stacks}
        inferred_stacks = infer_compose_stacks(all_containers, portainer_stack_names=known_names)

    matched_containers = _match_containers(all_containers, selector, env_filter)
    matched_stacks = _match_stacks(portainer_stacks, selector, env_filter)
    matched_inferred = [s for s in inferred_stacks
                        if selector.lower() in s.name.lower()
                        and (not env_filter or env_filter.lower() in s.env_name.lower())]

    # If the selector matches a stack (portainer or inferred), don't also act on its
    # individual containers — that would double-up the action.
    stack_project_names = {s.name.lower() for s in matched_stacks}
    stack_project_names |= {s.name.lower() for s in matched_inferred}
    matched_containers = [
        c for c in matched_containers
        if c.compose_project.lower() not in stack_project_names
    ]

    if not matched_containers and not matched_stacks and not matched_inferred:
        console.print(f"[yellow]No container or stack found matching '{selector}'[/]")
        raise typer.Exit(1)

    console.print(f"\nTargets to [bold]{verb}[/]:")
    for c in matched_containers:
        console.print(f"  [cyan]•[/] [dim][container][/]      {c.name} [dim](env: {c.env_name}, {c.state})[/]")
    for s in matched_stacks:
        state = "active" if s.status == 1 else "inactive"
        console.print(f"  [cyan]•[/] [dim][portainer stack][/] {s.name} [dim](env: {s.env_name}, {state})[/]")
    for s in matched_inferred:
        console.print(
            f"  [cyan]•[/] [dim][compose project][/]  {s.name} "
            f"[dim](env: {s.env_name}, {s.running}/{s.total} running)[/]"
        )

    total = len(matched_containers) + len(matched_stacks) + len(matched_inferred)
    if not yes and not Confirm.ask(f"\n{verb.capitalize()} {total} target(s)?"):
        raise typer.Exit(0)

    for c in matched_containers:
        with console.status(f"[bold]{verb.capitalize()}ing container {c.name}…[/]"):
            try:
                container_action(pt_cfg, c.env_id, c.id, verb)
                console.print(f"[green]✓[/] {c.name} — {verb} issued")
            except Exception as e:
                console.print(f"[red]✗[/] {c.name} — {e}")

    for s in matched_stacks:
        with console.status(f"[bold]{verb.capitalize()}ing stack {s.name}…[/]"):
            try:
                if verb == "restart":
                    stack_action(pt_cfg, s.id, "stop", s.env_id)
                    stack_action(pt_cfg, s.id, "start", s.env_id)
                else:
                    stack_action(pt_cfg, s.id, verb, s.env_id)
                console.print(f"[green]✓[/] {s.name} — {verb} issued")
            except Exception as e:
                console.print(f"[red]✗[/] {s.name} — {e}")

    for s in matched_inferred:
        errors = []
        with console.status(f"[bold]{verb.capitalize()}ing compose project {s.name}…[/]"):
            for c in s.containers:
                try:
                    container_action(pt_cfg, c.env_id, c.id, verb)
                except Exception as e:
                    errors.append(f"{c.name}: {e}")
        if errors:
            console.print(f"[red]✗[/] {s.name} — partial failure:")
            for err in errors:
                console.print(f"    [dim]{err}[/]")
        else:
            console.print(f"[green]✓[/] {s.name} — {verb} issued ({s.total} container(s))")


@docker_app.command("start")
def docker_start(
    selector: str = typer.Argument(..., help="Container or stack name (substring match)"),
    env: str | None = typer.Option(None, "--env", "-e", help="Scope to a specific environment"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Start a container or Compose stack (matched by name)."""
    _docker_action(selector, env, yes, "start")


@docker_app.command("stop")
def docker_stop(
    selector: str = typer.Argument(..., help="Container or stack name (substring match)"),
    env: str | None = typer.Option(None, "--env", "-e", help="Scope to a specific environment"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Stop a container or Compose stack (matched by name)."""
    _docker_action(selector, env, yes, "stop")


@docker_app.command("restart")
def docker_restart(
    selector: str = typer.Argument(..., help="Container or stack name (substring match)"),
    env: str | None = typer.Option(None, "--env", "-e", help="Scope to a specific environment"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Restart a container or Compose stack (matched by name).

    Stacks are restarted via stop → start. Containers use the Docker restart API.
    """
    _docker_action(selector, env, yes, "restart")


@docker_app.command("images")
def docker_images(
    env: str | None = typer.Option(None, "--env", "-e", help="Filter by environment name"),
    dangling: bool = typer.Option(False, "--dangling", "-d", help="Show only dangling (untagged) images"),
) -> None:
    """List images across all Portainer environments."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, fetch_images
    with console.status("[bold]Fetching images…[/]"):
        envs = fetch_environments(pt_cfg)
        rows = []
        for e in envs:
            if env and env.lower() not in e.name.lower():
                continue
            if e.status != 1:
                continue
            rows.extend(fetch_images(pt_cfg, e.id, e.name))

    if dangling:
        rows = [img for img in rows if img.dangling]

    from rich.table import Table
    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("Environment", style="dim")
    table.add_column("Image")
    table.add_column("Size", justify="right")
    table.add_column("Created", style="dim")

    for img in sorted(rows, key=lambda x: (x.env_name, x.display_name)):
        size_str = _fmt_bytes(img.size) if img.size else "—"
        created_str = datetime.fromtimestamp(img.created).strftime("%Y-%m-%d") if img.created else "—"
        name = f"[yellow]{img.display_name}[/]" if img.dangling else img.display_name
        table.add_row(img.env_name, name, size_str, created_str)

    console.print(table)
    total = sum(img.size for img in rows)
    console.print(f"\n[dim]{len(rows)} image(s), {_fmt_bytes(total)} total[/]")


@docker_app.command("volumes")
def docker_volumes(
    env: str | None = typer.Option(None, "--env", "-e", help="Filter by environment name"),
) -> None:
    """List volumes across all Portainer environments."""
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, fetch_volumes
    with console.status("[bold]Fetching volumes…[/]"):
        envs = fetch_environments(pt_cfg)
        rows = []
        for e in envs:
            if env and env.lower() not in e.name.lower():
                continue
            if e.status != 1:
                continue
            rows.extend(fetch_volumes(pt_cfg, e.id, e.name))

    from rich.table import Table
    table = Table(show_header=True, header_style="bold", box=None)
    table.add_column("Environment", style="dim")
    table.add_column("Volume")
    table.add_column("Driver", style="dim")
    table.add_column("Created", style="dim")

    for v in sorted(rows, key=lambda x: (x.env_name, x.name)):
        created_str = v.created[:10] if v.created else "—"
        table.add_row(v.env_name, v.name, v.driver, created_str)

    console.print(table)
    console.print(f"\n[dim]{len(rows)} volume(s)[/]")


@docker_app.command("prune")
def docker_prune(
    env: str | None = typer.Option(None, "--env", "-e", help="Scope to a specific environment"),
    volumes: bool = typer.Option(True, "--volumes/--no-volumes", help="Prune orphaned volumes"),
    images: bool = typer.Option(True, "--images/--no-images", help="Prune dangling images"),
    all_images: bool = typer.Option(False, "--all-images", help="Also prune unused (not just dangling) images"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Remove orphaned volumes and dangling images across all Portainer environments.

    By default prunes both unused volumes and dangling (untagged) images.
    Use [bold]--all-images[/] to also remove images not referenced by any container.
    """
    cfg = _load()
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, prune_volumes, prune_images
    with console.status("[bold]Fetching environments…[/]"):
        envs = fetch_environments(pt_cfg)

    target_envs = [e for e in envs if e.status == 1]
    if env:
        target_envs = [e for e in target_envs if env.lower() in e.name.lower()]

    if not target_envs:
        console.print("[yellow]No active environments matched.[/]")
        raise typer.Exit(1)

    # Summarise what will happen
    actions = []
    if volumes:
        actions.append("orphaned volumes")
    if images:
        label = "all unused images" if all_images else "dangling (untagged) images"
        actions.append(label)

    if not actions:
        console.print("[yellow]Nothing to prune (both --no-volumes and --no-images were set).[/]")
        raise typer.Exit(0)

    console.print(f"\nWill prune [bold]{', '.join(actions)}[/] on:")
    for e in target_envs:
        console.print(f"  [cyan]•[/] {e.name}")

    if not yes and not Confirm.ask("\nProceed?"):
        raise typer.Exit(0)

    console.print("")
    total_vols = total_imgs = 0
    total_bytes = 0

    for e in target_envs:
        if volumes:
            try:
                with console.status(f"Pruning volumes on [bold]{e.name}[/]…"):
                    n, b = prune_volumes(pt_cfg, e.id)
                console.print(f"[green]✓[/] {e.name} volumes  — {n} removed, {_fmt_bytes(b)} reclaimed")
                total_vols += n
                total_bytes += b
            except Exception as ex:
                console.print(f"[red]✗[/] {e.name} volumes  — {ex}")

        if images:
            try:
                with console.status(f"Pruning images on [bold]{e.name}[/]…"):
                    n, b = prune_images(pt_cfg, e.id, all_unused=all_images)
                console.print(f"[green]✓[/] {e.name} images   — {n} removed, {_fmt_bytes(b)} reclaimed")
                total_imgs += n
                total_bytes += b
            except Exception as ex:
                console.print(f"[red]✗[/] {e.name} images   — {ex}")

    console.print(
        f"\n[bold]Total:[/] {total_vols} volume(s) + {total_imgs} image(s) removed, "
        f"[green]{_fmt_bytes(total_bytes)}[/] reclaimed"
    )


# ── tree ──────────────────────────────────────────────────────────────────────

# Aliases shown inline in tree: {group_name: {canonical_cmd: alias}}
_GROUP_ALIASES: dict[str, dict[str, str]] = {
    "get":     {"hosts": "ls"},
    "secrets": {"list": "ls", "delete": "rm"},
    "backup":  {"list": "ls"},
    "pihole/dns": {"list": "ls"},
    "seerr":   {"list": "ls"},
}


@app.command("tree")
def show_tree() -> None:
    """Show all commands and their arguments as a tree."""
    from rich.tree import Tree as RichTree

    click_app = typer.main.get_command(app)

    def _param_label(param: click.Parameter) -> str:
        if isinstance(param, click.Argument):
            name = param.name or ""
            return f"[yellow]\\[{name}][/]" if not param.required else f"[yellow]<{name}>[/]"
        if isinstance(param, click.Option):
            opts = "/".join(param.opts)
            if param.is_flag:
                return f"[dim]{opts}[/]"
            type_name = param.type.name if hasattr(param.type, "name") else "value"
            return f"[dim]{opts} <{type_name}>[/]"
        return ""

    def _add_commands(node: RichTree, group: click.Group, group_name: str = "") -> None:
        # alias_for: canonical_name -> alias_name (e.g. "hosts" -> "ls")
        alias_for = _GROUP_ALIASES.get(group_name, {})

        for name, cmd in sorted(group.commands.items()):  # type: ignore[union-attr]
            if cmd.hidden:
                continue  # hidden = alias, shown inline on its canonical command
            help_text = (cmd.help or "").split("\n")[0]
            alias_str = f" [dim]({alias_for[name]})[/dim]" if name in alias_for else ""

            if isinstance(cmd, click.Group):
                branch = node.add(f"[bold cyan]{name}[/]{alias_str}  [dim]{help_text}[/]")
                _add_commands(branch, cmd, name)
            else:
                args = [_param_label(p) for p in cmd.params if isinstance(p, click.Argument)]
                opts = [_param_label(p) for p in cmd.params if isinstance(p, click.Option) and "--help" not in p.opts]
                parts = " ".join(args + opts)
                label = f"[bold cyan]{name}[/]{alias_str}"
                if parts:
                    label += f"  {parts}"
                if help_text:
                    label += f"  [dim]{help_text}[/]"
                node.add(label)

    root = RichTree("[bold]atc[/]  [dim]Air Traffic Control — homelab management CLI[/]")
    _add_commands(root, click_app)  # type: ignore[arg-type]

    console.print(root)


# ── upgrade ───────────────────────────────────────────────────────────────────

def _ver(version: str, commit: str) -> str:
    """'v0.5.0 (1a2b3c4)' — tag first when there is one, commit always."""
    return f"[bold]{version}[/] [cyan]({commit})[/]" if version else f"[cyan]{commit}[/] [dim](untagged)[/]"


@app.command("upgrade")
def cmd_upgrade(
    check: bool = typer.Option(False, "--check", help="Only check for updates, don't pull"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    remote_url: str | None = typer.Option(
        None, "--remote-url",
        help="Override the git remote to check against (default: this checkout's own "
             "configured remote — works automatically for forks)",
    ),
) -> None:
    """Self-update atc by pulling the latest commits from git.

    Repo-agnostic: uses this checkout's own git remote, so forks self-update
    from their own fork with no configuration. Refuses to run if the working
    tree has uncommitted changes, and only fast-forwards (never merges).
    """
    from lib.selfupdate import (
        DirtyWorkingTreeError,
        NotAGitRepoError,
        check_for_updates,
        run_upgrade,
    )

    try:
        with console.status("[bold]Checking for updates…[/]"):
            status = check_for_updates(remote_url_override=remote_url)
    except NotAGitRepoError as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]❌  Failed to check for updates: {e}[/]")
        raise typer.Exit(1)

    console.print(f"[dim]Remote:[/]  {status.remote_name}  {status.remote_url}")
    console.print(f"[dim]Branch:[/]  {status.branch}")
    console.print(f"[dim]Current:[/] {_ver(status.current_version, status.current_commit)}")
    console.print(f"[dim]Latest:[/]  {_ver(status.latest_version, status.latest_commit)}")

    if status.up_to_date:
        console.print("[green]✓[/] Already up to date.")
        return

    if status.diverged:
        console.print(
            f"\n[yellow]⚠[/]  Remote history has been rewritten (force-push) — "
            f"local [cyan]{status.current_commit}[/] is no longer an ancestor of "
            f"[cyan]{status.remote_name}/{status.branch}[/] ({status.latest_commit})."
        )
    else:
        console.print(
            f"[yellow]{status.commits_behind}[/] commit(s) behind "
            f"[cyan]{status.remote_name}/{status.branch}[/] ({status.latest_commit})"
        )

    if status.dirty:
        console.print(
            "\n[red]❌  Uncommitted local changes would be overwritten:[/]\n  "
            + "\n  ".join(status.dirty_files)
        )
        console.print("[dim]Commit, stash, or discard them first, then retry.[/]")
        raise typer.Exit(1)

    if check:
        console.print("[dim](--check: not pulling)[/]")
        return

    if status.diverged:
        prompt = (
            f"Reset local branch to match {status.remote_name}/{status.branch}? "
            f"(working tree is clean — this only discards stale pre-rewrite commits)"
        )
    else:
        prompt = f"Pull {status.commits_behind} commit(s) and sync dependencies?"

    if not yes and not Confirm.ask(prompt):
        console.print("[dim]Aborted.[/]")
        raise typer.Exit(0)

    try:
        with console.status("[bold]Pulling and syncing dependencies…[/]"):
            new_status, log = run_upgrade()
    except DirtyWorkingTreeError as e:
        console.print(f"[red]❌  {e}[/]")
        raise typer.Exit(1)
    except Exception as e:
        console.print(f"[red]❌  Upgrade failed: {e}[/]")
        raise typer.Exit(1)

    if log:
        console.print("\n[bold]Changes:[/]")
        for line in log:
            console.print(f"  [dim]{line}[/]")

    console.print(f"\n[green]✓[/] Updated to {_ver(new_status.current_version, new_status.current_commit)}.")
    console.print("[dim]Dependencies synced via uv.[/]")


# ── media ─────────────────────────────────────────────────────────────────────
#
# Agent-friendly conventions for every media command:
#   * -o json prints plain JSON on stdout (no Rich wrapping) for scripting.
#   * Nothing prompts when stdin/stdout isn't a TTY: ambiguous lookups print
#     the candidates and exit 2 (re-run with --pick N or --tmdb ID --type T),
#     and confirmations require -y.
#   * Exit 3 = refused by a guard rail (search disabled, indexers unhealthy,
#     cooldown). Exit 0 with a message = nothing to do (already available,
#     already queued, ...).

media_app = typer.Typer(
    help="Media pipeline: Seerr · Radarr · Sonarr · Plex · Streams",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(media_app, name="media")

import re as _re
from collections import Counter as _Counter, defaultdict as _defaultdict
from dataclasses import asdict as _asdict, dataclass as _dataclass, field as _field
from datetime import date as _date, timedelta as _timedelta

import httpx as _httpx

from lib.arr import (
    get_movie_by_id, get_movie_by_tmdb, get_series_by_id, get_series_by_title,
    get_queue as arr_get_queue, group_queue as arr_group_queue,
    get_movie_import_date, get_today_imports as arr_get_today_imports,
    get_status as arr_get_status, get_indexer_health as arr_get_indexer_health,
    get_missing as arr_get_missing,
    radarr_scan, radarr_search_movies,
    sonarr_scan, sonarr_search_episodes, sonarr_search_series, sonarr_search_season,
    get_radarr_calendar, get_sonarr_calendar,
    ArrMovieRecord, ArrSeriesRecord, CalendarMovie, CalendarEpisode,
)
from lib.plex import (
    find_media as plex_find_media,
    get_server_info as plex_get_server_info,
    list_libraries as plex_list_libraries,
    scan_library as plex_scan_library,
    analyze_library as plex_analyze_library,
    empty_trash as plex_empty_trash,
    clean_bundles as plex_clean_bundles,
    _section_key as plex_section_key,
    get_activities as plex_get_activities,
    get_butler_tasks as plex_get_butler_tasks,
    list_sessions as plex_list_sessions,
    terminate_session as plex_terminate_session,
)
from lib.search_state import load_state as _load_search_state
from lib.seerr import (
    search as seerr_search,
    get_details as seerr_get_details,
    get_version as seerr_get_version,
    check_requestable as seerr_check_requestable,
    request_media as seerr_request_media,
    list_requests as seerr_list_requests,
    enrich_titles as seerr_enrich_titles,
    enrich_tv_seasons as seerr_enrich_tv_seasons,
    MEDIA_TYPE_MOVIE, MEDIA_TYPE_TV,
)

# Errors/warnings go to stderr so `-o json` stdout stays parseable.
econsole = Console(stderr=True)

EXIT_AMBIGUOUS = 2   # lookup matched several titles; re-run with --pick/--tmdb
EXIT_REFUSED = 3     # a search guard rail said no

_LIMIT_HELP = "Max items this run (default media_search.max_items)"
_FORCE_BATCH_HELP = "Override media_search.enabled and the indexer-health gate (not cooldowns)"
_FORCE_ONE_HELP = "Override media_search.enabled, indexer health, cooldown and already-queued checks"


# ── shared helpers ────────────────────────────────────────────────────────────

def _fmt_bytes(b: int) -> str:
    if b == 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"


def _mini_bar(pct: float, width: int = 12) -> str:
    filled = round(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


_YEAR_SFX = _re.compile(r"\s*\((\d{4})\)$")


def _strip_year(raw: str) -> tuple[str, int]:
    """'Dark Matter (2024)' -> ('Dark Matter', 2024). Sonarr appends the year
    to disambiguate series; Seerr/Plex searches match better without it."""
    m = _YEAR_SFX.search(raw)
    return (raw[:m.start()], int(m.group(1))) if m else (raw, 0)


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _print_json(obj) -> None:
    # Plain print, not console.print_json: Rich may wrap long strings at the
    # terminal width, which corrupts JSON for anything parsing stdout.
    print(_json.dumps(obj, indent=2, default=str))


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not _interactive():
        econsole.print("[yellow]Non-interactive session — pass -y/--yes to proceed.[/]")
        return False
    return Confirm.ask(question)


def _seerr(cfg: Config):
    if cfg.seerr is None:
        console.print("[red]No seerr section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.seerr


def _radarr(cfg: Config):
    if cfg.radarr is None:
        console.print("[red]No radarr section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.radarr


def _sonarr(cfg: Config):
    if cfg.sonarr is None:
        console.print("[red]No sonarr section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.sonarr


def _arr_result(cmd) -> None:
    """Print the result of a dispatched Servarr command."""
    console.print(
        f"[green]✓[/] Command [bold]{cmd.name}[/] queued "
        f"(id={cmd.command_id}, status={cmd.status})"
        + (f" — {cmd.message}" if cmd.message else "")
    )


# ── title resolution (Seerr search → one pick, never a hanging prompt) ──────

def _resolve_title(cfg, query: str | None, tmdb: int, media_type: str, pick: int, as_json: bool):
    """Return exactly one SeerrSearchResult or exit.

    --tmdb + --type is an exact lookup. Otherwise search; a single hit, or a
    single exact-title hit, is taken automatically; --pick N selects from the
    list. If still ambiguous: prompt on a TTY, else print candidates + exit 2.
    """
    sc = _seerr(cfg)
    if media_type and media_type not in (MEDIA_TYPE_MOVIE, MEDIA_TYPE_TV):
        econsole.print("[red]--type must be 'movie' or 'tv'[/]")
        raise typer.Exit(2)
    if tmdb:
        if not media_type:
            econsole.print("[red]--tmdb needs --type movie|tv (TMDB IDs overlap between movies and shows)[/]")
            raise typer.Exit(2)
        try:
            with console.status("[bold]Looking up TMDB ID…[/]"):
                return seerr_get_details(sc, tmdb, media_type)
        except LookupError as e:
            econsole.print(f"[red]{e}[/]")
            raise typer.Exit(1)
    if not query:
        econsole.print("[red]Give a title, or --tmdb ID --type movie|tv[/]")
        raise typer.Exit(2)

    with console.status("[bold]Searching Seerr…[/]"):
        try:
            results = seerr_search(sc, query)
        except Exception as e:
            econsole.print(f"[red]Search error:[/] {e}")
            raise typer.Exit(1)
    if media_type:
        results = [r for r in results if r.media_type == media_type]
    results = results[:10]
    if not results:
        econsole.print("[dim]No results.[/]")
        raise typer.Exit(1)
    if pick:
        if not 1 <= pick <= len(results):
            econsole.print(f"[red]--pick must be 1..{len(results)}[/]")
            raise typer.Exit(2)
        return results[pick - 1]
    if len(results) == 1:
        return results[0]
    exact = [r for r in results if r.title.lower() == query.lower()]
    if len(exact) == 1:
        return exact[0]

    if _interactive() and not as_json:
        _print_candidates(results)
        n = typer.prompt("Pick a number", type=int, default=1)
        if not 1 <= n <= len(results):
            econsole.print("[red]Invalid choice[/]")
            raise typer.Exit(1)
        return results[n - 1]

    if as_json:
        _print_json({
            "ambiguous": True,
            "hint": "re-run with --pick N, or --tmdb ID --type movie|tv",
            "candidates": [
                {"pick": i, "tmdb_id": r.id, "type": r.media_type, "title": r.title,
                 "year": r.year, "status": r.status}
                for i, r in enumerate(results, 1)
            ],
        })
    else:
        _print_candidates(results)
        econsole.print("[yellow]Ambiguous — re-run with [bold]--pick N[/] or [bold]--tmdb ID --type movie|tv[/][/]")
    raise typer.Exit(EXIT_AMBIGUOUS)


def _print_candidates(results) -> None:
    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("#", justify="right", style="dim", width=3)
    t.add_column("TMDB", justify="right", style="dim")
    t.add_column("Type", style="dim")
    t.add_column("Title", style="bold")
    t.add_column("Year")
    t.add_column("Status")
    for i, r in enumerate(results, 1):
        t.add_row(str(i), str(r.id), r.media_type, r.title, r.year, r.status)
    console.print(t)


# ── pipeline (request → *arr → download → Plex) ──────────────────────────────

@_dataclass
class _Target:
    """What to trace through the pipeline — from a Seerr pick or a calendar row."""
    title: str
    media_type: str              # "movie" | "tv"
    year: int = 0
    tmdb_id: int = 0
    tvdb_id: int = 0
    arr_id: int = 0              # Radarr movie id / Sonarr series id, when already known
    subtitle: str = ""           # e.g. "S02E09 How to Build the Box"
    seerr: object = None         # SeerrSearchResult | None
    seerr_lookup: bool = False   # resolve Seerr status by title (calendar rows)


def _target_from_seerr(r) -> _Target:
    is_tv = r.media_type == MEDIA_TYPE_TV
    return _Target(
        title=r.title, media_type=r.media_type, year=int(r.year or 0), tmdb_id=r.id,
        tvdb_id=r.tvdb_id if is_tv else 0,
        arr_id=r.external_service_id if is_tv else 0,
        seerr=r,
    )


def _target_from_calendar(item) -> _Target:
    if isinstance(item, CalendarMovie):
        return _Target(title=item.title, media_type=MEDIA_TYPE_MOVIE, year=item.year,
                       tmdb_id=item.tmdb_id, arr_id=item.arr_id, seerr_lookup=True)
    title, year = _strip_year(item.series_title)
    return _Target(title=title, media_type=MEDIA_TYPE_TV, year=year, arr_id=item.series_id,
                   subtitle=f"S{item.season:02d}E{item.episode:02d} {item.title}".strip(),
                   seerr_lookup=True)


@_dataclass
class _Pipeline:
    target: _Target
    stages: list = _field(default_factory=list)      # (name, icon, style, summary, detail)
    arr_record: object = None
    queue_items: list = _field(default_factory=list)
    plex_match: object = None
    errors: list = _field(default_factory=list)


def _stage_seerr(r) -> tuple[str, str, str, str]:
    """(icon, style, summary, detail) for the Seerr stage."""
    code = r.media_status_code
    req = r.request_status_code
    by_date = " · ".join(p for p in [r.request_by, r.request_date] if p)

    def _season_str(progress: bool = False) -> str:
        """TV season label. progress=True → "avail/req seasons · avail/req eps";
        progress=False → what entered the pipeline."""
        if r.media_type != MEDIA_TYPE_TV:
            return ""
        parts: list[str] = []
        if progress:
            if r.seasons_requested:
                if r.seasons_available > 0:
                    parts.append(f"{r.seasons_available}/{r.seasons_requested} seasons")
                else:
                    n = r.seasons_requested
                    parts.append(f"{n} season{'s' if n != 1 else ''} requested")
            elif r.seasons_total:
                parts.append(f"{r.seasons_total} seasons tracked")
            req_eps = r.episodes_requested or r.episodes_total
            if req_eps and r.episodes_available > 0:
                parts.append(f"{r.episodes_available}/{req_eps} eps")
        else:
            n_seasons = r.seasons_requested or r.seasons_total
            if n_seasons:
                parts.append(f"{n_seasons} seasons")
            n_eps = r.episodes_requested or r.episodes_total
            if n_eps:
                parts.append(f"{n_eps} eps")
        return " · ".join(parts)

    def _d(progress: bool = False) -> str:
        return " · ".join(p for p in [_season_str(progress), by_date] if p)

    if r.seerr_media_id == 0:
        return "·", "dim", "Not requested", ""
    if code == 5:
        return "✓", "green", "Available", _d(True)
    if code == 4:
        return "✓", "cyan", "Partially available", _d(True)
    if code == 7:
        return "✗", "yellow", "Deleted from media server", _d()
    if code == 6:
        return "✗", "red", "Blocklisted", _d()
    if req == 3:
        return "✗", "red", "Declined", _d()
    if req == 4:
        return "✗", "red", "Request failed", _d()
    if req == 2:
        return "⟳", "cyan", "Approved — processing", _d()
    if req == 1:
        return "·", "yellow", "Pending approval", _d()
    if code == 3:
        return "⟳", "cyan", "Requested — processing", _d()
    return "⟳", "dim", "Requested", _d()


def _stage_arr(record) -> tuple[str, str, str, str]:
    """(icon, style, summary, detail) for the Radarr/Sonarr stage."""
    if record is None:
        return "✗", "dim", "Not in library", ""
    if isinstance(record, ArrMovieRecord):
        if record.has_file:
            parts = [p for p in [record.quality, _fmt_bytes(record.size_bytes) if record.size_bytes else ""] if p]
            return "✓", "green", "Has file", " · ".join(parts)
        if record.monitored:
            return "⟳", "yellow", "Monitored — missing", ""
        return "·", "dim", "Not monitored", ""
    if record.episode_file_count > 0:
        style = "green" if record.percent >= 100 else "cyan"
        return "✓", style, f"{record.episode_file_count}/{record.episode_count} eps", f"{record.percent:.0f}%"
    if record.monitored:
        return "⟳", "yellow", "Monitored — no files", ""
    return "·", "dim", "Not monitored", ""


def _stage_download(queue_items, arr_record, import_date: str) -> tuple[str, str, str, str]:
    """(icon, style, summary, detail) for the download stage."""
    if queue_items:
        item = queue_items[0]
        state = (item.tracked_state or "").lower()
        if item.stuck:
            note = (item.hint or item.error_message or "")[:100]
            return "✗", "red", f"Stuck — {item.tracked_state or item.status}", note
        if "import" in state:
            return "⟳", "cyan", "Importing…", ""
        # Seeding: torrent still uploading after import. sizeleft stays full
        # while seeding, so "files already in the library" is the reliable tell.
        already_imported = (
            (isinstance(arr_record, ArrMovieRecord) and arr_record.has_file)
            or (isinstance(arr_record, ArrSeriesRecord) and arr_record.episode_file_count > 0)
            or bool(import_date)
        )
        if item.status == "completed" or item.size_left == 0 or already_imported:
            size_str = _fmt_bytes(item.size_bytes) if item.size_bytes else ""
            return "⬆", "yellow", f"Seeding{' · ' + size_str if size_str else ''}", ""
        pct = item.progress_pct
        parts: list[str] = [f"{pct:.1f}% {_mini_bar(pct)}"]
        if item.size_bytes:
            parts.append(f"{_fmt_bytes(item.size_bytes - item.size_left)} / {_fmt_bytes(item.size_bytes)}")
        if item.time_left:
            parts.append(f"ETA {item.time_left}")
        return "⟳", "cyan", " · ".join(parts), ""

    if isinstance(arr_record, ArrMovieRecord) and import_date and not arr_record.has_file:
        return "✗", "yellow", "Imported once — file since removed", import_date
    if import_date:
        return "✓", "green", "Imported", import_date
    if isinstance(arr_record, ArrMovieRecord) and arr_record.has_file:
        return "✓", "green", "Imported", arr_record.date_added or ""
    if isinstance(arr_record, ArrSeriesRecord) and arr_record.episode_file_count > 0:
        return "✓", "green", "Files imported", ""
    return "·", "dim", "—", ""


def _stage_plex(m) -> tuple[str, str, str, str]:
    if m is None:
        return "·", "dim", "Not checked", ""
    if m.error:
        return "?", "yellow", "Error", m.error
    if not m.found:
        return "✗", "red", "Not in Plex", ""
    parts = [f'library "{m.library}"']
    if m.episode_count:
        parts.append(f"{m.episode_count} eps")
    if m.added_at:
        parts.append(f"added {m.added_at}")
    return "✓", "green", "Available", " · ".join(parts)


def _pipeline_collect(cfg, t: _Target) -> _Pipeline:
    """Query all four stages for one title. No printing besides spinners."""
    p = _Pipeline(target=t)
    is_movie = t.media_type == MEDIA_TYPE_MOVIE
    arr_cfg = cfg.radarr if is_movie else cfg.sonarr
    arr_label = "Radarr" if is_movie else "Sonarr"

    # 1. Seerr
    sr = t.seerr
    if sr is None and t.seerr_lookup and cfg.seerr is not None:
        try:
            with console.status("[bold]Checking Seerr…[/]"):
                same = [r for r in seerr_search(cfg.seerr, t.title) if r.media_type == t.media_type]
            sr = (
                next((r for r in same if t.tmdb_id and r.id == t.tmdb_id), None)
                or next((r for r in same if r.title.lower() == t.title.lower()), None)
                or (same[0] if same else None)
            )
        except Exception as e:
            p.errors.append(f"seerr: {e}")
    if sr is None:
        p.stages.append(("Seerr Request", "·", "dim",
                         "Not configured" if cfg.seerr is None else "Not requested", ""))
    else:
        if not is_movie and sr.seerr_media_id and cfg.seerr is not None:
            with console.status("[bold]Fetching season details…[/]"):
                seerr_enrich_tv_seasons(cfg.seerr, sr)
        p.stages.append(("Seerr Request", *_stage_seerr(sr)))
        t.tmdb_id = t.tmdb_id or sr.id
        if not is_movie:
            t.tvdb_id = t.tvdb_id or sr.tvdb_id
            t.arr_id = t.arr_id or sr.external_service_id
    t.seerr = sr

    # 2. Radarr / Sonarr
    import_date = ""
    arr_queue: list = []
    if arr_cfg is None:
        p.stages.append((arr_label, "·", "dim", "Not configured", "add to config.yaml"))
    else:
        with console.status(f"[bold]Querying {arr_label}…[/]"):
            try:
                if is_movie:
                    rec = get_movie_by_id(arr_cfg, t.arr_id) if t.arr_id else None
                    if rec is None and t.tmdb_id:
                        rec = get_movie_by_tmdb(arr_cfg, t.tmdb_id)
                else:
                    rec = get_series_by_id(arr_cfg, t.arr_id) if t.arr_id else None
                    if rec is None:
                        rec = get_series_by_title(arr_cfg, t.title)
                p.arr_record = rec
                arr_queue = arr_get_queue(arr_cfg)
                if rec and is_movie:
                    import_date = get_movie_import_date(arr_cfg, rec.arr_id)
            except Exception as e:
                p.errors.append(f"{arr_label.lower()}: {e}")
        p.stages.append((arr_label, *_stage_arr(p.arr_record)))

    # 3. Download
    if p.arr_record and arr_queue:
        key = "movie_id" if is_movie else "series_id"
        p.queue_items = [q for q in arr_queue if getattr(q, key) == p.arr_record.arr_id]
    p.stages.append(("Download", *_stage_download(p.queue_items, p.arr_record, import_date)))

    # 4. Plex
    if cfg.plex is None:
        p.stages.append(("Plex", "·", "dim", "Not configured", "add plex: to config.yaml"))
    else:
        with console.status("[bold]Checking Plex…[/]"):
            try:
                ids = {"tvdb_id": 0 if is_movie else t.tvdb_id, "tmdb_id": t.tmdb_id if is_movie else 0}
                m = plex_find_media(cfg.plex, t.title, t.media_type, year=t.year, **ids)
                if not m.found and t.year:
                    m = plex_find_media(cfg.plex, t.title, t.media_type, year=0, **ids)
                p.plex_match = m
            except Exception as e:
                p.errors.append(f"plex: {e}")
        p.stages.append(("Plex", *_stage_plex(p.plex_match)))
    return p


def _pipeline_row(step: int, label: str, icon: str, style: str, summary: str, detail: str = "") -> None:
    detail_str = f" [dim]· {detail}[/]" if detail else ""
    console.print(f"  [dim]{step}.[/] [dim]{label:<17}[/] [{style}]{icon}[/]  [{style}]{summary}[/]{detail_str}")


def _pipeline_render(p: _Pipeline) -> None:
    t = p.target
    meta = [m for m in [f"({t.year})" if t.year else "", t.media_type, t.subtitle,
                        f"TMDB {t.tmdb_id}" if t.tmdb_id else ""] if m]
    console.print()
    console.print(f"  [bold]{t.title}[/] [dim]{' · '.join(meta)}[/]")
    console.print()
    for i, (name, icon, style, summary, detail) in enumerate(p.stages, 1):
        _pipeline_row(i, name, icon, style, summary, detail)
    for e in p.errors:
        console.print(f"  [dim]  ({e})[/]")
    console.print()


def _pipeline_json(p: _Pipeline) -> dict:
    t = p.target
    return {
        "title": t.title, "media_type": t.media_type, "year": t.year,
        "tmdb_id": t.tmdb_id, "tvdb_id": t.tvdb_id, "subtitle": t.subtitle,
        "stages": [
            {"stage": name, "ok": icon == "✓", "summary": summary, "detail": detail}
            for name, icon, _style, summary, detail in p.stages
        ],
        "seerr": _asdict(t.seerr) if t.seerr is not None else None,
        "arr": _asdict(p.arr_record) if p.arr_record is not None else None,
        "queue": [{**_asdict(q), "stuck": q.stuck, "hint": q.hint} for q in p.queue_items],
        "plex": _asdict(p.plex_match) if p.plex_match is not None else None,
        "errors": p.errors,
    }


def _pipeline_menu(cfg, p: _Pipeline) -> None:
    """Interactive follow-up actions (TTY only)."""
    is_movie = p.target.media_type == MEDIA_TYPE_MOVIE
    rec = p.arr_record
    can_search = False
    if rec is not None:
        if isinstance(rec, ArrMovieRecord):
            can_search = rec.monitored and not rec.has_file
        else:
            can_search = rec.monitored and rec.episode_count > rec.episode_file_count
    can_scan = cfg.plex is not None and p.plex_match is not None and not p.plex_match.found and not p.plex_match.error

    choices = []
    if can_search:
        choices.append("Search(s)")
    if can_scan:
        choices.append("Plex Scan(p)")
    if not choices:
        return
    raw = typer.prompt(", ".join([*choices, "Nothing(n)"]), default="n").strip().lower()
    if raw == "s" and can_search:
        _targeted_search(cfg, p, season=-1, dry_run=False, force=False, yes=True)
    elif raw == "p" and can_scan:
        libs = plex_list_libraries(cfg.plex)
        if isinstance(libs, str):
            console.print(f"[red]Error listing libraries:[/] {libs}")
            return
        lib_type = "movie" if is_movie else "show"
        for lib in [lib for lib in libs if lib.lib_type == lib_type]:
            with console.status(f"[bold]Scanning '{lib.title}'…[/]"):
                err = plex_scan_library(cfg.plex, lib.key)
            console.print(f"[red]✗[/] {lib.title}: {err}" if err else f"[green]✓[/] Scan queued for '{lib.title}'")


@media_app.command("pipeline")
def pipeline_cmd(
    query: str = typer.Argument(None, help="Movie or TV show title to look up"),
    tmdb: int = typer.Option(0, "--tmdb", help="Exact TMDB ID (needs --type)"),
    media_type: str = typer.Option("", "--type", "-t", help="'movie' or 'tv' — filters search, required with --tmdb"),
    pick: int = typer.Option(0, "--pick", "-p", help="Take result N from the search list (no prompt)"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
    no_menu: bool = typer.Option(False, "--no-menu", help="Skip the follow-up action prompt"),
) -> None:
    """Trace one title: Seerr request → Radarr/Sonarr → download → Plex.

    [dim]Non-interactive: ambiguous titles exit 2 with candidates — use --pick N or --tmdb ID --type T.[/]
    """
    cfg = _load()
    as_json = output == _Out.json
    pick_r = _resolve_title(cfg, query, tmdb, media_type, pick, as_json)
    p = _pipeline_collect(cfg, _target_from_seerr(pick_r))
    if as_json:
        _print_json(_pipeline_json(p))
        return
    _pipeline_render(p)
    if _interactive() and not no_menu:
        _pipeline_menu(cfg, p)


# ── forced searches (guard-railed) ───────────────────────────────────────────
#
# Seerr sometimes never triggers a search, so atc can force one. Unbounded
# searches got indexers throttled before (duplicate indexers × a 1,000+ item
# backlog), so every search path goes through the same rails:
#   1. media_search.enabled in config.yaml (off by default; --force = one-off)
#   2. indexer health: refuse when < media_search.min_healthy_pct of the
#      auto-search indexers are healthy (--force overrides)
#   3. per-item cooldown with backoff (lib/search_state.py)
#   4. batches capped at media_search.max_items
#   5. never search something already downloading or stuck in the queue

def _search_gate(cfg, arr_cfg, label: str, force: bool) -> tuple[bool, str]:
    """(allowed, message). Message is shown either way."""
    ms = cfg.media_search
    if not ms.enabled and not force:
        return False, ("Forced searches are off ([bold]media_search.enabled: false[/] in config.yaml) "
                       "— re-run with [bold]--force[/] for a one-off.")
    try:
        ih = arr_get_indexer_health(arr_cfg)
    except Exception as e:
        msg = f"{label}: couldn't check indexer health ({e})"
        return force, msg + ("" if force else " — refusing; --force to override")
    if ih.total == 0:
        return False, f"{label}: no indexers have automatic search enabled — nothing to search with"
    msg = f"{label} indexers: {ih.healthy}/{ih.total} healthy"
    if ih.failing:
        msg += f" [dim](failing: {', '.join(sorted(ih.failing))})[/]"
    if ih.ratio * 100 < ms.min_healthy_pct and not force:
        return False, (msg + f"\n  Below media_search.min_healthy_pct ({ms.min_healthy_pct}%) — indexers are "
                       "backing off; searching now makes it worse. --force to override.")
    return True, msg


def _targeted_search(cfg, p: _Pipeline, season: int, dry_run: bool, force: bool, yes: bool,
                     as_json: bool = False) -> dict:
    """Force one movie / series / season search. Returns a result dict; exits on refusal."""
    t = p.target
    is_movie = t.media_type == MEDIA_TYPE_MOVIE
    label = "Radarr" if is_movie else "Sonarr"
    arr_cfg = cfg.radarr if is_movie else cfg.sonarr
    rec = p.arr_record
    result = {"title": t.title, "media_type": t.media_type, "fired": False, "reason": ""}

    say = econsole.print if as_json else console.print

    def _stop(reason: str, code: int = 0):
        result["reason"] = reason
        if as_json:
            _print_json(result)
        else:
            console.print(f"[yellow]⏸[/] {reason}")
        raise typer.Exit(code)

    if arr_cfg is None:
        _stop(f"{label} not configured", 1)
    if rec is None:
        _stop(f"{t.title} isn't in {label} — request it first: "
              f"atc media seerr request {t.tmdb_id} --type {t.media_type}", 1)
    if isinstance(rec, ArrMovieRecord) and rec.has_file and not force:
        _stop(f"{t.title} already has a file in Radarr")
    if p.queue_items and not force:
        q = p.queue_items[0]
        state = q.tracked_state or q.status
        _stop(f"{t.title} is already in the {label} queue ({state}) — see `atc media queue`"
              + (f"; {q.hint}" if q.hint else ""))

    key = f"movie:{rec.arr_id}" if is_movie else f"series:{rec.arr_id}" + (f":s{season}" if season >= 0 else "")
    state = _load_search_state(cfg.config_path)
    ok, why = state.can_search(key)
    if not ok and not force:
        _stop(f"Searched recently — {why}. --force to override.", EXIT_REFUSED)

    allowed, gate_msg = _search_gate(cfg, arr_cfg, label, force)
    say(f"  {gate_msg}")
    if not allowed and not dry_run:
        _stop("Search refused by guard rail.", EXIT_REFUSED)

    if is_movie:
        plan = f"MoviesSearch → {t.title}"
    elif season >= 0:
        plan = f"SeasonSearch → {t.title} season {season}"
    else:
        plan = f"SeriesSearch → {t.title} (all monitored missing episodes)"
    result["plan"] = plan
    if dry_run:
        say(f"  [dim]Dry run — would fire {plan}[/]")
        result["reason"] = "dry run"
        return result
    if not _confirm(f"Fire {plan}?", yes):
        _stop("Not confirmed.")

    with console.status(f"[bold]Triggering {label} search…[/]"):
        try:
            if is_movie:
                cmd = radarr_search_movies(arr_cfg, [rec.arr_id])
            elif season >= 0:
                cmd = sonarr_search_season(arr_cfg, rec.arr_id, season)
            else:
                cmd = sonarr_search_series(arr_cfg, rec.arr_id)
        except Exception as e:
            econsole.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)
    state.record_search(key)
    if not as_json:
        _arr_result(cmd)
    result.update(fired=True, command=cmd.name, command_id=cmd.command_id)
    return result


@media_app.command("search")
def media_search_cmd(
    query: str = typer.Argument(None, help="Movie or TV show title"),
    tmdb: int = typer.Option(0, "--tmdb", help="Exact TMDB ID (needs --type)"),
    media_type: str = typer.Option("", "--type", "-t", help="'movie' or 'tv'"),
    pick: int = typer.Option(0, "--pick", "-p", help="Take result N from the search list"),
    season: int = typer.Option(-1, "--season", "-s", help="TV: search only this season"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the plan and guard-rail checks, fire nothing"),
    force: bool = typer.Option(False, "--force", help=_FORCE_ONE_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Force an indexer search for ONE title Seerr didn't pick up.

    Use when a request sits as "Monitored — missing" and nothing is downloading.
    Requests themselves still go through Seerr ([bold]atc media seerr request[/]).
    """
    cfg = _load()
    as_json = output == _Out.json
    pick_r = _resolve_title(cfg, query, tmdb, media_type, pick, as_json)
    p = _pipeline_collect(cfg, _target_from_seerr(pick_r))
    if not as_json:
        _pipeline_render(p)
    res = _targeted_search(cfg, p, season, dry_run, force, yes, as_json)
    if as_json:
        _print_json(res)


def _search_missing(cfg, arr_cfg, label: str, limit: int, dry_run: bool, force: bool, yes: bool) -> None:
    """Search the newest N missing items, skipping queued/cooled-down ones.

    Replaces the old broad MissingMoviesSearch/MissingEpisodeSearch, which fanned
    out to the whole backlog at once. Each searched item cools down 2h → 8h → 24h
    (broad tiers), so repeated runs roll forward through the backlog instead of
    re-hitting the same items. --force does NOT bypass cooldowns here.
    """
    is_radarr = arr_cfg.name == "radarr"
    limit = limit or cfg.media_search.max_items
    state = _load_search_state(cfg.config_path)
    with console.status(f"[bold]Fetching {label} missing list + queue…[/]"):
        missing = arr_get_missing(arr_cfg, page_size=min(250, max(50, limit * 5)))
        queue = arr_get_queue(arr_cfg)
    queued = {q.movie_id for q in queue} if is_radarr else {q.episode_id for q in queue}
    picked, skipped = [], _Counter()
    for m in missing:
        if len(picked) >= limit:
            break
        if m.arr_id in queued:
            skipped["in queue"] += 1
            continue
        if not state.can_search(f"{'movie' if is_radarr else 'episode'}:{m.arr_id}", broad=True)[0]:
            skipped["cooldown"] += 1
            continue
        picked.append(m)

    console.print()
    console.rule(f"[bold]{label} · search missing[/]  [dim]newest first · limit {limit}[/]")
    for m in picked:
        if is_radarr:
            console.print(f"    [yellow]→[/] [bold]{m.title}[/] [dim]({m.year}) {m.date}[/]")
        else:
            ep = f"S{m.season:02d}E{m.episode:02d}"
            console.print(f"    [yellow]→[/] [bold]{m.title}[/]  [dim]{ep} {m.episode_title} · {m.date}[/]")
    if skipped:
        console.print("  [dim]skipped: " + ", ".join(f"{n} {k}" for k, n in skipped.items()) + "[/]")
    if not picked:
        console.print("  [dim]Nothing to search.[/]")
        return

    allowed, gate_msg = _search_gate(cfg, arr_cfg, label, force)
    console.print(f"  {gate_msg}")
    if dry_run:
        console.print(f"  [dim]Dry run — would search {len(picked)} item(s).[/]")
        return
    if not allowed:
        raise typer.Exit(EXIT_REFUSED)
    if not _confirm(f"Search {len(picked)} item(s) in {label}?", yes):
        raise typer.Exit(0)
    ids = [m.arr_id for m in picked]
    try:
        cmd = radarr_search_movies(arr_cfg, ids) if is_radarr else sonarr_search_episodes(arr_cfg, ids)
    except Exception as e:
        console.print(f"[red]Error:[/] {e}")
        raise typer.Exit(1)
    for i in ids:
        state.record_search(f"{'movie' if is_radarr else 'episode'}:{i}", broad=True)
    _arr_result(cmd)


# ── radarr / sonarr ───────────────────────────────────────────────────────────

radarr_app = typer.Typer(help="Manage Radarr (movies)", no_args_is_help=True, rich_markup_mode="rich")
media_app.add_typer(radarr_app, name="radarr")
sonarr_app = typer.Typer(help="Manage Sonarr (TV shows)", no_args_is_help=True, rich_markup_mode="rich")
media_app.add_typer(sonarr_app, name="sonarr")



@radarr_app.command("scan")
def radarr_scan_cmd() -> None:
    """Trigger a full library rescan."""
    cfg = _load()
    with console.status("[bold]Triggering Radarr scan…[/]"):
        try:
            _arr_result(radarr_scan(_radarr(cfg)))
        except Exception as e:
            console.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)


@radarr_app.command("search-missing")
def radarr_search_missing_cmd(
    limit: int = typer.Option(0, "--limit", "-n", help=_LIMIT_HELP),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be searched"),
    force: bool = typer.Option(False, "--force", help=_FORCE_BATCH_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Search the newest N missing movies (capped, cooled-down batches)."""
    cfg = _load()
    _search_missing(cfg, _radarr(cfg), "Radarr", limit, dry_run, force, yes)


@sonarr_app.command("scan")
def sonarr_scan_cmd() -> None:
    """Trigger a full library rescan."""
    cfg = _load()
    with console.status("[bold]Triggering Sonarr scan…[/]"):
        try:
            _arr_result(sonarr_scan(_sonarr(cfg)))
        except Exception as e:
            console.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)


@sonarr_app.command("search-missing")
def sonarr_search_missing_cmd(
    limit: int = typer.Option(0, "--limit", "-n", help=_LIMIT_HELP),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be searched"),
    force: bool = typer.Option(False, "--force", help=_FORCE_BATCH_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Search the newest N missing episodes (capped, cooled-down batches)."""
    cfg = _load()
    _search_missing(cfg, _sonarr(cfg), "Sonarr", limit, dry_run, force, yes)


# ── seerr ─────────────────────────────────────────────────────────────────────

seerr_app = typer.Typer(help="Search and request media via Seerr", no_args_is_help=True, rich_markup_mode="rich")
media_app.add_typer(seerr_app, name="seerr")

_SEERR_STATUS_STYLE = {
    "available": "green", "partially available": "cyan", "processing": "cyan",
    "pending": "yellow", "deleted": "yellow", "blocklisted": "red",
}


@seerr_app.command("search")
def seerr_search_cmd(
    query: str = typer.Argument(..., help="Movie or TV show title to search for"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Search for movies and TV shows. JSON includes poster_url (TMDB w500)."""
    if json_flag:
        output = _Out.json
    sc = _seerr(_load())
    with console.status("[bold]Searching…[/]"):
        try:
            results = seerr_search(sc, query)
        except Exception as e:
            console.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)

    if output == _Out.json:
        _print_json([
            {"id": r.id, "type": r.media_type, "title": r.title, "year": r.year,
             "overview": r.overview, "status": r.status, "poster_url": r.poster_url}
            for r in results
        ])
        return
    if not results:
        console.print("[dim]No results.[/]")
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("ID", justify="right", style="dim")
    t.add_column("Type", style="dim")
    t.add_column("Title", style="bold")
    t.add_column("Year")
    t.add_column("Status")
    if output == _Out.wide:
        t.add_column("Overview")
    for r in results:
        row = [str(r.id), r.media_type, r.title, r.year,
               f"[{_SEERR_STATUS_STYLE.get(r.status, 'dim')}]{r.status}[/]"]
        if output == _Out.wide:
            row.append(r.overview)
        t.add_row(*row)
    console.print(t)
    console.print(f"[dim]{len(results)} result(s) — use ID with "
                  "[bold]atc media seerr request <id> --type movie|tv[/][/]")


def _parse_seasons(raw: str) -> list[int] | None:
    if not raw:
        return None
    try:
        out: set[int] = set()
        for part in raw.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-", 1)
                out.update(range(int(a), int(b) + 1))
            elif part:
                out.add(int(part))
        return sorted(out)
    except ValueError:
        console.print(f"[red]--seasons must look like 1,3 or 2-4 (got {raw!r})[/]")
        raise typer.Exit(2)


@seerr_app.command("request")
def seerr_request_cmd(
    tmdb_id: int = typer.Argument(..., help="TMDB ID from search results"),
    media_type: str = typer.Option(..., "--type", "-t", help="'movie' or 'tv'"),
    seasons: str = typer.Option("", "--seasons", help="TV only: e.g. 1,3 or 2-4 (default: all)"),
    force: bool = typer.Option(False, "--force", help="Skip the already-available/already-requested check"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Request a movie or TV show by TMDB ID. Refuses duplicates unless --force."""
    if media_type not in (MEDIA_TYPE_MOVIE, MEDIA_TYPE_TV):
        console.print("[red]--type must be 'movie' or 'tv'[/]")
        raise typer.Exit(1)
    season_list = _parse_seasons(seasons)
    if season_list and media_type != MEDIA_TYPE_TV:
        console.print("[red]--seasons only applies to --type tv[/]")
        raise typer.Exit(2)
    as_json = output == _Out.json
    sc = _seerr(_load())

    title = f"TMDB {tmdb_id}"
    if not force:
        try:
            chk = seerr_check_requestable(sc, tmdb_id, media_type, season_list)
        except Exception as e:
            console.print(f"[red]Error checking existing status:[/] {e} (use --force to skip the check)")
            raise typer.Exit(1)
        title = chk.title or title
        if not chk.ok:
            if as_json:
                _print_json({"requested": False, "reason": chk.reason, "tmdb_id": tmdb_id, "type": media_type})
            else:
                console.print(f"[yellow]⏸[/] {chk.reason} — not requesting (use --force to request anyway)")
            return
        if chk.reason:
            console.print(f"[dim]{chk.reason}[/]")
        season_list = chk.seasons if chk.seasons is not None else season_list

    if season_list:
        scope = f" seasons {','.join(map(str, season_list))}"
    else:
        scope = " (all seasons)" if media_type == MEDIA_TYPE_TV else ""
    if not _confirm(f"Request [bold]{title}[/] ({media_type}){scope}?", yes):
        raise typer.Exit(0)

    with console.status("[bold]Submitting request…[/]"):
        try:
            result = seerr_request_media(sc, tmdb_id, media_type, season_list)
        except Exception as e:
            console.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)
    if as_json:
        _print_json({"requested": True, "request_id": result.request_id, "title": result.title,
                     "status": result.status, "seasons": season_list or "all"})
        return
    console.print(f"[green]✓[/] Requested [bold]{result.title}[/]{scope} "
                  f"(#{result.request_id}) — status: [bold]{result.status}[/]")


@seerr_app.command("list")
def seerr_list_cmd(
    show_all: bool = typer.Option(False, "--all", "-a", help="Include fulfilled and declined requests"),
    tv_only: bool = typer.Option(False, "--tv", "-t", help="Series only"),
    movies_only: bool = typer.Option(False, "--movies", "-m", help="Movies only"),
    processing_only: bool = typer.Option(False, "--processing", "-p", help="Approved, not yet available"),
    failed_only: bool = typer.Option(False, "--failed", "-f", help="Failed requests only"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """List media requests. Unfulfilled only by default.

    [dim]Filters: [bold]-t[/] tv  [bold]-m[/] movies  [bold]-p[/] processing  [bold]-f[/] failed  [bold]-a[/] all[/]
    """
    if json_flag:
        output = _Out.json
    sc = _seerr(_load())
    with console.status("[bold]Fetching requests…[/]"):
        try:
            # All pages, then filter, then look up titles only for what's shown.
            reqs = seerr_list_requests(sc, fetch_all=True, enrich=False)
        except Exception as e:
            console.print(f"[red]Error:[/] {e}")
            raise typer.Exit(1)
        if not show_all:
            # Unfulfilled = still actionable: not available, not completed, not declined.
            reqs = [r for r in reqs if r.media_status_code != 5 and r.request_status_code not in (3, 5)]
        if tv_only:
            reqs = [r for r in reqs if r.media_type == MEDIA_TYPE_TV]
        if movies_only:
            reqs = [r for r in reqs if r.media_type == MEDIA_TYPE_MOVIE]
        if processing_only:
            reqs = [r for r in reqs if r.request_status_code == 2 and r.media_status_code != 5]
        if failed_only:
            reqs = [r for r in reqs if r.request_status_code == 4]
        seerr_enrich_titles(sc, reqs)

    if output == _Out.json:
        _print_json([
            {"id": r.request_id, "type": r.media_type, "title": r.title, "tmdb_id": r.tmdb_id,
             "request_status": r.request_status, "media_status": r.media_status,
             "requested_by": r.requested_by, "created_at": r.created_at}
            for r in reqs
        ])
        return
    if not reqs:
        console.print("[dim]No requests.[/]")
        return

    req_style = {"pending": "yellow", "approved": "green", "completed": "green", "declined": "red", "failed": "red"}
    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    for col in ("#", "Type", "Title", "Req'd By", "Date", "Request", "Media"):
        t.add_column(col, justify="right" if col == "#" else "left",
                     style="dim" if col in ("#", "Type") else ("bold" if col == "Title" else None))
    for r in reqs:
        t.add_row(
            str(r.request_id), r.media_type, r.title, r.requested_by, r.created_at,
            f"[{req_style.get(r.request_status, 'dim')}]{r.request_status}[/]",
            f"[{_SEERR_STATUS_STYLE.get(r.media_status, 'dim')}]{r.media_status}[/]",
        )
    console.print(t)
    console.print(f"[dim]{len(reqs)} request(s)[/]")


# Hidden `ls` alias — repo-wide convention (get/secrets/backup have the same),
# advertised by `atc tree` via _GROUP_ALIASES.
seerr_app.command("ls", hidden=True)(seerr_list_cmd)


# ── media queue ───────────────────────────────────────────────────────────────

def _queue_rows(cfg, which: str = "") -> list[dict]:
    rows: list[dict] = []
    for label, acfg in (("radarr", cfg.radarr), ("sonarr", cfg.sonarr)):
        if acfg is None or (which and which != label):
            continue
        for g in arr_group_queue(arr_get_queue(acfg)):
            f = g.first
            rows.append({
                "service": label,
                "title": g.title,
                "series": f.series_title,
                "items": len(g.items),
                "status": f.status,
                "state": f.tracked_state,
                "progress_pct": round(f.progress_pct, 1),
                "size_bytes": f.size_bytes,
                "time_left": f.time_left,
                "indexer": f.indexer,
                "added": f.added,
                "stuck": g.stuck,
                "reason": f.error_message,
                "hint": g.hint,
                "queue_ids": [i.queue_id for i in g.items],
                "download_id": g.download_id,
            })
    return rows


@media_app.command("queue")
def media_queue_cmd(
    stuck: bool = typer.Option(False, "--stuck", "-s", help="Only items that need attention"),
    radarr: bool = typer.Option(False, "--radarr", help="Radarr only"),
    sonarr: bool = typer.Option(False, "--sonarr", help="Sonarr only"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Download queue across Radarr + Sonarr, one row per download.

    Season packs show once (with an item count) instead of once per episode.
    Stuck = import blocked/failed, client warning/error, or an import pending
    with an error — each with a suggested fix where the *arr's message makes it clear.
    """
    cfg = _load()
    which = "radarr" if radarr and not sonarr else "sonarr" if sonarr and not radarr else ""
    with console.status("[bold]Fetching queues…[/]"):
        rows = _queue_rows(cfg, which)
    if stuck:
        rows = [r for r in rows if r["stuck"]]
    if output == _Out.json:
        _print_json(rows)
        return
    if not rows:
        console.print("[dim]Queue empty.[/]" if not stuck else "[dim]Nothing stuck.[/]")
        return
    # Line list, not a table: release names + fix hints are long and a table
    # collapses to unreadable "…" columns at 80 cols (non-TTY / phone).
    for r in rows:
        state = r["state"] or r["status"]
        style = "red" if r["stuck"] else ("green" if r["progress_pct"] >= 100 else "cyan")
        eta = f" · ETA {r['time_left']}" if r["time_left"] and r["progress_pct"] < 100 else ""
        count = f" [dim]×{r['items']}[/]" if r["items"] > 1 else ""
        console.print(f"  [dim]{r['service'][:1].upper()}[/]  [bold]{r['title']}[/]{count}")
        meta = f"[{style}]{state}[/] [dim]· {r['progress_pct']:.0f}%{eta}"
        if output == _Out.wide:
            meta += f" · {r['indexer']} · added {(r['added'] or '')[:10]}"
        console.print(f"     {meta}[/]")
        if r["hint"]:
            console.print(f"     [yellow]→ {r['hint']}[/]")
        elif r["reason"]:
            console.print(f"     [dim]{r['reason'][:120]}[/]")
    n_stuck = sum(1 for r in rows if r["stuck"])
    console.print(f"[dim]{len(rows)} download(s)" + (f" · [red]{n_stuck} stuck[/]" if n_stuck else "") + "[/]")


# ── media calendar ────────────────────────────────────────────────────────────

def _calendar_items(cfg, start: _date, end: _date, radarr: bool, sonarr: bool) -> tuple[list, list]:
    show_all = not (radarr or sonarr)
    movies: list[CalendarMovie] = []
    episodes: list[CalendarEpisode] = []
    if (show_all or radarr) and cfg.radarr:
        with console.status("[bold]Fetching Radarr calendar…[/]"):
            movies = get_radarr_calendar(cfg.radarr, start, end)
    if (show_all or sonarr) and cfg.sonarr:
        with console.status("[bold]Fetching Sonarr calendar…[/]"):
            episodes = get_sonarr_calendar(cfg.sonarr, start, end)
    return movies, episodes


@media_app.command("calendar")
def media_calendar_cmd(
    days: int = typer.Argument(7, help="Days to show: positive = ahead, negative = past (default 7)"),
    radarr: bool = typer.Option(False, "--radarr", help="Show only movies"),
    sonarr: bool = typer.Option(False, "--sonarr", help="Show only TV episodes"),
    pick: int = typer.Option(0, "--pick", "-p", help="Show the pipeline for item N (no prompt)"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Show Radarr and Sonarr releases. Positive days = upcoming, negative = past."""
    cfg = _load()
    as_json = output == _Out.json
    today = _date.today()
    start, end = (today, today + _timedelta(days=days)) if days >= 0 else (today + _timedelta(days=days), today)
    movies, episodes = _calendar_items(cfg, start, end, radarr, sonarr)

    by_date: dict[str, list] = _defaultdict(list)
    for m in movies:
        by_date[m.release_date].append(m)
    for e in episodes:
        by_date[e.air_date].append(e)
    numbered = [item for day in sorted(by_date) for item in by_date[day]]

    if pick:
        if not 1 <= pick <= len(numbered):
            console.print(f"[red]--pick must be 1..{len(numbered)}[/]")
            raise typer.Exit(2)
        p = _pipeline_collect(cfg, _target_from_calendar(numbered[pick - 1]))
        if as_json:
            _print_json(_pipeline_json(p))
        else:
            _pipeline_render(p)
            if _interactive():
                _pipeline_menu(cfg, p)
        return

    if as_json:
        out = []
        for n, item in enumerate(numbered, 1):
            if isinstance(item, CalendarMovie):
                out.append({"n": n, "type": "movie", "date": item.release_date, **_asdict(item)})
            else:
                out.append({"n": n, "type": "episode", "date": item.air_date, **_asdict(item)})
        _print_json(out)
        return

    if not numbered:
        span = f"in the next {days} day(s)" if days >= 0 else f"in the past {abs(days)} day(s)"
        console.print(f"[dim]Nothing found {span}.[/]")
        return

    if days >= 0:
        console.rule(f"[bold]Upcoming[/]  [dim]next {days} days · {start} → {end}[/]")
    else:
        console.rule(f"[bold]Past releases[/]  [dim]last {abs(days)} days · {start} → {end}[/]")
    console.print()
    n = 0
    for day in sorted(by_date):
        d = _date.fromisoformat(day)
        label = d.strftime("%a %b %d")
        if d == today:
            label += " [bold yellow](today)[/]"
        elif d == today + _timedelta(days=1):
            label += " [dim](tomorrow)[/]"
        elif d == today - _timedelta(days=1):
            label += " [dim](yesterday)[/]"
        console.print(f"  [bold cyan]{label}[/]")
        for item in by_date[day]:
            n += 1
            icon = "[green]✓[/]" if item.has_file else "[dim]·[/]"
            if isinstance(item, CalendarMovie):
                line = f"[bold]{item.title}[/] [dim]({item.year})[/]  [dim]{item.release_type}[/]  [dim]movie[/]"
            else:
                ep = f"S{item.season:02d}E{item.episode:02d}"
                line = f"[bold]{item.series_title}[/]  [dim]{ep}[/]  [dim]{item.title}[/]"
            console.print(f"    [dim]{n:>2}.[/] {icon}  {line}")

    if not _interactive():
        console.print("[dim]Use --pick N for pipeline details.[/]")
        return
    raw = typer.prompt("Enter # for pipeline details (or Enter to skip)", default="", show_default=False).strip()
    if not raw:
        return
    try:
        choice = int(raw)
    except ValueError:
        console.print("[red]Not a number — skipping.[/]")
        return
    if not 1 <= choice <= len(numbered):
        console.print("[red]Out of range — skipping.[/]")
        return
    p = _pipeline_collect(cfg, _target_from_calendar(numbered[choice - 1]))
    _pipeline_render(p)
    _pipeline_menu(cfg, p)


# ── media status ──────────────────────────────────────────────────────────────

@media_app.command("status")
def media_status_cmd(
    radarr:    bool = typer.Option(False, "--radarr",    help="Show only Radarr"),
    sonarr:    bool = typer.Option(False, "--sonarr",    help="Show only Sonarr"),
    seerr:     bool = typer.Option(False, "--seerr",     help="Show only Seerr"),
    plex:      bool = typer.Option(False, "--plex",      help="Show only Plex"),
    tautulli:  bool = typer.Option(False, "--tautulli",  help="Show only Tautulli"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Connectivity + version for every media service."""
    cfg = _load()
    show_all = not any([radarr, sonarr, seerr, plex, tautulli])
    rows: list[dict] = []   # {service, ok, detail}

    def _add(name: str, ok: bool, detail: str) -> None:
        rows.append({"service": name, "ok": ok, "detail": detail})

    with console.status("[bold]Querying media services…[/]"):
        for name, flag, acfg in (("Radarr", radarr, cfg.radarr), ("Sonarr", sonarr, cfg.sonarr)):
            if not (show_all or flag):
                continue
            if acfg is None:
                _add(name, False, "not configured")
            else:
                s = arr_get_status(acfg)
                _add(name, s.online, f"{s.app_name} {s.version}" if s.online else s.error)

        if show_all or seerr:
            if cfg.seerr is None:
                _add("Seerr", False, "not configured")
            else:
                try:
                    v = seerr_get_version(cfg.seerr)
                    _add("Seerr", True, f"v{v}" if v else "online")
                except Exception as e:
                    _add("Seerr", False, str(e))

        if show_all or plex:
            if cfg.plex is None:
                _add("Plex", False, "not configured")
            else:
                try:
                    r = _httpx.get(f"{cfg.plex.base_url}/identity", headers={"Accept": "application/json"},
                                   verify=cfg.plex.verify_ssl, timeout=10)
                    if r.is_success:
                        v = (r.json().get("MediaContainer") or {}).get("version", "")
                        _add("Plex", True, f"v{v}" if v else "online")
                    else:
                        _add("Plex", False, f"HTTP {r.status_code}")
                except Exception as e:
                    _add("Plex", False, str(e))

        if show_all or tautulli:
            if cfg.tautulli is None:
                _add("Tautulli", False, "not configured")
            else:
                from lib.tautulli import get_status as _tautulli_get_status
                st = _tautulli_get_status(cfg.tautulli)
                n = st.stream_count
                _add("Tautulli", st.online, f"{n} active stream{'s' if n != 1 else ''}" if st.online else st.error)

    if output == _Out.json:
        _print_json(rows)
    else:
        console.print()
        console.rule("[bold]🎬  Media Status[/]")
        console.print()
        for r in rows:
            c = "green" if r["ok"] else "red"
            console.print(f"   [{c}]●[/]  [bold]{r['service']:<10}[/]  [{c}]{r['detail']}[/]")
        console.print()
        console.rule()
        console.print()
    if any(not r["ok"] and r["detail"] != "not configured" for r in rows):
        raise typer.Exit(1)


# ── media today ───────────────────────────────────────────────────────────────

@media_app.command("today")
def media_today_cmd(
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
) -> None:
    """Today's media — scheduled releases, requests, and downloads with file details."""
    cfg = _load()
    today = _date.today()
    errors: list[str] = []

    cal_movies: list[CalendarMovie] = []
    cal_episodes: list[CalendarEpisode] = []
    radarr_queue: list = []
    sonarr_queue: list = []
    imports: list = []
    seerr_reqs: list = []

    if cfg.radarr:
        with console.status("[bold]Fetching Radarr…[/]"):
            cal_movies = get_radarr_calendar(cfg.radarr, today, today)
            radarr_queue = arr_get_queue(cfg.radarr)
            imports += arr_get_today_imports(cfg.radarr, today)
    if cfg.sonarr:
        with console.status("[bold]Fetching Sonarr…[/]"):
            cal_episodes = get_sonarr_calendar(cfg.sonarr, today, today)
            sonarr_queue = arr_get_queue(cfg.sonarr)
            imports += arr_get_today_imports(cfg.sonarr, today)
    if cfg.seerr:
        try:
            with console.status("[bold]Fetching Seerr…[/]"):
                # Newest first: one page is enough as long as today's requests fit in it.
                recent = seerr_list_requests(cfg.seerr, take=50, enrich=False)
                seerr_reqs = [r for r in recent if r.created_at == today.isoformat()]
                seerr_enrich_titles(cfg.seerr, seerr_reqs)
        except Exception as e:
            errors.append(f"seerr: {e}")

    # ── releases ──
    releases: list[dict] = []
    for m in cal_movies:
        q = next((q for q in radarr_queue if m.arr_id and q.movie_id == m.arr_id), None)
        status = "downloaded" if m.has_file else (f"downloading {q.progress_pct:.0f}%" if q else "not found")
        releases.append({"type": "movie", "title": m.title, "year": m.year,
                         "release_type": m.release_type, "status": status})
    for e in cal_episodes:
        title, _ = _strip_year(e.series_title)
        q = next((q for q in sonarr_queue if e.series_id and q.series_id == e.series_id), None)
        status = "downloaded" if e.has_file else ("downloading" if q else "not found")
        releases.append({"type": "episode", "title": title, "season": e.season, "episode": e.episode,
                         "episode_title": e.title, "status": status})

    # ── downloads (+ Plex check, one lookup per unique title) ──
    plex_cache: dict[str, bool] = {}
    if cfg.plex:
        for imp in imports:
            clean, yr = _strip_year(imp.title)
            if clean.lower() in plex_cache:
                continue
            mtype = MEDIA_TYPE_MOVIE if imp.media_type == "movie" else MEDIA_TYPE_TV
            year = yr or imp.year
            with console.status(f"[bold]Checking Plex for [cyan]{clean}[/]…[/]"):
                match = plex_find_media(cfg.plex, clean, mtype, year)
                if not match.found and year:
                    match = plex_find_media(cfg.plex, clean, mtype, 0)
            plex_cache[clean.lower()] = match.found
    downloads: list[dict] = []
    for imp in imports:
        clean, yr = _strip_year(imp.title)
        d = {"type": imp.media_type, "title": clean, "year": yr or imp.year, "quality": imp.quality,
             "size_bytes": imp.size_bytes, "in_plex": plex_cache.get(clean.lower())}
        if imp.media_type == "episode":
            d.update(season=imp.season, episode=imp.episode, episode_title=imp.episode_title)
        downloads.append(d)

    requests = [{"type": r.media_type, "title": r.title, "request_status": r.request_status,
                 "media_status": r.media_status, "requested_by": r.requested_by} for r in seerr_reqs]

    if output == _Out.json:
        _print_json({"date": today.isoformat(), "releases": releases, "requests": requests,
                     "downloads": downloads, "errors": errors})
        return

    def _section(name: str, items: list[dict], line, empty: str) -> None:
        console.print()
        console.print(f"  [bold cyan]{name}[/]")
        if not items:
            console.print(f"  [dim]{empty}[/]")
            return
        for kind, label in (("movie", "Movies"), (None, "TV")):
            group = [i for i in items if (i["type"] == "movie") == (kind == "movie")]
            if group:
                console.print(f"  [cyan]{label}[/]")
                for i in group:
                    console.print(f"    {line(i)}")

    def _ep(i: dict) -> str:
        return f"S{i['season']:02d}E{i['episode']:02d}"

    def _rel_line(i: dict) -> str:
        st = i["status"]
        color = "green" if st == "downloaded" else "cyan" if st.startswith("downloading") else "dim"
        if i["type"] == "movie":
            return f"[bold]{i['title']}[/] [dim]({i['year']}) · {i['release_type']}[/]  [dim]—[/] [{color}]{st}[/]"
        return f"[bold]{i['title']}[/]  [dim]{_ep(i)} {i['episode_title']}[/]  [dim]—[/] [{color}]{st}[/]"

    def _req_line(i: dict) -> str:
        rs = i["request_status"]
        rc = "green" if rs in ("approved", "completed") else "yellow"
        mc = _SEERR_STATUS_STYLE.get(i["media_status"], "dim")
        by = f"  [dim]by {i['requested_by']}[/]" if i["requested_by"] else ""
        return f"[bold]{i['title']}[/]  [{rc}]{rs}[/] [dim]·[/] [{mc}]{i['media_status']}[/]{by}"

    def _dl_line(i: dict) -> str:
        meta = " · ".join(p for p in [i["quality"], _fmt_bytes(i["size_bytes"]) if i["size_bytes"] else ""] if p)
        meta = f"  [dim]{meta}[/]" if meta else ""
        plex_tag = "" if i["in_plex"] is None else ("  [green]✓ Plex[/]" if i["in_plex"] else "  [dim]· not in Plex[/]")
        if i["type"] == "movie":
            yr = f" ({i['year']})" if i["year"] else ""
            return f"[bold]{i['title']}[/][dim]{yr}[/]{meta}{plex_tag}"
        et = f" · {i['episode_title']}" if i["episode_title"] else ""
        return f"[bold]{i['title']}[/]  [dim]{_ep(i)}{et}[/]{meta}{plex_tag}"

    console.rule(f"[bold]📅  Today  ·  {today}[/]")
    _section("Releases", releases, _rel_line, "Nothing scheduled for today.")
    _section("Requests", requests, _req_line, "No requests today.")
    _section("Downloads", downloads, _dl_line, "Nothing downloaded today.")
    for e in errors:
        console.print(f"  [dim]({e})[/]")
    console.print()
    console.rule()
    console.print()


@media_app.command("search-today")
def media_search_today_cmd(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be searched without triggering"),
    force: bool = typer.Option(False, "--force", help=_FORCE_BATCH_HELP),
) -> None:
    """Search for today's calendar releases that haven't been downloaded yet.

    Skips items already downloaded, unmonitored, queued, or on cooldown, then
    fires one batch search per service. Goes through the same guard rails as
    `atc media search`.
    """
    cfg = _load()
    today = _date.today()
    state = _load_search_state(cfg.config_path)
    movies, episodes = _calendar_items(cfg, today, today, False, False)
    radarr_queue = arr_get_queue(cfg.radarr) if cfg.radarr and movies else []
    sonarr_queue = arr_get_queue(cfg.sonarr) if cfg.sonarr and episodes else []

    def _skip(monitored: bool, has_file: bool, queued: bool, key: str) -> str:
        if not monitored:
            return "unmonitored"
        if has_file:
            return "downloaded"
        if queued:
            return "in queue"
        ok, why = state.can_search(key)
        return "" if ok else f"cooldown ({why})"

    movie_rows = [(m, _skip(m.monitored, m.has_file, any(q.movie_id == m.arr_id for q in radarr_queue),
                            f"movie:{m.arr_id}")) for m in movies]
    # Match the queue by episode, not series — a series with one episode
    # downloading shouldn't block searching a different one.
    episode_rows = [(e, _skip(e.monitored, e.has_file, any(q.episode_id == e.episode_id for q in sonarr_queue),
                              f"episode:{e.episode_id}")) for e in episodes]
    movies_to_search = [m.arr_id for m, skip in movie_rows if not skip and m.arr_id]
    episodes_to_search = [e.episode_id for e, skip in episode_rows if not skip and e.episode_id]

    console.print()
    console.rule(f"[bold]🔍  Search Today  ·  {today}[/]")
    console.print()
    if not movies and not episodes:
        console.print("  [dim]Nothing on the calendar for today.[/]")
        console.print()
        return

    def _mark(skip: str) -> tuple[str, str]:
        return ("[dim]·[/]", f"  [dim]— {skip}[/]") if skip else ("[yellow]→[/]", "")

    if movie_rows:
        console.print("  [cyan]Movies[/]")
        for m, skip in movie_rows:
            mark, note = _mark(skip)
            console.print(f"    {mark} [bold]{m.title}[/] [dim]({m.year})[/]  [dim]{m.release_type}[/]{note}")
    if episode_rows:
        console.print("  [cyan]TV[/]")
        for e, skip in episode_rows:
            mark, note = _mark(skip)
            title, _ = _strip_year(e.series_title)
            ep_str = f" [dim]· {e.title}[/]" if e.title else ""
            console.print(f"    {mark} [bold]{title}[/]  [dim]S{e.season:02d}E{e.episode:02d}[/]{ep_str}{note}")
    console.print()

    if not movies_to_search and not episodes_to_search:
        console.print("  [dim]Nothing to search — all items are downloaded, queued, or on cooldown.[/]")
        console.print()
        return

    jobs = []   # (label, arr_cfg, ids, fire, key_prefix)
    if movies_to_search and cfg.radarr:
        jobs.append(("Radarr", cfg.radarr, movies_to_search, radarr_search_movies, "movie"))
    if episodes_to_search and cfg.sonarr:
        jobs.append(("Sonarr", cfg.sonarr, episodes_to_search, sonarr_search_episodes, "episode"))

    runnable = []
    for label, acfg, ids, fire, prefix in jobs:
        allowed, msg = _search_gate(cfg, acfg, label, force)
        console.print(f"  {msg}")
        if allowed:
            runnable.append((label, acfg, ids, fire, prefix))
    summary = " and ".join(f"{len(ids)} {'movie' if p == 'movie' else 'episode'}{'s' if len(ids) != 1 else ''}"
                           for _, _, ids, _, p in runnable)
    if dry_run:
        console.print(f"  [dim]Dry run — would search {summary or 'nothing (guard rails)'}.[/]")
        console.print()
        return
    if not runnable:
        raise typer.Exit(EXIT_REFUSED)
    if not _confirm(f"  Trigger search for {summary}?", yes):
        console.print("  [dim]Aborted.[/]")
        return

    for label, acfg, ids, fire, prefix in runnable:
        try:
            fire(acfg, ids)
            for i in ids:
                state.record_search(f"{prefix}:{i}")
            console.print(f"  [green]✓[/] {label}: search triggered for {len(ids)} item(s).")
        except Exception as exc:
            console.print(f"  [red]✗[/] {label} search failed: {exc}")
    console.print()


# ── plex ──────────────────────────────────────────────────────────────────────

plex_app = typer.Typer(
    help="Manage Plex Media Server, plus stream monitoring via Tautulli",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(plex_app, name="plex")


def _plex(cfg: Config):
    if cfg.plex is None:
        console.print("[red]No plex section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.plex


def _tautulli(cfg: Config):
    if cfg.tautulli is None:
        console.print("[red]No tautulli section in config.yaml[/]")
        raise typer.Exit(1)
    return cfg.tautulli


@plex_app.command("status")
def plex_status_cmd() -> None:
    """Show Plex server version and connectivity."""
    cfg = _load()
    with console.status("[bold]Querying Plex…[/]"):
        info = plex_get_server_info(_plex(cfg))
    if info.error:
        console.print(f"[red]✗[/] Plex offline: {info.error}")
    else:
        name = f" ({info.friendly_name})" if info.friendly_name else ""
        console.print(f"[green]✓[/] Plex v{info.version}{name}")
        if info.machine_id:
            console.print(f"  [dim]machine ID: {info.machine_id}[/]")


@plex_app.command("libraries")
def plex_libraries_cmd() -> None:
    """List all Plex library sections."""
    cfg = _load()
    with console.status("[bold]Fetching Plex libraries…[/]"):
        libs = plex_list_libraries(_plex(cfg))
    if isinstance(libs, str):
        console.print(f"[red]Error:[/] {libs}")
        raise typer.Exit(1)
    t = Table(box=box.SIMPLE, show_edge=False, pad_edge=False)
    t.add_column("ID",    style="dim",   no_wrap=True)
    t.add_column("Title", style="bold")
    t.add_column("Type")
    t.add_column("Items", justify="right")
    for lib in libs:
        t.add_row(str(lib.key), lib.title, lib.lib_type, str(lib.count))
    console.print(t)


@plex_app.command("clients")
def plex_clients_cmd(
    user: str = typer.Option("", "--user", "-u", help="Filter by last user (substring match)"),
    platform: str = typer.Option("", "--platform", "-p", help="Filter by platform (substring match)"),
    search: str = typer.Option("", "--search", "-s", help="Filter by player/platform/product/user (substring match)"),
) -> None:
    """List distinct devices/players seen in Plex play history, most recent first."""
    cfg = _load()
    from lib.tautulli import list_devices as _tt_list_devices
    with console.status("[bold]Fetching client history…[/]"):
        devices = _tt_list_devices(_tautulli(cfg))

    if user:
        devices = [d for d in devices if user.lower() in d.user.lower()]
    if platform:
        devices = [d for d in devices if platform.lower() in d.platform.lower()]
    if search:
        needle = search.lower()
        devices = [
            d for d in devices
            if needle in d.player.lower() or needle in d.platform.lower()
            or needle in d.product.lower() or needle in d.user.lower()
        ]

    if not devices:
        msg = "No devices match the given filters." if (user or platform or search) else "No devices found in play history."
        console.print(f"[dim]{msg}[/]")
        return

    t = Table(box=box.SIMPLE, show_edge=False, pad_edge=False)
    t.add_column("Player",    style="bold")
    t.add_column("Platform")
    t.add_column("Product")
    t.add_column("Last User")
    t.add_column("Last Seen")
    for d in devices:
        t.add_row(d.player or "—", d.platform or "—", d.product or "—", d.user or "—", d.last_seen or "—")
    console.print(t)


@plex_app.command("scan")
def plex_scan_cmd(
    library: str | None = typer.Argument(
        None, help="Library name or ID to scan (omit for all libraries)"
    ),
) -> None:
    """Trigger a filesystem scan on one or all Plex libraries."""
    cfg = _load()
    pc = _plex(cfg)

    if library is None:
        with console.status("[bold]Fetching libraries…[/]"):
            libs = plex_list_libraries(pc)
        if isinstance(libs, str):
            console.print(f"[red]Error:[/] {libs}")
            raise typer.Exit(1)
        for lib in libs:
            with console.status(f"[bold]Scanning [cyan]{lib.title}[/]…[/]"):
                err = plex_scan_library(pc, lib.key)
            if err:
                console.print(f"[red]✗[/] {lib.title}: {err}")
            else:
                console.print(f"[green]✓[/] Scan queued for [bold]{lib.title}[/] (id={lib.key})")
    else:
        key = plex_section_key(pc, library)
        if isinstance(key, str):
            console.print(f"[red]Error:[/] {key}")
            raise typer.Exit(1)
        with console.status(f"[bold]Scanning library {key}…[/]"):
            err = plex_scan_library(pc, key)
        if err:
            console.print(f"[red]✗[/] {err}")
            raise typer.Exit(1)
        console.print(f"[green]✓[/] Scan queued for library id={key}")


@plex_app.command("analyze")
def plex_analyze_cmd(
    library: str | None = typer.Argument(
        None, help="Library name or ID to analyze (omit for all libraries)"
    ),
) -> None:
    """Trigger media analysis (thumbnails, chapter images) on one or all libraries."""
    cfg = _load()
    pc = _plex(cfg)

    if library is None:
        with console.status("[bold]Fetching libraries…[/]"):
            libs = plex_list_libraries(pc)
        if isinstance(libs, str):
            console.print(f"[red]Error:[/] {libs}")
            raise typer.Exit(1)
        for lib in libs:
            with console.status(f"[bold]Analyzing [cyan]{lib.title}[/]…[/]"):
                err = plex_analyze_library(pc, lib.key)
            if err:
                console.print(f"[red]✗[/] {lib.title}: {err}")
            else:
                console.print(f"[green]✓[/] Analysis queued for [bold]{lib.title}[/] (id={lib.key})")
    else:
        key = plex_section_key(pc, library)
        if isinstance(key, str):
            console.print(f"[red]Error:[/] {key}")
            raise typer.Exit(1)
        with console.status(f"[bold]Analyzing library {key}…[/]"):
            err = plex_analyze_library(pc, key)
        if err:
            console.print(f"[red]✗[/] {err}")
            raise typer.Exit(1)
        console.print(f"[green]✓[/] Analysis queued for library id={key}")


@plex_app.command("empty-trash")
def plex_empty_trash_cmd(
    library: str | None = typer.Argument(
        None, help="Library name or ID (omit for all libraries)"
    ),
) -> None:
    """Empty the Plex trash for one or all libraries."""
    cfg = _load()
    pc = _plex(cfg)

    if library is None:
        with console.status("[bold]Fetching libraries…[/]"):
            libs = plex_list_libraries(pc)
        if isinstance(libs, str):
            console.print(f"[red]Error:[/] {libs}")
            raise typer.Exit(1)
        for lib in libs:
            with console.status(f"[bold]Emptying trash for [cyan]{lib.title}[/]…[/]"):
                err = plex_empty_trash(pc, lib.key)
            if err:
                console.print(f"[red]✗[/] {lib.title}: {err}")
            else:
                console.print(f"[green]✓[/] Trash emptied for [bold]{lib.title}[/]")
    else:
        key = plex_section_key(pc, library)
        if isinstance(key, str):
            console.print(f"[red]Error:[/] {key}")
            raise typer.Exit(1)
        with console.status(f"[bold]Emptying trash for library {key}…[/]"):
            err = plex_empty_trash(pc, key)
        if err:
            console.print(f"[red]✗[/] {err}")
            raise typer.Exit(1)
        console.print(f"[green]✓[/] Trash emptied for library id={key}")


@plex_app.command("clean-bundles")
def plex_clean_bundles_cmd() -> None:
    """Clean up orphaned metadata bundles (server-wide)."""
    cfg = _load()
    with console.status("[bold]Cleaning Plex bundles…[/]"):
        err = plex_clean_bundles(_plex(cfg))
    if err:
        console.print(f"[red]✗[/] {err}")
        raise typer.Exit(1)
    console.print("[green]✓[/] Bundle clean queued")


@plex_app.command("sessions")
def plex_sessions_cmd() -> None:
    """Show active Plex streams."""
    cfg = _load()
    from lib.tautulli import get_activity as _tt_activity
    with console.status("[bold]Fetching active streams…[/]"):
        streams = _tt_activity(_tautulli(cfg))

    if not streams:
        console.print("[dim]No active streams.[/]")
        return

    total_bw = sum(s.bandwidth for s in streams)
    bw_str = f"  ·  {total_bw / 1000:.1f} Mbps" if total_bw else ""
    n = len(streams)
    console.rule(f"[bold]{n} active stream{'s' if n != 1 else ''}[/][dim]{bw_str}[/]")
    console.print()

    t = Table(box=box.SIMPLE, show_edge=False, pad_edge=False)
    t.add_column("Session",   style="dim",  no_wrap=True)
    t.add_column("User",      style="bold", no_wrap=True)
    t.add_column("State",     no_wrap=True)
    t.add_column("Title",     no_wrap=True)
    t.add_column("Progress",  justify="right", no_wrap=True)
    t.add_column("Quality",   no_wrap=True)
    t.add_column("Transcode", no_wrap=True)
    t.add_column("Player",    no_wrap=True)

    _state_styles = {"playing": "green", "paused": "yellow", "buffering": "cyan"}
    for s in streams:
        if s.media_type == "episode" and s.grandparent_title:
            ep_tag = f"S{s.season:02d}E{s.episode:02d}" if s.season else ""
            display_title = s.grandparent_title + (f" · {ep_tag}" if ep_tag else "")
        else:
            display_title = s.title + (f" ({s.year})" if s.year else "")
        state_style = _state_styles.get(s.state, "dim")
        t.add_row(
            s.session_key or "—",
            s.user,
            f"[{state_style}]{s.state}[/]",
            display_title,
            f"{s.progress_pct:.1f}%",
            s.quality_profile or "—",
            s.transcode_decision or "—",
            s.player or "—",
        )

    console.print(t)
    console.print()
    console.rule("[dim]terminate: atc plex terminate <session_key>  ·  history: atc plex history[/]")
    console.print()


@plex_app.command("stats")
def plex_stats_cmd() -> None:
    """Show Plex server stats: library scan times, running tasks, and butler schedule."""
    cfg = _load()
    pc = _plex(cfg)

    with console.status("[bold]Fetching Plex stats…[/]"):
        libs       = plex_list_libraries(pc)
        activities = plex_get_activities(pc)
        butler     = plex_get_butler_tasks(pc)

    # ── Running activities ────────────────────────────────────────────────────
    if activities:
        console.print(f"\n[bold]Running ({len(activities)})[/]")
        for a in activities:
            pct_str = f" [{a.progress}%]" if a.progress > 0 else ""
            sub_str = f"  [dim]{a.subtitle}[/]" if a.subtitle else ""
            console.print(f"  [cyan]⟳[/]  {a.title}{pct_str}{sub_str}")
    else:
        console.print("\n[dim]No activities running.[/]")

    # ── Library scan times ────────────────────────────────────────────────────
    console.print()
    if isinstance(libs, str):
        console.print(f"[red]Library error:[/] {libs}")
    else:
        t = Table(title="Libraries", box=box.SIMPLE, show_header=True, pad_edge=False)
        t.add_column("ID",      style="dim",   justify="right", width=4)
        t.add_column("Library", style="bold")
        t.add_column("Type",    style="dim")
        t.add_column("Items",   justify="right")
        t.add_column("Last Scan")
        t.add_column("Updated")
        for lib in libs:
            t.add_row(
                str(lib.key),
                lib.title,
                lib.lib_type,
                str(lib.count),
                lib.scanned_at or "[dim]—[/]",
                lib.updated_at or "[dim]—[/]",
            )
        console.print(t)

    # ── Butler scheduled tasks ────────────────────────────────────────────────
    console.print()
    if isinstance(butler, str):
        console.print(f"[red]Butler error:[/] {butler}")
    elif butler:
        t2 = Table(title="Scheduled Tasks", box=box.SIMPLE, show_header=True, pad_edge=False)
        t2.add_column("",        width=2)
        t2.add_column("Task",    style="dim")
        t2.add_column("Schedule")
        t2.add_column("Last Result")
        t2.add_column("Last Run")
        for task in butler:
            dot = "[green]●[/]" if task.enabled else "[dim]●[/]"
            if task.last_result == "Success":
                result_str = "[green]Success[/]"
            elif task.last_result == "Error":
                result_str = "[red]Error[/]"
            else:
                result_str = "[dim]—[/]"
            schedule = task.schedule or (f"every {task.interval}h" if task.interval else "—")
            last_run = task.last_run or "[dim]—[/]"
            t2.add_row(dot, task.title or task.name, schedule, result_str, last_run)
        console.print(t2)


# ── tautulli (blended into `atc plex`) ────────────────────────────────────────

from lib.tautulli import (
    get_history  as tautulli_get_history,
    terminate_session as tautulli_terminate_session,
)


@plex_app.command("history")
def tautulli_history_cmd(
    count:  int = typer.Option(20, "--count", "-n", help="Number of records to show"),
    user:   str = typer.Option("", "--user", "-u", help="Filter by username"),
    output: _Out = typer.Option(_Out.table, "-o", help="Output format"),
    json_flag: bool = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Show recent Plex play history."""
    if json_flag:
        output = _Out.json
    cfg = _load()
    with console.status("[bold]Fetching play history…[/]"):
        records = tautulli_get_history(_tautulli(cfg), length=count, user=user)

    if not records:
        console.print("[dim]No history found.[/]")
        return

    if output == _Out.json:
        console.print_json(_json.dumps([
            {
                "user": r.user, "title": r.title, "media_type": r.media_type,
                "show": r.grandparent_title, "year": r.year,
                "played_at": r.played_at, "duration_secs": r.duration_secs,
                "percent_complete": r.percent_complete,
                "player": r.player, "transcode": r.transcode_decision,
            }
            for r in records
        ]))
        return

    def _dur(secs: int) -> str:
        if secs <= 0:
            return "—"
        h, m = divmod(secs // 60, 60)
        return f"{h}h {m}m" if h else f"{m}m"

    t = Table(box=box.SIMPLE, show_edge=False, pad_edge=False)
    t.add_column("User",      style="bold", no_wrap=True)
    t.add_column("Played",    no_wrap=True)
    t.add_column("Title",     no_wrap=True)
    t.add_column("Type",      style="dim", no_wrap=True)
    t.add_column("Duration",  justify="right", no_wrap=True)
    t.add_column("%",         justify="right", no_wrap=True)
    t.add_column("Transcode", no_wrap=True, style="dim")

    for r in records:
        if r.media_type == "episode" and r.grandparent_title:
            display_title = f"{r.grandparent_title} · {r.title}"
        else:
            display_title = r.title + (f" ({r.year})" if r.year else "")
        pct_style = "green" if r.percent_complete >= 90 else "yellow" if r.percent_complete >= 50 else "dim"
        t.add_row(
            r.user,
            r.played_at,
            display_title,
            r.media_type or "—",
            _dur(r.duration_secs),
            f"[{pct_style}]{r.percent_complete}%[/]",
            r.transcode_decision or "—",
        )

    console.print(t)


@plex_app.command("terminate")
def tautulli_terminate_cmd(
    session_key: str = typer.Argument(..., help="Session key shown in 'atc plex sessions'"),
    message: str = typer.Option("", "--message", "-m", help="Message shown to the user"),
    yes: bool    = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Terminate an active Plex stream."""
    cfg = _load()
    tcfg = _tautulli(cfg)
    pc = _plex(cfg)
    if not yes:
        if not Confirm.ask(f"Terminate session [bold]{session_key}[/]?"):
            raise typer.Exit(0)
    with console.status(f"[bold]Terminating session {session_key}…[/]"):
        # Resolve the Plex session_id from current activity — Tautulli's own
        # session_key-only lookup often fails with "Missing session_id".
        from lib.tautulli import get_activity as _tt_activity
        session_id = next(
            (s.session_id for s in _tt_activity(tcfg) if s.session_key == session_key and s.session_id),
            "",
        )
        tautulli_error: str | None = None
        try:
            tautulli_terminate_session(tcfg, session_key=session_key, session_id=session_id, message=message)
        except Exception as e:
            tautulli_error = str(e)

        if tautulli_error:
            # Fall back to hitting the Plex API directly — Tautulli's terminate_session
            # depends on its own internal activity cache having a session_id recorded,
            # which isn't always the case even for a live, currently-playing session.
            sessions = plex_list_sessions(pc)
            plex_session_id = "" if isinstance(sessions, str) else next(
                (s.session_id for s in sessions if s.session_key == session_key and s.session_id),
                "",
            )
            if not plex_session_id:
                console.print(f"[red]✗[/] Failed: {tautulli_error}")
                if isinstance(sessions, str):
                    console.print(f"[dim]Plex fallback also failed: {sessions}[/]")
                else:
                    console.print(
                        "[dim]This session has no session_id in Plex or Tautulli — "
                        "some clients (often mobile apps on direct play) don't report one, "
                        "which makes it untargetable by Plex's terminate API.[/]"
                    )
                raise typer.Exit(1)
            err = plex_terminate_session(pc, plex_session_id, reason=message)
            if err:
                console.print(f"[red]✗[/] Failed: {tautulli_error} (Plex fallback also failed: {err})")
                raise typer.Exit(1)
    console.print(f"[green]✓[/] Session [bold]{session_key}[/] terminated")


# ── speedtest ─────────────────────────────────────────────────────────────────

@app.command("speedtest")
def speedtest_cmd(
    duration: int     = typer.Option(10,    "--duration",  "-d",  help="Seconds per phase (download + upload)"),
    parallel: int     = typer.Option(4,     "--parallel",  "-p",  help="Parallel download streams (upload uses half)"),
    ping_only: bool   = typer.Option(False, "--ping-only",        help="Measure latency only — skip download/upload"),
    ping_samples: int = typer.Option(10,    "--samples",   "-s",  help="Number of ping samples"),
    output: _Out      = typer.Option(_Out.table, "-o",            help="Output format: table or json"),
    json_flag: bool   = typer.Option(False, "-j", is_flag=True, hidden=True, help="JSON output (shorthand for -o json)"),
) -> None:
    """Run a speed test against your OpenSpeedTest server.\n\n[dim]Requires openspeedtest: section in config.yaml.[/]"""
    if json_flag:
        output = _Out.json
    cfg = _load()
    if cfg.openspeedtest is None:
        console.print("[red]No [bold]openspeedtest[/] section in config.yaml[/]")
        console.print("[dim]Add:[/]\n  openspeedtest:\n    host: <ip>\n    port: 3000")
        raise typer.Exit(1)
    asyncio.run(_speedtest_ui(cfg.openspeedtest, duration, parallel, ping_samples, ping_only, output))


async def _speedtest_ui(
    cfg,
    duration_s: int,
    parallel: int,
    ping_samples: int,
    ping_only: bool,
    output: _Out,
) -> None:
    from statistics import median as _median
    from rich.live import Live
    from rich.text import Text
    from lib.speedtest import ping_test, download_test, upload_test

    BAR_W   = 28
    SCALE   = 1000.0   # Mbps reference for bar fill (1 Gbps)

    # ── Visual helpers ────────────────────────────────────────────────────────

    def _bar(mbps: float, width: int = BAR_W) -> str:
        filled = round(min(mbps / SCALE, 1.0) * width)
        return "█" * filled + "░" * (width - filled)

    def _speed_color(mbps: float) -> str:
        if mbps >= 500: return "bold bright_green"
        if mbps >= 100: return "cyan"
        if mbps >= 25:  return "yellow"
        return "red"

    def _speed_label(mbps: float) -> tuple[str, str]:
        """Return (label, color)."""
        if mbps >= 900: return "Gigabit",   "bold bright_green"
        if mbps >= 500: return "Excellent",  "bright_green"
        if mbps >= 200: return "Fast",       "green"
        if mbps >= 100: return "Good",       "cyan"
        if mbps >= 25:  return "Basic",      "yellow"
        return             "Slow",       "red"

    def _ping_color(ms: float) -> str:
        if ms < 5:  return "bold bright_green"
        if ms < 20: return "green"
        if ms < 50: return "yellow"
        return "red"

    def _ping_label(ms: float) -> str:
        if ms < 5:  return "Excellent"
        if ms < 20: return "Good"
        if ms < 50: return "Fair"
        return "High"

    def _fmt_data(b: int) -> str:
        if b >= 1024 ** 3: return f"{b / 1024**3:.2f} GB"
        if b >= 1024 ** 2: return f"{b / 1024**2:.0f} MB"
        return f"{b / 1024:.0f} KB"

    # ── Header ────────────────────────────────────────────────────────────────

    if output != _Out.json:
        console.print()
        console.rule(f"[bold cyan]⚡  OpenSpeedTest  ·  {cfg.host}:{cfg.port}[/]")
        console.print()

    # ── Ping ──────────────────────────────────────────────────────────────────

    ping_samples_collected: list[float] = []

    if output != _Out.json:
        with Live(console=console, refresh_per_second=12, transient=True) as live:
            def _on_sample(_idx: int, rtt: float) -> None:
                ping_samples_collected.append(rtt)
                done    = "[green]●[/] " * len(ping_samples_collected)
                pending = "[dim]·[/] " * (ping_samples - len(ping_samples_collected))
                med_str = f"  [bold]{_median(ping_samples_collected):.1f}[/] ms" if ping_samples_collected else ""
                live.update(Text.from_markup(f"     Ping  {done}{pending}{med_str}"))

            ping_result = await ping_test(cfg, samples=ping_samples, on_sample=_on_sample)

        pc = _ping_color(ping_result.median_ms)
        pl = _ping_label(ping_result.median_ms)
        console.print(
            f"     Ping  [{pc}]{ping_result.median_ms:.1f} ms[/]"
            f"  [dim]±{ping_result.jitter_ms:.1f} ms jitter  ·  "
            f"min {ping_result.min_ms:.1f} ms  ·  {pl}[/]"
        )
        console.print()
    else:
        ping_result = await ping_test(cfg, samples=ping_samples)

    if ping_only:
        if output == _Out.json:
            console.print_json(_json.dumps({
                "server":     f"{cfg.host}:{cfg.port}",
                "ping_ms":    round(ping_result.median_ms, 2),
                "jitter_ms":  round(ping_result.jitter_ms, 2),
                "min_ms":     round(ping_result.min_ms, 2),
            }))
        else:
            console.rule()
            console.print()
        return

    # ── Download ──────────────────────────────────────────────────────────────

    dl_counter   = [0]
    dl_mbps_fin  = 0.0
    dl_bytes_fin = 0

    if output != _Out.json:
        dl_t0 = time.perf_counter()

        async def _monitor_dl(live: Live) -> None:
            while True:
                await asyncio.sleep(0.15)
                elapsed = max(time.perf_counter() - dl_t0, 0.001)
                mbps    = (dl_counter[0] * 8) / (elapsed * 1_000_000)
                color   = _speed_color(mbps)
                live.update(Text.from_markup(
                    f"   ↓  Download  [{color}]{_bar(mbps)}[/]"
                    f"  [{color}]{mbps:>7.1f} Mbps[/]"
                    f"  [dim]{_fmt_data(dl_counter[0])}[/]"
                ))

        with Live(console=console, refresh_per_second=8, transient=True) as live:
            live.update(Text.from_markup(
                f"   ↓  Download  [dim]{_bar(0)}[/]  [dim]  0.0 Mbps[/]"
            ))
            monitor = asyncio.create_task(_monitor_dl(live))
            dl_mbps_fin, dl_bytes_fin = await download_test(cfg, duration_s, parallel, dl_counter)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

        dc = _speed_color(dl_mbps_fin)
        dl_lbl, dl_lc = _speed_label(dl_mbps_fin)
        console.print(
            f"   ↓  Download  [{dc}]{_bar(dl_mbps_fin)}[/]"
            f"  [{dc}]{dl_mbps_fin:>7.1f} Mbps[/]"
            f"  [{dl_lc}]● {dl_lbl}[/]"
            f"  [dim]{_fmt_data(dl_bytes_fin)}[/]"
        )
    else:
        dl_mbps_fin, dl_bytes_fin = await download_test(cfg, duration_s, parallel, dl_counter)

    # ── Upload ────────────────────────────────────────────────────────────────

    ul_counter   = [0]
    ul_parallel  = max(1, parallel // 2)
    ul_mbps_fin  = 0.0
    ul_bytes_fin = 0

    if output != _Out.json:
        ul_t0 = time.perf_counter()

        async def _monitor_ul(live: Live) -> None:
            while True:
                await asyncio.sleep(0.15)
                elapsed = max(time.perf_counter() - ul_t0, 0.001)
                mbps    = (ul_counter[0] * 8) / (elapsed * 1_000_000)
                color   = _speed_color(mbps)
                live.update(Text.from_markup(
                    f"   ↑  Upload    [{color}]{_bar(mbps)}[/]"
                    f"  [{color}]{mbps:>7.1f} Mbps[/]"
                    f"  [dim]{_fmt_data(ul_counter[0])}[/]"
                ))

        with Live(console=console, refresh_per_second=8, transient=True) as live:
            live.update(Text.from_markup(
                f"   ↑  Upload    [dim]{_bar(0)}[/]  [dim]  0.0 Mbps[/]"
            ))
            monitor = asyncio.create_task(_monitor_ul(live))
            ul_mbps_fin, ul_bytes_fin = await upload_test(cfg, duration_s, ul_parallel, ul_counter)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

        uc = _speed_color(ul_mbps_fin)
        ul_lbl, ul_lc = _speed_label(ul_mbps_fin)
        console.print(
            f"   ↑  Upload    [{uc}]{_bar(ul_mbps_fin)}[/]"
            f"  [{uc}]{ul_mbps_fin:>7.1f} Mbps[/]"
            f"  [{ul_lc}]● {ul_lbl}[/]"
            f"  [dim]{_fmt_data(ul_bytes_fin)}[/]"
        )
    else:
        ul_mbps_fin, ul_bytes_fin = await upload_test(cfg, duration_s, ul_parallel, ul_counter)

    # ── Summary ───────────────────────────────────────────────────────────────

    if output == _Out.json:
        console.print_json(_json.dumps({
            "server":          f"{cfg.host}:{cfg.port}",
            "ping_ms":         round(ping_result.median_ms, 2),
            "jitter_ms":       round(ping_result.jitter_ms, 2),
            "min_ms":          round(ping_result.min_ms, 2),
            "download_mbps":   round(dl_mbps_fin, 2),
            "download_bytes":  dl_bytes_fin,
            "upload_mbps":     round(ul_mbps_fin, 2),
            "upload_bytes":    ul_bytes_fin,
            "duration_s":      duration_s,
            "parallel_dl":     parallel,
            "parallel_ul":     ul_parallel,
        }))
        return

    console.print()
    console.rule()
    console.print()

    t = Table(box=box.SIMPLE, show_header=False, pad_edge=False, show_edge=False)
    t.add_column(width=11, justify="right", style="dim")
    t.add_column(min_width=14)
    t.add_column()

    # Ping row
    pc  = _ping_color(ping_result.median_ms)
    pl  = _ping_label(ping_result.median_ms)
    t.add_row(
        "Ping",
        f"[{pc}]{ping_result.median_ms:.1f} ms[/]",
        f"[dim]±{ping_result.jitter_ms:.1f} ms jitter  ·  min {ping_result.min_ms:.1f} ms  ·  {pl}[/]",
    )
    t.add_row("", "", "")

    # Download row
    dc = _speed_color(dl_mbps_fin)
    dl_lbl, dl_lc = _speed_label(dl_mbps_fin)
    t.add_row(
        "Download",
        f"[{dc}]{dl_mbps_fin:.1f} Mbps[/]",
        f"[{dl_lc}]● {dl_lbl}[/]  [dim]{_fmt_data(dl_bytes_fin)}  ·  {parallel} streams[/]",
    )

    # Upload row
    uc = _speed_color(ul_mbps_fin)
    ul_lbl, ul_lc = _speed_label(ul_mbps_fin)
    t.add_row(
        "Upload",
        f"[{uc}]{ul_mbps_fin:.1f} Mbps[/]",
        f"[{ul_lc}]● {ul_lbl}[/]  [dim]{_fmt_data(ul_bytes_fin)}  ·  {ul_parallel} streams[/]",
    )

    t.add_row("", "", "")
    t.add_row(
        "Test",
        "",
        f"[dim]{duration_s}s per phase  ·  {cfg.host}:{cfg.port}[/]",
    )

    console.print(t)
    console.print()
    console.rule()
    console.print()

    if not ping_only:
        from lib.speedtest import pick_fact
        fact = pick_fact(ping_result.median_ms, dl_mbps_fin, ul_mbps_fin)
        console.print(f"  [bold yellow]💡[/]  [italic dim]{fact}[/]")
        console.print()


# ── versions ──────────────────────────────────────────────────────────────────

versions_app = typer.Typer(
    help="Docker image version tracking — n-2 supply-chain policy.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(versions_app, name="versions")


@versions_app.command("check")
def versions_check(
    image: str = typer.Argument(..., help="Image ref — e.g. 'n8nio/n8n', 'couchdb:3', 'docker.n8n.io/n8nio/n8n'"),
    n: int = typer.Option(2, "--lag", "-n", help="How many minor versions behind latest to recommend (default 2)"),
) -> None:
    """Show available semver tags and recommend the n-2 pin for an image."""
    from lib.registry import check_image, DockerHubCreds

    cfg = _load()
    dh_creds = (
        DockerHubCreds(cfg.docker_hub.username, cfg.docker_hub.token)
        if cfg.docker_hub else None
    )

    console.print(f"[dim]Querying registry for [bold]{image}[/bold]…[/dim]")

    info = check_image(image, docker_hub_creds=dh_creds)

    if info.fetch_error:
        console.print(f"[red]Registry error:[/] {info.fetch_error}")
        raise typer.Exit(1)

    if not info.semver_tags:
        console.print(f"[yellow]⚠[/]  No semver tags found for [bold]{image}[/bold].")
        console.print("    The image may use only non-semver tags (e.g. 'latest', 'stable', 'nightly').")
        raise typer.Exit(0)

    ref = info.ref
    full = f"{ref.full_name}:{ref.tag}"

    if info.is_floating:
        console.print(
            f"\n[yellow]⚠  Floating tag:[/] [bold]{full}[/bold] is not pinned to a specific version.\n"
            f"   Supply-chain risk: any push to this tag is auto-deployed by Watchtower.\n"
        )
    else:
        pos = info.current_position()
        pos_color = "green" if pos in ("n-2", "n-1") else ("yellow" if pos == "latest" else "dim")
        console.print(f"\n  Current:  [bold]{full}[/bold]  [[{pos_color}]{pos}[/{pos_color}]]\n")

    t = Table(title=f"Version ladder — {ref.full_name}", box=box.SIMPLE, show_header=True, header_style="bold")
    t.add_column("Position", style="dim", width=10)
    t.add_column("Tag", width=20)
    t.add_column("", width=28)

    latest = info.latest_tag
    if latest:
        t.add_row("latest (n)", latest, "[dim]newest available[/dim]")

    n1 = info.n_minus(1)
    if n1:
        t.add_row("n-1", n1, "")

    rec = info.n_minus(n)
    if rec:
        t.add_row(
            f"[green]n-{n}[/green]",
            f"[green bold]{rec}[/green bold]",
            "[green]← recommended pin[/green]",
        )
    else:
        console.print(f"[yellow]Not enough release history to identify n-{n}.[/yellow]")

    console.print(t)

    if rec:
        pinned = f"{ref.full_name}:{rec}"
        console.print(f"  Compose image pin:  [bold green]{pinned}[/bold green]")
        console.print(
            "  Add Watchtower label: [dim]com.centurylinklabs.watchtower.enable=false[/dim]\n"
        )


@versions_app.command("list")
def versions_list(
    n: int = typer.Option(2, "--lag", "-n", help="Minor version lag to recommend (default 2)"),
    floating_only: bool = typer.Option(False, "--floating", "-f", help="Show only containers with floating tags"),
) -> None:
    """List all Portainer-managed containers with their version status.

    Queries Docker Hub / registry for each unique image and shows whether
    each container is on latest, n-1, n-2, or a floating (unversioned) tag.
    """
    from lib.portainer import fetch_environments, fetch_containers
    from lib.registry import check_image, parse_image_ref, DockerHubCreds

    cfg = _load()
    dh_creds = (
        DockerHubCreds(cfg.docker_hub.username, cfg.docker_hub.token)
        if cfg.docker_hub else None
    )
    if not dh_creds:
        console.print(
            "[yellow]⚠[/]  No Docker Hub credentials configured — Docker Hub images will be rate-limited.\n"
            "   Add [bold]docker_hub:[/bold] (username + token) to config.yaml for reliable results.\n"
        )

    if not cfg.portainer:
        console.print("[red]Portainer not configured.[/] Add a [bold]portainer:[/] section to config.yaml.")
        raise typer.Exit(1)

    console.print("[dim]Fetching containers from Portainer…[/dim]")
    try:
        envs = fetch_environments(cfg.portainer)
        all_containers = []
        for env in envs:
            all_containers.extend(fetch_containers(cfg.portainer, env.id, env.name, all_containers=False))
    except Exception as e:
        console.print(f"[red]Portainer error:[/] {e}")
        raise typer.Exit(1)

    if not all_containers:
        console.print("[dim]No running containers found.[/dim]")
        raise typer.Exit(0)

    # Deduplicate images — query each unique image ref once
    unique_images: dict[str, str] = {}  # normalised image string → first container's raw image
    for c in all_containers:
        img = c.image.split("@")[0]  # strip digest suffix if present
        ref = parse_image_ref(img)
        key = ref.full_name  # registry+namespace+image without tag
        if key not in unique_images:
            unique_images[key] = img

    console.print(f"[dim]Checking {len(unique_images)} unique image(s) against registries…[/dim]")

    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    version_cache: dict[str, object] = {}
    lock = threading.Lock()
    done = 0

    def _check(key: str, img: str):
        result = check_image(img, docker_hub_creds=dh_creds)
        nonlocal done
        with lock:
            done += 1
            console.print(f"[dim]  [{done}/{len(unique_images)}] {key}[/dim]")
        return key, result

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_check, k, v): k for k, v in unique_images.items()}
        for fut in as_completed(futures):
            key, result = fut.result()
            version_cache[key] = result

    console.print()

    t = Table(box=box.SIMPLE, show_header=True, header_style="bold")
    t.add_column("Container", min_width=22)
    t.add_column("Image", min_width=28)
    t.add_column("Tag", min_width=14)
    t.add_column("Status", min_width=10)
    t.add_column(f"n-{n} pin", min_width=14)

    shown = 0
    for c in sorted(all_containers, key=lambda x: x.name):
        img = c.image.split("@")[0]
        ref = parse_image_ref(img)
        key = ref.full_name
        info = version_cache.get(key)

        if info is None:
            continue

        is_float = info.is_floating  # type: ignore[union-attr]
        if floating_only and not is_float:
            continue

        pos = info.current_position()  # type: ignore[union-attr]
        rec = info.n_minus(n)          # type: ignore[union-attr]

        if is_float:
            status = "[red]floating[/red]"
        elif pos == "latest":
            status = "[yellow]latest[/yellow]"
        elif pos == f"n-{n}":
            status = f"[green]n-{n}[/green]"
        elif pos.startswith("n-"):
            status = f"[dim]{pos}[/dim]"
        else:
            status = f"[dim]{pos}[/dim]"

        fetch_err = getattr(info, "fetch_error", "")
        if fetch_err:
            status = "[dim]registry err[/dim]"
            rec = None

        pin_str = f":{rec}" if rec else "[dim]—[/dim]"
        t.add_row(c.name, ref.full_name, ref.tag, status, pin_str)
        shown += 1

    if shown == 0:
        console.print("[dim]No containers match the filter.[/dim]")
    else:
        console.print(t)
        console.print(
            f"[dim]Legend: [red]floating[/red]=unversioned tag  "
            f"[yellow]latest[/yellow]=on latest semver  "
            f"[green]n-{n}[/green]=at recommended lag  "
            f"[dim]n-X[/dim]=behind by X minor versions[/dim]"
        )


# ── radar ─────────────────────────────────────────────────────────────────────

@app.command("radar")
def launch_tui() -> None:
    """Launch the interactive TUI dashboard."""
    cfg = _load()
    from main import HomelabApp
    HomelabApp(cfg).run()


# ── quick (ad hoc file/page hosting) ────────────────────────────────────────
# Optional standing stack ("quick") that serves static files/pages from a
# Portainer-managed container, fronted by your own domain + NPM/cert.
# `atc quick publish` tars a local file/dir and PUTs it into the running
# container via the Docker Engine API (proxied through Portainer) — no SSH
# needed for routine use. https://<your quick domain>/directory is a
# built-in web UI to browse and delete published pages.
#
# All of domain/image/fallback_ip are site-specific — set them under
# `quick:` in your config.yaml (see config.yaml.example). The server itself
# (stdlib-only Python, no deps) is not part of this repo; bring your own
# static-file server image.

QUICK_STACK_NAME = "quick"
QUICK_SERVE_ROOT = "/data"

quick_app = typer.Typer(
    help="Publish quick throwaway files/pages via your configured 'quick' stack",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(quick_app, name="quick")


def _require_quick(cfg) -> "QuickConfig":  # noqa: F821
    if not cfg.quick.domain or not cfg.quick.image:
        console.print(
            "[red]✗[/] 'quick' is not configured — set quick.domain and quick.image "
            "in config.yaml (see config.yaml.example)."
        )
        raise typer.Exit(1)
    return cfg.quick


def _quick_compose(image: str) -> str:
    return (
        "services:\n"
        "  quick:\n"
        f"    image: {image}\n"
        "    restart: unless-stopped\n"
        "    networks:\n"
        "      - npm_network\n"
        "    volumes:\n"
        f"      - quick_data:{QUICK_SERVE_ROOT}\n"
        "networks:\n"
        "  npm_network:\n"
        "    external: true\n"
        "volumes:\n"
        "  quick_data:\n"
    )


@quick_app.command("bootstrap")
def quick_bootstrap(
    target: str = typer.Option("docker-1", "--target", help="Portainer environment name/substring"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be created without doing it"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Set up (or upgrade) the 'quick' stack, Pi-hole A record, and NPM proxy host.

    Safe to re-run — each step checks for an existing resource first, and the
    stack itself is always redeployed with the current compose content, which
    always pulls the configured quick.image (via the same update_stack
    env-preserving safety path 'atc docker compose up' uses).
    """
    cfg = _load()
    quick_cfg = _require_quick(cfg)
    pt_cfg = _require_portainer(cfg)
    npm_cfg = _npm_cfg(cfg)
    primary_pihole = _pihole_primary(cfg)

    from lib.portainer import (
        fetch_environments, fetch_stacks,
        create_stack, update_stack,
    )

    with console.status("[bold]Resolving target environment…[/]"):
        envs = [e for e in fetch_environments(pt_cfg) if e.status == 1]
        env = _resolve_single_env(envs, target)

    stacks = fetch_stacks(pt_cfg, envs)
    existing_stack = next((s for s in stacks if s.env_id == env.id and s.name == QUICK_STACK_NAME), None)

    with console.status(f"[bold]Checking DNS on {primary_pihole.name}…[/]"):
        dns_records = asyncio.run(list_custom_dns(primary_pihole))
    existing_dns = next((d for d in dns_records if d.get("domain") == quick_cfg.domain), None)
    existing_npm = npm_find_proxy_host(npm_cfg, quick_cfg.domain)

    # Target host's known LAN IP — reuse whatever its other DNS entries
    # already point at, falling back to quick.fallback_ip if configured.
    target_ip = next(
        (d["ip"] for d in dns_records if target in d.get("domain", "") or d.get("ip") == quick_cfg.fallback_ip),
        quick_cfg.fallback_ip,
    )
    if not target_ip:
        console.print(
            "[red]✗[/] Could not determine the target host's LAN IP and no quick.fallback_ip is "
            "configured — set one in config.yaml."
        )
        raise typer.Exit(1)

    console.print(f"[bold]Plan for '{QUICK_STACK_NAME}' on {env.name}:[/]")
    console.print(f"  1. Stack '{QUICK_STACK_NAME}' ({quick_cfg.image} + named volume) — "
                   f"{'[green]update[/]' if existing_stack else '[green]create[/]'}")
    console.print(f"  2. Pi-hole A record {quick_cfg.domain} → {target_ip} — "
                   f"{'[dim]already exists, skip[/]' if existing_dns else '[green]create[/]'}")
    console.print(f"  3. NPM proxy host {quick_cfg.domain} → quick:80 "
                   f"(cert #{quick_cfg.cert_id or '—'}, ssl-forced) — "
                   f"{'[dim]already exists, skip[/]' if existing_npm else '[green]create[/]'}")

    if dry_run:
        return
    if not yes and not Confirm.ask("Proceed?"):
        raise typer.Exit(0)

    if not existing_stack:
        with console.status("[bold]Creating 'quick' stack…[/]"):
            stack_id = create_stack(pt_cfg, env.id, QUICK_STACK_NAME, _quick_compose(quick_cfg.image))
        console.print(f"[green]✓[/] Created stack #{stack_id}")
    else:
        with console.status("[bold]Updating 'quick' stack…[/]"):
            update_stack(pt_cfg, existing_stack.id, env.id, _quick_compose(quick_cfg.image), env_vars=None, pull_image=True)
        console.print(f"[green]✓[/] Updated stack (#{existing_stack.id})")

    if not existing_dns:
        with console.status("[bold]Adding Pi-hole record…[/]"):
            ok, err = asyncio.run(add_custom_dns(primary_pihole, quick_cfg.domain, target_ip))
        if ok:
            console.print(f"[green]✓[/] Added Pi-hole record {quick_cfg.domain} → {target_ip}")
        else:
            console.print(f"[red]✗[/] Failed to add Pi-hole record — {err}")
            raise typer.Exit(1)
    else:
        console.print(f"[dim]✓ Pi-hole record already exists ({existing_dns.get('ip')})[/]")

    if not existing_npm:
        npm_create_proxy_host(
            npm_cfg, quick_cfg.domain, "quick", 80,
            forward_scheme="http", block_exploits=True, allow_websocket_upgrade=False,
            certificate_id=quick_cfg.cert_id, ssl_forced=bool(quick_cfg.cert_id),
        )
        console.print(f"[green]✓[/] Created NPM proxy host for {quick_cfg.domain}")
    else:
        console.print(f"[dim]✓ NPM proxy host already exists (#{existing_npm.id})[/]")

    console.print(
        f"\n[bold green]Ready.[/] Publish with: [cyan]atc quick publish <file_or_dir>[/]\n"
        f"Browse/delete at: [cyan]https://{quick_cfg.domain}/directory[/]"
    )


_QUICK_RESERVED_SLUGS = {"directory"}


@quick_app.command("publish")
def quick_publish(
    path: Path = typer.Argument(..., exists=True, help="Local file or directory to publish"),
    name: str | None = typer.Option(None, "--name", help="Subpath under the site root (default: filename stem)"),
    target: str = typer.Option("docker-1", "--target", help="Portainer environment name/substring"),
) -> None:
    """Upload a file or directory into the 'quick' stack and print its live URL.

    Run 'atc quick bootstrap' once first if the stack doesn't exist yet.
    """
    import io
    import tarfile

    cfg = _load()
    quick_cfg = _require_quick(cfg)
    pt_cfg = _require_portainer(cfg)

    from lib.portainer import fetch_environments, fetch_containers, upload_to_container

    slug = name or path.stem.replace(" ", "-").lower()
    if slug.lstrip(".").lower() in _QUICK_RESERVED_SLUGS or slug.startswith("."):
        console.print(
            f"[red]❌  '{slug}' is reserved (used by the directory/admin UI) — pick a different --name.[/]"
        )
        raise typer.Exit(1)

    with console.status("[bold]Finding the 'quick' container…[/]"):
        envs = [e for e in fetch_environments(pt_cfg) if e.status == 1]
        env = _resolve_single_env(envs, target)
        containers = fetch_containers(pt_cfg, env.id, env.name, all_containers=False)
        quick_container = next(
            (c for c in containers if c.name.startswith(QUICK_STACK_NAME)), None,
        )
    if not quick_container:
        console.print(
            f"[red]❌  No running '{QUICK_STACK_NAME}' container on {env.name}. "
            f"Run [cyan]atc quick bootstrap[/] first.[/]"
        )
        raise typer.Exit(1)

    # Build a tar stream rooted such that extracting into QUICK_SERVE_ROOT
    # places files at QUICK_SERVE_ROOT/<slug>/... (single file) or
    # QUICK_SERVE_ROOT/<slug> (single file at top, named to serve directly).
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if path.is_file():
            tar.add(path, arcname=f"{slug}/index.html" if path.suffix == ".html" else f"{slug}/{path.name}")
        else:
            tar.add(path, arcname=slug)

    with console.status(f"[bold]Uploading {path.name} as '{slug}'…[/]"):
        upload_to_container(pt_cfg, env.id, quick_container.id, buf.getvalue(), QUICK_SERVE_ROOT)

    if path.is_file() and path.suffix == ".html":
        url = f"https://{quick_cfg.domain}/{slug}/"
    elif path.is_file():
        url = f"https://{quick_cfg.domain}/{slug}/{path.name}"
    else:
        url = f"https://{quick_cfg.domain}/{slug}/"

    console.print(f"[green]✓[/] Published. [bold cyan]{url}[/]")
    console.print(f"[dim]Manage/delete published pages at https://{quick_cfg.domain}/directory[/]")


@quick_app.command("list")
def quick_list() -> None:
    """List what's currently published (fetches the live /directory page)."""
    import re
    import httpx as _httpx

    cfg = _load()
    quick_cfg = _require_quick(cfg)

    try:
        with _httpx.Client(verify=False, timeout=10) as client:
            r = client.get(f"https://{quick_cfg.domain}/directory")
        r.raise_for_status()
    except Exception as e:
        console.print(f"[red]❌  Could not reach https://{quick_cfg.domain}/directory — {e}[/]")
        raise typer.Exit(1)

    # The quick-site server's directory page has shipped two different HTML
    # shapes over time (old: <input value="slug">, new: card div with
    # data-entry="slug") — match both so this doesn't break again on the
    # next redesign, and de-dupe while preserving first-seen order.
    names = list(dict.fromkeys(
        re.findall(r'data-entry="([^"]+)"', r.text) + re.findall(r'value="([^"]+)"', r.text)
    ))
    if not names:
        console.print(f"[dim]Nothing published — https://{quick_cfg.domain}/directory is empty.[/]")
        return

    t = Table(box=box.SIMPLE, show_header=True, pad_edge=False)
    t.add_column("Slug", style="bold")
    t.add_column("URL")
    for name in names:
        t.add_row(name, f"https://{quick_cfg.domain}/{name}/")
    console.print(t)
    console.print(f"\n[dim]Manage/delete at https://{quick_cfg.domain}/directory[/]")

