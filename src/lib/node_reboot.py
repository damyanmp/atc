"""Rolling Proxmox node reboots: one node at a time, in a chosen order.

Each step: pre-flight (quorum + every other node online) -> reboot via the
API of a *different* node -> wait for the node to come back (uptime reset) ->
wait for every guest that was running before to run again -> settle wait
before the next node. Any failed step stops the rollout; remaining nodes are
left untouched.

Why the settle wait: overlapping node reboots send every guest, metrics
poller and integration back to the network controller at once. That burst
has hung a UniFi Network app before. The wait gives it room to recover.

The runner takes an API object and injectable clock/sleep so it is testable
without a cluster.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Protocol

from config import ProxmoxClusterConfig


class RebootError(Exception):
    """Plan or pre-flight problem; nothing was rebooted by this step."""


class NodeApi(Protocol):
    def quorate(self) -> bool: ...
    def online_nodes(self) -> set[str]: ...
    def node_uptime(self, node: str) -> int | None: ...  # None = unreachable
    def running_guests(self, node: str) -> dict[int, str]: ...  # vmid -> name
    def reboot(self, node: str) -> None: ...


@dataclass
class RebootPlan:
    nodes: list[str]
    settle_s: int = 600
    boot_timeout_s: int = 1200
    guest_timeout_s: int = 900
    poll_s: int = 15


@dataclass
class NodeResult:
    node: str
    ok: bool
    stage: str                      # "done" | "preflight" | "reboot" | "boot" | "guests" | "skipped"
    detail: str = ""
    boot_s: int = 0
    guests_s: int = 0
    missing_guests: list[str] = field(default_factory=list)


# ── plan helpers (pure) ──────────────────────────────────────────────────────

def resolve_order(requested: list[str], known: list[str], online: set[str]) -> list[str]:
    """Map user-typed names to node names, keeping the user's order.

    Exact (case-insensitive) match first, then a unique substring. Rejects
    unknown, ambiguous, offline and duplicate entries.
    """
    if not requested:
        raise RebootError("no nodes given")
    out: list[str] = []
    for raw in requested:
        want = raw.strip().lower()
        if not want:
            continue
        exact = [n for n in known if n.lower() == want]
        hits = exact or [n for n in known if want in n.lower()]
        if not hits:
            raise RebootError(f"unknown node '{raw}' (known: {', '.join(known)})")
        if len(hits) > 1:
            raise RebootError(f"'{raw}' is ambiguous: {', '.join(hits)}")
        node = hits[0]
        if node in out:
            raise RebootError(f"node '{node}' listed twice")
        if node not in online:
            raise RebootError(f"node '{node}' is offline; bring it back before a rolling reboot")
        out.append(node)
    if not out:
        raise RebootError("no nodes given")
    return out


def split_order(values: list[str]) -> list[str]:
    """Accept `a b c`, `a,b,c` or a mix."""
    return [p for v in values for p in v.replace(",", " ").split() if p]


def apply_edit(order: list[str], text: str, known: list[str], online: set[str]) -> list[str]:
    """Apply a plan edit typed at the prompt; returns the new order.

    Accepted forms:
      `3 1 2` / `3,1,2`      full reorder by position (may drop entries)
      `pve1 pve2`            full reorder by name (may drop entries)
      `up N` / `down N`      move entry N one step
      `mv N P`               move entry N to position P
      `rm N`                 drop entry N
      `add NAME`             append a node
    Raises RebootError with a readable message on bad input.
    """
    parts = text.replace(",", " ").split()
    if not parts:
        return order
    cmd, args = parts[0].lower(), parts[1:]

    def pos(s: str, n: int | None = None) -> int:
        n = len(order) if n is None else n
        if not s.isdigit() or not 1 <= int(s) <= n:
            raise RebootError(f"'{s}' is not a position 1..{n}")
        return int(s) - 1

    new = list(order)
    if cmd in ("up", "u", "down", "d") and len(args) == 1:
        i = pos(args[0])
        j = i - 1 if cmd in ("up", "u") else i + 1
        if 0 <= j < len(new):
            new[i], new[j] = new[j], new[i]
        return new
    if cmd in ("mv", "move", "m") and len(args) == 2:
        i, j = pos(args[0]), pos(args[1])
        new.insert(j, new.pop(i))
        return new
    if cmd in ("rm", "remove", "del") and len(args) == 1:
        new.pop(pos(args[0]))
        if not new:
            raise RebootError("can't remove the last node; quit instead")
        return new
    if cmd == "add" and args:
        return resolve_order(new + args, known, online)
    if all(p.isdigit() for p in parts):
        idx = [pos(p) for p in parts]
        if len(set(idx)) != len(idx):
            raise RebootError("a position is listed twice")
        return [order[i] for i in idx]
    return resolve_order(parts, known, online)


def api_host_for(target: str, nodes: list[str], cfg_host: str,
                 node_host: Callable[[str], str]) -> str:
    """API endpoint to use while `target` reboots: never the target itself."""
    if cfg_host.lower() != node_host(target).lower():
        return cfg_host
    for n in nodes:
        if n != target:
            return node_host(n)
    raise RebootError(f"no other node to drive the API from while {target} reboots")


def fmt_secs(s: int | float) -> str:
    s = int(s)
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


# ── runner ───────────────────────────────────────────────────────────────────

Event = Callable[[str, str, dict], None]  # (node, kind, data)


def _noop(node: str, kind: str, data: dict) -> None:
    pass


def wait_for_boot(api: NodeApi, node: str, requested_at: float, timeout_s: int, poll_s: int,
                  now: Callable[[], float], sleep: Callable[[float], None],
                  on_event: Event = _noop) -> int | None:
    """Seconds until the node answers with an uptime younger than the reboot request.

    Returns None on timeout. A node that still reports its old uptime has
    not gone down yet; one that doesn't answer is mid-boot.
    """
    while True:
        elapsed = now() - requested_at
        up = api.node_uptime(node)
        if up is not None and up <= elapsed:
            return int(elapsed)
        if elapsed >= timeout_s:
            return None
        on_event(node, "boot_wait", {"elapsed": elapsed, "reachable": up is not None})
        sleep(poll_s)


def wait_for_guests(api: NodeApi, node: str, expected: dict[int, str], timeout_s: int,
                    poll_s: int, now: Callable[[], float], sleep: Callable[[float], None],
                    on_event: Event = _noop) -> tuple[int, dict[int, str]]:
    """Wait until every expected guest runs again. Returns (seconds, still-missing)."""
    start = now()
    while True:
        try:
            running = api.running_guests(node)
        except Exception:
            running = {}
        missing = {vmid: name for vmid, name in expected.items() if vmid not in running}
        elapsed = now() - start
        if not missing or elapsed >= timeout_s:
            return int(elapsed), missing
        on_event(node, "guest_wait", {"elapsed": elapsed, "missing": sorted(missing.values())})
        sleep(poll_s)


def preflight(api: NodeApi, node: str, all_nodes: list[str]) -> None:
    if not api.quorate():
        raise RebootError("cluster is not quorate")
    online = api.online_nodes()
    down = [n for n in all_nodes if n not in online]
    if down:
        raise RebootError(f"node(s) offline: {', '.join(down)}; rebooting {node} now could lose quorum")


NextHook = Callable[[str, list[str]], "list[str] | None"]
"""(node just finished, remaining queue) -> new remaining queue, or None to stop.

