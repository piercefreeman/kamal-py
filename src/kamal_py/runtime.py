import asyncio
import base64
import getpass
import os
import re
import secrets
import shlex
import sys
import time
from asyncio.subprocess import DEVNULL, PIPE, STDOUT
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal, TypedDict, Unpack

from pydantic import ConfigDict, Field, InstanceOf
from pydantic.dataclasses import dataclass

from kamal_py.config import SSH, Accessory, Config, Env, Name, Role, SecretFile, scalar
from kamal_py.output import Reporter, trace


class Failure(RuntimeError):
    pass


type DockerCommand = Literal[
    "-v",
    "--version",
    "version",
    "buildx",
    "context",
    "info",
    "network",
    "ps",
    "image",
    "container",
    "login",
    "logout",
    "pull",
    "push",
    "inspect",
    "tag",
    "rename",
    "logs",
    "run",
    "exec",
    "start",
    "stop",
    "rm",
    "rmi",
]


class RunOptions(TypedDict, total=False):
    stdin: bytes
    check: bool
    stream: bool | Reporter
    interactive: bool
    env: dict[str, str]
    forward: int | None
    cwd: Path
    grep: str | None


def redact(argv: tuple[str, ...]) -> str:
    """Quote an argument vector for display and mask sensitive options."""
    parts = list(argv)
    for i, arg in enumerate(argv[:-1]):
        if arg in {"--env", "--build-arg", "--cache-from", "--cache-to", "-e"}:
            key = argv[i + 1].partition("=")[0] if "cache" not in arg else "cache"
            parts[i + 1] = f"{key}=<redacted>"
        elif arg in {"--username", "--password", "-u", "-p"} and "login" in argv:
            parts[i + 1] = "<redacted>"
    return shlex.join(parts)


def matches(value: str, pattern: str) -> bool:
    """Match a comma-separated set of host or role globs."""
    return not pattern or any(fnmatchcase(value, p.strip()) for p in pattern.split(","))


async def _terminate(
    process: asyncio.subprocess.Process, reader: asyncio.Task[None] | None
) -> None:
    # A terminating child can still fill a pipe. Keep consuming its final diagnostics.
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
    drain = reader if reader and not reader.done() else asyncio.create_task(process.communicate())
    try:
        await asyncio.wait_for(asyncio.shield(drain), timeout=2)
    except TimeoutError:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await asyncio.wait_for(drain, timeout=2)


