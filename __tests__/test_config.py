import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kamal_py.cli import cli
from kamal_py.config import load, normalize
from kamal_py.containers import apps, run_args
from kamal_py.runtime import Session

SAMPLE = """service: shop
image: me/shop
servers:
  web:
    hosts:
      - api.test: blue
      - second.test
  worker:
    hosts: [worker.test]
    proxy: false
    cmd: ["python", "-m", "work"]
    options:
      restart: always
proxy:
  app_port: 3000
  run:
    bind_ips: ["::1"]
    metrics_port: 9090
env:
  clear:
    MODE: base
  tags:
    blue:
      MODE: blue
  secret: [DB:DB_PASSWORD]
registry:
  server: ghcr.io
  username: [REG_USER]
  password: sensitive-password
builder:
  arch: [amd64, arm64]
  args:
    TOKEN: sensitive-arg
  secrets: [BUILD_KEY]
  cache:
    type: registry
    options: mode=max
  provenance: mode=max
accessories:
  db:
    tag: blue
    image: postgres:17
    port: "127.0.0.1:5432:5432"
    directories: [data:/var/lib/postgresql/data]
    env:
      secret: [POSTGRES_PASSWORD:DB_PASSWORD]
aliases:
  console: app exec --reuse sh
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KAMAL_DESTINATION", raising=False)
    monkeypatch.delenv("VERSION", raising=False)
    path = tmp_path / "deploy.yml"
    path.write_text(SAMPLE)
    return path


def run(path: Path, *args: str) -> str:
    result = CliRunner().invoke(cli, ["-c", str(path), *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


def test_destinations_and_tags(project: Path) -> None:
    project.with_suffix(".qa.yml").write_text(
        "proxy:\n  host: qa.test\nenv:\n  clear:\n    QA: 1\n"
    )
    cfg = load(project, "qa")
    s = Session(cfg, destination="qa", hosts="api.*", dry=True, version="v1")
    assert s.latest == "ghcr.io/me/shop:latest-qa"
    (app,) = apps(s)
    assert app.name == "shop-web-qa-v1"
    assert app.role.proxy and app.role.proxy.host == "qa.test" and app.role.proxy.app_port == 3000
    args = asyncio.run(run_args(s, app.node, app.key, app.role, app.name))
    assert {"MODE=blue", "QA=1", "KAMAL_DESTINATION=qa", "destination=qa"} <= set(args)
    assert "MODE=base" not in args
    assert [(n.name, k) for n, k, _ in s.accessories()] == [("api.test", "db")]


def test_env_cannot_inject_yaml(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODE", "line\nservice: dangerous")
    project.write_text(SAMPLE.replace("MODE: base", """MODE: <%= ENV["MODE"] %>"""))
    cfg = load(project)
    assert cfg.service == "shop" and cfg.env.clear["MODE"] == "line\nservice: dangerous"
    project.write_text(SAMPLE.replace("MODE: base", "MODE: <%= 1 + 1 %>"))
    with pytest.raises(ValueError, match="Unsupported ERB"):
        load(project)


def test_secret_files(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = project.parent / ".kamal"
    folder.mkdir()
    (folder / "secrets-common").write_text("DB_PASSWORD=shared\n")
    (folder / "secrets").write_text("DB_PASSWORD=$SOURCE\n")
    (folder / "secrets.qa").write_text("DB_PASSWORD=qa\n")
    monkeypatch.setenv("SOURCE", "local")
    cfg = load(project)
    assert Session(cfg).env_file(cfg.env) == b"DB=local\n"
    assert Session(cfg, destination="qa").env_file(cfg.env) == b"DB=qa\n"
    (folder / "secrets").write_text("DB_PASSWORD=$(touch BAD)")
    with pytest.raises(ValueError, match="Shell substitution"):
        Session(cfg).env_file(cfg.env)
    assert not Path("BAD").exists()


@pytest.mark.parametrize(
    "bad",
    [
        {"service": "../traversal"},
        {"servers": ["-oProxyCommand=x"]},
        {"servers": []},
        {"builder": {"driver": "docker", "arch": ["arm64", "amd64"]}},
        {"retain_containers": 0},
        {"unknown": True},
        {"minimum_version": "2.13.0"},
        {"proxy": {"ssl": True}},
        {"accessories": {"db": {"image": "db", "host": "api", "port": "5432:5432"}}},
        {"accessories": {"db": {"image": "db", "host": "api", "options": {"publish": ["6379"]}}}},
        {"accessories": {"db": {"image": "db", "host": "api", "options": {"publish_all": True}}}},
        {"accessories": {"db": {"image": "db", "host": "api", "directories": ["../:/data"]}}},
    ],
)
def test_invalid_configuration(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        normalize({"service": "demo", "image": "demo", "servers": ["app.test"]} | bad)


def test_build_and_setup(project: Path) -> None:
    output = run(project, "--dry-run", "--version", "abc", "setup", "--no-cache")
    for expected in [
        "docker buildx build",
        "--no-cache",
        "--platform linux/amd64,linux/arm64",
        "id=BUILD_KEY,env=BUILD_KEY",
        "--cache-to type=registry",
        "--tag ghcr.io/me/shop:abc",
        "--password-stdin",
        "--name shop-db",
        "[::1]:80:80",
        "--metrics-port 9090",
        "python -m work",
        "--restart always",
        "docker tag ghcr.io/me/shop:abc",
    ]:
        assert expected in output
    for text in (output, run(project, "config")):
        assert "sensitive-arg" not in text and "sensitive-password" not in text


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--roles", "worker", "app", "exec", "--reuse", "--", "python", "-V"], "docker exec"),
        (["app", "exec", "--detach", "date"], "shop-web-exec-"),
        (["console"], "docker exec"),
        (["app", "stale_containers"], "docker ps"),
        (["app", "logs", "--lines", "5", "--follow"], "--tail 5 --follow"),
        (["app", "maintenance", "--message", "Back soon"], "--message=Back soon"),
        (["accessory", "reboot", "db"], "image pull postgres:17"),
        (["accessory", "exec", "db", "--reuse", "psql"], "docker exec shop-db psql"),
        (["proxy", "boot_config", "set", "--http-port", "8888"], ".kamal/proxy/options"),
        (["proxy", "remove", "--force"], "label=org.opencontainers.image.title=kamal-proxy"),
        (["proxy", "reboot"], "docker run --name kamal-proxy"),
        (["registry", "logout", "-R"], "docker logout ghcr.io"),
        (["build", "dev"], "ghcr.io/me/shop:latest-dirty"),
        (["build", "remove"], "docker buildx rm"),
        (["server", "exec", "--", "uname", "-a"], "uname -a"),
        (["rollback", "v0"], "shop-web-v0"),
        (["remove"], "container prune --force"),
        (["upgrade"], "title=Traefik"),
    ],
)
def test_cli_preview(project: Path, args: list[str], expected: str) -> None:
    assert expected in run(project, "--dry-run", *args)


def test_ruby_option_positions(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("secrets.token_hex", lambda n: "ab" * n)
    project.with_suffix(".staging.yml").write_text("{}")
    expected = run(project, "--dry-run", "-d", "staging", "--version", "abc", "deploy", "-P")
    result = CliRunner().invoke(
        cli,
        ["deploy", "-P", "-d", "staging", "--version=abc", "-c", str(project), "--dry-run"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert result.output == expected
    assert "shop-web-staging-abc" in result.output


def test_global_flags_and_aliases(project: Path) -> None:
    project.write_text(SAMPLE + "  ship: deploy -d staging\nrequire_destination: true\n")
    project.with_suffix(".staging.yml").write_text("{}")
    project.with_suffix(".qa.yml").write_text("aliases:\n  tail: app logs -q -r web -f\n")
    assert "shop-web-staging-abc" in run(project, "--dry-run", "ship", "-P", "--version", "abc")
    assert "shop-web-qa-abc" in run(
        project, "--dry-run", "ship", "-d", "qa", "--version", "abc", "-P"
    )
    assert run(project, "--dry-run", "tail", "-d", "qa", "-r", "worker") == run(
        project, "--dry-run", "-d", "qa", "-r", "worker", "app", "logs", "-f"
    )
    with pytest.raises(ValueError, match="requires --destination"):
        run(project, "--dry-run", "deploy")


@pytest.mark.parametrize(
    ("ruby", "prefix"),
    [
        (["app", "logs", "-r", "worker", "-f"], ["-r", "worker", "app", "logs", "-f"]),
        (["app", "-rworker", "logs", "-f"], ["--roles=worker", "app", "logs", "-f"]),
        (["app", "logs", "-fr", "worker"], ["-r", "worker", "app", "logs", "-f"]),
        (
            ["app", "exec", "-i", "--reuse", "bin/rails console"],
            ["app", "exec", "-i", "--reuse", "--", "bin/rails", "console"],
        ),
        (
            ["app", "exec", "--reuse", "ruby -v", "-p"],
            ["-p", "app", "exec", "--reuse", "--", "ruby", "-v"],
        ),
        (
            ["app", "maintenance", "--message", "--version", "-p"],
            ["-p", "app", "maintenance", "--message=--version"],
        ),
    ],
)
def test_cli_spellings(project: Path, ruby: list[str], prefix: list[str]) -> None:
    assert run(project, "--dry-run", *ruby) == run(project, "--dry-run", *prefix)


def test_exec_forwards_options(project: Path) -> None:
    for args in (
        ["app", "exec", "--reuse"],
        ["accessory", "exec", "db", "--reuse"],
        ["server", "exec"],
        ["console"],
    ):
        output = run(project, "--dry-run", *args, "--", "tool", "-d", "db", "-c", "x", "--version")
        assert "tool -d db -c x --version" in output


def test_alias_preserves_argument_boundaries(project: Path) -> None:
    project.write_text(SAMPLE + "  python: app exec --reuse -- python\n  banner: app maintenance\n")
    assert "python --version" in run(project, "--dry-run", "python", "--version")
    assert "--message=--version" in run(project, "--dry-run", "banner", "--message", "--version")


@pytest.mark.parametrize(
    "args",
    [
        ["deploy", "-d"],
        ["app", "logs", "--bad"],
        ["app", "logs", "-r", "--", "worker"],
        ["deploy", "--version", "--dry-run"],
    ],
)
def test_invalid_options_fail_before_execution(project: Path, args: list[str]) -> None:
    result = CliRunner().invoke(
        cli, ["--dry-run", "-c", str(project), *args], catch_exceptions=False
    )
    assert result.exit_code == 2
    assert "docker " not in result.output


def test_init_and_docs(project: Path) -> None:
    before = project.read_text()
    run(project, "init")
    assert before == project.read_text()
    assert json.loads(run(project, "docs", "proxy"))["properties"]["app_port"]["default"] == 80
    assert run(project, "secrets", "extract", "key", '{"item/key":"yes"}').strip() == "yes"


def test_upstream_starter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream = Path(__file__).parents[1] / "reference/kamal/lib/kamal/cli/templates/deploy.yml"
    if not upstream.exists():
        pytest.skip("Optional upstream checkout absent")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KAMAL_DESTINATION", raising=False)
    assert "127.0.0.1:5555:5000" in run(upstream, "--dry-run", "setup")


def test_single_line_secret_round_trip(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load(project)
    monkeypatch.setenv("DB_PASSWORD", "a\\b\tc=d")
    assert Session(cfg).env_file(cfg.env) == b"DB=a\\b\tc=d\n"
    monkeypatch.setenv("DB_PASSWORD", "a\nb")
    with pytest.raises(ValueError, match="single line"):
        Session(cfg).env_file(cfg.env)


def test_dotenv_before_alias_lookup(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KAMAL_PY_TEST_HOST", raising=False)
    Path(".env").write_text("KAMAL_PY_TEST_HOST=alias.test\n")
    project.write_text(SAMPLE.replace("api.test", """<%= ENV["KAMAL_PY_TEST_HOST"] %>"""))
    assert "alias.test" in run(project, "--dry-run", "console")


def test_template_destination_and_scalars(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LABEL", 'no\nservice: injected\n{{ env.OTHER }} <%= ENV["OTHER"] %>')
    Path(".env").write_text("TEMPLATE_DOMAIN=example.org\n")
    project.write_text("""service: sample
