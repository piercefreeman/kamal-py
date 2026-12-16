import asyncio
import secrets
import shlex
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kamal_py.build import login
from kamal_py.config import Accessory, Logging, Role, Scalar
from kamal_py.proxy import deploy_route, options, route
from kamal_py.runtime import Failure, Node, Session, flags

HEALTH = "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}"


def repeated(flag: str, *values: str) -> list[str]:
    """Emit one flag for each supplied value."""
    return [arg for value in values for arg in (flag, value)]


def filters(s: Session, role: str = "") -> list[str]:
    """Scope container queries to the service, destination and optional role."""
    labels = [f"label=service={s.config.service}", f"label=destination={s.destination}"]
    if role:
        labels.append(f"label=role={role}")
    return repeated("--filter", *labels)


def command(cmd: str | list[str] | None) -> list[str]:
    """Split a configured command once, leaving argument lists intact."""
    return shlex.split(cmd) if isinstance(cmd, str) else cmd or []


def logging_args(log: Logging) -> list[str]:
    """Apply configured logging or the default log size cap."""
    if not log.driver and not log.options:
        return ["--log-opt", "max-size=10m"]
    return (["--log-driver", log.driver] if log.driver else []) + flags("--log-opt", log.options)


async def run_args(
    s: Session,
    node: Node,
    key: str,
    item: Role | Accessory,
    name: str,
    *,
    exec_cmd: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    detach: bool = True,
    interactive: bool = False,
) -> list[str]:
    """Stage the secret file and assemble arguments for a service or one-off run."""
    cfg = s.config
    env = item.env
    labels: dict[str, Scalar]
    runtime: dict[str, str] = {}
    if isinstance(item, Role):
        tags = [cfg.env.tags[t] for t in item.tagged[node.name] if t in cfg.env.tags]
        env = cfg.env.combine(item.env, *tags)
        directory = "roles"
        volumes = cfg.volumes.copy()
        if item.asset_path and item.proxy and not exec_cmd:
            path = f".kamal/apps/{s.service}/assets/volumes/{key}-{s.version}"
            volumes.append(f"{(await node.absolute(path))}:{item.asset_path}")
        labels = {
            **cfg.labels,
            **item.labels,
            "service": cfg.service,
            "role": key,
            "destination": s.destination,
        }
        net, image, log = "kamal", s.image, item.logging
        if not exec_cmd:
            runtime = {"KAMAL_CONTAINER_NAME": name, "KAMAL_VERSION": s.version}
            if s.destination:
                runtime["KAMAL_DESTINATION"] = s.destination
    else:
        directory = "accessories"
        net, image, log = item.network, item.registry.repository(item.image), cfg.logging
        labels = {**item.labels, "service": name}
        volumes = item.volumes.copy()
        for path in item.files:
            volumes.append(
                f"{(await node.absolute(name + path.remote))}:{path.remote}"
                + (f":{path.options}" if path.options else "")
            )
        for path in item.directories:
            local = path.local if path.local.startswith("/") else f"{name}/{path.local}"
            volumes.append(
                f"{(await node.absolute(local))}:{path.remote}"
                + (f":{path.options}" if path.options else "")
            )
    env_path = f".kamal/apps/{s.service}/env/{directory}/{key}.env"
    if env.secret:
        await s.prepare_secrets()
    await node.upload(env_path, s.env_file(env))
    args = ["--network", net, "--detach" if detach else "--rm"]
    if interactive:
        args.append("-it" if sys.stdin.isatty() else "-i")
    if not exec_cmd:
        args += ["--name", name, "--restart", str(item.options.get("restart", "unless-stopped"))]
        runtime["KAMAL_HOST"] = node.name
        if isinstance(item, Role):
            hostname = node.name[:51].rstrip(".").replace(":", "-")
            args += ["--hostname", f"{hostname}-{secrets.token_hex(6)}"]
        elif item.port:
            args += ["--publish", item.port]
        args += flags("--label", labels)
    elif isinstance(item, Role):
        args += ["--name", f"{name}-exec-{s.version or 'latest'}-{secrets.token_hex(3)}"]
    args += [
        *flags("--env", runtime),
        *flags("--env", env.clear),
        "--env-file",
        env_path,
        *flags("--env", extra_env or {}),
        *logging_args(log),
        *repeated("--volume", *volumes),
        *options(item.options),
        image,
        *(exec_cmd or command(item.cmd)),
    ]
    return args


async def execute(
    s: Session,
    node: Node,
    key: str,
    item: Role | Accessory,
    name: str,
    cmd: list[str],
    *,
    reuse: bool,
    interactive: bool,
    detach: bool,
    env: dict[str, str],
) -> None:
    """Execute a command in an existing container or a temporary one."""
    if detach and (interactive or reuse):
        raise ValueError("--detach conflicts with --interactive and --reuse")
    if not cmd:
        raise ValueError("Missing command")
    if reuse:
        args: list[str] = []
        if interactive:
            args.append("-it" if sys.stdin.isatty() else "-i")
        args += [*flags("--env", env), name, *cmd]
    else:
        await login(s, node, item.registry if isinstance(item, Accessory) else s.config.registry)
        args = await run_args(
            s,
            node,
            key,
            item,
            name,
            exec_cmd=cmd,
            extra_env=env,
            detach=detach,
            interactive=interactive,
        )
    await node.docker("exec" if reuse else "run", *args, stream=True, interactive=interactive)


