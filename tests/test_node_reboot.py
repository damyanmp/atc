"""Tests for lib/node_reboot.py: rolling Proxmox node reboots."""
from __future__ import annotations

import pytest

from lib.node_reboot import (
    RebootError, RebootPlan, api_host_for, apply_edit, fmt_secs, resolve_order,
    run_rolling_reboot, split_order, wait_for_boot,
)

NODES = ["pve3", "pve2", "pve1"]


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class FakeCluster:
    """Simulates nodes that go down on reboot, come back after `boot_s`,
    and start their guests `guest_delay_s` after that."""

    def __init__(self, clock: Clock, boot_s=60, guest_delay_s=30, never_back=(), stuck_guests=()):
        self.clock = clock
        self.boot_s = boot_s
        self.guest_delay_s = guest_delay_s
        self.never_back = set(never_back)
        self.stuck = set(stuck_guests)
        self.booted_at = {n: -100_000.0 for n in NODES}
        self.down_until: dict[str, float] = {}
        self.guests = {"pve3": {200: "agent-vm"}, "pve2": {100: "docker-1", 108: "ha-vm"},
                       "pve1": {300: "pihole", 301: "docker-2"}}
        self.reboots: list[tuple[str, float]] = []
        self.quorum = True

    def _up(self, n):
        if n in self.never_back and n in self.down_until:
            return False
        return self.clock.t >= self.down_until.get(n, -1)

    # NodeApi
    def quorate(self):
        return self.quorum

    def online_nodes(self):
        return {n for n in NODES if self._up(n)}

    def node_uptime(self, node):
        if not self._up(node):
            return None
        return int(self.clock.t - self.booted_at[node])

    def running_guests(self, node):
        if not self._up(node) or self.clock.t < self.booted_at[node] + self.guest_delay_s:
            return {}
        guests = self.guests[node]
        if any(n == node for n, _ in self.reboots):
            guests = {v: n for v, n in guests.items() if n not in self.stuck}
        return dict(guests)

    def reboot(self, node):
        self.reboots.append((node, self.clock.t))
        self.down_until[node] = self.clock.t + 5 + self.boot_s
        self.booted_at[node] = self.clock.t + 5 + self.boot_s


def run(fc, clock, plan):
    return run_rolling_reboot(plan, NODES, lambda n: fc, now=clock.now, sleep=clock.sleep)


def test_resolve_order_keeps_user_order_and_matches_substrings():
    assert resolve_order(["PVE1", "ve2", "pve3"], NODES, set(NODES)) == ["pve1", "pve2", "pve3"]


@pytest.mark.parametrize("req,msg", [
    (["nope"], "unknown"),
    (["pve1", "pve1"], "twice"),
    ([], "no nodes"),
])
def test_resolve_order_rejects(req, msg):
    with pytest.raises(RebootError, match=msg):
        resolve_order(req, NODES, set(NODES))


def test_resolve_order_rejects_ambiguous_and_offline():
    with pytest.raises(RebootError, match="ambiguous"):
        resolve_order(["pve"], NODES, set(NODES))
    with pytest.raises(RebootError, match="offline"):
        resolve_order(["pve2"], NODES, {"pve3", "pve1"})


def test_split_order_accepts_commas_and_spaces():
    assert split_order(["pve1,pve2", "pve3"]) == ["pve1", "pve2", "pve3"]
    assert split_order(["pve1, pve2 ,pve3"]) == ["pve1", "pve2", "pve3"]


def test_api_host_never_the_target():
    pat = "pve-{name}.example".format
    nh = lambda n: pat(name=n)  # noqa: E731
    assert api_host_for("pve3", NODES, "pve-pve3.example", nh) == "pve-pve2.example"
    assert api_host_for("pve2", NODES, "pve-pve3.example", nh) == "pve-pve3.example"
    with pytest.raises(RebootError):
        api_host_for("pve3", ["pve3"], "pve-pve3.example", nh)


def test_fmt_secs():
    assert fmt_secs(45) == "45s"
    assert fmt_secs(600) == "10m"
    assert fmt_secs(125) == "2m05s"
    assert fmt_secs(3900) == "1h05m"


def test_rolling_reboot_is_sequential_with_settle_wait():
    clock = Clock()
    fc = FakeCluster(clock)
    plan = RebootPlan(["pve1", "pve2", "pve3"], settle_s=600, poll_s=15)
    res = run(fc, clock, plan)
    assert [r.ok for r in res] == [True, True, True]
    assert [n for n, _ in fc.reboots] == ["pve1", "pve2", "pve3"]
    # each next reboot starts only after: boot (~65s) + guests (~30s) + 600s settle
    t = [ts for _, ts in fc.reboots]
    for a, b in zip(t, t[1:], strict=False):
        assert b - a >= 65 + 30 + 600
    # no settle after the last node
    assert clock.t - t[-1] < 65 + 30 + 600