Called between nodes after the settle wait. May reorder or drop nodes but not
add new ones (anything not in the remaining queue is ignored)."""


def run_rolling_reboot(
    plan: RebootPlan,
    all_nodes: list[str],
    api_for: Callable[[str], NodeApi],
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_event: Event = _noop,
    before_next: NextHook | None = None,
) -> list[NodeResult]:
    """Reboot plan.nodes in order. Stops at the first failure or when
    `before_next` returns None."""
    results: list[NodeResult] = []
    queue = list(plan.nodes)
    stopped_by_user = False
    while queue:
        node = queue.pop(0)
        api = api_for(node)
        try:
            preflight(api, node, all_nodes)
            expected = api.running_guests(node)
        except Exception as e:
            results.append(NodeResult(node, False, "preflight", str(e)))
            break

        on_event(node, "rebooting", {"guests": sorted(expected.values())})
        requested_at = now()
        try:
            api.reboot(node)
        except Exception as e:
            results.append(NodeResult(node, False, "reboot", f"reboot request failed: {e}"))
            break

        boot_s = wait_for_boot(api, node, requested_at, plan.boot_timeout_s, plan.poll_s,
                               now, sleep, on_event)
        if boot_s is None:
            results.append(NodeResult(node, False, "boot",
                                      f"not back after {fmt_secs(plan.boot_timeout_s)}"))
            break
        on_event(node, "booted", {"seconds": boot_s})

        guests_s, missing = wait_for_guests(api, node, expected, plan.guest_timeout_s,
                                            plan.poll_s, now, sleep, on_event)
        if missing:
            results.append(NodeResult(node, False, "guests",
                                      f"{len(missing)} guest(s) not running after "
                                      f"{fmt_secs(plan.guest_timeout_s)}",
                                      boot_s, guests_s, sorted(missing.values())))
            break
        results.append(NodeResult(node, True, "done", "", boot_s, guests_s))
        on_event(node, "done", {"boot_s": boot_s, "guests_s": guests_s, "guests": len(expected)})

        if not queue:
            break
        if plan.settle_s > 0:
            end = now() + plan.settle_s
            while (left := end - now()) > 0:
                on_event(node, "settle", {"left": left, "next": queue[0]})
                sleep(min(plan.poll_s, left))
        if before_next is not None:
            new = before_next(node, list(queue))
            if new is None:
                stopped_by_user = True
                break
            allowed = set(queue)
            dropped = [n for n in queue if n not in new]
            queue = [n for n in dict.fromkeys(new) if n in allowed]
            results += [NodeResult(n, False, "skipped", "removed from the plan") for n in dropped]

    done = {r.node for r in results}
    why = "stopped by user" if stopped_by_user else "not rebooted"
    results += [NodeResult(n, False, "skipped", why) for n in plan.nodes if n not in done]
    return results


# ── real API (proxmoxer) ─────────────────────────────────────────────────────

class ProxmoxNodeApi:
    """NodeApi over proxmoxer, pinned to one API host."""

    def __init__(self, cfg: ProxmoxClusterConfig, host: str | None = None):
        from lib.proxmox import _connect
        self._px = _connect(replace(cfg, host=host) if host else cfg)

    def quorate(self) -> bool:
        for e in self._px.cluster.status.get():
            if e.get("type") == "cluster":
                return bool(int(e.get("quorate", 0)))
        return True  # standalone node: no cluster entry, nothing to lose

    def online_nodes(self) -> set[str]:
        return {e["name"] for e in self._px.cluster.status.get()
                if e.get("type") == "node" and int(e.get("online", 0))}

    def node_uptime(self, node: str) -> int | None:
        try:
            return int(self._px.nodes(node).status.get().get("uptime", 0))
        except Exception:
            return None

    def running_guests(self, node: str) -> dict[int, str]:
        out: dict[int, str] = {}
        for r in self._px.cluster.resources.get(type="vm"):
            if r.get("node") == node and r.get("status") == "running":
                out[int(r["vmid"])] = r.get("name", str(r["vmid"]))
        return out

    def reboot(self, node: str) -> None:
        self._px.nodes(node).status.post(command="reboot")
