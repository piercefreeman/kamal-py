import asyncio
import os
import re
import secrets
import stat
from dataclasses import field
from functools import cached_property
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from dotenv import load_dotenv
from dotenv.parser import parse_stream
from jinja2 import StrictUndefined, TemplateError, Undefined, nodes
from jinja2.sandbox import ImmutableSandboxedEnvironment
from pydantic import ConfigDict, Field, NonNegativeInt, PositiveInt, SecretStr, TypeAdapter
from pydantic.dataclasses import dataclass

from kamal_py.adapters import onepassword

STRICT = ConfigDict(extra="forbid", hide_input_in_errors=True)
type Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$")]
type Host = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:][a-zA-Z0-9_.:-]*$")]
type Port = Annotated[int, Field(ge=1, le=65535)]
type Key = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
type Scalar = str | int | float | bool
type Options = dict[
    Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")], Scalar | list[Scalar]
]
type Ref = Annotated[list[Key], Field(min_length=1, max_length=1)]
type Raw = dict[str, Any]
type SecretKey = Annotated[str, Field(pattern=r"^[A-Za-z_]\w*(?::[A-Za-z_]\w*)?$", min_length=1)]


def strings(value: str | list[str]) -> list[str]:
    """Normalize one or many strings without splitting a single string."""
    return [value] if isinstance(value, str) else value


def scalar(value: Scalar) -> str:
    """Format a Docker flag value using lowercase booleans."""
    return str(value).lower() if isinstance(value, bool) else str(value)


def merge(base: Raw, patch: Raw) -> Raw:
    """Recursively merge mappings and replace arrays and scalar values."""
    result = base.copy()
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            value = merge(result[key], value)
        result[key] = value
    return result


@dataclass(config=STRICT)
class Env:
    clear: dict[Key, Scalar] = field(default_factory=dict)
    secret: list[SecretKey] = field(default_factory=list)
    tags: dict[Name, Env] = field(default_factory=dict)

    def combine(self, *others: Env) -> Env:
        """Apply environment layers in order, retaining each secret reference once."""
        clear = self.clear.copy()
        keys = list(self.secret)
        for other in others:
            clear.update(other.clear)
            keys.extend(other.secret)
        return Env(clear=clear, secret=list(dict.fromkeys(keys)))


@dataclass(config=STRICT)
class Registry:
    server: Annotated[str, Field(pattern=r"^[\w.][\w.:-]*(/[\w.-]+)*$")] | None = None
    username: str | Ref | None = None
    password: SecretStr | Ref | None = None

    @property
    def local_port(self) -> int | None:
        """Return the registry port to forward for localhost registries."""
        if self.server and self.server.startswith("localhost:"):
            return TypeAdapter(Port).validate_python(self.server.split(":", 1)[1])
        return None

    def repository(self, name: str) -> str:
        """Prefix the image name with the configured registry, if any."""
        return f"{self.server}/{name}" if self.server else name


@dataclass(config=STRICT)
class SSH:
    user: Name = "root"
    port: Port = 22
    keys: list[Path] = field(default_factory=list)
    keys_only: bool = False
    config: bool | str | list[str] = True
    proxy: str | None = None
    proxy_command: str | None = None
    forward_agent: bool = False
    keepalive: bool = True
    keepalive_interval: PositiveInt = 30
    log_level: str = "error"


@dataclass(config=STRICT)
class Cache:
    type: Literal["registry", "gha"]
    image: str | None = None
    options: str = ""


@dataclass(config=STRICT)
class Pack:
    builder: str
    buildpacks: list[str] = field(default_factory=list)


@dataclass(config=STRICT)
class Builder:
    arch: Name | list[Name] | None = None
    driver: str = "docker-container"
    local: bool = True
    remote: str | None = None
    dockerfile: str = "Dockerfile"
    context: str | None = None
    args: dict[Key, Scalar] = field(default_factory=dict)
    secrets: list[Key] = field(default_factory=list)
    target: str | None = None
    cache: Cache | None = None
    pack: Pack | None = None
    ssh: str | None = None
    provenance: bool | str | None = None
    sbom: bool | str | None = None

    @property
    def arches(self) -> list[str]:
        """Default to amd64 and arm64, or the host architecture for Docker's driver."""
        if self.arch is not None:
            return strings(self.arch)
        return [] if self.driver == "docker" else ["amd64", "arm64"]

    def __post_init__(self) -> None:
        if self.pack and not self.arches:
            raise ValueError("Pack requires an architecture")
        if not self.local and not self.remote:
            raise ValueError("builder.local=false requires builder.remote")
        if self.driver == "docker" and (self.remote or self.cache or len(self.arches) > 1):
            raise ValueError("The docker driver requires local, single-platform, uncached builds")
        if not re.fullmatch(r"[\w-]+|cloud [\w.-]+/[\w.-]+", self.driver):
            raise ValueError("Invalid builder driver")


