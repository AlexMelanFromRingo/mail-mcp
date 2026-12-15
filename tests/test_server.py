"""Поведение MCP-инструментов без сети: in-process клиент, сеть заменена заглушками."""

from __future__ import annotations

import json
import smtplib
from datetime import datetime, timedelta, timezone

import pytest

from mail_mcp import credentials, server, smtp
from mail_mcp.config import load_config
from mail_mcp.errors import MailError

CONFIG = """
default = "main"

[accounts.main]
email = "me@example.com"
provider = "custom"
imap_host = "127.0.0.1"
smtp_host = "127.0.0.1"
imap_security = "none"
smtp_security = "none"
append_to_sent = false

[accounts.student]
email = "me@uni.test"
provider = "custom"
imap_host = "127.0.0.1"
smtp_host = "127.0.0.1"
imap_security = "none"
smtp_security = "none"
read_only = true
aliases = ["студенческая"]
"""

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text(CONFIG, encoding="utf-8")
    return load_config()


@pytest.fixture
async def client(config):
    from mcp import Client

    async with Client(server.mcp) as c:
        yield c


async def call(client, tool: str, **arguments):
    result = await client.call_tool(tool, arguments)
    text = "".join(getattr(part, "text", "") for part in result.content)
    return result.is_error, (text if result.is_error else (result.structured_content or json.loads(text)))


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("send_email", {"to": "x@y.ru", "subject": "s", "body": "b"}),
        ("save_draft", {"to": "x@y.ru", "subject": "s", "body": "b"}),
        ("mark_emails", {"uids": [1], "read": True}),
    ],
)
async def test_read_only_account_refuses_writes_before_touching_the_network(client, monkeypatch, tool, arguments):
    def no_network(*_args, **_kwargs):
        raise AssertionError("сеть не должна вызываться")

    monkeypatch.setattr(smtp, "send", no_network)
    monkeypatch.setattr(server.imap, "connect", no_network)
    is_error, text = await call(client, tool, account="студенческая", **arguments)
    assert is_error and "только для чтения" in text


async def test_list_accounts_shows_read_only(client):
    _, data = await call(client, "list_accounts")
    assert {a["name"]: a["read_only"] for a in data["accounts"]} == {"main": False, "student": True}


async def test_partial_delivery_is_not_reported_as_sent(client, monkeypatch):
    monkeypatch.setattr(smtp, "send", lambda *_: {"bad@y.ru": "550 No such user"})
    is_error, data = await call(client, "send_email", account="main", to="ok@y.ru, bad@y.ru", subject="s", body="b")
    assert not is_error
    assert data["status"] == "partially_sent"
    assert data["refused_recipients"] == {"bad@y.ru": "550 No such user"}
    assert "bad@y.ru" in data["warning"]


async def test_full_delivery_is_sent(client, monkeypatch):
    monkeypatch.setattr(smtp, "send", lambda *_: {})
    _, data = await call(client, "send_email", account="main", to="ok@y.ru", subject="s", body="b")
    assert data["status"] == "sent" and "refused_recipients" not in data


async def test_unexpected_exception_reaches_the_model_with_its_type(client, monkeypatch):
    def boom():
        raise RuntimeError("что-то сломалось")

    monkeypatch.setattr(server, "load_config", boom)
    is_error, text = await call(client, "list_accounts")
    assert is_error and "RuntimeError" in text and "что-то сломалось" in text


def test_fan_out_isolates_a_crashing_account(config):
    def work(acc):
        if acc.name == "student":
            raise ValueError("битое письмо")
        return "ok"

    results, errors = server._fan_out(list(config.accounts.values()), work)
    assert results == {"main": "ok"}
    assert errors == {"student": "ValueError: битое письмо"}


def test_google_network_failure_is_a_readable_error(config, monkeypatch):
    from google.auth.exceptions import TransportError
    from google.oauth2.credentials import Credentials

    acc = config.accounts["main"]
    # google-auth хранит expiry в UTC без tz
    expired = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    data = {"google": {"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s", "expiry": expired}}

    def offline(self, request):
        raise TransportError("Name or service not known")

    monkeypatch.setattr(Credentials, "refresh", offline)
    with pytest.raises(MailError, match="нет сети"):
        credentials._google_access_token(acc, data)


@pytest.mark.parametrize(
    ("provider", "reply", "expected"),
    [
        ("microsoft", b"5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled", "SmtpClientAuthenticationDisabled"),
        ("custom", b"5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled", "Set-CASMailbox"),
        ("microsoft", b"5.7.3 Authentication unsuccessful", "устарел токен"),
        ("gmail", b"5.7.8 Username and Password not accepted", "mail-mcp login"),
    ],
)
def test_smtp_auth_failure_explains_the_cause(config, provider, reply, expected):
    from dataclasses import replace

    acc = replace(config.accounts["main"], provider=provider)
    error = smtp._auth_failed(acc, smtplib.SMTPAuthenticationError(535, reply))
    assert expected in str(error)
