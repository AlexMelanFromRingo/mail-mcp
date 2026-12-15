"""Маршрутизатор: по строке от Claude («main», «учёба», «me@uni.edu», None) выбрать ящик."""

from __future__ import annotations

from .config import Account, Config
from .errors import AccountNotFound

ALL_ACCOUNTS = {"all", "*", "все", "всё"}


def _norm(text: str) -> str:
    """Регистронезависимое сравнение, ё == е, без пробелов по краям."""
    return text.strip().casefold().replace("ё", "е")


def available(config: Config) -> str:
    """Перечень ящиков для текста ошибок — Claude по нему сможет исправиться сам."""
    parts = []
    for acc in config.accounts.values():
        aliases = f", алиасы: {', '.join(acc.aliases)}" if acc.aliases else ""
        parts.append(f"{acc.name} ({acc.email}{aliases})")
    return "; ".join(parts)


def resolve_account(config: Config, ref: str | None, *, for_send: bool = False) -> Account:
    """Найти аккаунт по тому, что передал Claude.

    ref:      имя секции из accounts.toml ("main"), один из aliases ("учёба"),
              email ("me@student.uni.edu") — или None, если Claude ящик не указал.
    for_send: True, когда аккаунт нужен для send_email / save_draft
              (ошибка здесь = письмо уходит не с того адреса).

    Правила намеренно строгие:
    - только точное совпадение (без учёта регистра, ё == е) с именем, алиасом или email;
      «студ» не найдёт «студенческая» — промах дешевле, чем письмо не с того адреса;
    - без ref ящик по умолчанию берётся только для чтения; отправка требует явного ящика;
    - совпадение с несколькими ящиками (общий алиас) — ошибка, а не «первый попавшийся».

    Текст AccountNotFound содержит список ящиков: Claude по нему исправится или переспросит.
    """
    if ref is None or not ref.strip():
        if for_send:
            raise AccountNotFound(
                f"Для отправки ящик нужно указать явно (account). Доступные: {available(config)}"
            )
        if config.default is None:
            raise AccountNotFound(
                f"Ящик не указан, а default в accounts.toml не задан. Доступные: {available(config)}"
            )
        return config.accounts[config.default]

    key = _norm(ref)
    matches = [
        acc
        for acc in config.accounts.values()
        if key in {_norm(acc.name), _norm(acc.email), *map(_norm, acc.aliases)}
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise AccountNotFound(f"Нет ящика {ref!r}. Доступные: {available(config)}")
    names = ", ".join(acc.name for acc in matches)
    raise AccountNotFound(f"{ref!r} подходит сразу к нескольким ящикам ({names}) — укажи имя ящика.")


def resolve_many(config: Config, ref: str | None) -> list[Account]:
    """Как resolve_account, но "all"/"все" раскрывается во все ящики (только для чтения)."""
    if ref is not None and _norm(ref) in ALL_ACCOUNTS:
        return list(config.accounts.values())
    return [resolve_account(config, ref)]
