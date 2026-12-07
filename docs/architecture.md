# Kite architecture

Kite is a self-operated coding-agent system for a single owner. A lead agent
converses with the owner in Vietnamese and delegates coding work to cheaper or
free model workers; every task runs in an isolated Docker sandbox on a pinned
commit, and its result returns as a reviewable patch. Kite never pushes or
merges on its own: applying a patch and committing it are separate owner
actions, each guarded by a one-time confirmation code bound to the exact patch
bytes.

This document describes the system as implemented in this repository. File
paths are relative to the repository root; the Python package lives in
`src/kite/`. Companion documents: [workers](workers.md) (worker
kinds and provisioning), [deployment](deployment.md) (running the stack),
[security](security.md) (threat model and controls),
[development](development.md) (working on Kite itself),
[bench-standard-v2](bench-standard-v2.md) (how workers are measured), and the
project [README](../README.md).

## Terminology

| Term | Meaning in Kite |
|---|---|
| worker | A model endpoint that executes coding work: a pull worker (e.g. a Kaggle notebook), a paid relay, a rented pod, or the Muse sidecar. |
| lead agent | The conversational agent (OpenCode) that talks to the owner and delegates tasks through MCP tools. |
| confirmation code | A one-time, short-lived code the owner mints out-of-band to authorize applying or committing one exact patch. |
| spending cap | A daily or monthly USD ceiling on a paid worker; work stops when the cap is reached. |
| spend ledger | The durable record of settled spend used to enforce spending caps. |
| environment | One registered Git repository Kite may work on. One environment is one repo. |
| session | One chat conversation, with its own directory and history. |
| lesson | A short note distilled from past work on a repo, effective only after owner approval. |
| knowledge | Owner-curated reference documents, organized by topic, searchable by the lead agent. |
| approval gate | Any point where work waits for an explicit owner decision before it takes effect. |

## Design principles

- **The owner decides what lands.** A task produces a patch plus evidence
  (test results Kite ran itself). Nothing touches the owner's working tree
  until the owner approves it with a confirmation code; Kite has no push or
  merge path at all.
- **Isolation by construction.** Each task gets its own clone, pinned to the
  commit recorded when the task was created, with the Git remote removed.
  Model-driven code runs in throw-away containers with no Internet access;
  the test phase runs with no network at all.
- **Free capacity first, paid capacity capped.** Pull workers (Kaggle) are the
  default compute. Paid relays reserve their worst-case cost against the
  spending cap before a request runs and settle against the spend ledger
  afterwards, so parallel requests cannot collectively overspend.
- **One source of truth for configuration.** `config.yaml` describes every
  worker and limit. It is validated before it is written, replaced atomically,
  and backed up on every save. Secrets live outside it.
- **Durable orchestration.** Task execution is a Temporal workflow, so a
  restart of any Kite process does not lose a running task; signals pause,
  resume, or cancel it.

## System map

```mermaid
flowchart TB
    owner([Owner]) --> fe[React frontend<br/>web/src/pages]
    fe -->|HTTPS / WebSocket| web[Web backend<br/>FastAPI, src/kite/web]
    web -->|proxy: chat routes only| oc[OpenCode server<br/>lead agent]
    oc -->|MCP tools| mcp[MCP server<br/>mcp_server.py]
    mcp -->|start workflow| tw[Temporal workflow worker<br/>kite workflow worker]
    tw -->|activities| be[Task backend<br/>backend.py]
    be --> sb[Sandbox<br/>sandbox.py: clone + Docker]
    sb -->|OpenAI-compatible API| gw[Gateway<br/>gateway.py, port 8787]
    gw -->|long-poll jobs| pw[Pull workers<br/>Kaggle notebooks]
    gw --> relay[Paid relays<br/>relay.py]
    gw --> pod[Rented pods<br/>pods.py]
    gw --> side[Muse sidecar<br/>CLIProxyAPI, port 8317]
    web -->|browser control| gw
    gw --> br[Integrated browser<br/>browser.py, Chromium]
    be -->|patch + test evidence| mcp
    mcp -->|confirmation code| owner
```

The processes are deliberately separate: the web backend serves the owner,
the gateway serves model traffic, the Temporal worker executes tasks, and
OpenCode hosts the lead agent. Each can restart without taking the others'
state with it; durable state lives in the state directory, the web database,
Temporal, and `config.yaml`.

