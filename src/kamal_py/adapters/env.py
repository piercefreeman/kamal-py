import os

from kamal_py.adapters import Lookup


async def fetch(lookup: Lookup) -> dict[str, str]:
    return {key: os.environ[key] for key in lookup.keys}