async def logs(
    node: Node,
    name: str,
    follow: bool,
    since: str | None,
    lines: int | None,
    timestamps: bool,
    grep: str | None,
) -> None:
    """Stream container logs with the requested limits and optional filter."""
    if name.startswith("-"):
        raise ValueError("Invalid container identifier")
    args: list[str] = []
    if timestamps:
        args.append("--timestamps")
    if since:
        args += ["--since", since]
    if lines is None and not (since or grep):
        lines = 10 if follow else 100
    if lines is not None:
        args += ["--tail", str(lines)]
    if follow:
        args.append("--follow")
    await node.docker("logs", *args, name, stream=True, grep=grep)


@dataclass(frozen=True)
class App:
    s: Session
    node: Node
    key: str
    role: Role

    @property
    def prefix(self) -> str:
        return f"{self.s.config.service}-{self.key}{self.s.suffix}"

    @property
    def name(self) -> str:
        return f"{self.prefix}-{self.s.version or 'latest' + self.s.suffix}"

    @property
    def selector(self) -> list[str]:
        return filters(self.s, self.key)

    async def current(self) -> str:
        """Prefer an active container using the latest image, then the newest active version."""
        image = await self.node.docker(
            "image", "ls", "--filter", f"reference={self.s.latest}", "--format", "{{.ID}}"
        )
        args = [
            "--latest",
            "--format",
            "{{.Names}}",
            *self.selector,
            "--filter",
            "status=running",
            "--filter",
            "status=restarting",
        ]
        name = (
            (await self.node.docker("ps", *args, "--filter", f"ancestor={image}")) if image else ""
        )
        name = name or (await self.node.docker("ps", *args))
        if self.s.dry:
            return self.prefix + "-<current>"
        if name and (not name.startswith(self.prefix + "-") or "\n" in name):
            raise Failure(f"Unexpected container name for {self.prefix}")
        return name

    async def selected(self) -> str:
        """Choose the explicitly requested version or require a running version."""
        name = self.name if self.s.version else (await self.current())
        if not name:
            raise Failure(f"No running {self.prefix} container on {self.node.name}")
        return name

    async def stop(self, name: str, *, check: bool = True) -> None:
        """Stop a named version with the role's drain policy."""
        timeout = self.role.stop_timeout
        if timeout is None:
            timeout = self.s.config.stop_timeout
        if timeout is None and not self.role.proxy:
            timeout = self.s.config.drain_timeout
        args = ["-t", str(timeout)] if timeout is not None else []
        await self.node.docker("stop", *args, name, check=check)

    async def stale(self, stop: bool) -> None:
        """Report extra running versions and optionally stop them."""
        names = (
            await self.node.docker("ps", *self.selector, "--format", "{{.Names}}")
        ).splitlines()
        current = await self.current()
        for name in names:
            if name != current and name.startswith(self.prefix + "-"):
                with self.s.output.pause():
                    print(f"{self.node.name} stale container {name}", flush=True)
                if stop:
                    await self.stop(name)

    async def wait(self) -> None:
        """Poll Docker health, falling back to a delayed running-state check."""
        cfg = self.s.config
        deadline = time.monotonic() + cfg.deploy_timeout
        delay = cfg.readiness_delay
        while True:
            status = await self.node.docker("inspect", "--format", HEALTH, self.name)
            if self.s.dry or status == "healthy" or (status == "running" and not delay):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0 or status in ("dead", "exited"):
                raise Failure(f"{self.name} failed readiness on {self.node.name} ({status})")
            if status == "running":
                await asyncio.sleep(min(delay, remaining))
                delay = 0
            else:
                await asyncio.sleep(min(1, remaining))

    @property
    def assets_root(self) -> str:
        return f".kamal/apps/{self.s.service}/assets"

    async def assets(self) -> None:
        """Bridge old and new fingerprinted assets before changing traffic."""
        if not self.role.proxy or not self.role.asset_path:
            return
        node = self.node
        path = self.role.asset_path.split(":")[0].rstrip("/")
        tmp = self.prefix + "-assets"
        new = f"{self.key}-{self.s.version}"
        src, dst = (f"{self.assets_root}/{key}/{new}" for key in ("extracted", "volumes"))
        await node.run("mkdir", "-p", src, dst)
        await node.docker("container", "rm", tmp, check=False)
        await node.docker("container", "create", "--name", tmp, self.s.image)
        try:
            await node.docker("container", "cp", "-L", f"{tmp}:{path}/.", src)
        finally:
            await node.docker("container", "rm", tmp)
        await node.run("cp", "-rnT", src, dst)
        if current := (await self.current()):
            old = self.key + "-" + current.removeprefix(self.prefix + "-")
            await node.run("cp", "-rnT", src, f"{self.assets_root}/volumes/{old}", check=False)
            await node.run("cp", "-rnT", f"{self.assets_root}/extracted/{old}", dst, check=False)

    async def boot(self) -> None:
        """Start and check a candidate before stopping its predecessor."""
        node = self.node
        args = await run_args(self.s, node, self.key, self.role, self.name)
        old = await self.current()
        rename = self.name + "_replaced_" + secrets.token_hex(8)
        clash = bool(await node.container_id(self.name))
        if clash:
            await node.docker("rename", self.name, rename)
            if old == self.name:
                old = rename
        try:
            await node.docker("run", *args)
            if self.role.proxy:
                await deploy_route(self.s, node, self.role.proxy, self.prefix, self.name, self.key)
            else:
                await self.wait()
        except BaseException as error:
            with self.s.output.pause():
                for operation in (
                    node.docker(
                        "inspect",
                        "--format",
                        "{{json .State.Health}}",
                        self.name,
                        stream=True,
                        check=False,
                    ),
                    node.docker("logs", "--tail", "50", self.name, stream=True, check=False),
                    self.stop(self.name),
                ):
                    try:
                        await operation
                    except (Failure, OSError) as cleanup:
                        error.add_note(f"Cleanup of {self.name} failed: {cleanup}")
            if clash:
                try:
                    if await node.container_id(self.name):
                        await node.docker(
                            "rename", self.name, self.name + "_failed_" + secrets.token_hex(4)
                        )
                    await node.docker("rename", rename, self.name)
                except (Failure, OSError) as cleanup:
                    error.add_note(f"Could not restore {rename}: {cleanup}")
            raise
        if old:
            await self.stop(old)
        await self.s.audit(node, f"Booted {self.prefix}")