image: team/{{ destination }}
servers: [app.test]
env:
  clear:
    LABEL: {{ env.LABEL }}
    MODE: "{{ env.get('NONEXISTENT_MODE', 'off') }}"
{% if destination == "qa" %}
builder:
  context: "{{ project_root }}/build"
{% endif %}
""")
    project.with_suffix(".qa.yml").write_text("""proxy:
  host: {{ destination }}.{{ env.TEMPLATE_DOMAIN }}
  app_port: {{ 8000 + 80 }}
""")
    cfg = load(project, "qa")
    assert cfg.image == "team/qa" and cfg.service == "sample"
    assert cfg.builder.context == f"{project.parent}/build"
    proxy = cfg.servers["web"].proxy
    assert proxy and proxy.host == "qa.example.org" and proxy.app_port == 8080
    assert cfg.env.clear == {
        "LABEL": 'no\nservice: injected\n{{ env.OTHER }} <%= ENV["OTHER"] %>',
        "MODE": "off",
    }


def test_private_secrets_override(project: Path) -> None:
    project.write_text(
        SAMPLE
        + """
{% if private_secrets(".data/production.env") %}
secrets_path: .data/production.env
{% endif %}
"""
    )
    assert load(project).secrets_path == Path(".kamal/secrets")
    private = Path(".data/production.env")
    private.parent.mkdir()
    private.write_text("DB_PASSWORD=cached\n")
    private.chmod(0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        load(project)
    private.chmod(0o600)
    assert Session(load(project)).secret("DB_PASSWORD") == "cached"
    project.with_suffix(".qa.yml").write_text("{}")
    assert load(project, "qa").secrets_path == Path(".kamal/secrets")
    selected = Path(".data/production.env.qa")
    selected.write_text("DB_PASSWORD=qa\n")
    selected.chmod(0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        load(project, "qa")
    selected.chmod(0o600)
    assert Session(load(project, "qa"), destination="qa").secret("DB_PASSWORD") == "qa"
    common = Path(".data/production.env-common")
    common.touch()
    common.chmod(0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        load(project, "qa")
    common.chmod(0o600)
    private.rename("target")
    private.symlink_to("../target")
    with pytest.raises(ValueError, match="regular file"):
        load(project)


@pytest.mark.parametrize(
    "block",
    [
        "{% set mode %}{{ env.MODE }}{% endset %}",
        "{% macro mode() %}{{ env.MODE }}{% endmacro %}",
    ],
)
def test_template_rejects_block_captures(project: Path, block: str) -> None:
    project.write_text(block + "\n" + SAMPLE)
    with pytest.raises(ValueError, match="macros and block captures"):
        load(project)


@pytest.mark.parametrize(
    "expression", ["env.MISSING_KAMAL_TEST", "env.__class__", "1 +", "1 / 0", "1 + 'x'"]
)
def test_template_fails_closed(project: Path, expression: str) -> None:
    project.write_text(SAMPLE.replace("MODE: base", "MODE: {{ " + expression + " }}"))
    with pytest.raises(ValueError, match="Invalid template in .*deploy.yml"):
        load(project)
