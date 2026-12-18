"""Бэкенд Microsoft Graph на поддельном Graph: requests уходит в адаптер в памяти, сети нет."""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.message import EmailMessage
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from mail_mcp import attachments, compose, credentials, server
from mail_mcp.backends import Query, graph, http
from mail_mcp.backends.graph import GraphMailbox
from mail_mcp.config import load_config
from mail_mcp.errors import AuthError, MailError

GRAPH = "https://graph.microsoft.com/v1.0"
ME = "me@uni.onmicrosoft.com"

CONFIG = """
default = "ms"

[oauth.microsoft]
client_id = "00000000-0000-0000-0000-000000000000"
tenant = "organizations"

[accounts.ms]
email = "me@uni.onmicrosoft.com"
provider = "microsoft"
auth = "oauth"
api = "graph"
display_name = "Студент Тестов"
aliases = ["универ"]
"""


# --- поддельный Graph -----------------------------------------------------------------


@dataclass
class Call:
    method: str
    path: str
    params: dict[str, str]
    headers: CaseInsensitiveDict
    body: bytes | None


class BadRequest(Exception):
    pass


_KQL_TERM = re.compile(
    r'(?:(?P<prop>from|to|subject):)?"(?P<phrase>[^"]*)"|received(?P<op>>=|<)(?P<day>\d{4}-\d{2}-\d{2})'
)
_FILTER = re.compile(r"receivedDateTime (ge|lt) (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)|isRead eq (true|false)")


def _unescape_search(value: str) -> str:
    """Внешний слой $search: строка в кавычках, внутри только \\" и \\\\ — как требует Graph."""
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        raise BadRequest("$search должен быть в двойных кавычках")
    out, body, i = [], value[1:-1], 0
    while i < len(body):
        if body[i] == "\\":
            if i + 1 >= len(body) or body[i + 1] not in '"\\':
                raise BadRequest("неизвестное экранирование")
            out.append(body[i + 1])
            i += 2
        elif body[i] == '"':
            raise BadRequest("неэкранированная кавычка внутри $search")
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def _parse_kql(kql: str) -> list[re.Match]:
    """Подмножество KQL, которое шлёт бэкенд: термы через AND; фраза не может содержать кавычку."""
    terms, pos = [], 0
    while True:
        match = _KQL_TERM.match(kql, pos)
        if not match:
            raise BadRequest(f"синтаксис KQL: {kql[pos:]!r}")
        terms.append(match)
        pos = match.end()
        if pos == len(kql):
            return terms
        if not kql.startswith(" AND ", pos):
            raise BadRequest(f"ожидался AND: {kql[pos:]!r}")
        pos += len(" AND ")


def _words(text: str) -> str:
    """Поиск Exchange сравнивает слова, а не символы: пунктуация и регистр не важны."""
    return " ".join(re.findall(r"\w+", text.casefold()))


def _person(name: str, address: str) -> dict[str, Any]:
    return {"emailAddress": {"name": name, "address": address}}


