"""Общий интерфейс ящика.

Сводка письма (search) у всех реализаций одинаковая:
    {"uid", "date", "from", "to", "subject", ["cc"], "unread", "starred", "size_kb"}
где date — время получения сервером ("YYYY-MM-DD HH:MM", локальное), а не заголовок Date.
uid — IMAP UID (число, действителен только в своей папке) или id сообщения Gmail API / Graph
(строка, действителен во всём ящике).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from email.message import EmailMessage
from typing import Any, Protocol

from ..config import Account, Config

MessageId = int | str


@dataclass(frozen=True)
class Query:
    text: str = ""  # свободный текст; у Gmail (IMAP с X-GM-RAW и Gmail API) — синтаксис поиска Gmail
    sender: str | None = None
    recipient: str | None = None
    subject: str | None = None
    since: date | None = None  # получено в этот день или позже
    before: date | None = None  # получено строго раньше
    unread_only: bool = False


@dataclass
class SendResult:
    refused: dict[str, str] = field(default_factory=dict)  # адрес → причина отказа
    saved_to: str | None = None  # папка, где лежит копия отправленного (кто бы её туда ни положил)
    warning: str | None = None


@dataclass
class MoveResult:
    target: str
    moved: list[MessageId]
    missing: list[MessageId] = field(default_factory=list)  # таких писем в папке нет


class Mailbox(Protocol):
    account: Account

    def close(self) -> None: ...

    def list_folders(self) -> list[dict[str, Any]]:
        """[{"name": …, "special": "sent" | "drafts" | …}] — только папки, которые можно открыть."""
        ...

    def resolve_folder(self, folder: str) -> str:
        """Человеческое имя ("inbox", "отправленные", "archive") или имя из list_folders → настоящее."""
        ...

    def search(self, folder: str, query: Query, limit: int) -> tuple[list[dict[str, Any]], int]:
        """Сводки самых новых (по времени получения) подходящих писем и общее число совпадений."""
        ...

    def fetch(self, folder: str, uid: MessageId) -> tuple[bytes, datetime | None]:
        """Письмо целиком (RFC 822) и время получения. Не помечает письмо прочитанным."""
        ...

    def set_flags(self, folder: str, uids: list[MessageId], *, read: bool | None, starred: bool | None) -> None: ...

    def move(self, folder: str, uids: list[MessageId], target: str) -> MoveResult: ...

    def archive(self, folder: str, uids: list[MessageId]) -> MoveResult:
        """Убрать из входящих, не удаляя: Gmail — снять ярлык «Входящие», остальные — папка Archive."""
        ...

    def save_draft(self, msg: EmailMessage) -> str:
        """Положить письмо в черновики; вернуть имя папки."""
        ...

    def send(self, msg: EmailMessage) -> SendResult: ...


@contextmanager
def open_mailbox(account: Account, config: Config) -> Iterator[Mailbox]:
    """Соединение открывается лениво и закрывается на выходе из with."""
    box: Mailbox
    if account.api == "gmail":
        from .gmail_api import GmailApiMailbox

        box = GmailApiMailbox(account, config)
    elif account.api == "graph":
        from .graph import GraphMailbox

        box = GraphMailbox(account, config)
    else:
        from .imap_smtp import ImapSmtpMailbox

        box = ImapSmtpMailbox(account, config)
    try:
        yield box
    finally:
        box.close()
