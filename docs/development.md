# Development Guide

This guide explains how to set up a local development environment for Kite, run each part of the system, pass the mandatory quality gates, and contribute changes. Every command in this document is taken from the repository's own configuration (`pyproject.toml`, `web/package.json`, `.github/workflows/ci.yml`, `Makefile`, `.importlinter`); if a command here ever disagrees with those files, the configuration files win and this guide is the bug.

Kite is a provider-neutral control plane for coding tasks: a lead agent (chat) assigns tasks to model workers, each task runs in an isolated Docker sandbox, and the resulting patch returns as a review bundle that the owner applies only after entering a confirmation code. Workers are either pull workers (Kaggle notebooks that poll the gateway), API workers (relay calls to a provider API), or rented GPU machines. Every paid call is priced into the spend ledger and bounded by a per-worker spending cap. Work is organized by environment (a repository) and session (one chat conversation); lessons and knowledge documents feed future tasks only after passing an approval gate.

Related documents:

- [Project overview](../README.md)
- [Architecture](architecture.md)
- [Workers](workers.md)
- [Deployment](deployment.md)
- [Security](security.md)
- [Bench standard v2](bench-standard-v2.md)

## 1. Prerequisites

| Requirement | Version | Source |
|---|---|---|
| Python | `>=3.12,<3.14` (CI and the lock file use 3.12) | `pyproject.toml` (`requires-python`) |
| Node.js | `>=20.19` for the web front end; the `ui` extra installs Node 24 (`nodejs-wheel>=24,<25`) inside the venv | `web/package.json` (`engines`), `pyproject.toml` (`ui` extra) |
| Docker Engine + Compose | Required for the Temporal/PostgreSQL development stack, the sandbox, and the Compose deployment checks | `deploy/README.md`, `.github/workflows/ci.yml` |
| Git | Any current version | — |

The Python package is `kite-coding-agent` (version `0.1.0`). It installs two console scripts, `kite` and `kite-worker`, both pointing at `poc.kaggle_worker.cli:console_main`. Running `python -m poc.kaggle_worker.cli` is equivalent to `kite`.

Optional extras declared in `pyproject.toml`:

| Extra | Purpose |
|---|---|
| `test` | `pytest` for the test suite |
| `web` | FastAPI back end (`fastapi`, `uvicorn`, `sqlalchemy`, `argon2-cffi`, `psycopg`, `httpx`, `skillshield`, `markitdown`) |
| `ui` | Node.js wheel used to build the web page (`kite web build`) without a system Node install |
| `browser` | Playwright + `cryptography` for Kite's own Chromium on kaggle.com |
| `kaggle` | Kaggle CLI used by worker autostart |
| `codemap` | `graphifyy` for the local code map of a task's repository |
| `docling` | Docling fallback that re-converts scanned PDFs for the knowledge store |

## 2. Local setup