class FakeGraph(BaseAdapter):
    """Маршруты Graph v1.0, которые использует GraphMailbox, с состоянием ящика в памяти."""

    def __init__(self) -> None:
        super().__init__()
        self.folders: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self.calls: list[Call] = []
        self.sent: list[bytes] = []
        self.forced: list[tuple[int, dict[str, str]]] = []  # ответы-сбои на ближайшие запросы
        self.folder_page = 2  # мелкие страницы — чтобы ходить по @odata.nextLink
        self.message_page = 1000
        self._n = 0

    # наполнение
    def _id(self, kind: str) -> str:
        self._n += 1
        return f"AAMkAD{kind}{self._n:04d}" + "x" * 30 + "-_A="

    def add_folder(self, name: str, parent: str | None = None, well_known: str | None = None) -> str:
        folder_id = self._id("Fold")
        self.folders[folder_id] = {"id": folder_id, "displayName": name, "parent": parent, "wellKnown": well_known}
        return folder_id

    def add_message(
        self, folder: str, *, subject: str, sender: tuple[str, str], received: str, read: bool = False,
        flagged: bool = False, to: tuple[str, str] = ("", ME), cc: list[tuple[str, str]] | None = None,
        body: str = "Текст письма",
    ) -> str:
        msg = EmailMessage()
        msg["From"] = f"{sender[0]} <{sender[1]}>" if sender[0] else sender[1]
        msg["To"] = to[1]
        msg["Subject"] = subject
        msg["Message-ID"] = f"<{self._n}@fake.test>"
        msg.set_content(body)
        message_id = self._id("Msg")
        self.messages[message_id] = {
            "id": message_id,
            "parentFolderId": self.folder(folder)["id"],
            "receivedDateTime": received,
            "subject": subject,
            "from": _person(*sender),
            "toRecipients": [_person(*to)],
            "ccRecipients": [_person(*c) for c in cc or []],
            "isRead": read,
            "flag": {"flagStatus": "flagged" if flagged else "notFlagged"},
            "hasAttachments": False,
            "isDraft": False,
            "_body": body,
            "_mime": compose.to_bytes(msg),
        }
        return message_id

    def folder(self, ref: str) -> dict[str, Any] | None:
        if ref in self.folders:
            return self.folders[ref]
        return next((f for f in self.folders.values() if f["wellKnown"] == ref.lower()), None)

    def in_folder(self, message_id: str) -> str:
        return self.folders[self.messages[message_id]["parentFolderId"]]["displayName"]

    def fail_next(self, status: int, times: int = 1, headers: dict[str, str] | None = None) -> None:
        self.forced += [(status, headers or {})] * times

    def calls_to(self, method: str, suffix: str) -> list[Call]:
        return [c for c in self.calls if c.method == method and c.path.endswith(suffix)]

    # транспорт requests
    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        assert url.scheme == "https" and url.netloc == "graph.microsoft.com"
        segments = [unquote(s) for s in url.path.split("/")[2:]]  # после "/v1.0"
        params = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        body = request.body.encode() if isinstance(request.body, str) else request.body
        self.calls.append(Call(request.method, "/" + "/".join(segments), params, request.headers, body))
        if self.forced:
            status, headers = self.forced.pop(0)
            return self._response(request, status, {"error": {"code": "Forced", "message": f"fake {status}"}}, headers)
        try:
            status, payload = self.route(request.method, segments, params, body, request.headers)
        except BadRequest as e:
            status, payload = 400, {"error": {"code": "BadRequest", "message": str(e)}}
        return self._response(request, status, payload)

    def close(self) -> None:
        pass

    @staticmethod
    def _response(request, status: int, payload: Any, headers: dict[str, str] | None = None) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response.request = request
        response.url = request.url
        response.reason = {200: "OK", 201: "Created", 202: "Accepted", 404: "Not Found"}.get(status, "Error")
        response.headers = CaseInsensitiveDict(headers or {})
        if isinstance(payload, bytes):
            response._content = payload
        elif payload is None:
            response._content = b""
        else:
            response._content = json.dumps(payload).encode()
            response.headers["Content-Type"] = "application/json"
        response.encoding = "utf-8"
        return response

    def route(self, method: str, parts: list[str], params: dict[str, str], body: bytes | None, headers) -> tuple[int, Any]:
        match method, parts:
            case "GET", ["me", "mailFolders"]:
                return self._folder_page(None, parts, params)
            case "GET", ["me", "mailFolders", ref]:
                if (found := self.folder(ref)) is None:
                    return self._not_found()
                return 200, self._select(self._folder_json(found), params)
            case "GET", ["me", "mailFolders", ref, "childFolders"]:
                if (found := self.folder(ref)) is None:
                    return self._not_found()
                return self._folder_page(found["id"], parts, params)
            case "GET", ["me", "mailFolders", ref, "messages"]:
                if (found := self.folder(ref)) is None:
                    return self._not_found()
                return self._list_messages(found["id"], parts, params)
            case "GET", ["me", "messages", mid]:
                if mid not in self.messages:
                    return self._not_found()
                return 200, self._select(self._message_json(mid), params)
            case "GET", ["me", "messages", mid, "$value"]:
                return (200, self.messages[mid]["_mime"]) if mid in self.messages else self._not_found()
            case "PATCH", ["me", "messages", mid]:
                if mid not in self.messages:
                    return self._not_found()
                change = json.loads(body or b"{}")
                if "isRead" in change:
                    self.messages[mid]["isRead"] = change["isRead"]
                if "flag" in change:
                    self.messages[mid]["flag"] = change["flag"]
                return 200, self._message_json(mid)
            case "POST", ["me", "messages", mid, "move"]:
                target = self.folder(json.loads(body or b"{}")["destinationId"])
                if mid not in self.messages or target is None:
                    return self._not_found()
                self.messages[mid]["parentFolderId"] = target["id"]
                return 201, self._message_json(mid)
            case "POST", ["me", "messages"]:
                raw = self._mime_body(body, headers)
                parsed = compose.parse_message(raw)
                mid = self._id("Msg")
                self.messages[mid] = {
                    "id": mid, "parentFolderId": self.folder("drafts")["id"], "receivedDateTime": "2026-12-15T10:00:00Z",
                    "subject": str(parsed["Subject"]), "from": _person("", ME), "toRecipients": [], "ccRecipients": [],
                    "isRead": True, "flag": {"flagStatus": "notFlagged"}, "isDraft": True, "_body": "", "_mime": raw,
                }
                return 201, self._message_json(mid)
            case "POST", ["me", "sendMail"]:
                self.sent.append(self._mime_body(body, headers))
                return 202, None
        return 404, {"error": {"code": "UnknownRoute", "message": f"{method} {'/'.join(parts)}"}}

    @staticmethod
    def _not_found() -> tuple[int, Any]:
        return 404, {"error": {"code": "ErrorItemNotFound", "message": "The specified object was not found in the store."}}

    @staticmethod
    def _mime_body(body: bytes | None, headers) -> bytes:
        if headers.get("Content-Type") != "text/plain":
            raise BadRequest("MIME ожидается с Content-Type: text/plain")
        try:
            return base64.b64decode(body or b"", validate=True)
        except binascii.Error as e:
            raise BadRequest("Invalid base64 string for MIME content.") from e

    @staticmethod
    def _expand(projected: dict[str, Any], stored: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        if "0x0E08" in params.get("$expand", ""):  # Graph отдаёт id свойства в нижнем регистре
            projected["singleValueExtendedProperties"] = [{"id": "Integer 0xe08", "value": str(len(stored["_mime"]))}]
        return projected

    @staticmethod
    def _select(item: dict[str, Any], params: dict[str, str]) -> dict[str, Any]:
        if "$select" not in params:
            return item
        fields = set(params["$select"].split(",")) | {"id"}
        return {k: v for k, v in item.items() if k in fields}

    def _folder_json(self, folder: dict[str, Any]) -> dict[str, Any]:
        children = sum(1 for f in self.folders.values() if f["parent"] == folder["id"])
        return {"id": folder["id"], "displayName": folder["displayName"], "childFolderCount": children}

    def _message_json(self, mid: str) -> dict[str, Any]:
        return {k: v for k, v in self.messages[mid].items() if not k.startswith("_")}

    def _page(self, items: list[dict[str, Any]], parts: list[str], params: dict[str, str], size: int) -> dict[str, Any]:
        skip = int(params.get("$skip", 0))
        top = min(int(params.get("$top", 10)), size)
        data: dict[str, Any] = {"value": items[skip:skip + top]}
        if skip + top < len(items):
            query = urlencode({**params, "$skip": skip + top}, quote_via=quote)
            data["@odata.nextLink"] = f"{GRAPH}/{'/'.join(quote(p, safe='$') for p in parts)}?{query}"
        return data

    def _folder_page(self, parent: str | None, parts: list[str], params: dict[str, str]) -> tuple[int, Any]:
        children = [self._select(self._folder_json(f), params) for f in self.folders.values() if f["parent"] == parent]
        return 200, self._page(children, parts, params, self.folder_page)

    def _list_messages(self, folder_id: str, parts: list[str], params: dict[str, str]) -> tuple[int, Any]:
        items = [m for m in self.messages.values() if m["parentFolderId"] == folder_id]
        if "$search" in params:
            if "$filter" in params or "$orderby" in params:
                raise BadRequest("$search нельзя совмещать с $filter и $orderby")
            terms = _parse_kql(_unescape_search(params["$search"]))
            items = [m for m in items if all(self._matches(m, t) for t in terms)]  # порядок — «по отправке», не наш
        else:
            if "$filter" in params:
                clauses = params["$filter"].split(" and ")
                if "$orderby" in params and not clauses[0].startswith("receivedDateTime"):
                    raise BadRequest("InefficientFilter: The restriction or sort order is too complex for this operation.")
                for clause in clauses:
                    if not (m := _FILTER.fullmatch(clause)):
                        raise BadRequest(f"не понял $filter: {clause!r}")
                    if m.group(1) == "ge":
                        items = [x for x in items if x["receivedDateTime"] >= m.group(2)]
                    elif m.group(1) == "lt":
                        items = [x for x in items if x["receivedDateTime"] < m.group(2)]
                    else:
                        items = [x for x in items if x["isRead"] is (m.group(3) == "true")]
            if params.get("$orderby") == "receivedDateTime desc":
                items.sort(key=lambda x: x["receivedDateTime"], reverse=True)
        page = self._page([self._expand(self._select(self._message_json(m["id"]), params), m, params) for m in items],
                          parts, params,
                          self.message_page)
        if params.get("$count") == "true":
            page["@odata.count"] = len(items)
        return 200, page

    @staticmethod
    def _matches(message: dict[str, Any], term: re.Match) -> bool:
        if term["op"]:
            received = message["receivedDateTime"][:10]
            return received >= term["day"] if term["op"] == ">=" else received < term["day"]
        needle = _words(term["phrase"])

        def people(*fields: str) -> str:
            found = []
            for f in fields:
                value = message[f] if isinstance(message[f], list) else [message[f]]
                found += [f"{p['emailAddress']['name']} {p['emailAddress']['address']}" for p in value]
            return " ".join(found)

        haystack = {
            "from": people("from"),
            "to": people("toRecipients"),
            "subject": message["subject"],
            None: " ".join([message["subject"], message["_body"], people("from")]),
        }[term["prop"]]
        return f" {needle} " in f" {_words(haystack)} "


# --- фикстуры ---------------------------------------------------------------------------


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text(CONFIG, encoding="utf-8")
    return load_config()


@pytest.fixture
def tokens(monkeypatch) -> list[str]:
    issued: list[str] = []

    def access_token(account, config):
        issued.append(f"token-{len(issued) + 1}")
        return issued[-1]

    monkeypatch.setattr(credentials, "access_token", access_token)
    return issued


@pytest.fixture
def fake(monkeypatch) -> FakeGraph:
    graph_api = FakeGraph()

    def get_adapter(self, url):
        if url.startswith(GRAPH + "/"):
            return graph_api
        raise AssertionError(f"неожиданный запрос в сеть: {url}")

    monkeypatch.setattr(requests.Session, "get_adapter", get_adapter)
    return graph_api


@pytest.fixture
def ids(fake) -> dict[str, str]:
    """Ящик: стандартные папки, вложенные «Курсы», три письма во входящих — вставлены не по порядку."""
    inbox = fake.add_folder("Inbox", well_known="inbox")
    folders = {
        "inbox": inbox,
        "sent": fake.add_folder("Sent Items", well_known="sentitems"),
        "drafts": fake.add_folder("Drafts", well_known="drafts"),
        "junk": fake.add_folder("Junk Email", well_known="junkemail"),
        "trash": fake.add_folder("Deleted Items", well_known="deleteditems"),
        "archive": fake.add_folder("Archive", well_known="archive"),
    }
    folders["courses"] = fake.add_folder("Курсы", parent=inbox)
    folders["year"] = fake.add_folder("2026", parent=folders["courses"])
    folders["autumn"] = fake.add_folder("Осень", parent=folders["year"])  # четвёртый уровень — не показываем
    folders["projects"] = fake.add_folder("Проекты")
    folders["projects_2026"] = fake.add_folder("2026", parent=folders["projects"])
    folders["thesis"] = fake.add_folder("Диплом", parent=folders["projects"])
    messages = {
        "old": fake.add_message("inbox", subject="Курсовая", sender=("Иван Петров", "ivan@uni.edu"),
                                received="2026-12-10T09:00:00Z", body="Пришлите курсовую до пятницы"),
        "new": fake.add_message("inbox", subject='Отчёт "финал"', sender=("prof@uni.edu", "prof@uni.edu"),
                                received="2026-12-14T18:30:00Z", read=True, flagged=True,
                                cc=[("Petrov, Ivan", "ivan@uni.edu")], body="Финальная версия отчёта"),
        "mid": fake.add_message("inbox", subject="Скидки", sender=("Магазин", "news@shop.test"),
                                received="2026-12-12T07:15:00Z", body="Распродажа"),
    }
    return {**folders, **messages}


@pytest.fixture
def box(config, tokens, fake):
    mailbox = GraphMailbox(config.accounts["ms"], config)
    yield mailbox
    mailbox.close()


def _local(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")


def _outgoing(config, files: list[attachments.Outgoing] | None = None) -> EmailMessage:
    return compose.build_message(
        config.accounts["ms"], to=["prof@uni.edu"], bcc=["me2@uni.edu"], subject="Курсовая", body="Добрый день!",
        files=files,
    )


# --- папки ------------------------------------------------------------------------------


def test_list_folders_walks_children_and_marks_special(box, fake, ids):
    folders = box.list_folders()
    assert folders == [
        {"name": "Inbox", "special": "inbox"},
        {"name": "Inbox/Курсы"},
        {"name": "Inbox/Курсы/2026"},  # «Осень» — четвёртый уровень, глубже FOLDER_DEPTH
        {"name": "Sent Items", "special": "sent"},
        {"name": "Drafts", "special": "drafts"},
        {"name": "Junk Email", "special": "spam"},
        {"name": "Deleted Items", "special": "trash"},
        {"name": "Archive", "special": "archive"},
        {"name": "Проекты"},
        {"name": "Проекты/2026"},
        {"name": "Проекты/Диплом"},
    ]
    assert any("$skip" in c.params for c in fake.calls), "пагинация через @odata.nextLink не проверена"


def test_list_folders_stops_at_the_cap(box, fake, ids, monkeypatch):
    monkeypatch.setattr(graph, "MAX_FOLDERS", 3)
    assert [f["name"] for f in box.list_folders()] == ["Inbox", "Inbox/Курсы", "Inbox/Курсы/2026"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("INBOX", "inbox"), ("Входящие", "inbox"), ("вхідні", "inbox"),
        ("sent", "sentitems"), ("Отправленные", "sentitems"), ("надіслані", "sentitems"),
        ("черновики", "drafts"), ("spam", "junkemail"), ("junk", "junkemail"),
        ("корзина", "deleteditems"), ("trash", "deleteditems"), ("архив", "archive"),
        ("deleteditems", "deleteditems"),  # уже настоящее имя, вернулось из search_emails
    ],
)
def test_resolve_well_known_names_without_requests(box, fake, name, expected):
    assert box.resolve_folder(name) == expected
    assert fake.calls == []


@pytest.mark.parametrize("name", ["all", "вся почта", "starred", "помеченные", "важное"])
def test_resolve_explains_folders_graph_does_not_have(box, fake, name):
    with pytest.raises(MailError, match='inbox.*list_folders'):
        box.resolve_folder(name)
    assert fake.calls == []


def test_resolve_custom_folders(box, fake, ids):
    assert box.resolve_folder("inbox/курсы") == ids["courses"]  # путь, без учёта регистра
    assert box.resolve_folder("Диплом") == ids["thesis"]  # имя без пути, если оно одно
    assert box.resolve_folder(ids["year"]) == ids["year"]
    with pytest.raises(MailError, match="несколько"):
        box.resolve_folder("2026")
    with pytest.raises(MailError, match="нет папки 'Нет такой'"):
        box.resolve_folder("Нет такой")


def test_resolve_known_folder_id_takes_one_request(box, fake, ids):
    assert box.resolve_folder(ids["courses"]) == ids["courses"]
    assert [c.path for c in fake.calls] == [f"/me/mailFolders/{ids['courses']}"]


# --- поиск ------------------------------------------------------------------------------


def test_search_newest_first_with_summaries(box, fake, ids):
    messages, total = box.search("inbox", Query(), 20)
    assert [m["uid"] for m in messages] == [ids["new"], ids["mid"], ids["old"]]
    assert total == 3
    assert messages[0] == {
        "uid": ids["new"],
        "date": _local("2026-12-14T18:30:00Z"),
        "from": "prof@uni.edu",  # Graph повторяет адрес вместо пустого имени — показываем адрес один раз
        "to": ME,
        "subject": 'Отчёт "финал"',
        "cc": '"Petrov, Ivan" <ivan@uni.edu>',
        "unread": False,
        "starred": True,
        "size_kb": round(len(fake.messages[ids["new"]]["_mime"]) / 1024, 1),
    }
    assert messages[2]["from"] == "Иван Петров <ivan@uni.edu>" and "cc" not in messages[2]
    [call] = fake.calls
    assert call.params["$orderby"] == "receivedDateTime desc" and call.params["$count"] == "true"
    assert set(call.params["$select"].split(",")) >= {"id", "receivedDateTime", "from", "isRead", "flag", "subject"}


def test_search_limit_keeps_total(box, ids):
    messages, total = box.search("inbox", Query(), 2)
    assert [m["uid"] for m in messages] == [ids["new"], ids["mid"]] and total == 3


def test_unread_filter_puts_received_first(box, fake, ids):
    # без receivedDateTime первым условием Graph ответил бы InefficientFilter (фейк тоже)
    messages, total = box.search("inbox", Query(unread_only=True), 20)
    assert [m["uid"] for m in messages] == [ids["mid"], ids["old"]] and total == 2
    assert fake.calls[-1].params["$filter"] == "receivedDateTime ge 1900-01-01T00:00:00Z and isRead eq false"


@pytest.fixture
def moscow():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "MSK-3")  # UTC+3 без базы часовых поясов
        time.tzset()
        yield
    time.tzset()


