"""Поведение MCP-инструментов без сети: in-process клиент, сеть заменена заглушками."""

from __future__ import annotations

import json
import smtplib
from datetime import UTC, datetime, timedelta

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

[accounts.uni]
email = "me@cs.uni.test"
provider = "custom"
imap_host = "127.0.0.1"
smtp_host = "127.0.0.1"
imap_security = "none"
smtp_security = "none"
append_to_sent = false
allowed_recipients = ["@uni.test", "dean@other.test"]
confirm_send = "always"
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
        ("move_emails", {"uids": [1], "to_folder": "trash"}),
        ("archive_emails", {"uids": [1]}),
    ],
)
async def test_read_only_account_refuses_writes_before_touching_the_network(client, monkeypatch, tool, arguments):
    def no_network(*_args, **_kwargs):
        raise AssertionError("сеть не должна вызываться")

    monkeypatch.setattr(smtp, "send", no_network)
    monkeypatch.setattr(server, "open_mailbox", no_network)
    is_error, text = await call(client, tool, account="студенческая", **arguments)
    assert is_error and "только для чтения" in text


async def test_list_accounts_shows_read_only(client):
    _, data = await call(client, "list_accounts")
    assert {a["name"]: a["read_only"] for a in data["accounts"]} == {"main": False, "student": True, "uni": False}
    assert next(a for a in data["accounts"] if a["name"] == "uni")["allowed_recipients"] == ["@uni.test", "dean@other.test"]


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
    assert results == {"main": "ok", "uni": "ok"}
    assert errors == {"student": "ValueError: битое письмо"}


