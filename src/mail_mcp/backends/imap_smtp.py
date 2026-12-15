"""Ящик через IMAP (чтение, флаги, папки) и SMTP (отправка)."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from email.message import EmailMessage
from typing import Any

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError
from imapclient.imapclient import DRAFT, DRAFTS, SEEN, SENT

from .. import compose, imap, smtp
from ..config import Account, Config
from ..errors import MailError
from .base import MessageId, MoveResult, Query, SendResult


def _uid(value: MessageId) -> int:
    if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
        return int(value)
    raise MailError(f"UID в IMAP-ящике — число, а пришло {value!r}. Возьми его из search_emails этого ящика.")


class ImapSmtpMailbox:
    def __init__(self, account: Account, config: Config) -> None:
        self.account = account
        self.config = config
        self._stack = ExitStack()
        self._client: IMAPClient | None = None

    @property
    def client(self) -> IMAPClient:
        if self._client is None:  # отправка без append_to_sent обходится вовсе без IMAP
            self._client = self._stack.enter_context(imap.connect(self.account, self.config))
        return self._client

    def close(self) -> None:
        self._stack.close()

    def list_folders(self) -> list[dict[str, Any]]:
        return imap.list_folders(self.client)

    def resolve_folder(self, folder: str) -> str:
        return imap.resolve_folder(self.client, folder)

    def search(self, folder: str, query: Query, limit: int) -> tuple[list[dict[str, Any]], int]:
        criteria = imap.build_criteria(
            query=query.text, sender=query.sender, recipient=query.recipient, subject=query.subject,
            since=query.since, before=query.before, unread_only=query.unread_only,
            gmail=self.account.gmail_extensions,
        )
        uids, total = imap.search(self.client, folder, criteria, limit)
        return imap.fetch_summaries(self.client, uids), total

    def fetch(self, folder: str, uid: MessageId) -> tuple[bytes, datetime | None]:
        return imap.fetch_raw(self.client, folder, _uid(uid))

    def set_flags(self, folder: str, uids: list[MessageId], *, read: bool | None, starred: bool | None) -> None:
        imap.set_flags(self.client, folder, [_uid(u) for u in uids], read=read, starred=starred)

    def move(self, folder: str, uids: list[MessageId], target: str) -> MoveResult:
        moved, missing = imap.move(self.client, folder, [_uid(u) for u in uids], target)
        return MoveResult(target, list(moved), list(missing))

    def archive(self, folder: str, uids: list[MessageId]) -> MoveResult:
        return self.move(folder, uids, imap.archive_folder(self.client, self.account))

    def save_draft(self, msg: EmailMessage) -> str:
        drafts = imap.special_folder(self.client, DRAFTS)
        if not drafts:
            raise MailError(f"{self.account.name}: не нашёл папку черновиков на сервере")
        imap.append(self.client, drafts, compose.to_bytes(msg), [DRAFT, SEEN])
        return drafts

    def send(self, msg: EmailMessage) -> SendResult:
        result = SendResult(refused=smtp.send(self.account, self.config, msg))
        if self.account.append_to_sent:  # Gmail/Microsoft кладут копию сами, остальным помогаем
            try:
                if sent := imap.special_folder(self.client, SENT):
                    imap.append(self.client, sent, compose.to_bytes(msg), [SEEN])
                    result.saved_to = sent
                else:
                    result.warning = "Отправлено, но папка «Отправленные» не найдена — копия не сохранена"
            except (MailError, IMAPClientError, OSError) as e:
                result.warning = f"Отправлено, но копию в «Отправленные» сохранить не удалось: {e}"
        return result