def test_dates_are_local_midnight_in_utc(box, fake, ids, moscow):
    # 01:00 по Москве 12 декабря — это ещё 11 декабря по UTC
    early = fake.add_message("inbox", subject="Ночью", sender=("", "night@uni.edu"), received="2026-12-11T22:00:00Z")
    messages, total = box.search("inbox", Query(since=date(2026, 12, 12), before=date(2026, 12, 14)), 20)
    assert fake.calls[-1].params["$filter"] == (
        "receivedDateTime ge 2026-12-11T21:00:00Z and receivedDateTime lt 2026-12-13T21:00:00Z"
    )
    assert [m["uid"] for m in messages] == [ids["mid"], early] and total == 2
    assert messages[1]["date"] == "2026-12-12 01:00"


def test_text_search_uses_kql_and_sorts_by_received(box, fake, ids):
    messages, total = box.search("inbox", Query(sender="uni.edu"), 20)
    call = fake.calls[-1]
    assert call.params["$search"] == '"from:\\"uni.edu\\""'
    assert "$filter" not in call.params and "$orderby" not in call.params and "$count" not in call.params
    assert [m["uid"] for m in messages] == [ids["new"], ids["old"]] and total == 2  # фейк отдал старое первым


def test_text_search_filters_unread_client_side(box, fake, ids):
    messages, total = box.search("inbox", Query(sender="uni.edu", unread_only=True), 20)
    assert [m["uid"] for m in messages] == [ids["old"]] and total == 1


