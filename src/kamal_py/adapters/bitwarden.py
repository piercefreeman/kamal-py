from typing import NotRequired, TypedDict

from kamal_py.adapters import Lookup, _cli


class BWField(TypedDict):
    name: str
    value: str


class BWLogin(TypedDict):
    password: str


class BWItem(TypedDict):
    fields: NotRequired[list[BWField]]
    login: NotRequired[BWLogin]


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in lookup.paths:
        item, _, field = path.partition("/")
        (entry,) = await _cli.records(BWItem, "bw", "get", "item", item)
        if field:
            result[path] = {v["name"]: v["value"] for v in entry.get("fields", [])}[field]
        else:
            result[path] = entry.get("login", {})["password"]
    return result
