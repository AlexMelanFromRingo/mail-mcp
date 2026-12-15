"""SMTP: отправка и проверка логина."""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage

from .config import Account, Config
from .credentials import AuthInfo, get_auth
from .errors import AuthError, MailError


def _xoauth2(auth: AuthInfo) -> Callable[..., str]:
    def respond(challenge: bytes | None = None) -> str:
        # При ошибке сервер присылает 334 с JSON-описанием — по протоколу отвечаем пустой строкой,
        # после чего придёт нормальный 535 и мы покажем понятную ошибку.
        if challenge:
            return ""
        return f"user={auth.username}\x01auth=Bearer {auth.secret}\x01\x01"

    return respond


def _open(account: Account) -> smtplib.SMTP:
    if account.smtp_security == "ssl":
        return smtplib.SMTP_SSL(
            account.smtp_host, account.smtp_port, timeout=30, context=ssl.create_default_context()
        )
    server = smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=30)
    if account.smtp_security == "starttls":
        server.starttls(context=ssl.create_default_context())
    return server


def _login(server: smtplib.SMTP, auth: AuthInfo) -> None:
    if auth.mechanism == "password":
        server.login(auth.username, auth.secret)
    else:
        server.auth("XOAUTH2", _xoauth2(auth), initial_response_ok=True)


def _text(value: bytes | str) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


_SMTP_AUTH_DISABLED = (
    "В Microsoft 365 отправка по SMTP AUTH выключается для тенанта или ящика "
    "(SmtpClientAuthenticationDisabled) — в вузовских тенантах это почти правило; чтение по IMAP "
    "при этом работает. Включить может только администратор: Set-CASMailbox -Identity <адрес> "
    "-SmtpClientAuthenticationDisabled $false. До тех пор: save_draft и отправка из Outlook вручную."
)


def _auth_failed(account: Account, error: smtplib.SMTPAuthenticationError) -> AuthError:
    raw = _text(error.smtp_error)
    where = f"{account.name}: SMTP {account.smtp_host}:{account.smtp_port} отклонил вход: {raw}."
    if "5.7.139" in raw or "SmtpClientAuthentication" in raw:
        return AuthError(f"{where} {_SMTP_AUTH_DISABLED}")
    if account.provider == "microsoft":
        return AuthError(
            f"{where} Возможные причины: устарел токен (mail-mcp login {account.name}) или "
            f"SMTP AUTH выключен. {_SMTP_AUTH_DISABLED}"
        )
    return AuthError(f"{where} Обнови: mail-mcp login {account.name}")


def _envelope_recipients(msg: EmailMessage) -> list[str]:
    return [
        address.addr_spec
        for name in ("To", "Cc", "Bcc")
        for value in msg.get_all(name, [])
        for address in value.addresses
    ]


def send(account: Account, config: Config, msg: EmailMessage) -> dict[str, str]:
    """Отправляет письмо. Возвращает получателей, которых сервер отклонил (обычно пусто)."""
    auth = get_auth(account, config)
    where = f"{account.name}: SMTP {account.smtp_host}:{account.smtp_port}"
    try:
        with _open(account) as server:
            _login(server, auth)
            refused = server.send_message(msg, to_addrs=_envelope_recipients(msg))
    except smtplib.SMTPAuthenticationError as e:
        raise _auth_failed(account, e) from e
    except smtplib.SMTPRecipientsRefused as e:
        raise MailError(f"{where}: сервер отклонил всех получателей: {e.recipients}") from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"{where}: {type(e).__name__}: {e}") from e
    return {addr: f"{code} {_text(reason)}" for addr, (code, reason) in refused.items()}


def check_login(account: Account, config: Config) -> None:
    auth = get_auth(account, config)
    try:
        with _open(account) as server:
            _login(server, auth)
    except smtplib.SMTPAuthenticationError as e:
        raise _auth_failed(account, e) from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"{account.name}: SMTP {account.smtp_host}:{account.smtp_port}: {e}") from e