@dataclass(frozen=True)
class Node:
    name: str
    ssh: SSH
    dry: bool
    verbose: bool = False

    def ssh_args(self, interactive: bool = False, forward: int | None = None) -> list[str]:
        """Build the local OpenSSH invocation, optionally with a registry tunnel."""
        cfg = self.ssh
        args = ["ssh", "-p", str(cfg.port), "-o", f"LogLevel={cfg.log_level}"]
        if cfg.config is False:
            args += ["-F", "/dev/null"]
        elif isinstance(cfg.config, str):
            args += ["-F", str(Path(cfg.config).expanduser())]
        elif isinstance(cfg.config, list):
            for path in cfg.config:
                args += ["-F", str(Path(path).expanduser())]
        for key in cfg.keys:
            args += ["-i", str(key.expanduser())]
        if cfg.keys_only:
            args += ["-o", "IdentitiesOnly=yes"]
        if cfg.proxy:
            args += ["-J", cfg.proxy]
        if cfg.proxy_command:
            args += ["-o", f"ProxyCommand={cfg.proxy_command}"]
        if cfg.keepalive:
            args += ["-o", f"ServerAliveInterval={cfg.keepalive_interval}"]
        if cfg.forward_agent:
            args.append("-A")
        if interactive and sys.stdin.isatty():
            args.append("-t")
        if forward:
            args += [
                "-o",
                "ExitOnForwardFailure=yes",
                "-R",
                f"127.0.0.1:{forward}:127.0.0.1:{forward}",
            ]
        return [*args, "--", f"{cfg.user}@{self.name}"]

    async def run(
        self,
        *argv: str,
        stdin: bytes | None = None,
        check: bool = True,
        stream: bool | Reporter = False,
        interactive: bool = False,
        env: dict[str, str] | None = None,
        forward: int | None = None,
        cwd: Path | None = None,
        grep: str | None = None,
    ) -> str:
        """Run an argument vector locally or over SSH, or print a redacted preview."""
        label = self.name or "local"
        if self.dry or self.verbose:
            route = f" -R {forward}" if forward else ""
            trace(label + route, redact(argv))
        if self.dry:
            return ""
        cmd = [*self.ssh_args(interactive, forward), shlex.join(argv)] if self.name else list(argv)
        pattern = re.compile(grep) if grep is not None else None
        live = stream if isinstance(stream, Reporter) and stream.capturing else None
        capture = None if stream or interactive else PIPE
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=os.environ | env if env else None,
            stdin=PIPE if stdin is not None else None if interactive else DEVNULL,
            stdout=PIPE if pattern or live else capture,
            stderr=STDOUT if pattern or live else capture,
        )
        reader = None
        try:
            if live:
                # The Buildx worker reads its private request on stdin. Queue the
                # write before draining logs so full pipes cannot block each other.
                if process.stdin is not None:
                    process.stdin.write(stdin or b"")
                    process.stdin.close()
                reader = asyncio.create_task(live.docker_output(process))
                await asyncio.shield(reader)
            if pattern:
                assert process.stdout
                async for line in process.stdout:
                    if pattern.search(text := line.decode(errors="replace")):
                        print(text, end="", flush=True)
            stdout, stderr = (None, None) if live else await process.communicate(stdin)
        except BaseException as exc:
            try:
                await _terminate(process, reader)
            except Exception as cleanup:
                exc.add_note(f"Failed to clean up subprocess on {label}: {type(cleanup).__name__}")
            raise
        if process.returncode and not check:
            return ""
        if process.returncode:
            detail = (stderr or b"").decode(errors="replace").strip()
            if stdin is not None and not stream:
                detail = "Command with private input failed"
            for i, arg in enumerate(argv[:-1]):
                if arg in {"--env", "--build-arg", "-e"}:
                    value = argv[i + 1].partition("=")[2]
                    if value:
                        detail = detail.replace(value, "<redacted>")
            raise Failure(f"{label} exited {process.returncode} running {redact(argv)}\n{detail}")
        return (stdout or b"").decode(errors="replace").rstrip("\n")

    async def docker(
        self, command: DockerCommand, *args: str, **options: Unpack[RunOptions]
    ) -> str:
        """Run a Docker subcommand in this node's filesystem and credential context."""
        return await self.run("docker", command, *args, **options)

    async def network(self) -> None:
        """Ensure the shared Kamal network exists, propagating other failures."""
        try:
            await self.docker("network", "create", "kamal")
        except Failure as exc:
            if "already exists" not in str(exc):
                raise

    async def upload(self, path: str, data: bytes, mode: str = "600") -> None:
        """Replace a remote file atomically using private stdin and a temporary file."""
        await self.run("mkdir", "-p", "--", str(Path(path).parent))
        await self.run(
            "sh",
            "-ec",
            'umask 077; tmp=$(mktemp "$1.XXXXXX"); cat > "$tmp"; chmod "$2" "$tmp"; mv -f -- "$tmp" "$1"',
            "upload",
            path,
            mode,
            stdin=data,
        )

    async def absolute(self, path: str) -> str:
        """Resolve a relative bind mount in the remote login directory."""
        if path.startswith("/"):
            return path
        home = (await self.run("pwd")) or "$PWD"
        return f"{home}/{path}"

    async def container_id(self, name: str, *, running: bool = False) -> str:
        """Look up an exact container name, including stopped versions by default."""
        return await self.docker(
            "container",
            "ls",
            *([] if running else ["--all"]),
            "--filter",
            f"name=^/{re.escape(name)}$",
            "--quiet",
        )

    async def endpoint(self, name: str) -> str:
        """Require one running container for a proxy target."""
        result = await self.container_id(name, running=True)
        if self.dry:
            return "<container-id>"
        if not result or "\n" in result:
            raise Failure(f"Expected one running container for {name} on {self.name}")
        return result