def apps(s: Session) -> list[App]:
    """Resolve the selected role and host pairs with the primary role first."""
    selected = [App(s, *entry) for entry in s.apps]
    if not selected:
        raise ValueError("No application hosts selected")
    return selected


async def accessory_files(
    node: Node, name: str, item: Accessory, *, upload: bool = True, directories: bool = True
) -> None:
    """Create configured bind directories and upload accessory files."""
    if directories:
        for mount in item.directories:
            path = mount.local if mount.local.startswith("/") else f"{name}/{mount.local}"
            await node.run("mkdir", "-p", "--", path)
            if mount.mode:
                await node.run("chmod", mount.mode, "--", path)
            if mount.owner:
                await node.run("chown", "--", mount.owner, path)
    if upload:
        for mount in item.files:
            if mount.local.endswith(".erb"):
                raise ValueError("Render ERB accessory files before upload")
            path = name + mount.remote
            await node.upload(
                path,
                b"" if node.dry else Path(mount.local).expanduser().read_bytes(),
                mount.mode or "755",
            )
            if mount.owner:
                await node.run("chown", "--", mount.owner, path)


type AccessoryAction = Literal[
    "boot",
    "start",
    "restart",
    "stop",
    "details",
    "reboot",
    "remove",
    "upload",
    "directories",
    "pull-image",
    "upgrade",
]


async def accessory_action(s: Session, action: AccessoryAction, key: str) -> None:
    """Apply an operation to matching accessory instances."""
    for node, alias, item in s.accessories(key):
        name = item.service or f"{s.config.service}-{alias}"
        image = item.registry.repository(item.image)
        selector = ["--filter", f"label=service={name}"]
        if action == "details":
            print(await node.docker("ps", *selector))
            continue
        if action in ("directories", "upload"):
            await accessory_files(
                node, name, item, directories=action == "directories", upload=action == "upload"
            )
            continue
        reboot = action in ("reboot", "upgrade")
        old = ""
        if reboot or action in ("boot", "pull-image"):
            await node.network()
            await login(s, node, item.registry)
            if action == "boot" and (await node.docker("ps", "-a", "-q", *selector)):
                continue
            await node.docker("image", "pull", image, forward=item.registry.local_port)
            if action == "pull-image":
                continue
            await accessory_files(node, name, item)
            args = await run_args(s, node, alias, item, name)
            if reboot:
                old = await node.docker("inspect", name, "--format", "{{.Image}}", check=False)
        if reboot or action in ("stop", "restart", "remove"):
            if (await node.container_id(name, running=True)) or node.dry:
                if item.proxy:
                    await route(node, "remove", name)
                await node.docker("container", "stop", name)
            if reboot or action == "remove":
                await node.docker("container", "prune", "--force", *selector)
        if action == "remove":
            await node.docker("image", "rm", "--force", image, check=False)
            await node.run("rm", "-rf", "--", name)
        elif reboot or action == "boot":
            await node.docker("run", *args)
        elif action in ("start", "restart"):
            await node.docker("container", "start", name)
        if item.proxy and action not in ("remove", "stop"):
            await deploy_route(s, node, item.proxy, name, name, alias)
        if old:
            await node.docker("image", "rm", old, check=False)
        await s.audit(node, f"{action} accessory {name}")
