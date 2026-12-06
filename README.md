# Kite

**Kite is a self-operating coding-agent system.** It is a provider-neutral
control plane that delegates coding tasks to cheap or free model workers —
Kaggle pull-workers, paid API relays with spending caps, and rented RunPod
GPUs — while the owner stays in control of every change that touches a real
repository.

You describe the work in a chat with the **lead agent** (OpenCode driving
Kite over MCP) or through the web UI. Kite runs each task as a durable
Temporal workflow inside an offline Docker sandbox, verifies the result with
the repository's own tests, and returns a patch for your review. Nothing is
applied or committed until you approve it with a one-time **confirmation
code** bound to the patch's hash. **Kite never pushes or merges by itself.**

## Key features

- **Provider-neutral workers.** Twelve worker brands out of the box: ten API
  presets (OpenAI, DeepSeek, xAI, Groq, OpenRouter, Together AI, Mistral AI,
  Google Gemini, Anthropic, and Meta), plus Kaggle pull-workers and RunPod
  pods. Any OpenAI-compatible endpoint (vLLM, Ollama, …) can be added as a
  worker; Anthropic's native API is supported as its own kind.
- **Free-first routing with hard spending caps.** Kaggle workers cost GPU
  quota, not money. Paid API workers carry a daily and a monthly
  **spending cap** in USD: the estimated maximum cost of a request is
  reserved against the cap before it runs, settled afterwards in a durable
  **spend ledger**, and the worker stops when the cap is reached.
- **Offline per-task sandboxes.** Every task gets its own clone of the
  repository at a pinned HEAD, with the Git remote removed. The agent runs
  on an internal Docker network whose only reachable service is the Kite
  gateway — no Internet, no secrets mounted, no capabilities, CPU/memory/
  process limits. Kite runs the test command itself, so results carry
  evidence instead of the model's claim that tests pass.
- **An approval gate on every real change.** A finished task produces a
  review bundle: the patch, its SHA-256 hash, and the test evidence. The
  two operations that touch a real repository — applying the patch and
  committing it — each require a one-time confirmation code (15 minutes,
  single use) bound to the action, the task, and the patch hash. There is
  no push and no merge anywhere in the system.
- **A harness that makes small models reliable.** A one-call fast path
  proposes SEARCH/REPLACE edits that are kept only when a reproduction test
  flips from fail to pass and the repository's tests and checks pass;
  otherwise the full agent runs. Self-review, fix rounds, a graphify code
  map of the repository, and per-repository **lessons** learned from your
  verdicts on past tasks feed every new task.
- **Durable workflows.** Tasks run as Temporal workflows: they survive
  restarts, can be paused, resumed with an instruction, woken, or
  cancelled, and keep a full journal of model requests, task runs, and
  lead-agent actions.
- **A single-owner web UI.** One owner account protected by an argon2
  password plus TOTP two-factor authentication. Pages for chat, tasks,
  workers, environments, sessions, knowledge, bench runs, monitoring, and
  settings — in Vietnamese and English.
- **Knowledge that waits for your approval.** Documents live in a
  **knowledge** store with a search index. Lessons and experience documents
  the chat proposes stay pending at an approval gate until you approve
  them; only approved knowledge influences future tasks.
- **Self-updating deployment.** CI builds two cosign-signed images; the
  machine checks for a new release every 10 minutes, verifies signatures,
  starts the new release, health-checks every service, and rolls back
  automatically if anything is unhealthy. A watchdog restarts services
  that stay unhealthy. Nothing updates while a task, a bench run, or a
  chat answer is in progress.
- **Measured, not vibes.** `kite bench` measures workers on speed, lead
  agent, and code suites under a published bench standard, and turns the
  results into routing scores.

## Architecture overview

