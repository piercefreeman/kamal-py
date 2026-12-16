import re
import shlex
from typing import Literal

from kamal_py.build import login
from kamal_py.config import Certificate, Options, Proxy, ProxyRun, scalar
from kamal_py.runtime import Failure, Node, Session

PROXY = "kamal-proxy"
APPS = ".kamal/proxy/apps-config"
MOUNT = "/home/kamal-proxy/.apps-config"
CONFIG_VOLUME = "kamal-proxy-config:/home/kamal-proxy/.config/kamal-proxy"
BOOT_FILES = ("options", "image", "image_version", "run_command")


def options(values: Options) -> list[str]:
    """Render Docker options with repeated flags for list values."""
    return [
        f"--{key.replace('_', '-')}={scalar(item)}"
        for key, value in values.items()
        if key != "restart"
        for item in (value if isinstance(value, list) else [value])
    ]


def routed(s: Session) -> list[tuple[Node, ProxyRun | None]]:
    """Identify one proxy configuration per selected host."""
    hosts: dict[str, tuple[Node, ProxyRun | None]] = {}
    for node, _, item in [*s.apps, *s.accessories()]:
        if item.proxy and (item.proxy.run or node.name not in hosts):
            hosts[node.name] = node, item.proxy.run
    return list(hosts.values())


def boot_settings(run: ProxyRun) -> tuple[list[str], str, str, list[str]]:
    """Render proxy ports, volumes, image and process arguments."""
    args = options(run.options)
    if run.publish:
        for ip in run.bind_ips or [""]:
            prefix = f"[{ip.strip('[]')}]" if ":" in ip else ip
            if prefix:
                prefix += ":"
            args += [
                "--publish",
                f"{prefix}{run.http_port}:80",
                "--publish",
                f"{prefix}{run.https_port}:443",
            ]
    if run.log_max_size:
        args += ["--log-opt", f"max-size={run.log_max_size}"]
    cmd = ["kamal-proxy", "run"]
    if run.debug:
        cmd += ["--debug"]
    if run.metrics_port:
        args += ["--expose", str(run.metrics_port)]
        cmd += ["--metrics-port", str(run.metrics_port)]
    image = (run.registry + "/" if run.registry else "") + run.repository
    return args, image, run.version, cmd


async def boot_files(
    node: Node, action: Literal["get", "set", "reset"], cfg: ProxyRun | None = None
) -> list[str]:
    """Read or update the legacy proxy settings on one host."""
    flags, image, tag, cmd = boot_settings(cfg or ProxyRun())
    values = [shlex.join(flags), image, tag, shlex.join(cmd) if cfg else ""]
    for i, name in enumerate(BOOT_FILES):
        path = f".kamal/proxy/{name}"
        if action == "set":
            await node.upload(path, values[i].encode())
        elif action == "reset":
            await node.run("rm", "-f", path)
        else:
            result = await node.run(
                "sh",
                "-ec",
                'if test -f "$1"; then cat "$1"; else printf %s "$2"; fi',
                "read",
                path,
                values[i],
            )
            if not node.dry:
                values[i] = result
    return [*shlex.split(values[0]), f"{values[1]}:{values[2]}", *shlex.split(values[3])]


async def start_proxy(
    s: Session, node: Node, run: ProxyRun | None, *, reboot: bool = False
) -> None:
    """Start the existing proxy or create one with the configured settings."""
    await login(s, node, s.config.registry)
    await node.run("mkdir", "-p", APPS)
    if not reboot:
        current = await node.docker("inspect", PROXY, "--format", "{{.Config.Image}}", check=False)
        if current:
            match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", current.split(":")[-1])
            if match and tuple(map(int, match.groups())) < (0, 9, 2):
                raise Failure("Proxy is older than v0.9.2. Run proxy reboot.")
            await node.docker("container", "start", PROXY)
            return
    else:
        await node.docker("container", "stop", PROXY, check=False)
        await prune_proxy(node, image=False)
    if run:
        args, image, tag, cmd = boot_settings(run)
        tail = [*args, f"{image}:{tag}", *cmd]
    else:
        tail = await boot_files(node, "get")
    await node.docker(
        "run",
        "--name",
        PROXY,
        "--network",
        "kamal",
        "--detach",
        "--restart",
        "unless-stopped",
        "--volume",
        CONFIG_VOLUME,
        "--volume",
        f"{(await node.absolute(APPS))}:{MOUNT}",
        *tail,
    )


