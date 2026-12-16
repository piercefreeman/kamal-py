from typing import NotRequired, TypedDict

from kamal_py.adapters import Lookup, _cli


class EnpassItem(TypedDict):
    title: str
    password: str
    label: NotRequired[str]


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for key in lookup.keys:
        title = key.rpartition("/")[0] or key
        for item in await _cli.records(
            EnpassItem, "enpass-cli", "-json", "-vault", lookup.source, "show", title
        ):
            name = "/".join(filter(None, [item["title"], item.get("label")]))
            if key in (item["title"], name) and item.get("password"):
                if name in result:
                    raise ValueError(f"Duplicate Enpass field {name}")
                result[name] = item["password"]
    return result
