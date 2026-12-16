import asyncio
import hashlib
import platform
import re
import sys
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from functools import cached_property
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr, TypeAdapter

from kamal_py.buildx import BuildRequest
from kamal_py.config import Registry
from kamal_py.output import warning
from kamal_py.runtime import Failure, Node, Session, flags

LOCAL_REGISTRY = "kamal-docker-registry"


def username(s: Session, reg: Registry) -> str:
    """Resolve the configured registry identity for login and builder isolation."""
    return s.secret(reg.username[0]) if isinstance(reg.username, list) else reg.username or ""


async def login(s: Session, node: Node, reg: Registry) -> None:
    """Authenticate on one node using the password on stdin."""
    if reg.local_port or not (reg.username or reg.password):
        return
    if not reg.username or not reg.password:
        raise ValueError("Registry authentication requires both username and password")
    if isinstance(reg.username, list) or isinstance(reg.password, list):
        await s.prepare_secrets()
    password = (
        reg.password.get_secret_value()
        if isinstance(reg.password, SecretStr)
        else s.secret(reg.password[0])
    )
    await node.docker(
        "login",
        "--username",
        username(s, reg),
        "--password-stdin",
        *([reg.server] if reg.server else []),
        stdin=password.encode(),
    )


async def registry(
    s: Session, *, remove: bool = False, local: bool = True, remote: bool = True
) -> None:
    """Manage the local registry container or the selected registry sessions."""
    reg = s.config.registry
    if port := reg.local_port:
        if local:
            node = s.node()
            if remove:
                await node.docker("stop", LOCAL_REGISTRY)
                await node.docker("rm", LOCAL_REGISTRY)
            else:
                try:
                    await node.docker("start", LOCAL_REGISTRY)
                    if not s.dry:
                        return
                except Failure as exc:
                    if "No such container" not in str(exc):
                        raise
                await node.docker(
                    "run",
                    "--detach",
                    "-p",
                    f"127.0.0.1:{port}:5000",
                    "--name",
                    LOCAL_REGISTRY,
                    "registry:3",
                )
        return
    if remote:
        await s.connect()
    for node in ([s.node()] if local else []) + (s.nodes if remote else []):
        if remove:
            await node.docker("logout", *([reg.server] if reg.server else []))
        else:
            await login(s, node, reg)


async def pull(s: Session) -> None:
    """Seed each registry mirror and verify every pulled image's service label."""
    await s.revision()
    await s.connect()
    reg = s.config.registry
    seeds: dict[str, Node] = {}
    nodes = s.app_nodes
    prepare = len(nodes) > 1 or (not reg.local_port and (reg.username or reg.password))
    for node in nodes:
        with s.output.step("Prepare registry", node.name) if prepare else nullcontext():
            await login(s, node, reg)
            if len(nodes) > 1:
                mirror = await node.docker(
                    "info", "--format", "{{index .RegistryConfig.Mirrors 0}}", check=False
                )
                if mirror:
                    seeds.setdefault(mirror, node)
    # Keep the existing Python API stream, and show Docker's layer output in verbose CLI mode.
    stream = s.verbose or s.show_progress is None
    for node in [*seeds.values(), *(n for n in nodes if n not in seeds.values())]:
        with s.output.step("Pull and verify image", node.name, stream=stream):
            await node.docker("image", "rm", "--force", s.image, check=False)
            await node.docker("pull", s.image, forward=reg.local_port, stream=stream)
            label = await node.docker("inspect", "-f", "{{ .Config.Labels.service }}", s.image)
            if not s.dry and label != s.config.service:
                raise Failure(f"{s.image} on {node.name} has the wrong service label")
            await s.audit(node, "Pulled")


