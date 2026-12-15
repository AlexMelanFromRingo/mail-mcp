"""Хранилище секретов: файлы 0600 и шифрование ключом из системного keyring; права под api."""

from __future__ import annotations

import json
import stat

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError

from mail_mcp import credentials
from mail_mcp.config import load_config
from mail_mcp.errors import AuthError, ConfigError

CONFIG = """
default = "main"
{secrets}

[accounts.main]
email = "me@gmail.com"
provider = "gmail"
auth = "password"

[accounts.other]
email = "me@outlook.com"
provider = "custom"
imap_host = "imap.example.com"
smtp_host = "smtp.example.com"
"""


class MemoryKeyring(KeyringBackend):
    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}
        self.broken = False

    def get_password(self, service: str, username: str) -> str | None:
        if self.broken:
            raise KeyringError("locked")
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.broken:
            raise KeyringError("locked")
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


@pytest.fixture
def ring():
    previous = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


def _config(tmp_path, monkeypatch, backend: str):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    secrets = f'\n[secrets]\nbackend = "{backend}"\n'
    (tmp_path / "accounts.toml").write_text(CONFIG.format(secrets=secrets), encoding="utf-8")
    return load_config()


def test_file_backend_writes_private_json(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch, "file")
    acc = config.accounts["main"]
    credentials.save_secret(acc, {"password": "app-pass"}, config)
    path = tmp_path / "credentials" / "main.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert credentials.get_auth(acc, config).secret == "app-pass"


def test_keyring_backend_encrypts(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    acc = config.accounts["main"]
    credentials.save_secret(acc, {"password": "app-pass"}, config)
    sealed = tmp_path / "credentials" / "main.json.enc"
    assert sealed.exists() and not (tmp_path / "credentials" / "main.json").exists()
    assert b"app-pass" not in sealed.read_bytes()
    assert credentials.get_auth(acc, config).secret == "app-pass"
    assert credentials.has_credentials(acc, config)


def test_sealed_file_is_bound_to_its_account(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    credentials.save_secret(config.accounts["main"], {"password": "p"}, config)
    store = tmp_path / "credentials"
    (store / "main.json.enc").rename(store / "other.json.enc")
    with pytest.raises(AuthError, match="не расшифровывается"):
        credentials.load_secret(config.accounts["other"], config)


def test_tampered_file_is_rejected(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    acc = config.accounts["main"]
    credentials.save_secret(acc, {"password": "p"}, config)
    sealed = tmp_path / "credentials" / "main.json.enc"
    blob = bytearray(sealed.read_bytes())
    blob[-1] ^= 1
    sealed.write_bytes(bytes(blob))
    with pytest.raises(AuthError):
        credentials.load_secret(acc, config)
    assert not credentials.has_credentials(acc, config)


def test_lost_master_key_asks_to_log_in_again(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    acc = config.accounts["main"]
    credentials.save_secret(acc, {"password": "p"}, config)
    ring.store.clear()
    with pytest.raises(AuthError, match="mail-mcp login main"):
        credentials.load_secret(acc, config)


def test_unavailable_keyring_is_a_config_error(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    ring.broken = True
    with pytest.raises(ConfigError, match="backend = \"file\""):
        credentials.save_secret(config.accounts["main"], {"password": "p"}, config)


def test_migrate_between_backends(tmp_path, monkeypatch, ring):
    plain = _config(tmp_path, monkeypatch, "file")
    credentials.save_secret(plain.accounts["main"], {"password": "p"}, plain)

    sealed = _config(tmp_path, monkeypatch, "keyring")
    assert credentials.get_auth(sealed.accounts["main"], sealed).secret == "p"  # до миграции читается старый файл
    assert credentials.migrate_secrets(sealed) == ["main"]
    store = tmp_path / "credentials"
    assert sorted(p.name for p in store.iterdir()) == ["main.json.enc"]

    back = _config(tmp_path, monkeypatch, "file")
    assert credentials.migrate_secrets(back) == ["main"]
    assert sorted(p.name for p in store.iterdir()) == ["main.json"]
    assert json.loads((store / "main.json").read_text())["password"] == "p"


def test_delete_removes_both_forms(tmp_path, monkeypatch, ring):
    config = _config(tmp_path, monkeypatch, "keyring")
    acc = config.accounts["main"]
    credentials.save_secret(acc, {"password": "p"}, config)
    assert credentials.delete_secret(acc)
    assert not credentials.delete_secret(acc)


def test_secret_never_appears_in_repr():
    assert "hunter2" not in repr(credentials.AuthInfo("password", "u", "hunter2"))
