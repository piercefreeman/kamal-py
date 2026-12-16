import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from kamal_py import vault


@pytest.mark.parametrize(
    ("adapter", "data", "expected"),
    [
        ("bitwarden", '{"login":{"password":"test"}}', {"example": "test"}),
        ("bitwarden-sm", '[{"key":"item","value":"test"}]', {"item": "test"}),
        ("lastpass", '[{"fullname":"name","password":"test"}]', {"name": "test"}),
        ("aws_secrets_manager", '{"field":"test"}', {"example/field": "test"}),
    ],
)
def test_named_lookup(
    monkeypatch: pytest.MonkeyPatch,
    adapter: vault.VaultAdapter,
    data: str,
    expected: dict[str, str],
) -> None:
    monkeypatch.setattr(vault, "_read", AsyncMock(return_value=data))
    assert asyncio.run(vault.fetch_values(["example"], adapter, None, "")) == expected


@pytest.mark.parametrize("data", ["[]", '{"key":"example","value":3}', "[{}]"])
def test_invalid_response(monkeypatch: pytest.MonkeyPatch, data: str) -> None:
    monkeypatch.setattr(vault, "_read", AsyncMock(return_value=data))
    with pytest.raises((ValueError, ValidationError)):
        asyncio.run(vault.fetch_values(["example"], "bitwarden-sm", None, ""))
