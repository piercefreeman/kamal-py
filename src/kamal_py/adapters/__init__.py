"""Shared inputs for one batch of named secret lookups."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Lookup:
    keys: list[str]
    account: str | None
    source: str

    def __post_init__(self) -> None:
        if self.source.startswith("-") or any(key.startswith("-") for key in self.keys):
            raise ValueError("Invalid secret name")

    def path(self, key: str) -> str:
        return self.source.rstrip("/") + "/" + key if self.source else key

    @property
    def paths(self) -> list[str]:
        return [self.path(key) for key in self.keys]
