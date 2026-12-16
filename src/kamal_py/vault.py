"""Named lookups using the user's authenticated vault CLI sessions."""

import asyncio
import json
import os
from typing import Literal, NotRequired, TypedDict

from pydantic import TypeAdapter

from kamal_py import onepassword
from kamal_py.runtime import Failure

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


class BWField(TypedDict):
    name: str
    value: str


class BWLogin(TypedDict):
    password: str


class BWItem(TypedDict):
    fields: NotRequired[list[BWField]]
    login: NotRequired[BWLogin]


class BWSSecret(TypedDict):
    key: str
    value: str


class LastPassItem(TypedDict):
    fullname: str
    password: str


class EnpassItem(TypedDict):
    title: str
    password: str
    label: NotRequired[str]


class Folder(TypedDict):
    id: str


class Resource(TypedDict):
    password: str


async def _read(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, _ = await proc.communicate()
    if proc.returncode:
        raise Failure(f"{args[0]} failed. Check the vault path and CLI session.")
    return stdout.decode().rstrip("\n")


async def _records[T](schema: type[T], *args: str) -> list[T]:
    value = json.loads(await _read(*args))
    validate = TypeAdapter(schema).validate_python
    if value == []:
        raise ValueError(f"{args[0]} returned no matching records")
    return [validate(row) for row in (value if isinstance(value, list) else [value])]


async def fetch_values(
    keys: list[str], adapter: VaultAdapter, account: str | None, source: str
) -> dict[str, str]:
    """Fetch named secrets using authenticated local vault CLIs."""
    result: dict[str, str] = {}
    fields: dict[str, onepassword.Reference] = {}
    for key in keys:
        path = source.rstrip("/") + "/" + key if source else key
        if path.startswith("-") or key.startswith("-"):
            raise ValueError("Invalid secret name")
        match adapter:
            case "env":
                result[key] = os.environ[key]
            case "1password":
                ref = path.removeprefix("op://")
                address = ref + "/password" if ref.count("/") == 1 else ref
                fields[ref] = ("op://" + address, False)
            case "aws_secrets_manager":
                value = await _read(
                    "aws",
                    "secretsmanager",
                    "get-secret-value",
                    "--secret-id",
                    path,
                    "--query",
                    "SecretString",
                    "--output",
                    "text",
                    *(["--profile", account] if account else []),
                )
                try:
                    data = json.loads(value)
                except json.JSONDecodeError:
                    data = value
                if isinstance(data, dict):
                    for name, secret in data.items():
                        result[f"{path}/{name}"] = (
                            secret if isinstance(secret, str) else json.dumps(secret)
                        )
                else:
                    result[path] = value
            case "gcp" | "gcp_secret_manager":
                parts = path.split("/")
                project, name, revision = (
                    ["default", key, "latest"] if len(parts) == 1 else [*parts, "latest"][:3]
                )
                result[f"{project}/{name}"] = await _read(
                    "gcloud",
                    "secrets",
                    "versions",
                    "access",
                    revision,
                    f"--secret={name}",
                    *([f"--project={project}"] if project != "default" else []),
                    *([f"--account={account}"] if account and account != "default" else []),
                )
            case "doppler":
                *location, name = path.split("/")
                if len(location) not in (0, 2):
                    raise ValueError("Expected project/config for Doppler")
                args = ["-p", location[0], "-c", location[1]] if location else []
                result[name] = await _read("doppler", "secrets", "get", name, "--plain", *args)
            case "bitwarden":
                item, _, field = path.partition("/")
                (entry,) = await _records(BWItem, "bw", "get", "item", item)
                if field:
                    result[path] = {v["name"]: v["value"] for v in entry.get("fields", [])}[field]
                else:
                    result[path] = entry.get("login", {})["password"]
            case "bitwarden-sm":
                args = ["get", path] if key != "all" else ["list", *([source] if source else [])]
                for item in await _records(BWSSecret, "bws", "secret", *args):
                    result[item["key"]] = item["value"]
            case "lastpass":
                for item in await _records(LastPassItem, "lpass", "show", path, "--json"):
                    result[item["fullname"]] = item["password"]
            case "enpass":
                title = key.rpartition("/")[0] or key
                for item in await _records(
                    EnpassItem, "enpass-cli", "-json", "-vault", source, "show", title
                ):
                    name = "/".join(filter(None, [item["title"], item.get("label")]))
                    if key in (item["title"], name) and item.get("password"):
                        if name in result:
                            raise ValueError(f"Duplicate Enpass field {name}")
                        result[name] = item["password"]
            case "passbolt":
                *folders, name = path.split("/")
                parent = ""
                for folder in folders:
                    condition = "Name == " + json.dumps(folder)
                    if parent:
                        condition += " && FolderParentID == " + json.dumps(parent)
                    matches = await _records(
                        Folder, "passbolt", "list", "folders", "--filter", condition, "--json"
                    )
                    if len(matches) != 1:
                        raise ValueError("Expected exactly one matching folder")
                    parent = matches[0]["id"]
                rows = await _records(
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
            case _:
                raise ValueError("Unknown vault adapter")
    if fields:
        resolved = await onepassword.read_many(dict.fromkeys(fields.values(), "op"), account)
        return {key: resolved[field] for key, field in fields.items()}
    return result
