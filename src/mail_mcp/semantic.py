"""Семантический поиск: «письма про перенос экзамена» находятся, даже если там «сессию сдвинули».

Индекс — SQLite с правами 0600 в папке конфигурации. В нём только нужное для поиска и выдачи:
ящик, папка, uid, дата, отправитель, тема и вектор. Текст писем не хранится, но из векторов его можно
частично восстановить (инверсия эмбеддингов), так что файл защищается как сама почта. Вектор считается
из темы, отправителя и начала тела — того, что увидел бы человек (скрытый HTML вырезан).

provider = "local"  — модель fastembed на этой машине, текст никуда не уходит (по умолчанию).
provider = "voyage" — Voyage AI через MongoDB Atlas: тема, отправитель и начало тела уходят в их API.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

import requests

from . import compose
from .backends import Query, open_mailbox
from .config import Account, Config, config_dir
from .errors import ConfigError, MailError

if TYPE_CHECKING:
    import numpy as np

LOCAL_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"  # 0.2 ГБ, ~50 языков
VOYAGE_MODEL = "voyage-4"
VOYAGE_ENDPOINT = "https://ai.mongodb.com/v1/embeddings"
TEXT_CHARS = 2000
SKIP_BODY_KB = 10 * 1024  # письма больше 10 МБ (или неизвестного размера) — только тема и отправитель
BATCH = 32

Progress = Callable[[str], None]


def _np() -> Any:
    try:
        import numpy
    except ImportError as e:
        raise ConfigError("Семантическому поиску нужен numpy: uv sync --extra semantic") from e
    return numpy


def _normalize(vectors: Any) -> Any:
    np = _np()
    vectors = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.where(norms == 0, 1, norms)


class Embedder(Protocol):
    name: str  # сменился — старые векторы несравнимы, индекс пересобирается

    def documents(self, texts: list[str]) -> np.ndarray: ...

    def query(self, text: str) -> np.ndarray: ...


class LocalEmbedder:
    _models: ClassVar[dict[str, Any]] = {}
    _lock = threading.Lock()

    def __init__(self, model: str) -> None:
        self.model = model
        self.name = f"local:{model}"

    def _load(self) -> Any:
        with LocalEmbedder._lock:  # модель грузится секунды, а инструменты идут параллельно
            if self.model not in LocalEmbedder._models:
                try:
                    from fastembed import TextEmbedding
                except ImportError as e:
                    raise ConfigError(
                        'provider = "local" требует fastembed: uv sync --extra semantic '
                        "(или provider = \"voyage\" в [semantic])"
                    ) from e
                # первый запуск скачивает модель с Hugging Face в папку конфигурации
                LocalEmbedder._models[self.model] = TextEmbedding(self.model, cache_dir=str(config_dir() / "models"))
            return LocalEmbedder._models[self.model]

    def documents(self, texts: list[str]) -> np.ndarray:
        return _normalize(list(self._load().passage_embed(texts, batch_size=BATCH)))

    def query(self, text: str) -> np.ndarray:
        return _normalize(list(self._load().query_embed(text)))[0]


class VoyageEmbedder:
    def __init__(self, model: str, endpoint: str) -> None:
        self.model, self.endpoint = model, endpoint
        self.name = f"voyage:{model}"
        self.key = os.environ.get("VOYAGE_API_KEY", "")
        if not self.key:
            raise ConfigError(
                'provider = "voyage": задай VOYAGE_API_KEY в окружении MCP-сервера '
                "(claude mcp add … -e VOYAGE_API_KEY=…) или верни provider = \"local\""
            )

    def _embed(self, texts: list[str], input_type: str) -> np.ndarray:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), 64):
            try:
                response = requests.post(
                    self.endpoint, timeout=60, headers={"Authorization": f"Bearer {self.key}"},
                    json={"input": texts[start : start + 64], "model": self.model, "input_type": input_type,
                          "truncation": True},
                )
            except requests.RequestException as e:
                raise MailError(f"Voyage AI недоступен: {type(e).__name__}: {e}") from e
            if response.status_code >= 400:
                raise MailError(f"Voyage AI ответил {response.status_code}: {response.text[:300]}")
            data = sorted(response.json()["data"], key=lambda item: item["index"])
            vectors += [item["embedding"] for item in data]
        return _normalize(vectors)

    def documents(self, texts: list[str]) -> np.ndarray:
        return self._embed(texts, "document")

    def query(self, text: str) -> np.ndarray:
        return self._embed([text], "query")[0]


def make_embedder(config: Config) -> Embedder:
    settings = config.semantic
    if settings.provider == "voyage":
        return VoyageEmbedder(settings.model or VOYAGE_MODEL, settings.endpoint)
    return LocalEmbedder(settings.model or LOCAL_MODEL)


# --- хранилище -------------------------------------------------------------------


def index_path() -> Path:
    return config_dir() / "index" / "semantic.db"


class Index:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if not path.exists():  # файл создаём сами с 0600: журналы SQLite наследуют его права
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages (
                account TEXT NOT NULL, folder TEXT NOT NULL, uid TEXT NOT NULL,
                received TEXT, sender TEXT, subject TEXT, vector BLOB NOT NULL,
                PRIMARY KEY (account, folder, uid)
            );
            """
        )

    def close(self) -> None:
        self.db.close()

    def use_embedder(self, name: str, rebuild: bool = False) -> None:
        row = self.db.execute("SELECT value FROM meta WHERE key = 'embedder'").fetchone()
        if rebuild or (row and row[0] != name):
            self.db.execute("DELETE FROM messages")  # векторы разных моделей несравнимы
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('embedder', ?)", (name,))
        self.db.commit()

    def known(self, account: str, folder: str) -> set[str]:
        rows = self.db.execute("SELECT uid FROM messages WHERE account = ? AND folder = ?", (account, folder))
        return {uid for (uid,) in rows}

    def remove(self, account: str, folder: str, uids: Iterable[str]) -> None:
        self.db.executemany("DELETE FROM messages WHERE account = ? AND folder = ? AND uid = ?",
                            [(account, folder, uid) for uid in uids])
        self.db.commit()

    def add(self, rows: list[tuple[str, str, str, str | None, str, str, bytes]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        self.db.commit()

    def drop_accounts_except(self, names: Iterable[str]) -> None:
        names = list(names)
        placeholders = ",".join("?" * len(names)) or "''"
        self.db.execute(f"DELETE FROM messages WHERE account NOT IN ({placeholders})", names)
        self.db.commit()

    def rows(self, accounts: list[str]) -> list[tuple[str, str, str, str | None, str, str, bytes]]:
        placeholders = ",".join("?" * len(accounts))
        return self.db.execute(
            f"SELECT account, folder, uid, received, sender, subject, vector FROM messages "
            f"WHERE account IN ({placeholders})", accounts,
        ).fetchall()

    def stats(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT account, COUNT(*) FROM messages GROUP BY account").fetchall())


@contextmanager
def open_index() -> Iterator[Index]:
    index = Index(index_path())
    try:
        yield index
    finally:
        index.close()


# --- индексация и поиск ----------------------------------------------------------


def _document(msg: Any, summary: dict[str, Any]) -> str:
    body = compose.body_text(msg).text if msg is not None else ""
    return f"Subject: {summary.get('subject', '')}\nFrom: {summary.get('from', '')}\n\n{body[:TEXT_CHARS]}"


def update(
    config: Config, accounts: list[Account], *, rebuild: bool = False, max_new: int | None = None,
    progress: Progress = lambda _: None,
) -> dict[str, int]:
    """Добавить в индекс новые письма и убрать исчезнувшие. Возвращает число добавленных по ящикам."""
    embedder = make_embedder(config)
    settings = config.semantic
    added: dict[str, int] = {}
    budget = max_new
    with open_index() as index:
        index.use_embedder(embedder.name, rebuild)
        index.drop_accounts_except(config.accounts)  # ящик убрали из конфига — его письма тоже
        for acc in accounts:
            added[acc.name] = 0
            with open_mailbox(acc, config) as box:
                for wanted in settings.folders:
                    try:
                        folder = box.resolve_folder(wanted)
                    except MailError:
                        continue  # у ящика нет такой папки — не ошибка
                    summaries, _ = box.search(folder, Query(), settings.max_per_folder)
                    current = {str(s["uid"]): s for s in summaries}
                    known = index.known(acc.name, folder)
                    index.remove(acc.name, folder, known - current.keys())  # перенесли или удалили
                    new = [s for uid, s in current.items() if uid not in known]
                    if budget is not None:
                        new, budget = new[:budget], max(budget - len(new), 0)
                    for start in range(0, len(new), BATCH):
                        batch = new[start : start + BATCH]
                        texts = []
                        for summary in batch:
                            msg = None
                            size = summary.get("size_kb")
                            # размер неизвестен — тоже не качаем: письмо может оказаться любым
                            if size is not None and size <= SKIP_BODY_KB:
                                raw, _ = box.fetch(folder, summary["uid"])
                                msg = compose.parse_message(raw)
                            texts.append(_document(msg, summary))
                        vectors = embedder.documents(texts)
                        index.add([
                            (acc.name, folder, str(s["uid"]), s.get("date"), s.get("from", ""), s.get("subject", ""),
                             vector.tobytes())
                            for s, vector in zip(batch, vectors, strict=True)
                        ])
                        added[acc.name] += len(batch)
                        progress(f"{acc.name}/{folder}: +{min(start + BATCH, len(new))} из {len(new)}")
    return added


def search(config: Config, query: str, accounts: list[Account], limit: int) -> list[dict[str, Any]]:
    np = _np()
    embedder = make_embedder(config)
    by_name = {acc.name: acc for acc in accounts}
    with open_index() as index:
        stored = index.db.execute("SELECT value FROM meta WHERE key = 'embedder'").fetchone()
        rows = index.rows(list(by_name))
    if not rows:
        raise MailError("Индекс семантического поиска пуст. Пользователю нужно выполнить: mail-mcp index")
    if stored and stored[0] != embedder.name:
        raise MailError(f"Индекс построен моделью {stored[0]}, а в настройках {embedder.name}: выполни mail-mcp index --rebuild")
    matrix = np.frombuffer(b"".join(row[6] for row in rows), dtype=np.float32).reshape(len(rows), -1)
    scores = matrix @ embedder.query(query)
    best = np.argsort(-scores)[:limit]
    results = []
    for i in best:
        account, folder, uid, received, sender, subject, _ = rows[i]
        results.append({
            "account": account,
            "folder": folder,
            # IMAP uid — число, id Gmail API и Graph — строка: отдаём так же, как search_emails
            "uid": int(uid) if by_name[account].api == "imap" and uid.isdigit() else uid,
            "date": received,
            "from": sender,
            "subject": subject,
            "score": round(float(scores[i]), 3),
        })
    return results


def freshness() -> str | None:
    path = index_path()
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if path.exists() else None
