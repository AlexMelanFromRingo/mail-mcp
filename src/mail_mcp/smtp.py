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
        raise AuthError(f"{where} отклонил вход: {e.smtp_error!r}. Обнови: mail-mcp login {account.name}") from e
    except smtplib.SMTPRecipientsRefused as e:
        raise MailError(f"{where}: сервер отклонил всех получателей: {e.recipients}") from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"{where}: {type(e).__name__}: {e}") from e
    return {addr: f"{code} {reason!r}" for addr, (code, reason) in refused.items()}


def check_login(account: Account, config: Config) -> None:
    auth = get_auth(account, config)
    try:
        with _open(account) as server:
            _login(server, auth)
    except smtplib.SMTPAuthenticationError as e:
        raise AuthError(f"{account.name}: SMTP отклонил вход: {e.smtp_error!r}") from e
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"{account.name}: SMTP {account.smtp_host}:{account.smtp_port}: {e}") from e