@dataclass(config=ConfigDict(validate_assignment=True, hide_input_in_errors=True))
class Session:
    config: Config
    destination: Name | Literal[""] = ""
    version: Name | Literal[""] = ""
    hosts: str = ""
    roles: str = ""
    primary: bool = False
    dry: bool = False
    verbose: bool = False
    skip_hooks: bool = False
    lock_wait: int = 0
    lock_interval: int = 15
    connected: bool = False
    show_progress: bool | None = None
    # Pydantic drops cached properties on assignment, including version and connected.
    _secret_file: InstanceOf[SecretFile] | None = Field(
        default=None, init=False, exclude=True, repr=False
    )
    _reporter: InstanceOf[Reporter] | None = Field(
        default=None, init=False, exclude=True, repr=False
    )

    def __post_init__(self) -> None:
        if self.roles and not any(matches(r, self.roles) for r in self.config.servers):
            raise ValueError(f"No matching role for {self.roles}")
        if not self.nodes:
            raise ValueError("No hosts match the selection")

    def node(self, name: str = "") -> Node:
        """Return a remote executor or the local client for an empty host."""
        return Node(name, self.config.ssh, self.dry, self.verbose)

    @property
    def output(self) -> Reporter:
        """Share a single progress display across concurrent roles."""
        current = self._reporter
        if current is None or (current.enabled, current.dry, current.verbose) != (
            bool(self.show_progress),
            self.dry,
            self.verbose,
        ):
            current = Reporter(enabled=bool(self.show_progress), dry=self.dry, verbose=self.verbose)
            self._reporter = current
        return current

    def selected(self, host: str) -> bool:
        """Apply host globs and the primary-only selector together."""
        return matches(host, self.hosts) and (not self.primary or host == self.config.primary)

    @property
    def apps(self) -> list[tuple[Node, str, Role]]:
        names = sorted(self.config.servers, key=lambda n: n != self.config.primary_role)
        return [
            (self.node(host), name, self.config.servers[name])
            for name in names
            if matches(name, self.roles)
            for host in self.config.servers[name].tagged
            if self.selected(host)
        ]

    @property
    def app_nodes(self) -> list[Node]:
        return list({n.name: n for n, _, _ in self.apps}.values())

    def accessories(self, name: str = "all") -> list[tuple[Node, str, Accessory]]:
        """Select accessory instances by name and deployment scope."""
        if name != "all" and name not in self.config.accessories:
            raise ValueError(f"Unknown accessory {name}")
        hosts = {n.name for n in self.app_nodes}
        return [
            (self.node(h), key, item)
            for key, item in self.config.accessories.items()
            if name in ("all", key)
            for h in self.config.accessory_hosts(item)
            if self.selected(h) and (not self.roles or h in hosts)
        ]

    @property
    def nodes(self) -> list[Node]:
        return list({n.name: n for n, _, _ in [*self.apps, *self.accessories()]}.values())

    @property
    def suffix(self) -> str:
        return f"-{self.destination}" if self.destination else ""

    @property
    def service(self) -> str:
        return self.config.service + self.suffix

    @property
    def repository(self) -> str:
        return self.config.registry.repository(self.config.image)

    @property
    def image(self) -> str:
        return f"{self.repository}:{self.version or 'latest' + self.suffix}"

    @property
    def latest(self) -> str:
        return f"{self.repository}:latest{self.suffix}"

    async def revision(self) -> str:
        """Resolve the image tag once for the entire deployment."""
        if not self.version:
            head = await self.node().run("git", "rev-parse", "HEAD", check=False)
            if (
                head
                and self.config.builder.context
                and (await self.node().run("git", "status", "--porcelain"))
            ):
                head += "_uncommitted_" + secrets.token_hex(8)
            self.version = head or ("REVISION" if self.dry else "")
            if not self.version:
                raise ValueError("Supply --version or run inside a Git repository with a commit")
        return self.version

    @property
    def _secrets(self) -> SecretFile:
        source = self.config.secrets_path, self.destination
        if self._secret_file is None or self._secret_file.source != source:
            self._secret_file = SecretFile(*source)
        return self._secret_file

    async def prepare_secrets(self) -> None:
        """Resolve external references before using synchronous secret accessors."""
        if not self.dry:
            await self._secrets.resolve()

    @property
    def values(self) -> dict[str, str]:
        """Return the session's file values, or an empty mapping in previews."""
        return {} if self.dry else self._secrets.values

    def secret(self, key: str) -> str:
        """Resolve a required secret without exposing its value in dry runs."""
        if self.dry:
            return "<redacted>"
        if key in self.values:
            return self.values[key]
        if key in os.environ:
            return os.environ[key]
        raise ValueError(f"Missing secret {key}")

    def env_file(self, env: Env) -> bytes:
        """Produce Docker env-file bytes without changing supported values."""
        lines = {}
        for ref in env.secret:
            name, _, key = ref.partition(":")
            value = self.secret(key or name)
            if any(c in value for c in "\r\n\0"):
                raise ValueError(
                    f"Secret {key or name} must be a single line without NUL for Docker env files"
                )
            lines[name] = value
        return ("\n".join(f"{k}={v}" for k, v in lines.items()) + "\n").encode()

    async def hook(self, name: str, hosts: str = "", **extra: str) -> None:
        """Execute an installed hook with deployment metadata."""
        path = self.config.hooks_path / name
        if not self.skip_hooks and path.is_file():
            env = {
                "KAMAL_SERVICE": self.config.service,
                "KAMAL_VERSION": self.version,
                "KAMAL_DESTINATION": self.destination,
                "KAMAL_HOSTS": hosts or ",".join(n.name for n in self.nodes),
                **extra,
            }
            values: dict[str, str] = {}
            if name in ("pre-deploy", "post-deploy"):
                await self.prepare_secrets()
                values = self.values
            with self.output.step("Run hook", name, stream=True):
                await self.node().run(str(path.resolve()), env=values | env, stream=True)

    async def connect(self) -> None:
        """Run the pre-connect hook once before network operations."""
        if not self.connected:
            await self.hook("pre-connect")
            self.connected = True

    @property
    def lock_path(self) -> str:
        return f".kamal/lock-{self.service}"

    async def acquire(self, message: str) -> bytes:
        """Create a service lock atomically on the primary host and return its token."""
        await self.connect()
        node = self.node(self.config.primary)
        path = self.lock_path
        await node.run("mkdir", "-p", ".kamal")
        deadline = time.monotonic() + self.lock_wait
        while True:
            try:
                await node.run("mkdir", path)
                break
            except Failure as exc:
                if "File exists" not in str(exc) or time.monotonic() >= deadline:
                    raise Failure(
                        f"Cannot acquire deploy lock on {node.name}. Check lock status.\n{exc}"
                    ) from exc
                await asyncio.sleep(min(self.lock_interval, max(0, deadline - time.monotonic())))
        details = (
            f"Locked by: {getpass.getuser()} at {datetime.now(UTC).isoformat()}\n"
            f"Version: {self.version}\nMessage: {message}\nID: {secrets.token_hex(8)}"
        )
        data = base64.b64encode(details.encode())
        try:
            await node.upload(f"{path}/details", data)
        except BaseException:
            await node.run("rmdir", path, check=False)
            raise
        return data

    async def release(self, token: bytes | None = None) -> None:
        """Release the primary lock, checking ownership for automatic releases."""
        node = self.node(self.config.primary)
        path = self.lock_path
        if token and not self.dry and (await node.run("cat", f"{path}/details")).encode() != token:
            raise Failure("Deploy lock changed owners. Leaving it untouched.")
        await node.run("rm", "-f", f"{path}/details")
        await node.run("rmdir", path)

    @asynccontextmanager
    async def locked(self, message: str, *, rollout: bool = False) -> AsyncGenerator[None]:
        """Hold the deployment lock and preserve the original exception on cleanup failure."""
        action = (
            nullcontext()
            if rollout
            else self.output.step(message.capitalize(), self.service, stream=True)
        )
        with action:
            token = None
            try:
                with (
                    self.output.step("Acquire lock", self.config.primary)
                    if rollout
                    else nullcontext()
                ):
                    token = await self.acquire(message)
                yield
            except BaseException as error:
                if token is not None:
                    try:
                        await self.release(token)
                    except (Failure, OSError) as cleanup:
                        error.add_note(
                            f"Lock release failed. Check lock status before retrying. {cleanup}"
                        )
                raise
            else:
                await self.release(token)

    async def audit(self, node: Node, event: str) -> None:
        """Append a timestamped event to the service audit log on a host."""
        line = f"[{datetime.now(UTC).isoformat()}] [{getpass.getuser()}] {event} {self.version}\n"
        await node.run(
            "sh",
            "-ec",
            'mkdir -p .kamal && cat >> "$1"',
            "audit",
            f".kamal/{self.service}-audit.log",
            stdin=line.encode(),
        )


def flags(flag: str, values: Mapping[str, str | int | bool | float]) -> list[str]:
    """Repeat one Docker flag for each key and value."""
    return [arg for key, val in values.items() for arg in (flag, f"{key}={scalar(val)}")]