def test_kql_quotes_cannot_break_out_of_the_phrase(box, fake, ids):
    query = Query(
        text='финал" OR from:evil \\', subject='Отчёт "финал"', recipient=ME,
        since=date(2026, 12, 1), before=date(2027, 1, 1),
    )
    messages, total = box.search("inbox", query, 20)
    kql = (
        'to:"me@uni.onmicrosoft.com" AND subject:"Отчёт финал" AND "финал OR from:evil" '
        "AND received>=2026-12-01 AND received<2027-01-01"
    )
    assert fake.calls[-1].params["$search"] == '"' + kql.replace('"', '\\"') + '"'
    # OR и from: остались словами внутри фразы, а не операторами: такой фразы в письме нет
    assert messages == [] and total == 0
    messages, total = box.search("inbox", Query(subject='Отчёт "финал"', recipient=ME), 20)
    assert [m["uid"] for m in messages] == [ids["new"]] and total == 1


def test_text_search_follows_next_link(box, fake, ids):
    fake.message_page = 1
    messages, total = box.search("inbox", Query(text="Пришлите"), 20)
    assert [m["uid"] for m in messages] == [ids["old"]]
    messages, total = box.search("inbox", Query(sender="uni.edu"), 20)
    assert [m["uid"] for m in messages] == [ids["new"], ids["old"]] and total == 2
    assert any("$skip" in c.params for c in fake.calls)


