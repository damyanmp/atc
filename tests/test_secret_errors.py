"""Keyring failures become SecretStoreError with a fix, never a raw backend traceback."""
import keyring.errors
import pytest

import config
from config import SecretStoreError, keyring_error_hint, secret_delete, secret_set

MAC_25244 = "Can't store password on keychain: (-25244, 'Unknown Error')"


class FakeKeyring:
    """In-memory keyring; `fail_set` / `fail_delete` name accounts that refuse writes."""

    def __init__(self, fail_set=(), fail_delete=(), delete_exc=None):
        self.store: dict[str, str] = {}
        self.fail_set, self.fail_delete = set(fail_set), set(fail_delete)
        self.delete_exc = delete_exc

    def get_password(self, service, user):
        return self.store.get(user)

    def set_password(self, service, user, value):
        if user in self.fail_set:
            raise keyring.errors.PasswordSetError(MAC_25244)
        self.store[user] = value

    def delete_password(self, service, user):
        if user in self.fail_delete or user not in self.store:
            raise keyring.errors.PasswordDeleteError(self.delete_exc or "not found")
        del self.store[user]


@pytest.fixture
def kr(monkeypatch):
    def install(**kw):
        fake = FakeKeyring(**kw)
        for name in ("get_password", "set_password", "delete_password"):
            monkeypatch.setattr(config.keyring, name, getattr(fake, name))
        monkeypatch.setattr(config, "_maybe_init_encrypted_keyring", lambda: None)
        return fake
    return install


def test_set_ok(kr):
    fake = kr()
    secret_set("k1", "v")
    assert fake.store["k1"] == "v"
    assert "k1" in fake.store["__index__"]


def test_set_value_refused(kr):
    kr(fail_set={"k1"})
    with pytest.raises(SecretStoreError) as ei:
        secret_set("k1", "v")
    e = ei.value
    assert (e.op, e.item, e.done) == ("set", "k1", False)
    assert "Could not store" in e.summary()
    assert "security delete-generic-password -s atc -a k1" in e.hint()
    assert "atc secrets set k1" in e.hint()


def test_set_index_refused_after_value_stored(kr):
    fake = kr(fail_set={"__index__"})
    with pytest.raises(SecretStoreError) as ei:
        secret_set("k1", "v")
    e = ei.value
    assert fake.store["k1"] == "v"           # the secret itself was saved
    assert (e.item, e.done) == ("__index__", True)
    assert e.summary().startswith("Stored 'k1'")
    assert "-a __index__" in e.hint() and "atc secrets scan" in e.hint()


def test_delete_missing_returns_false(kr):
    kr()
    assert secret_delete("nope") is False


def test_delete_refused_is_not_reported_as_missing(kr):
    fake = kr(fail_delete={"k1"}, delete_exc="(-25244, 'Unknown Error')")
    fake.store["k1"] = "v"
    with pytest.raises(SecretStoreError) as ei:
        secret_delete("k1")
    assert (ei.value.op, ei.value.done) == ("delete", False)
    assert "-a k1" in ei.value.hint()


def test_delete_index_refused_after_secret_removed(kr):
    fake = kr()
    secret_set("k1", "v")
    fake.fail_set.add("__index__")
    with pytest.raises(SecretStoreError) as ei:
        secret_delete("k1")
    assert "k1" not in fake.store
    assert (ei.value.item, ei.value.done) == ("__index__", True)


def test_generic_hint_has_no_mac_advice():
    h = keyring_error_hint(keyring.errors.PasswordSetError("boom"))
    assert "security" not in h and "boom" in h


def test_main_prints_one_line_not_traceback(monkeypatch, capsys):
    import main

    class FakeApp:
        commands: dict = {}

        def __call__(self, *a, **k):
            raise SecretStoreError("set", "k1", "__index__", keyring.errors.PasswordSetError(MAC_25244), True)

    monkeypatch.setattr(main.sys, "argv", ["atc", "auth"])   # skip the PIN gate
    monkeypatch.setattr("typer.main.get_command", lambda app: FakeApp())
    with pytest.raises(SystemExit) as ei:
        main.main()
    assert ei.value.code == 1
    out, err = capsys.readouterr()
    assert "Traceback" not in err and "Stored 'k1'" in err and "atc secrets scan" in err
