from dataclasses import replace

import pytest

from mail_mcp.config import load_config
from mail_mcp.errors import AccountNotFound
from mail_mcp.router import resolve_account, resolve_many

CONFIG = """
default = "main"

[accounts.main]
email = "Me@Gmail.com"
provider = "gmail"
aliases = ["основная", "личная"]

[accounts.student]
email = "me@student.uni.edu"
provider = "gmail"
aliases = ["Студенческая", "учёба"]
"""


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "accounts.toml"
    path.write_text(CONFIG, encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("main", "main"),
        ("  STUDENT ", "student"),
        ("me@gmail.com", "main"),  # email без учёта регистра
        ("студенческая", "student"),  # алиас без учёта регистра
        ("учеба", "student"),  # ё == е
        ("Личная", "main"),
    ],
)
def test_exact_matches(config, ref, expected):
    assert resolve_account(config, ref).name == expected
    assert resolve_account(config, ref, for_send=True).name == expected


def test_default_only_for_reading(config):
    assert resolve_account(config, None).name == "main"
    with pytest.raises(AccountNotFound, match="явно"):
        resolve_account(config, None, for_send=True)
    with pytest.raises(AccountNotFound, match="явно"):
        resolve_account(config, "  ", for_send=True)


def test_no_fuzzy_matching_and_error_lists_accounts(config):
    with pytest.raises(AccountNotFound) as err:
        resolve_account(config, "студ")
    assert "student (me@student.uni.edu, алиасы: Студенческая, учёба)" in str(err.value)


def test_shared_alias_is_ambiguous(config):
    config.accounts["main"] = replace(config.accounts["main"], aliases=("учёба",))
    with pytest.raises(AccountNotFound, match="нескольким"):
        resolve_account(config, "учёба")


def test_all_expands_only_in_resolve_many(config):
    assert [a.name for a in resolve_many(config, "Все")] == ["main", "student"]
    assert [a.name for a in resolve_many(config, None)] == ["main"]
    with pytest.raises(AccountNotFound):
        resolve_account(config, "all", for_send=True)