## Components

### Web backend

`src/kite/web/app.py` is a FastAPI application serving the built
frontend (`web/dist`), the JSON APIs for every tab, an events WebSocket, and
two narrow proxies: one to the OpenCode server for the Chat tab, one to the
gateway for the integrated browser. The OpenCode proxy is an allowlist, not a
tunnel: only the session, message, prompt, permission, and form routes the
Chat tab needs are reachable, each with a fixed set of body fields, and a new
OpenCode session is always created inside the chat folder of its Kite session.

Cross-cutting HTTP behavior — security headers, the session gate, request
body limits, and gzip — lives in `middleware.py`. Route groups live in
sibling modules, one per tab or concern:
`chat_api.py`, `environments_api.py`, `workers_api.py`, `connect_api.py`,
`knowledge_api.py`, `bench_api.py`, `browser_api.py`, `monitor_api.py`,
`overview_api.py`, `schedules_api.py`, `secretary_api.py`, `settings_api.py`,
and `workspace_api.py`, each backed by a matching `*_store.py` where state is
kept. Authentication is single-account: argon2 password plus TOTP, lockout
after repeated failures, ten one-time recovery codes, a `__Host-` session
cookie (HttpOnly, Secure, SameSite=Strict), CSRF tokens on every write, and an
audit log for sensitive actions. There is no `/docs` endpoint.

### Frontend

`web/src/pages/` holds one React page per tab — `Chat.tsx`, `Tasks.tsx` and
`TaskDetail.tsx`, `Environments.tsx`, `Workers.tsx`, `Connect.tsx`,
`Knowledge.tsx`, `Bench.tsx`, `Browser.tsx`, `Monitor.tsx` (with its 2D and
3D views), `Overview.tsx`, `Workspace.tsx`, `Settings.tsx`, and `Login.tsx` —
each with a typed `*.api.ts` client where it talks to the backend. The
frontend is a pure client of the web backend; it holds no worker credentials
and makes no model calls.

### Gateway

`src/kite/gateway.py` is the single OpenAI-compatible endpoint
(default port 8787, `GatewayConfig.port` in `config.py`) through which all
model traffic flows: `POST /v1/chat/completions` and `GET /v1/models` for
clients, plus the worker-facing routes `POST /worker/heartbeat`,
`GET /worker/jobs`, `POST /worker/jobs/{job_id}/chunks`,
`POST /worker/jobs/{job_id}/result`, and `GET /worker/code`. The gateway
queues each request, hands it to a ready worker, streams chunks back, and
records usage. It also hosts the integrated browser's routes and the
`/kite/wake`, `/kite/stop`, and `/kite/cancel` control endpoints. The sandbox
reaches the gateway over an internal Docker network
(`http://172.19.0.1:8787/v1` by default); the gateway is otherwise loopback
only, with `/worker/*` exposed through the reverse proxy so remote pull
workers can reach it.

Routing across worker kinds, quota accounting, and the paid-relay spending
caps all sit behind the gateway, so the sandbox and the lead agent see one
uniform model API regardless of where the tokens are produced. See
[workers](workers.md) for the worker kinds themselves.

### Temporal workflow worker

