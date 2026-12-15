"""Ящик через Gmail API: ярлыки вместо папок, id писем — строки, общие для всего ящика.

Зачем, если есть IMAP: Gmail API работает с узкими правами (gmail.modify без безвозвратного
удаления, gmail.readonly для read_only-ящиков), а IMAP Gmail требует полный доступ mail.google.com.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time
from email.message import EmailMessage
from email.parser import Parser
from email.policy import default as default_policy
from typing import Any, TypeVar

from imapclient.imapclient import ALL, ARCHIVE, DRAFTS, FLAGGED, JUNK, SENT, TRASH

from .. import compose, imap
from ..config import Account, Config
from ..errors import MailError
from .base import MessageId, MoveResult, Query, SendResult
from .http import ApiSession

API = "https://gmail.googleapis.com/gmail/v1/users/me"
UPLOAD = "https://gmail.googleapis.com/upload/gmail/v1/users/me"
ALL_MAIL = "ALL"  # не ярлык: «вся почта» — без фильтра по ярлыку (спам и корзина не входят)

_SPECIAL = {"INBOX": "inbox", "SENT": "sent", "DRAFT": "drafts", "SPAM": "spam", "TRASH": "trash",
            "STARRED": "starred", "IMPORTANT": "important"}
_FLAG_LABELS = {SENT: "SENT", DRAFTS: "DRAFT", JUNK: "SPAM", TRASH: "TRASH", ALL: ALL_MAIL, ARCHIVE: ALL_MAIL,
                FLAGGED: "STARRED", imap.IMPORTANT: "IMPORTANT"}
_NOT_FOLDERS = {"UNREAD", "CHAT"}
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_METADATA = [("format", "metadata"), *(("metadataHeaders", h) for h in ("From", "To", "Cc", "Subject"))]

T = TypeVar("T")
R = TypeVar("R")


def _id(value: MessageId) -> str:
    text = str(value).strip()
    if not _ID.fullmatch(text):
        raise MailError(f"Неверный id письма Gmail: {value!r}. Возьми его из search_emails этого ящика.")
    return text


def _received(message: dict[str, Any]) -> datetime | None:
    """internalDate — миллисекунды эпохи, время получения Gmail; локальное время без tz, как у IMAP."""
    try:
        return datetime.fromtimestamp(int(message["internalDate"]) / 1000)
    except (KeyError, TypeError, ValueError):
        return None


def _epoch(day: Any) -> int:
    """Полночь по местному времени: after:/before: с датой Gmail понимает в часовом поясе США."""
    return int(datetime.combine(day, time.min).astimezone().timestamp())


def _term(value: str) -> str:
    value = value.replace('"', " ").strip()
    return f'"{value}"' if re.search(r"\s|[(){}:]", value) else value


def _parallel(fn: Callable[[T], R], items: list[T]) -> list[R]:
    if len(items) <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        return list(pool.map(fn, items))


class GmailApiMailbox:
    def __init__(self, account: Account, config: Config) -> None:
        self.account = account
        self.api = ApiSession(account, config, API, "Gmail API")
        self._labels: list[dict[str, Any]] | None = None

    def close(self) -> None:
        self.api.close()

    # --- ярлыки ---------------------------------------------------------------------

    def labels(self) -> list[dict[str, Any]]:
        if self._labels is None:
            self._labels = self.api.json("GET", "/labels").get("labels", [])
        return self._labels

    def _name(self, label_id: str) -> str:
        return next((label["name"] for label in self.labels() if label["id"] == label_id), label_id)

    def list_folders(self) -> list[dict[str, Any]]:
        folders: list[dict[str, Any]] = [{"name": ALL_MAIL, "special": "all"}]
        ordered = sorted(self.labels(), key=lambda label: (label.get("type") != "system", label["name"].casefold()))
        for label in ordered:
            if label["id"] in _NOT_FOLDERS or label["id"].startswith("CATEGORY_"):
                continue  # категории ищутся через query: category:promotions
            item: dict[str, Any] = {"name": label["name"]}
            if special := _SPECIAL.get(label["id"]):
                item["special"] = special
            folders.append(item)
        return folders

    def resolve_folder(self, folder: str) -> str:
        key = folder.strip().casefold()
        if key in ("", "inbox", "входящие", "вхідні"):
            return "INBOX"
        if flag := imap.FOLDER_ALIASES.get(key):
            return _FLAG_LABELS[flag]
        if key == ALL_MAIL.casefold():
            return ALL_MAIL
        for label in self.labels():
            if folder.strip() == label["id"] or key == label["name"].casefold():
                return label["id"]
        raise MailError(f"В ящике {self.account.name!r} нет ярлыка {folder!r}. Доступные — через list_folders.")

    # --- чтение ---------------------------------------------------------------------

    def search(self, folder: str, query: Query, limit: int) -> tuple[list[dict[str, Any]], int]:
        terms = [query.text.strip()] if query.text.strip() else []
        for prefix, value in (("from", query.sender), ("to", query.recipient), ("subject", query.subject)):
            if value and value.strip():
                terms.append(f"{prefix}:{_term(value)}")
        if query.since:
            terms.append(f"after:{_epoch(query.since)}")
        if query.before:
            terms.append(f"before:{_epoch(query.before)}")
        if query.unread_only:
            terms.append("is:unread")
        params: list[tuple[str, Any]] = [("q", " ".join(terms)), ("maxResults", limit)]
        if folder != ALL_MAIL:
            params.append(("labelIds", folder))
        if folder in ("SPAM", "TRASH"):
            params.append(("includeSpamTrash", "true"))
        data = self.api.json("GET", "/messages", params=params)
        ids = [m["id"] for m in data.get("messages", [])][:limit]

        def summary(message_id: str) -> dict[str, Any] | None:
            message = self.api.json("GET", f"/messages/{message_id}", params=_METADATA, missing_ok=True)
            return self._summary(message) if message else None  # удалили между list и get

        found = [s for s in _parallel(summary, ids) if s]
        found.sort(key=lambda m: (m["date"] or "", m["uid"]), reverse=True)
        # resultSizeEstimate — оценка Gmail, а не точное число
        return found, int(data.get("resultSizeEstimate", len(found)))

    def _summary(self, message: dict[str, Any]) -> dict[str, Any]:
        headers = "".join(
            f"{h['name']}: {re.sub(r'[\r\n]+', ' ', str(h.get('value', '')))}\n"
            for h in message.get("payload", {}).get("headers", [])
        )
        parsed = Parser(policy=default_policy).parsestr(headers + "\n", headersonly=True)
        labels = set(message.get("labelIds", []))
        return {
            "uid": message["id"],
            "date": compose.format_received(_received(message)),
            **compose.summarize_headers(parsed),  # type: ignore[arg-type]
            "unread": "UNREAD" in labels,
            "starred": "STARRED" in labels,
            "size_kb": round(int(message.get("sizeEstimate", 0)) / 1024, 1),
        }

    def fetch(self, folder: str, uid: MessageId) -> tuple[bytes, datetime | None]:
        message = self.api.json("GET", f"/messages/{_id(uid)}", params={"format": "raw"}, missing_ok=True)
        if not message:
            raise MailError(f"Письма {uid} нет в ящике {self.account.name!r} (удалено?). Найди его заново через search_emails.")
        raw = base64.urlsafe_b64decode(message["raw"] + "=" * (-len(message["raw"]) % 4))
        return raw, _received(message)

    # --- изменения ------------------------------------------------------------------

    def _modify(self, ids: list[str], add: Iterable[str] = (), remove: Iterable[str] = ()) -> None:
        add, remove = list(add), list(remove)
        if ids and (add or remove):
            self.api.request("POST", "/messages/batchModify",
                             json={"ids": ids, "addLabelIds": add, "removeLabelIds": remove})

    def _present(self, ids: list[str], folder: str | None) -> tuple[list[str], list[str]]:
        """Какие письма есть (и, если folder задан, лежат в нём), а каких нет."""

        def labels(message_id: str) -> set[str] | None:
            message = self.api.json("GET", f"/messages/{message_id}", params={"format": "minimal"}, missing_ok=True)
            return set(message.get("labelIds", [])) if message else None

        present, missing = [], []
        for message_id, found in zip(ids, _parallel(labels, ids), strict=True):
            ok = found is not None and (folder in (None, ALL_MAIL) or folder in found)
            (present if ok else missing).append(message_id)
        return present, missing

    def set_flags(self, folder: str, uids: list[MessageId], *, read: bool | None, starred: bool | None) -> None:
        add, remove = [], []
        if read is not None:
            (remove if read else add).append("UNREAD")
        if starred is not None:
            (add if starred else remove).append("STARRED")
        self._modify([_id(u) for u in uids], add, remove)

    def move(self, folder: str, uids: list[MessageId], target: str) -> MoveResult:
        if target == folder:
            raise MailError(f"Письма уже в {self._name(target)!r}")
        present, missing = self._present([_id(u) for u in uids], folder)
        if target == "TRASH":
            for message_id in present:  # ярлык TRASH через batchModify не ставится
                self.api.request("POST", f"/messages/{message_id}/trash")
        else:
            if folder == "TRASH":
                for message_id in present:
                    self.api.request("POST", f"/messages/{message_id}/untrash")
            remove = [] if folder in (ALL_MAIL, "TRASH") else [folder]
            self._modify(present, [] if target == ALL_MAIL else [target], remove)
        return MoveResult(self._name(target), list(present), list(missing))

    def archive(self, folder: str, uids: list[MessageId]) -> MoveResult:
        """В Gmail архив — это просто письмо без ярлыка «Входящие»."""
        present, missing = self._present([_id(u) for u in uids], None)
        self._modify(present, remove=["INBOX"])
        return MoveResult(ALL_MAIL, list(present), list(missing))

    # --- отправка -------------------------------------------------------------------

    def _thread_of(self, msg: EmailMessage) -> str | None:
        """Ответ попадает в ветку, только если указать threadId исходного письма."""
        reference = str(msg.get("In-Reply-To") or "").strip().strip("<>")
        if not reference:
            return None
        data = self.api.json("GET", "/messages", params={"q": f"rfc822msgid:{reference}", "maxResults": 1,
                                                          "includeSpamTrash": "true"})
        found = data.get("messages") or []
        return found[0].get("threadId") if found else None

    def _upload(self, path: str, metadata: dict[str, Any], raw: bytes) -> dict[str, Any]:
        """multipart-загрузка: письмо до 35 МБ, а не 5 МБ, как у JSON с полем raw."""
        boundary = f"mail-mcp-{secrets.token_hex(16)}"
        head = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n"
        ).encode()
        return self.api.json(
            "POST", UPLOAD + path, params={"uploadType": "multipart"},
            data=head + raw + f"\r\n--{boundary}--\r\n".encode(),
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )

    def save_draft(self, msg: EmailMessage) -> str:
        message: dict[str, Any] = {}
        if thread := self._thread_of(msg):
            message["threadId"] = thread
        self._upload("/drafts", {"message": message}, compose.to_bytes(msg))
        return "DRAFT"

    def send(self, msg: EmailMessage) -> SendResult:
        metadata: dict[str, Any] = {}
        if thread := self._thread_of(msg):
            metadata["threadId"] = thread
        # Bcc остаётся в письме: Gmail сам доставит скрытые копии и вырежет заголовок у получателей
        self._upload("/messages/send", metadata, compose.to_bytes(msg))
        # отказы получателей Gmail API сразу не сообщает — они придут письмом о недоставке
        return SendResult(saved_to="SENT")
