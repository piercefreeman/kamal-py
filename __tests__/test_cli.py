from pathlib import Path

import pytest
from typer.testing import CliRunner

from kamal_py.cli import cli


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KAMAL_DESTINATION", raising=False)
    monkeypatch.delenv("VERSION", raising=False)
    Path("config").mkdir()
    Path("config/deploy.yml").write_text("""service: shop
image: me/shop
servers:
  web: [web.test]
  workers: [worker.test]
accessories:
  db:
    host: web.test
    image: postgres:17
aliases:
  ship: deploy -d staging
  tail: app logs -f
  python: app exec --reuse -- python
  banner: app maintenance
  console: app exec --reuse sh
""")


def preview(args: str) -> str:
    result = CliRunner().invoke(cli, f"--dry-run {args}", catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


def test_ruby_option_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("secrets.token_hex", lambda n: "ab" * n)
    Path("config/deploy.yml").rename("custom.yml")
    Path("custom.staging.yml").write_text("{}")
    expected = preview("-c custom.yml -d staging --version abc deploy -P")
    result = CliRunner().invoke(
        cli, "deploy -P -d staging --version=abc -c custom.yml --dry-run", catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    assert result.output == expected
    assert "shop-web-staging-abc" in result.output


def test_alias_destinations() -> None:
    with Path("config/deploy.yml").open("a") as config:
        config.write("require_destination: true\n")
    Path("config/deploy.staging.yml").write_text("{}")
    Path("config/deploy.qa.yml").write_text("aliases:\n  logs: app logs -q -r web -f\n")
    assert "shop-web-staging-abc" in preview("ship -P --version abc")
    assert "shop-web-qa-abc" in preview("ship -d qa --version abc -P")
    assert preview("logs -d qa -r workers") == preview("-d qa -r workers app logs -f")
    with pytest.raises(ValueError, match="requires --destination"):
        preview("deploy")


@pytest.mark.parametrize(
    ("ruby", "prefix"),
    [
        ("app logs -r workers -f", "-r workers app logs -f"),
        ("app -rworkers logs -f", "--roles=workers app logs -f"),
        ("app logs -fr workers", "-r workers app logs -f"),
        ("tail -fr workers", "-r workers app logs -f"),
        ('app exec -i --reuse "bin/rails console"', "app exec -i --reuse -- bin/rails console"),
        ('app exec --reuse "ruby -v" -p', "-p app exec --reuse -- ruby -v"),
        ("python --version", "app exec --reuse -- python --version"),
        ("banner --message --version -p", "-p app maintenance --message=--version"),
    ],
)
def test_cli_spellings(ruby: str, prefix: str) -> None:
    assert preview(ruby) == preview(prefix)


@pytest.mark.parametrize(
    "command", ["app exec --reuse", "accessory exec db --reuse", "server exec", "console"]
)
def test_exec_forwards_options(command: str) -> None:
    assert "tool -d db -c x --version" in preview(f"{command} -- tool -d db -c x --version")


@pytest.mark.parametrize(
    "args", ["deploy -d", "app logs --bad", "app logs -r -- workers", "deploy --version --dry-run"]
)
def test_invalid_options_fail_before_execution(args: str) -> None:
    result = CliRunner().invoke(cli, f"--dry-run {args}", catch_exceptions=False)
    assert result.exit_code == 2
    assert "docker " not in result.output