```mermaid
flowchart LR
    Owner["Owner<br/>(browser / terminal)"] --> Web["Web UI + API<br/>(FastAPI, React)"]
    Owner --> Chat["Lead agent chat<br/>(OpenCode)"]
    Chat -->|"MCP tools"| MCP["Kite MCP server"]
    Web --> Temporal["Temporal workflows"]
    MCP --> Temporal
    Temporal --> Worker["Workflow worker"]
    Worker --> Sandbox["Task sandbox<br/>(own clone, pinned HEAD,<br/>no remote, no Internet)"]
    Sandbox -->|"model calls"| Gateway["Model gateway<br/>(OpenAI-compatible)"]
    Gateway --> Kaggle["Kaggle pull-workers<br/>(llama-server)"]
    Gateway --> Relay["API relays<br/>(spending caps)"]
    Gateway --> RunPod["RunPod pods<br/>(start on demand)"]
    Sandbox --> Bundle["Review bundle<br/>(patch + hash + test evidence)"]
    Bundle --> Gate{"Approval gate<br/>(confirmation code)"}
    Gate -->|"apply / commit"| Repo["Owner's repository<br/>(never pushed by Kite)"]
```

How a task flows through the system:

1. **Assign.** You ask the lead agent in chat, start a task from the web
   UI, or run `kite workflow start`. The task names a repository and a
   goal; Kite pins the repository's current HEAD (or a `--repo-head` you
   choose) so the result is always reviewable against a known commit.
2. **Execute.** A Temporal workflow drives the task. The workflow worker
   clones the repository into a sandbox workspace, removes the remote,
   and runs the coding agent there. All model traffic goes through the
   gateway, which routes to a worker that serves the requested model:
   a Kaggle pull-worker that long-polls for jobs over outbound HTTPS, an
   API relay that Kite calls directly, or a RunPod pod Kite starts when
   work arrives and stops when idle.
3. **Verify.** Kite runs the repository's test command in the sandbox and
   records the outcome. The fast path, self-review, and fix rounds all
   have to pass this evidence bar before a patch is offered.
4. **Review.** The finished task returns a review bundle: the patch, the
   list of changed files, the patch's SHA-256 hash, and the test results.
   The real repository has not been touched.
5. **Approve.** You read the patch, then mint one-time confirmation codes
   with `kite tasks confirm <task-id>` and hand them to the chat (or use
   the web UI, if you enabled web-minted codes). `apply_result` applies
   exactly that patch; `commit_result` commits exactly those files. Both
   verify the code against the patch hash, so a code can never approve a
   different patch than the one you read. Pushing remains your own act,
   in your own terminal, whenever you choose.

The gateway speaks the OpenAI chat-completions API on loopback
(`POST /v1/chat/completions`). Client routes under `/v1/*` are never
published; only `/worker/*` is exposed through the reverse proxy so
Kaggle notebooks can reach it. Every worker call carries a per-worker
bearer token, and workers only make outbound HTTPS calls, so nothing has
to be opened on the worker side.

## System requirements

For the one-line install (the supported way to run Kite on a machine of
its own):