@dataclass(config=STRICT)
class Logging:
    driver: str | None = None
    options: dict[str, Scalar] = field(default_factory=dict)


@dataclass(config=STRICT)
class ProxyRun:
    version: Name = "v0.9.2"
    repository: str = "basecamp/kamal-proxy"
    registry: str | None = None
    http_port: Port = 80
    https_port: Port = 443
    metrics_port: Port | None = None
    bind_ips: list[str] = field(default_factory=list)
    publish: bool = True
    debug: bool = False
    log_max_size: str | None = "10m"
    options: Options = field(default_factory=dict)

    def __post_init__(self) -> None:
        for ip in self.bind_ips:
            ip_address(ip.strip("[]"))


@dataclass(config=STRICT)
class Certificate:
    certificate_pem: Key
    private_key_pem: Key


@dataclass(config=STRICT)
class Healthcheck:
    path: str | None = None
    interval: PositiveInt | None = None
    timeout: PositiveInt | None = None


@dataclass(config=STRICT)
class Buffering:
    requests: bool = True
    responses: bool = True
    memory: NonNegativeInt | None = None
    max_request_body: NonNegativeInt | None = None
    max_response_body: NonNegativeInt | None = None


@dataclass(config=STRICT)
class Headers:
    request_headers: list[str] = field(
        default_factory=lambda: ["Cache-Control", "Last-Modified", "User-Agent"]
    )
    response_headers: list[str] = field(default_factory=list)


@dataclass(config=STRICT)
class Proxy:
    host: str = ""
    hosts: list[str] = field(default_factory=list)
    app_port: Port = 80
    ssl: bool | Certificate = False
    ssl_redirect: bool | None = None
    forward_headers: bool | None = None
    path_prefix: str = ""
    path_prefixes: list[str] = field(default_factory=list)
    strip_path_prefix: bool | None = None
    response_timeout: PositiveInt | None = None
    healthcheck: Healthcheck = field(default_factory=Healthcheck)
    buffering: Buffering = field(default_factory=Buffering)
    logging: Headers = field(default_factory=Headers)
    run: ProxyRun | None = None


@dataclass(config=STRICT)
class Role:
    hosts: list[Host | dict[Host, Name | list[Name]]]
    cmd: str | list[str] | None = None
    env: Env = field(default_factory=Env)
    logging: Logging = field(default_factory=Logging)
    options: Options = field(default_factory=dict)
    labels: dict[str, Scalar] = field(default_factory=dict)
    proxy: Proxy | None = None
    asset_path: str | None = None
    stop_timeout: NonNegativeInt | None = None

    @property
    def tagged(self) -> dict[str, list[str]]:
        """Map each host to its tags, including an empty list for untagged hosts."""
        hosts: dict[str, list[str]] = {}
        for item in self.hosts:
            if isinstance(item, str):
                hosts[item] = []
            else:
                hosts.update({host: strings(tags) for host, tags in item.items()})
        return hosts


@dataclass(config=STRICT)
class Mount:
    local: str
    remote: str
    options: str = ""
    mode: Annotated[str, Field(pattern=r"^[0-7]{3,4}$")] | None = None
    owner: str | None = None

    def __post_init__(self) -> None:
        if (
            not self.remote.startswith("/")
            or ".." in Path(self.remote).parts
            or ".." in Path(self.local).parts
        ):
            raise ValueError("Mounts need an absolute remote path and cannot traverse parents")


type Image = Annotated[str, Field(pattern=r"^[\w][\w./:@-]*$")]


