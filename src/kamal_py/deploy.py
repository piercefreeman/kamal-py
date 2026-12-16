import asyncio
import re
import time
from itertools import batched
from typing import Literal

from kamal_py.build import Build, pull, registry
from kamal_py.containers import App, accessory_action, apps, filters
from kamal_py.proxy import APPS, deploy_route, proxy_action, route
from kamal_py.runtime import Failure, Session


async def bootstrap(s: Session) -> None:
    """Check Docker availability and install it on missing root targets."""
    await s.connect()
    for node in s.nodes:
        await node.run("mkdir", "-p", ".kamal")
        try:
            await node.docker("-v")
        except Failure as exc:
            if "not found" not in str(exc) or node.ssh.user != "root":
                raise Failure(
                    f"Install Docker on {node.name} with root access before deploying"
                ) from exc
            await node.run(
                "sh",
                "-ec",
                "file=$(mktemp); trap 'rm -f \"$file\"' EXIT; "
                'curl -fsSL https://get.docker.com -o "$file" || wget -qO "$file" https://get.docker.com; sh "$file"',
                stream=True,
            )
        await node.docker("version")


async def prune(
    s: Session, what: Literal["images", "containers", "all"] = "all", retain: int | None = None
) -> None:
    """Apply destination container retention and remove unused service image tags."""
    keep = s.config.retain_containers if retain is None else retain
    if keep < 1:
        raise ValueError("Retain must be positive")
    for node in s.app_nodes:
        if what != "images":
            stopped = await node.docker(
                "ps",
                "-q",
                "-a",
                *filters(s),
                "--filter",
                "status=created",
                "--filter",
                "status=exited",
                "--filter",
                "status=dead",
            )
            for container in stopped.splitlines()[keep:]:
                await node.docker("rm", container)
        if what != "containers":
            selector = ["--filter", f"label=service={s.config.service}"]
            await node.docker("image", "prune", "--force", *selector)
            images = await node.docker(
                "image", "ls", *selector, "--format", "{{.ID}} {{.Repository}}:{{.Tag}}"
            )
            active = set(
                (
                    await node.docker("container", "ls", "-a", *selector, "--format", "{{.Image}}")
                ).splitlines()
            )
            for line in images.splitlines():
                image_id, tag = line.split()
                if (
                    image_id in active
                    or tag in active
                    or not tag.startswith(s.repository + ":")
                    or re.search(r":(?:<none>|latest(?:-.*)?)$", tag)
                ):
                    continue
                await node.docker("rmi", tag)
        await s.audit(node, f"Pruned {what}")


