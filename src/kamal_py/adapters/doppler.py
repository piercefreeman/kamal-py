from kamal_py.adapters import Lookup, _cli


async def fetch(lookup: Lookup) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in lookup.paths:
        *location, name = path.split("/")
        if len(location) not in (0, 2):
            raise ValueError("Expected project/config for Doppler")
        args = ["-p", location[0], "-c", location[1]] if location else []
        result[name] = await _cli.read("doppler", "secrets", "get", name, "--plain", *args)
    return result
