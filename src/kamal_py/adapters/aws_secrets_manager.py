import json

from kamal_py.adapters import Lookup, _cli


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    account = lookup.account
    for path in lookup.paths:
        value = await _cli.read(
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
                result[f"{path}/{name}"] = secret if isinstance(secret, str) else json.dumps(secret)
        else:
            result[path] = value
    return result
