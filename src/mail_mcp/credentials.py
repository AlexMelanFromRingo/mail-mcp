"""Учётные данные: хранение (файлы 0600), получение токенов и интерактивный вход.

Пароли приложений и OAuth refresh-токены лежат в ~/.config/mail-mcp/credentials/<аккаунт>.json
с правами 0600 (OS keyring под WSL обычно недоступен). Интерактивные функции login_*
вызываются только из CLI: у MCP-сервера stdout занят протоколом.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import webbrowser
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from typing import Any, Literal

from .config import Account, Config, config_dir
from .errors import AuthError, ConfigError, MailError

GOOGLE_SCOPES = ["https://mail.google.com/"]  # единственный scope, который даёт IMAP/SMTP
MICROSOFT_SCOPES = [
    "https://outlook.office.com/IMAP.AccessAsUser.All",
    "https://outlook.office.com/SMTP.Send",
]  # offline_access MSAL добавляет сам (и запрещает передавать явно)

_refresh_lock = threading.Lock()  # инструменты могут выполняться параллельно в разных потоках


@dataclass(frozen=True)
class AuthInfo:
    mechanism: Literal["password", "xoauth2"]
    username: str
    secret: str  # пароль или access-токен

    def __repr__(self) -> str:  # не светим секрет в логах и трейсбеках
        return f"AuthInfo({self.mechanism!r}, {self.username!r}, secret=***)"


# --- хранилище -------------------------------------------------------------------


def _store_dir() -> Path:
    return config_dir() / "credentials"


def _cred_path(account: Account) -> Path:
    return _store_dir() / f"{account.name}.json"


def load_secret(account: Account) -> dict[str, Any]:
    path = _cred_path(account)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_secret(account: Account, data: dict[str, Any]) -> None:
    """Атомарная запись с правами 0600: временный файл в той же папке, затем rename."""
    directory = _store_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{account.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({**data, "email": account.email}, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _cred_path(account))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def delete_secret(account: Account) -> bool:
    path = _cred_path(account)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def has_credentials(account: Account) -> bool:
    data = load_secret(account)
    if data.get("email") not in (None, account.email):
        return False  # в конфиге поменяли адрес — старые данные не годятся
    key = "password" if account.auth == "password" else account.oauth_provider
    return key in data


def _not_logged_in(account: Account, reason: str = "нет сохранённых учётных данных") -> AuthError:
    return AuthError(
        f"Аккаунт {account.name!r} ({account.email}): {reason}. "
        f"Пользователю нужно выполнить в терминале: mail-mcp login {account.name}"
    )


# --- получение секрета для IMAP/SMTP ---------------------------------------------


def get_auth(account: Account, config: Config) -> AuthInfo:
    if not has_credentials(account):
        raise _not_logged_in(account)
    data = load_secret(account)
    if account.auth == "password":
        return AuthInfo("password", account.username, data["password"])
    if account.oauth_provider == "google":
        return AuthInfo("xoauth2", account.username, _google_access_token(account, data))
    return AuthInfo("xoauth2", account.username, _microsoft_access_token(account, config, data))


def _google_access_token(account: Account, data: dict[str, Any]) -> str:
    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    with _refresh_lock:
        creds = Credentials.from_authorized_user_info(data["google"], GOOGLE_SCOPES)
        if creds.valid:
            return creds.token
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise _not_logged_in(
                account,
                "Google отклонил refresh-токен (отозван, сменён пароль, или OAuth-приложение "
                f"в статусе Testing — тогда токен живёт 7 дней). Детали: {e}",
            ) from e
        except TransportError as e:
            raise MailError(
                f"{account.name}: не удалось связаться с Google для обновления токена (нет сети?): {e}"
            ) from e
        data["google"] = json.loads(creds.to_json())
        save_secret(account, data)
        return creds.token


def _microsoft_app(config: Config, cache: Any) -> Any:
    import msal

    if not config.microsoft_client_id:
        raise ConfigError("Для Microsoft OAuth заполни [oauth.microsoft] client_id в accounts.toml")
    return msal.PublicClientApplication(
        config.microsoft_client_id,
        authority=f"https://login.microsoftonline.com/{config.microsoft_tenant}",
        token_cache=cache,
    )


def _microsoft_access_token(account: Account, config: Config, data: dict[str, Any]) -> str:
    import msal

    with _refresh_lock:
        cache = msal.SerializableTokenCache()
        cache.deserialize(data["microsoft"])
        app = _microsoft_app(config, cache)
        accounts = app.get_accounts(username=account.email) or app.get_accounts()
        try:
            result = app.acquire_token_silent(MICROSOFT_SCOPES, account=accounts[0]) if accounts else None
        except Exception as e:  # MSAL пробрасывает сетевые ошибки requests как есть
            raise MailError(
                f"{account.name}: не удалось связаться с Microsoft для обновления токена (нет сети?): "
                f"{type(e).__name__}: {e}"
            ) from e
        if not result or "access_token" not in result:
            detail = (result or {}).get("error_description", "токен не найден в кэше")
            raise _not_logged_in(account, f"Microsoft не выдал токен: {detail}")
        if cache.has_state_changed:
            data["microsoft"] = cache.serialize()
            save_secret(account, data)
        return result["access_token"]


# --- интерактивный вход (только CLI) ---------------------------------------------


def login(account: Account, config: Config) -> None:
    if account.auth == "password":
        _login_password(account)
    elif account.oauth_provider == "google":
        _login_google(account, config)
    else:
        _login_microsoft(account, config)


def _login_password(account: Account) -> None:
    hint = ""
    if account.provider == "gmail":
        hint = " (пароль приложения: myaccount.google.com/apppasswords, нужна включённая 2FA)"
    password = getpass(f"Пароль для {account.username}{hint}: ")
    if account.provider == "gmail":
        password = password.replace(" ", "")  # Google показывает его как «abcd efgh ijkl mnop»
    if not password:
        raise AuthError("Пустой пароль — ничего не сохранено")
    save_secret(account, {"password": password})


def _login_google(account: Account, config: Config) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets = config.google_client_secrets
    if not secrets or not secrets.exists():
        raise ConfigError(
            f"Не найден JSON OAuth-клиента Google ({secrets or 'не задан'}). "
            "Создай его в Google Cloud Console (APIs & Services → Credentials → "
            "OAuth client ID → Desktop app) и укажи путь в [oauth.google] client_secrets_file."
        )
    try:
        webbrowser.get()
        can_open = True
    except webbrowser.Error:
        can_open = False  # WSL без wslview, headless-сервер — просто печатаем ссылку

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), scopes=GOOGLE_SCOPES)
    creds = flow.run_local_server(
        port=0,
        open_browser=can_open,
        authorization_prompt_message=(
            f"Открой ссылку и войди именно как {account.email}:\n{{url}}\n"
        ),
        success_message="Готово, вкладку можно закрыть и вернуться в терминал.",
        login_hint=account.email,
        prompt="consent",  # без этого при повторном входе Google не выдаёт refresh_token
    )
    if not creds.refresh_token:
        raise AuthError("Google не вернул refresh_token — попробуй ещё раз")
    save_secret(account, {"google": json.loads(creds.to_json())})


def _login_microsoft(account: Account, config: Config) -> None:
    import msal

    cache = msal.SerializableTokenCache()
    app = _microsoft_app(config, cache)
    flow = app.initiate_device_flow(scopes=MICROSOFT_SCOPES)
    if "user_code" not in flow:
        raise AuthError(f"Microsoft отказал в device flow: {flow.get('error_description', flow)}")
    print(flow["message"], f"\n(входи как {account.email})", flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise AuthError(f"Вход не удался: {result.get('error_description', result)}")
    signed_in = (result.get("id_token_claims") or {}).get("preferred_username", "")
    if signed_in and signed_in.lower() != account.email.lower():
        raise AuthError(f"Ты вошёл как {signed_in}, а аккаунт настроен на {account.email} — не сохраняю")
    save_secret(account, {"microsoft": cache.serialize()})