@dataclass(config=STRICT)
class Accessory:
    image: Image
    service: Name | None = None
    host: Host | None = None
    hosts: list[Host] = field(default_factory=list)
    role: Name | None = None
    roles: list[Name] = field(default_factory=list)
    tag: Name | None = None
    tags: list[Name] = field(default_factory=list)
    port: str | None = None
    network: str = "kamal"
    cmd: str | list[str] | None = None
    env: Env = field(default_factory=Env)
    volumes: list[str] = field(default_factory=list)
    files: list[Mount] = field(default_factory=list)
    directories: list[Mount] = field(default_factory=list)
    labels: dict[str, Scalar] = field(default_factory=dict)
    options: Options = field(default_factory=dict)
    proxy: Proxy | None = None
    registry: Registry = field(default_factory=Registry)

    def __post_init__(self) -> None:
        publish = self.options.get("publish", [])
        ports = publish if isinstance(publish, list) else [publish]
        for value in ([self.port] if self.port else []) + ports:
            match = re.fullmatch(r"(\[.+?\]|[^:]+):[^:]*:[^:]+", str(value))
            if not match:
                raise ValueError(
                    "Accessory ports require an explicit bind address, e.g. 127.0.0.1:6379:6379"
                )
            ip_address(match[1].strip("[]"))
        if (
            "p" in self.options
            or self.options.get("publish-all")
            or self.options.get("publish_all")
        ):
            raise ValueError("Use publish with an explicit bind address")


@dataclass(config=STRICT)
class Boot:
    limit: PositiveInt | Annotated[str, Field(pattern=r"^(100|[1-9]\d?)%$")] | None = None
    wait: NonNegativeInt = 0
    parallel_roles: bool = False


@dataclass(config=STRICT)
class Config:
    service: Name
    image: Image
    servers: dict[Name, Role]
    registry: Registry = field(default_factory=Registry)
    primary_role: Name = "web"
    allow_empty_roles: bool = False
    require_destination: bool = False
    minimum_version: Annotated[str, Field(pattern=r"^\d+\.\d+(?:\.\d+)?$")] | None = None
    ssh: SSH = field(default_factory=SSH)
    builder: Builder = field(default_factory=Builder)
    env: Env = field(default_factory=Env)
    accessories: dict[Name, Accessory] = field(default_factory=dict)
    labels: dict[str, Scalar] = field(default_factory=dict)
    volumes: list[str] = field(default_factory=list)
    logging: Logging = field(default_factory=Logging)
    aliases: dict[str, str] = field(default_factory=dict)
    boot: Boot = field(default_factory=Boot)
    readiness_delay: NonNegativeInt = 7
    deploy_timeout: PositiveInt = 30
    drain_timeout: NonNegativeInt = 30
    stop_timeout: NonNegativeInt | None = None
    retain_containers: PositiveInt = 5
    error_pages_path: Path | None = None
    hooks_path: Path = Path(".kamal/hooks")
    secrets_path: Path = Path(".kamal/secrets")

    @property
    def primary(self) -> str:
        """Select the first host of the primary role for deployment locks."""
        return next(iter(self.servers[self.primary_role].tagged))

    def accessory_hosts(self, item: Accessory) -> list[str]:
        """Resolve an accessory's explicit, role and tag selectors to unique hosts."""
        roles = [item.role] if item.role else item.roles
        tags = [item.tag] if item.tag else item.tags
        hosts = [item.host] if item.host else item.hosts.copy()
        for name in roles:
            if name not in self.servers:
                raise ValueError(f"Unknown accessory role {name}")
            hosts.extend(self.servers[name].tagged)
        for role in self.servers.values():
            hosts.extend(h for h, labels in role.tagged.items() if set(tags).intersection(labels))
        if not hosts:
            raise ValueError("An accessory must select at least one host")
        return list(dict.fromkeys(hosts))

    def __post_init__(self) -> None:
        if self.minimum_version and tuple(map(int, self.minimum_version.split("."))) > (2, 12, 0):
            raise ValueError("This config requires a newer Kamal reference than 2.12.0")
        if self.primary_role not in self.servers or not self.servers[self.primary_role].tagged:
            raise ValueError(f"Missing primary role or hosts for {self.primary_role}")
        if (
            self.registry.local_port
            and self.builder.remote
            and not self.builder.remote.startswith("ssh://")
        ):
            raise ValueError("A local registry requires an SSH remote builder")
        runs: dict[str, ProxyRun] = {}
        domains: set[str] = set()
        for item in [*self.servers.values(), *self.accessories.values()]:
            hosts = list(item.tagged) if isinstance(item, Role) else self.accessory_hosts(item)
            if not hosts and not self.allow_empty_roles:
                raise ValueError("Empty role")
            if proxy := item.proxy:
                if proxy.ssl is True and (len(hosts) > 1 or not (proxy.host or proxy.hosts)):
                    raise ValueError("Automatic TLS requires a domain and a single host")
                if proxy.ssl is True:
                    names = set(proxy.hosts or proxy.host.split(","))
                    if domains.intersection(names):
                        raise ValueError("Automatic TLS hosts must be unique")
                    domains.update(names)
                for host in hosts:
                    if proxy.run and runs.setdefault(host, proxy.run) != proxy.run:
                        raise ValueError(f"Conflicting proxy.run settings on {host}")


