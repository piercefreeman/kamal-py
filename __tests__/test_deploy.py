import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kamal_py.cli import cli
from kamal_py.runtime import Failure

CONFIG = """service: demo
image: team/demo
servers:
  web: [app.test]
  jobs:
    hosts: [app.test]
    cmd: bin/jobs
registry:
  server: ghcr.io
  username: test
  password: [REGISTRY_PASSWORD]
env:
  clear:
    SOME_KEY: "literal $(touch unsafe)"
  secret: [DB:DB_PASSWORD]
proxy:
  host: app.test
  app_port: 3000
  healthcheck:
    path: /ready
readiness_delay: 0
"""
# Exercise real SSH quoting, file permissions and exit propagation in a sandboxed fake host.
SSH = """#!/bin/sh
set -eu
for arg; do last=$arg; done
cd "$SERVER"
exec /bin/sh -c "$last"
"""
DOCKER = """#!/bin/sh
set -eu
echo "$*" >> "$SERVER/commands"
case "$*" in
    login*) test "$(cat)" = test-password ;;
    "inspect -f "*) echo "$LABEL" ;;
    "buildx inspect "*) echo "Endpoint: $3-context" ;;
    "context inspect "*) echo ssh://builder.test ;;
    "info --format {{.Architecture}}"*) echo amd64 ;;
    "buildx build "*) grep -q '^login ' "$SERVER/commands" ;;
    "inspect kamal-proxy "*) echo basecamp/kamal-proxy:v0.9.2 ;;
    "ps --latest "*)
        case "$*" in
            *role=jobs*) echo demo-jobs-old ;;
            *) echo demo-web-old ;;
        esac ;;
    "container ls --filter name="*) echo healthy-id ;;
    "container ls --all --filter name="*) if test "$CLASH" = yes; then echo clash; fi ;;
    "exec kamal-proxy kamal-proxy deploy "*) if test "$FAIL" = proxy; then exit 13; fi ;;
    "inspect --format {{if"*) if test "$FAIL" = jobs; then echo exited; else echo healthy; fi ;;
    "ps --all "*role=web*) printf 'demo-web-new\\ndemo-web-stale\\n' ;;
    "ps -q -a "*) printf 'id1\nid2\nid3\n' ;;
    "image ls --filter label="*) printf 'a ghcr.io/team/demo:latest-prod\nb ghcr.io/team/demo:latest\nc ghcr.io/team/demo:<none>\nd ghcr.io/team/demo:old\ne ghcr.io/team/demo:unused\nf other/image:unused\n' ;;
    "container ls -a "*) echo ghcr.io/team/demo:old ;;
esac
"""


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    remote = tmp_path / "host"
    remote.mkdir()
    for tool, script in (("ssh", SSH), ("docker", DOCKER)):
        path = tmp_path / tool
        path.write_text(script)
        path.chmod(0o700)
    (tmp_path / "deploy.yml").write_text(CONFIG)
    for key, value in {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "SERVER": str(remote),
        "REGISTRY_PASSWORD": "test-password",
        "DB_PASSWORD": "sensitive\\nvalue",
        "FAIL": "",
        "LABEL": "demo",
        "CLASH": "no",
        "KAMAL_DESTINATION": "",
    }.items():
        monkeypatch.setenv(key, value)
    return remote