async def boot(s: Session, *, rollback: bool = False) -> None:
    """Prepare assets, gate the rollout on primary health and tag successful releases."""
    s.version = s.version or "latest" + s.suffix
    targets = apps(s)

    async def start(app: App) -> None:
        with s.output.step(f"Boot {app.key}", app.node.name):
            await app.boot()

    if rollback:
        with s.output.step("Check retained containers", s.version):
            for app in targets:
                if not (await app.node.container_id(app.name)) and not s.dry:
                    raise Failure(f"Cannot roll back, {app.name} is unavailable on {app.node.name}")
    pages = s.config.error_pages_path
    if pages:
        for node in s.app_nodes:
            for file in pages.glob("[45][0-9][0-9].html"):
                await node.upload(
                    f"{APPS}/{s.service}/error_pages/{s.version}/{file.name}",
                    file.read_bytes(),
                    "644",
                )
    for app in targets:
        if app.role.proxy and app.role.asset_path:
            with s.output.step(f"Prepare {app.key} assets", app.node.name):
                await app.assets()
    hosts = [node.name for node in s.app_nodes]
    policy = s.config.boot
    limit = policy.limit or len(hosts)
    if isinstance(limit, str):
        limit = max(1, len(hosts) * int(limit[:-1]) // 100)
    for index, group in enumerate(batched(hosts, limit, strict=False)):
        if index and policy.wait and not s.dry:
            with s.output.step("Wait between batches", f"{policy.wait}s"):
                await asyncio.sleep(policy.wait)
        await s.hook("pre-app-boot", ",".join(group))
        batch = [app for app in targets if app.node.name in group]
        # The first healthy primary gates the rest of the rollout.
        if index == 0:
            await start(batch.pop(0))
        if policy.parallel_roles and not s.dry and batch:
            for group_apps in batched(batch, 16, strict=False):
                results = await asyncio.gather(
                    *(start(target) for target in group_apps), return_exceptions=True
                )
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
        else:
            for app in batch:
                await start(app)
        await s.hook("post-app-boot", ",".join(group))
    for node in s.app_nodes:
        if s.image != s.latest:
            await node.docker("tag", s.image, s.latest)
        node_clients = [a for a in targets if a.node.name == node.name]
        for app in node_clients:
            if app.role.asset_path and app.role.proxy:
                for folder in ("volumes", "extracted"):
                    await node.run(
                        "find",
                        f"{app.assets_root}/{folder}",
                        "-mindepth",
                        "1",
                        "-maxdepth",
                        "1",
                        "-name",
                        f"{app.key}-*",
                        "!",
                        "-name",
                        f"{app.key}-{s.version}",
                        "-exec",
                        "rm",
                        "-rf",
                        "--",
                        "{}",
                        "+",
                    )
        if pages:
            await node.run(
                "find",
                f"{APPS}/{s.service}/error_pages",
                "-mindepth",
                "1",
                "-maxdepth",
                "1",
                "!",
                "-name",
                s.version,
                "-exec",
                "rm",
                "-rf",
                "--",
                "{}",
                "+",
                check=False,
            )


async def deploy(
    s: Session,
    mode: Literal["setup", "deploy", "redeploy", "rollback"],
    *,
    skip_push: bool = False,
    no_cache: bool = False,
) -> None:
    """Run a deployment or rollback, keeping the traffic switch under lock."""
    start = time.monotonic()
    targets = apps(s)
    await s.revision()
    with s.output.deployment(mode, s.config.service, s.destination, s.version, len(s.app_nodes)):
        if mode == "setup":
            with s.output.step("Prepare servers", stream=True):
                await bootstrap(s)
        if mode != "rollback":
            if not skip_push:
                await Build(s).push(no_cache=no_cache)
            await pull(s)
        async with s.locked(mode, rollout=True):
            await s.hook("pre-deploy")
            if mode in ("setup", "deploy"):
                with s.output.step("Prepare network and proxy"):
                    await proxy_action(s, "boot")
            if mode == "setup" and s.accessories():
                with s.output.step("Start accessories"):
                    await accessory_action(s, "boot", "all")
            if mode != "rollback":
                with s.output.step("Check for stale containers"):
                    for app in targets:
                        await app.stale(stop=True)
            await boot(s, rollback=mode == "rollback")
            if mode in ("setup", "deploy"):
                with s.output.step("Prune old releases"):
                    await prune(s)
        await s.hook("post-deploy", KAMAL_RUNTIME=str(round(time.monotonic() - start)))


type AppAction = Literal["boot", "start", "restart", "stop", "remove", "live", "maintenance"]


async def app_action(
    s: Session, action: AppAction, *, timeout: int | None = None, message: str | None = None
) -> None:
    """Apply an application lifecycle or traffic change to selected roles."""
    if action == "boot":
        await boot(s)
        return
    if action == "remove":
        await s.hook("pre-app-remove")
    for app in apps(s):
        node = app.node
        if action in ("start", "restart"):
            name = app.name
            if action == "restart":
                name = await app.selected()
                await app.stop(name)
            elif not s.version:
                name = (
                    await node.docker(
                        "ps", "-a", "--latest", *app.selector, "--format", "{{.Names}}"
                    )
                ) or app.name
            await node.docker("start", name)
            if app.role.proxy:
                await deploy_route(s, node, app.role.proxy, app.prefix, name, app.key)
        elif action in ("stop", "remove"):
            if action == "remove":
                names = (
                    await node.docker(
                        "ps",
                        "--all",
                        *app.selector,
                        "--filter",
                        "status=running",
                        "--filter",
                        "status=restarting",
                        "--filter",
                        "status=paused",
                        "--format",
                        "{{.Names}}",
                    )
                ).splitlines()
            else:
                names = [(await app.current())]
            if any(names) and app.role.proxy:
                await route(node, "remove", app.prefix)
            for name in filter(None, names):
                if not name.startswith(app.prefix + "-"):
                    raise Failure("Unexpected container in removal scope")
                await app.stop(name)
            if action == "remove":
                await node.docker("container", "prune", "--force", *app.selector)
        elif action in ("live", "maintenance") and app.role.proxy:
            if action == "live":
                await route(node, "resume", app.prefix)
            else:
                seconds = s.config.drain_timeout if timeout is None else timeout
                await route(
                    node,
                    "stop",
                    app.prefix,
                    f"--drain-timeout={seconds}s",
                    *([f"--message={message}"] if message else []),
                )
        elif action not in ("live", "maintenance"):
            raise ValueError(f"Unknown application action {action}")
        await s.audit(node, f"{action} {app.prefix}")
    if action == "remove":
        for node in s.app_nodes:
            selected = {name for n, name, _ in s.apps if node.name == n.name}
            if all(
                key in selected or node.name not in role.tagged
                for key, role in s.config.servers.items()
            ):
                await node.docker(
                    "image",
                    "prune",
                    "--all",
                    "--force",
                    "--filter",
                    f"label=service={s.config.service}",
                )
                await node.run("rm", "-rf", "--", f".kamal/apps/{s.service}", f"{APPS}/{s.service}")
        await s.hook("post-app-remove")


async def remove(s: Session) -> None:
    """Remove all selected service resources under one deployment lock."""
    async with s.locked("remove"):
        await app_action(s, "remove")
        await accessory_action(s, "remove", "all")
        await proxy_action(s, "remove")
        await registry(s, remove=True, local=False)