def test_boot_timeout_stops_rollout_and_skips_rest():
    clock = Clock()
    fc = FakeCluster(clock, never_back={"pve2"})
    res = run(fc, clock, RebootPlan(["pve1", "pve2", "pve3"], settle_s=60, boot_timeout_s=300))
    assert [(r.node, r.stage) for r in res] == [("pve1", "done"), ("pve2", "boot"), ("pve3", "skipped")]
    assert [n for n, _ in fc.reboots] == ["pve1", "pve2"]


def test_missing_guest_stops_rollout():
    clock = Clock()
    fc = FakeCluster(clock, stuck_guests={"ha-vm"})
    res = run(fc, clock, RebootPlan(["pve2", "pve1"], settle_s=0, guest_timeout_s=120))
    assert res[0].stage == "guests" and res[0].missing_guests == ["ha-vm"]
    assert res[1].stage == "skipped"
    assert [n for n, _ in fc.reboots] == ["pve2"]


def test_preflight_refuses_without_quorum():
    clock = Clock()
    fc = FakeCluster(clock)
    fc.quorum = False
    res = run(fc, clock, RebootPlan(["pve1"]))
    assert res[0].stage == "preflight" and "quorate" in res[0].detail
    assert fc.reboots == []


def test_preflight_refuses_when_another_node_is_down():
    clock = Clock()
    fc = FakeCluster(clock, never_back={"pve3"})
    fc.down_until["pve3"] = 1e12
    res = run(fc, clock, RebootPlan(["pve1"]))
    assert res[0].stage == "preflight" and "pve3" in res[0].detail
    assert fc.reboots == []


def test_wait_for_boot_ignores_old_uptime_before_node_goes_down():
    clock = Clock()

    class Slow:
        # still reports old uptime for 40s, then unreachable, then fresh uptime
        def node_uptime(self, node):
            if clock.t < 40:
                return 99_999
            if clock.t < 120:
                return None
            return int(clock.t - 120)

    assert wait_for_boot(Slow(), "x", 0.0, 600, 15, clock.now, clock.sleep) is not None
    assert clock.t >= 120


# ── plan editing ─────────────────────────────────────────────────────────────

ORDER = ["pve1", "pve2", "pve3"]
ALL = set(NODES)


@pytest.mark.parametrize("text,want", [
    ("", ORDER),
    ("3 1 2", ["pve3", "pve1", "pve2"]),
    ("3,1", ["pve3", "pve1"]),
    ("pve2 pve1 pve3", ["pve2", "pve1", "pve3"]),
    ("up 3", ["pve1", "pve3", "pve2"]),
    ("down 1", ["pve2", "pve1", "pve3"]),
    ("up 1", ORDER),
    ("mv 3 1", ["pve3", "pve1", "pve2"]),
    ("rm 2", ["pve1", "pve3"]),
])
def test_apply_edit(text, want):
    assert apply_edit(ORDER, text, NODES, ALL) == want


def test_apply_edit_add_and_errors():
    assert apply_edit(["pve1"], "add pve3", NODES, ALL) == ["pve1", "pve3"]
    for bad in ("9", "1 1", "mv 1 7", "nope", "add pve1"):
        with pytest.raises(RebootError):
            apply_edit(ORDER, bad, NODES, ALL)
    with pytest.raises(RebootError, match="last node"):
        apply_edit(["pve1"], "rm 1", NODES, ALL)


# ── between-node hook ────────────────────────────────────────────────────────

def test_before_next_called_between_nodes_only():
    clock = Clock()
    fc = FakeCluster(clock)
    calls = []

    def hook(done, remaining):
        calls.append((done, remaining))
        return remaining

    run_rolling_reboot(RebootPlan(ORDER, settle_s=60), NODES, lambda n: fc,
                       now=clock.now, sleep=clock.sleep, before_next=hook)
    assert calls == [("pve1", ["pve2", "pve3"]), ("pve2", ["pve3"])]


def test_before_next_can_reorder_and_drop():
    clock = Clock()
    fc = FakeCluster(clock)
    res = run_rolling_reboot(
        RebootPlan(["pve1", "pve2", "pve3"], settle_s=0), NODES, lambda n: fc,
        now=clock.now, sleep=clock.sleep,
        before_next=lambda done, rem: ["pve3"] if done == "pve1" else rem,
    )
    assert [n for n, _ in fc.reboots] == ["pve1", "pve3"]
    by = {r.node: r for r in res}
    assert by["pve2"].stage == "skipped" and "removed" in by["pve2"].detail
    assert by["pve3"].ok


