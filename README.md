# kamal-py

`kamal-py` is an independent Python port of [Kamal](https://github.com/basecamp/kamal). Build, deploy and roll back production apps from the CLI or a typed Python API. Like the original, it works with any stack you can package as a Docker image, including Rust, JavaScript, Ruby and Python.

## Why this port?

When we configured our production server to require hybrid post-quantum key exchange, `ssh` still worked but `kamal deploy` failed. [Ruby Kamal 2.12.0 uses Net::SSH 7.x](https://github.com/basecamp/kamal/blob/e3ec7b625399c1262865d5c63fd0be671eb6904e/kamal.gemspec#L16), which couldn’t negotiate `mlkem768x25519-sha256`. [Net::SSH 8.3](https://github.com/net-ssh/net-ssh/blob/v8.3.0/CHANGES.txt#L1-L5) later added support.

The [NSA’s December 2026 guidance](https://www.nsa.gov/Press-Room/Press-Releases-Statements/Press-Release-View/Article/4662430/nsa-advises-immediate-transition-to-post-quantum-cryptography-to-protect-nation/) urges operators of national security systems to accelerate the transition to post-quantum cryptography. We want to protect deployments now because they can carry long-lived credentials. An attacker could record encrypted traffic today and decrypt it later with a sufficiently powerful quantum computer.

We kept Kamal’s deployment workflow and made some additional opinionated choices that make it easier to deploy software at scale.

* **Use system OpenSSH.** Deployments inherit your SSH configuration and can negotiate [hybrid post-quantum key exchange](https://www.openssh.org/pq.html) when both ends support it. Upgrading OpenSSH gives deployments the same new algorithms as your terminal.
* **Resolve secrets locally.** Put [1Password references](#1password) directly in `.kamal/secrets`. At deploy time, `kamal-py` reads them through the 1Password CLI without running the file as a shell script.

Already using Kamal? Start with [Migrating from Ruby](#migrating-from-ruby).

## Install

The deployment CLI requires Python 3.14+ and runs without Ruby. Install it from PyPI with [uv](https://docs.astral.sh/uv/). For a single invocation, use `uvx kamal-py --help`.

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

Global flags work before or after the command. The preview prints local and remote commands to stderr, omits stdin and masks registry credentials, environment values and build arguments. It assumes missing builders and proxies will be created. Runtime lookups use placeholders. Commands depending on actual server output, such as deleting individual expired images, appear only during a live run.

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

The example assumes URL-safe credentials. For other credentials, store the complete URL as one field.

Each deployment resolves required references in one local CLI call. A single reference uses `op read`. Multiple references use [`op inject`](https://developer.1password.com/docs/cli/reference/commands/inject/) over stdin and stdout. The build, registry login, hooks and app roles share the same in-memory values. A new deployment reads fresh values. `config` and `--dry-run` never contact 1Password.

[1Password controls authorization](https://developer.1password.com/docs/cli/app-integration-security/). If a prompt asks to use an SSH key, that’s a separate [SSH agent approval](https://developer.1password.com/docs/ssh/agent/authorization/).

Existing whole-value `KEY=$(op read "op://Deploy/Item/field")` entries also work. The legacy `2>/dev/null || echo ""` suffix makes a failed read return an empty string. These optional fields are read separately, one at a time, so a missing field cannot fail the batch. Other shell substitutions and shell scripts are rejected. Move file selection into `deploy.yml` as shown above.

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

### Deployment progress

The CLI shows the service, destination, revision and host count, then times each step. During a parallel rollout you can see which roles are still starting on each host. For example, a rollback might look like this.

>     Rollback shop  staging · release-41 · 1 host
>       ✓ Acquire lock               app.example.com         85ms
>       ✓ Check retained containers  release-41              61ms
>       ✓ Boot web                   app.example.com         1.3s
>       ✓ Boot jobs                  app.example.com         2.1s
>     ✓ Rollback shop complete in 3.8s

During a build, push or pull, the terminal shows the latest six lines from Docker. A successful command collapses to its timing. On failure, the last 100 lines stay visible for troubleshooting.

Progress goes to stderr. CI, redirected stderr and `NO_COLOR=1` keep the Docker stream without animation. With `CI` set, each step logs when it starts and finishes. Command results such as `config` stay on stdout.

* `-v` or `--verbose` shows redacted commands and keeps the full Docker stream.
* `-q` or `--quiet` hides progress. Errors, warnings and output from builds, hooks and programs still appear.
* `--dry-run` shows planned commands, even with `-q`. It never reports a completed deployment.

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

Use the same `config/deploy.yml` created by `kamal-py init`. Pass `show_progress=True` to `Session` for the CLI progress display. Set `dry=False` only when you are ready to deploy. Inside an async function, call `await session.prepare_secrets()` before accessing `session.secret(...)` directly. Deployment commands handle this automatically.

## Migrating from Ruby

Keep your existing `config/deploy.yml`, including the service name, image, roles, tagged hosts and YAML anchors. You can run both CLIs side by side. Skip `init` and `setup` when migrating an existing deployment.

The Python port adds a [typed API](#python-api), a command preview with `--dry-run`, and access to the key exchanges supported by your system OpenSSH client.

### Keep your scripts and aliases

Replace `bundle exec kamal` or `bin/kamal` with `kamal-py`. You can keep global options such as `-d`, `-r`, `-c` and `--version` in place or put them first.

| Ruby-style arguments | Equivalent kamal-py command |
| --- | --- |
| `kamal-py deploy -d staging` | `kamal-py -d staging deploy` |
| `kamal-py app logs -r workers -f` | `kamal-py -r workers app logs -f` |
| `kamal-py app exec -i --reuse "bin/rails console"` | `kamal-py app exec -i --reuse -- bin/rails console` |

Keep `ship: deploy -d staging` under `aliases` and run `kamal-py ship`. Explicit command-line options override alias defaults.

For `exec`, quote the whole program and its arguments or use `--` to pass flags through. For example, `kamal-py app exec --reuse -- python --version` asks Python for its version. For shell expansion, use `-- sh -c '...'`.

### Replace Ruby expressions

Simple `<%= ENV["KEY"] %>` lookups still work. Replace Ruby conditionals, method calls and `ENV.fetch` with [Jinja templates](#templates). Run from the application root because `project_root` is the working directory.

**Before** in `config/deploy.yml`

```erb
<% if File.file?(".data/production.env") %>
secrets_path: .data/production.env
<% end %>
proxy:
  host: <%= ENV.fetch("APP_DOMAIN", "app.example.com") %>
builder:
  context: <%= Kamal::Git.root %>
```

**After** in the same file

```yaml
{% if private_secrets(".data/production.env") %}
secrets_path: .data/production.env
{% endif %}
proxy:
  host: "{{ env.get('APP_DOMAIN', 'app.example.com') }}"
builder:
  context: "{{ project_root }}"
```

The new check also verifies ownership and permissions. With `-d staging` it checks `.data/production.env.staging`. If you used a shell `if` to source a cache in `.kamal/secrets`, move that choice into the template above.

### Replace shell commands in secrets

Keep `env.secret` and registry references in YAML. Change how the corresponding values are obtained in `.kamal/secrets`. The loader accepts dotenv assignments and specific `op read` forms. It never runs the file as a shell script.

| Before | After |
| --- | --- |
| `DB_PASSWORD=$(op read "op://Deploy/DB/password")` | `DB_PASSWORD=op://Deploy/DB/password` |
| `RAILS_MASTER_KEY=$(cat config/master.key)` | Export `RAILS_MASTER_KEY` in the calling shell or CI, then use `RAILS_MASTER_KEY=$RAILS_MASTER_KEY`. |

The first rewrite is optional. Whole-value `$(op read "…")` still works. Replace chains of `kamal secrets fetch` and `kamal secrets extract` substitutions with one [1Password reference](#1password) per field. Authenticate the vendor CLI before deploying.

### Check SSH and unsupported settings

The Python CLI invokes your local `ssh`. If `ssh.proxy_command` tunnels to a second SSH daemon solely for Ruby Net::SSH, verify a direct connection to the primary port, then remove that setting. Keep any jump host your network requires.

| Ruby setting or behavior | Migration |
| --- | --- |
| `ssh: {key_data: [SSH_PRIVATE_KEY]}` | Load the key into your local agent or use `ssh: {keys: ["~/.ssh/deploy"]}`. |
| `sshkit` connection pooling and retries | Remove the block. Configure connection sharing in `~/.ssh/config` if needed. |
| Accessory files ending in `.erb` | Render the file before deployment and point `files` at the rendered path. Jinja applies to deploy YAML only. |
| `output.file`, `output.otel` and `hooks_output` | Remove these settings and capture output in your CI runner or logging system. |
| Custom `run_directory` | Check existing mounts and lock paths before removing this key. The Python port uses `.kamal` under the SSH user's home. |

### Preview the switch

Run these from your app directory. Add `-d staging` if you have a staging override.

```sh
kamal-py config
kamal-py --dry-run --version preview deploy
```

Check the hosts, image tags, mounts and proxy targets. Unknown configuration keys fail validation. Use `kamal-py docs ssh` to inspect accepted settings.

The preview skips SSH, hooks and vault reads. Verify those with a staging deployment before switching production. Run one deployment at a time while switching CLIs.

### Compatibility

The command groups are `app`, `accessory`, `build`, `proxy`, `registry`, `server`, `prune`, `lock` and `secrets`. Check each group's `--help` when porting automation that relies on Thor options or output.

* Log filters use Python regular expressions.
* Vault helpers use an authenticated vendor CLI. Use `--adapter env` for local variables.
* Boot batches respect limits and wait intervals. Roles run sequentially unless `boot.parallel_roles` is enabled.

## Development

```sh
make lint
make test
uv build
```

See the [Docker command map and reference test setup](https://github.com/piercefreeman/kamal-py/blob/main/docs/docker-commands.md) for all 98 upstream call sites.

## Releases

Push a `vMAJOR.MINOR.PATCH` tag on the commit to release. [GitHub Actions](https://github.com/piercefreeman/kamal-py/actions/workflows/test.yml) tests the commit, sets the package version from the tag in CI, builds a universal wheel and source archive, and checks the installed CLI. Only the release job can publish to [PyPI](https://pypi.org/project/kamal-py/) through the `pypi` environment using Trusted Publishing.

The [MIT license](https://github.com/piercefreeman/kamal-py/blob/main/LICENSE) includes the upstream copyright notice.
