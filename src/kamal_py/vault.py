"""Dispatch typed secret lookups to the selected credential provider."""

from collections.abc import Awaitable, Callable
from typing import Literal

from kamal_py.adapters import (
    Lookup,
    aws_secrets_manager,
    bitwarden,
    bitwarden_sm,
    doppler,
    enpass,
    env,
    gcp_secret_manager,
    lastpass,
    onepassword,
    passbolt,
)

VaultAdapter = Literal[
    "env",
    "1password",
    "aws_secrets_manager",
    "gcp",
    "gcp_secret_manager",
    "doppler",
    "enpass",
    "bitwarden",
    "bitwarden-sm",
    "passbolt",
    "lastpass",
]

_ADAPTERS: dict[VaultAdapter, Callable[[Lookup], Awaitable[dict[str, str]]]] = {
    "env": env.fetch,
    "1password": onepassword.fetch,
    "aws_secrets_manager": aws_secrets_manager.fetch,
    "gcp": gcp_secret_manager.fetch,
    "gcp_secret_manager": gcp_secret_manager.fetch,
    "doppler": doppler.fetch,
    "enpass": enpass.fetch,
    "bitwarden": bitwarden.fetch,
    "bitwarden-sm": bitwarden_sm.fetch,
    "passbolt": passbolt.fetch,
    "lastpass": lastpass.fetch,
}


async def fetch_values(
    keys: list[str], adapter: VaultAdapter, account: str | None, source: str
) -> dict[str, str]:
    """Fetch named secrets using authenticated local vault CLIs."""
    fetch = _ADAPTERS.get(adapter)
    if fetch is None:
        raise ValueError("Unknown vault adapter")
    return await fetch(Lookup(keys, account, source))
