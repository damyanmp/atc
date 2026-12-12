"""Tests for read-only UniFi summaries behind `atc unifi vpn` / `atc unifi client`."""
from __future__ import annotations

import json

from lib import unifi
from lib.unifi import (
    client_matches,
    find_clients,
    key_fingerprint,
    match_peer,
    summarize_client,
    summarize_vpn,
)

KEY_A = "AAAAAAbbbbbbccccccddddddeeeeeeffffffgggg="
KEY_B = "BBBBBBbbbbbbccccccddddddeeeeeeffffffhhhh="


def _vpn():
    nets = [
        {"_id": "n1", "name": "WireGuard", "enabled": True, "vpn_type": "wireguard-server",
         "local_port": 51820, "ip_subnet": "10.9.0.1/24", "wireguard_interface": "wan",
         "wireguard_public_key": KEY_B, "x_wireguard_private_key": "SECRET-PRIV"},
        {"_id": "n2", "name": "LAN", "purpose": "corporate"},
    ]
    peers = {"n1": [
        {"name": "Laptop", "interface_ip": "10.9.0.2", "public_key": KEY_A, "allowed_ips": []},
    ]}
    return summarize_vpn(nets, peers, [], {"remote_user_num_active": 0, "remote_user_num_inactive": 1})


def test_key_fingerprint():
    assert key_fingerprint(KEY_A) == "AAAAAA…ggg="
    assert key_fingerprint("") == ""
    assert key_fingerprint("short") == "short"


def test_summarize_vpn_shape_and_no_private_material():
    v = _vpn()
    assert len(v["servers"]) == 1
    srv = v["servers"][0]
    assert srv["port"] == 51820 and srv["server_key_fp"] == key_fingerprint(KEY_B)
    assert srv["peers"][0]["key_fp"] == key_fingerprint(KEY_A)
    assert v["remote_users_active"] == 0
    assert "SECRET-PRIV" not in json.dumps(v)


def test_match_peer_by_key_prefix_and_name():
    v = _vpn()
    assert [p["name"] for p in match_peer(v, KEY_A[:10])] == ["Laptop"]
    assert [p["name"] for p in match_peer(v, "lap")] == ["Laptop"]
    assert match_peer(v, KEY_B) == []  # the server's own key is not a peer


def test_client_matches_fields():
    raw = {"name": "Kitchen Camera", "mac": "aa:bb:cc:00:00:01", "ip": "10.0.3.38", "oui": "Google"}
    assert client_matches(raw, "kitchen")
    assert client_matches(raw, "AA:BB")
    assert client_matches(raw, "10.0.3.38")
    assert client_matches(raw, "google")
    assert not client_matches(raw, "")
    assert not client_matches(raw, "nest")


def test_summarize_client_drops_empty_and_adds_age():
    raw = {"name": "x", "mac": "m", "ip": "", "last_seen": 1000, "last_ip": "10.0.0.9", "secretish": "no"}
    d = summarize_client(raw, online=False, now=1060)
    assert d["last_seen_ago_s"] == 60 and d["last_ip"] == "10.0.0.9"
    assert "ip" not in d and "secretish" not in d and d["online"] is False


def test_find_clients_online_first_and_offline_opt_in(monkeypatch):
    online = [{"name": "Phone A", "mac": "aa", "last_seen": 100}]
    known = [{"name": "Phone A", "mac": "aa", "last_seen": 50},
             {"name": "Phone B", "mac": "bb", "last_seen": 10}]

    def fake_get(cfg, path):
        return {"data": online if path.endswith("/stat/sta") else known}

    monkeypatch.setattr(unifi, "_get", fake_get)
    assert [c["mac"] for c in find_clients(None, "phone")] == ["aa"]
    got = find_clients(None, "phone", include_offline=True)
    assert [(c["mac"], c["online"]) for c in got] == [("aa", True), ("bb", False)]