- Ubuntu 22.04 or 24.04, with root access (`sudo`).
- Ports 80 and 443 open (HTTPS front and Let's Encrypt certificates);
  SSH for yourself.
- A disk of its own mounted at `/var/lib/kite` is recommended — everything
  Kite keeps (config, secrets, journal, task records, repositories,
  databases) lives there.
- Docker and cosign are installed by the installer if missing; the Docker
  signing key fingerprint and the cosign SHA-256 are verified before
  installation.

For local development from a checkout:

- Python 3.12 (`requires-python = ">=3.12,<3.14"`).
- Node.js ≥ 20.19 for the web front end (the `ui` extra provides Node 24
  inside the venv, so no system package is needed).
- Docker, for task sandboxes and the Compose stack.

Workers are external: a Kaggle account of your own, an API key for a
relay provider, or a RunPod pod. Kite itself needs no GPU.

## Quick install

### One line, on Ubuntu or EC2

```sh
curl -fsSL https://raw.githubusercontent.com/23521549-lang/kite/main/deploy/stack/install.sh | sudo bash
```

The installer pulls Kite's signed `stable` image, generates the machine's
secrets on the machine, writes the default config, starts every service,
health-checks them, and enables automatic updates. It is safe to run
again: re-running repairs the installation and keeps data and secrets.

When it finishes, the web UI is at `https://<ip-with-dashes>.sslip.io/`.
Useful options (every `kite-stack install` option can be passed through):

```sh
# Your own domain:
curl -fsSL https://raw.githubusercontent.com/23521549-lang/kite/main/deploy/stack/install.sh | sudo bash -s -- --domain kite.example.com

# Private access: only /worker/* is published; reach the UI over an SSH tunnel or Tailscale:
curl -fsSL https://raw.githubusercontent.com/23521549-lang/kite/main/deploy/stack/install.sh | sudo bash -s -- --access private
```

On AWS, the Terraform in `infra/aws` creates the machine, its data disk,
and its address, and runs this installer at first boot.

Everyday stack commands:

```sh
sudo kite-stack status            # running release, newest seen, last update, containers
sudo kite-stack update            # update now (also: Settings in the web UI)
sudo kite-stack logs web -f       # follow a service's logs
sudo kite-stack restart gateway   # restart a Kite service
sudo kite-stack kite doctor       # run any kite command in the gateway's container
```

### Local development

```sh
git clone https://github.com/23521549-lang/kite.git
cd kite
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[test,web]" -c requirements.lock
.venv/bin/kite doctor
```

`kite doctor` checks that Kite works on the machine: services, gateway,
workers, Temporal, Docker, ports, secrets, and disk. On a fresh checkout
it reports the pieces that are not set up yet, each with the command that
fixes it — that output is expected at this point. To run the pieces
by hand:

```sh
.venv/bin/kite gateway serve      # model gateway on loopback
.venv/bin/kite workflow worker    # Temporal worker that executes tasks in sandboxes
.venv/bin/kite web build          # build the page (web/ -> web/dist)
.venv/bin/kite web serve          # web back end on 127.0.0.1:8790
.venv/bin/kite chat setup         # create a chat folder for the lead agent
```

`make bootstrap` prepares a development machine end to end (it expects
persistent storage mounted at `/var/lib/kite`); `make doctor` runs the
health check against the installed config.

## First admin account and first worker

### Create the owner account

```sh
sudo kite-stack admin
```

This creates the single owner account: you set a password, then scan the
QR code (or type the key) in your 2FA app. Both the password and a TOTP
code are needed to sign in; five wrong tries lock the account. On a
development checkout the same flow is `kite web admin`. If you lose your
phone, `sudo kite-stack admin --reset` issues a new password and 2FA
secret and signs every browser out.

### Add your first worker

Pick one of the three worker kinds. On a stack machine, prefix `kite`
commands with `sudo kite-stack kite`; on a development checkout, run
`kite` directly.

**An API relay** (fastest to start; needs a provider API key, asked
without echo):

```sh
sudo kite-stack kite worker add-api openrouter --kind openai \
  --base-url https://openrouter.ai/api/v1 \
  --model deepseek-chat=deepseek/deepseek-chat \
  --daily-cap 2 --monthly-cap 20
```

The web UI's worker form offers the ten brand presets with base URLs,
well-known models, and reference prices pre-filled. `--price-in` and
`--price-out` (USD per million tokens) make the spend ledger price calls
from the worker's own config; the daily and monthly spending caps stop
the worker when reached. Anthropic uses `--kind anthropic` with its own
API. Check spending any time:

```sh
sudo kite-stack kite worker spend     # today and this month, against the caps
sudo kite-stack kite worker status    # connected workers and autostart state
```

**A Kaggle pull-worker** (free GPU quota; the notebook long-polls the
gateway and serves models with llama-server):

```sh
sudo kite-stack kite worker add kaggle-main --owner <owner-id>   # quota is counted per owner id
sudo kite-stack kite worker stub kaggle-main   # bootstrap cell for the notebook
```

Paste the stub cell into your Kaggle notebook once; every run then
downloads the newest worker code from Kite. To let Kite start the
notebook itself when work arrives:

```sh
sudo kite-stack kite worker autostart kaggle-main --kernel <kaggle-user>/<notebook-slug>
sudo kite-stack kite worker start kaggle-main
```

Use only your own Kaggle account — Kaggle's terms allow one account per
person. Kite's own browser for kaggle.com can press Save Version for
you, but that automation is off by default and is your decision to
enable, since Kaggle's terms restrict automated access outside its API.

**A RunPod pod** (a rented GPU serving an OpenAI-compatible API, e.g.
vLLM; Kite starts it when work arrives and stops it when idle):

```sh
sudo kite-stack kite worker add-runpod runpod-a100 --pod-id <pod-id> \
  --model qwen-coder=<served-model-name> --daily-cap 10
```

After adding a worker on a stack machine, restart the gateway so the
chat picks it up: `sudo kite-stack restart gateway`.

## Assigning tasks and approving patches

The natural way to assign work is to ask the lead agent in chat — it
knows the repositories, starts tasks, follows their progress, and shows
you the result. The same operations exist as CLI commands:

```sh
kite workflow start --task-id fix-login-redirect \
  --goal "Fix the login redirect loop when the session cookie is expired" \
  --repo /path/to/repo
kite workflow status <workflow-id>
kite workflow result <workflow-id>    # wait for the workflow, print its review bundle
```

`--repo-head` pins the commit to work from (default: the repository's
current HEAD); `--model`, `--task-type`, `--capability`, and `--priority`
steer routing. Workflows can be paused, resumed with an instruction,
woken, or cancelled (`kite workflow pause|resume|wake|cancel`).

When a task finishes, review its patch and test evidence in the chat or
the Tasks page. To approve it:

```sh
kite tasks confirm fix-login-redirect
```

This shows the finished task's patch hash and mints the one-time
confirmation codes the chat needs for `apply_result` and
`commit_result` — valid 15 minutes, single use, each bound to its
action, the task, and the patch's SHA-256. Compare the hash with the one
in the review bundle before handing a code over. Only the code's digest
is stored on disk (mode 0600); a code that is missing, expired, reused,
or bound to a different patch is refused, and there is no fallback path
around it. By default only the terminal mints codes; `kite tasks
web-codes on` additionally lets the web UI mint them after a fresh
password + 2FA check.

Two rules never bend:

- **A task never changes a real repository.** All agent work happens in
  the sandbox clone. Only `apply_result` (with its code) writes the
  patch into your working tree, and only `commit_result` (with its own
  code) commits exactly the patch's files.
- **Kite never pushes or merges.** Committing is local. Publishing the
  commit is your decision, made with your own `git push`.

Record your verdict on finished work so Kite learns from it:

```sh
kite journal note <task-id> --bad "missed the empty-cart case; I had to fix the guard"
kite memory list-pending      # lessons the chat proposed, waiting at the approval gate
kite memory approve <id>      # approve one: it becomes effective for future tasks
```

## Repository layout

| Path | What lives there |
|---|---|
| `poc/kaggle_worker/` | The Kite control plane in Python: CLI (`cli.py`), Temporal workflows, model gateway, API relays and spend ledger, Kaggle pull-workers and autostart, RunPod pods, the per-task Docker sandbox, the MCP server for the lead agent, bench, journal, memory and knowledge stores, and the web back end (`web/`) |
| `web/` | The web front end: React + Vite + Mantine (`src/`), pages for chat, tasks, workers, environments, knowledge, bench, monitoring, and settings; node tests in `web/tests/`; built output in `web/dist/` |
| `deploy/` | Deployment: the Docker Compose stack and `kite-stack` installer/updater (`deploy/stack/`), the sandbox image (`deploy/sandbox/`), systemd units and the Caddy front for the development-machine layout |
| `docs/` | Design documents, feasibility studies, the bench standards (`bench-standard-v1.md`, `bench-standard-v2.md`), benchmark task sets, and reviews |
| `tests/` | The pytest suite (`tests/poc/kaggle_worker/`): unit, contract, API, security, bench, and end-to-end tests, including a real-browser pass over every web tab |
| `infra/` | AWS infrastructure as code (Terraform): machine, data disk, address, and first-boot install |
| `pyproject.toml` | Package definition (`kite-coding-agent`), extras (`test`, `web`, `ui`, `browser`, `kaggle`, `codemap`, `docling`), the `kite` entry point, and ruff configuration |

## Testing

CI (`.github/workflows/ci.yml`) runs the same gates you can run locally.
Install the test dependencies first:

```sh
.venv/bin/python -m pip install -e ".[test,web]" -c requirements.lock
```

Then:

```sh
# Python test suite
.venv/bin/python -m pytest tests/poc/kaggle_worker -q -p no:cacheprovider

# Lint: unused/undefined names and syntax errors (ruff, pyflakes + E9)
.venv/bin/ruff check .

# Import boundaries (router/store split). Use the real binary:
# `python -m importlinter.cli` is a no-op that checks nothing.
.venv/bin/lint-imports .importlinter

# Web front end: type-check and build (tsc --noEmit, then vite build)
(cd web && npm ci --no-audit --no-fund && npm run build)

# Web unit tests (node:test, run from the repository root)
node --test web/tests/*.test.ts
```

CI additionally opens every web tab in a real Chromium against a fake
back end and fails on any JavaScript error, validates the Compose files
and shell scripts, checks the Terraform, and boots the whole Compose
stack from the image the commit builds before any image is published.

Benchmarks are separate from the test suite: `kite bench run` measures
workers on the speed, lead, and code suites (a worker must be up),
`kite bench history` tabulates every run, `kite bench compare` diffs two
configurations task by task with a 95% interval and McNemar's exact
test, and `kite bench apply` turns results into routing scores. The
scoring rules are fixed in advance in
[docs/bench-standard-v2.md](docs/bench-standard-v2.md).

## Security summary

- **One owner, two factors.** The web UI has a single account. Signing
  in requires an argon2-hashed password and a TOTP code; five wrong
  tries lock the account for 15 minutes, and every authentication
  event is audit-logged. Mutating requests require the
  session's CSRF token and a same-site Origin.
- **The approval gate is cryptographic, not conversational.** Applying
  or committing a patch requires a one-time confirmation code bound to
  the action, the task, and the patch's SHA-256, expiring after 15
  minutes. A model's claim that "the user approved" — in chat text, in a
  repository file, or in a task result — is never a substitute for the
  code. Kite has no push or merge capability at all.
- **Sandboxes cannot reach anything.** Task agents run unprivileged on
  an internal Docker network whose only reachable service is the
  gateway: no Internet, no mounted secrets, no Git remote, no
  capabilities, with CPU/memory/process limits. The clone's `.git` is
  sanitized before any host-side Git operation, so a hostile clone
  cannot smuggle hooks or config into host execution. The test step
  runs with no network at all.
- **Secrets stay in 0600 files.** Worker tokens, API keys, and machine
  secrets are generated on the machine, stored as mode-0600 files, and
  referenced by path — never printed, never committed, never hard-coded.
  The spend ledger is an append-only SQLite store, so caps survive
  journal loss; cap checks fail closed on invalid values.
- **The gateway's client API is loopback-only.** `/v1/*` and `/kite/*`
  are never published; only `/worker/*` passes the HTTPS front, and
  every worker authenticates with its own bearer token. Services share
  the host network as uid 1000; only the workflow worker sees the host's
  processes and the Docker socket.
- **Updates are signed and reversible.** CI signs both images with
  cosign (keyless, GitHub OIDC identity of this repository's workflow).
  A machine verifies both signatures before running a new release,
  health-checks every service, and rolls back to the previous release
  if the new one is unhealthy — a failed signature check leaves the
  running release untouched.

## License

Kite is released under the [MIT License](LICENSE).
Copyright (c) 2026 23521549-lang.

## Documentation

- [Architecture](docs/architecture.md) — components, data flow, and the
  design decisions behind the control plane.
- [Workers](docs/workers.md) — the three worker kinds, the brand
  presets, routing, spending caps, and the spend ledger.
- [Deployment](docs/deployment.md) — the Compose stack, `kite-stack`,
  signed updates, the watchdog, and moving a machine.
- [Security](docs/security.md) — the threat model, the approval gate,
  sandbox isolation, and secret handling.
- [Development](docs/development.md) — local setup, the test gates, and
  how to contribute.
- [Bench standard v2](docs/bench-standard-v2.md) — the fixed scoring
  rules every benchmark run is judged by.

### Research and analysis

Owner analyses (translated from Vietnamese, dated 2026-12-06) that set
Kite's measurement and roadmap priorities:

- [Benchmark positioning](docs/benchmark-positioning.md) — where Kite's
  25/34 on the Aider polyglot Python set sits against published agent
  results, and the measurement plan for a fair comparison.
- [Always-on gaps, Hermes, and RAG](docs/always-on-gaps.md) — which
  always-on capabilities Kite has, what to borrow from Hermes, and why
  measurement comes before new features.
