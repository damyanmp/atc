"""Tests for lib/node_reboot.py: rolling Proxmox node reboots."""
from __future__ import annotations

import pytest

from lib.node_reboot import (
    RebootError, RebootPlan, api_host_for, fmt_secs, resolve_order,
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