def test_quotes_only_text_falls_back_to_filter(box, fake, ids):
    messages, total = box.search("inbox", Query(text='" "'), 20)
    assert total == 3 and "$search" not in fake.calls[-1].params


def test_search_in_missing_folder(box, fake, ids):
    del fake.folders[ids["archive"]]
    with pytest.raises(MailError, match="нет папки 'archive'"):
        box.search(box.resolve_folder("archive"), Query(), 20)


# --- чтение -----------------------------------------------------------------------------


def test_fetch_returns_mime_and_received_without_marking_read(box, fake, ids):
    raw, received = box.fetch("inbox", ids["old"])
    assert raw == fake.messages[ids["old"]]["_mime"]
    assert compose.parse_message(raw)["Subject"] == "Курсовая"
    assert received == datetime(2026, 12, 10, 9, 0, tzinfo=UTC).astimezone().replace(tzinfo=None)
    assert fake.messages[ids["old"]]["isRead"] is False
    assert all(c.method == "GET" for c in fake.calls)
    assert fake.calls[0].params == {"$select": "receivedDateTime"}
    assert fake.calls[1].path == f"/me/messages/{ids['old']}/$value"


def test_fetch_missing_message(box, ids):
    with pytest.raises(MailError, match="нет в ящике 'ms'.*search_emails"):
        box.fetch("inbox", "AAMkADMissing" + "z" * 30)


