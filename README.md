# kamal-py

Deploy Docker containers from the command line or a typed Python API. `kamal-py` uses the system OpenSSH client, so it can connect directly to servers that require hybrid post-quantum key exchange when your local OpenSSH supports it.

This independent Python 3.14+ port covers the Docker workflows in [Ruby Kamal 2.12.0](https://github.com/basecamp/kamal/tree/e3ec7b625399c1262865d5c63fd0be671eb6904e). It runs without Ruby.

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

### Templates

Use Jinja directly in `config/deploy.yml` and destination overrides. For example, prefer a private local cache when it exists, otherwise use the standard `.kamal/secrets` file.

```yaml
{% if private_secrets(".data/production.env") %}
secrets_path: .data/production.env
{% endif %}

proxy:
  host: "{{ env.get('APP_DOMAIN', 'app.example.com') }}"
  app_port: {{ env.get("PORT", "3000") | int }}
```

`private_secrets` checks the file for the selected destination. With `-d qa`, the example checks `.data/production.env.qa`. If that file is missing, the example falls back to `.kamal/secrets.qa`. Leave the destination suffix off `secrets_path`.

The selected cache and any matching `-common` file must be regular files owned by you, with no group or public access. Use `chmod 600 .data/production.env`. Paths are relative to the working directory.

Templates receive `env` (including local `.env` defaults), `destination` (the `-d` value or an empty string) and `project_root` (the working directory). Both files render before merging.

Use `{% if %}` for sections and `{{ ... }}` for individual values. A missing variable fails unless you supply a default. Use `{% set name = expression %}` to reuse values. Macros and block captures are unsupported. Wrap literal Docker templates in `{% raw %}...{% endraw %}`.

Only run trusted deployment files. Use templates for nonsecret settings. Keep credentials in the secrets file so they stay out of rendered config and command output.

### 1Password

Sign in to the [1Password CLI](https://developer.1password.com/docs/cli/) or configure its service account environment. Put references in `.kamal/secrets` and list the variable names under `env.secret` or the appropriate registry or build setting.

```dotenv
KAMAL_REGISTRY_PASSWORD=op://Deploy/Registry/password
DB_USER=op://Deploy/Production DB/username
DB_PASSWORD=op://Deploy/Production DB/password
DATABASE_URL="postgresql://${DB_USER}:${DB_PASSWORD}@db:5432/app"
```

References resolve locally through `op read`. The example assumes URL-safe credentials. For other credentials, store the complete URL as one field.

Values returned by 1Password are used literally. Repeated references are cached during a session. `config` and `--dry-run` never contact 1Password.

Existing whole-value `KEY=$(op read "op://Deploy/Item/field")` entries also work. The legacy `2>/dev/null || echo ""` suffix makes a failed read return an empty string. Use it only for optional fields. Other shell substitutions and shell scripts are rejected. Move file selection into `deploy.yml` as shown above.

### Secrets and destinations

Set secret values in the environment or `.kamal/secrets`. Keep secret files out of Git and the Docker build context.

* Use `-d staging` to merge `config/deploy.staging.yml` over the base config and load `.kamal/secrets.staging` after `.kamal/secrets-common`.
* A local `.env` supplies defaults for missing variables. Use `KEY=$KEY` to reference an exported value in a secrets file.
* Registry passwords go to Docker on stdin. Remote env files use mode 0600 and preserve literal tabs and backslashes. Mount multiline secrets as files.
* `secrets print`, `fetch` and `extract` expose secret values in their output.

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

By default, builds use a fresh checkout of HEAD. Use `builder.context: .` to include working-tree changes or `build dev` for local dirty tags.

A deployment locks the primary server and checks the service label on each pulled image. The primary role starts first. The proxy must accept each new target before the old one stops. Workers use Docker health or a second running-state check after the readiness delay.

A later failure can leave earlier targets on the new release. Rollback checks that all selected targets still have the requested version before changing any of them.

`prune containers` retains five stopped containers by default. `remove` and `accessory remove` can delete service data. Review host selection, mounts and shared services before confirming. Treat deployment configs, executable hooks, Docker options and commands as trusted code.

## Python API

```python
import asyncio
from pathlib import Path

from kamal_py import Config, Session, load
from kamal_py.deploy import deploy

config: Config = load(Path("config/deploy.yml"))
session = Session(config, version="demo", dry=True, roles="web")
asyncio.run(deploy(session, "deploy", skip_push=True))
```

Use the same `config/deploy.yml` created by `kamal-py init`. Set `dry=False` only when you are ready to deploy. Inside an async function, call `await session.prepare_secrets()` before accessing `session.secret(...)` directly. Deployment commands handle this automatically.

## Compatibility

The nine command groups are `app`, `accessory`, `build`, `proxy`, `registry`, `server`, `prune`, `lock` and `secrets`. Use `--help` on each. Use `--` before arguments belonging to the executed program.

* YAML anchors, tagged hosts, destination overrides and simple `<%= ENV["KEY"] %>` lookups still work. Convert Ruby logic to Jinja and render dynamic accessory files before use.
* Vault helpers use already authenticated vendor CLIs for named lookups. They do not perform interactive sign-in. Use `--adapter env` for local variables.
* OpenSSH handles authentication. Ruby-specific SSHKit pooling, inline private key data, Bundler setup, Ruby output plugins and OpenTelemetry export are outside this port. Unsupported config keys fail validation.
* Log filters use Python regular expressions. CLI output and some options differ from Thor. Boot batches respect limits and wait intervals. Roles run sequentially unless `boot.parallel_roles` is enabled.

## Development

```sh
make lint
make test
uv build
```

See the [Docker command map and reference test setup](https://github.com/piercefreeman/kamal-py/blob/main/docs/docker-commands.md) for all 98 upstream call sites.

## Releases

Push a version tag such as `v0.1.1` on the commit to release. [GitHub Actions](https://github.com/piercefreeman/kamal-py/actions/workflows/test.yml) tests the commit, sets the package version from the tag in CI, builds a universal wheel and source archive, and checks the installed CLI. Only the release job can publish to [PyPI](https://pypi.org/project/kamal-py/) through the `pypi` environment using Trusted Publishing.

The [MIT license](https://github.com/piercefreeman/kamal-py/blob/main/LICENSE) includes the upstream copyright notice.
