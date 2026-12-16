import asyncio
import base64
import json
import re
import shlex
import sys
from collections.abc import Callable, Coroutine
from contextlib import nullcontext
from functools import wraps
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import typer
import yaml
from dotenv import load_dotenv
from pydantic import TypeAdapter, ValidationError
from pydantic.dataclasses import dataclass
from python_on_whales import ClientNotFoundError
from typer import _click
from typer.core import TyperGroup, TyperOption

from kamal_py import build, deploy, proxy
from kamal_py.config import Config, ProxyRun, load, load_raw, read_secrets
from kamal_py.containers import AccessoryAction, accessory_action, apps, execute, logs
from kamal_py.output import error
from kamal_py.runtime import Failure, Session
from kamal_py.vault import VaultAdapter, fetch_values


def _async_cli[**P](func: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    @wraps(func)
    def invoke(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(func(*args, **kwargs))

    return invoke


def _options(command: _click.Command) -> dict[str, TyperOption]:
    return {
        name: param
        for param in command.params
        if isinstance(param, TyperOption) and param.expose_value
        for name in (*param.opts, *param.secondary_opts)
    }


class KamalGroup(TyperGroup):
    def parse_args(self, ctx: _click.Context, args: list[str]) -> list[str]:
        """Expand aliases and lift global options, preserving local values and the -- boundary."""
        if ctx.resilient_parsing:
            return super().parse_args(ctx, args)
        flags, command = self._split_options(ctx, args)
        if command and command[0] not in self.commands and not command[0].startswith("-"):
            # Resolve -c and -d before alias lookup, then validate the expanded command normally.
            super().parse_args(ctx, flags + command)
            path: Path = ctx.params["config_file"]
            if path.is_file():
                raw = load_raw(path, ctx.params["destination"])
                aliases = TypeAdapter(dict[str, str]).validate_python(raw.get("aliases", {}))
                alias = aliases.get(command[0])
                if alias:
                    defaults, expanded = self._split_options(ctx, shlex.split(alias))
                    if not expanded:
                        ctx.fail(f"Alias {command[0]} requires a command.")
                    overrides, command = self._split_options(ctx, expanded + command[1:])
                    flags = defaults + flags + overrides
        return super().parse_args(ctx, flags + command)

    def _split_options(self, ctx: _click.Context, args: list[str]) -> tuple[list[str], list[str]]:
        """Move global flags to Typer's root without splitting local option values or --."""
        root = _options(self)
        local: dict[str, TyperOption] = {}
        command: _click.Command | None = self
        flags: list[str] = []
        rest: list[str] = []
        tokens = iter(args)
        for token in tokens:
            if token == "--":
                rest.extend([token, *tokens])
                break
            if not token.startswith("-"):
                if isinstance(command, TyperGroup):
                    if command is not self:
                        token = token.replace("_", "-")
                    command = command.commands.get(token)
                    if command:
                        local = _options(command)
                    else:
                        # Only select the alias's config here. Its command owns the remaining args.
                        root = {
                            name: param
                            for name, param in root.items()
                            if param.name in {"config_file", "destination", "dry_run"}
                        }
                rest.append(token)
                continue
            # A short cluster can mix local and global flags, e.g. app logs -fr web.
            while True:
                name = token.partition("=")[0] if token.startswith("--") else token[:2]
                option = local.get(name) or root.get(name)
                target = flags if name in root and name not in local else rest
                if option and option.is_flag and len(name) == 2 and len(token) > 2:
                    target.append(name)
                    token = "-" + token[2:]
                    continue
                target.append(token)
                if option and not option.is_flag and token == name:
                    value = next(tokens, None)
                    if value in (None, "--", "--dry-run"):
                        ctx.fail(f"Option {name} requires an argument.")
                    target.append(value)
                break
        return flags, rest


cli = typer.Typer(
    cls=KamalGroup,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Deploy Docker applications over SSH. Global options work before or after commands.",
)
app = typer.Typer(no_args_is_help=True)
accessory = typer.Typer(no_args_is_help=True)
builder = typer.Typer(no_args_is_help=True)
router = typer.Typer(no_args_is_help=True)
registry = typer.Typer(no_args_is_help=True)
server = typer.Typer(no_args_is_help=True)
prune = typer.Typer(no_args_is_help=True)
lock = typer.Typer(no_args_is_help=True)
secret = typer.Typer(no_args_is_help=True)

for group, name, help_text in [
    (app, "app", "Manage application containers and traffic."),
    (accessory, "accessory", "Manage stateful services and their mounted files."),
    (builder, "build", "Build, push and pull application images."),
    (router, "proxy", "Manage kamal-proxy."),
    (registry, "registry", "Manage registry sessions or the local registry."),
    (server, "server", "Prepare servers and run remote commands."),
    (prune, "prune", "Retain recent containers and collect unused images."),
    (lock, "lock", "Manage the deployment lock on the primary host."),
    (secret, "secrets", "Read and extract secrets."),
]:
    cli.add_typer(group, name=name, help=help_text)

Confirmed = Annotated[bool, typer.Option("--confirmed", "-y", help="Skip the confirmation prompt.")]
NoCache = Annotated[bool, typer.Option("--no-cache", help="Build without cached layers.")]
Interactive = Annotated[
    bool, typer.Option("--interactive", "-i", help="Use stdin on the first selected host.")
]
Since = Annotated[str | None, typer.Option("--since", "-s")]
Lines = Annotated[int | None, typer.Option("--lines", "-n", min=0)]
Follow = Annotated[bool, typer.Option("--follow", "-f")]
Grep = Annotated[
    str | None,
    typer.Option("--grep", "-g", help="Show lines matching a Python regular expression."),
]
NoTimes = Annotated[bool, typer.Option("--skip-timestamps", "-T")]


@dataclass
class Settings:
    path: Path
    destination: str
    version: str
    hosts: str
    roles: str
    primary: bool
    dry: bool
    verbose: bool | None
    skip_hooks: bool
    lock_wait: int
    interval: int


@cli.callback()
def root(
    ctx: typer.Context,
    config_file: Annotated[Path, typer.Option("--config-file", "-c")] = Path("config/deploy.yml"),
    destination: Annotated[
        str, typer.Option("--destination", "-d", envvar="KAMAL_DESTINATION")
    ] = "",
    version: Annotated[
        str,
        typer.Option(
            "--version", envvar="VERSION", help="Image tag. Defaults to Git HEAD on deploy."
        ),
    ] = "",
    hosts: Annotated[
        str, typer.Option("--hosts", "-h", help="Comma-separated host patterns.")
    ] = "",
    roles: Annotated[
        str, typer.Option("--roles", "-r", help="Comma-separated role patterns.")
    ] = "",
    primary: Annotated[bool, typer.Option("--primary", "-p")] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview commands without invoking Docker, SSH or hooks."),
    ] = False,
    verbose: Annotated[
        bool | None,
        typer.Option("--verbose/--quiet", "-v/-q", help="Show commands or hide progress."),
    ] = None,
    skip_hooks: Annotated[bool, typer.Option("--skip-hooks", "-H")] = False,
    lock_wait: bool = False,
    lock_wait_timeout: Annotated[int, typer.Option(min=1)] = 900,
    lock_wait_interval: Annotated[int, typer.Option(min=1)] = 15,
) -> None:
    """Collect global deployment options without requiring a config for init or help."""
    ctx.obj = Settings(
        config_file,
        destination,
        version,
        hosts,
        roles,
        primary,
        dry_run,
        verbose,
        skip_hooks,
        lock_wait_timeout if lock_wait else 0,
        lock_wait_interval,
    )


async def session(ctx: typer.Context, *, connect: bool = True) -> Session:
    """Resolve global CLI options and optionally run the pre-connect hook."""
    o: Settings = ctx.obj
    s = Session(
        load(o.path, o.destination),
        o.destination,
        o.version,
        o.hosts,
        o.roles,
        o.primary,
        o.dry,
        o.verbose is True,
        o.skip_hooks,
        o.lock_wait,
        o.interval,
        show_progress=o.verbose is not False,
    )
    if connect:
        await s.connect()
    return s


def confirm(s: Session, confirmed: bool, question: str) -> None:
    """Prompt for destructive changes unless confirmed or previewing."""
    if not s.dry and not confirmed:
        typer.confirm(question, abort=True)


@cli.command("version")
def show_version() -> None:
    """Print the installed Python package version."""
    print(version("kamal-py"))


@cli.command()
def init(ctx: typer.Context) -> None:
    """Create a starter deployment and secret file without overwriting existing files."""
    o: Settings = ctx.obj
    template = Path(__file__).with_name("starter.yml").read_text()
    for path, body in [
        (o.path, template),
        (Path(".kamal/secrets"), "# DATABASE_URL=$DATABASE_URL\n"),
    ]:
        if path.exists():
            print("Keeping", path)
            continue
        if not o.dry:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x") as f:
                path.chmod(0o600)
                f.write(body)
        print("Create" if o.dry else "Created", path)
    if not o.dry:
        Path(".kamal/hooks").mkdir(parents=True, exist_ok=True)


@cli.command()
def docs(section: Annotated[str | None, typer.Argument()] = None) -> None:
    """Print the JSON schema for all settings or one dataclass."""
    schema = TypeAdapter(Config).json_schema()
    if section:
        matches = [
            value for key, value in schema["$defs"].items() if key.lower() == section.lower()
        ]
        if not matches:
            raise ValueError(f"Unknown configuration section {section}")
        schema = matches[0]
    print(json.dumps(schema, indent=2))


@cli.command()
@_async_cli
async def config(ctx: typer.Context) -> None:
    """Validate and show the merged configuration with credentials masked."""
    cfg = (await session(ctx, connect=False)).config
    data = TypeAdapter(Config).dump_python(cfg, mode="json", exclude_none=True)
    for item in [data, *data["accessories"].values()]:
        if item["registry"]:
            for key in ("username", "password"):
                if key in item["registry"]:
                    item["registry"][key] = "<redacted>"
    for key in data["builder"]["args"]:
        data["builder"]["args"][key] = "<redacted>"
    for env in (
        data["env"],
        *(item["env"] for item in [*data["servers"].values(), *data["accessories"].values()]),
    ):
        for group in (env, *env.get("tags", {}).values()):
            for key in group["clear"]:
                group["clear"][key] = "<redacted>"
    if cache := data["builder"].get("cache"):
        cache.pop("options", None)
    print(yaml.safe_dump(data, sort_keys=False), end="")


@cli.command("setup", help="Bootstrap servers, start accessories and deploy.")
@cli.command("redeploy", help="Roll out the app without proxy boot or pruning.")
@cli.command("deploy", help="Build, pull, check, switch traffic and prune.")
@_async_cli
async def rollout(
    ctx: typer.Context,
    skip_push: Annotated[
        bool, typer.Option("--skip-push", "-P", help="Pull an existing version.")
    ] = False,
    no_cache: NoCache = False,
) -> None:
    s = await session(ctx, connect=False)
    await deploy.deploy(
        s,
        cast(Literal["setup", "deploy", "redeploy"], ctx.info_name),
        skip_push=skip_push,
        no_cache=no_cache,
    )


@cli.command()
@_async_cli
async def rollback(ctx: typer.Context, version: str) -> None:
    """Boot a retained version after checking its availability on every target."""
    s = await session(ctx, connect=False)
    s.version = version
    await deploy.deploy(s, "rollback")


@cli.command()
@_async_cli
async def remove(ctx: typer.Context, confirmed: Confirmed = False) -> None:
    """Remove the app, accessories, their data, unused proxy and remote registry sessions."""
    s = await session(ctx, connect=False)
    confirm(s, confirmed, f"Remove {s.service}, including accessory data, on all selected hosts?")
    await deploy.remove(s)


@cli.command()
@_async_cli
async def upgrade(ctx: typer.Context, confirmed: Confirmed = False) -> None:
    """Replace Traefik with kamal-proxy, boot the app and restart accessories."""
    s = await session(ctx, connect=False)
    confirm(s, confirmed, "Replace Traefik and restart services?")
    async with s.locked("upgrade"):
        await proxy.proxy_action(s, "upgrade")
        await deploy.boot(s)
        await accessory_action(s, "upgrade", "all")


@cli.command()
@_async_cli
async def audit(ctx: typer.Context) -> None:
    """Read the last 50 audit entries on each host."""
    s = await session(ctx)
    for node in s.nodes:
        print(
            node.name,
            (await node.run("tail", "-n", "50", f".kamal/{s.service}-audit.log")),
            sep="\n",
        )


@builder.command("create")
@builder.command("remove")
@builder.command("details")
@_async_cli
async def builder_admin(ctx: typer.Context) -> None:
    """Inspect or change the selected Buildx builder."""
    obj = build.Build(await session(ctx, connect=False))
    match ctx.info_name:
        case "create":
            await obj.create()
        case "remove":
            await obj.remove()
        case _:
            await obj.details()


@builder.command("pull")
@_async_cli
async def pull(ctx: typer.Context) -> None:
    """Pull and verify the selected image on each application host."""
    await build.pull(await session(ctx, connect=False))


@builder.command("dev", help="Build the working tree with dirty tags and local output.")
@builder.command("push", help="Build and publish both image tags.")
@builder.command("deliver", help="Push the build and pull it on the application hosts.")
@_async_cli
async def push(ctx: typer.Context, no_cache: NoCache = False, output: str | None = None) -> None:
    """Build version and latest tags and export to the requested destination."""
    s = await session(ctx, connect=False)
    dev = ctx.info_name == "dev"
    await build.Build(s).push(
        output=output or ("docker" if dev else "registry"), dev=dev, no_cache=no_cache
    )
    if ctx.info_name == "deliver":
        await build.pull(s)


@registry.command("setup")
@registry.command("login")
@registry.command("logout")
@registry.command("remove")
@_async_cli
async def registry_action(
    ctx: typer.Context,
    skip_local: Annotated[bool, typer.Option("--skip-local", "-L")] = False,
    skip_remote: Annotated[bool, typer.Option("--skip-remote", "-R")] = False,
) -> None:
    """Setup and remove also manage the local registry container."""
    s = await session(ctx, connect=False)
    if s.config.registry.local_port and ctx.info_name in ("login", "logout"):
        raise ValueError("Use setup or remove with a local registry")
    with s.output.step(f"Registry {ctx.info_name}", s.config.registry.server or "Docker Hub"):
        await build.registry(
            s,
            remove=ctx.info_name in ("logout", "remove"),
            local=not skip_local,
            remote=not skip_remote,
        )


@server.command()
@_async_cli
async def bootstrap(ctx: typer.Context) -> None:
    """Check Docker or install it on a root SSH target."""
    s = await session(ctx)
    async with s.locked("bootstrap"):
        await deploy.bootstrap(s)


@server.command("exec")
@_async_cli
async def server_exec(ctx: typer.Context, cmd: list[str], interactive: Interactive = False) -> None:
    """Execute a shell command on selected servers."""
    s = await session(ctx)
    for node in s.nodes:
        await node.run(
            "sh",
            "-c",
            cmd[0] if len(cmd) == 1 else shlex.join(cmd),
            stream=True,
            interactive=interactive,
        )
        if interactive:
            break


@lock.command()
@_async_cli
async def acquire(
    ctx: typer.Context, message: Annotated[str, typer.Option("--message", "-m")]
) -> None:
    """Manually hold the service lock until release."""
    s = await session(ctx)
    with s.output.step("Acquire lock", s.config.primary):
        await s.acquire(message)


@lock.command()
@_async_cli
async def release(ctx: typer.Context) -> None:
    """Manually release the deployment lock."""
    s = await session(ctx)
    with s.output.step("Release lock", s.config.primary):
        await s.release()


@lock.command()
@_async_cli
async def status(ctx: typer.Context) -> None:
    """Read the lock holder, version and message."""
    s = await session(ctx)
    details = await s.node(s.config.primary).run(
        "sh", "-ec", 'if test -f "$1"; then cat "$1"; fi', "status", s.lock_path + "/details"
    )
    print(base64.b64decode(details).decode() if details else "No deployment lock")


@prune.command("all")
@prune.command("images")
@prune.command("containers")
@_async_cli
async def collect(
    ctx: typer.Context, retain: Annotated[int | None, typer.Option(min=1)] = None
) -> None:
    """Collect unused service images or retain the latest N stopped containers."""
    s = await session(ctx)
    async with s.locked("prune"):
        await deploy.prune(s, cast(Literal["images", "containers", "all"], ctx.info_name), retain)


@cli.command()
@_async_cli
async def details(ctx: typer.Context) -> None:
    """Show the proxy, application and accessory containers."""
    s = await session(ctx)
    await proxy.proxy_action(s, "details")
    for item in apps(s):
        print(await item.node.docker("ps", *item.selector))
    await accessory_action(s, "details", "all")


@app.command("boot")
@app.command("start")
@app.command("stop")
@app.command("restart")
@app.command("live")
@_async_cli
async def app_change(ctx: typer.Context) -> None:
    """Change the selected roles on the selected servers."""
    s = await session(ctx)
    action = cast(deploy.AppAction, ctx.info_name)
    async with s.locked(action):
        await deploy.app_action(s, action)


@app.command()
@_async_cli
async def maintenance(
    ctx: typer.Context,
    message: str | None = None,
    drain_timeout: Annotated[int | None, typer.Option(min=0)] = None,
) -> None:
    """Drain requests and optionally display a maintenance message."""
    s = await session(ctx)
    async with s.locked("maintenance"):
        await deploy.app_action(s, "maintenance", timeout=drain_timeout, message=message)


@app.command("remove")
@_async_cli
async def remove_app(ctx: typer.Context, confirmed: Confirmed = False) -> None:
    """Stop and remove the application."""
    s = await session(ctx, connect=False)
    confirm(s, confirmed, f"Remove app {s.service}?")
    async with s.locked("remove app"):
        await deploy.app_action(s, "remove")


@app.command("remove-container")
@_async_cli
async def remove_container(ctx: typer.Context, version: str, confirmed: Confirmed = False) -> None:
    """Remove one stopped version."""
    s = await session(ctx, connect=False)
    s.version = version
    confirm(s, confirmed, f"Remove stopped version {version}?")
    async with s.locked("remove container"):
        for item in apps(s):
            if container := (await item.node.container_id(item.name)):
                await item.node.docker("container", "rm", container)


@app.command("details")
@app.command("containers")
@app.command("version")
@app.command("images")
@_async_cli
async def app_info(ctx: typer.Context) -> None:
    """Show the matching application resources."""
    s = await session(ctx)
    if ctx.info_name == "images":
        for node in s.app_nodes:
            print(await node.docker("image", "ls", s.repository))
        return
    for item in apps(s):
        if ctx.info_name == "version":
            print(item.node.name, item.key, (await item.current()).removeprefix(item.prefix + "-"))
        elif ctx.info_name == "containers":
            print(await item.node.docker("container", "ls", "--all", *item.selector))
        else:
            print(await item.node.docker("ps", *item.selector))


@app.command("stale-containers")
@_async_cli
async def stale(
    ctx: typer.Context, stop: Annotated[bool, typer.Option("--stop", "-s")] = False
) -> None:
    """List or stop running versions that no longer receive traffic."""
    s = await session(ctx)
    async with s.locked("stop stale") if stop else nullcontext():
        for item in apps(s):
            await item.stale(stop)


@app.command("exec")
@_async_cli
async def app_exec(
    ctx: typer.Context,
    cmd: list[str],
    reuse: bool = False,
    interactive: Interactive = False,
    detach: bool = False,
    env: Annotated[list[str] | None, typer.Option("--env", "-e")] = None,
) -> None:
    """Execute in a new container or reuse the running one. Use -- before command flags."""
    s = await session(ctx)
    values = dict(pair.split("=", 1) for pair in env or [])
    for item in apps(s):
        await execute(
            s,
            item.node,
            item.key,
            item.role,
            (await item.selected()) if reuse else item.prefix,
            shlex.split(cmd[0]) if len(cmd) == 1 else cmd,
            reuse=reuse,
            interactive=interactive,
            detach=detach,
            env=values,
        )
        if interactive:
            break


@app.command("logs")
@_async_cli
async def app_logs(
    ctx: typer.Context,
    follow: Follow = False,
    since: Since = None,
    lines: Lines = None,
    skip_timestamps: NoTimes = False,
    grep: Grep = None,
    container_id: str | None = None,
) -> None:
    """Read application logs."""
    for item in apps(await session(ctx)):
        await logs(
            item.node,
            container_id or (await item.selected()),
            follow,
            since,
            lines,
            not skip_timestamps,
            grep,
        )
        if follow:
            break


@accessory.command("boot")
@accessory.command("restart")
@accessory.command("start")
@accessory.command("stop")
@accessory.command("upload")
@accessory.command("directories")
@accessory.command("pull-image")
@accessory.command("details")
@_async_cli
async def accessory_manage(ctx: typer.Context, name: str) -> None:
    """Select an accessory by name, or use all."""
    s = await session(ctx)
    action = cast(AccessoryAction, ctx.info_name)
    async with s.locked(f"accessory {action}") if action != "details" else nullcontext():
        await accessory_action(s, action, name)


@accessory.command("remove")
@accessory.command("reboot")
@accessory.command("upgrade")
@_async_cli
async def accessory_replace(ctx: typer.Context, name: str, confirmed: Confirmed = False) -> None:
    """Recreate accessories or permanently remove them and their service directories."""
    s = await session(ctx, connect=False)
    action = cast(AccessoryAction, ctx.info_name)
    confirm(
        s,
        confirmed,
        f"Delete {name} accessory containers and data?"
        if action == "remove"
        else f"Restart {name} with a fresh container?",
    )
    async with s.locked(f"accessory {action}"):
        await accessory_action(s, action, name)


@accessory.command("exec")
@_async_cli
async def accessory_exec(
    ctx: typer.Context,
    name: str,
    cmd: list[str],
    reuse: bool = False,
    interactive: Interactive = False,
) -> None:
    """Execute a command in the accessory image or running container."""
    s = await session(ctx)
    for node, key, item in s.accessories(name):
        await execute(
            s,
            node,
            key,
            item,
            item.service or f"{s.config.service}-{key}",
            shlex.split(cmd[0]) if len(cmd) == 1 else cmd,
            reuse=reuse,
            interactive=interactive,
            detach=False,
            env={},
        )
        if interactive:
            break


@accessory.command("logs")
@_async_cli
async def accessory_logs(
    ctx: typer.Context,
    name: str,
    follow: Follow = False,
    since: Since = None,
    lines: Lines = None,
    skip_timestamps: NoTimes = False,
    grep: Grep = None,
) -> None:
    """Read accessory logs."""
    s = await session(ctx)
    for node, key, item in s.accessories(name):
        await logs(
            node,
            item.service or f"{s.config.service}-{key}",
            follow,
            since,
            lines,
            not skip_timestamps,
            grep,
        )
        if follow:
            break


@router.command("logs")
@_async_cli
async def proxy_logs(
    ctx: typer.Context,
    follow: Follow = False,
    since: Since = None,
    lines: Lines = None,
    skip_timestamps: NoTimes = False,
    grep: Grep = None,
) -> None:
    """Read kamal-proxy logs."""
    for node, _ in proxy.routed(await session(ctx)):
        await logs(node, proxy.PROXY, follow, since, lines, not skip_timestamps, grep)
        if follow:
            break


@router.command("details")
@router.command("boot")
@router.command("start")
@router.command("stop")
@router.command("restart")
@_async_cli
async def proxy_manage(ctx: typer.Context) -> None:
    """Manage the shared proxy on selected hosts."""
    s = await session(ctx)
    action = cast(proxy.ProxyAction, ctx.info_name)
    async with s.locked(f"proxy {action}") if action != "details" else nullcontext():
        await proxy.proxy_action(s, action)


@router.command("reboot")
@router.command("remove")
@_async_cli
async def proxy_replace(
    ctx: typer.Context, confirmed: Confirmed = False, force: bool = False
) -> None:
    """Recreate or remove the shared proxy. Force allows removal with installed apps."""
    s = await session(ctx, connect=False)
    action = cast(proxy.ProxyAction, ctx.info_name)
    confirm(s, confirmed, f"{action.title()} the shared proxy and interrupt traffic?")
    async with s.locked(f"proxy {action}"):
        await proxy.proxy_action(s, action, force)


@router.command("boot-config")
@_async_cli
async def proxy_config(
    ctx: typer.Context,
    action: Literal["get", "set", "reset"],
    http_port: int = 80,
    https_port: int = 443,
    publish: bool = True,
    image_version: str = "v0.9.2",
    repository: str = "basecamp/kamal-proxy",
    debug: bool = False,
    publish_host_ip: list[str] | None = None,
    metrics_port: int | None = None,
    log_max_size: str = "10m",
) -> None:
    """Inspect or update legacy proxy files. The proxy.run section takes precedence."""
    s = await session(ctx)
    cfg = ProxyRun(
        http_port=http_port,
        https_port=https_port,
        publish=publish,
        version=image_version,
        repository=repository,
        debug=debug,
        bind_ips=publish_host_ip or [],
        metrics_port=metrics_port,
        log_max_size=log_max_size,
    )
    async with s.locked("proxy config") if action != "get" else nullcontext():
        for node, _ in proxy.routed(s):
            result = await proxy.boot_files(node, action, cfg if action == "set" else None)
            if action == "get":
                print(node.name, shlex.join(result))


@secret.command("print")
def show_secrets(ctx: typer.Context) -> None:
    """Print unmasked file secrets to stdout."""
    o: Settings = ctx.obj
    path = load(o.path, o.destination).secrets_path if o.path.exists() else Path(".kamal/secrets")
    if not o.dry:
        for key, value in read_secrets(path, o.destination).items():
            print(f"{key}={value}")


@secret.command("extract")
def extract(
    ctx: typer.Context, name: str, data: Annotated[str | None, typer.Argument()] = None
) -> None:
    """Read a secret from JSON passed on stdin or as an argument."""
    if ctx.obj.dry:
        return
    values = TypeAdapter(dict[str, str]).validate_json(data or sys.stdin.read())
    for key, value in values.items():
        if key == name or key.endswith("/" + name):
            print(values.get(name, value))
            return
    raise ValueError(f"No such secret {name}")


@secret.command("fetch")
@_async_cli
async def fetch(
    ctx: typer.Context,
    keys: list[str],
    adapter: Annotated[
        VaultAdapter,
        typer.Option("--adapter", "-a"),
    ],
    account: str | None = None,
    source: Annotated[str, typer.Option("--from")] = "",
) -> None:
    """Read named values from the environment or authenticated vault CLIs."""

    if not ctx.obj.dry:
        print(json.dumps(await fetch_values(keys, adapter, account, source)))


def main() -> None:
    """Run the CLI with validation errors that omit raw input values."""
    load_dotenv(Path(".env"))
    try:
        cli()
    except (yaml.YAMLError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            for issue in exc.errors(include_input=False, include_url=False):
                error(" ".join(filter(None, [".".join(map(str, issue["loc"])), issue["msg"]])))
        else:
            mark = getattr(exc, "problem_mark", None)
            error(f"Invalid YAML near line {mark.line + 1}" if mark else "Invalid YAML")
        raise SystemExit(2) from None
    except (Failure, ValueError, OSError, KeyError, ClientNotFoundError, re.error) as exc:
        error(str(exc))
        for note in getattr(exc, "__notes__", ()):
            error(note, "Note")
        raise SystemExit(1) from None
