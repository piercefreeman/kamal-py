"""Run the synchronous Python on Whales build in its own process."""

import sys
from collections.abc import Iterator

from pydantic import TypeAdapter
from pydantic.dataclasses import dataclass
from python_on_whales import DockerClient, DockerException

from kamal_py.config import Builder, scalar


def attestation(value: str | bool | None) -> dict[str, str] | bool | None:
    """Convert a Buildx boolean or comma-separated attestation configuration."""
    if isinstance(value, str):
        return dict(pair.split("=", 1) for pair in value.split(","))
    return value


@dataclass
class BuildRequest:
    settings: Builder
    name: str
    tags: list[str]
    output: str
    no_cache: bool
    service: str
    cache_image: str

    def preview(self) -> None:
        """Print the same Buildx options without executing Docker."""
        self._buildx(dry=True)

    def _buildx(self, *, dry: bool) -> None:
        b = self.settings
        source = dest = None
        if cache := b.cache:
            base = f"type={cache.type}"
            if cache.type == "registry":
                base += ",ref=" + self.cache_image
            opts = cache.options.split(",") if cache.options else []
            if dry and opts:
                opts = ["<redacted>"]
            source = ",".join(
                [
                    base,
                    *(
                        x
                        for x in opts
                        if cache.type == "gha"
                        and x.split("=")[0] in {"url", "url_v2", "token", "scope", "timeout"}
                    ),
                ]
            )
            dest = ",".join([base, *opts])
        client = DockerClient(
            client_call=["echo", "docker"] if dry else ["docker"], client_type="docker"
        )
        lines = client.buildx.build(
            b.context or ".",
            builder=self.name or None,
            tags=self.tags,
            file=b.dockerfile,
            output={"type": self.output},
            platforms=[f"linux/{a}" for a in b.arches] or None,
            labels={"service": self.service},
            build_args={k: "<redacted>" if dry else scalar(v) for k, v in b.args.items()},
            secrets=[f"id={k},env={k}" for k in b.secrets],
            ssh=b.ssh,
            target=b.target,
            cache=not self.no_cache,
            cache_from=source,
            cache_to=dest,
            provenance=attestation(b.provenance),
            sbom=attestation(b.sbom),
            stream_logs=True,
        )
        assert isinstance(lines, Iterator)
        try:
            for line in lines:
                print(line, end="", file=sys.stderr)
        except DockerException as exc:
            raise SystemExit("Buildx failed. See build log above.") from exc


if __name__ == "__main__":
    TypeAdapter(BuildRequest).validate_json(sys.stdin.buffer.read())._buildx(dry=False)
