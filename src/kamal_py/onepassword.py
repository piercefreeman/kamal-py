"""Resolve 1Password references with the authenticated local CLI."""

import asyncio
import re

type Reference = tuple[str, bool]

# Accept only the two op read forms used by existing Kamal secrets files.
_OP_READ = re.compile(
    r"""\$\(\s*op\s+read\s+(?:"(op://[^"\r\n]+)"|'(op://[^'\r\n]+)'|(op://[^\s;"'|&()<>]+))"""
    r"""(\s+2>/dev/null\s*\|\|\s*echo\s+(?:""|''))?\s*\)"""
)


def reference(value: str, key: str) -> Reference | None:
    """Parse a literal op:// address or a whole, allowlisted substitution."""
    if match := _OP_READ.fullmatch(value):
        address = match[1] or match[2] or match[3]
        if "$(" not in address and "`" not in address:
            return address, bool(match[4])
    if "$(" in value or "`" in value:
        raise ValueError(f"Shell substitution for {key} is unsupported. Use an op:// reference.")
    if value.startswith("op://"):
        return value, False
    return None


async def _read(address: str, account: str | None, optional: bool) -> str:
    if not re.fullmatch(r"op://[^/\r\n\0]+/[^/\r\n\0]+/[^\r\n\0]+", address):
        raise ValueError("Invalid 1Password reference. Expected op://vault/item/field")
    try:
        proc = await asyncio.create_subprocess_exec(
            "op",
            "read",
            address,
            "--no-newline",
            *(["--account", account] if account else []),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise ValueError("Install the 1Password CLI (op) to read 1Password secrets") from None
    try:
        stdout, _ = await proc.communicate()
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        raise
    if proc.returncode:
        if optional:
            return ""
        raise ValueError("1Password read failed. Check the reference and your op session.")
    return stdout.decode()


async def read_many(refs: dict[Reference, str], account: str | None = None) -> dict[Reference, str]:
    """Resolve unique references with at most four local op processes at once."""
    limit = asyncio.Semaphore(4)

    async def read(ref: Reference) -> str:
        async with limit:
            return await _read(ref[0], account, ref[1])

    results = await asyncio.gather(*(read(ref) for ref in refs), return_exceptions=True)
    values: dict[Reference, str] = {}
    for ref, result in zip(refs, results, strict=True):
        if isinstance(result, ValueError):
            raise ValueError(f"{refs[ref]}: {result}") from None
        if isinstance(result, BaseException):
            raise result
        values[ref] = result
    return values