async def prune_proxy(node: Node, title: str = PROXY, *, image: bool = True) -> None:
    """Remove unused proxy resources scoped by the OCI image title."""
    label = f"label=org.opencontainers.image.title={title}"
    await node.docker("container", "prune", "--force", "--filter", label)
    if image:
        await node.docker("image", "prune", "--all", "--force", "--filter", label)


type ProxyAction = Literal[
    "boot", "reboot", "restart", "start", "stop", "upgrade", "details", "remove"
]


async def proxy_action(s: Session, action: ProxyAction, force: bool = False) -> None:
    """Manage the shared proxy, preserving installations used by other apps."""
    if action in ("boot", "upgrade"):
        for node in s.nodes:
            await node.network()
    for node, run in routed(s):
        if action == "details":
            print(await node.docker("ps", "--filter", f"name=^{PROXY}$"))
        elif action == "boot":
            await start_proxy(s, node, run)
        elif action in ("reboot", "upgrade"):
            await s.hook("pre-proxy-reboot", node.name)
            if action == "upgrade":
                await node.docker("container", "stop", "traefik", check=False)
                await prune_proxy(node, "Traefik")
            await start_proxy(s, node, run, reboot=True)
            await s.hook("post-proxy-reboot", node.name)
        elif action == "remove":
            if not force and (
                await node.run("sh", "-ec", "if test -d .kamal/apps; then ls -A .kamal/apps; fi")
            ):
                print(f"Keeping shared proxy on {node.name}. Applications are still installed.")
                continue
            if (await node.container_id(PROXY)) or node.dry:
                await node.docker("container", "stop", PROXY)
            await prune_proxy(node)
            await node.run("rm", "-rf", "--", ".kamal/proxy")
        elif action in ("start", "stop", "restart"):
            if action in ("stop", "restart"):
                await node.docker("container", "stop", PROXY)
            if action in ("start", "restart"):
                await node.docker("container", "start", PROXY)
        else:
            raise ValueError(f"Unknown proxy action {action}")


async def route(
    node: Node, action: Literal["deploy", "remove", "stop", "resume"], name: str, *args: str
) -> None:
    """Send a routing command through the running proxy container."""
    await node.docker("exec", PROXY, PROXY, action, name, *args)


async def deploy_route(
    s: Session, node: Node, proxy: Proxy, name: str, container: str, role: str
) -> None:
    """Configure a backend and wait for the proxy to accept the new target."""
    target = await node.endpoint(container)
    cfg = s.config
    health = proxy.healthcheck
    buf = proxy.buffering
    opts: Options = {
        "target": f"{target}:{proxy.app_port}",
        "host": list(proxy.hosts or list(filter(None, proxy.host.split(",")))),
        "deploy-timeout": f"{cfg.deploy_timeout}s",
        "drain-timeout": f"{cfg.drain_timeout}s",
        "buffer-requests": buf.requests,
        "buffer-responses": buf.responses,
        "log-request-header": list(proxy.logging.request_headers),
        "log-response-header": list(proxy.logging.response_headers),
        "path-prefix": list(
            proxy.path_prefixes or list(filter(None, proxy.path_prefix.split(",")))
        ),
    }
    if proxy.ssl:
        opts["tls"] = True
        if isinstance(proxy.ssl, Certificate):
            await s.prepare_secrets()
            for key, filename, secret in [
                ("certificate", "cert.pem", proxy.ssl.certificate_pem),
                ("private-key", "key.pem", proxy.ssl.private_key_pem),
            ]:
                path = f"{s.service}/tls/{role}/{filename}"
                await node.upload(f"{APPS}/{path}", s.secret(secret).encode(), "644")
                opts[f"tls-{key}-path"] = f"{MOUNT}/{path}"
    for key, duration in [
        ("health-check-interval", health.interval),
        ("health-check-timeout", health.timeout),
        ("target-timeout", proxy.response_timeout),
    ]:
        if duration is not None:
            opts[key] = f"{duration}s"
    for key, value in [
        ("health-check-path", health.path),
        ("strip-path-prefix", proxy.strip_path_prefix),
        ("forward-headers", proxy.forward_headers),
        ("tls-redirect", proxy.ssl_redirect),
        ("max-request-body", buf.max_request_body),
        ("max-response-body", buf.max_response_body),
        ("buffer-memory", buf.memory),
    ]:
        if value is not None:
            opts[key] = value
    if cfg.error_pages_path:
        opts["error-pages"] = f"{MOUNT}/{s.service}/error_pages/{s.version}"
    await route(node, "deploy", name, *options(opts))
