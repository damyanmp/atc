"""Beszel auth: API key preferred, deprecated email/password fallback,
0-systems-as-error, and the config/validate wiring around it."""
import asyncio
import base64
import json
import os
import textwrap

import httpx
import pytest

import lib.beszel as beszel
from config import BeszelConfig, load_config
from lib.config_validate import validate

SYSTEM = {"id": "s1", "name": "host-1", "host": "10.0.0.5", "status": "up", "info": {"cpu": 1.0}}


def _hub(systems, seen):
    """MockTransport handler for a hub: records (method, path, auth header)."""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path.endswith("/auth-with-password"):
            return httpx.Response(200, json={"token": "logintoken"})
        if request.url.path.endswith("/systems/records"):
            return httpx.Response(200, json={"items": systems})
        if request.url.path.endswith("/system_stats/records"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404)
    return handler


@pytest.fixture
def hub(monkeypatch):
    """Route every httpx.AsyncClient through a mock hub; returns (seen, set_systems)."""
    real = httpx.AsyncClient
    seen: list = []
    state = {"systems": [SYSTEM]}

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda r: _hub(state["systems"], seen)(r))
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(beszel, "_login_warned", False)

    def set_systems(items):
        state["systems"] = items

    return seen, set_systems


def _cfg(**kw):
    return BeszelConfig(host="beszel.test", **kw)


# ── auth selection ───────────────────────────────────────────────────────────

def test_api_key_only_never_posts_login(hub):
    seen, _ = hub
    systems = asyncio.run(beszel.fetch_systems(_cfg(api_key="k")))
    assert [s.name for s in systems] == ["host-1"]
    assert not any(p.endswith("/auth-with-password") for _, p, _a in seen)
    assert ("GET", "/api/collections/systems/records", "Bearer k") in seen


def test_login_only_posts_and_uses_login_token(hub):
    seen, _ = hub
    systems = asyncio.run(beszel.fetch_systems(_cfg(email="e", password="p")))
    assert [s.name for s in systems] == ["host-1"]
    assert seen[0][:2] == ("POST", "/api/collections/users/auth-with-password")
    assert ("GET", "/api/collections/systems/records", "Bearer logintoken") in seen


def test_both_set_api_key_wins(hub):
    seen, _ = hub
    asyncio.run(beszel.fetch_systems(_cfg(api_key="k", email="e", password="p")))
    assert not any(p.endswith("/auth-with-password") for _, p, _a in seen)
    assert ("GET", "/api/collections/systems/records", "Bearer k") in seen


@pytest.mark.parametrize("kw,mode", [
    ({"api_key": "k"}, "api_key"),
    ({"email": "e", "password": "p"}, "login"),
    ({"api_key": "k", "email": "e", "password": "p"}, "api_key"),
])
def test_auth_mode(kw, mode):
    assert _cfg(**kw).auth_mode == mode


# ── empty hub = dead key ─────────────────────────────────────────────────────

def test_zero_systems_is_an_error(hub):
    _, set_systems = hub
    set_systems([])
    systems = asyncio.run(beszel.fetch_systems(_cfg(api_key="k")))
    assert len(systems) == 1
    assert systems[0].status == "down"
    assert "API key" in systems[0].error


def test_zero_systems_raw_info_is_an_error(hub):
    _, set_systems = hub
    set_systems([])
    out = asyncio.run(beszel.fetch_raw_info(_cfg(api_key="k")))
    assert "API key" in out[0]["error"]


# ── deprecation line ─────────────────────────────────────────────────────────

def test_login_warns_once_on_stderr_only(hub, capsys):
    asyncio.run(beszel.fetch_systems(_cfg(email="e", password="p")))
    asyncio.run(beszel.fetch_systems(_cfg(email="e", password="p")))
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("deprecated") == 1


def test_api_key_never_warns(hub, capsys):
    asyncio.run(beszel.fetch_systems(_cfg(api_key="k")))
    out, err = capsys.readouterr()
    assert out == "" and err == ""


# ── loader ───────────────────────────────────────────────────────────────────

BASE = textwrap.dedent("""\
    proxmox:
      host: pve.local
      user: root@pam
      token_name: atc
      token_value: plaintoken
    ssh: {}
""")


def _load(tmp_path, beszel_block):
    p = tmp_path / "config.yaml"
    p.write_text(BASE + "beszel:\n  host: beszel.test\n" + textwrap.indent(beszel_block, "  "))
    return load_config(p)


@pytest.mark.parametrize("block,mode", [
    ("api_key: k\n", "api_key"),
    ("email: e\npassword: p\n", "login"),
    ("api_key: k\nemail: e\npassword: p\n", "api_key"),
])
def test_loader_accepts_each_combination(tmp_path, block, mode):
    assert _load(tmp_path, block).beszel.auth_mode == mode


def test_loader_rejects_neither(tmp_path):
    with pytest.raises(ValueError, match="Settings > API Keys"):
        _load(tmp_path, "verify_ssl: false\n")


# ── config validate ──────────────────────────────────────────────────────────

VBASE = textwrap.dedent("""\
    proxmox:
      host: pve.example.test
      user: root@pam
      token_name: atc
      token_value: keychain:pve-token
    beszel:
      host: beszel.test
""")
NAMES = {"pve-token", "bk", "be", "bp"}


def _validate(tmp_path, block):
    p = tmp_path / "config.yaml"
    p.write_text(VBASE + textwrap.indent(block, "  "))
    os.chmod(p, 0o600)
    return validate(p, "x", NAMES)


def test_validate_login_only_warns(tmp_path):
    rep = _validate(tmp_path, "email: keychain:be\npassword: keychain:bp\n")
    hits = [f for f in rep.findings if f.path == "beszel.password"]
    assert [f.level for f in hits] == ["warning"]
    assert "deprecated" in hits[0].message


def test_validate_both_set_is_info(tmp_path):
    rep = _validate(tmp_path, "api_key: keychain:bk\nemail: keychain:be\npassword: keychain:bp\n")
    hits = [f for f in rep.findings if f.path == "beszel.password"]
    assert [f.level for f in hits] == ["info"]


def test_validate_api_key_only_is_clean(tmp_path):
    rep = _validate(tmp_path, "api_key: keychain:bk\n")
    assert rep.findings == []


# ── acars token expiry ───────────────────────────────────────────────────────

def _jwt(payload: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc(payload)}.sig"


def test_jwt_without_exp_has_no_expiry():
    from cli import _jwt_exp_days_remaining
    assert _jwt_exp_days_remaining(_jwt({"id": "u1", "type": "auth"})) is None
