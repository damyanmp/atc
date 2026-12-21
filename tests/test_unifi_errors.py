"""Controller failures surface as a clean one-line error, not a traceback.

All HTTP goes through httpx.MockTransport — no request reaches a real controller.
"""
from __future__ import annotations

import types

import httpx
import pytest
from typer.testing import CliRunner

import cli
import lib.unifi as unifi
from config import UniFiConfig
from lib.unifi import UniFiError

HOST = "controller.example.test"


def _mock(monkeypatch, handler):
    monkeypatch.setattr(
        unifi, "_client",
        lambda cfg: httpx.Client(transport=httpx.MockTransport(handler), timeout=5),
    )


def _cfg() -> UniFiConfig:
    return UniFiConfig(host=HOST, api_key="k")


def test_502_raises_unifi_error_with_hint(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(502, json={"error": {"code": 502, "message": "Bad Gateway"}}))
    with pytest.raises(UniFiError) as ei:
        unifi.fetch_clients(_cfg())
    e = ei.value
    assert e.status == 502
    assert str(e) == "UniFi GET /api/s/default/stat/sta HTTP 502: Bad Gateway"
    assert "Network application" in e.hint
    assert isinstance(e, RuntimeError)  # back-compat for `except RuntimeError` callers


def test_non_json_body_falls_back_to_text(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(500, text="<html>boom</html>"))
    with pytest.raises(UniFiError) as ei:
        unifi.fetch_clients(_cfg())
    assert "HTTP 500: <html>boom</html>" in str(ei.value)
    assert ei.value.hint == ""


def test_login_failure_reports_path_not_password(monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(401, json={"meta": {"msg": "api.err.Invalid"}}))
    cfg = UniFiConfig(host=HOST, username="admin", password="plaintoken")
    with pytest.raises(UniFiError) as ei:
        unifi.fetch_clients(cfg)
    msg = str(ei.value)
    assert msg == "UniFi login POST /api/auth/login HTTP 401: api.err.Invalid"
    assert "plaintoken" not in msg
    assert ei.value.status == 401


@pytest.fixture
def runner_env(monkeypatch):
    monkeypatch.setattr(cli, "_load", lambda: types.SimpleNamespace(unifi=_cfg()))
    return CliRunner()


def test_cli_clients_502_is_clean(monkeypatch, runner_env):
    _mock(monkeypatch, lambda r: httpx.Response(502, json={"error": {"code": 502, "message": "Bad Gateway"}}))
    res = runner_env.invoke(cli.app, ["unifi", "clients"])
    assert res.exit_code == 1
    assert not isinstance(res.exception, UniFiError)  # no traceback escaped
    out = res.output
    assert "UniFi error:" in out and "HTTP 502: Bad Gateway" in out
    assert "Traceback" not in out


def test_cli_unreachable_is_clean(monkeypatch, runner_env):
    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)
    _mock(monkeypatch, boom)
    res = runner_env.invoke(cli.app, ["unifi", "client", "anything"])
    assert res.exit_code == 1
    assert "can't reach the controller" in res.output


def test_cli_timeout_is_clean(monkeypatch, runner_env):
    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)
    _mock(monkeypatch, slow)
    res = runner_env.invoke(cli.app, ["unifi", "vpn"])
    assert res.exit_code == 1
    assert "timed out" in res.output