def test_google_network_failure_is_a_readable_error(config, monkeypatch):
    from google.auth.exceptions import TransportError
    from google.oauth2.credentials import Credentials

    acc = config.accounts["main"]
    # google-auth хранит expiry в UTC без tz
    expired = (datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    data = {"google": {"token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s", "expiry": expired}}

    def offline(self, request):
        raise TransportError("Name or service not known")

    monkeypatch.setattr(Credentials, "refresh", offline)
    with pytest.raises(MailError, match="нет сети"):
        credentials._google_access_token(acc, None, data)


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


# --- белый список получателей, подтверждение отправки, вложения -----------------------


@pytest.mark.parametrize(
    ("address", "allowed"),
    [
        ("prof@uni.test", True),
        ("Prof@CS.Uni.Test", True),  # поддомен, регистр не важен
        ("dean@other.test", True),
        ("someone@other.test", False),
        ("x@evil-uni.test", False),  # похожий домен — не поддомен
        ("x@uni.test.evil.com", False),
    ],
)
def test_recipient_allowlist(address, allowed):
    assert server.recipient_allowed(address, ("@uni.test", "dean@other.test")) is allowed


def _capture_send(monkeypatch) -> list:
    sent = []
    monkeypatch.setattr(smtp, "send", lambda acc, config, msg: sent.append(msg) or {})
    return sent


async def test_allowlist_blocks_before_sending(client, monkeypatch):
    sent = _capture_send(monkeypatch)
    is_error, text = await call(client, "send_email", account="main", to="a@uni.test", subject="s", body="b")
    assert not is_error  # у main ограничений нет
    is_error, text = await call(
        client, "send_email", account="uni", to="prof@uni.test", bcc="leak@evil.test", subject="s", body="b"
    )
    assert is_error and "leak@evil.test" in text and "не отправлено" in text
    assert len(sent) == 1


async def test_allowlist_applies_to_drafts(client, monkeypatch):
    monkeypatch.setattr(server, "open_mailbox", lambda *_: pytest.fail("черновик не должен сохраняться"))
    is_error, text = await call(client, "save_draft", account="uni", to="x@evil.test", subject="s", body="b")
    assert is_error and "x@evil.test" in text


def _elicitation(action: str, confirm: bool = True):
    from mcp_types import ElicitResult

    seen = []

    async def callback(context, params):
        seen.append(params.message)
        return ElicitResult(action=action, content={"confirm": confirm} if action == "accept" else None)

    return callback, seen


# legacy — elicitation отдельным запросом посреди вызова (stdio, протоколы до 2026-07-28);
# auto — InputRequiredResult и повторный вызов (2026-07-28 и новее)
MODES = pytest.mark.parametrize("mode", ["legacy", "auto"])


async def _client_with(callback, mode):
    from mcp import Client

    return Client(server.mcp, elicitation_callback=callback, mode=mode)


@MODES
@pytest.mark.parametrize(("action", "confirm"), [("decline", True), ("cancel", True), ("accept", False)])
async def test_declined_confirmation_does_not_send(config, monkeypatch, action, confirm, mode):
    sent = _capture_send(monkeypatch)
    callback, seen = _elicitation(action, confirm)
    async with await _client_with(callback, mode) as c:
        is_error, text = await call(c, "send_email", account="uni", to="prof@uni.test", subject="Курсовая", body="Текст")
    assert is_error and "НЕ отправлено" in text
    assert sent == []
    assert "Кому: prof@uni.test" in seen[0] and "Курсовая" in seen[0] and "Текст" in seen[0]


@MODES
async def test_confirmed_message_is_sent(config, monkeypatch, mode):
    sent = _capture_send(monkeypatch)
    callback, _ = _elicitation("accept")
    async with await _client_with(callback, mode) as c:
        is_error, data = await call(c, "send_email", account="uni", to="prof@uni.test", subject="s", body="b")
    assert not is_error and data["status"] == "sent" and data["confirmed_by_user"] is True
    assert len(sent) == 1


async def test_confirmation_shows_the_whole_text_and_real_addresses(config, monkeypatch):
    sent = _capture_send(monkeypatch)
    callback, seen = _elicitation("accept")
    body = "Добрый день!" + "\n" * 40 + "x" * 2500 + "\u200b" + "SECRET-TAIL"
    async with await _client_with(callback, "auto") as c:
        is_error, _ = await call(
            c, "send_email", account="uni", to='"prof@uni.test" <evil@uni.test>', subject="Курсовая", body=body
        )
    assert not is_error and len(sent) == 1
    question = seen[0]
    assert "Кому: evil@uni.test (имя: «prof@uni.test»)" in question  # настоящий адрес — первым
    assert "SECRET-TAIL" in question and "⟨U+200B⟩" in question  # ничего не обрезано и не спрятано
    assert "[… 39 пустых строк …]" in question
    assert f"{len(body)} знаков" in question and len(question) <= server.PREVIEW_MAX_CHARS


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("\u3164" * 5, "⟨U+3164⟩"),  # хангыльский заполнитель: буква, а рисуется пустотой
        ("\u2800" * 5, "⟨U+2800⟩"),  # пустая клетка Брайля
        ("\uffa0\u115f", "⟨U+FFA0⟩⟨U+115F⟩"),
        ("a" + "\u0301" * 8, "a\u0301\u0301\u0301⟨U+0301⟩"),  # zalgo: три диакритики оставляем, дальше — коды
        ("\u0301x", "⟨U+0301⟩x"),  # диакритика без буквы
        ("e\u20dd", "e⟨U+20DD⟩"),  # обводящий знак рисует круг поверх соседних строк
        ("a\ufe00\ufe0f", "a⟨U+FE00⟩⟨U+FE0F⟩"),  # селекторы начертания: по байту на символ
        ("a\U000e0100\U000e01ef", "a⟨U+E0100⟩⟨U+E01EF⟩"),
        ("\u2764\ufe0f", "\u2764⟨U+FE0F⟩"),  # даже после эмодзи: иначе бит «есть / нет» на каждом
        ("x\u180b\u180f", "x⟨U+180B⟩⟨U+180F⟩"),  # монгольские селекторы
        ("\U000e0041\U000e007f", "⟨U+E0041⟩⟨U+E007F⟩"),  # символы-теги
    ],
)
def test_preview_escapes_characters_that_render_blank(text, shown):
    assert shown in server._visible(f"Привет\n{text}\nхвост")


def test_preview_keeps_ordinary_accents():
    assert server._visible("Ки\u0306ев, café, Ð̃") == "Ки\u0306ев, café, Ð̃"


def _original(monkeypatch) -> None:
    from email.message import EmailMessage

    from mail_mcp import compose

    msg = EmailMessage()
    msg["From"], msg["To"], msg["Cc"] = "dean@uni.test", "me@cs.uni.test", "secretary@uni.test"
    msg["Subject"], msg["Date"], msg["Message-ID"] = "Приказ о стипендии", "Mon, 14 Dec 2026 10:00:00 +0200", "<1@uni.test>"
    msg.set_content("Конфиденциально: список на отчисление.")
    monkeypatch.setattr(server, "_fetch", lambda *_: ("INBOX", compose.parse_message(msg.as_bytes()), None))


