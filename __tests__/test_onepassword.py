import asyncio
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kamal_py import onepassword
from kamal_py.cli import cli
from kamal_py.config import load, read_secrets
from kamal_py.runtime import Session


@pytest.fixture
def op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KAMAL_DESTINATION", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    Path("op").write_text("""#!/bin/sh
printf '%s\\n' "$@" >> calls
test "$1" = read && test "$3" = --no-newline || exit 2
case "$2" in
  op://vault/missing/*) echo private-diagnostic >&2; exit 1 ;;
  *) printf '%s' 'secret $VALUE = literal' ;;
esac
""")
    Path("op").chmod(0o700)
    Path("config").mkdir()
    Path("config/deploy.yml").write_text("""service: demo
image: team/demo
servers: [web.test]
env:
  secret: [URL]
registry:
  server: ghcr.io
  username: test
  password: [PASSWORD]
""")
    Path(".kamal").mkdir()
    return Path(".kamal/secrets")


def test_op_and_derived_secrets(op: Path) -> None:
    op.with_name("secrets-common").write_text("USER=test\n")
    op.write_text("""PASSWORD=op://vault/My Item/password
ALIAS=$(op read "op://vault/My Item/password")
URL="db://${USER}:${PASSWORD}@host"
OPTIONAL=$(op read "op://vault/missing/key" 2>/dev/null || echo "")
""")
    s = Session(load())
    assert s.env_file(s.config.env) == b"URL=db://test:secret $VALUE = literal@host\n"
    assert s.secret("ALIAS") == "secret $VALUE = literal"
    assert s.secret("OPTIONAL") == ""
    assert sorted(Path("calls").read_text().splitlines()) == sorted(
        [
            "read",
            "op://vault/My Item/password",
            "--no-newline",
            "read",
            "op://vault/missing/key",
            "--no-newline",
        ]
    )


def test_session_shares_bounded_reads(op: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    op.write_text("".join(f"KEY{i}=op://vault/item/{i}\n" for i in range(10)))
    active = peak = reads = 0

    async def fake(address: str, account: str | None, optional: bool) -> str:
        nonlocal active, peak, reads
        active += 1
        reads += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return address.rpartition("/")[2]

    async def run() -> None:
        await asyncio.gather(s.prepare_secrets(), s.prepare_secrets())
        assert s.secret("KEY9") == "9"

    monkeypatch.setattr(onepassword, "_read", fake)
    s = Session(load())
    asyncio.run(run())
    assert reads == 10 and 1 < peak <= 4


def test_preview_never_fetches(op: Path) -> None:
    op.write_text("PASSWORD=op://vault/missing/password\nURL=$PASSWORD\n")
    for args in (["config"], ["--dry-run", "deploy"], ["--dry-run", "secrets", "print"]):
        result = CliRunner().invoke(cli, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert "op://" not in result.output
    assert not Path("calls").exists()


@pytest.mark.parametrize(
    "value",
    [
        '$(op read "op://vault/item/field" --out-file BAD)',
        "$(op read op://vault/item/field; touch BAD)",
        '$(op read "op://vault/item/$(touch BAD)")',
        "`touch BAD`",
        "prefix$(op read op://vault/item/field)",
    ],
)
def test_only_read_allowed(op: Path, value: str) -> None:
    op.write_text(f"PASSWORD={value}\n")
    with pytest.raises(ValueError, match="Shell substitution"):
        read_secrets(op, "")
    assert not Path("calls").exists() and not Path("BAD").exists()


def test_bad_file_and_missing_secret(op: Path) -> None:
    op.write_text("if [ -f private ]; then\nPASSWORD=op://vault/item/password\nfi\n")
    with pytest.raises(ValueError, match="Expected KEY=value"):
        read_secrets(op, "")
    assert not Path("calls").exists()
    op.write_text("PASSWORD=$(op read op://vault/missing/password)\n")
    with pytest.raises(ValueError, match="PASSWORD.*1Password") as exc:
        read_secrets(op, "")
    assert "private-diagnostic" not in str(exc.value) and "op://" not in str(exc.value)


def test_fetch_account(op: Path) -> None:
    result = CliRunner().invoke(
        cli, ["secrets", "fetch", "--adapter", "1password", "--account", "work", "vault/item"]
    )
    assert result.exit_code == 0 and "secret $VALUE" in result.output
    assert Path("calls").read_text().splitlines() == [
        "read",
        "op://vault/item/password",
        "--no-newline",
        "--account",
        "work",
    ]