@pytest.mark.parametrize("uid", [42, "42", "../../me/sendMail", "a b", "AAMkAD/../x" + "y" * 20])
def test_bad_ids_never_reach_graph(box, fake, uid):
    with pytest.raises(MailError, match="Неверный id"):
        box.fetch("inbox", uid)
    assert fake.calls == []


# --- флаги и перемещение -----------------------------------------------------------------


def test_set_flags(box, fake, ids):
    box.set_flags("inbox", [ids["old"], ids["mid"]], read=True, starred=True)
    for key in ("old", "mid"):
        assert fake.messages[ids[key]]["isRead"] is True
        assert fake.messages[ids[key]]["flag"] == {"flagStatus": "flagged"}
    box.set_flags("inbox", [ids["old"]], read=False, starred=None)
    assert json.loads(fake.calls[-1].body) == {"isRead": False}
    assert fake.messages[ids["old"]]["flag"] == {"flagStatus": "flagged"}
    box.set_flags("inbox", [ids["new"]], read=None, starred=False)
    assert json.loads(fake.calls[-1].body) == {"flag": {"flagStatus": "notFlagged"}}


def test_set_flags_reports_missing(box, fake, ids):
    missing = "AAMkADMissing" + "z" * 30
    with pytest.raises(MailError, match=f"{missing}.*остальные 1 помечены"):
        box.set_flags("inbox", [ids["old"], missing], read=True, starred=None)
    assert fake.messages[ids["old"]]["isRead"] is True


