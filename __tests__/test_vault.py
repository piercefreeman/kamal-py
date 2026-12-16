import asyncio
from typing import get_args
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from kamal_py import onepassword, vault
from kamal_py.adapters import _cli, onepassword as op


def test_adapters_match_cli_choices() -> None:
    assert set(get_args(vault.VaultAdapter)) == vault._ADAPTERS.keys()
    assert onepassword.read_many is op.read_many


def test_env_uses_unprefixed_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIRST", "a")
    monkeypatch.setenv("SECOND", "b")
    assert asyncio.run(vault.fetch_values(["FIRST", "SECOND"], "env", None, "prefix")) == {
        "FIRST": "a",
        "SECOND": "b",
    }


@pytest.mark.parametrize(
    ("adapter", "data", "expected"),
    [
        ("bitwarden", '{"login":{"password":"test"}}', {"example": "test"}),
        ("bitwarden-sm", '[{"key":"item","value":"test"}]', {"item": "test"}),
        ("lastpass", '[{"fullname":"name","password":"test"}]', {"name": "test"}),
        ("aws_secrets_manager", '{"field":"test"}', {"example/field": "test"}),
        ("doppler", "test", {"example": "test"}),
        ("enpass", '{"title":"example","password":"test"}', {"example": "test"}),
        ("passbolt", '[{"password":"test"}]', {"example": "test"}),
    ],
)
def test_named_lookup(
    monkeypatch: pytest.MonkeyPatch,
    adapter: vault.VaultAdapter,
    data: str,
    expected: dict[str, str],
) -> None:
    monkeypatch.setattr(_cli, "read", AsyncMock(return_value=data))
    assert asyncio.run(vault.fetch_values(["example"], adapter, None, "")) == expected


@pytest.mark.parametrize("adapter", ["gcp", "gcp_secret_manager"])
def test_gcp_aliases(monkeypatch: pytest.MonkeyPatch, adapter: vault.VaultAdapter) -> None:
    read = AsyncMock(return_value="test")
    monkeypatch.setattr(_cli, "read", read)
    assert asyncio.run(vault.fetch_values(["item/2"], adapter, "work", "project/")) == {
        "project/item": "test"
    }
    read.assert_awaited_once_with(
        "gcloud",
        "secrets",
        "versions",
        "access",
        "2",
        "--secret=item",
        "--project=project",
        "--account=work",
    )


@pytest.mark.parametrize(("source", "key"), [("--bad", "key"), ("vault", "--bad")])
def test_validate_before_any_lookup(monkeypatch: pytest.MonkeyPatch, source: str, key: str) -> None:
    read = AsyncMock()
    monkeypatch.setattr(_cli, "read", read)
    with pytest.raises(ValueError, match="Invalid secret name"):
        asyncio.run(vault.fetch_values(["first", key], "aws_secrets_manager", None, source))
    read.assert_not_awaited()


@pytest.mark.parametrize("data", ["[]", '{"key":"example","value":3}', "[{}]"])
def test_invalid_response(monkeypatch: pytest.MonkeyPatch, data: str) -> None:
    monkeypatch.setattr(_cli, "read", AsyncMock(return_value=data))
    with pytest.raises((ValueError, ValidationError)):
        asyncio.run(vault.fetch_values(["example"], "bitwarden-sm", None, ""))