def mapping(data: object) -> Raw:
    """Require a mapping at a YAML object boundary."""
    if not isinstance(data, dict):
        raise ValueError("Expected a YAML mapping")
    return data


def normalize_env(data: Raw) -> Raw:
    """Expand direct variables and per-tag environments into the explicit shape."""
    if not {"clear", "secret", "tags"}.intersection(data):
        return {"clear": data}
    return {
        **data,
        "tags": {k: normalize_env(mapping(v)) for k, v in mapping(data.get("tags", {})).items()},
    }


def normalize(raw: Raw) -> Config:
    """Expand Kamal's shorthand for roles, environments, mounts and proxies."""
    data = {k: v for k, v in raw.items() if not str(k).startswith("x-")}
    primary = data.get("primary_role", "web")
    servers = data.get("servers")
    if isinstance(servers, list):
        servers = {primary: servers}
    proxy = data.pop("proxy", {})
    logging = mapping(data.get("logging", {}))
    assets = data.pop("asset_path", None)
    data["env"] = normalize_env(mapping(data.get("env", {})))
    data["servers"] = {}
    for name, spec in mapping(servers).items():
        role = {"hosts": spec} if isinstance(spec, list) else mapping(spec).copy()
        route = role.pop("proxy", name == primary and proxy is not False)
        if route is True or isinstance(route, dict):
            role["proxy"] = merge(mapping(proxy or {}), {} if route is True else route)
        elif route is not False:
            raise ValueError("Invalid role proxy")
        role.setdefault("asset_path", assets)
        role["logging"] = merge(logging, mapping(role.get("logging", {})))
        role["env"] = normalize_env(mapping(role.get("env", {})))
        data["servers"][name] = role
    accessories = {}
    for name, spec in mapping(data.get("accessories", {})).items():
        item = mapping(spec).copy()
        item["env"] = normalize_env(mapping(item.get("env", {})))
        for key in ("files", "directories"):
            if not isinstance(item.get(key, []), list):
                raise ValueError(f"accessories.{name}.{key} must be a list")
            item[key] = [
                dict(zip(("local", "remote", "options"), v.split(":", 2), strict=False))
                if isinstance(v, str)
                else v
                for v in item.get(key, [])
            ]
        accessories[name] = item
    data["accessories"] = accessories
    if str(mapping(data.get("registry", {})).get("server")).startswith("localhost:"):
        data.setdefault("image", data.get("service"))
    return TypeAdapter(Config).validate_python(data)


def _secret_paths(path: Path, destination: str) -> tuple[Path, Path]:
    if destination:
        TypeAdapter(Name).validate_python(destination)
    return Path(f"{path}-common"), Path(f"{path}.{destination}") if destination else path


def _private_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a regular file owned by you with mode 0600 (chmod 600)")
    return True


