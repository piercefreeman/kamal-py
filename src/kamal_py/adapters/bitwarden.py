from typing import NotRequired, TypedDict

from kamal_py.adapters import Lookup, _cli


class BWField(TypedDict):
    name: str
    value: NotRequired[str | None]


class BWLogin(TypedDict):
    password: NotRequired[str | None]


class BWItem(TypedDict):
    fields: NotRequired[list[BWField] | None]
    login: NotRequired[BWLogin | None]


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in lookup.paths:
        item, _, field = path.partition("/")
        (entry,) = await _cli.records(BWItem, "bw", "get", "item", item)
        if field:
            value = {v["name"]: v.get("value") for v in entry.get("fields") or []}.get(field)
        else:
            login = entry.get("login")
            value = login.get("password") if login else None
        if value is None:
            raise ValueError("Bitwarden did not return the requested credential")
        result[path] = value
    return result
