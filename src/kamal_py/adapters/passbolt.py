import json
from typing import TypedDict

from kamal_py.adapters import Lookup, _cli


class Folder(TypedDict):
    id: str


class Resource(TypedDict):
    password: str


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in lookup.paths:
        *folders, name = path.split("/")
        parent = ""
        for folder in folders:
            condition = "Name == " + json.dumps(folder)
            if parent:
                condition += " && FolderParentID == " + json.dumps(parent)
            matches = await _cli.records(
                Folder, "passbolt", "list", "folders", "--filter", condition, "--json"
            )
            if len(matches) != 1:
                raise ValueError("Expected exactly one matching folder")
            parent = matches[0]["id"]
        rows = await _cli.records(
            Resource,
            "passbolt",
            "list",
            "resources",
            "--filter",
            "Name == " + json.dumps(name),
            *(["--folder", parent] if parent else []),
            "--column",
            "name",
            "--column",
            "password",
            "--json",
        )
        if len(rows) != 1:
            raise ValueError("Expected exactly one matching resource")
        result[name] = rows[0]["password"]
    return result
