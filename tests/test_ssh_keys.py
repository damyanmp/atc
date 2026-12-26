"""Tests for SSH key selection (lib/ssh.py) and key injection (lib/proxmox.py)."""
import subprocess

import pytest

from config import SSHConfig
from lib.proxmox import ssh_key_inject_script
from lib.ssh import _connect_kwargs, auth_failure_hint, client_key_files, is_auth_failure

PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKEFAKEFAKE test@example"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    return tmp_path


def _touch(home, name):
    p = home / ".ssh" / name
    p.write_text("x")
    return str(p)


class TestClientKeyFiles:
    def test_configured_key_first_then_defaults(self, home):
        rsa = _touch(home, "id_rsa")
        ed = _touch(home, "id_ed25519")
        custom = _touch(home, "homelab_key")
        files = client_key_files(SSHConfig(key_file="~/.ssh/homelab_key"))
        assert files == [custom, ed, rsa]

    def test_configured_default_key_not_duplicated(self, home):
        rsa = _touch(home, "id_rsa")
        ed = _touch(home, "id_ed25519")
        assert client_key_files(SSHConfig(key_file="~/.ssh/id_rsa")) == [rsa, ed]

    def test_missing_configured_key_skipped(self, home):
        ed = _touch(home, "id_ed25519")
        assert client_key_files(SSHConfig(key_file="~/.ssh/nope")) == [ed]

    def test_no_keys_leaves_asyncssh_defaults(self, home):
        assert _connect_kwargs(SSHConfig(key_file="~/.ssh/nope")) == {}

    def test_kwargs_skip_encrypted_keys(self, home):
        _touch(home, "id_rsa")
        kw = _connect_kwargs(SSHConfig())
        assert kw["ignore_encrypted"] is True and len(kw["client_keys"]) == 1


class TestInjectScript:
    def test_uses_passwd_home_and_chowns(self):
        s = ssh_key_inject_script(PUB, "alice")
        assert "/home/alice" not in s
        assert "getent passwd alice" in s
        assert 'chown alice:"$grp"' in s

    def test_missing_user_fails_before_writing(self):
        # Exits at the `id -u` check, so running it locally touches nothing.
        r = subprocess.run(["bash", "-c", ssh_key_inject_script(PUB, "atc_no_such_user_zz")],
                           capture_output=True, text=True)
        assert r.returncode == 3
        assert "does not exist" in r.stderr

    @pytest.mark.parametrize("user", ["root; rm -rf /", "a b", "$(id)", ""])
    def test_rejects_unsafe_user(self, user):
        with pytest.raises(ValueError):
            ssh_key_inject_script(PUB, user)

    def test_rejects_quote_in_key(self):
        with pytest.raises(ValueError):
            ssh_key_inject_script("ssh-ed25519 AAAA' ; id ; '", "root")


def test_auth_failure_detection_and_hint():
    assert is_auth_failure("[ERROR] SSH to 10.0.0.9 failed: Permission denied for user dmp on host 10.0.0.9")
    assert not is_auth_failure("E: Could not get lock /var/lib/dpkg/lock")
    hint = auth_failure_hint("dmp", "app")
    assert "'dmp'" in hint and "guest_users.yaml" in hint and "atc push-key app -y" in hint
