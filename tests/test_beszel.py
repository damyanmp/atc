"""Tests for lib/beszel.py — parsing Beszel 0.21 systems + system_stats records."""
from lib.beszel import parse_system

# systems record as returned by a 0.21 hub: info has no ns/nr/dr/dw/m/mt/d,
# and `dt` is a temperature, not disk total.
SYSTEM_021 = {
    "id": "abc123",
    "name": "nas",
    "host": "10.0.0.5",
    "status": "up",
    "info": {
        "t": 4, "u": 312412, "cpu": 22.31, "mp": 53.24, "dp": 74.85,
        "v": "0.21.2", "dt": 46, "bb": 6492966, "la": [3.07, 2.79, 2.55], "ct": 1,
    },
}

# Newest type="1m" system_stats `stats` for that system. eth0+eth1 are bonded
# into ovs_bond0, so `b` counts the same traffic twice (plus tailscale/tun).
STATS_021_BONDED = {
    "cpu": 22.31, "m": 11.54, "mu": 6.14, "mp": 53.24, "mb": 5.61,
    "s": 8.92, "su": 3.14, "d": 100.0, "du": 75.0, "dp": 75.0,
    "b": [6273666, 219300],
    "ni": {
        "eth0": [1278607, 99235, 1, 1],
        "eth1": [1858229, 16812, 1, 1],
        "ovs_bond0": [3136828, 103251, 1, 1],
        "tailscale0": [2, 2, 1, 1],
        "tun0": [0, 0, 1, 1],
    },
    "dio": [4884753, 3045034],
}


def test_rates_and_sizes_come_from_stats_not_info():
    s = parse_system(SYSTEM_021, STATS_021_BONDED)
    assert s.online and s.cpu_percent == 22.31 and s.uptime_seconds == 312412
    assert s.disk_read_bps == 4884753 and s.disk_write_bps == 3045034
    assert s.mem_total_mib == 11.54 * 1024 and s.mem_used_mib == 6.14 * 1024
    assert s.swap_total_mib == 8.92 * 1024 and s.swap_used_mib == 3.14 * 1024
    assert s.disk_total_bytes == 100 * 1024 ** 3
    assert s.disk_used_bytes == 75 * 1024 ** 3


def test_network_sums_physical_nics_only():
    s = parse_system(SYSTEM_021, STATS_021_BONDED)
    assert s.net_sent_bps == 1278607 + 1858229
    assert s.net_recv_bps == 99235 + 16812
    # and NOT the double-counted b[] total
    assert s.net_sent_bps != STATS_021_BONDED["b"][0]


def test_network_falls_back_to_b_without_physical_nics():
    stats = {"b": [100, 200], "ni": {"br0": [100, 200, 0, 0]}}
    s = parse_system(SYSTEM_021, stats)
    assert (s.net_sent_bps, s.net_recv_bps) == (100, 200)


def test_legacy_mb_per_second_keys():
    stats = {"ns": 1.5, "nr": 0.5, "dr": 2.0, "dw": 0.25}
    s = parse_system(SYSTEM_021, stats)
    assert s.net_sent_bps == 1.5 * 1024 ** 2 and s.net_recv_bps == 0.5 * 1024 ** 2
    assert s.disk_read_bps == 2 * 1024 ** 2 and s.disk_write_bps == 0.25 * 1024 ** 2


def test_missing_stats_is_none_not_zero():
    s = parse_system(SYSTEM_021, None)
    for f in ("net_sent_bps", "net_recv_bps", "disk_read_bps", "disk_write_bps",
              "mem_used_mib", "mem_total_mib", "swap_used_mib", "swap_total_mib",
              "disk_used_bytes", "disk_total_bytes"):
        assert getattr(s, f) is None, f
    # info.dt (temperature) must not leak into disk total
    assert s.disk_total_bytes is None


def test_no_swap_is_none():
    stats = {k: v for k, v in STATS_021_BONDED.items() if k not in ("s", "su")}
    s = parse_system(SYSTEM_021, stats)
    assert s.swap_total_mib is None and s.swap_used_mib is None


def test_fmt_bps_marks_missing_with_question_mark():
    from cli import _fmt_bps
    assert "?" in _fmt_bps(None, None)
    assert "—" in _fmt_bps(0.0, 0.0)
    assert "↓" in _fmt_bps(1024.0, 2048.0)
