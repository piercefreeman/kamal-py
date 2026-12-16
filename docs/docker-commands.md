# Kamal’s Docker calls

The reference is [basecamp/kamal at e3ec7b6](https://github.com/basecamp/kamal/tree/e3ec7b625399c1262865d5c63fd0be671eb6904e/lib/kamal), version 2.12.0. Paths below are relative to `lib/kamal/commands` and omit `.rb`. Each number points to a command construction site, including inline shell fragments. The inventory covers runtime code in the gem. Test harnesses, comments, generated user hooks and arbitrary user commands are outside its scope.

Commands run on the selected server unless marked **local**. A slash between verbs indicates alternatives. Brackets indicate conditional arguments. The Python implementation executes pipelines such as lookup → inspect in separate steps, checking the result before taking action.

## Host and registry

| Ruby location | Docker invocation | Python entry point or use |
| --- | --- | --- |
| base:136, base:140 | `--version`, `buildx version` | **local** build preflight |
| docker:9, docker:14 | `-v`, `version` | server bootstrap, client and daemon probes |
| docker:39 | `network create kamal` | proxy and accessory boot |
| registry:7, registry:16 | `login [server] -u user -p password`, `logout [server]` | registry setup/login/remove/logout, builds and pulls. Python sends passwords on stdin |
| registry:23, registry:24 | `start kamal-docker-registry` or `run --detach -p 127.0.0.1:PORT:5000 --name kamal-docker-registry registry:3` | **local** registry setup |
| registry:30, registry:31 | `stop kamal-docker-registry`, `rm kamal-docker-registry` | **local** registry remove |

## Builds

| Ruby location | Docker invocation | Python entry point or use |
| --- | --- | --- |
| ../utils:96 | `info --format '{{.Architecture}}'` | **local** split remote and local architectures |
| ../docker:18, ../docker:22 | `buildx build -t=kamal-local-build-check -f=FILE .`, `run --rm kamal-local-build-check` | **local** build dev checks which changed files enter the build context |
| builder/base:37, builder/base:38, builder/remote:16, builder/remote:17 | `context ls`, `buildx ls` | **local** build details |
| builder/base:42, builder/remote:50, builder/cloud:19 | `buildx inspect NAME` | **local** check builder and remote endpoint |
| builder/remote:56, builder/remote:61, builder/remote:65 | `context inspect NAME --format '{{.Endpoints.docker.Host}}'`, `context create NAME --description TEXT --docker host=URL`, `context rm NAME` | **local** remote and hybrid builder contexts |
| builder/local:5, builder/remote:69 | `buildx create --name NAME [--driver=DRIVER] [--driver-opt network=host] [CONTEXT]` | **local** build create |
| builder/hybrid:15, builder/hybrid:19 | `buildx create --platform PLATFORMS --name NAME --driver=DRIVER`, then `buildx create --platform PLATFORMS --append --name NAME CONTEXT` | **local** hybrid nodes, same optional driver options |
| builder/cloud:5 | `buildx create --driver cloud ORG/BUILDER` | **local** Docker Build Cloud |
| builder/local:9, builder/remote:73, builder/cloud:9 | `buildx rm NAME` | **local** build remove |
| builder/base:20 | `buildx build --output=type=EXPORT [--platform LIST] [--builder NAME] -t VERSION -t LATEST --label service=SERVICE --file FILE [OPTIONS] CONTEXT` | **local** push/deliver/dev. Options include cache-to/from, build-arg, secret id, target, ssh, provenance, sbom and no-cache |
| builder/pack:35, builder/pack:36 | `push VERSION`, `push LATEST` | **local** after a Pack build with registry output |
| builder/base:63 | `info --format '{{index .RegistryConfig.Mirrors 0}}'` | build pull, seed the first host per mirror |
| builder/base:16, builder/base:32, builder/base:55 | `image rm --force IMAGE`, `pull IMAGE`, `inspect -f '{{ .Config.Labels.service }}' IMAGE` | build pull. Require an exact service match before rollout |

## Application

A role’s prefix is SERVICE-ROLE[-DESTINATION]. Selection filters include service, destination (empty by default) and, when scoped, role. Active means running or restarting. LATEST is the repository’s latest[-DESTINATION] tag.

| Ruby location | Docker invocation | Python entry point or use |
| --- | --- | --- |
| base:18 | `container ls [--all] --filter name=^NAME$ --quiet` | exact ID for a version, proxy endpoint, rollback preflight |
| app:52, app:72, app:96 | `ps FILTERS`, `ps FILTERS [--all] --format '{{.Names}}'`, `ps --latest FORMAT FILTERS [--filter ancestor=ID]` | details, stale containers, current ID/version, logs |
| app:82 | `image ls --filter reference=LATEST --format '{{.ID}}'` | prefer latest image’s active container, then fall back to newest active |
| app:17 | `run --detach --restart POLICY --name PREFIX-VERSION --network kamal [--hostname HOST] --env KAMAL_… --env-file FILE [OPTIONS] IMAGE [CMD]` | app boot. Include clear environment, logging, volumes, bridged assets, labels and role options |
| app:38, app:48 | `start NAME`, `stop [-t SECONDS] ID` | start, stop, previous version retirement and failed boot cleanup |
| app:42, app/containers:29 | `inspect --format TEMPLATE ID` | health status with state fallback, JSON health diagnostics |
| app/containers:5 | `container ls --all FILTERS [--format '{{ .Names }}']` | containers and rollback |
| app/containers:15, app/containers:19, app/containers:23 | `container rm ID`, `rename OLD NEW`, `container prune --force FILTERS` | remove version, handle name clashes, remove stopped containers |
| app/images:3, app/images:7, app/images:11 | `image ls REPO`, `image prune --all --force --filter label=service=SERVICE`, `tag IMAGE LATEST` | images, remove, tag only after successful boot |
| app/assets:7, app/assets:8, app/assets:9, app/assets:10 | `container rm TEMP`, `container create --name TEMP IMAGE`, `container cp -L TEMP:PATH/. DIR`, `container rm TEMP` | extract assets before bridging old and new versions |
| app/execution:3, app/execution:11 | `exec [-i/-it] [--env KEY=VALUE] NAME CMD` or `run [-i/-it] [--detach/--rm] --name UNIQUE --network kamal [OPTIONS] IMAGE CMD` | app exec with or without reuse |
| app/logging:5, app/logging:13 | `logs [--timestamps] [--since TIME] [--tail N] [--follow] ID` | app logs |
| app/proxy:30, accessory/proxy:14 | `exec kamal-proxy kamal-proxy deploy NAME --target=ID:PORT [OPTIONS]` or `remove NAME` | route or unregister app and accessory. Deploy options configure hosts, TLS, health, timeouts, buffering, paths, headers and error pages |
| app/proxy:30 | `exec kamal-proxy kamal-proxy resume NAME` or `stop NAME [--drain-timeout=Ns] [--message=TEXT]` | app live and maintenance |

## Accessories and proxy

| Ruby location | Docker invocation | Python entry point or use |
| --- | --- | --- |
| accessory:97, accessory:16 | `image pull IMAGE`, `run --name NAME --detach --restart POLICY --network NET [OPTIONS] IMAGE [CMD]` | accessory boot. Include logging, publish, host, env file, volumes, labels and options |
| accessory:33, accessory:37, accessory:41 | `container start/stop NAME`, `ps [-a] [-q] --filter label=service=NAME` | accessory lifecycle and details |
| accessory:46, accessory:53, proxy:51, proxy:57 | `logs NAME [--timestamps] [--since TIME] [--tail N] [--follow]` | logs and follow |
| accessory:60, accessory:67 | `exec [-i/-it] NAME CMD` or `run [-i/-it] --rm --network NET [OPTIONS] IMAGE CMD` | accessory exec |
| accessory:105, accessory:109 | `container prune --force --filter label=service=NAME`, `image rm --force IMAGE` | accessory removal |
| accessory:113, accessory:119 | `inspect NAME --format '{{.Image}}'`, `image rm ID` | accessory reboot with old-image cleanup, no force |
| proxy:12, proxy:137 | `run --name kamal-proxy --network kamal --detach --restart unless-stopped --volume CONFIG --volume APPS [OPTIONS] IMAGE [CMD]` | proxy boot from proxy.run or legacy options, image, image_version and run_command files |
| proxy:28, proxy:32, proxy:40, proxy:45 | `container start/stop NAME`, `ps --filter name=^NAME$`, `inspect NAME --format '{{.Config.Image}}'` | proxy start, stop, details, minimum version |
| proxy:63, proxy:67 | `container prune --force FILTER`, `image prune --all --force FILTER` | proxy removal, filter by OCI title kamal-proxy |
| proxy:72, proxy:74, proxy:75 | `container stop traefik`, `container prune --force FILTER`, `image prune --all --force FILTER` | upgrade, filter by OCI title Traefik |

## Retention

| Ruby location | Docker invocation | Python entry point or use |
| --- | --- | --- |
| prune:18, prune:20 | `ps -q -a FILTERS`, `rm ID` | prune containers. Filter by service, destination and created/exited/dead states. Keep the newest N |
| prune:6 | `image prune --force --filter label=service=SERVICE` | prune dangling images |
| prune:11, prune:32, prune:13 | `image ls FILTER --format '{{.ID}} {{.Repository}}:{{.Tag}}'`, `container ls -a FILTER --format '{{.Image}}'`, `rmi TAG` | prune images. Exclude referenced IDs and tags, dangling tags, latest and latest-* across destinations |

## How commands run

The Typer CLI and Python API share deployment functions. Pydantic dataclasses validate configuration, options and deployment state. A separate process runs Python on Whales for local Buildx commands. Remote commands run through system OpenSSH with individually quoted arguments. SSH and vault processes run asynchronously.

## Reference tests

The tests run the CLI in temporary directories with fake SSH and Docker executables. Two tests compare this command map and the starter configuration with the pinned upstream source. GitHub Actions checks out that source automatically. To run both tests locally, add the ignored reference checkout first.

```sh
git clone https://github.com/basecamp/kamal.git reference/kamal
git -C reference/kamal checkout --detach e3ec7b625399c1262865d5c63fd0be671eb6904e
make test
```