Create a virtual environment and install the package in editable mode. Pin resolution to `requirements.lock`, exactly as CI does, so local runs use the same versions that `kite update` and the bootstrap install:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test,web]" -c requirements.lock
```

Add the extras you need for the area you are working on. For the full development install (the same set `requirements.txt` declares, plus the test extra):

```sh
python -m pip install -e ".[test,web,ui,browser,kaggle,codemap]" -c requirements.lock
python -m playwright install --with-deps chromium   # only with the browser extra
```

Notes:

- **Always activate the venv** (`source .venv/bin/activate`) instead of calling `.venv/bin/python` directly. The quality gates invoke tools by bare name (`ruff`, `lint-imports`, `pytest`); with the venv activated, `PATH` contains `.venv/bin` and those names resolve to the venv's binaries. Calling `.venv/bin/python -m pytest` without activation leaves `PATH` unchanged and can pick up a different (or missing) tool.
- `requirements.lock` is generated, never edited by hand. After changing dependencies in `pyproject.toml`, regenerate it with `make lock` (which runs `uv pip compile` for Python 3.12 on Linux x86_64) and commit the result; CI fails when the lock file is stale.
- On a fresh Ubuntu 22.04/24.04 machine, `bash poc/kaggle_worker/bootstrap.sh` (or `make bootstrap` once `make` exists) installs system prerequisites, Docker, Python 3.12 via `uv`, the project dependencies, OpenCode, and starts PostgreSQL + Temporal. That path targets the EC2 control plane; a laptop checkout only needs the venv steps above. `make doctor` runs `kite doctor` against the installed configuration.

Configuration: Kite reads a schema-versioned YAML/JSON config. Pass `--config <path>` before the subcommand to select it; the default is `.kite/config.yaml` beside the working directory, and the scheduler state (`scheduler.sqlite3`) lives beside the config. On the EC2 control plane the config is `/var/lib/kite/kite/config.yaml` (EBS-backed). `poc/kaggle_worker/config.example.yaml` shows the shape. Validate a config without contacting providers:

```sh
kite provider validate
kite doctor
```

`kite doctor` checks that Kite really works on the machine — services, gateway and connected workers, Temporal reachability, ports not listening on public addresses, Docker with the sandbox image and internal network, secret files present with mode `0600`, free disk, graphify, OpenCode — and prints the command that fixes each problem (`--json` for scripts, exit code 1 on failure). Run it first whenever a local run misbehaves.

## 3. Running the system locally

Kite has four long-running processes. Start only the ones your change touches; the test suite (§6) runs without any of them.

### 3.1 Web back end

The back end is FastAPI on loopback (`127.0.0.1:8790` by default). Create the single owner account (password + TOTP 2FA; there is no sign-up), build the page, then serve:

```sh
kite web admin --username han        # password twice, then enroll the 2FA app
kite web build                       # web/ -> web/dist (npm ci + vite build, Node from the ui extra)
kite web serve                       # http://127.0.0.1:8790
```

`kite web build` rebuilds only when `web/` changed (`--force` overrides). For plain-HTTP testing on the same machine, add `--insecure-cookies` so the session cookie is not marked `Secure`. The database defaults to SQLite in the state folder; pass `--web-db` (or set `KITE_WEB_DB`) with a PostgreSQL URL to use Postgres instead, e.g. `postgresql+psycopg://user:pass@host/db` — this is what the Compose deployment does.

### 3.2 Web front end (development server)

The front end is React + TypeScript + Vite + Mantine + Zustand in `web/`. `web/package.json` defines exactly two scripts — `check` (`tsc --noEmit -p .`) and `build` (`tsc --noEmit -p . && vite build`) — so run the Vite development server through the Vite binary:

```sh
cd web
npm ci --no-audit --no-fund
npx vite
```

The development server proxies `/api` to `http://127.0.0.1:8790` with WebSocket support (`server.proxy` in `web/vite.config.ts`), so run it against a `kite web serve --insecure-cookies` from §3.1. Production builds go to `web/dist` (or `$KITE_WEB_OUT` when `kite web build` stages a fresh folder and swaps it in only on success).

### 3.3 Gateway

The gateway exposes an OpenAI-compatible API on loopback (`http://127.0.0.1:8787/v1`, used by OpenCode) and the worker API (`/worker/*`) that pull workers poll:

```sh
kite gateway serve
curl -s 127.0.0.1:8787/status       # workers, their models, liveness, loaded model
```

Only `/worker/*` is published over HTTPS (Caddy, `deploy/gateway.compose.yaml`); `/v1/*` and `/kite/*` stay on loopback. Every worker authenticates with its own token (`kite worker token <id>` prints it once; store it as the Kaggle secret `KITE_WORKER_TOKEN`). `kite gateway opencode-config` prints the `opencode.json` block that points OpenCode at the gateway.

### 3.4 Temporal and the workflow worker

Durable task execution runs on Temporal with PostgreSQL. For development, `deploy/compose.yaml` provides both (server and UI on loopback only, PostgreSQL on the internal Compose network, data under `$KITE_DATA_DIR/postgres`, default `/var/lib/kite/postgres`):

```sh
cp deploy/.env.example deploy/.env
chmod 600 deploy/.env                # set TEMPORAL_POSTGRES_PASSWORD before starting
docker compose --env-file deploy/.env -f deploy/compose.yaml config --quiet
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d
docker compose --env-file deploy/.env -f deploy/compose.yaml ps
```

The gRPC endpoint for a Kite process on the same host is `127.0.0.1:7233`. The Temporal UI starts only with `--profile operator-ui` (then at `http://127.0.0.1:8080`). Stop the stack with `docker compose --env-file deploy/.env -f deploy/compose.yaml down` — never pass `--volumes`/`-v`, which deletes the PostgreSQL workflow history. Keep `deploy/.env` private and out of source control.