def test_before_next_ignores_added_nodes():
    clock = Clock()
    fc = FakeCluster(clock)
    run_rolling_reboot(RebootPlan(["pve1", "pve2"], settle_s=0), NODES, lambda n: fc,
                       now=clock.now, sleep=clock.sleep,
                       before_next=lambda done, rem: ["pve3"] + rem)
    assert [n for n, _ in fc.reboots] == ["pve1", "pve2"]


def test_before_next_none_stops():
    clock = Clock()
    fc = FakeCluster(clock)
    res = run_rolling_reboot(RebootPlan(ORDER, settle_s=0), NODES, lambda n: fc,
                             now=clock.now, sleep=clock.sleep, before_next=lambda d, r: None)
    assert [n for n, _ in fc.reboots] == ["pve1"]
    assert [(r.node, r.stage, r.detail) for r in res[1:]] == [
        ("pve2", "skipped", "stopped by user"), ("pve3", "skipped", "stopped by user")]


def test_settle_happens_before_the_prompt():
    clock = Clock()
    fc = FakeCluster(clock)
    seen = []
    run_rolling_reboot(RebootPlan(["pve1", "pve2"], settle_s=300), NODES, lambda n: fc,
                       now=clock.now, sleep=clock.sleep,
                       before_next=lambda d, r: (seen.append(clock.t), r)[1])
    t_pve1 = fc.reboots[0][1]
    assert seen[0] - t_pve1 >= 65 + 30 + 300


# ── CLI: interactive flow end to end against the fake cluster ────────────────

def _cli_env(monkeypatch, answers):
    import asyncio  # noqa: F401
    import socket
    import types

    import cli
    import lib.node_reboot as nr
    from lib.proxmox import ClusterStatus, GuestInfo, NodeStatus

    clock = Clock()
    fc = FakeCluster(clock)
    cfg = types.SimpleNamespace(
        proxmox=types.SimpleNamespace(host="pve-pve3.example"),
        ssh=types.SimpleNamespace(node_host=lambda n: f"pve-{n}.example"),
        pihole_instances=[],
    )
    guests = [GuestInfo(v, name, node, "qemu", "running") for node, g in fc.guests.items() for v, name in g.items()]

    async def fake_status(_):
        return ClusterStatus(nodes=[NodeStatus(n, True, uptime=3600) for n in NODES], guests=guests)

    real_run = nr.run_rolling_reboot
    monkeypatch.setattr(cli, "_load", lambda: cfg)
    monkeypatch.setattr(cli, "fetch_cluster_status", fake_status)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(socket, "gethostname", lambda: "elsewhere")
    monkeypatch.setattr(nr, "ProxmoxNodeApi", lambda cfg, host=None: fc)
    monkeypatch.setattr(nr, "run_rolling_reboot",
                        lambda *a, **k: real_run(*a, now=clock.now, sleep=clock.sleep, **k))
    asked = []
    it = iter(answers)

    def ask(prompt, **kw):
        asked.append(prompt)
        return next(it)

    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(ask))
    monkeypatch.setattr(cli.Confirm, "ask", staticmethod(lambda *a, **k: True))
    return cli, fc, asked


def test_cli_reorders_then_asks_between_nodes(monkeypatch):
    from typer.testing import CliRunner
    # plan editor: reorder to 3 1 2, start; after pve3: swap remaining; after next: continue
    cli, fc, asked = _cli_env(monkeypatch, ["3 1 2", "", "2 1", "", ""])
    res = CliRunner().invoke(cli.app, ["reboot", "nodes", "pve1", "pve2", "pve3", "-w", "1m"])
    assert res.exit_code == 0, res.output
    assert [n for n, _ in fc.reboots] == ["pve3", "pve2", "pve1"]
    assert asked == ["plan", "plan", "next", "next", "next"]


def test_cli_stop_between_nodes(monkeypatch):
    from typer.testing import CliRunner
    cli, fc, _ = _cli_env(monkeypatch, ["", "q"])
    res = CliRunner().invoke(cli.app, ["reboot", "nodes", "pve1", "pve2", "-w", "0"])
    assert res.exit_code == 0, res.output
    assert [n for n, _ in fc.reboots] == ["pve1"]
    assert "stopped by user" in res.output


def test_cli_no_pause_runs_through(monkeypatch):
    from typer.testing import CliRunner
    cli, fc, asked = _cli_env(monkeypatch, [])
    res = CliRunner().invoke(cli.app, ["reboot", "nodes", "pve1", "pve2", "-y", "--no-pause", "-w", "0"])
    assert res.exit_code == 0, res.output
    assert [n for n, _ in fc.reboots] == ["pve1", "pve2"]
    assert asked == []
