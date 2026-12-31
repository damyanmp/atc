"""Beszel 0.22 data in acars: inodes, updates, containers, systemd, SMART/RAID, ZFS."""
import asyncio

import httpx
import pytest

import lib.beszel as beszel
from cli import _acars_beszel_findings, _acars_next
from config import BeszelConfig
from lib.beszel import (
    BeszelContainerIssue,
    BeszelDiskIssue,
    BeszelHealth,
    BeszelServiceIssue,
    is_crashed_status,
    parse_containers,
    parse_pools,
    parse_services,
    parse_smart,
    parse_system,
)

LIMITS = (85, 95, 85, 95, 85, 95, 85, 95)   # cpu, mem, disk, inode warn/crit
NOW = 1_800_000_000


def sysrec(sid="s1", name="host-1", status="up", **info):
    return {"id": sid, "name": name, "host": "10.0.0.5", "status": status, "info": {"cpu": 1, **info}}


def findings(health):
    return [(f["severity"], f["text"]) for f in _acars_beszel_findings(health, *LIMITS, now=NOW)]


# ── parsing ──────────────────────────────────────────────────────────────────

def test_parse_system_022_fields():
    s = parse_system(sysrec(pu=[12, 3, 2], ip=91.5, ls=NOW - 60, v="0.22.0"))
    assert (s.id, s.pending_updates, s.security_updates, s.inode_percent) == ("s1", 12, 3, 91.5)
    assert (s.last_seen, s.agent_version) == (NOW - 60, "0.22.0")


def test_parse_system_older_agent_is_unknown_not_zero():
    s = parse_system(sysrec(v="0.21.1"))
    assert s.pending_updates is None and s.security_updates is None
    assert s.inode_percent is None and s.last_seen is None


def test_parse_system_security_unknown():
    s = parse_system(sysrec(pu=[4]))
    assert (s.pending_updates, s.security_updates) == (4, None)


@pytest.mark.parametrize("status,crashed", [
    ("Exited (1) 2 hours ago", True),
    ("Exited (137) 1 minute ago", True),
    ("Exited (0) 1 day ago", False),
    ("Exited (143) 1 day ago", False),
    ("Restarting (1) 5 seconds ago", True),
    ("Dead", True),
    ("Up 4 hours (healthy)", False),
    ("", False),
])
def test_is_crashed_status(status, crashed):
    assert is_crashed_status(status) is crashed


def test_parse_containers():
    out = parse_containers([
        {"system": "s1", "name": "web", "stack": "app", "status": "Up 2 hours (unhealthy)", "health": 3},
        {"system": "s1", "name": "job", "stack": "", "status": "Exited (2) 1 hour ago", "health": 0},
        {"system": "s1", "name": "old", "status": "Exited (0) 1 day ago", "health": 0},
    ])
    assert [(c.name, c.crashed) for c in out] == [("web", False), ("job", True)]


def test_parse_services():
    out = parse_services([
        {"system": "s1", "name": "nginx.service", "state": 2},
        {"system": "s1", "name": "backup.timer", "state": 1},
        {"system": "s1", "name": "dmesg", "state": 1},          # oneshot, normal
        {"system": "s1", "name": "cron.service", "state": 0},
    ])
    assert [(u.name, u.state) for u in out] == [("nginx.service", "failed"), ("backup.timer", "inactive")]


def test_parse_smart_incl_mdraid_resync():
    out = parse_smart([
        {"system": "s1", "name": "sda", "model": "Disk X", "state": "FAILED"},
        {"system": "s1", "name": "md2", "model": "Linux MD RAID (raid1)", "state": "WARNING",
         "attributes": [{"n": "SyncAction", "rv": 0, "rs": "recover"}]},
        {"system": "s1", "name": "sdb", "state": "PASSED"},
        {"system": "s1", "name": "sdc", "state": "UNKNOWN"},
    ])
    assert [(d.name, d.severity, d.detail) for d in out] == [
        ("sda", "CRIT", "Disk X FAILED"),
        ("md2", "WARN", "Linux MD RAID (raid1) WARNING (recover)"),
    ]


def test_parse_pools():
    out = parse_pools([
        {"system": "s1", "name": "ok", "health": "ONLINE", "scrub": None, "vdevs": [{"name": "d", "state": "ONLINE"}]},
        {"system": "s1", "name": "tank", "health": "DEGRADED",
         "scrub": {"state": "FINISHED", "errors": 2},
         "vdevs": [{"name": "d1", "readErrs": 1, "checksumErrs": 3}]},
    ])
    assert [(d.name, d.severity, d.detail) for d in out] == [
        ("tank", "CRIT", "pool DEGRADED"),
        ("tank", "WARN", "scrub found 2 error(s)"),
        ("tank", "WARN", "4 vdev read/write/checksum error(s)"),
    ]


# ── acars findings ───────────────────────────────────────────────────────────

def test_findings_inodes_and_updates():
    h = BeszelHealth(systems=[
        parse_system(sysrec("s1", "a", ip=96, pu=[5, 2])),
        parse_system(sysrec("s2", "b", ip=86, pu=[3, 0])),
        parse_system(sysrec("s3", "c", pu=[0, 0])),
    ])
    assert findings(h) == [
        ("CRIT", "a — Inodes 96%"),
        ("WARN", "a — 2 security update(s) pending (5 total)"),
        ("WARN", "b — Inodes 86%"),
        ("INFO", "b — 3 package update(s) pending"),
    ]


