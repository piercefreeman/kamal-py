from kamal_py.adapters import Lookup, _cli


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    account = lookup.account
    for path in lookup.paths:
        parts = path.split("/")
        project, name, revision = (
            ["default", path, "latest"] if len(parts) == 1 else [*parts, "latest"][:3]
        )
        result[f"{project}/{name}"] = await _cli.read(
            "gcloud",
            "secrets",
            "versions",
            "access",
            revision,
            f"--secret={name}",
            *([f"--project={project}"] if project != "default" else []),
            *([f"--account={account}"] if account and account != "default" else []),
        )
    return result
