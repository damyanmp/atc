"""Tests for `atc acars -o json` serialization (_acars_to_json)."""
import json

from cli import _acars_exit_code, _acars_next, _acars_to_json


def test_empty_is_all_clear():
    out = _acars_to_json([], [], ["proxmox", "unifi"])
    assert out == {
        "summary": {"total": 0, "crit": 0, "warn": 0, "info": 0, "incomplete": False,
                    "sources_checked": ["proxmox", "unifi"]},
        "alerts": [],
        "source_errors": [],
        "not_checked": [],
    }


def test_counts_and_crit_first_ordering():
    alerts = [
        ("WARN", "TLS Certs", "example.test — 20d remaining"),
        ("CRIT", "Uptime Kuma", "Service A — DOWN (24h: 90%)"),
        ("WARN", "Beszel", "host-1 — Disk 88%"),
        ("CRIT", "Proxmox", "Node node-1 — offline"),
    ]
    out = _acars_to_json(alerts, [], ["beszel", "certs", "proxmox", "uk"])
    assert out["summary"]["total"] == 4
    assert out["summary"]["crit"] == 2
    assert out["summary"]["warn"] == 2
    sev_src = [(a["severity"], a["source"]) for a in out["alerts"]]
    assert sev_src == [
        ("CRIT", "Proxmox"),
        ("CRIT", "Uptime Kuma"),
        ("WARN", "Beszel"),
        ("WARN", "TLS Certs"),
    ]


def test_source_errors_passthrough_and_json_serializable():
    out = _acars_to_json(
        [("CRIT", "UniFi", "switch-1 Port 3 — rx_errors=1")],
        ["Loki: timed out"],
        ["loki", "unifi"],
    )
    assert out["source_errors"] == ["Loki: timed out"]
    # Round-trips cleanly as JSON (what the CLI actually prints)
    assert json.loads(json.dumps(out)) == out


def test_source_error_marks_result_incomplete():
    out = _acars_to_json([], ["Loki: timed out"], ["loki"])
    assert out["summary"]["incomplete"] is True
    assert out["summary"]["total"] == 0


def test_info_counted_separately_and_sorted_last():
    alerts = [
        ("INFO", "Images", "web (env) — nginx:1 now names a different image in the registry"),
        ("WARN", "Beszel", "host-1 — Disk 88%"),
        ("CRIT", "Proxmox", "Node node-1 — offline"),
    ]
    out = _acars_to_json(alerts, [], ["beszel", "images", "proxmox"],
                         [{"source": "Images", "target": "x", "reason": "pinned by digest"}])
    assert (out["summary"]["crit"], out["summary"]["warn"], out["summary"]["info"]) == (1, 1, 1)
    assert [a["severity"] for a in out["alerts"]] == ["CRIT", "WARN", "INFO"]
    assert out["not_checked"][0]["reason"] == "pinned by digest"


def test_every_alert_carries_next():
    out = _acars_to_json([("CRIT", "Uptime Kuma", "Service A — DOWN (24h: 90%)")], [], ["uk"])
    assert out["alerts"][0]["next"] == "atc uptimekuma --failed"


def test_next_hints_use_the_host_in_the_message():
    assert _acars_next("Beszel", "host-1 — Disk 91%") == "atc get host-1"
    assert _acars_next("Beszel", "host-1 — down") == "atc logs -H host-1 --since 1h"
    assert _acars_next("Beszel", "beszel-api-key — expires in 3.0d, regenerate…") == ""
    assert _acars_next("Loki", "host-2: kernel: oops") == "atc logs -H host-2 --since 15m"
    assert _acars_next("Pi-hole Msgs", "ph-1: [RATE_LIMIT] Rate-limiting 10.0.0.5 (2h ago)") == "atc logs -H ph-1 --since 2h"
    assert _acars_next("UniFi", "switch-1 Port 3 — rx_errors +2 tx_errors +0 in last 24h") == "atc unifi ports"
    assert _acars_next("Media", "Sonarr queue: Show (3 items) — stalled") == "atc media queue --stuck"
    assert _acars_next("Media", "Seerr request failed: X (movie, #1)") == "atc media seerr list"
    assert _acars_next("Nope", "x") == ""


def test_exit_code_default_and_strict():
    crit = [("CRIT", "Proxmox", "Node n — offline")]
    warn = [("WARN", "Beszel", "h — Disk 88%")]
    info = [("INFO", "Images", "w — moved")]
    assert _acars_exit_code(crit, []) == 1
    assert _acars_exit_code(warn, []) == 0
    assert _acars_exit_code([], ["Loki: down"]) == 0
    assert _acars_exit_code(warn, [], strict=True) == 1
    assert _acars_exit_code([], ["Loki: down"], strict=True) == 1
    assert _acars_exit_code(info, [], strict=True) == 0