With Temporal up, run the worker process that executes tasks in the sandbox, then submit work:

```sh
kite workflow worker                 # serves the Temporal task queue (deploy/kite-workflow-worker.service)

HEAD="$(git rev-parse HEAD)"
kite workflow start --task-id example-1 --goal "Inspect the project and propose a change" \
  --repo "$PWD" --repo-head "$HEAD" --branch agent/example-1 --capability coding
kite workflow status example-1
```

Tasks pin a repository HEAD and an isolated branch; the returned patch is validated into a review bundle and is never applied or pushed automatically — applying and committing require the owner's confirmation code. For queue-only work without Temporal, `kite task add|list|show|prepare|cancel` and `kite review result` operate on the local SQLite store (see `poc/kaggle_worker/README.md`).

### 3.5 Workers

A task needs a worker that serves its model. The three worker kinds:

- **Pull workers (Kaggle):** `adapter: pull` in the config. The notebook (`poc/kaggle_worker/kaggle_model_worker.ipynb`, or the stub printed by `kite worker stub <id>`) heartbeats to the gateway and pulls jobs; with autostart configured, `kite worker start <id>` launches it. `kite worker status` reports one line per worker, including Kaggle queue state while a run starts.
- **API workers (relay):** `kite worker add-api <id> --kind openai|anthropic --model NAME=PROVIDER_MODEL --price-in … --price-out … --daily-cap … --monthly-cap …` registers a provider API as a worker. Prices are USD per million tokens; usage is priced into the spend ledger (`kite worker spend`), and a worker at its daily or monthly spending cap stops taking jobs while the others continue.
- **Rented GPU machines (RunPod):** `kite worker add-runpod <id> --pod-id … --model …`; Kite starts and stops the pod and bills its hours into the same spend ledger.

Restart the gateway after changing worker configuration (`sudo systemctl restart kite-gateway` on the systemd deployment, `sudo kite-stack restart gateway` on Compose). See [Workers](workers.md) for the full model, routing, and cascade rules.

## 4. Repository layout

| Path | Role |
|---|---|
| `poc/kaggle_worker/` | The Python package: control plane (scheduler, store, routing), gateway, relay, sandbox runner, Temporal workflow/worker, bench, CLI (`cli.py`), and the Kaggle worker notebook |
| `poc/kaggle_worker/web/` | Web back end: one `<page>_api.py` router + `<page>_store.py` store per page (bench, browser, chat, connect, environments, knowledge, monitor, overview, settings, workers), `app.py` as composition root, `db.py`, `security.py` |
| `web/` | Web front end (React/TypeScript/Vite); built output in `web/dist`, served by `kite web serve` |
| `web/src/` | Front-end source: `pages/` (one folder entry per tab), `components/`, `office/` (3D office), `i18n/`, plus pure-logic modules (`*Logic.ts`) that the Node tests exercise |
| `web/tests/` | Node tests (`node:test`) for the front end's pure logic |
| `tests/poc/kaggle_worker/` | Python test suite (pytest); fake clocks/providers and temporary SQLite only — no Kaggle contact, no GPU quota |
| `deploy/` | Deployment for the development/EC2 machine: Temporal + PostgreSQL Compose stack, systemd units (`kite-web`, `kite-gateway`, `kite-workflow-worker`, `kite-opencode`), Caddyfile, sandbox image context |
| `deploy/stack/` | The self-updating Docker Compose deployment for a dedicated machine (`kite-stack`): Compose file, installer, Temporal/database setup scripts |
| `infra/aws/` | Terraform for the AWS machine (checked in CI, applied by the manual infra workflow) |
| `docs/` | Design documents, reviews, benchmarks, and the bench standards (`bench-standard-v1.md`, `bench-standard-v2.md`) |
| `pyproject.toml` | Package metadata, dependencies/extras, Ruff and pytest configuration |
| `requirements.lock` | Pinned resolution of `pyproject.toml` (generated by `make lock`); CI verifies it is current |
| `.importlinter` | Import-boundary contracts enforced by `lint-imports` |
| `.github/workflows/ci.yml` | CI definition (§7) |

## 5. Quality gates

Every change must pass all gates below locally before it is presented, and CI runs the same gates (§7). Do not lower a standard to make a gate pass: no skipped tests, no widened lint ignores, no `ignore_imports` entries that hide a boundary violation. A change that knowingly needs a rewrite is technical debt — do it correctly now or record it explicitly.