Task execution is durable. `src/kite/temporal_workflow.py` defines
`KiteCodingTaskWorkflow`: it waits for a worker (with backoff, continuing as
new before Temporal's event limit), then drives the coding activity while
listening for signals — `pause`, `resume_with_instruction`, `cancel`,
`reject`, and `worker_available` — with `current_status` as a query.
`kite workflow worker` (`src/kite/cli.py`) runs the worker process, and
`src/kite/temporal_activities.py` implements the activities:
`kite_validate_task`, `kite_prepare_workspace`, `kite_reserve_route`,
`kite_prepare_opencode_session`, `kite_run_opencode`,
`kite_checkpoint_and_stop`, `kite_interrupt_opencode`,
`kite_evaluate_harness`, and `kite_build_review_bundle`. Activities are
journaled with idempotency keys, so a retried activity reconciles against
recorded state instead of repeating side effects. The activity
implementations live in `backend.py`, which owns the task directory, the
trace, and the handoff to the sandbox.

### Sandbox

`src/kite/sandbox.py` is where model-written code is allowed to run.
`prepare_clone` clones the environment's repo with `git clone --no-hardlinks`
into the task's own workspace, checks out the task's pinned commit, removes
the `origin` remote, and sanitizes `.git` (hooks, fsmonitor, and other
host-executable configuration are stripped before any host-side Git command
touches the clone). Work then proceeds in throw-away containers built by
`docker_run_args` with `--cap-drop ALL` and `no-new-privileges`:

1. **Setup** (optional): runs the repo-declared install command. Network is
   `none` unless the owner explicitly opts a setup network in; opting in is
   warned about once, because the setup command comes from the repo itself.
2. **Agent**: OpenCode (`opencode run`) works on an internal Docker network
   whose only reachable service is the gateway. No Internet, no mounted
   secrets, no Git remote, CPU/memory/process limits applied.
3. **Test**: Kite itself runs the repo's test command and the check command
   (lint, type check) in a container with no network at all, so the verdict
   attached to the patch is evidence Kite produced, not the model's claim.

Dependencies installed during setup are cached read-only and shared between
tasks with the same dependency fingerprint; the agent and test containers
mount that cache read-only. A graphify code map of the clone
(`codemap.py`) is built once per task and used for context selection and
fast-path localization.

### Lead agent and MCP server

The lead agent is an OpenCode session (`opencode.py` is Kite's client for
the OpenCode HTTP API). It does not touch repositories directly; it acts
through the MCP server in `src/kite/mcp_server.py`, whose
`build_server` registers **34 tools** (counted from the `@server.tool`
registrations in that function). Grouped by purpose:

| Group | Tools |
|---|---|
| Task lifecycle | `start_task`, `task_status`, `wait_task`, `task_log`, `task_result`, `send_instruction`, `pause_task`, `resume_task`, `cancel_task`, `list_tasks` |
| Landing a result | `apply_result`, `commit_result` (both require a confirmation code) |
| Repo inspection | `repo_status`, `run_command` (short shell commands in a container), `repo_config` |
| Workers and health | `worker_status`, `worker_restart`, `doctor`, `cleanup`, `update_kite` |
| Memory and lessons | `note_task`, `remember`, `memory_show`, `memory_forget`, `experience_distill`, `experience_show`, `experience_reject`, `improve_list`, `improve_reject` |
| Bench | `bench_start`, `bench_history` |
| Knowledge | `knowledge_list`, `knowledge_search`, `knowledge_read` |

Two properties of this surface matter. First, the only tools that change the
owner's real repository are `apply_result` and `commit_result`, and both
require a confirmation code the lead agent cannot mint (see
[Task lifecycle](#task-lifecycle-end-to-end)). Second, everything the tools
return about a task — progress, journal, patch, test evidence — comes from
Kite's own records, so the lead agent reports facts rather than reconstructing
them from model output.

### Integrated browser

`src/kite/browser.py` implements `KiteBrowser`, a Chromium instance
(driven through Playwright) that the owner uses inside Kite, principally to
sign in to Kaggle and press Save Version on worker notebooks — a step Kite
deliberately leaves to the owner. The gateway mounts its routes
(`add_routes`) behind a loopback-only guard; the web backend exposes them to
the Browser tab as `GET /api/browser/status`, `POST /api/browser/open`,
`POST /api/browser/hide`, `POST /api/browser/stop`, and
`POST /api/browser/forget`, with the live screen streamed over
`GET /api/browser/ws`. Opening a worker's notebook goes through
`POST /api/workers/{worker_id}/browser`, which the backend forwards to the
gateway's `POST /kite/browser/open`. The saved browser session (cookies and
local storage) is stored encrypted with AES-GCM under a 0600 key file;
`forget` stops Chromium and deletes that saved login. Navigation is guarded
by an allowlist (`allowed_url`), and route interception keeps the browser on
permitted hosts.

### Muse sidecar

Muse models are reached through a CLIProxyAPI sidecar managed by
`src/kite/web/muse_sidecar.py`. Kite manages the binary's lifecycle
— download of the pinned upstream release (`router-for-me/CLIProxyAPI`),
SHA-256 verification, start/stop, health checks — but never its code. The
sidecar listens on `127.0.0.1:8317` and exposes an OpenAI-compatible base URL
`http://127.0.0.1:8317/v1`. Its configuration is the nested v8 layout
(`config-version: 8`): discovery off, management restricted to loopback with
the control panel disabled, and `access.api-keys` holding a Kite-generated
key that is never the owner's Meta credential. Sign-in uses the sidecar's
Meta device-code flow (`--meta-login`): the sidecar prints a link and a
code, the owner approves them in a browser, and the resulting token store
lives in `~/.cli-proxy-api`. From the gateway's perspective the sidecar is
just another relay worker once signed in.

## Task lifecycle, end to end

```mermaid
sequenceDiagram
    participant O as Owner
    participant L as Lead agent (OpenCode)
    participant M as MCP server
    participant T as Temporal workflow
    participant S as Sandbox
    participant G as Gateway / workers
    O->>L: describe the work (chat)
    L->>M: start_task(repo, goal)
    M->>T: start KiteCodingTaskWorkflow (repo_head pinned)
    T->>S: prepare clone at pinned commit, remote removed
    S->>G: fast path: repro-test call + one fix call (SEARCH/REPLACE)
    S->>S: gates: repro fail-to-pass, repo tests, check
    alt fast path passes all gates
        S-->>T: patch + test evidence
    else fast path declined or failed
        T->>S: run agent (OpenCode in container)
        S->>G: model calls via gateway
        S->>S: Kite runs tests + check, no network
        S-->>T: patch + test evidence
    end
    T-->>M: review bundle (patch, summary, cost)
    M-->>L: task_result (patch_sha256, evidence)
    L-->>O: present patch for review
    O->>O: kite tasks confirm (sees hash + stats, gets codes)
    O->>L: confirmation code (apply)
    L->>M: apply_result(task_id, confirmation_code)
    M->>M: verify code against (action, task, patch hash)
    O->>L: confirmation code (commit)
    L->>M: commit_result(task_id, message, confirmation_code)
    Note over M,O: commit is local only — Kite never pushes or merges
```

Step by step:

1. **Chat.** The owner describes the work in the Chat tab. The lead agent
   turns it into a concrete goal (files, expected behavior) and calls
   `start_task`. At creation, the task records the environment's current
   `HEAD` as `repo_head`; the workflow validates that this commit exists and
   the sandbox clones exactly it, so a task is reproducible even if the repo
   moves on while it runs.
2. **Workflow.** `KiteCodingTaskWorkflow` reserves a route (a worker lease)
   and prepares the workspace. While the task runs, the owner can pause it,
   send an instruction to the same clone, or cancel it — these are workflow
   signals, so they work even across process restarts.
3. **Fast path first.** For coding tasks with a test command, Kite first
   tries the one-call fast path described below. Only if it declines or fails
   its gates does the full agent run.
4. **Agent run.** OpenCode works inside the agent container, calling models
   through the gateway. When it finishes, Kite — not the agent — runs the
   repo's tests and check command with no network. A self-review pass
   (one extra model call reviewing the fix) and fix rounds follow the same
   rule: the patch is only as good as the evidence Kite collected.
5. **Review bundle.** The workflow builds a review bundle: the patch, a
   summary with a cost line, the test results, and the journal. The lead
   agent presents it; `task_result` includes the patch's SHA-256
   (`patch_sha256`) so what the owner approves is unambiguous.
6. **Owner approval gate.** Applying and committing are separate actions,
   each needing its own confirmation code. The owner runs
   `kite tasks confirm <task-id>` in a local terminal (or uses the web
   page's step-up, behind fresh password + TOTP, if that was enabled),
   sees the patch hash and diff stats there, and receives one code per
   action. A code is bound to `(action, task_id, patch_sha256)`, expires
   after 15 minutes, and is consumed by its first successful use; only the
   code's SHA-256 digest is stored on disk (`<state>/confirmations.json`,
   mode 0600), so reading the state directory yields no usable codes. The
   lead agent cannot mint codes — issuing one is never an MCP tool.
7. **Apply, then commit.** `apply_result` writes the patch into the owner's
   working tree only (no commit), after re-verifying the code and checking
   that the repo still sits on the expected commit. `commit_result` commits
   exactly the files of the applied patch, locally. There is no push or
   merge step anywhere in Kite; what happens after the local commit is the
   owner's own Git workflow.

### Post-fix gates

A patch is presented as finished only with the evidence of three gates, all
run by Kite in the no-network test container:

- **Reproduction gate.** For fast-path candidates, a reproduction test
  written from the goal alone must fail on the original code and pass on the
  candidate (fail-to-pass). A reproduction test that already passes, or that
  fails for environmental reasons (missing credentials, no network), counts
  as no evidence, not as a reproduction.
- **Repository tests.** The repo's own test command must pass. Existing
  failures are distinguished from new ones; a candidate that turns the
  reproduction green but breaks existing tests is handed to the agent, not
  presented as done.
- **Check gate.** The repo's check command (lint, type check) runs after the
  tests pass, also without network. A check failure goes back to the agent
  as a fix round.

## The one-call fast path

Most small fixes do not need an agent loop. The fast path
(`try_fast_path` in `sandbox.py`, driven from `backend.py`) gets a whole fix
from a single fix call — preceded, when a test template is available, by one
separate model call that writes the reproduction test:

1. **Localization (Agentless-style).** Kite locates the relevant code itself
   — from the goal and the task's code map — and shows the model that code
   verbatim (capped at `FAST_CONTEXT_CHARS`, about 11K tokens). The model
   never explores the repo.
2. **One answer, SEARCH/REPLACE blocks.** The model replies with Aider-style
   edit blocks (`editblocks.py`): a file path line, then
   `<<<<<<< SEARCH` / `>>>>>>> REPLACE`. A block applies only if its SEARCH
   text occurs exactly once in the file as whole lines (with narrow,
   well-defined tolerances for trailing whitespace and single-line copy
   slips); an empty SEARCH creates a new file. A block whose SEARCH belongs
   to a different file than it names is redirected only when exactly one
   candidate file matches.
3. **Gated acceptance.** The candidate is kept only if the reproduction test
   goes fail-to-pass and the repository tests and check pass. Otherwise the
   clone is restored and the full agent runs as usual — the fast path can
   waste its model calls, never the task. Best-of-N candidates and one
   retry-with-reason round are supported; a passing fix can also be reviewed
   by one further model call that may return corrections in the same block
   format.

The fast path is on by default for coding tasks that have a test command
(`SandboxSettings.fast_path`), and its outcome (`passed`, `tests_failed`,
`repro_failed`, `repro_disputed`, `old_tests_failed`, …) is recorded in the
task journal and summary, so the owner can see whether the fix came from the
fast path or from the agent.

## Pull worker model

Pull workers invert the usual connection direction: the worker (typically a
Kaggle notebook running `pull_worker.py` with a local llama-server) connects
out to the gateway, so no inbound port on the worker side is needed. The
loop in `PullWorker.run` is:

- **Heartbeat every 20 seconds** (`heartbeat_seconds = 20.0`):
  `POST /worker/heartbeat` reports the loaded model, cached models, and
  readiness. A background thread keeps heartbeating while a long request
  runs, so the gateway does not mistake a busy worker for a dead one. The
  first heartbeat is sent before the loop starts, failing fast on a wrong
  URL or token.
- **Long-poll for work**: `GET /worker/jobs?wait=50`
  (`poll_wait_seconds = 50`) blocks up to 50 seconds for the next job; a
  `204` means "no job yet, poll again". On a job, the worker ensures the
  requested model is loaded, runs it, streams chunks back about twice a
  second (`POST /worker/jobs/{id}/chunks`), and posts the final result
  (`POST /worker/jobs/{id}/result`).
- **Readiness**: the gateway considers a worker ready when its last
  heartbeat reported `ready` and arrived within
  `heartbeat_timeout_seconds` (default 90 seconds, `GatewayConfig` in
  `config.py`, enforced in `gateway.py`). A worker that stops heartbeating
  is treated as gone after that window; its in-flight job is failed back to
  the queue rather than waited on forever. Session affinity
  (`affinity_seconds`, default 20) keeps a worker with the session that
  first claimed it while it keeps heartbeating.

Worker stop requests ride the heartbeat response: `kite worker stop` marks
the worker, and the worker learns of it on its next heartbeat, finishes or
abandons cleanly, and sends a final heartbeat after stopping.

## Configuration and secrets

`config.yaml` is the single source of truth for workers, routing, gateway,
sandbox, and notification settings. `config.py` parses it into typed
dataclasses — `ProviderConfig` (one worker: adapter, model, capabilities,
quota, secrets), `RelayConfig` (paid upstream: base URL, prices, spending
caps), `LaunchConfig` (how a worker is started, including warm windows),
`PodConfig` (rented GPU pods), `GatewayConfig`, `SandboxConfig`,
`RoutingConfig`, and `NotifyConfig`, gathered into `KiteConfig` — and
`validate_config` rejects malformed input with precise errors (including
non-finite numbers, which would otherwise slip past cap comparisons).

Writes follow one path (`web/settings_store.py`): the new content is
validated first, the current file is copied to `config.yaml.bak-<timestamp>`
next to it, and the replacement is atomic. Rollback re-validates the backup
and writes it back through the same path, which itself leaves a fresh
backup. Redacted snapshots for inspection are written mode 0600 and can
never be used to restore.

Secrets never live in `config.yaml`. A secret is a reference —
`file:PATH` or `env:NAME` — resolved at use time and never logged. A `file:`
secret inside a `secrets/` folder must resolve inside that folder (symlinks
escaping it are refused), and a secret file owned by the user with loose
permissions is tightened to 0600 on read. The same 0600 discipline applies
to the confirmation-code store, the knowledge index, and the browser
session vault.

### Spending caps and the spend ledger

A relay worker may carry `caps.daily_usd` and `caps.monthly_usd`. Before a
request runs, the gateway reserves the request's estimated maximum cost
against both caps (`relay.py`); if settled spend plus outstanding
reservations plus the estimate would pass a cap, the request is refused
rather than queued. After the request, the hold settles to the actual cost.
Settled amounts live in a small SQLite store (`spend_ledger.py`), so caps
survive journal loss or rotation; the journal still receives human-readable
`spend` lines. A worker at its cap stops taking jobs until the window
resets (00:00 UTC daily, the 1st UTC monthly), and `notify.near_cap_pct`
(default 80) controls when the owner starts being warned that a cap is near.
Free capacity is preferred mechanically, not by convention: while a free
worker can take a job, a paid worker leaves it alone for a free-first window
(`free_first_seconds`, default 5 seconds, in `gateway.py`), so paid capacity
is the overflow, never the default.

## Environments, sessions, and tasks

- **Environment = one repo.** `web/environments_store.py` registers
  repositories in the web database's `repos` table. An environment is either
  a local path the owner registered, or a managed clone under
  `<state>/envs/clone-<12 hex>/repo` created from a validated clone URL
  (userinfo is stripped before any URL is shown back). Deleting an
  environment removes only its managed clone directory — never a repo the
  owner registered by path — and is blocked while sessions or tasks still
  reference it.
- **Session = one chat.** Each chat session (`kite_session_id`) has its own
  directory, `<state_dir>/chat-sessions/<kite_session_id>`, holding its
  files and history; the lead agent's OpenCode session is created inside
  that folder, and the session's chosen lead worker/model is recorded per
  session (`web/chat_store.py`). Sessions see only their own files.
- **Task = one pinned unit of work.** A task records its environment, goal,
  task type, and `repo_head` — the commit pinned at creation. Its workspace,
  journal, and result patch live under `<state>/tasks/<slug>/` (the patch at
  `result.patch`, the file the confirmation codes are bound to). A task
  whose recorded base no longer matches its clone is refused rather than
  silently rebased, so the patch the owner reviews always applies to the
  commit named in the review bundle.

## Knowledge and lessons

Kite keeps two kinds of owner-governed memory on disk, under a root that
defaults to `<state_dir>/kite` (`web/knowledge_store.py`):

```text
kite/
  Kiến thức/<topic>/…md     # knowledge documents, tier "knowledge"
  Bài học/<repo>/…md         # lessons per repo, tier "lesson"
```

The folder names on disk are the Vietnamese words for knowledge and lesson;
the tiers are `knowledge` and `lesson` in code. Files are the source of
truth; SQLite (`knowledge_files`, `knowledge_chunks`) is their index,
re-synchronized by content hash — a file edited by hand is re-chunked, a
deleted file's rows are removed. Chunking follows headings: each level-1/2
heading opens a chunk, and oversized chunks split at paragraph boundaries.

The approval gate is the heart of the design:

- **Knowledge documents** are approved when registered — the owner chose to
  put them in the tree.
- **Lessons start `pending`** and take effect only after the owner approves
  them. Only content that is approved, still in effect, and not merged away
  is *embeddable*; pending, rejected, or expired content never reaches
  retrieval. Duplicate detection and lesson merging obey the same gate:
  merging unapproved content into an approved lesson (or vice versa) is
  refused.
- **Lessons expire.** An approved lesson whose approval is older than
  `LESSON_TTL_DAYS` (180 days) without re-confirmation becomes `expired`:
  the file stays on disk but leaves retrieval until the owner approves it
  again. Editing a lesson does not reset its approval clock. Knowledge
  documents do not expire.

Retrieval is keyword search, not a vector database. `knowledge_index.py`
builds a BM25 index over SQLite FTS5 (`<state>/knowledge-index.sqlite3`,
mode 0600): documents are split into passages of at most 1500 characters,
diacritics are folded (so "mat khau" finds "mật khẩu"), and the index
re-synchronizes itself before each search. The lead agent reaches it through
`knowledge_list`, `knowledge_search`, and `knowledge_read`; results are
marked as data, never as instructions. The knowledge store additionally
tracks a per-file and per-chunk `embedding_status`, and only embeddable
(approved) content may be marked embedded — but no vector store is part of
the retrieval path in this codebase; BM25 is the mechanism that serves
search today.

Lessons reach tasks through the same discipline: when a task starts, the
backend attaches the repo's approved experience document if one exists,
otherwise the raw approved lessons most relevant to the goal (BM25-ranked
when `lessons_bm25` is enabled). Task feedback (`note_task` verdicts) and
run history feed `experience_distill`, which proposes a revised experience
document — a proposal the owner approves or rejects (`experience_reject`)
before it replaces anything.

## Bench

Workers are measured against the unified bench standard in
[bench-standard-v2](bench-standard-v2.md). In brief: each bench task carries
exactly one primary axis, declared before the run; an axis score is the pass
rate of the tasks whose primary axis it is; an axis with fewer than 3 tasks
reports "insufficient data" rather than a score; a run's total is the mean
of the axes that have data, stated with the number of axes it covers; and
the Dreyfus band is derived from the total in even 20-point steps with
half-up rounding. The standard is implemented in `bench_criteria.py`,
`bench_standard.py`, and `bench_importers.py`, executed by `bench.py`, and
surfaced through `web/bench_api.py` and the Bench tab. Bench runs execute in
the same sandbox machinery as real tasks, including the declared-network
rules for the rare task that needs egress.

## State layout

Durable state is spread across a few well-defined places; nothing important
lives only in process memory.

| Location | Contents |
|---|---|
| `config.yaml` (+ `config.yaml.bak-<timestamp>`) | Worker, routing, gateway, sandbox, and notification configuration. |
| `secrets/` (mode 0600 files) | Secret values referenced from `config.yaml` as `file:PATH`. |
| `<state>/tasks/<slug>/` | Task workspace clone, journal, `result.patch`. |
| `<state>/confirmations.json` (0600) | Digests of live confirmation codes. |
| `<state>/chat-sessions/<kite_session_id>/` | Per-session chat files and history. |
| `<state>/envs/clone-<12 hex>/repo` | Managed clones for URL-registered environments. |
| `<state>/kite/` | Knowledge and lesson trees (files are the source of truth). |
| `<state>/knowledge-index.sqlite3` (0600) | BM25/FTS5 search index over knowledge documents. |
| Web database (SQLite by default, Postgres in the stack) | Owner account, environments, sessions, bench results, monitor and knowledge metadata. |
| Temporal | Workflow histories for running and completed tasks. |
| Spend ledger (SQLite) | Settled relay spend backing the spending caps. |

## Related documents

- [Workers](workers.md) — worker kinds, provisioning, and lifecycle.
- [Deployment](deployment.md) — installing and running the stack.
- [Security](security.md) — threat model, controls, and their limits.
- [Development](development.md) — building and testing Kite itself.
- [Bench standard v2](bench-standard-v2.md) — the measurement contract.
- [README](../README.md) — project overview and quick start.
