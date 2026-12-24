"""Tests for `atc config validate` (lib.config_validate)."""
import os

import pytest

from lib.config_validate import validate

BASE = """\
proxmox:
  host: pve.example.test
  user: root@pam
  token_name: atc
  token_value: keychain:pve-token
"""


def _write(tmp_path, text, mode=0o600):
    p = tmp_path / "config.yaml"
    p.write_text(text)
    os.chmod(p, mode)
    return p


def _msgs(rep, level=None):
    return [f.message for f in rep.findings if level is None or f.level == level]


def test_minimal_valid_config_has_no_findings(tmp_path):
    rep = validate(_write(tmp_path, BASE), "--config", keyring_names={"pve-token"})
    assert rep.findings == []
    assert rep.exit_code() == 0
    statuses = {s.name: s.status for s in rep.sections}
    assert statuses["proxmox"] == "ok"
    assert statuses["ssh"] == "not set"          # known section, just absent


def test_unknown_key_is_flagged_with_line_and_suggestion(tmp_path):
    rep = validate(_write(tmp_path, BASE + "  verfy_ssl: false\n"), "x", {"pve-token"})
    [f] = rep.findings
    assert f.level == "warning"
    assert f.path == "proxmox.verfy_ssl"
    assert f.line == 6
    assert f.hint == 'did you mean "verify_ssl"?'
    assert rep.exit_code() == 0
    assert rep.exit_code(strict=True) == 1


def test_unknown_section(tmp_path):
    rep = validate(_write(tmp_path, BASE + "grafanna:\n  host: g\n"), "x", {"pve-token"})
    [f] = rep.findings
    assert f.path == "grafanna"
    assert "unknown section" in f.message
    assert {s.name: s.status for s in rep.sections}["grafanna"] == "unknown"


def test_unknown_key_inside_list_entry(tmp_path):
    text = BASE + "pihole:\n  - name: a\n    host: h\n    password: keychain:ph\n    primry: true\n"
    rep = validate(_write(tmp_path, text), "x", {"pve-token", "ph"})
    [f] = rep.findings
    assert f.path == "pihole[0].primry"
    assert f.hint == 'did you mean "primary"?'


def test_freeform_mappings_are_not_flagged(tmp_path):
    text = BASE + "ssh:\n  guest_users:\n    any-guest-name: someone\n    other: x\n"
    rep = validate(_write(tmp_path, text), "x", {"pve-token"})
    assert rep.findings == []


def test_missing_required_key_is_an_error_and_later_sections_not_judged(tmp_path):
    text = """\
proxmox:
  host: pve.example.test
  token_name: atc
  token_value: keychain:pve-token
loki:
  host: l
  typo: 1
"""
    rep = validate(_write(tmp_path, text), "x", {"pve-token"})
    errs = [f for f in rep.findings if f.level == "error"]
    assert len(errs) == 1 and 'missing required key "user"' in errs[0].message
    assert rep.exit_code() == 1
    st = {s.name: s.status for s in rep.sections}
    assert st["proxmox"] == "error"
    assert st["loki"] == "not checked"
    assert not any("typo" in m for m in _msgs(rep))   # unreached, so not called unknown


def test_bad_value_names_the_key(tmp_path):
    rep = validate(_write(tmp_path, BASE + "  port: not-a-number\n"), "x", {"pve-token"})
    [f] = rep.findings
    assert f.level == "error"
    assert f.path == "proxmox.port"


def test_keychain_reference_missing_from_keyring(tmp_path):
    rep = validate(_write(tmp_path, BASE), "x", keyring_names=set())
    [f] = rep.findings
    assert f.level == "error"
    assert 'secret "pve-token" is not in the keyring' in f.message
    assert f.hint == "atc secrets set pve-token"


def test_keyring_check_skipped_when_names_unknown(tmp_path):
    rep = validate(_write(tmp_path, BASE), "x", keyring_names=None)
    assert rep.findings == []


def test_plaintext_secret_warns_without_echoing_value(tmp_path):
    text = BASE.replace("keychain:pve-token", "plaintoken")
    rep = validate(_write(tmp_path, text), "x", set())
    [f] = rep.findings
    assert f.level == "warning" and f.path == "proxmox.token_value"
    assert "plaintoken" not in repr(rep.to_dict())


def test_world_readable_file(tmp_path):
    rep = validate(_write(tmp_path, BASE, mode=0o644), "x", {"pve-token"})
    [f] = rep.findings
    assert f.level == "info" and "mode 644" in f.message
    # ...and a warning once it also holds a plaintext secret
    rep2 = validate(_write(tmp_path, BASE.replace("keychain:pve-token", "plaintoken"), mode=0o644), "x", set())
    perm = [f for f in rep2.findings if "mode" in f.message]
    assert perm and perm[0].level == "warning"


def test_yaml_syntax_error_reports_line(tmp_path):
    rep = validate(_write(tmp_path, BASE + "  bad: [unclosed\n"), "x", set())
    [f] = rep.findings
    assert f.level == "error" and "does not parse" in f.message
    assert f.line is not None


def test_missing_file(tmp_path):
    rep = validate(tmp_path / "nope.yaml", "x", set())
    assert rep.exit_code() == 1


def test_sidecar_parse_error(tmp_path):
    p = _write(tmp_path, BASE)
    (tmp_path / "guest_users.yaml").write_text("a: [\n")
    rep = validate(p, "x", {"pve-token"})
    assert any("guest_users.yaml does not parse" in m for m in _msgs(rep, "error"))


def test_json_shape(tmp_path):
    d = validate(_write(tmp_path, BASE + "  verfy_ssl: x\n"), "--config", {"pve-token"}).to_dict()
    assert d["resolved_by"] == "--config"
    assert d["summary"] == {"errors": 0, "warnings": 1, "info": 0}
    assert d["findings"][0]["path"] == "proxmox.verfy_ssl"


@pytest.mark.parametrize("env,expect", [("ATC_CONFIG", "$ATC_CONFIG")])
def test_resolve_config_path_rules(tmp_path, monkeypatch, env, expect):
    from config import resolve_config_path

    assert resolve_config_path(tmp_path / "c.yaml") == (tmp_path / "c.yaml", "--config")
    monkeypatch.setenv(env, str(tmp_path / "e.yaml"))
    assert resolve_config_path() == (tmp_path / "e.yaml", expect)
    monkeypatch.delenv(env)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "atc").mkdir()
    (tmp_path / "atc" / "config.yaml").write_text("")
    assert resolve_config_path()[1] == "~/.config/atc (XDG)"
