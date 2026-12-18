"""HTTP для API-бэкендов (Gmail API, Microsoft Graph): OAuth-токен, повторы и понятные ошибки."""

from __future__ import annotations

import time
from typing import Any

import requests

from .. import credentials
from ..config import Account, Config
from ..errors import AuthError, MailError

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_WAIT = 10.0


class ApiSession:
    """requests.Session с токеном аккаунта. Один экземпляр — на один открытый ящик."""

    def __init__(self, account: Account, config: Config, base_url: str, service: str,
                 headers: dict[str, str] | None = None) -> None:
        self.account = account
        self.config = config
        self.base_url = base_url.rstrip("/")
        self.service = service
        self.session = requests.Session()
        self.session.headers.update(headers or {})
        self._token: str | None = None

    def close(self) -> None:
        self.session.close()

    def _auth(self) -> str:
        if self._token is None:
            self._token = credentials.access_token(self.account, self.config)
        return self._token

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json: Any = None,
        data: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        missing_ok: bool = False,
    ) -> requests.Response | None:
        """Запрос с повтором при 401 (свежий токен) и 429/5xx. missing_ok: 404 → None вместо ошибки."""
        url = path if path.startswith("https://") else self.base_url + path
        response: requests.Response | None = None
        for attempt in range(3):
            try:
                response = self.session.request(
                    method, url, params=params, json=json, data=data, timeout=60,
                    headers={"Authorization": f"Bearer {self._auth()}", **(headers or {})},
                )
            except requests.RequestException as e:
                raise MailError(f"{self.account.name}: {self.service} недоступен ({type(e).__name__}: {e})") from e
            if response.status_code == 401 and attempt == 0:
                self._token = None  # токен могли отозвать или он истёк между вызовами
                continue
            if response.status_code in RETRY_STATUS and attempt < 2:
                time.sleep(_retry_after(response, attempt))
                continue
            break
        assert response is not None
        if response.status_code == 404 and missing_ok:
            return None
        if response.status_code >= 400:
            raise self._error(response)
        return response

    def json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.request(method, path, **kwargs)
        if response is None:
            return None
        return response.json() if response.content else {}

    def _error(self, response: requests.Response) -> MailError:
        detail = _error_text(response)
        where = f"{self.account.name}: {self.service}"
        if response.status_code == 401:
            return AuthError(
                f"{where} не принял токен ({detail}). Пользователю нужно войти заново: mail-mcp login {self.account.name}"
            )
        if response.status_code == 403 and any(w in detail.lower() for w in ("scope", "insufficient", "permission")):
            return AuthError(
                f"{where}: не хватает прав ({detail}). Войди заново, чтобы выдать нужные: mail-mcp login {self.account.name}"
            )
        if response.status_code == 413:
            return MailError(
                f"{where}: запрос слишком большой ({detail}). Убери часть вложений или уменьши их "
                "либо раздели письмо на несколько."
            )
        if response.status_code == 429:
            return MailError(f"{where}: слишком много запросов, попробуй через минуту ({detail})")
        return MailError(f"{where} ответил {response.status_code}: {detail}")


def _retry_after(response: requests.Response, attempt: int) -> float:
    try:
        wait = float(response.headers.get("Retry-After", ""))
    except ValueError:
        wait = 2.0**attempt
    return max(0.0, min(wait, MAX_RETRY_WAIT))


def _error_text(response: requests.Response) -> str:
    """Gmail: {"error": {"message", "status"}}; Graph: {"error": {"code", "message"}}."""
    try:
        error = response.json().get("error", {})
    except ValueError:
        return response.text[:300] or response.reason
    if isinstance(error, dict):
        parts = [str(error.get(k)) for k in ("code", "status", "message") if error.get(k) and not isinstance(error.get(k), int)]
        return ": ".join(parts) or response.reason
    return str(error)[:300]