def read_yaml(path: Path, destination: str = "") -> Raw:
    """Render control flow first, then substitute scalar values after parsing YAML."""
    source = path.read_text()
    slots: dict[str, Scalar] = {}
    prefix = f"kamal_{secrets.token_hex(12)}_"

    def private_secrets(name: str) -> bool:
        common, selected = _secret_paths(Path(name), destination)
        if not _private_file(selected):
            return False
        _private_file(common)
        return True

    def placeholder(value: object) -> str:
        # A raw interpolated string could introduce YAML keys or change type.
        if isinstance(value, Undefined):
            return str(value)  # StrictUndefined raises here.
        if not isinstance(value, str | int | float | bool):
            raise ValueError("Template expressions must produce a scalar value")
        token = f"{prefix}{len(slots)}_"
        slots[token] = value
        return token

    if any(marker in source for marker in ("{{", "{%", "{#")):
        engine = ImmutableSandboxedEnvironment(
            undefined=StrictUndefined, finalize=placeholder, keep_trailing_newline=True
        )
        engine.globals.clear()
        try:
            tree = engine.parse(source)
            if any(
                tree.find_all((nodes.Macro, nodes.AssignBlock, nodes.FilterBlock, nodes.CallBlock))
            ):
                raise ValueError("Jinja macros and block captures are unsupported. Use set x = ...")
            source = engine.from_string(tree).render(
                env=dict(os.environ),
                destination=destination,
                project_root=str(Path.cwd()),
                private_secrets=private_secrets,
            )
        except (TemplateError, TypeError, ArithmeticError, LookupError) as exc:
            line = getattr(exc, "lineno", None)
            where = f"{path}:{line}" if line else str(path)
            raise ValueError(f"Invalid template in {where} ({type(exc).__name__})") from None

    pattern = re.compile(rf"""{prefix}\d+_|<%=\s*ENV\[['"](\w+)['"]\]\s*%>|<%""")

    def replace(match: re.Match[str]) -> str:
        if match[0] == "<%":
            raise ValueError("Unsupported ERB. Use Jinja conditionals or ENV lookups.")
        return os.environ[match[1]] if match[1] else scalar(slots[match[0]])

    def expand(value: object) -> object:
        if isinstance(value, dict):
            return {expand(k): expand(v) for k, v in value.items()}
        if isinstance(value, list):
            return [expand(v) for v in value]
        if isinstance(value, str):
            return slots[value] if value in slots else pattern.sub(replace, value)
        return value

    return mapping(expand(yaml.safe_load(source)))


def load_raw(path: Path, destination: str) -> Raw:
    """Merge the selected files before an alias can supply its own destination."""
    load_dotenv(Path(".env"))
    if destination:
        TypeAdapter(Name).validate_python(destination)
    raw = read_yaml(path, destination)
    if destination:
        raw = merge(raw, read_yaml(path.with_suffix(f".{destination}.yml"), destination))
    return raw


def load(path: Path = Path("config/deploy.yml"), destination: str = "") -> Config:
    """Validate the deployment after resolving the destination."""
    config = normalize(load_raw(path, destination))
    if config.require_destination and not destination:
        raise ValueError("This service requires --destination")
    return config


def _secret_entries(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    with path.open(encoding="utf-8") as stream:
        for entry in parse_stream(stream):
            if entry.error or (entry.key is not None and entry.value is None):
                raise ValueError(f"Expected KEY=value in {path} at line {entry.original.line}")
            if entry.key is not None and entry.value is not None:
                entries[entry.key] = entry.value
    return entries


class SecretFile:
    """Parse both dotenv layers once and share vault lookups across deployment tasks."""

    def __init__(self, path: Path, destination: str) -> None:
        self.source = path, destination
        self.failure: str | None = None
        self.entries: list[tuple[str, str | onepassword.Reference]] = []
        self.pending: dict[onepassword.Reference, str] = {}
        self.resolved: dict[onepassword.Reference, str] = {}
        self.lock = asyncio.Lock()
        for file in _secret_paths(path, destination):
            if file.is_file():
                for key, value in _secret_entries(file).items():
                    ref = onepassword.reference(value, key)
                    if ref:
                        self.pending.setdefault(ref, key)
                    self.entries.append((key, ref or value))

    async def resolve(self) -> None:
        """Read the vault once, even if multiple roles boot concurrently."""
        async with self.lock:
            if self.failure is not None:
                raise ValueError(self.failure)
            if self.pending:
                try:
                    self.resolved = await onepassword.read_many(self.pending)
                except ValueError as exc:
                    self.failure = str(exc)
                    raise
                self.pending.clear()

    @cached_property
    def values(self) -> dict[str, str]:
        """Interpolate earlier keys in file order, leaving vault responses literal."""
        if self.pending:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(self.resolve())
            else:
                raise ValueError("Call await session.prepare_secrets() before reading vault values")
        values: dict[str, str] = {}
        for key, value in self.entries:
            if isinstance(value, tuple):
                values[key] = self.resolved[value]
            else:
                values[key] = re.sub(
                    r"\$(?:\{(\w+)\}|(\w+))", lambda m: (os.environ | values)[m[1] or m[2]], value
                )
        return values


def read_secrets(path: Path, destination: str) -> dict[str, str]:
    """Read shared and destination-specific secrets without invoking a shell."""
    return SecretFile(path, destination).values