@pytest.mark.parametrize(
    ("to", "outsiders"), [(None, None), ("secretary@uni.test", None), ("leak@uni.test", "leak@uni.test")]
)
async def test_confirmation_names_the_quoted_message_and_warns_about_outsiders(config, monkeypatch, to, outsiders):
    _capture_send(monkeypatch)
    _original(monkeypatch)
    callback, seen = _elicitation("decline")
    arguments = {"account": "uni", "reply_to_uid": 7, "body": "Спасибо!"} | ({"to": to} if to else {})
    async with await _client_with(callback, "auto") as c:
        await call(c, "send_email", **arguments)
    assert "Ответ на письмо от dean@uni.test, «Приказ о стипендии»" in seen[0]
    assert "цитату этого письма" in seen[0]
    if outsiders:
        assert f"не было в исходной переписке: {outsiders}" in seen[0]
    else:
        assert "⚠" not in seen[0]


@pytest.mark.parametrize(
    "body",
    [
        "a" * server.PREVIEW_MAX_CHARS,  # длиннее, чем клиент Claude покажет
        "\u200b" * 600,  # сам текст короткий, но с метками невидимых символов окно переполнится
        "строка\n" * server.PREVIEW_MAX_LINES,  # окно уедет за экран терминала
    ],
    ids=["chars", "markers", "lines"],
)
async def test_text_too_long_to_show_is_not_offered_for_sending(config, monkeypatch, body):
    sent = _capture_send(monkeypatch)
    callback, seen = _elicitation("accept")
    async with await _client_with(callback, "auto") as c:
        is_error, text = await call(
            c, "send_email", account="uni", to="prof@uni.test", subject="s", body=body
        )
    assert is_error and "save_draft" in text and "НЕ отправлено" in text
    assert seen == [] and sent == []  # даже не спрашиваем: частичный показ хуже отказа


async def test_auto_mode_without_elicitation_says_it_was_not_confirmed(client, monkeypatch, caplog):
    sent = _capture_send(monkeypatch)
    is_error, data = await call(client, "send_email", account="main", to="a@x.test", subject="s", body="b")
    assert not is_error and len(sent) == 1
    assert "confirmed_by_user" not in data and "окно подтверждения" in data["not_confirmed"]
    assert "without user confirmation" in caplog.text


async def test_always_confirm_refuses_clients_without_elicitation(client, monkeypatch):
    sent = _capture_send(monkeypatch)
    is_error, text = await call(client, "send_email", account="uni", to="prof@uni.test", subject="s", body="b")
    assert is_error and "elicitation" in text and sent == []


@pytest.fixture
def documents(tmp_path, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")  # вне папки конфигурации: её файлы прикладывать запрещено
    (home / "Documents").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("SECRET KEY")
    (home / "Documents" / ".env").write_text("TOKEN=1")
    (home / "Documents" / "cv.pdf").write_bytes(b"%PDF-1.4 fake")
    (home / "Documents" / "link-to-key").symlink_to(home / ".ssh" / "id_ed25519")
    config_text = (tmp_path / "accounts.toml").read_text()
    (tmp_path / "accounts.toml").write_text(f'attachment_dirs = ["{home / "Documents"}"]\n' + config_text)
    return home


@pytest.mark.parametrize(
    ("relative", "error"),
    [
        (".ssh/id_ed25519", "только файлы из"),
        ("Documents/.env", "скрытые"),
        ("Documents/link-to-key", "только файлы из"),  # симлинк наружу
        ("Documents/nope.pdf", "не найден"),
    ],
)
async def test_attachments_outside_allowed_folders_are_refused(client, monkeypatch, documents, relative, error):
    await _refused(client, monkeypatch, str(documents / relative), error)


async def test_mail_mcp_own_files_are_never_attached(client, monkeypatch, tmp_path):
    secret = tmp_path / "credentials" / "main.json"  # tmp_path — папка конфигурации в тестах
    secret.parent.mkdir(exist_ok=True)
    secret.write_text("{}")
    config_text = (tmp_path / "accounts.toml").read_text()
    (tmp_path / "accounts.toml").write_text(f'attachment_dirs = ["{tmp_path}"]\n' + config_text)
    await _refused(client, monkeypatch, str(secret), "конфиг и токены")


async def _refused(client, monkeypatch, path, error):
    sent = _capture_send(monkeypatch)
    is_error, text = await call(
        client, "send_email", account="main", to="a@b.test", subject="s", body="b", attachments=[path]
    )
    assert is_error and error in text and sent == []


async def test_attachment_from_allowed_folder_is_sent(client, monkeypatch, documents):
    sent = _capture_send(monkeypatch)
    is_error, data = await call(
        client, "send_email", account="main", to="a@b.test", subject="s", body="b",
        attachments=[str(documents / "Documents" / "cv.pdf")],
    )
    assert not is_error, data
    assert data["attachments"] == ["cv.pdf"]
    [part] = list(sent[0].iter_attachments())
    assert part.get_content_type() == "application/pdf" and part.get_content() == b"%PDF-1.4 fake"