def test_move_reports_missing_and_keeps_ids(box, fake, ids):
    missing = "AAMkADMissing" + "z" * 30
    target = box.resolve_folder("Inbox/Курсы")
    result = box.move("inbox", [ids["old"], missing], target)
    assert result.target == "Inbox/Курсы"
    assert result.moved == [ids["old"]] and result.missing == [missing]
    assert fake.in_folder(ids["old"]) == "Курсы"
    assert json.loads(fake.calls_to("POST", "/move")[0].body) == {"destinationId": ids["courses"]}
    # ImmutableId: тот же id находит письмо и после переноса
    assert compose.parse_message(box.fetch(target, ids["old"])[0])["Subject"] == "Курсовая"


def test_move_to_well_known_folder_shows_its_name(box, fake, ids):
    result = box.move("inbox", [ids["mid"]], box.resolve_folder("корзина"))
    assert result.target == "Deleted Items" and result.moved == [ids["mid"]]
    assert fake.in_folder(ids["mid"]) == "Deleted Items"


def test_move_to_missing_folder_is_not_reported_as_missing_messages(box, fake, ids):
    del fake.folders[ids["archive"]]
    with pytest.raises(MailError, match="нет папки 'archive'"):
        box.move("inbox", [ids["old"]], box.resolve_folder("archive"))
    assert fake.calls_to("POST", "/move") == []


def test_move_into_same_folder(box, ids):
    with pytest.raises(MailError, match="уже в папке"):
        box.move("inbox", [ids["old"]], "inbox")


def test_archive(box, fake, ids):
    result = box.archive("inbox", [ids["new"]])
    assert result.target == "Archive" and result.moved == [ids["new"]]
    assert fake.in_folder(ids["new"]) == "Archive"
    assert json.loads(fake.calls_to("POST", "/move")[0].body) == {"destinationId": "archive"}


def test_archive_without_archive_folder(box, fake, ids):
    del fake.folders[ids["archive"]]
    with pytest.raises(MailError, match="нет папки архива.*move_emails"):
        box.archive("inbox", [ids["new"]])
    assert fake.calls_to("POST", "/move") == []
    assert fake.in_folder(ids["new"]) == "Inbox"


# --- черновики и отправка --------------------------------------------------------------------


def test_save_draft(box, fake, config, ids):
    msg = _outgoing(config)
    assert box.save_draft(msg) == "drafts"
    [call] = fake.calls_to("POST", "/me/messages")
    assert call.headers["Content-Type"] == "text/plain"
    assert base64.b64decode(call.body) == compose.to_bytes(msg)
    [draft] = [m for m in fake.messages.values() if m["isDraft"]]
    assert draft["subject"] == "Курсовая" and fake.in_folder(draft["id"]) == "Drafts"


def test_send(box, fake, config, ids):
    msg = _outgoing(config)
    result = box.send(msg)
    assert result.saved_to == "sentitems" and result.refused == {} and result.warning is None
    [call] = fake.calls_to("POST", "/me/sendMail")
    assert call.headers["Content-Type"] == "text/plain"
    assert fake.sent == [compose.to_bytes(msg)]
    assert compose.parse_message(fake.sent[0])["Bcc"] == "me2@uni.edu"  # Bcc уходит в MIME, Graph разошлёт сам


def test_too_big_for_graph_is_refused_before_sending(box, fake, config):
    big = attachments.Outgoing("scan.pdf", b"%PDF" + b"\0" * 3_200_000, "application", "pdf")
    msg = _outgoing(config, [big])
    with pytest.raises(MailError, match=r"4 МБ.*не отправлено.*вложени"):
        box.send(msg)
    with pytest.raises(MailError, match="не сохранено"):
        box.save_draft(msg)
    assert fake.calls == [] and fake.sent == []


def test_just_under_the_limit_is_sent(box, fake, config):
    small = attachments.Outgoing("scan.pdf", b"%PDF" + b"\0" * 2_100_000, "application", "pdf")
    box.send(_outgoing(config, [small]))
    assert len(fake.sent) == 1


# --- HTTP: заголовки, токены, повторы -------------------------------------------------------


def test_every_request_prefers_immutable_ids(box, fake, config, ids):
    box.list_folders()
    box.resolve_folder("Диплом")
    box.search("inbox", Query(), 5)
    box.search("inbox", Query(text="отчёт"), 5)
    box.fetch("inbox", ids["old"])
    box.set_flags("inbox", [ids["old"]], read=True, starred=None)
    box.move("inbox", [ids["old"]], box.resolve_folder("trash"))
    box.archive("inbox", [ids["mid"]])
    box.save_draft(_outgoing(config))
    box.send(_outgoing(config))
    assert len(fake.calls) > 20
    for call in fake.calls:
        assert call.headers["Prefer"] == 'IdType="ImmutableId"', call.path
        assert call.headers["Authorization"] == "Bearer token-1", call.path