def test_findings_down_says_last_seen_and_hides_stale_items():
    h = BeszelHealth(
        systems=[parse_system(sysrec("s1", "a", status="down", ls=NOW - 7200, ip=99)),
                 parse_system(sysrec("s2", "p", status="paused"))],
        containers=[BeszelContainerIssue("s1", "web", "", "Exited (1)", True)],
        services=[BeszelServiceIssue("s2", "x.service", "failed")],
    )
    assert findings(h) == [("CRIT", "a — down, last seen 2h ago")]


def test_findings_items():
    h = BeszelHealth(
        systems=[parse_system(sysrec("s1", "a"))],
        containers=[BeszelContainerIssue("s1", "web", "app", "Up (unhealthy)", False),
                    BeszelContainerIssue("s1", "job", "", "Exited (2) 1h ago", True)],
        services=[BeszelServiceIssue("s1", "nginx.service", "failed"),
                  BeszelServiceIssue("s1", "backup.timer", "inactive")],
        disks=[BeszelDiskIssue("s1", "pool", "tank", "pool DEGRADED", "CRIT")],
    )
    assert findings(h) == [
        ("WARN", "a — container app/web unhealthy (Up (unhealthy))"),
        ("CRIT", "a — container job crashed (Exited (2) 1h ago)"),
        ("WARN", "a — service nginx.service failed"),
        ("WARN", "a — timer backup.timer inactive (won't fire)"),
        ("CRIT", "a — pool tank: pool DEGRADED"),
    ]


def test_findings_unreadable_collection():
    h = BeszelHealth(systems=[parse_system(sysrec())],
                     unreadable={"zfs_pools": "Client error '404 Not Found'", "containers": "timeout"})
    assert findings(h) == [("INFO", "beszel — couldn't read containers: timeout")]


def test_next_commands():
    assert _acars_next("Beszel", "a — container app/web unhealthy (Up)") == "atc docker logs web"
    assert _acars_next("Beszel", "a — container job crashed (Exited (2))") == "atc docker logs job"
    assert _acars_next("Beszel", "a — 2 security update(s) pending (5 total)") == "atc update hosts"
    assert _acars_next("Beszel", "a — Inodes 96%") == "atc get a"
    assert _acars_next("Beszel", "a — pool tank: pool DEGRADED") == "atc get a"
    assert _acars_next("Beszel", "a — service nginx.service failed") == "atc logs -H a --since 1h"
    assert _acars_next("Beszel", "beszel — couldn't read containers: timeout") == ""


# ── fetch_health against a mock hub ──────────────────────────────────────────

def _install_hub(monkeypatch, routes, seen):
    real = httpx.AsyncClient

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.url.params.get("filter")))
        for suffix, resp in routes.items():
            if req.url.path.endswith(suffix):
                return resp() if callable(resp) else resp
        return httpx.Response(404)

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


def test_fetch_health_reads_everything(monkeypatch):
    seen: list = []
    _install_hub(monkeypatch, {
        "/systems/records": httpx.Response(200, json={"items": [sysrec(pu=[1, 1])]}),
        "/system_stats/records": httpx.Response(200, json={"items": []}),
        "/containers/records": httpx.Response(200, json={"items": [
            {"system": "s1", "name": "web", "status": "Up (unhealthy)", "health": 3}]}),
        "/systemd_services/records": httpx.Response(200, json={"items": [
            {"system": "s1", "name": "nginx.service", "state": 2}]}),
        "/smart_devices/records": httpx.Response(200, json={"items": []}),
        "/zfs_pools/records": httpx.Response(200, json={"items": [
            {"system": "s1", "name": "tank", "health": "FAULTED"}]}),
    }, seen)
    h = asyncio.run(beszel.fetch_health(BeszelConfig(host="beszel.test", api_key="k")))
    assert [c.name for c in h.containers] == ["web"]
    assert [u.name for u in h.services] == ["nginx.service"]
    assert [d.detail for d in h.disks] == ["pool FAULTED"]
    assert h.unreadable == {}
    filters = dict(seen)
    assert "health=3" in filters["/api/collections/containers/records"]
    assert "state=2" in filters["/api/collections/systemd_services/records"]


def test_fetch_health_old_hub_404s_are_not_fatal(monkeypatch):
    _install_hub(monkeypatch, {
        "/systems/records": httpx.Response(200, json={"items": [sysrec()]}),
        "/system_stats/records": httpx.Response(200, json={"items": []}),
    }, [])
    h = asyncio.run(beszel.fetch_health(BeszelConfig(host="beszel.test", api_key="k")))
    assert set(h.unreadable) == {"containers", "systemd_services", "smart_devices", "zfs_pools"}
    assert findings(h) == []


def test_fetch_health_empty_hub_raises(monkeypatch):
    _install_hub(monkeypatch, {"/systems/records": httpx.Response(200, json={"items": []})}, [])
    with pytest.raises(RuntimeError, match="0 systems"):
        asyncio.run(beszel.fetch_health(BeszelConfig(host="beszel.test", api_key="k")))
