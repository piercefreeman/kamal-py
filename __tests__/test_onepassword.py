import asyncio
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kamal_py.adapters import onepassword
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


def test_session_shares_one_batch(op: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    op.write_text("".join(f"KEY{i}=op://vault/item/{i}\n" for i in range(10)))
    calls = 0

    async def fake(args: list[str], account: str | None, template: bytes) -> bytes:
        nonlocal calls
        assert args == ["inject"] and account is None
        calls += 1
        await asyncio.sleep(0)
        for i in range(10):
            template = template.replace(f"{{{{ op://vault/item/{i} }}}}".encode(), str(i).encode())
        return template + b"\n"

    async def run() -> None:
        await asyncio.gather(s.prepare_secrets(), s.prepare_secrets())
        s.connected = True
        s.version = "next"
        assert s.secret("KEY9") == "9"
        await s.prepare_secrets()

    monkeypatch.setattr(onepassword, "_run", fake)
    s = Session(load())
    asyncio.run(run())
    assert calls == 1


def test_cached_results_are_scoped_to_session_and_destination(op: Path) -> None:
    op.write_text("PASSWORD=op://vault/item/password\n")
    op.with_name("secrets.qa").write_text("PASSWORD=qa\n")
    s = Session(load())
    assert s.secret("PASSWORD") == "secret $VALUE = literal"
    assert "literal" not in repr(s)
    s.destination = "qa"
    assert s.secret("PASSWORD") == "qa"
    assert Session(load()).secret("PASSWORD") == "secret $VALUE = literal"
    assert Path("calls").read_text().splitlines().count("read") == 2


def test_concurrent_denial_is_not_retried(op: Path) -> None:
    op.write_text("PASSWORD=op://vault/missing/password\n")
    s = Session(load())

    async def run() -> None:
        results = await asyncio.gather(
            s.prepare_secrets(), s.prepare_secrets(), return_exceptions=True
        )
        assert all(isinstance(result, ValueError) for result in results)

    asyncio.run(run())
    assert Path("calls").read_text().splitlines().count("read") == 1


def test_batch_preserves_literal_values_and_account(op: Path) -> None:
    Path("op").write_text("""#!/bin/sh
echo "$@" >> calls
sed -e 's|{{ op://vault/My Item/username }}||g' -e 's|{{ op://vault/My Item/password }}|hello $VALUE = "test"|g'
""")
    result = CliRunner().invoke(
        cli,
        [
            "secrets",
            "fetch",
            "-a",
            "1password",
            "--account",
            "work",
            "vault/My Item/username",
            "vault/My Item/password",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "vault/My Item/username": "",
        "vault/My Item/password": 'hello $VALUE = "test"',
    }
    assert Path("calls").read_text().splitlines() == ["inject --account work"]


@pytest.mark.parametrize("response", ["exit 1", "echo private-output", "cat"])
def test_failed_batch_does_not_retry_or_leak(op: Path, response: str) -> None:
    Path("op").write_text(
        f"#!/bin/sh\necho call >> calls\necho private-diagnostic >&2\n{response}\n"
    )
    op.write_text("A=op://vault/item/a\nB=op://vault/item/b\n")
    with pytest.raises(ValueError, match="1Password") as exc:
        read_secrets(op, "")
    assert "private" not in str(exc.value) and "op://" not in str(exc.value)
    assert Path("calls").read_text().splitlines() == ["call"]


def test_batch_rejects_template_syntax_before_read(op: Path) -> None:
    op.write_text("A=op://vault/item/a\nB=op://vault/item/b }}{{ op://vault/item/c\n")
    with pytest.raises(ValueError, match="Invalid 1Password reference"):
        read_secrets(op, "")
    assert not Path("calls").exists()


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