class Build:
    def __init__(self, session: Session) -> None:
        self.s = session
        self.b = session.config.builder
        self.reg = session.config.registry
        self.node = session.node()

        self.local_arches = self.b.arches if self.b.local else []

    async def _prepare_builder(self) -> None:
        if isinstance(self.reg.username, list):
            await self.s.prepare_secrets()
        if self.b.remote and self.b.local:
            arch = (
                await self.node.docker("info", "--format", "{{.Architecture}}")
            ) or platform.machine()
            arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(arch, arch)
            self.local_arches = [a for a in self.b.arches if a == arch]

    @property
    def remote_arches(self) -> list[str]:
        return [a for a in self.b.arches if a not in self.local_arches]

    @cached_property
    def name(self) -> str:
        driver = self.b.driver
        if driver == "docker":
            return ""
        if driver.startswith("cloud "):
            return re.sub("[ /]", "-", driver)
        identity = (self.reg.server or "docker.io") + "\0" + username(self.s, self.reg)
        digest = hashlib.sha256(identity.encode()).hexdigest()[:12]
        if self.b.remote and self.remote_arches:
            suffix = re.sub("[^a-z0-9_-]", "-", self.b.remote)
            if self.reg.local_port:
                suffix += "-local-registry"
            kind = f"hybrid-{driver}" if self.local_arches else "remote"
            return f"kamal-{kind}-{suffix}-{digest}"
        kind = "local-registry" if self.reg.local_port else "local"
        return f"kamal-{kind}-{driver}-{digest}"

    @property
    def context_name(self) -> str:
        return self.name + "-context"

    async def details(self) -> None:
        """Print the available builder contexts and nodes."""
        if self.b.pack:
            await self.node.run("pack", "builder", "inspect", self.b.pack.builder, stream=True)
        else:
            await self.node.docker("context", "ls", stream=True)
            await self.node.docker("buildx", "ls", stream=True)

    async def create(self) -> None:
        """Create the configured local, remote, hybrid or cloud builder."""
        await self._prepare_builder()
        if self.b.pack or not self.name:
            return
        if self.b.driver.startswith("cloud "):
            await self.node.docker("buildx", "create", "--driver", *self.b.driver.split())
            return
        opts = ["--driver-opt", "network=host"] if self.reg.local_port else []
        base = ["create", "--name", self.name, *opts]
        if not self.remote_arches or self.local_arches:
            local = ["--platform", platforms(self.local_arches)] if self.remote_arches else []
            await self.node.docker("buildx", *base, f"--driver={self.b.driver}", *local)
        if self.remote_arches:
            await self.node.docker(
                "context",
                "create",
                self.context_name,
                "--description",
                f"{self.name} host",
                "--docker",
                f"host={self.b.remote}",
            )
            append = (
                ["--append", "--platform", platforms(self.remote_arches)]
                if self.local_arches
                else []
            )
            await self.node.docker("buildx", *base, *append, self.context_name)

    async def remove(self) -> None:
        """Remove the selected builder and its remote context if present."""
        await self._prepare_builder()
        if self.name and not self.b.pack:
            await self.node.docker("buildx", "rm", self.name)
            if self.remote_arches:
                await self.node.docker("context", "rm", self.context_name)

    async def push(
        self, *, output: str = "registry", dev: bool = False, no_cache: bool = False
    ) -> None:
        """Build version and latest tags and export to the requested destination."""
        await self.s.revision()
        with self.s.output.step(
            "Build image", self.s.image + ("-dirty" if dev else ""), stream=True
        ):
            await self._build(output, dev, no_cache)

    async def _build(self, output: str, dev: bool, no_cache: bool) -> None:
        s, b = self.s, self.b
        await s.connect()
        await self.node.docker("--version")
        await self.node.docker("buildx", "version")
        if dev:
            await self._dev_check()
        else:
            await registry(s, remote=False)
            await s.hook("pre-build")
        await self._prepare_builder()
        await self._ensure()
        tags = [tag + ("-dirty" if dev else "") for tag in (s.image, s.latest)]
        if b.secrets:
            await s.prepare_secrets()
        env = {key: s.secret(key) for key in b.secrets}
        async with self._tree(dev) as cwd, self._forwarding():
            if b.pack:
                await self.node.run(
                    "pack",
                    "build",
                    s.repository,
                    "--builder",
                    b.pack.builder,
                    "--platform",
                    f"linux/{b.arches[0]}",
                    "--creation-time",
                    "now",
                    *(
                        v
                        for bp in [*b.pack.buildpacks, "paketo-buildpacks/image-labels"]
                        for v in ("--buildpack", bp)
                    ),
                    *(v for tag in tags for v in ("-t", tag)),
                    *(["--clear-cache"] if no_cache else []),
                    "--env",
                    f"BP_IMAGE_LABELS=service={s.config.service}",
                    *flags("--env", b.args),
                    *(v for key in env for v in ("--env", key)),
                    "--path",
                    b.context or ".",
                    stream=True,
                    env=env,
                    cwd=cwd,
                )
                if output == "registry":
                    for tag in tags:
                        await self.node.docker("push", tag, stream=True)
                return
            if not s.dry and not (cwd / b.dockerfile).is_file():
                raise ValueError(f"Missing {b.dockerfile}")
            if self.remote_arches:
                env["BUILDKIT_NO_CLIENT_TOKEN"] = "1"
            request = BuildRequest(
                b,
                self.name,
                tags,
                output,
                no_cache,
                s.config.service,
                self.reg.repository(
                    (b.cache.image if b.cache else None) or s.config.image + "-build-cache"
                ),
            )
            if s.dry:
                request.preview()
            else:
                # Isolate the synchronous SDK, build secrets and checkout in a child process.
                await self.node.run(
                    sys.executable,
                    "-m",
                    "kamal_py.buildx",
                    stdin=TypeAdapter(BuildRequest).dump_json(request),
                    cwd=cwd,
                    env=env,
                    stream=True,
                )

    async def _ensure(self) -> None:
        if self.b.pack:
            await self.details()
        elif self.name:
            try:
                info = await self.node.docker("buildx", "inspect", self.name)
            except Failure as exc:
                if not any(
                    msg in str(exc).lower() for msg in ("no builder", "not found", "does not exist")
                ):
                    raise
                await self.create()
                return
            if self.remote_arches:
                host = await self.node.docker(
                    "context",
                    "inspect",
                    self.context_name,
                    "--format",
                    "{{.Endpoints.docker.Host}}",
                )
                if not self.s.dry and (self.context_name not in info or host != self.b.remote):
                    raise Failure(
                        "Builder endpoint mismatch. Check build details before recreating it."
                    )
            if self.s.dry:
                await self.create()

    @asynccontextmanager
    async def _tree(self, dev: bool) -> AsyncGenerator[Path]:
        root = (
            ""
            if dev or self.b.context
            else (await self.node.run("git", "rev-parse", "--show-toplevel", check=False))
        )
        if not root:
            yield Path.cwd()
            return
        head = await self.node.run("git", "rev-parse", "HEAD")
        if await self.node.run("git", "status", "--porcelain"):
            warning("Building committed files only. Use build dev to include local edits.")
        with tempfile.TemporaryDirectory(prefix="kamal-") as tmp:
            await self.node.run("git", "clone", "--quiet", "--no-checkout", "--", root, tmp)
            await self.node.run("git", "checkout", "--quiet", "--detach", head, cwd=Path(tmp))
            await self.node.run(
                "git", "submodule", "update", "--init", "--recursive", cwd=Path(tmp)
            )
            yield Path(tmp) / Path.cwd().relative_to(root)

    @asynccontextmanager
    async def _forwarding(self) -> AsyncGenerator[None]:
        port = self.reg.local_port
        if not (port and self.b.remote and self.remote_arches):
            yield
            return
        url = urlsplit(self.b.remote)
        if url.scheme != "ssh" or not url.hostname:
            raise ValueError("Expected ssh:// remote builder for the local registry")
        ssh = replace(
            self.s.config.ssh, user=url.username or self.s.config.ssh.user, port=url.port or 22
        )
        node = Node(url.hostname, ssh, self.s.dry)
        if node.dry:
            await node.run("cat", forward=port)
            yield
            return
        tunnel = await asyncio.create_subprocess_exec(
            *node.ssh_args(forward=port),
            "echo ready && cat",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            if not tunnel.stdout or await tunnel.stdout.readline() != b"ready\n":
                raise Failure("Remote builder port forwarding failed")
            yield
        finally:
            if tunnel.returncode is None:
                tunnel.terminate()
            await tunnel.wait()

    async def _dev_check(self) -> None:
        with tempfile.NamedTemporaryFile("w") as file:
            file.write("FROM busybox\nCOPY . /app\nWORKDIR /app\nCMD find . -type f\n")
            file.flush()
            tag = "kamal-local-build-check"
            await self.node.docker("buildx", "build", "--load", "-t", tag, "-f", file.name, ".")
            included = (await self.node.docker("run", "--rm", tag)).splitlines()
        changes = await self.node.run(
            "git", "status", "--porcelain", "--untracked-files=all", check=False
        )
        dirty = {line[3:] for line in changes.splitlines()} & {
            f.removeprefix("./") for f in included
        }
        if dirty:
            warning("Working tree changes in build:\n" + "\n".join(sorted(dirty)))


def platforms(arches: list[str]) -> str:
    """Join target architectures in Buildx platform syntax."""
    return ",".join(f"linux/{arch}" for arch in arches)
