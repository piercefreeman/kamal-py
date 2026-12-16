from typing import TypedDict

from kamal_py.adapters import Lookup, _cli


class BWSSecret(TypedDict):
    key: str
    value: str


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    source = lookup.source
    for key in lookup.keys:
        args = (
            ["get", lookup.path(key)] if key != "all" else ["list", *([source] if source else [])]
        )
        for item in await _cli.records(BWSSecret, "bws", "secret", *args):
            result[item["key"]] = item["value"]
    return result
