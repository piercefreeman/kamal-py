# kamal-py

A native Python 3.14+ port of the Docker workflows in [Ruby Kamal 2.12.0](https://github.com/basecamp/kamal/tree/e3ec7b625399c1262865d5c63fd0be671eb6904e). The [command map](https://github.com/piercefreeman/kamal-py/blob/main/docs/docker-commands.md) traces 98 Docker call sites to the pinned source. The installed package runs independently of Ruby and the reference checkout.

## Install

Install the CLI from PyPI with [uv](https://docs.astral.sh/uv/). For a single invocation, use `uvx kamal-py --help`.

```sh
uv tool install kamal-py
kamal-py --help
```

## Try it locally

From a checkout of the repository, run these commands to preview a deployment without a Docker daemon or server.

```sh
uv sync --locked
uv run kamal-py --help
uv run kamal-py --dry-run -c src/kamal_py/starter.yml --version demo setup
uv run kamal-py docs proxy
```

Put global flags before the command. The preview prints local and remote commands to stderr, omits stdin and masks registry credentials, environment values and build arguments. It assumes missing builders and proxies will be created. Runtime lookups use placeholders. Commands depending on actual server output, such as deleting individual expired images, appear only during a live run.

## Use in an application

After installation, run these commands in the application repository. The CLI is named `kamal-py` so it can coexist with the Ruby executable.

```sh
kamal-py init
kamal-py config
kamal-py --dry-run --version test deploy
```

Edit [the starter](https://github.com/piercefreeman/kamal-py/blob/main/src/kamal_py/starter.yml) in `config/deploy.yml` to set the image, SSH host, proxy domain, container port and health path. The sample uses a localhost registry with reverse SSH forwarding. For a remote registry use a server name, username and secret reference.

```yaml
registry:
  server: ghcr.io
  username: example
  password: [KAMAL_REGISTRY_PASSWORD]
env:
  clear:
    LOG_LEVEL: info
  secret: [DATABASE_URL]
```

Provide the values in the environment or in `.kamal/secrets`. Keep secret files out of Git and the Docker build context. A destination such as `-d staging` deep-merges `config/deploy.staging.yml` over the base file and selects `.kamal/secrets.staging`. The shared `.kamal/secrets-common` loads first. A local `.env` supplies defaults without overriding exported variables. A file entry can refer to an exported variable with `KEY=$KEY`. Registry passwords go to Docker on stdin. The remote role and accessory env files use mode 0600. Docker env files preserve literal tabs and backslashes. Multiline secrets require a mounted file. The `secrets print`, `fetch` and `extract` commands deliberately emit secret values.

### Live commands

These change the selected servers. Use a staging deployment first. The local client needs Docker with Buildx, Git and OpenSSH. Targets need a Linux shell, Docker access and permission to write under the SSH user's home. The default SSH user is root. Setup can run Docker's installation script if Docker is missing on a root target. A non-root target needs Docker access already configured.

```sh
kamal-py setup
kamal-py deploy
kamal-py --version release-42 deploy --skip-push
kamal-py -r web -p app exec --reuse -- sh -c 'echo "$KAMAL_VERSION"'
kamal-py app logs -f --lines 50
kamal-py app containers
kamal-py rollback release-41
```

With no explicit build context, a Git project builds a fresh checkout of HEAD. Use `builder.context: .` for working-tree builds or `build dev` for local dirty tags. The image carries a service label that is verified after pulling. A deployment locks the primary server, starts the proxy as needed and boots the primary role first. Each new proxy target must be accepted before its predecessor stops. Workers use Docker health or a second running-state check after the readiness delay. A later failure can leave earlier targets on the new release. Rollback checks for retained containers on all selected targets before changing any of them.

`prune containers` retains five stopped containers by default. `remove` and `accessory remove` can delete service data. Review host selection, mounts and shared services before confirming. Treat deployment configs, executable hooks, Docker options and commands as trusted code.

## Python API

```python
import asyncio
from pathlib import Path

from kamal_py import Config, Session, load
from kamal_py.deploy import deploy

config: Config = load(Path("src/kamal_py/starter.yml"))
session = Session(config, version="demo", dry=True, roles="web")
asyncio.run(deploy(session, "deploy", skip_push=True))
```

The typed Typer CLI calls the same code. Pydantic dataclasses validate configuration, options and deployment state. Python on Whales builds local Buildx commands. Server-side operations use typed Python functions and individually quoted arguments over OpenSSH so file paths, registry sessions and Docker commands all refer to the same remote machine.

## Compatibility

The nine command groups are `app`, `accessory`, `build`, `proxy`, `registry`, `server`, `prune`, `lock` and `secrets`. Use `--help` on each. Use `--` before arguments belonging to the executed program.

* The YAML reader supports anchors, tagged hosts, destination overrides and simple `<%= ENV["KEY"] %>` lookups. Render arbitrary ERB and dynamic accessory files before use. Dotenv shell substitutions are rejected.
* Vault helpers use already authenticated vendor CLIs for named lookups. They do not perform interactive sign-in. Use `--adapter env` for local variables.
* OpenSSH handles authentication. Ruby-specific SSHKit pooling, inline private key data, Bundler setup, Ruby output plugins and OpenTelemetry export are outside this port. Unsupported config keys fail validation.
* Log filters use Python regular expressions. CLI output and some options differ from Thor. Boot batches respect limits and wait intervals. Roles run sequentially unless `boot.parallel_roles` is enabled. SSH and vault processes run asynchronously. A separate process isolates the synchronous Buildx client, build secrets and checkout.

## Development

```sh
make lint
make test
uv build
```

Tests use temporary directories, fake SSH and Docker executables, and the real CLI. The source-map test and upstream starter test use the optional ignored checkout at `reference/kamal`. To reproduce it in another working copy, run the following commands.

```sh
git clone https://github.com/basecamp/kamal.git reference/kamal
git -C reference/kamal checkout --detach e3ec7b625399c1262865d5c63fd0be671eb6904e
```

## Releases

Push a version tag such as `v0.1.1` on the commit to release. [GitHub Actions](https://github.com/piercefreeman/kamal-py/actions/workflows/test.yml) tests the commit, sets the package version from the tag in CI, builds a universal wheel and source archive, and checks the installed CLI. Only the release job can publish to [PyPI](https://pypi.org/project/kamal-py/) through the `pypi` environment using Trusted Publishing.

The [MIT license](https://github.com/piercefreeman/kamal-py/blob/main/LICENSE) includes the upstream copyright notice.