def invoke(*args: str) -> str:
    result = CliRunner().invoke(
        cli, ["-c", "deploy.yml", "--version", "new", *args], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_rollout(host: Path) -> None:
    output = invoke("--verbose", "deploy", "-P")
    commands = (host / "commands").read_text()
    assert "test-password" not in commands + output
    assert "sensitive" not in commands + output
    assert "--password-stdin" in commands
    assert not (host / "unsafe").exists()
    assert "SOME_KEY=literal $(touch unsafe)" in commands
    env = host / ".kamal/apps/demo/env/roles/web.env"
    assert env.stat().st_mode & 0o777 == 0o600
    assert env.read_text() == "DB=sensitive\\nvalue\n"
    assert "--target=healthy-id:3000" in commands and "--health-check-path=/ready" in commands
    steps = [
        "pull ghcr.io/team/demo:new",
        "inspect -f",
        "network create",
        "--name demo-web-new",
        "deploy demo-web",
        "stop demo-web-old",
        "--name demo-jobs-new",
        "inspect --format {{if",
        "stop -t 30 demo-jobs-old",
        "tag ghcr.io/team/demo:new",
        "image prune",
    ]
    assert sorted(steps, key=commands.index) == steps
    assert not (host / ".kamal/lock-demo").exists()


def test_progress_stays_on_stderr(host: Path) -> None:
    args = ["-c", "deploy.yml", "--version", "new", "deploy", "-P"]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0 and not result.stdout
    log = result.stderr
    assert "Deploy demo  new · 1 host" in log
    assert log.index("Pull and verify image") < log.index("Boot web") < log.index("Boot jobs")
    assert "Boot web  app.test" in log and "Deploy demo complete in" in log
    assert not any(value in log for value in ("docker ", "test-password", "sensitive", "\x1b"))
    quiet = CliRunner().invoke(cli, [*args, "-q"], catch_exceptions=False)
    assert quiet.exit_code == 0 and not quiet.output


def test_failed_post_deploy_has_no_success_summary(host: Path) -> None:
    hook = Path(".kamal/hooks/post-deploy")
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    result = CliRunner().invoke(cli, "-c deploy.yml --version new deploy -P")
    assert isinstance(result.exception, Failure)
    assert "✗ Run hook  post-deploy" in result.stderr
    assert "Deploy demo failed" in result.stderr and "complete" not in result.stderr
    assert not (host / ".kamal/lock-demo").exists()


def test_deploy_with_1password(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REGISTRY_PASSWORD")
    monkeypatch.delenv("DB_PASSWORD")
    Path(".kamal").mkdir()
    Path(".kamal/secrets").write_text(
        'REGISTRY_PASSWORD=$(op read "op://vault/registry/password")\n'
        "DB_PASSWORD=op://vault/db/password\n"
    )
    Path("op").write_text("""#!/bin/sh
echo "$@" >> op-calls
test "$1" = inject || exit 1
sed -e 's|{{ op://vault/registry/password }}|test-password|g' -e 's|{{ op://vault/db/password }}|private-db|g'
""")
    Path("op").chmod(0o700)
    output = invoke("--verbose", "deploy", "-P") + (host / "commands").read_text()
    assert Path("op-calls").read_text().splitlines() == ["inject"]
    assert "--password-stdin" in output
    assert all(secret not in output for secret in ("op://", "private-db", "test-password"))
    assert (host / ".kamal/apps/demo/env/roles/web.env").read_text() == "DB=private-db\n"


@pytest.mark.parametrize("failure,role", [("proxy", "web"), ("jobs", "jobs")])
def test_failed_rollout_preserves_previous_version(
    host: Path, monkeypatch: pytest.MonkeyPatch, failure: str, role: str
) -> None:
    monkeypatch.setenv("FAIL", failure)
    with pytest.raises(Failure):
        invoke("deploy", "-P")
    commands = (host / "commands").read_text()
    assert "tag ghcr.io/" not in commands and "prune" not in commands
    assert f"demo-{role}-old" not in commands
    assert any(
        line.startswith("stop ") and line.endswith(f"demo-{role}-new")
        for line in commands.splitlines()
    )
    if role == "web":
        assert "--name demo-jobs" not in commands
    assert not (host / ".kamal/lock-demo").exists()


def test_label_mismatch_stops_before_mutation(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LABEL", "wrong")
    with pytest.raises(Failure, match="wrong service"):
        invoke("deploy", "-P")
    assert "network create" not in (host / "commands").read_text()


def test_rollback_preflights_availability(host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Failure, match="unavailable"):
        invoke("rollback", "previous")
    assert "run " not in (host / "commands").read_text()
    monkeypatch.setenv("CLASH", "yes")
    invoke("rollback", "previous")
    calls = (host / "commands").read_text()
    assert "rename demo-web-previous demo-web-previous_replaced_" in calls
    assert "tag ghcr.io/team/demo:previous ghcr.io/team/demo:latest" in calls
    assert "pull " not in calls


def test_lock_contention(host: Path) -> None:
    invoke("lock", "acquire", "-m", "manual")
    with pytest.raises(Failure, match="Cannot acquire"):
        invoke("app", "boot")
    assert "manual" in invoke("lock", "status")
    assert not (host / "commands").exists()
    invoke("lock", "release")
    assert not (host / ".kamal/lock-demo").exists()


def test_retention(host: Path) -> None:
    invoke("prune", "all", "--retain", "2")
    removed = [
        line
        for line in (host / "commands").read_text().splitlines()
        if line.startswith(("rm ", "rmi "))
    ]
    assert removed == ["rm id3", "rmi ghcr.io/team/demo:unused"]


def test_dry_run_no_hooks_or_remote_commands(host: Path) -> None:
    hook = Path(".kamal/hooks/pre-connect")
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\ntouch executed\n")
    hook.chmod(0o700)
    output = invoke("--dry-run", "setup")
    assert "Preview  Setup demo" in output and "→ Boot web" in output
    assert "✓" not in output and "complete in" not in output
    assert "docker buildx build" in output
    assert "test-password" not in output and "sensitive" not in output
    assert not Path("executed").exists()
    assert not list(host.iterdir())


def test_remove_all_matching_containers(host: Path) -> None:
    invoke("-r", "web", "app", "remove", "-y")
    calls = (host / "commands").read_text()
    assert calls.index("stop demo-web-new") < calls.index("container prune")
    assert calls.index("stop demo-web-stale") < calls.index("container prune")
    assert "role=jobs" not in calls


@pytest.mark.parametrize("local", ["false", "true"])
def test_private_remote_and_hybrid_builds_login(
    host: Path, monkeypatch: pytest.MonkeyPatch, local: str
) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", str(host / "empty-config"))
    Path("deploy.yml").write_text(
        CONFIG
        + f"""
builder:
  local: {local}
  remote: ssh://builder.test
  arch: [amd64, arm64]
  context: .
"""
    )
    Path("Dockerfile").write_text("FROM scratch")
    invoke("build", "push")
    calls = (host / "commands").read_text()
    assert calls.index("login --username test --password-stdin ghcr.io") < calls.index(
        "buildx build"
    )
    assert "test-password" not in calls


def test_accessory_boot_pulls_with_local_forward(host: Path) -> None:
    Path("deploy.yml").write_text(
        CONFIG
        + """
accessories:
  cache:
    image: cache:latest
    host: app.test
    registry:
      server: localhost:5555
"""
    )
    output = invoke("-v", "accessory", "boot", "cache")
    calls = (host / "commands").read_text()
    assert "app.test -R 5555] docker image pull" in output
    assert calls.index("image pull localhost:5555/cache:latest") < calls.index(
        "run --network kamal"
    )


def test_error_during_unlock_preserves_original(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAIL", "proxy")
    Path("ssh").write_text(
        SSH.replace(
            "exec /bin/sh",
            'case "$last" in "cat .kamal/lock-demo/details") exit 71 ;; esac\nexec /bin/sh',
        )
    )
    with pytest.raises(Failure, match="exited 13") as exc:
        invoke("app", "boot")
    assert "Lock release failed" in str(exc.value.__notes__)
    assert (host / ".kamal/lock-demo").is_dir()