Run the gates from the repository root with the venv activated (§2):

```sh
# 1. Lock file is current (only when pyproject.toml changed)
make lock && git diff --exit-code requirements.lock

# 2. Ruff — pyflakes (F) and syntax errors (E9), per pyproject.toml [tool.ruff]
ruff check .

# 3. Import boundaries — 4 contracts in .importlinter
lint-imports .importlinter

# 4. Python test suite (the CI command)
python -m pytest tests/poc/kaggle_worker -q -p no:cacheprovider

# 5. Front end: type-check, build, Node tests
(cd web && npm ci --no-audit --no-fund && npm run build)
node --test web/tests/*.test.ts
```

Gate details:

- **Ruff** (`ruff==0.16.9` in CI) selects only `F` (unused/undefined names, hiding redefinitions) and `E9` (syntax errors) — bugs, not style. `docs/benchmarks` and `*.ipynb` are excluded (benchmark task folders are kept as they are; the worker notebook's cells run one by one on Kaggle).
- **Import boundaries** use the real `lint-imports` binary (`import-linter==2.17` in CI). **Never use `python -m importlinter.cli`** — it is a no-op that exits 0 and checks nothing. The four contracts in `.importlinter` enforce the router/store split on direct imports: stores import neither routers/`app` nor FastAPI, routers import no other router, and each router imports only its own page's store. The file's header documents the three known transitive knots (R1–R3) and why transitive checking stays off until they are untangled; do not paper over them with `ignore_imports`.
- **pytest** is configured in `pyproject.toml` (`testpaths = ["tests"]`, `addopts = "-ra"`). CI runs `tests/poc/kaggle_worker` with the `test` and `web` extras installed from `requirements.lock`, so the back end's tests run instead of skipping for lack of FastAPI. CI also syntax-checks `poc/kaggle_worker/bootstrap.sh` with `bash -n`.
- **Front end:** `npm run build` runs `tsc --noEmit -p .` and then `vite build`; `npm run check` runs the type-check alone. Node tests in `web/tests/` use the built-in `node:test` runner against the pure-logic modules in `web/src/`; run one file with `node --test web/tests/<name>.test.ts` from the repository root (each test file's header shows its exact command).
- **Deployment files** are gated in CI and can be checked locally the same way: `docker compose … config --quiet` for `deploy/stack/compose.yaml`, `shellcheck -x` on the stack/sandbox/infra shell scripts, `python3 -m py_compile deploy/stack/kite_stack.py`, and `terraform fmt -check -recursive infra` plus `terraform validate` in `infra/aws` and `infra/aws/bootstrap`.

## 6. Testing

### 6.1 The 12 test types

Kite uses a fixed twelve-type test standard. Each type answers a different question; a release is judged type by type, never by a single blended score.

| # | Type | What it proves |
|---|---|---|
| 1 | Smoke | The system starts and the critical path responds at all |
| 2 | Unit | One function/module behaves correctly in isolation |
| 3 | API | HTTP contracts (routes, schemas, status codes, auth) hold |
| 4 | Integration | Components work together (store + router, gateway + worker, Temporal activities) |
| 5 | Regression | Previously fixed behavior stays fixed |
| 6 | System | The whole deployment (Compose stack, images) works end to end |
| 7 | Performance | Latency/throughput stay within registered budgets |
| 8 | Security | Auth, CSRF, confirmation codes, sandbox isolation, and secret handling resist attack |
| 9 | Compatibility | Supported browsers, viewports, and environments behave the same |
| 10 | Usability | The owner can complete real flows (sign-in, apply, bench) without friction |
| 11 | Sanity | A narrow re-check after a fix, interleaved with the fix loop |
| 12 | UAT | The owner accepts the result by hand — always the final gate |

Run order: Smoke → Unit → API → Integration → Regression → System → Performance → Security → Compatibility → Usability → Sanity (interleaved after each fix) → UAT (owner, last).

### 6.2 Rules

- **Register thresholds before measuring.** The bar for every measurement (pass rates, latency budgets, error ceilings) is written down before the run starts and is never loosened after seeing results. Changing a threshold is a protocol change: it needs a new version of the standard and the owner's approval, not an edit in place.
- **Loop on failure.** Where a type does not meet its bar, fix that spot and re-run — code → gate → test → review → fix — until it passes. Do not carry a known failure forward into the next type, and do not re-baseline around it.
- **Report blocked honestly.** A type that cannot run in the current environment (for example System/Docker checks outside CI, or UAT before the owner tests) is recorded as BLOCKED with the reason, never as passed.
- **Evidence levels.** Claims in a test report state their level: *run* (command, input, output, how to re-run), *source-checked* (source opened, date read, exact citation), or *hypothesis* (labeled as such, with the check that would settle it). Only the first two support a verdict.

### 6.3 Bench

Model quality is measured with `kite bench`, scored by the [bench standard v2](bench-standard-v2.md): each task declares exactly one primary axis before the run; an axis score is the pass rate of the tasks assigned to it; an axis with fewer than 3 tasks is "insufficient data" (no score, not zero); a run's total is the mean of the axes that have data, reported with the axis count; Dreyfus bands are 20 points wide. Results produced outside Kite that carry only a total percentage keep that percentage and their pass/total counts — they are never converted into axis scores. Bench tasks run in the sandbox; a run may reach the network only through the egress proxy for hosts the owner approved for that run.

### 6.4 Environment notes for tests

- **PostgreSQL:** the Python suite runs on temporary SQLite databases and needs no external services. PostgreSQL enters through the web back end's database URL: `--web-db` / `KITE_WEB_DB` with a `postgresql+psycopg://…` URL (§3.1), and through the Temporal stack (§3.4). There is no separate test-database variable in the code; integration runs that need Postgres point `KITE_WEB_DB` at a throwaway database.
- **Browser tests:** `tests/poc/kaggle_worker/test_web_pages.py` opens every tab of the built page in a real Chromium and fails on any JavaScript error. It runs only when `KITE_WEB_PAGES=1` (CI's `web-pages` job builds the page and installs Playwright's Chromium first). Set `KITE_PAGES_BROWSER=/path/to/chrome` to use your own Chromium (for example a Puppeteer-downloaded build) instead of Playwright's. The same variable drives the other page-level tests under `tests/poc/kaggle_worker/` (`test_*_e2e.py`, `test_tablet_768.py`, …). Separately, Kite's own browser for kaggle.com honors `KITE_BROWSER_EXECUTABLE` (`poc/kaggle_worker/browser.py`): when set to an executable Chromium it wins absolutely; otherwise the Playwright/Puppeteer fallback chain applies.
- **Sandbox tests:** `tests/poc/kaggle_worker/test_sandbox.py` drives a fake `docker` executable, so the unit suite needs no Docker daemon and no special privileges. The real sandbox container is hardened by construction (`--cap-drop ALL`, `--security-opt no-new-privileges`, unprivileged user, internal network whose only reachable service is the gateway — see `docker_run_args` in `poc/kaggle_worker/sandbox.py`); it requests no added capabilities. Real-container coverage runs on CI through the `compose-smoke` and image jobs (§7).
- **Isolation:** `tests/poc/kaggle_worker/conftest.py` keeps tests hermetic — a temporary `HOME`, no real code map (graphify) and no real gateway fast-path unless a test opts in with the `graphify`, `gateway_asker`, or `idle_helpers` markers.

## 7. Continuous integration

`.github/workflows/ci.yml` triggers on pushes and pull requests to `main`/`master`, and manually via `workflow_dispatch`. It defines eight jobs:

| Job | What it does | Runs when |
|---|---|---|
| `tests` | Installs `.[test,web]` from `requirements.lock`; `bash -n` on `bootstrap.sh`; verifies `requirements.lock` is current (`make lock` + diff); Ruff; `lint-imports .importlinter`; `pytest tests/poc/kaggle_worker` | Every trigger |
| `web` | Installs Node via `nodejs-wheel`, then `npm ci && npm run build` in `web/` (type-check + Vite build) | Every trigger |
| `web-pages` | Installs `.[test,web,browser,ui]` + Playwright Chromium, builds the page, runs `test_web_pages.py` with `KITE_WEB_PAGES=1` | Every trigger |
| `deploy` | Validates `deploy/stack/compose.yaml` (`docker compose config --quiet`), shellchecks the stack/sandbox/infra scripts, byte-compiles `kite_stack.py` | Every trigger |
| `compose-smoke` | Builds the Kite image from the commit, starts the whole Compose stack the way `kite-stack install` does (`docker compose up --wait`), and checks `/api/health` | After `tests` + `deploy` pass |
| `terraform` | `terraform fmt -check -recursive infra` and `terraform validate` for `infra/aws` and `infra/aws/bootstrap` | Every trigger |
| `images` | Builds and pushes the `kite` and `kite-sandbox` images to GHCR as `sha-<commit>`, signs both digests keylessly with cosign (GitHub OIDC), verifies the digest, and only then moves the `stable` tag that machines follow | Push to `main` only, after all six checks above pass |
| `images-check` | Builds both images without pushing or signing, starts the Kite image once (`kite --help`, `opencode --version`, import smoke test) so Dockerfile/dependency breakage is caught before `main` | Pull requests only, after the six checks pass |

The `stable` tag moves only after both images are signed, and the job fails if the tagged digest differs from the signed digest — machines verify the cosign signature before adopting an update, so an unsigned or re-tagged image is refused. The AWS infrastructure itself is applied by the separate manual workflow (`.github/workflows/infra.yml`), never by CI.

## 8. Contribution conventions

- **Branches:** work on a dedicated branch named `<type>/<description>` (for example `feat/worker-warm-window`, `fix/bench-axis-rounding`). Never commit directly to `main`; `main` changes only through reviewed, gate-green merges.
- **Commits:** one line, English, Conventional Commits (`feat:`, `fix:`, `docs:`, …), passed with a single `-m`. A message that does not fit on one line means the commit bundles several changes — split it.
- **Secrets:** never hard-code a credential or secret in any form, including "dev-only" values. Secrets enter through environment variables, generated values, CI secrets, or Kite's own `0600` secret files (`kite setup --secret-name <NAME>` captures a value without echoing it and writes a `file:` reference). Config files hold references, never values.
- **Gates:** a change is presented only after every gate in §5 passes. Lowering a standard to get green — disabling a test, widening a lint selection, adding an import ignore — is a downgrade and is not accepted. Breaking an invariant is a downgrade, not a trade-off.
- **Scope:** touch only the files the task names. Work discovered outside the scope becomes a new task, not a silent addition to the current change. Approval for one named change never covers another.
- **Approval gate:** Kite itself never applies a patch, commits, or pushes on its own — patches return as review bundles, and apply/commit require the owner's confirmation code. Development follows the same discipline: propose, get approval for the named change, then implement; content approval and commit/push approval are separate decisions.
- **Terminology:** use the project's terms consistently in code, docs, and UI: *worker*, *lead agent*, *confirmation code*, *spending cap*, *spend ledger*, *environment*, *session*, *lesson*, *knowledge*, *approval gate*.
- **Dependencies:** pin versions (or hashes) with a clear source. New Python dependencies go through `pyproject.toml` + `make lock`; front-end dependencies through `web/package.json` + `package-lock.json` (`npm ci` must reproduce the build).

## 9. Troubleshooting

- **`lint-imports` passes but should fail:** you probably ran `python -m importlinter.cli` (a no-op). Run the `lint-imports .importlinter` binary from the activated venv.
- **Gate tools not found or wrong version:** the venv is not activated, so bare names resolve outside `.venv/bin`. Re-run `source .venv/bin/activate` and check `which ruff lint-imports pytest`.
- **Front-end build fails on a fresh checkout:** run `npm ci --no-audit --no-fund` in `web/` first; `npm run build` assumes `node_modules` matches `package-lock.json`. Without a system Node, install the `ui` extra and use `kite web build`.
- **Page tests skip locally:** they need `KITE_WEB_PAGES=1` and a built page (`npm run build`); set `KITE_PAGES_BROWSER` if Playwright's Chromium is not installed (§6.4).
- **Web sign-in loops over plain HTTP:** serve with `kite web serve --insecure-cookies` for local HTTP testing (§3.1); production publishing goes through Caddy over HTTPS.
- **Temporal unreachable:** confirm the Compose stack is up (`docker compose --env-file deploy/.env -f deploy/compose.yaml ps`) and that `127.0.0.1:7233` answers; `kite doctor` reports the same checks with fix commands.
- **CI fails on the lock file:** `pyproject.toml` changed without regenerating `requirements.lock`. Run `make lock`, review the diff, and include it in the change.