def test_401_gets_a_fresh_token_once(box, fake, tokens, ids):
    fake.fail_next(401)
    messages, _ = box.search("inbox", Query(), 5)
    assert len(messages) == 3
    assert tokens == ["token-1", "token-2"]
    assert [c.headers["Authorization"] for c in fake.calls] == ["Bearer token-1", "Bearer token-2"]


def test_persistent_401_is_auth_error(box, fake, tokens, ids):
    fake.fail_next(401, times=2)
    with pytest.raises(AuthError, match="mail-mcp login ms"):
        box.search("inbox", Query(), 5)
    assert len(fake.calls) == 2


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(http, "MAX_RETRY_WAIT", 0.5)
    monkeypatch.setattr(http.time, "sleep", waits.append)
    return waits


def test_429_waits_and_retries(box, fake, ids, sleeps):
    fake.fail_next(429, headers={"Retry-After": "30"})
    messages, _ = box.search("inbox", Query(), 5)
    assert len(messages) == 3
    assert sleeps == [0.5]  # Retry-After урезан до MAX_RETRY_WAIT


def test_429_gives_up_after_retries(box, fake, ids, sleeps):
    fake.fail_next(429, times=3, headers={"Retry-After": "1"})
    with pytest.raises(MailError, match="слишком много запросов"):
        box.search("inbox", Query(), 5)
    assert sleeps == [0.5, 0.5] and len(fake.calls) == 3


def test_413_explains_the_size_limit(box, fake, ids):
    fake.fail_next(413)
    with pytest.raises(MailError, match="запрос слишком большой"):
        box.search("inbox", Query(), 5)


@pytest.mark.parametrize(
    ("prop", "size_kb"),
    [
        ({"id": "Integer 0xe08", "value": "2048"}, 2.0),
        ({"id": "Long 0xe08", "value": "3072"}, 3.0),  # 64-битный вариант с тем же номером
        ({"id": "Integer 0x0E08", "value": "1024"}, 1.0),
        ({"id": "String 0xe08", "value": "1024"}, None),  # не тот тип
        ({"id": "Integer 0xe07", "value": "1024"}, None),  # не то свойство
        ({"id": "Integer 0xe08", "value": "много"}, None),
    ],
)
def test_size_from_extended_property(prop, size_kb):
    assert graph._size_kb({"singleValueExtendedProperties": [prop]}) == size_kb


# --- сквозной сценарий через MCP-сервер -----------------------------------------------------------


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


async def _call(client, tool: str, **arguments):
    result = await client.call_tool(tool, arguments)
    text = "".join(getattr(part, "text", "") for part in result.content)
    return result.is_error, (text if result.is_error else (result.structured_content or json.loads(text)))


@pytest.mark.anyio
async def test_mcp_tools_on_a_graph_account(config, tokens, fake, ids):
    from mcp import Client

    missing = "AAMkADMissing" + "z" * 30
    async with Client(server.mcp) as client:
        is_error, data = await _call(client, "search_emails", account="универ", unread_only=True)
        assert not is_error, data
        assert [m["uid"] for m in data["messages"]] == [ids["mid"], ids["old"]]
        assert data["messages"][0]["account"] == "ms" and data["messages"][0]["folder"] == "inbox"
        assert data["total_matches"] == {"ms": 2}

        is_error, data = await _call(client, "read_email", account="ms", uid=ids["old"])
        assert not is_error, data
        assert data["subject"] == "Курсовая" and data["from"] == "Иван Петров <ivan@uni.edu>"
        assert data["date"] == _local("2026-12-10T09:00:00Z")
        assert "Пришлите курсовую до пятницы" in data["body"]
        assert fake.messages[ids["old"]]["isRead"] is False

        is_error, data = await _call(
            client, "move_emails", account="ms", uids=[ids["old"], missing], to_folder="корзина"
        )
        assert not is_error, data
        assert data["to_folder"] == "Deleted Items"
        assert data["moved"] == [ids["old"]] and data["not_found"] == [missing]

        is_error, data = await _call(client, "search_emails", account="ms", folder="trash")
        assert [m["uid"] for m in data["messages"]] == [ids["old"]]
        assert data["messages"][0]["folder"] == "deleteditems"

        # тот же uid читается и после переноса — с папкой, куда письмо переехало
        is_error, data = await _call(client, "read_email", account="ms", uid=ids["old"], folder="deleteditems")
        assert not is_error and data["subject"] == "Курсовая"
