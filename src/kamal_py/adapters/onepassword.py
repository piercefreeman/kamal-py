"""Resolve 1Password references with the authenticated local CLI."""

import asyncio
import re
import secrets

from kamal_py.adapters import Lookup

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


async def _run(args: list[str], account: str | None, template: bytes | None = None) -> bytes | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "op",
            *args,
            *(["--account", account] if account else []),
            stdin=asyncio.subprocess.PIPE if template else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise ValueError("Install the 1Password CLI (op) to read 1Password secrets") from None
    try:
        stdout, _ = await proc.communicate(template)
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        raise
    return None if proc.returncode else stdout


async def _batch(addresses: list[str], account: str | None) -> list[bytes] | None:
    if len(addresses) == 1:
        value = await _run(["read", addresses[0], "--no-newline"], account)
        return [value] if value is not None else None

    # op inject substitutes verbatim. Frame the values so newlines, quotes and empty
    # fields are preserved without parsing a secret as dotenv, JSON or shell input.
    marker = secrets.token_hex(32).encode()
    slots = [b"{{ " + address.encode() + b" }}" for address in addresses]
    template = marker.join([b"", *slots, b""])
    output = await _run(["inject"], account, template)
    if output is None:
        return None
    parts = output.removesuffix(b"\n").split(marker)
    if (
        len(parts) != len(slots) + 2
        or parts[0]
        or parts[-1]
        or any(value == slot for value, slot in zip(parts[1:-1], slots, strict=True))
    ):
        raise ValueError("Invalid response from 1Password")
    return parts[1:-1]


async def read_many(refs: dict[Reference, str], account: str | None = None) -> dict[Reference, str]:
    """Fetch required secrets together and isolate optional reads that may fail."""
    required: list[str] = []
    for (address, optional), key in refs.items():
        if not re.fullmatch(r"op://[^/\r\n\0]+/[^/\r\n\0]+/[^\r\n\0]+", address) or any(
            char in address for char in "{}$"
        ):
            raise ValueError(f"{key}: Invalid 1Password reference. Expected op://vault/item/field")
        if not optional:
            required.append(address)

    values: dict[str, bytes] = {}
    if required:
        batch = await _batch(required, account)
        if batch is None:
            names = ", ".join(dict.fromkeys(refs[address, False] for address in required))
            raise ValueError(
                f"{names}: 1Password read failed. Check the references and your op session."
            )
        values.update(zip(required, batch, strict=True))

    # One missing optional field would abort the entire inject. Serialize these
    # lookups so they share the terminal authorization and never race the first.
    for address, optional in refs:
        if optional and address not in values:
            values[address] = await _run(["read", address, "--no-newline"], account) or b""
    try:
        return {ref: values[ref[0]].decode() for ref in refs}
    except UnicodeDecodeError:
        raise ValueError("1Password returned a non-UTF-8 secret") from None


async def fetch(lookup: Lookup) -> dict[str, str]:
    """Resolve the entire named lookup in one 1Password batch."""
    fields: dict[str, Reference] = {}
    for path in lookup.paths:
        ref = path.removeprefix("op://")
        address = ref + "/password" if ref.count("/") == 1 else ref
        fields[ref] = ("op://" + address, False)
    resolved = await read_many(dict.fromkeys(fields.values(), "op"), lookup.account)
    return {key: resolved[field] for key, field in fields.items()}
