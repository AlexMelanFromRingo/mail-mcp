"""Семантический поиск: индекс, обновление, выдача, провайдеры. Настоящая модель — только по флагу."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timedelta

import pytest

from mail_mcp import semantic, server
from mail_mcp.config import load_config
from mail_mcp.errors import ConfigError, MailError

CONFIG = """
default = "main"

[semantic]
folders = ["inbox"]

[accounts.main]
email = "me@uni.test"
provider = "custom"
imap_host = "127.0.0.1"
smtp_host = "127.0.0.1"
imap_security = "none"
smtp_security = "none"

[accounts.work]
email = "me@work.test"
provider = "custom"
imap_host = "127.0.0.1"
smtp_host = "127.0.0.1"
imap_security = "none"
smtp_security = "none"
"""

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


class WordHash:
    """Мешок «основ» слов (первые 5 букв) в 64 измерениях: похожие темы — похожие векторы."""

    name = "test:wordhash"

    def _vector(self, text):
        vector = [0.0] * 64
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.md5(word[:5].encode()).hexdigest(), 16) % 64] += 1
        return vector

    def documents(self, texts):
        return semantic._normalize([self._vector(t) for t in texts])

    def query(self, text):
        return self.documents([text])[0]


class FakeBox:
    def __init__(self, messages):
        self.messages = messages  # uid → (subject, body, received)
        self.fetched = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def resolve_folder(self, folder):
        if folder != "inbox":
            raise MailError("нет папки")
        return "INBOX"

    def search(self, folder, query, limit):
        items = sorted(self.messages.items(), key=lambda kv: kv[1][2], reverse=True)[:limit]
        return [
            {"uid": uid, "date": received.strftime("%Y-%m-%d %H:%M"), "from": "dean@uni.test", "subject": subject,
             "size_kb": 1}
            for uid, (subject, _, received) in items
        ], len(self.messages)

    def fetch(self, folder, uid):
        self.fetched.append(uid)
        subject, body, received = self.messages[uid]
        raw = f"Subject: {subject}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{body}".encode()
        return raw, received


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text(CONFIG, encoding="utf-8")
    now = datetime.now()
    boxes = {
        "main": FakeBox({
            1: ("Перенос экзамена", "Экзамен по матанализу переносится на четверг", now - timedelta(days=1)),
            2: ("Ваш заказ отправлен", "Посылка будет через три дня", now - timedelta(days=2)),
            3: ("Розклад сесії", "Іспит з фізики у вівторок", now - timedelta(days=3)),
        }),
        "work": FakeBox({"AAMk-1": ("Счёт за декабрь", "Оплатите счёт до пятницы", now)}),
    }
    monkeypatch.setattr(semantic, "open_mailbox", lambda acc, config: boxes[acc.name])
    monkeypatch.setattr(semantic, "make_embedder", lambda config: WordHash())
    return boxes


def test_index_then_search(setup):
    config = load_config()
    accounts = list(config.accounts.values())
    assert semantic.update(config, accounts) == {"main": 3, "work": 1}
    found = semantic.search(config, "экзамен переносится?", accounts, 2)
    assert found[0]["subject"] == "Перенос экзамена" and found[0]["uid"] == 1 and found[0]["account"] == "main"
    assert found[0]["score"] > found[1]["score"]


def test_update_is_incremental_and_forgets_moved_mail(setup):
    config = load_config()
    accounts = [config.accounts["main"]]
    semantic.update(config, accounts)
    setup["main"].fetched.clear()
    del setup["main"].messages[2]
    setup["main"].messages[4] = ("Новое письмо", "текст", datetime.now())
    assert semantic.update(config, accounts) == {"main": 1}
    assert setup["main"].fetched == [4]  # уже проиндексированные не скачиваются заново
    with semantic.open_index() as index:
        assert index.known("main", "INBOX") == {"1", "3", "4"}


def test_unknown_or_huge_size_is_indexed_without_the_body(setup, monkeypatch):
    config = load_config()
    original = FakeBox.search

    def sizes(self, folder, query, limit):
        summaries, total = original(self, folder, query, limit)
        for s in summaries:
            s["size_kb"] = {1: None, 2: 50 * 1024}.get(s["uid"], 1)
        return summaries, total

    monkeypatch.setattr(FakeBox, "search", sizes)
    semantic.update(config, [config.accounts["main"]])
    assert setup["main"].fetched == [3]  # размер неизвестен или больше 10 МБ — тело не скачивается


def test_max_new_limits_one_refresh(setup):
    config = load_config()
    assert semantic.update(config, list(config.accounts.values()), max_new=2) == {"main": 2, "work": 0}


def test_changing_the_model_rebuilds(setup, monkeypatch):
    config = load_config()
    semantic.update(config, list(config.accounts.values()))

    class Other(WordHash):
        name = "test:other"

    monkeypatch.setattr(semantic, "make_embedder", lambda config: Other())
    with pytest.raises(MailError, match="--rebuild"):
        semantic.search(config, "экзамен", list(config.accounts.values()), 3)
    assert semantic.update(config, list(config.accounts.values())) == {"main": 3, "work": 1}


def test_index_file_is_private(setup):
    config = load_config()
    semantic.update(config, list(config.accounts.values()))
    path = semantic.index_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "Матанализ".lower() not in path.read_bytes().decode("utf-8", "ignore").lower()  # тело не хранится


def test_empty_index_explains_what_to_do(setup):
    config = load_config()
    with pytest.raises(MailError, match="mail-mcp index"):
        semantic.search(config, "что угодно", list(config.accounts.values()), 5)


async def test_semantic_search_tool(setup):
    from mcp import Client

    config = load_config()
    semantic.update(config, list(config.accounts.values()))
    async with Client(server.mcp) as client:
        result = await client.call_tool("semantic_search", {"query": "оплата счёта", "limit": 1})
        data = result.structured_content
        assert data["messages"][0]["subject"] == "Счёт за декабрь"
        assert data["messages"][0]["uid"] == "AAMk-1" and data["messages"][0]["account"] == "work"
        only_main = await client.call_tool("semantic_search", {"query": "оплата счёта", "account": "main"})
        assert {m["account"] for m in only_main.structured_content["messages"]} == {"main"}


def test_voyage_request(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text(
        CONFIG.replace('[semantic]\nfolders = ["inbox"]', '[semantic]\nprovider = "voyage"'), encoding="utf-8"
    )
    config = load_config()
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="VOYAGE_API_KEY"):
        semantic.make_embedder(config)

    monkeypatch.setenv("VOYAGE_API_KEY", "k")
    sent = []

    class Response:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return {"data": [{"index": i, "embedding": [1.0, float(i)]} for i in reversed(range(len(self.body["input"])))]}

    monkeypatch.setattr(semantic.requests, "post", lambda url, **kw: sent.append((url, kw)) or Response(kw["json"]))
    embedder = semantic.make_embedder(config)
    vectors = embedder.documents([f"t{i}" for i in range(70)])
    assert vectors.shape == (70, 2) and len(sent) == 2  # пачки по 64
    url, kwargs = sent[0]
    assert url == semantic.VOYAGE_ENDPOINT and kwargs["headers"]["Authorization"] == "Bearer k"
    assert kwargs["json"]["model"] == "voyage-4" and kwargs["json"]["input_type"] == "document"
    assert abs(float(vectors[1] @ vectors[1]) - 1) < 1e-6  # нормированы
    embedder.query("q")
    assert sent[-1][1]["json"]["input_type"] == "query"


def test_missing_fastembed_is_a_clear_error(monkeypatch, tmp_path):
    import builtins

    real_import = builtins.__import__

    def no_fastembed(name, *args, **kwargs):
        if name == "fastembed":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_fastembed)
    semantic.LocalEmbedder._models.clear()
    with pytest.raises(ConfigError, match="--extra semantic"):
        semantic.LocalEmbedder("any").documents(["x"])


@pytest.mark.skipif(not os.environ.get("MAIL_MCP_REAL_MODEL"), reason="скачивает модель; MAIL_MCP_REAL_MODEL=1")
def test_real_local_model_understands_russian(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    embedder = semantic.LocalEmbedder(semantic.LOCAL_MODEL)
    docs = embedder.documents(["Экзамен переносится на четверг", "Ваш заказ отправлен", "Invoice for December"])
    assert int((docs @ embedder.query("когда экзамен?")).argmax()) == 0
    assert int((docs @ embedder.query("счёт за декабрь")).argmax()) == 2
    json.dumps(docs.tolist())  # обычные float
