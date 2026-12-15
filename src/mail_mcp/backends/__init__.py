"""Доступ к ящику за одним интерфейсом: сервер не знает, IMAP/SMTP там, Gmail API или Graph."""

from .base import Mailbox, MessageId, MoveResult, Query, SendResult, open_mailbox

__all__ = ["Mailbox", "MessageId", "MoveResult", "Query", "SendResult", "open_mailbox"]
