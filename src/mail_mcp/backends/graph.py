"""Ящик через Microsoft Graph (Microsoft 365, Exchange Online, Outlook.com).

id писем — строки, действительные во всём ящике. Заголовок Prefer: IdType="ImmutableId" делает их
неизменными и при переносе между папками, поэтому uid из search_emails остаётся верным и после
move_emails. Папка для Graph — well-known имя ("inbox", "sentitems", …) или id папки.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from email.headerregistry import Address
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

from imapclient.imapclient import ARCHIVE, DRAFTS, JUNK, SENT, TRASH

from .. import compose
from ..config import Account, Config
from ..errors import MailError
from ..imap import FOLDER_ALIASES
from .base import MessageId, MoveResult, Query, SendResult
from .http import ApiSession

GRAPH_URL = "https://graph.microsoft.com/v1.0"
SERVICE = "Microsoft Graph"
IMMUTABLE_IDS = {"Prefer": 'IdType="ImmutableId"'}

# SPECIAL-USE флаг IMAP → well-known имя папки Graph
_WELL_KNOWN = {SENT: "sentitems", DRAFTS: "drafts", JUNK: "junkemail", TRASH: "deleteditems", ARCHIVE: "archive"}
# well-known имя → метка special в list_folders (те же слова, что у IMAP и Gmail)
_SPECIAL = {
    "inbox": "inbox", "sentitems": "sent", "drafts": "drafts",
    "junkemail": "spam", "deleteditems": "trash", "archive": "archive",
}
_INBOX_NAMES = ("", "inbox", "входящие", "вхідні")

SUMMARY_FIELDS = "id,receivedDateTime,from,toRecipients,ccRecipients,subject,isRead,flag"
# размера в обычных свойствах Graph v1.0 нет — берём MAPI-свойство PR_MESSAGE_SIZE (0x0E08, байты)
SIZE_PROPERTY = "Integer 0x0E08"
SIZE_EXPAND = f"singleValueExtendedProperties($filter=id eq '{SIZE_PROPERTY}')"
FOLDER_FIELDS = "id,displayName,childFolderCount"
FOLDER_PAGE = 100
FOLDER_DEPTH = 3  # "Входящие/Курсы/2026" — глубже не спускаемся
MAX_FOLDERS = 500
# $search нельзя совмещать с $filter и $orderby: непрочитанные и порядок по времени получения
# досчитываем сами на этом окне (Graph отдаёт до 1000 результатов, отсортированных по времени отправки)
SEARCH_WINDOW = 250
# Предел запроса с MIME Microsoft не документирует; по отчётам 3–4 МБ (сверх — HTTP 413). MIME уходит в base64,
# а вложения в нём уже в base64: 1 МБ файла — это ~1,8 МБ запроса, то есть влезает примерно 2 МБ вложений
MAX_MIME_BASE64 = 4 * 1024 * 1024
_EARLIEST = "1900-01-01T00:00:00Z"

# id Graph — base64url; заодно не даёт протащить в путь запроса "/", "?" или ".."
_ID = re.compile(r"[A-Za-z0-9_=+-]{16,1024}")
_LINE_BREAKS = re.compile(r"\s*[\r\n]+\s*")


def _message_id(value: MessageId) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not _ID.fullmatch(text):
        raise MailError(
            f"Неверный id письма Microsoft Graph: {value!r}. Это строка из search_emails того же ящика "
            "(числовые uid бывают только у IMAP-ящиков)."
        )
    return text


def _message_ids(uids: list[MessageId]) -> list[str]:
    """Проверить все id до первого запроса, чтобы неверный не оставил операцию сделанной наполовину."""
    return [_message_id(u) for u in uids]


def _segment(value: str) -> str:
    return quote(value, safe="")


def _received(item: dict[str, Any]) -> datetime | None:
    """receivedDateTime (UTC) → локальное время без tz, как INTERNALDATE у IMAP."""
    try:
        return datetime.fromisoformat(item["receivedDateTime"]).astimezone().replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        return None


def _utc_midnight(day: date) -> str:
    """Начало дня по местному времени в UTC: так же, как SINCE/BEFORE в IMAP и after:/before: в Gmail."""
    return datetime.combine(day, time.min).astimezone().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _one_line(value: str) -> str:
    return _LINE_BREAKS.sub(" ", value).strip()


def _address(recipient: dict[str, Any] | None) -> str:
    email = (recipient or {}).get("emailAddress") or {}
    name = _one_line(str(email.get("name") or ""))
    addr = _one_line(str(email.get("address") or ""))
    if not name or name.casefold() == addr.casefold():
        return addr or name  # Graph подставляет адрес вместо пустого имени
    if not addr:
        return name
    try:
        return str(Address(display_name=name, addr_spec=addr))  # как в заголовке у IMAP-ящиков
    except (ValueError, IndexError):
        return f"{name} <{addr}>"  # внутренние адреса Exchange без @ (/O=EXCHANGELABS/…)


def _addresses(recipients: list[dict[str, Any]] | None) -> str:
    return ", ".join(a for a in map(_address, recipients or []) if a)


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    # Graph отдаёт адреса уже разобранными; собираем их в тот же вид, что compose.summarize_headers.
    # Через парсер заголовков не гоним: он калечит внутренние адреса Exchange без @.
    headers: dict[str, Any] = {
        "from": _address(item.get("from")),
        "to": _addresses(item.get("toRecipients")),
        "subject": _one_line(item.get("subject") or ""),
    }
    if cc := _addresses(item.get("ccRecipients")):
        headers["cc"] = cc
    return {
        "uid": item["id"],
        "date": compose.format_received(_received(item)),
        **headers,
        "unread": item.get("isRead") is False,
        "starred": (item.get("flag") or {}).get("flagStatus") == "flagged",
        "size_kb": _size_kb(item),
    }


def _size_kb(item: dict[str, Any]) -> float | None:
    """Graph пишет id свойства по-своему: "Integer 0xe08", а бывает и "Long 0xe08" (64-битный
    PidTagMessageSizeExtended с тем же номером), поэтому сравниваем номер, а не строку."""
    for prop in item.get("singleValueExtendedProperties") or []:
        kind, _, tag = str(prop.get("id", "")).partition(" ")
        try:
            if kind.lower() in ("integer", "long") and int(tag, 16) == 0x0E08:
                return round(int(prop["value"]) / 1024, 1)
        except (KeyError, TypeError, ValueError):
            return None
    return None


def _kql_phrase(value: str | None) -> str | None:
    """Пользовательский текст → фраза KQL в кавычках. Экранировать кавычку внутри фразы KQL не умеет,
    поэтому " и \\ заменяются пробелом: поиск всё равно режет текст на слова по знакам препинания,
    а выйти из фразы и дописать свои операторы (OR, from:) так нельзя."""
    text = " ".join(re.sub(r'["\\]', " ", value or "").split())
    return f'"{text}"' if text else None


def _kql(query: Query) -> str:
    """Строка KQL для $search; пустая, если искать нечего, кроме дат и непрочитанных (тогда хватит $filter)."""
    terms = []
    for prefix, value in (("from:", query.sender), ("to:", query.recipient), ("subject:", query.subject), ("", query.text)):
        if phrase := _kql_phrase(value):
            terms.append(prefix + phrase)
    if not terms:
        return ""
    if query.since:
        terms.append(f"received>={query.since.isoformat()}")
    if query.before:
        terms.append(f"received<{query.before.isoformat()}")
    return " AND ".join(terms)


def _search_value(kql: str) -> str:
    """Значение $search целиком в кавычках; кавычки и \\ внутри экранируются обратной косой чертой."""
    return '"' + kql.replace("\\", "\\\\").replace('"', '\\"') + '"'


class GraphMailbox:
    def __init__(self, account: Account, config: Config) -> None:
        self.account = account
        self.config = config
        self.api = ApiSession(account, config, GRAPH_URL, SERVICE, headers=IMMUTABLE_IDS)
        self._tree: list[dict[str, str]] | None = None
        self._names: dict[str, str] = {}  # id или well-known имя → путь/имя папки для ответов

    def close(self) -> None:
        self.api.close()

    # --- папки ----------------------------------------------------------------------

    def _pages(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        data = self.api.json("GET", path, params=params)
        while True:
            yield from data.get("value", [])
            link = data.get("@odata.nextLink")
            # nextLink — полный URL; токен отправляем только самому Graph
            if not link or not link.startswith(GRAPH_URL + "/"):
                return
            data = self.api.json("GET", link)

    def _walk(self, path: str, prefix: str, depth: int, out: list[dict[str, str]]) -> None:
        for item in self._pages(path, {"$select": FOLDER_FIELDS, "$top": FOLDER_PAGE}):
            if len(out) >= MAX_FOLDERS:
                return
            name = f"{prefix}/{item['displayName']}" if prefix else str(item["displayName"])
            out.append({"id": item["id"], "path": name})
            self._names[item["id"]] = name
            if depth < FOLDER_DEPTH and item.get("childFolderCount"):
                self._walk(f"/me/mailFolders/{_segment(item['id'])}/childFolders", name, depth + 1, out)

    def _folders(self) -> list[dict[str, str]]:
        """Все папки с путями ("Входящие/Курсы"); один обход на открытый ящик."""
        if self._tree is None:
            tree: list[dict[str, str]] = []
            self._walk("/me/mailFolders", "", 1, tree)
            self._tree = tree
        return self._tree

    def _folder(self, folder: str) -> dict[str, Any] | None:
        """Папка по id или well-known имени; None, если такой нет."""
        data = self.api.json(
            "GET", f"/me/mailFolders/{_segment(folder)}", params={"$select": "id,displayName"}, missing_ok=True
        )
        if data is not None:
            self._names.setdefault(folder, self._names.get(data.get("id", ""), data.get("displayName") or folder))
        return data

    def list_folders(self) -> list[dict[str, Any]]:
        special: dict[str, str] = {}
        for well_known, label in _SPECIAL.items():
            data = self.api.json("GET", f"/me/mailFolders/{well_known}", params={"$select": "id"}, missing_ok=True)
            if data and data.get("id"):
                special[data["id"]] = label
        return [
            {"name": f["path"], "special": special[f["id"]]} if f["id"] in special else {"name": f["path"]}
            for f in self._folders()
        ]

    def resolve_folder(self, folder: str) -> str:
        name = folder.strip()
        key = name.casefold()
        if key in _INBOX_NAMES:
            return "inbox"
        if key in _SPECIAL:
            return key  # уже настоящее well-known имя (например, вернулось из search_emails)
        if (flag := FOLDER_ALIASES.get(key)) is not None:
            if well_known := _WELL_KNOWN.get(flag):
                return well_known
            raise MailError(
                f"{self.account.name}: в Microsoft 365 нет папки {folder!r} — у Outlook это не папка, а выборка. "
                "Ищи через search_emails в \"inbox\" или в папке из list_folders (у помеченных писем starred = true)."
            )
        if _ID.fullmatch(name) and len(name) >= 40 and (data := self._folder(name)) is not None:
            return str(data.get("id") or name)  # id из прошлого ответа: без обхода всего дерева
        folders = self._folders()
        for f in folders:
            if f["id"] == name or f["path"].casefold() == key:
                return f["id"]
        by_name = [f for f in folders if f["path"].rsplit("/", 1)[-1].casefold() == key]
        if len(by_name) == 1:
            return by_name[0]["id"]
        if by_name:
            paths = ", ".join(repr(f["path"]) for f in by_name)
            raise MailError(f"{self.account.name}: папок с именем {folder!r} несколько ({paths}). Укажи полный путь.")
        raise MailError(f"{self.account.name}: нет папки {folder!r}. Посмотри доступные через list_folders.")

    def _display_name(self, folder: str) -> str:
        """Имя папки для ответа; заодно проверяет, что папка есть (404 при move иначе приняли бы за «нет письма»)."""
        if folder not in self._names and self._folder(folder) is None:
            raise MailError(f"{self.account.name}: нет папки {folder!r}. Посмотри доступные через list_folders.")
        return self._names.get(folder, folder)

    # --- поиск и чтение -------------------------------------------------------------

    def _messages_page(self, path: str, params: dict[str, Any], folder: str) -> dict[str, Any]:
        data = self.api.json("GET", path, params=params, missing_ok=True)
        if data is None:
            raise MailError(f"{self.account.name}: нет папки {folder!r}. Посмотри доступные через list_folders.")
        return data

    def search(self, folder: str, query: Query, limit: int) -> tuple[list[dict[str, Any]], int]:
        path = f"/me/mailFolders/{_segment(folder)}/messages"
        if kql := _kql(query):
            items, total = self._search_kql(path, folder, kql, query.unread_only, limit)
        else:
            items, total = self._search_filter(path, folder, query, limit)
        return [_summary(item) for item in items], total

    def _search_filter(self, path: str, folder: str, query: Query, limit: int) -> tuple[list[dict[str, Any]], int]:
        params: dict[str, Any] = {
            "$select": SUMMARY_FIELDS, "$expand": SIZE_EXPAND, "$orderby": "receivedDateTime desc", "$top": limit,
            "$count": "true",
        }
        if query.since or query.before or query.unread_only:
            # поле из $orderby обязано стоять в $filter первым, иначе Graph отвечает InefficientFilter
            conditions = [f"receivedDateTime ge {_utc_midnight(query.since) if query.since else _EARLIEST}"]
            if query.before:
                conditions.append(f"receivedDateTime lt {_utc_midnight(query.before)}")
            if query.unread_only:
                conditions.append("isRead eq false")
            params["$filter"] = " and ".join(conditions)
        data = self._messages_page(path, params, folder)
        items = list(data.get("value", []))
        count = data.get("@odata.count")
        return items[:limit], count if isinstance(count, int) else len(items)

    def _search_kql(
        self, path: str, folder: str, kql: str, unread_only: bool, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        params = {"$search": _search_value(kql), "$select": SUMMARY_FIELDS, "$expand": SIZE_EXPAND, "$top": SEARCH_WINDOW}
        data = self._messages_page(path, params, folder)
        items = list(data.get("value", []))
        while len(items) < SEARCH_WINDOW and (link := data.get("@odata.nextLink")) and link.startswith(GRAPH_URL + "/"):
            data = self.api.json("GET", link)
            items += data.get("value", [])
        if unread_only:
            items = [m for m in items if m.get("isRead") is False]
        items.sort(key=lambda m: (m.get("receivedDateTime") or "", m.get("id") or ""), reverse=True)
        return items[:limit], len(items)

    def fetch(self, folder: str, uid: MessageId) -> tuple[bytes, datetime | None]:
        path = f"/me/messages/{_segment(_message_id(uid))}"
        # GET не меняет isRead: в отличие от IMAP, Graph не помечает письмо прочитанным при чтении
        meta = self.api.json("GET", path, params={"$select": "receivedDateTime"}, missing_ok=True)
        raw = self.api.request("GET", path + "/$value", missing_ok=True) if meta is not None else None
        if meta is None or raw is None:
            raise MailError(
                f"Письма {uid} нет в ящике {self.account.name!r} (удалено или id из другого ящика). "
                "Найди его заново через search_emails."
            )
        return raw.content, _received(meta)

    # --- изменения ------------------------------------------------------------------

    def set_flags(self, folder: str, uids: list[MessageId], *, read: bool | None, starred: bool | None) -> None:
        ids = _message_ids(uids)
        body: dict[str, Any] = {}
        if read is not None:
            body["isRead"] = read
        if starred is not None:
            body["flag"] = {"flagStatus": "flagged" if starred else "notFlagged"}
        if not body:
            return
        missing = [
            uid for uid, mid in zip(uids, ids, strict=True)
            if self.api.request("PATCH", f"/me/messages/{_segment(mid)}", json=body, missing_ok=True) is None
        ]
        if missing:
            done = len(uids) - len(missing)
            raise MailError(
                f"Писем {', '.join(map(str, missing))} нет в ящике {self.account.name!r}"
                + (f" (остальные {done} помечены)" if done else " — ничего не изменено")
                + ". Найди их заново через search_emails."
            )

    def _move(self, uids: list[MessageId], ids: list[str], target: str, display: str) -> MoveResult:
        moved: list[MessageId] = []
        missing: list[MessageId] = []
        for uid, mid in zip(uids, ids, strict=True):
            data = self.api.json(
                "POST", f"/me/messages/{_segment(mid)}/move", json={"destinationId": target}, missing_ok=True
            )
            if data is None:
                missing.append(uid)
            else:
                moved.append(data.get("id") or mid)  # с ImmutableId id после переноса тот же
        return MoveResult(display, moved, missing)

    def move(self, folder: str, uids: list[MessageId], target: str) -> MoveResult:
        if target == folder:
            raise MailError(f"Письма уже в папке {folder!r}")
        ids = _message_ids(uids)
        return self._move(uids, ids, target, self._display_name(target))

    def archive(self, folder: str, uids: list[MessageId]) -> MoveResult:
        if folder == "archive":
            raise MailError("Письма уже в архиве")
        ids = _message_ids(uids)
        if self._folder("archive") is None:
            raise MailError(
                f"{self.account.name}: в ящике нет папки архива (Archive). Создай её в Outlook "
                "или перенеси письма в нужную папку через move_emails."
            )
        return self._move(uids, ids, "archive", self._names.get("archive", "archive"))

    # --- отправка -------------------------------------------------------------------

    def _mime(self, msg: EmailMessage, action: str) -> bytes:
        payload = base64.b64encode(compose.to_bytes(msg))
        if len(payload) > MAX_MIME_BASE64:
            raise MailError(
                f"Письмо слишком большое для Microsoft Graph: {len(payload) / 2**20:.1f} МБ после кодирования "
                f"при пределе {MAX_MIME_BASE64 / 2**20:.0f} МБ на запрос (это примерно 2 МБ вложений). "
                f"Письмо {action}. Убери часть вложений или уменьши их (сожми файлы, уменьши картинки) "
                "либо отправь несколько писем."
            )
        return payload

    def save_draft(self, msg: EmailMessage) -> str:
        # MIME в base64 с Content-Type: text/plain — Graph создаёт из него черновик в «Черновиках»
        self.api.request("POST", "/me/messages", data=self._mime(msg, "не сохранено"),
                         headers={"Content-Type": "text/plain"})
        return "drafts"

    def send(self, msg: EmailMessage) -> SendResult:
        # 202 Accepted; копию в «Отправленные» Graph кладёт сам. Отказы по получателям придут
        # позже письмом о недоставке: на этапе отправки Graph их не сообщает.
        self.api.request("POST", "/me/sendMail", data=self._mime(msg, "не отправлено"),
                         headers={"Content-Type": "text/plain"})
        return SendResult(saved_to="sentitems")
