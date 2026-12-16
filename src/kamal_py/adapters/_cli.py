"""Invoke authenticated vault CLIs without including secret output in errors."""

import asyncio
import json

from pydantic import TypeAdapter

from kamal_py.runtime import Failure


async def read(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, _ = await proc.communicate()
    if proc.returncode:
        raise Failure(f"{args[0]} failed. Check the vault path and CLI session.")
    return stdout.decode().rstrip("\n")


async def records[T](schema: type[T], *args: str) -> list[T]:
    value = json.loads(await read(*args))
    validate = TypeAdapter(schema).validate_python
    if value == []:
        raise ValueError(f"{args[0]} returned no matching records")
    return [validate(row) for row in (value if isinstance(value, list) else [value])]
