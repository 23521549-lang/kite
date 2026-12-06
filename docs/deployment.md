# Deployment

Kite runs on a single machine. That machine is the control plane: it holds the
configuration, the task records, the spend ledger, the lessons and the knowledge
store, and it dispatches work to **workers** (Kaggle notebooks, rented pods, or
paid API relays). The model itself never has to run on the control plane, which
is why a small machine is enough.

There are three ways to put Kite on a machine, in decreasing order of
recommendation:

| Path | What it is | When to use it |
|---|---|---|
| **Compose stack** (`deploy/stack/`) | Kite runs from signed container images under Docker Compose, installed and kept up to date by `kite-stack`. | A dedicated machine — a home server, a VPS, or the AWS instance below. This is the supported production path. |
| **AWS with Terraform** (`infra/aws/`) | Terraform creates the machine, its data disk and its address on AWS; the first boot runs the Compose installer. | You want the machine created for you on AWS. See [the Terraform section](#aws-with-terraform) and its current status. |
| **Git checkout + systemd** | Kite runs from a source checkout in a virtual environment, updated with `kite update`. | The development machine. See [the development path](#development-machine-git-checkout). |

The rest of this document describes the Compose stack first, then AWS, then
day-to-day operation (updates, rollback, backup, health checks), and finally
the development path. Related documents: [architecture](architecture.md),
[workers](workers.md), [security](security.md), [development](development.md),
the [project README](../README.md), and the
[stack README](../deploy/stack/README.md) that ships next to the installer.

## Architecture of the Compose stack

One Docker Compose project (`deploy/stack/compose.yaml`, project name `kite`)
runs nine services on one host:

| Service | Role | Reachable at |
|---|---|---|
| `postgres` | PostgreSQL 16. Holds Temporal's databases and, in the same server, the web's own database (`kite_web`). Data lives in `/var/lib/kite/postgres`. | `127.0.0.1:5432` (host port `KITE_PG_PORT`, default 5432) |
| `temporal-setup` | One-shot job: creates or migrates Temporal's schema. Idempotent; runs on every start and exits. | — |
| `temporal` | Temporal server 1.32.2: durable workflow execution for tasks. | `127.0.0.1:7233` |
| `web-db` | One-shot job: creates the web's database and role (`kite_web`) in the same PostgreSQL. Idempotent. | — |
| `gateway` | The model gateway (`kite gateway serve`): the OpenAI-compatible endpoint every worker serves through, the spend ledger and spending-cap enforcement, and Kite's own Chromium browser for kaggle.com. | `127.0.0.1:8787`; `/worker/*` through Caddy; also the host address on the sandbox network |
| `worker` | The Temporal worker (`kite workflow worker`): executes tasks, each in its own sandbox container on the host's Docker. | — |
| `web` | The web back end and page (`kite web serve`): the single owner account with 2FA, and the API behind every tab. | `127.0.0.1:8790`; through Caddy unless installed with `--access private` |
| `opencode` | The chat's OpenCode server — the **lead agent** the owner talks to. It runs in the web's process space so the web can stop the MCP servers of closed chat sessions. | `127.0.0.1:4096`, for the web's Chat tab only |
| `caddy` | The only service facing the Internet. Terminates HTTPS with a Let's Encrypt certificate and routes `/worker/*` to the gateway and everything else to the web. | 443 (and 80 for the certificate, in public mode) |

A few properties of this layout matter for operating the machine:

- **Only Caddy faces the Internet.** The gateway's own API (`/v1/*`, `/kite/*`)
  is never published: both Caddyfiles answer those paths with 404. Kaggle
  worker notebooks reach the gateway only through `/worker/*`.
- **Kite's services share the host network namespace** and run as uid 1000.
  They wire to each other over loopback (gateway 8787, Temporal 7233, OpenCode
  4096, PostgreSQL 5432), exactly as on the development machine, and the
  gateway additionally binds the host's address on the internal sandbox
  network (`kite-sandbox-net`, `172.30.230.0/24`, gateway `172.30.230.1`) so
  task sandboxes can reach it without reaching the Internet.
- **Process space is not shared**, with two deliberate exceptions: the
  `worker` keeps `pid: host` because its activities spawn OpenCode sessions
  and share PID-based locks with the chat processes, and it is the only
  service that receives the host's Docker socket (task sandboxes run on the
  host's Docker). The `opencode` service shares the web's process space
  (`pid: "service:web"`), so restarting the web restarts the chat too.
- **All state lives under `/var/lib/kite`**, seen at the same path inside the
  containers: `kite/` (config, secrets at mode 0600, journal, task records,
  the spend ledger, lessons, the knowledge store, library cache), `home/`
  (the chat folder, repositories, OpenCode sessions), `postgres/`, `caddy/`,
  and `stack/` (releases, `stack.env`, `status.json`). Put `/var/lib/kite` on
  a disk of its own; the installer warns when it is not a separate mount.
- **Every long-running Kite service has a health check** (`kite stack health
  <service>`, every 15 s after a 90 s start period). The updater and the
  watchdog below are built on these checks.
- Images are pinned by digest: the infrastructure images (PostgreSQL,
  Temporal, Caddy) carry their digest in `compose.yaml`, and the two Kite
  images are pinned per release in `images.env`. Never run `docker compose`
  on this file by hand without its env files; use
  `sudo kite-stack compose ps` instead, which passes them.

## Installing with one command

Requirements: Ubuntu 22.04 or 24.04, root (via `sudo`), ports 80 and 443 open
to the Internet in public mode (SSH only for you), and `/var/lib/kite` on
persistent storage, ideally its own disk. Docker is not required beforehand;
the installer sets it up.

```sh
curl -fsSL https://raw.githubusercontent.com/23521549-lang/kite/main/deploy/stack/install.sh | sudo bash
```

### What the installer does

`deploy/stack/install.sh` is a thin bootstrapper. It refuses to run as a
non-root user or on a non-Ubuntu system, then:

1. **Installs Docker** (Docker CE, the CLI, containerd, the buildx and
   compose plugins) from Docker's official Ubuntu repository, after checking
   the repository key's fingerprint against the known value; a mismatch stops
   the install. An existing Docker with Compose is kept.
2. **Installs cosign v2.5.2** — the same release the CI signs images with —
   verifying the downloaded binary against its published SHA-256. An existing
   cosign is kept.
3. **Pulls the stable image** `ghcr.io/23521549-lang/kite:stable` (logging in
   to GHCR first when `--ghcr-token-file` is given, for private images).
4. **Extracts `kite-stack`** (`deploy/stack/kite_stack.py`) from that image
   and hands over to `kite-stack install`, passing every option through.

`kite-stack install` then finishes the job on the machine:

- Creates the `/var/lib/kite` layout with the right owners and modes.
- **Generates the machine's secrets** — `TEMPORAL_POSTGRES_PASSWORD` and
  `KITE_WEB_DB_PASSWORD`, each a fresh `secrets.token_urlsafe(32)` — and
  writes them, with the machine's settings, to `/var/lib/kite/stack/stack.env`
  at mode 0600 (root only). Secrets that already exist are kept word for word.
- **Chooses the address**: `--domain` if given, otherwise
  `<public-ip-with-dashes>.sslip.io` from the machine's public IPv4 (AWS
  metadata service first, then an echo service). Caddy obtains a Let's
  Encrypt certificate for that name.
- **Verifies both images' cosign signatures** (see
  [image signing](#container-images-and-signing)) before either may run; a
  failed check refuses the install and changes nothing.
- Prepares the first **release**: the `deploy/` files are copied out of the
  image into `/var/lib/kite/stack/releases/<id>/`, both images are pinned by
  digest in `images.env`, and `current` points at it. Compose files and image
  therefore always move together.
- Creates the internal sandbox network and runs `kite stack init`, which
  writes the default `config.yaml` (it never overwrites an existing one).
- Starts every service and waits until all of them are healthy (five-minute
  deadline).
- Adopts this release's `kite-stack` and systemd units, and enables three
  timers/paths: `kite-stack-update.timer` (automatic updates),
  `kite-stack-watchdog.timer` (health watchdog), and
  `kite-stack-requests.path` (requests from the web and the chat).

The installer is **safe to run again**: it repairs the installation and keeps
data and secrets.

### Installer options

Every option of `kite-stack install` can be passed through the one-liner,
for example:

```sh
curl -fsSL https://raw.githubusercontent.com/23521549-lang/kite/main/deploy/stack/install.sh \
  | sudo bash -s -- --access private --domain kite.example.com
```

| Option | Meaning |
|---|---|
| `--access public` (default) | The web page and `/worker/*` are published over HTTPS. |
| `--access private` | Only `/worker/*` is published (the Kaggle notebooks must reach it). The web page stays on the machine; open it through `ssh -L 8790:127.0.0.1:8790 <machine>` and then `http://127.0.0.1:8790`, or with `tailscale serve 8790`. |
| `--domain <name>` | The machine's DNS name (default: `<public-ip>.sslip.io`). Point the name at the machine before installing so the certificate can be issued. |
| `--https-port <n>` | HTTPS port (default 443). |
| `--image <repo>` | Kite image repository (default `ghcr.io/23521549-lang/kite`); use it for a fork. |
| `--sandbox-image <repo>` | Sandbox image repository (default `<image>-sandbox`). |
| `--channel <tag>` | Image tag to follow (default `stable`). |
| `--no-auto-update` | Update only when asked, not on the 10-minute timer. |
| `--timezone <tz>` | Time zone for the services (default: the host's). |
| `--ghcr-token-file <file>` | Only for private images: a file holding a GitHub token with `read:packages`. Public images need no token. |

The same settings can be changed later without reinstalling:

```sh
sudo kite-stack configure --access private
sudo kite-stack configure --domain kite.example.com
sudo kite-stack configure --auto-update off
```

Changing the address means the Kaggle notebooks need a new stub:
`sudo kite-stack kite worker restart <worker>` pushes one with the new
address.

## The first account

The web has exactly one account: the owner's. Create it right after
installing:

```sh
sudo kite-stack admin
```

This runs `kite web admin` inside the web container. It asks for:

- **A password** — at least 12 characters, with at least 6 distinct
  characters; entered twice. The password is stored as an argon2id hash.
- **A 2FA enrollment** — it prints a TOTP secret (and an `otpauth://` link)
  to add to an authenticator app (Google Authenticator, Aegis, 1Password,
  …), then asks for the 6-digit code the app shows, so a mistyped secret is
  caught immediately. The TOTP secret is sealed at rest with the machine's
  web key.
- **10 recovery codes** — printed once. Each code signs in in place of a 2FA
  code exactly once. Store them somewhere safe and offline; they are not
  shown again.

The account name defaults to `admin` (`--username` chooses another; 3–64
characters of letters, digits, `.`, `_`, `-`). If the password is forgotten
or the phone is lost, `sudo kite-stack admin --reset` sets a new password and
2FA enrollment and signs every browser out. `kite web admin --export-key`
prints the web encryption key encrypted under a passphrase you type — the
backup that restores 2FA on another machine.

Afterwards, open the address the installer printed
(`https://<ip-with-dashes>.sslip.io/`, or your domain) and sign in with the
password and a 2FA code. Until the account exists, the web still serves and
its sign-in page says what to run.

Two related owner controls are worth knowing from the start:

- **Confirmation codes.** Applying or committing a finished task's patch from
  the chat requires a one-time confirmation code tied to the patch hash
  (`kite tasks confirm <task>`, 15 minutes, single use). The web page can
  mint these codes too, but only after the owner turns that on
  (`kite tasks web-codes on`, after a fresh password + 2FA; off by default).
- **The approval gate.** Lessons the lead agent proposes, and experience
  documents distilled from them, have no effect until the owner approves
  them (`kite memory list-pending`, `kite memory approve <id>`). Deployment
  never bypasses this gate: an update does not approve anything.

## Container images and signing

CI (`.github/workflows/ci.yml`, job `images`) builds two images for every
green commit of `main` and pushes them to GitHub's container registry:

| Image | Contents |
|---|---|
| `ghcr.io/23521549-lang/kite` | One image for the `gateway`, `worker`, `web`, and `opencode` services: the control plane, the web back end with its built page, and the chat's OpenCode server. |
| `ghcr.io/23521549-lang/kite-sandbox` | The sandbox each task runs in (no Internet; it reaches only the gateway). The worker tags it locally as `kite-sandbox:latest`, the name the config uses. |

Each build is tagged `sha-<commit>` and signed by digest with cosign,
keyless: the signing identity is this repository's `ci.yml` workflow on
GitHub (OIDC, `https://token.actions.githubusercontent.com`), so there is no
signing key to keep. **The `stable` tag moves only after both images are
signed**, and CI verifies that the moved tag still points at the signed
digest, so `stable` never points at an unsigned image. Pull requests build
both images without pushing or signing, so a Dockerfile break is caught
before it reaches `main`.

On the machine, `stack.env` carries `KITE_VERIFY_IMAGE_SIGNATURES=1` from
install time. Before any update — the first install included — `kite-stack`
runs `cosign verify` on both new digests against the repository's workflow
identity. An unsigned or wrongly signed image is refused and the running
release stays untouched; the status file records why. A fork signs with its
own workflow, so its machines follow its own signatures. Turning the check
off (`KITE_VERIFY_IMAGE_SIGNATURES=0`) is only for a machine that pulls
unsigned images on purpose.

## Automatic updates, health checks, and rollback

A systemd timer (`kite-stack-update.timer`) runs `kite-stack update --timer`
**every 10 minutes** (5 minutes after boot, up to 60 s of jitter). An update:

1. Pulls the `stable` tag of both images. If the digests are unchanged, it
   stops there.
2. **Defers while Kite is busy**: if a task is running, a bench run is in
   progress, or the lead agent is mid-answer in a chat session, the update
   waits for the next tick. `kite-stack update --force` overrides this.
3. Verifies both cosign signatures (above).
4. Prepares a new release from the new image (compose files + pinned
   digests), points `current` at it, and starts it.
5. **Health-checks the result**: every Kite service running and healthy,
   PostgreSQL, Temporal and Caddy running, the one-shot setup jobs finished
   cleanly — within five minutes.
6. On success, the new release's `kite-stack` and systemd units are adopted
   and old releases are pruned (the current and previous releases are kept).
   **On failure, `current` goes back to the previous release**, which starts
   again; the failed digest is recorded and is not retried automatically.

A second timer, `kite-stack-watchdog` (every 5 minutes), covers what Docker's
`restart: unless-stopped` cannot: a container that keeps running while its
health check fails. The watchdog classifies each service, restarts one only
after it has been bad on **2 consecutive ticks**, with a 15-minute cooldown
and at most 3 restarts per service per rolling hour; past those limits it
logs the reason and sends one ntfy push per episode (push alerts need
`kite notify setup`; without it the watchdog logs and keeps working). Only
the watchdog may restart the infrastructure services (`postgres`,
`temporal`, `caddy`); `kite-stack restart` and the web's request files are
limited to the four Kite services. `sudo kite-stack watchdog --check` reports
what would happen without restarting anything.

Day-to-day commands:

```sh
sudo kite-stack status            # running release, newest seen, last update, containers
sudo kite-stack update            # update now (also: web → Settings → update now)
sudo kite-stack update --check    # only look for a new image
sudo kite-stack logs web -f       # follow a service's logs (default tail: 200 lines)
sudo kite-stack restart gateway   # restart Kite services, then wait until healthy
sudo kite-stack down              # stop every service (data stays)
sudo kite-stack up                # start the current release again
sudo kite-stack compose ps        # docker compose with this machine's files
sudo kite-stack kite doctor       # any kite command, run in the gateway's container
```

Restarting `gateway` or `web` also restarts `opencode`, because the chat
re-reads the workers and lives in the web's process space. The web and the
chat cannot run Docker themselves; they leave request files under
`/var/lib/kite/stack/requests/` and a systemd path unit runs
`kite-stack requests` to carry them out, reporting through `status.json`.

## AWS with Terraform

`infra/aws/` creates the machine on AWS and lets the Compose installer take
over from the first boot:

- An Ubuntu 24.04 instance, **`t3.medium`** by default (4 GB of memory is
  enough for the control plane; models run on the workers), in its own VPC.
- A separate **encrypted gp3 EBS data volume** (60 GB by default) mounted at
  `/var/lib/kite`, marked `prevent_destroy` so no plan can remove it; the
  root volume (40 GB) holds the Docker images. Replacing the instance keeps
  the data disk, and the new instance installs Kite on top of it.
- An **Elastic IP**, so the address survives instance replacement. The
  default domain is `<elastic-ip-with-dashes>.sslip.io`; `--domain` (the
  `KITE_DOMAIN` variable) overrides it.
- A security group: 443 open; 80 open in public mode only (in private mode
  Caddy uses the TLS-ALPN-01 challenge on 443); 22 open only to the owner's
  address (`KITE_SSH_CIDR`, which must not be `0.0.0.0/0`).
- The machine gets **no AWS role**. At first boot, cloud-init mounts the data
  volume, waits for the Elastic IP, and runs `install.sh` from a
  **commit-pinned URL** (`installer_url` in `variables.tf`), never from the
  moving `main`, so a later push cannot change what a new machine runs as
  root. After changing `install.sh`, push it and pin the new commit in
  `variables.tf`.

Terraform state and the GitHub OIDC role are bootstrapped once from the
owner's laptop (`make bootstrap-infra`, which walks through the AWS profile,
the bootstrap stack in `infra/aws/bootstrap/`, and the repository variables
on the `aws` environment; each step asks before changing anything). GitHub
Actions then reaches AWS with its OIDC token — no AWS key is stored in
GitHub. The role can only be assumed from the `aws` environment; turn on
required reviewers for that environment so no run can apply anything until
the owner approves it in GitHub.

Provisioning itself is **manual**: Actions → **Infra** → Run workflow, with
`plan` (shows what would change) or `apply` (makes it). The workflow runs
`terraform plan -out=kite.tfplan` and, for `apply`, applies exactly that
plan and prints the outputs (address, page URL, SSH command). About 10
minutes after the first apply:

```sh
ssh ubuntu@<address>
sudo tail -f /var/log/kite-install.log    # until "done"
sudo kite-stack admin
```

> **Status: the Terraform path has not yet been run for real.** As of this
> codebase, no `apply` has been executed against an AWS account: CI only
> checks the configuration (`terraform fmt -check` and `terraform validate`
> with `-backend=false`), and no state or apply record exists in the
> repository. Treat the first real run as a rehearsal: run `plan` first, read
> it, then `apply`, and verify the bootstrap checklist in
> `infra/aws/README.md` (required reviewers on the `aws` environment, the
> seven repository variables, the pinned `installer_url`) before trusting it
> with the only copy of anything.

Backups on AWS are disk snapshots: the bootstrap creates a Data Lifecycle
Manager policy that snapshots the volume tagged `Backup = kite-daily` every
day at 19:00 UTC and keeps the newest 7. Snapshots are encrypted like the
disk and crash-consistent (PostgreSQL recovers as after a power cut). The
restore drill and the real-restore procedure are documented in
`infra/aws/README.md`.

## Environment variables

Two files feed Compose: `/var/lib/kite/stack/stack.env` (the machine's
settings and secrets, mode 0600) and each release's `images.env` (the pinned
image digests). `kite-stack` writes both; edit settings through
`kite-stack configure`, not by hand.

| Variable | Set by | Meaning |
|---|---|---|
| `KITE_IMAGE` | `images.env` | The Kite image, pinned by digest (`ghcr.io/23521549-lang/kite@sha256:…`). Required by Compose. |
| `KITE_SANDBOX_IMAGE` | `images.env` | The sandbox image, pinned by digest. |
| `KITE_IMAGE_REPO`, `KITE_SANDBOX_REPO` | `stack.env` | Image repositories to follow (defaults `ghcr.io/23521549-lang/kite` and `<repo>-sandbox`). |
| `KITE_CHANNEL` | `stack.env` | Tag to follow (default `stable`). |
| `TEMPORAL_POSTGRES_PASSWORD` | `stack.env` (generated) | Password of the `temporal` PostgreSQL role shared by Temporal's server, visibility store, and schema setup. |
| `KITE_WEB_DB_PASSWORD` | `stack.env` (generated) | Password of the web's own PostgreSQL role (`kite_web`). |
| `KITE_WEB_DB` | Compose (web service) | The web's database URL: `postgresql+psycopg://kite_web:…@127.0.0.1:5432/kite_web`. On the development machine, unset means SQLite in the state folder. |
| `KITE_PG_PORT` | `stack.env` (optional) | Host port for PostgreSQL (default 5432). |
| `DOCKER_GID` | `stack.env` | The host `docker` group's id, added to the worker so it can drive the host's Docker. |
| `KITE_ACCESS` | `stack.env` | `public` or `private`; selects `Caddyfile.public` / `Caddyfile.private`. |
| `KITE_DOMAIN` | `stack.env` | The machine's DNS name for Caddy and the public URL. |
| `KITE_HTTPS_PORT` | `stack.env` | HTTPS port (default 443). |
| `KITE_AUTO_UPDATE` | `stack.env` | `1` (default) lets the 10-minute timer update; `0` updates only on request. |
| `KITE_VERIFY_IMAGE_SIGNATURES` | `stack.env` | `1` (stamped at install) requires cosign verification before an update; `0` skips it. |
| `TZ` | `stack.env` | Time zone passed to the Kite services (default: the host's, else UTC). |
| `KITE_CONFIG` | Compose | `/var/lib/kite/kite/config.yaml` inside the containers. |
| `KITE_DEPLOY` | Compose | `compose`. Code checks this to know restarts and updates go through `kite-stack` rather than systemd. |
| `HOME` | Compose | `/var/lib/kite/home` inside the containers. |

Provider secrets (Kaggle tokens, API keys for relays) are **not** environment
variables of the stack: they live as `file:` references in `config.yaml`
pointing at mode-0600 files under `/var/lib/kite/kite/secrets/`, and each
relay's spending cap is enforced against the spend ledger by the gateway.
See [security](security.md).

## Upgrading and rolling back

**Compose machines** upgrade themselves (see
[automatic updates](#automatic-updates-health-checks-and-rollback)): a new
`stable` digest is adopted only after signature verification and a full
health check, and a failed adoption rolls back to the previous release
automatically. To roll back by hand after a bad-but-healthy update, there is
no separate command by design — the previous release is kept, and the
supported move is to fix forward: the failed digest is not retried, and the
next green commit on `main` produces a new `stable`. If the machine must
return to the previous release immediately, stop the timers
(`sudo systemctl stop kite-stack-update.timer kite-stack-watchdog.timer`),
point `/var/lib/kite/stack/current` at the previous release directory, run
`sudo kite-stack up`, and confirm with `sudo kite-stack status`.

**The development machine** (git checkout) upgrades with:

```sh
kite update            # show what is new, change nothing
kite update --yes      # pull, test, restart
```

`kite update --yes` fetches, refuses to run over a dirty checkout, pulls
fast-forward only, installs new libraries first when `pyproject.toml`,
`requirements.txt`, or `requirements.lock` changed (saving the exact
installed set with `pip freeze` beforehand), runs the test suite
(`pytest -q -x`) on the new code, rebuilds the web page when its sources
changed, and only then restarts the systemd services (`kite-gateway`,
`kite-workflow-worker`, and `kite-web` when installed). **If the tests fail,
the old commit and the saved libraries are restored before anything is
restarted**, so a broken update never leaves a broken Kite behind.
`--no-restart` pulls and tests without restarting. When the worker notebook
changed, the update report says so; restart the Kaggle worker so it runs the
new notebook.

## Backup and moving machines

Everything Kite keeps is under `/var/lib/kite`, so a backup is that tree —
above all:

- `/var/lib/kite/kite/config.yaml` — providers, workers, spending caps, and
  the `file:` references to secrets.
- `/var/lib/kite/kite/secrets/` — the secret files themselves (mode 0600),
  including `web_key`, which seals the 2FA secret. Losing `web_key` without
  an exported copy (`kite web admin --export-key`) means resetting the
  account.
- `/var/lib/kite/kite/` — journal, task records, checkpoints, the spend
  ledger, lessons, the knowledge store, and the code map of every
  environment (the per-repository view the lead agent works from).
- `/var/lib/kite/postgres/` — Temporal's history and the web's database
  (accounts, sessions, audit log).
- `/var/lib/kite/stack/stack.env` — the machine's own secrets and settings.
- `/var/lib/kite/home/` — the chat folder, repositories, and OpenCode
  sessions.

The supported way to move to a new machine is an export/import pair:

```sh
# on the old machine
kite stack export                 # ~/kite-export.tgz
scp ~/kite-export.tgz <new-machine>:

# on the new machine, after installing the stack
sudo kite-stack import ~/kite-export.tgz
```

The export carries the config, secrets, journal, lessons, task records, the
library cache, the chat folder, and the repositories of the Repo tab; the
web account comes along with the same password and 2FA. The Kaggle notebooks
still point at the old address afterwards: `sudo kite-stack kite worker
restart <worker>` pushes a stub with the new address. Both machines can run
in parallel until the new one is verified. On AWS, the daily EBS snapshots
described above are the standing backup; rehearse the restore drill in
`infra/aws/README.md` after any big change.

## Checking health: `kite doctor`

```sh
sudo kite-stack kite doctor       # Compose machine
kite doctor                       # development machine
kite doctor --json                # machine-readable output
```

`kite doctor` checks the real state of the machine — configuration and
workers, the gateway and each worker's liveness, Temporal, Docker and the
sandbox, listening ports, secret files and their permissions, the web page
build, the spend ledger against each relay's spending cap, Kite's browser,
and free disk — and prints, for every failure or warning, the command that
fixes it. Run it after installing, after an update that behaved oddly, and
before blaming a worker: most "Kite is broken" reports are a missing secret
file, a stale page build, or a relay that has reached its spending cap, all
of which `doctor` names directly. For the Compose services themselves,
`sudo kite-stack status` shows the running release and container states, and
`sudo kite-stack watchdog --check` previews the watchdog's next decision.

## Development machine (git checkout)

For developing Kite itself, run it from a checkout instead of images. The
short version (the full guide, including tests and the web build, is
[development](development.md)):

```sh
git clone https://github.com/23521549-lang/kite.git
cd kite
bash poc/kaggle_worker/bootstrap.sh   # Ubuntu 22.04/24.04: Docker, uv + Python 3.12, .venv, services
# (equivalently `make bootstrap` when make is installed)
```

The bootstrap script (`poc/kaggle_worker/bootstrap.sh`) requires
`KITE_DATA_DIR` (default `/var/lib/kite`) to be a mounted, writable,
persistent directory with at least 20 GiB free, installs Docker and a pinned
uv with Python 3.12, and creates the `.venv` with the project's libraries at
the versions `requirements.lock` pins. The Temporal + PostgreSQL pair for
development comes from `deploy/compose.yaml` (loopback only; see
`deploy/README.md`), and the long-running processes are systemd units
(`deploy/kite-gateway.service`, `deploy/kite-workflow-worker.service`,
`deploy/kite-web.service`, `deploy/kite-opencode.service`).

To run the three processes by hand in the foreground instead — for example
while debugging — activate the virtual environment and start each in its own
terminal:

```sh
source .venv/bin/activate
kite gateway serve        # model gateway on 127.0.0.1:8787
kite workflow worker      # Temporal worker; executes tasks in sandboxes
kite web serve            # web back end on 127.0.0.1:8790
kite doctor               # verify the machine end to end
```

The web account is created the same way as on a Compose machine, with
`kite web admin`. Updates on this path are `kite update --yes` (above), and
the machine keeps running as the development machine even after a production
machine is installed — `kite stack export` is how its state moves over.
