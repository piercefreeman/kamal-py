from typing import TypedDict

from kamal_py.adapters import Lookup, _cli


class LastPassItem(TypedDict):
    fullname: str
    password: str


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in lookup.paths:
        for item in await _cli.records(LastPassItem, "lpass", "show", path, "--json"):
            result[item["fullname"]] = item["password"]
    return result
