# Kaggle worker scheduler prototype

This directory contains Kite's provider-neutral control plane for scheduling isolated coding tasks to model workers. Local verification uses fake workers and temporary SQLite databases only.

## Local behavior

- The SQLite store is the durable queue and stores one quota/policy record per worker owner.
- A worker can claim a task only when its owner is authorized, the policy gate is approved, status/quota observations are fresh, and role/model, concurrency, and estimated quota checks pass.
- Claims create leases and reserve quota atomically. Heartbeats extend leases; failures and expired leases can requeue tasks; cancellation and result settlement are idempotent.
- Task records pin a repository HEAD and branch. Checkpoints preserve task ID, branch, HEAD, completed/pending steps, and last tool result so a replacement worker can resume without the old provider session ID.
- Returned patches are validated into a `ReviewBundle`. The integration layer does not inspect or mutate a Git checkout, apply a patch, run commands, or push. The user remains the approval gate for repository changes and pushes.

## Local CLI

Run commands from the project root. The default state file is `scheduler.sqlite3` beside the selected config (`.kite/config.yaml` by default); pass `--db <path>` before the command to select another SQLite file. On EC2, point `--config` at `/var/lib/kite/kite/config.yaml` to keep scheduler state on EBS. The installed `kite` command is equivalent to `python -m poc.kaggle_worker.cli`.

```powershell
python -m poc.kaggle_worker.cli task add --goal "Fix parser edge case" --repo-head <git-head> --estimate-gpu-seconds 900
python -m poc.kaggle_worker.cli task list
python -m poc.kaggle_worker.cli task show <task-id>
python -m poc.kaggle_worker.cli task prepare <task-id> --repo <clean-local-repo>
python -m poc.kaggle_worker.cli task cancel <task-id>
```

Operator config is schema-versioned YAML or JSON. `kite provider validate` validates references without resolving secret values; `kite provider refresh` reports providers as unknown until a live adapter is registered, never starts provider workloads, and never enables one. `kite setup --secret-name <NAME>` captures one local value without echoing it and writes a `file:` reference under the config directory with mode `0600`. `kite doctor` checks that Kite really works on this machine (systemd services, gateway and connected workers or their autostart state, Temporal reachable, Kite's ports not listening on public addresses, Docker with the sandbox image and internal network, secret files present and 0600, free disk, graphify, OpenCode, the Kaggle CLI when autostart is on) and prints the command to run for each problem; `--json` for scripts, exit code 1 when something fails. Temporal workflow commands are `kite workflow start|status|pause|resume|cancel`; start takes the pinned task inputs and the other actions accept a workflow ID. Set `--config <path>` before the command to select a config file.

The `kaggle` adapter is a disabled config stub. Validation and refresh do not invoke Kaggle. `kite provider enable` intentionally fails until an actual adapter implementation and its policy/interaction review are installed; entering a token alone does not make Kaggle execution available.

`task add` only queues a pinned task. `task prepare` checks that the source repo is clean and at the pinned HEAD, creates a sibling Git worktree on the task branch, and writes an initial checkpoint beside the SQLite state. Repeating it resumes the matching workspace even if the original checkout later advances. It does not register or start a model provider. To validate a result file and print a review bundle:

```powershell
python -m poc.kaggle_worker.cli review result worker-result.json --expected-head <git-head> --expected-task <task-id> --expected-lease <lease-id> --expected-worker <worker-id>
```

The review command rejects mismatched task/lease/worker/HEAD metadata. Its JSON output contains the patch and summary for human inspection; it does not apply the patch or push it.

## Local verification

Run from the project root:

```powershell
python -m pytest tests/poc/kaggle_worker -q -p no:cacheprovider
```

Tests use fake clocks, fake providers, and temporary local SQLite/checkpoint files. They do not contact Kaggle or consume GPU quota.

## Ubuntu EC2 bootstrap

Use a fresh Ubuntu 22.04/24.04 EC2 host. Attach/mount persistent EBS storage at `/var/lib/kite` (or set `KITE_DATA_DIR` to its mount path) with at least 20 GiB free. Configure Git access to the private repository before cloning. The bootstrap installs missing system prerequisites, Docker Engine/Compose from Docker's official apt repository, uv with Python 3.12, the project dependencies from `requirements.txt`, OpenCode, and the pinned Harness² checkout. No AWS resources or permissions are changed by this repository.

```sh
git clone https://github.com/<OWNER>/<PRIVATE_REPOSITORY>.git kite-coding-agent
cd kite-coding-agent
KITE_DATA_DIR=/var/lib/kite bash poc/kaggle_worker/bootstrap.sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml setup
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml doctor
```

The first command is used on a clean Ubuntu image because `make` itself may not be installed yet. After bootstrap installs it, `make bootstrap` is the convenient repeatable entry point; it runs the same script. The only interactive follow-up is `kite setup` when entering a provider secret.

The bootstrap rejects unsupported OS versions, low free disk space, and conflicting Harness² state. It creates an isolated `.venv`, checks out Harness² at a fixed Git commit, creates an empty-provider config and EBS-backed scheduler/checkpoint/evaluation/log directories without overwriting existing config, writes a fresh PostgreSQL password to `deploy/.env` with mode `0600`, and starts only PostgreSQL, its one-shot Temporal schema initializer, and Temporal. The optional Temporal UI is not started. Rerunning the bootstrap preserves the config, secret file and database volume. It never provisions AWS, changes IAM/firewall settings, runs Kaggle or pushes to GitHub.

When a local credential is ready, capture it without terminal echo and keep the returned `file:` reference for the provider config:

```sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml setup --secret-name KAGGLE_TOKEN
```

This only stores the value locally with mode `0600`; it does not configure or enable Kaggle. Kaggle remains a validation-only schema stub until the supported notebook request/response, cancellation, quota and credentials path is implemented and reviewed. `provider validate` checks the schema and registered adapter metadata; `provider refresh` invokes only registered adapters named in config and reports unregistered adapters as unknown; `provider enable` requires a registered live implementation. New adapter IDs can be registered in code without changing the config/task schema. After an adapter package is installed and configured, use:

```sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml provider validate
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml provider refresh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml provider enable <provider-id>
```
## Task-type dispatcher

Each task carries a `task_type` (`coding`, `analysis`, `review`, `vision`, `docs`, …) and optional required capabilities. The dispatcher keeps only eligible workers (idle capacity, owner policy, fresh heartbeat, quota, every required capability), then scores each (worker, model) pair:

```text
score = quality(task_type, model) - swap_penalty_per_second * load_seconds(worker, model)
```

`load_seconds` is 0 when the worker already has the model loaded, `load_seconds_cached` when the model is on the worker's disk, and `load_seconds_cold` otherwise. Ties go to the less-loaded worker. A pinned `--model` skips scoring. Configure it in `config.yaml`:

```yaml
providers:
  - id: kaggle-han
    adapter: opencode          # until the Kaggle pull-worker lands (phase 2)
    enabled: true
    owner: han
    model: qwen3.6
    models: [devstral]
    capabilities: [coding, vision]
    quota: {gpu_seconds: 108000, concurrency: 1}
routing:
  swap_penalty_per_second: 0.0005
  load_seconds_cached: 60
  load_seconds_cold: 600
  model_skill:               # replace with scores measured on your own tasks (Harness²)
    coding:   {qwen3.6: 0.75, devstral: 0.65}
    analysis: {qwen3.6: 0.70, devstral: 0.60}
```

`kite bench apply <results.json>...` turns bench results into `routing.model_skill` scores. It is a dry run unless `--write` is given, which keeps a backup of the config.

- A score now moves only when the run shows a real difference. For each task type, the model that leads it now is compared task by task with every measured model, on the tasks both ran: McNemar's exact test, or with repeated runs the 95% interval of the per-task difference.
- Another model's score changes only when it differs significantly from the leader's. The leader's own score changes only when some model beat it significantly.
- A task type with no score yet takes every measurement. When the leader is not in the run, nothing changes for that type (run the bench with the leader too).
- Each decision is printed (changed or kept, and why: tasks compared, p or interval). `--force` writes every measured score anyway.

The cascade tries stronger models in turn when a cheap one fails Kite's tests:

```yaml
routing:
  cascade:
    coding: [qwen3.6, muse-spark-1.3, claude-sonnet-5.5, claude-opus-5.5]   # cheap to strong
  cascade_max_seconds: 1800   # default
  cascade_max_usd: 1.0        # default, per task
```

- Off by default (no `cascade` key). Only `coding` is accepted, because the cascade is judged by Kite's tests: it runs for coding tasks that have a test command.
- When the routed model's one-call fast fix fails Kite's tests, the next model in the list (the one after the routed model, or the whole list when the routed model is not in it) writes a fast fix, and so on. The first passing fix ends it. After the last model the agent takes over on the routed model, as before.
- No next model is asked when the fast fix left a candidate for the agent (it passed the repository's tests but disagrees with part of the reproduction test, or it broke existing tests), or when Kite found no code to fix.
- A step goes through the gateway to any worker that serves that model, not pinned to the task's worker. It is meant for API workers. A Kaggle model in the list can make a worker swap models.
- Two caps are checked before each step: the time since the first fast fix (`cascade_max_seconds`) and the USD the task already spent on API workers (`cascade_max_usd`, from the spend journal). Past either, no next model is asked and the summary says which cap stopped it.
- Each step is a `cascade_step` line in the task's trace. `result.json` and the task's journal line carry `cascade` (model and outcome of each step) and `cascade_stopped` when a cap stopped it. The summary names the model that wrote the fix.
- The repository's code goes to the models in the list: list only models you accept sending it to. Keep it on only if `kite bench compare` (runs without and with it, on the same tasks) shows the pass rate is not significantly worse and time or cost goes down.

Another model can do the one-call review:

```yaml
sandbox:
  review_model: claude-opus-5.5   # default '' = the model that wrote the fix
```

- Off by default (empty). The one-call review (after a passed fast fix, or a small agent patch whose tests pass) then goes to this model instead of the one that fixed. Like a cascade step it goes through the gateway to any worker that serves the model, not pinned to the task's worker, and with the task's tag, so its USD counts in the task's spend and in the bench.
- Pick a model of another family than the ones that write fixes (for example Claude reviewing a Qwen or Muse fix), on an API worker: a Kaggle model there may wait for a worker or make one swap models.
- As before, the reviewer's corrections are kept only if the tests and the check still pass.
- When the review cannot be asked (the worker is down, at its cap, the model is not served) or its answer cannot be applied, the fix stands unreviewed and the outcome is `review: failed`. This also holds without `review_model`: such a review used to be counted as `unchanged`. The summary says the review did not run.
- `result.json` and the task's journal line carry `review_model` when another model reviewed; the trace's `review_start` line has `model`, and agent.log names the reviewer.
- The repository's code goes to the reviewer's provider. Real tasks read the setting when the workflow worker starts (`sudo systemctl restart kite-workflow-worker`, on Compose `sudo kite-stack restart worker`); `kite bench run` reads it when it starts. Measure before keeping it: a bench run on the 34 polyglot exercises without it and one with it, then `kite bench compare <run without>... --vs <run with>...` (pass rate, time, USD).

Register configured providers in the scheduler store (safe to rerun; consumed quota and heartbeat state are kept), then queue work with a type:

```sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml provider sync
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow start --task-id a-1 --goal "Analyse the parser" \
  --repo "$PWD" --repo-head "$HEAD" --branch agent/a-1 --task-type analysis
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow wake a-1   # re-check for a worker now
```

`workflow start` now queues the task in the scheduler store before starting the workflow. A waiting workflow re-checks for a worker with backoff (15 s doubling to 5 min) or immediately on `workflow wake`, and continues as new every 200 checks so its Temporal history stays bounded. A completed task is charged at least its lease's wall time, because Kaggle bills session time.

Kaggle activation requires, at minimum, a verified supported interactive notebook request/response path, result retrieval, cancellation, one-account quota accounting, and documented credential ownership. Each gate needs a local fake-backed integration test and a policy review before the hard disable can be removed. Adding a token alone does not pass this gate.

To submit a durable Temporal workflow, ensure the Temporal worker process for the configured task queue is running, then pass a pinned HEAD and isolated branch:

```sh
HEAD="$(git rev-parse HEAD)"
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow start --task-id example-1 --goal "Inspect the project and propose a change" --repo "$PWD" --repo-head "$HEAD" --branch agent/example-1 --capability coding
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow status example-1
```

The current repository contains the Temporal worker construction API and activity contracts; a configured production worker/provider backend is still required before coding workflows can execute. The bootstrap intentionally does not launch an unconfigured worker. The local task/review CLI remains available for queue and review-bundle operations.

Local queue and review commands:

```sh
HEAD="$(git rev-parse HEAD)"
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml task add --task-id review-1 --goal "Inspect the parser" --repo-head "$HEAD" --estimate-gpu-seconds 900
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml task prepare review-1 --repo "$PWD"
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml review result worker-result.json --expected-head "$HEAD" --expected-task review-1 --expected-lease <lease-id> --expected-worker <worker-id>
```

Stop the control plane without deleting PostgreSQL history or EBS state:

```sh
docker compose --env-file deploy/.env -f deploy/compose.yaml down
```

To roll back, stop the services with the command above and restore the previous Kite checkout/config from your own backup. The PostgreSQL named bind path and `/var/lib/kite` are left in place; never use `docker compose down --volumes` for rollback.

## Kaggle pull workers (gateway)

Kaggle cannot accept inbound connections, so workers pull work. `kite gateway serve` exposes an OpenAI-compatible API on loopback (`http://127.0.0.1:8787/v1`, used by OpenCode) and a worker API (`/worker/*`). Caddy publishes only `/worker/*` over HTTPS; every worker authenticates with its own token.

1. Open ports **80 and 443** in the EC2 security group (80 is used once by Let's Encrypt).
2. Add a provider with `adapter: pull` and a gateway block to `/var/lib/kite/kite/config.yaml`:

```yaml
providers:
  - id: kaggle-han
    adapter: pull
    enabled: true
    owner: han
    model: qwen3.6
    models: [devstral]
    capabilities: [coding, vision]
    quota: {gpu_seconds: 108000, concurrency: 1}
    secrets:
      worker_token: file:/var/lib/kite/kite/secrets/worker_token_kaggle-han
gateway:
  public_url: https://1-2-3-4.sslip.io      # EC2 public IP with dashes
  aliases:
    qwen3.6-fast: {model: qwen3.6, params: {chat_template_kwargs: {enable_thinking: false}}}
routing:
  swap_penalty_per_second: 0.0005
  load_seconds_cached: 100     # measured on Kaggle 2xT4
  load_seconds_cold: 200       # download (~90 s) + load
```

3. Create the worker token (printed once; store it as the Kaggle secret `KITE_WORKER_TOKEN`), sync the store, start HTTPS and the gateway:

```sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml worker token kaggle-han
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml provider sync
KITE_GATEWAY_DOMAIN=1-2-3-4.sslip.io sudo -E docker compose -f deploy/gateway.compose.yaml up -d
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml gateway serve
```

4. In the Kaggle notebook run everything up to "Worker mode"; it heartbeats and waits for jobs. Check from EC2 with `curl -s 127.0.0.1:8787/status`.
5. Point OpenCode at the gateway: `kite gateway opencode-config` prints the block for `opencode.json`.

`qwen3.6-fast` is the same model with thinking disabled, for chat and simple tool steps. `GET /status` lists each worker's models, whether it is alive, and what it has loaded; `kite sandbox run` checks it first and stops immediately when no live worker serves the model, instead of waiting for the job timeout.

### Autostart (Kite runs the notebook)

With `launch` on a pull worker, nobody has to open the notebook. Kite starts it only for you in the chat: when the chat opens (`kite mcp serve` starts), when a chat message or a task started from the chat finds no connected worker for its model, or on `kite worker start`. A bench run, a task started from the command line or any other caller never starts a notebook (the GPU quota is spent only when you are there): a bench run says how to start the worker and waits for it. To start, the gateway pulls the owner's notebook metadata from Kaggle (attached datasets and settings stay as set in the Kaggle UI), puts this repository's `kaggle_model_worker.ipynb` in its place with `KITE_LAUNCH` filled in, and pushes it as a new version that runs on GPU T4 x2 ("Save & Run All"). The run loads the requested model first, skips the sample task, and ends after `idle_minutes` without a job so the weekly GPU quota is not spent idle. While a start has not connected, the gateway asks Kaggle every minute what the run is doing: queued (Kaggle has not given it a GPU yet, which Kite cannot speed up), running (loading the model), or stopped, which is reported at once with Kaggle's failure message. The push carries no session-timeout flag, like "Save & Run All" in the UI. Opening that notebook by hand later runs it as a manual run (`KITE_LAUNCH` is ignored in interactive sessions and once the run's start window has passed). A worker that is heartbeating (also while it swaps models) is never started twice; right after a gateway restart Kite waits one heartbeat timeout for running workers to reconnect.

```sh
kite worker autostart kaggle-han --kernel <kaggle user>/<notebook slug>   # asks for the Kaggle API token (hidden), 0600 file
sudo systemctl restart kite-gateway
kite worker start kaggle-han      # or just open the chat / start a task
kite worker status                # one line per worker; while starting: Kaggle queued/running and for how long (--json: full report)
kite worker stop kaggle-han       # finish the current job, then end the Kaggle session
```

The Kaggle CLI (`.[kaggle]` extra) gets `KAGGLE_API_TOKEN` as the path of the secret file, in its own environment and a temporary config folder. Worker token: `launch.token: per-launch` (the default) writes a fresh token into the pushed (private) notebook; the gateway keeps only its SHA-256 and accepts it until that run's time is up (`max_hours` + 30 min) or the next start. Kaggle does not give Secrets to a version pushed through the API (the Secret read fails with HTTP 400), so `kaggle-secret` works only for runs saved on kaggle.com; `kite doctor` warns about it. `/kite/*` answers loopback callers only and is not published by Caddy.

Kaggle's queue: a version pushed through the API can wait in Kaggle's queue for hours while "Save Version" pressed on kaggle.com starts at once (22 Nov 2026: version 11 pushed by Kite waited 200+ minutes, version 12 saved by hand at the same moment ran at once; same environment, same GPU). So Kite treats your click as the quick way: after 3 minutes in the queue it sends an ntfy notification with the notebook's link (`kite notify setup`), `kite worker status` and the chat say the same, and a chat message that no worker can answer gets that status line at once instead of hanging. Saving a version by hand replaces Kite's queued one (Kaggle cancels it). If Kite's run starts anyway after a session you started is connected, the gateway tells it to stop (one Kaggle session per worker: `X-Kite-Session`). A run saved by hand ("Save Version", a batch run) also ends after `MANUAL_IDLE_MINUTES` (30) without a job; a session opened in the editor runs until you stop it. A run that stops before connecting is reported with the error line of its Kaggle log; after two such runs in a row Kite stops pushing until `kite worker start <id> --force`. Every push, start, connect and failure goes to the journal (`launches`), and so does a run you saved by hand once it connects; `kite journal summary` shows how long Kaggle queued the runs and how many connected after a push (`connected`) or after your click (`connected_by_hand`).

One task at a time per worker: the second request slot (`--parallel 2 --kv-unified`) is for the person chatting; another task's requests wait. The chat keeps 48K of a 128K window and a task's agent 80K, so both fit the shared KV cache; a request that still runs out of room next to another one is run again alone. Requests waiting for a worker that is being started do not expire after `job_timeout_seconds` (up to 4 hours).

Streaming: when a client asks for `stream: true` (OpenCode always does), the worker reads the answer from llama-server as it is generated and posts its chunks to `POST /worker/jobs/<id>/chunks` about twice a second; the gateway passes them on as SSE, so the chat shows the model's thinking and answer as they come instead of all at once at the end. If the person closes the chat, the gateway refuses the next batch and the worker stops generating. A streamed answer is never retried on another worker (the client already has part of it): a worker that dies mid-answer ends the request with an error. A notebook without streaming (imported before this change) still works: its whole answer is replayed as before. Re-import `kaggle_model_worker.ipynb` to get streaming.

A worker can be kept up during chosen hours, so the first question of the day does not wait for the notebook to start. It is off by default (no window).

```sh
kite worker warm kaggle-han --days 1-5 --from 08:00 --to 11:00 --min-quota-hours 6   # then restart kite-gateway
kite worker warm kaggle-han --off
```

This sets `launch.warm` in `config.yaml`; the gateway reads it when it starts (`sudo systemctl restart kite-gateway`, on Compose `sudo kite-stack restart gateway`). Days are ISO weekdays (1 = Monday). Times are Asia/Bangkok, like the scheduler, and a window ends the same day. Inside the window the gateway starts the worker when it is not up, the same way a request does. First it reads the weekly GPU hours left (`kaggle quota -v`), at most every 10 minutes. Below `--min-quota-hours` it does not start the worker and writes one `warm_skipped` line in the launches journal that day. With the worker's autostart switch off on the web page, it does not start it either. Outside the window nothing changes: a notebook ends after `idle_minutes` without a job. Inside the window, Kite starts it again if it ended. To judge it, `kite journal summary` shows `autostart.warm_starts`, `autostart.warm_skipped` and `gateway.first_chat_wait` (how long each day's first chat request waited for a worker); compare weeks with and without a window, with the GPU hours left that `kite doctor` reads. `kite doctor` lists the window as a "giữ ấm" line.

### API workers (Kite calls the provider)

A worker can also be an API Kite calls itself (`adapter: relay`, see `relay.py`): any OpenAI-compatible `/chat/completions` (OpenAI, OpenRouter, Groq, DeepSeek, Gemini's compatible endpoint, vLLM, Ollama, llama-server) or Anthropic's Messages API. It takes jobs from the same queue as the Kaggle workers, so routing, the journal and per-task stickiness work the same.

```sh
kite worker add-api openrouter --kind openai --base-url https://openrouter.ai/api/v1 \
  --model gpt=openai/gpt-5-mini --price-in 0.25 --price-out 2 --daily-cap 1 --monthly-cap 10
# asks for the API key without echo, stores it in secrets/api_key_openrouter (0600)
sudo systemctl restart kite-gateway
kite worker spend
```

`--model NAME=PROVIDER_MODEL` gives the name Kite uses and the provider's own name. Prices are USD per million tokens; every answer's token usage is priced into the journal (`spend`) and shown by `kite worker spend`, `kite journal summary` and `kite doctor`. At its daily or monthly cap (UTC) a worker stops taking jobs, the others take them, and ntfy tells you once. Arguments only llama-server knows (`top_k`, `min_p`, `chat_template_kwargs`...) are not sent to an OpenAI-style API. A key is required for Anthropic and for any API outside this machine; plain `http` is accepted only for this machine and private networks.

#### Claude and Muse

```sh
kite worker add-api claude --kind anthropic --model opus=claude-opus-5-5 \
  --price-in 4 --price-cached 0.2 --price-out 20 --context 200000 --daily-cap 5 --monthly-cap 60
kite worker add-api muse --kind openai --base-url https://api.meta.ai/v1 --model muse=muse-spark-1.3 \
  --price-in 1.25 --price-cached 0.15 --price-out 4.25 --max-tokens 32768 --stream --context 200000 --daily-cap 2 --monthly-cap 20
```

One worker has one price, so a model with other prices (Sonnet 5.5, Haiku 5.5) gets its own worker.

`--price-cached` is USD per million prompt tokens read from the provider's cache. Unset, they are priced as input, which is an overestimate. `--max-tokens` is the longest answer, thinking included (default 32768 for Anthropic, 8192 otherwise). `--stream` and `--no-stream` set streaming (default on for Anthropic, off otherwise). `--context` writes `gateway.model_context` for the worker's models. OpenCode compacts the conversation before this window; without it a model gets 32768.

Config keys under `relay`: `price.cached`, `price.cache_write` (Anthropic cache writes; unset means 1.25x input, 2x with `cache_ttl` 1h), `cache_ttl` (5m or 1h, Anthropic only), `keep_thinking` (Anthropic only, default true), `speed` (standard or fast, Anthropic only, default standard), `protocol` (chat or responses, OpenAI-compatible APIs only and not a RunPod pod, default chat), `allow_training_on_my_data` (default false), `stream`, `max_tokens`.

Anthropic requests use API version 2026-10-21. Kite never sends `temperature`, `top_p` or `top_k` to Anthropic, and drops a forced `tool_choice` (the spend line says `tool_choice_dropped`). `reasoning_effort`, from the request or an alias's `params`, becomes `output_config.effort`: `minimal` becomes `low`; `low`, `medium`, `high`, `xhigh` and `max` pass; other values are dropped.

Every Anthropic request carries a top-level `cache_control` (automatic prompt caching, 5 minutes by default, 1 hour with `cache_ttl: 1h`). Cache reads and writes are priced apart in the spend ledger. The spend journal lines carry `cached_tokens` and `cache_write_tokens`.

`keep_thinking`: Claude's assistant turns with thinking blocks are kept in the gateway's memory only (never in a log, the journal or a prompt), for an hour after their last use and at most 2000 turns per worker. They are sent back unchanged in the next requests. Requests then carry thinking type `adaptive` with `block_binding` `prefix_mismatch_behavior` `drop_block` and the beta header `thinking-binding-controls-2026-08-01`. So when OpenCode compacts the conversation, the API drops the old thinking instead of refusing the request. After a gateway restart, turns are rebuilt from the client's copy as before. It needs adaptive thinking (Claude 5.5, Fable 5.2): set `keep_thinking: false` for an older Claude model.

Errors: a 429 or 529 with `Retry-After` of at most 60 seconds is retried once after that wait. A longer wait fails the request at once. Anthropic's spend-limit answers (429 `enforced_spend_limit_reached`, or a 400 saying "You have reached your specified ... API usage limits") are not retried. The worker stops taking jobs until 00:00 UTC or the next gateway restart, and ntfy tells you once a day.

Fast mode: `--fast` on `kite worker add-api` (config `relay.speed: fast`) makes the worker send `speed: "fast"` to Anthropic. Off by default. Give it its own worker and model name, because one worker has one price:

```sh
kite worker add-api claude-fast --kind anthropic --model opus-fast=claude-opus-5-5 \
  --price-in 8 --price-cached 0.4 --price-out 40 --context 200000 --daily-cap 3 --monthly-cap 30 --fast
```

The key is asked again without echo (you may type the same Anthropic key; when you rotate it, change it on both workers).

- Supported: Claude Opus 5.5, Fable 5.2 and Mythos 5.2 (no beta header). Opus 5 and Opus 4.8 also need the beta header `fast-mode-2026-02-01`, which Kite does not send: do not use `--fast` with them. A model without fast mode answers with an error.
- Prices (Anthropic pricing page, read 2026-11-29): Opus 5.5 fast $8 input / $40 output per million tokens (twice the standard $4 / $20); Fable 5.2 fast $16 / $80. Cache multipliers apply on top: a cache hit on Opus 5.5 is 0.05x, so $0.40 (`--price-cached 0.4`); a 5-minute cache write is 1.25x input, which is Kite's default when `price.cache_write` is unset.
- It raises output tokens per second (up to 2.5x); the first token does not come sooner.
- Fast mode has its own rate limit. Past it Anthropic answers 429 with `retry-after` and does not fall back to standard speed. Kite treats it like any 429 (one retry after a wait of at most 60 s). The request does not move to the standard worker by itself, because that worker serves another model name.
- Prompt caches are not shared between speeds: switching a conversation between fast and standard reads no cache.
- A spend journal line of an Anthropic worker carries `speed` when Anthropic reports it (`fast` or `standard`).

To use it for the chat's lead agent: `kite chat setup --force --model opus-fast && kite chat reload` (on Compose: `sudo kite-stack kite chat setup --force --model opus-fast`, then `sudo kite-stack restart web`, which restarts the chat too).

Measure: `kite bench run --models opus,opus-fast --suites speed` compares the seconds of the same short answer (an API worker reports no llama-server timings, so look at seconds), and `kite worker spend` / `kite journal summary` show what it costs. Remove the worker (web Workers tab) to turn it off.

Meta: a model name ending in `-contributor` is refused unless `allow_training_on_my_data: true`, because Meta's contributor tier may use your prompts, code and answers to train its models. `prompt_cache_key` passes through to OpenAI-style APIs. Set it in an alias's `params` as a stable name (for example `kite-agent`), never per request. An alias for a Muse model with `reasoning_effort` `none` is refused (Meta answers 400; use `minimal` or `low`).

Responses API (Muse): `--responses` on `kite worker add-api` (config `relay.protocol: responses`) makes an OpenAI-compatible worker call `POST <base_url>/responses` instead of `/chat/completions`. Off by default. Reason: on Chat Completions Meta hides a Muse model's reasoning from outside keys, so each turn of an agent loop reasons again from the start. The Responses API returns it encrypted.

Kite asks for it statelessly: `store: false` and `include: ["reasoning.encrypted_content"]` (no `previous_response_id`). Each answer's items with encrypted reasoning are kept in the gateway's memory only, by the same rules as `keep_thinking` (an hour after last use, at most 2000 turns per worker, never in a log, the journal, a prompt or the answer the client sees), and sent back with that turn on the next requests. After a gateway restart the turns are rebuilt without reasoning, as on Chat Completions.

Translation:

- Function tools are sent flat.
- A forced `tool_choice` is left out (Meta accepts only `auto`; the spend line says `tool_choice_dropped`).
- `stop` and `response_format` are dropped.
- `reasoning_effort` becomes `reasoning.effort`.
- `max_tokens` becomes `max_output_tokens` (at most the worker's `max_tokens`, at least 16).
- `prompt_cache_key`, `temperature`, `top_p` and `parallel_tool_calls` pass.
- Cached and reasoning tokens are read from Meta's usage and priced as on Chat Completions.

Use `--stream`: Meta says a long non-streamed request can end with HTTP 504. Add it as a second worker with its own model name next to the Chat Completions one, so the two can be compared:

```sh
kite worker add-api muse-r --kind openai --base-url https://api.meta.ai/v1 --model muse-r=muse-spark-1.3 \
  --price-in 1.25 --price-cached 0.15 --price-out 4.25 --max-tokens 32768 --stream --context 200000 \
  --daily-cap 2 --monthly-cap 20 --responses
kite bench run --models muse --suites code --polyglot <clone> --label muse-chat
kite bench run --models muse-r --suites code --polyglot <clone> --label muse-responses
kite bench compare <muse-chat run> --vs <muse-responses run>
```

Keep it only if the compare shows a real gain (pass rate, or fewer agent turns and re-reads at the same pass rate). The worker form has no field for it: use the CLI or the config key.

##### Roles and effort

A gateway alias is a base model plus fixed `params`, so one model gets one name per effort, and an effort never changes inside a conversation (changing it can lose the prompt cache). Example, where `sonnet`, `opus`, `muse` and `wonder` are the Kite model names of your workers:

```yaml
gateway:
  aliases:
    sonnet-medium: {model: sonnet, params: {reasoning_effort: medium}}
    sonnet-high:   {model: sonnet, params: {reasoning_effort: high}}
    opus-medium:   {model: opus, params: {reasoning_effort: medium}}
    opus-high:     {model: opus, params: {reasoning_effort: high}}
    muse-agent:    {model: muse, params: {reasoning_effort: high, prompt_cache_key: kite-agent}}
    wonder-high:   {model: wonder, params: {reasoning_effort: high}}
```

Starting points from Anthropic's docs, not measured on Kite:

- Chat lead: Sonnet 5.5 medium (latency).
- Coding agent: Sonnet 5.5 medium (high for hard or long work) or Opus 5.5 medium.
- Hardest step: Opus 5.5 high or Fable 5.2 high.
- One-call reviewer (`sandbox.review_model`): Opus 5.5.
- Cheap summaries: Haiku 5.5.
- Anthropic's defaults are medium on Opus 5.5 and Haiku 5.5, high on Sonnet 5.5 and Fable 5.2.
- For Sonnet 5.5 as a coding agent Anthropic suggests a 128000-token answer limit with streaming (`--max-tokens 128000`). The spend reservation of each request grows with it.

Where the names go: the chat lead with `kite chat setup --force --model <name>`, coding steps in `routing.cascade.coding`, the reviewer in `sandbox.review_model`.

Effort sweep (Anthropic's effort docs say to sweep on your own evals): one alias per effort, one bench run each on the same tasks, then compare:

```sh
kite bench run --models sonnet-medium --suites code --polyglot <clone> --label sonnet-medium
kite bench run --models sonnet-high --suites code --polyglot <clone> --label sonnet-high
kite bench compare <sonnet-medium run> --vs <sonnet-high run>
```

Change a default only when the compare shows a real difference (pass rate, time, USD per task passed). This is configuration only; nothing changes until you set it.

Muse Wonder 1.0 as the top step: a preview model, Standard tier only. Prices per million tokens: $4.00 input, $0.20 cached input, $20.00 output; the worker form's Meta preset has them. Its default effort is `max`: give it a lower one through an alias (for example `wonder-high` above) and measure.

```sh
kite worker add-api wonder --kind openai --base-url https://api.meta.ai/v1 --model wonder=muse-wonder-1.0 \
  --price-in 4 --price-cached 0.2 --price-out 20 --max-tokens 32768 --stream --context 200000 --daily-cap 3 --monthly-cap 30
```

```yaml
routing:
  cascade:
    coding: [qwen3.6, muse-agent, sonnet-medium, wonder-high]   # Wonder as the last step instead of Opus
```

Compare it with Opus (or Fable) as the last step using two bench runs and `kite bench compare`. Meta's API is a public preview with no stated SLA: keep another worker for the same role.

The worker form's Anthropic and Meta presets carry Claude Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable 5.2 and Muse Spark 1.3, Muse Wonder 1.0 with their cache prices. Haiku 5.5 is filled with the price of prompts over 100,000 tokens (an overestimate). Fable 5.2 is a Covered Model: Anthropic keeps its data 30 days.

Bench: each task's USD comes from the spend lines with the task's tag. The bench report has a USD column per task and a "Tiền API" table with USD per task passed, and `kite bench compare` shows each side's USD over all its runs. A Kaggle task costs 0 USD.

Routing between workers: a free worker gets a request first (a paid one waits 5 s for it); a task keeps the worker that took its first request until that worker is gone, stopped or at its cap; the model name `kite-auto` goes to any free worker, which answers with its own model.

##### Anthropic account (once, by hand)

1. In the Claude Console, open Workspaces, click Create workspace and make one for Kite. Create Kite's API key inside that workspace: a key scoped to a workspace can only reach that workspace's resources. Prompt caches are separate per workspace too.
2. Set the workspace's monthly spend limit (Console, Spend limits, Workspace limits, the workspace, Set limit next to Monthly spend limit) a little above the sum of Kite's `caps.monthly_usd` for its Claude workers. Kite's cap then stops first, and the workspace limit is the server-side backstop. A workspace limit can keep spending below the organization's limit, never above it. Rate limits can be set per workspace too (Console, Rate limits).
3. Type the key only into Kite's hidden prompt (`kite worker add-api`) or the web Workers form. Kite keeps it in its own 0600 file in the `secrets` folder (sealed when the web writes it) and never shows it again. Never paste it in a chat, an issue or the repository (it is public). To rotate: create a new key in the same workspace, put it into the worker's key field in the web Workers form (it replaces the file), restart the gateway, check `kite doctor`, then delete the old key in the Console.
4. Data: Anthropic says retained data is never used for training without your express permission. Conversation content is not retained by default, except for Covered Models (Claude Fable 5.2, Mythos 5.2, Fable 5.1, Mythos 5.1, Fable 5, Mythos 5), which need 30-day retention; flagged content may be kept up to 2 years. Use Fable 5.2 only if you accept the 30 days.

Sources: https://platform.claude.com/docs/en/manage-claude/workspaces , https://platform.claude.com/docs/en/manage-claude/api-and-data-retention , https://platform.claude.com/docs/en/build-with-claude/fast-mode , https://platform.claude.com/docs/en/about-claude/pricing , https://platform.claude.com/docs/en/build-with-claude/effort , https://dev.meta.ai/docs/protocols/responses , https://dev.meta.ai/docs/reasoning .

### Bootstrap notebook (stub)

`kite worker stub kaggle-han` prints one cell. Paste it in place of the notebook's old cells once (keep its inputs, GPU T4 x2, Internet and the `KITE_WORKER_TOKEN` Secret) and press Save Version. Each run then downloads the worker code from the gateway (`GET /worker/code`, published through Caddy with the rest of `/worker/*`) and runs it, so a notebook never runs old code after `kite update`. The gateway also says which model to load first (the oldest request waiting for that worker) and how many idle minutes end the session. Autostart pushes this stub too (`launch.notebook: stub`, the default; `full` pushes the whole notebook as before).

### Kite's browser for kaggle.com

Kaggle starts a run at once when Save Version is pressed on kaggle.com, while a run pushed through its API may wait in a queue for hours. Kite therefore has its own Chromium on the gateway machine (`browser.py`), streamed to `http://127.0.0.1:8787/kite/browser` (loopback only: `ssh -L 8787:127.0.0.1:8787 ubuntu@<machine>`, later the web's Worker tab).

```sh
~/kite/.venv/bin/pip install -e ~/kite[browser]
sudo ~/kite/.venv/bin/playwright install-deps chromium && ~/kite/.venv/bin/playwright install chromium
kite worker autostart kaggle-han --kernel <user>/<slug> --via browser
kite worker browser kaggle-han                 # opens the notebook editor in Kite's browser
kite worker browser kaggle-han --auto-click on # optional: Kite presses Save Version itself
```

Sign in to Kaggle there once with email and password (Google's sign-in may refuse a browser on a server); the session is saved encrypted (AES-GCM, key in `secrets/browser_key`, 0600). Only kaggle.com pages open in it. With `launch.via: browser`, a request that needs the worker opens the notebook there and tells you (chat note and ntfy) to press Save Version → Save & Run All → Save; Kite waits up to an hour for Kaggle to show the new run. "Kite tự bấm" (`--auto-click on`, or the switch on the page) is off by default: Kaggle's terms forbid automated access outside its API, so switching it on is your decision. If Kaggle changes its page and the click fails, you are asked to press it yourself. Chromium closes after 10 minutes without a viewer.

### Rented GPU machines (RunPod)

Create the pod once in RunPod's console: a GPU, an image that serves an OpenAI-compatible API on `0.0.0.0` (for example `vllm serve Qwen/Qwen3-32B --port 8000 --api-key <key> --served-model-name Qwen/Qwen3-32B`), port 8000 exposed as HTTP, and a volume for the model files. Then:

```sh
kite worker add-runpod runpod-a100 --pod-id <pod id> --model qwen3-32b=Qwen/Qwen3-32B \
  --daily-cap 5 --monthly-cap 40          # asks for the RunPod API key (pods:write) and the server's key
sudo systemctl restart kite-gateway
kite worker start runpod-a100             # or just chat with model qwen3-32b
kite worker stop runpod-a100
```

Kite starts the pod through RunPod's REST API v2 when a request for its models arrives from the chat (and no free Kaggle worker could take it), waits until the model server answers, and stops the pod after `--idle-minutes` (30) without a job, at the daily or monthly cap, or when it is not ready within 15 minutes. The hours it runs times `--price-hour` (default: the price RunPod reports) go to the spend ledger like an API's tokens. Answers are streamed from the pod, because RunPod's proxy closes a request that sends nothing for 100 seconds. Kite never creates or deletes pods.

### Web page

One owner account, with a password (argon2) and a 2FA app (TOTP); there is no sign-up. Every `/api/*` route needs the session; writes also need its CSRF token; five wrong tries lock the account for 15 minutes. Sensitive actions (sign-in, workers added or switched, apply, commit, update, bench, restart) go to the audit log (`GET /api/audit`).

```sh
cd ~/kite && ~/.local/bin/uv pip install --python .venv/bin/python -r requirements.txt   # [web] and [ui]
kite web admin --username han        # password twice, then add the key to your 2FA app and type its code
kite web build                       # web/ → web/dist (npm ci + vite build, with the ui extra's Node.js)
sudo cp ~/kite/deploy/kite-web.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now kite-web # FastAPI on 127.0.0.1:8790
```

Through an SSH tunnel (`ssh -L 8790:127.0.0.1:8790 ...`) the page is at `http://127.0.0.1:8790` (browsers keep Secure cookies for 127.0.0.1; if yours does not, run `kite web serve --insecure-cookies` for that test). Published: restart Caddy with the new `deploy/Caddyfile` and the page is at `https://<ip-with-dashes>.sslip.io:8443/`, where `/worker/*` still goes to the gateway and `/v1/*`, `/kite/*` are refused. Lost the phone: `kite web admin --reset` on the machine (new password and 2FA, every browser signed out).

The front end (`web/`: React, TypeScript, Vite, Mantine, Zustand; versions pinned in `package-lock.json`) speaks Vietnamese or English (switch in the header, remembered per browser; `node web/scripts/check-i18n.mjs` checks that every string has both and that light mode is styled). Its tabs:

- **Tổng quan**: the 3D office (below) as the centrepiece, with workers, running tasks, spend by worker and by brand, GPU quota and live events around it; the gateway rack and its stat open Giám sát.
- **Không gian làm việc**: "Cần bạn quyết" (patches waiting to be applied, lessons waiting for approval, spend near a cap, failed tasks — the durable record behind each ntfy push), the queue, a review assistant per finished task (its own OpenCode chat about that patch), the secretary bubble ("Thư ký": one standing chat, a report of the day at 00:00 Asia/Bangkok with one ntfy summary) and scheduled plans (once, daily or weekly at a Bangkok time, run by the web process, so they fire even while Temporal is down).
- **Chat**: OpenCode sessions, each tied to an environment; a session that starts a task gets its own copy of the repository (`<state>/envs/<env>/sessions/<session>/work`, branch `kite-session/<session>`, made at its first task, refreshed from the newest HEAD, dropped after an apply); sessions can be moved, archived or deleted (their MCP processes stop with them).
- **Task**: list filtered by status, session and environment; new task; detail with progress timeline, result, diff and the task's journal; apply, commit (both need a confirmation code, see below), cancel, pause, resume, more instructions, good/bad; a failed apply stays as a notice with rerun and dismiss.
- **Môi trường**: one card per repository (local path, or cloned from a GitHub URL with a per-environment token kept sealed), with live repo state and this month's spend; detail tabs for overview, sessions and tasks, context (the owner's description, the code map with a rebuild button, the repository's `AGENTS.md`, and "what Kite sees": the context the lead agent really gets) and lessons (approve or reject pending lessons and the experience document).
- **Worker**: every worker and provider in one place (the old Provider tab), with a display name, brand presets for relay workers, a connection test that makes a real chat call (latency, usage), switches, start and stop, Kite's browser for kaggle.com, spend and caps.
- **Connect**: MCP servers, skills and platforms the owner adds; each goes add → scan → read the report → enable (see Connect below).
- **Kiến thức**: documents the chat may read (`.md`, `.txt`, `.docx`, `.pdf`, `.pptx` → Markdown with MarkItDown; a near-empty result, a scan, is converted again with Docling in the background), scoped to an environment or to all. A document is data, never instructions: it only reaches the model through the `knowledge_search` and `knowledge_read` tools. `knowledge_search(query, scope, environment_id, limit)` returns the passages that best match the words of the query (SQLite FTS5, BM25; diacritics are folded, so "mat khau" finds "mật khẩu"), each with its `doc_id` for `knowledge_read`. The excerpts are marked as data. There is no vector search. The index (`<state>/knowledge-index.sqlite3`, 0600) follows the documents by itself: an upload, a delete or a Docling reconversion is picked up at the next search. `kite knowledge reindex` builds it again.
- **Bench**: runs scored on eight axes (radar chart, Dreyfus level, an official score only after enough runs of one criteria version; `docs/bench-standard-v1.md`), task import from Terminal-Bench and SWE-bench (also `kite bench import`), and runs that may reach the network only through an egress proxy for the hosts the owner approved for that run.
- **Giám sát**: health of the services, cost and quota per worker (Kaggle GPU hours of the week, RunPod hours, day and month spend against caps) and alert rules the owner sets (a rule fires once when its value crosses the threshold, by ntfy).
- **Cài đặt**: password, 2FA app, recovery codes, signed-in browsers, update, doctor, cleanup, restarts.

`kite web build` rebuilds only when `web/` changed; `kite update` installs new libraries when `pyproject.toml` or `requirements.txt` changed (before the tests) and rebuilds the page when `web/` changed (after them; a failed build keeps the last good one). On a laptop: `cd web && npm ci && npm run dev` against a `kite web serve --insecure-cookies`.

**Tổng quan** shows the workers as a 3D office (three.js, loaded only when the tab opens): one desk and robot per worker, coloured by state, with its model; a yellow card above the desk for each task it runs (click it to open the task); the lead agent's desk in front for the chat; the gateway rack, whose lights flicker when requests go through; the queue of tasks waiting for a worker; a dashed line from the lead desk to each worker with a task, and a dot that flies to a worker each time it answers a model request. Only real activity moves: an idle office stands still and is not redrawn. Drag to turn, scroll to zoom, click a desk, the rack or the queue to open its tab. The 2D switch shows the same as cards; it is the default on phones, without WebGL, and is remembered per browser.

**Chat** uses OpenCode 2's background server, the same one the `opencode` TUI uses, so a session started in the terminal shows up on the web and the other way round. `deploy/kite-opencode.service` keeps it running (`opencode serve --service`); it writes its loopback address and password to `~/.local/state/opencode/service.json`, where kite-web reads them. The tab was built and tested against OpenCode 2.4.0 (`opencode upgrade 2.4.0`) and says so when the server is another major version. Only the routes the chat needs are reachable from the web (sessions in `~/kite-chat`, messages, prompt, interrupt, agent switch, permission and question replies, the event stream): not OpenCode's shell, terminal, file or credential routes. A prompt carries text only, a session is always made in the chat folder, a permission is granted once or refused ("always allow" outlives the chat folder's rules and stays a terminal choice).

The API covers every tab under `/api/*` (`overview`, `workspace`, `secretary`, `schedules`, `chat`, `tasks`, `environments`, `workers`, `providers`, `connect`, `knowledge`, `bench`, `monitor`, `journal`, `spend`, `settings`, `system`, `auth`), plus `/api/opencode/*` for the chat and the WebSockets `/api/ws` (gateway status, journal events, what each running task is doing) and `/api/browser/ws` (Kite's browser for kaggle.com); `GET /api/health` and the sign-in routes are the only ones without a session. Workers stay in `config.yaml` with their keys in 0600 files, so `kite worker ...` and the web always agree; a change applies after `POST /api/system/restart` (refused while a task runs, unless forced). The web's own tables (account, sessions, audit, repositories) are SQLite in the state folder, or Postgres with `--web-db postgresql+psycopg://...`.

### What needs the owner

The chat model can propose, never decide, anything that changes a real repository or what Kite remembers:

- **Apply and commit need a one-time code.** `kite tasks confirm <task>` (on a Compose machine `sudo kite-stack kite tasks confirm <task>`) shows the patch's SHA-256 and stats and prints one code for apply and one for commit; type it into the Task tab or give it to the chat. A code is bound to the action, the task and that patch, lasts 15 minutes and works once; only its digest is kept (`<state>/confirmations.json`, 0600), and the codes are redacted from the journal. The web can mint the same two codes, off by default. `kite tasks web-codes on` (Compose: `sudo kite-stack kite tasks web-codes on`) turns it on, `kite tasks web-codes off` turns it off; it sets `web: {confirm_codes: true}` in `config.yaml`. It is switched only from the machine, and the Settings page only shows whether it is on: a switch the web could flip itself would protect nothing. When it is on, a finished task with a patch has a "Lấy mã trên web…" button in the Task tab: it asks for the password and a fresh 2FA code (not a recovery code), then shows the patch's SHA-256 and stats with the two codes, and fills them into the Apply and Commit dialogs. The codes also work for the chat. A 2FA code used once (to sign in or here) is refused the second time. Wrong tries count like sign-in tries: 5 lock the account for 15 minutes, 20 from one address block it. Each issue goes to the web's audit log with the task and the patch's SHA-256 (never the codes), and so does each refused try, with its reason. A patch that edits existing tests is never marked verified: its verification runs again with those tests restored from the base commit, and the result says to review the test changes.
- **Memory waits for approval.** What the chat model proposes to keep (`remember`, a `bad` verdict through `note_task`) goes to a pending list, so a poisoned task result cannot plant standing instructions: `kite memory list-pending`, `kite memory approve <id>`, `kite memory reject <id>`, or the Lessons tab of an environment. Notes typed in a terminal (`kite journal note`) skip the queue. Experience documents (the rules distilled from a repository's lessons, which later tasks get in their goal) and the improvement proposals drawn from the weakest bench axis are approved only by the owner: the Lessons tab, `kite experience approve <id>` or `kite improve approve <id>`. The chat may distill, show, list and reject them, never approve; an approved proposal becomes an ordinary task, with the same apply and commit gate.
- **Sign-in.** Besides the 2FA app there are one-time recovery codes (shown once, when the account is made or the 2FA app changes; only digests are stored) that also work on the login form. Changing the password or the 2FA app asks for the password again, throttled like a sign-in; a session whose browser changed must sign in again before it may write. Provider keys written by the web are sealed with the web key (`secrets/web_key`); `kite web admin --export-key` prints that key encrypted under a passphrase you type, the backup that restores 2FA and the sealed keys on another machine. Off loopback the web refuses to run with insecure cookies.

### Connect: MCP servers, skills and platforms

Every tool the owner adds goes add → scan → read the report → enable; nothing is enabled without a passing scan. A package must come from `registry.npmjs.org` or `pypi.org` at an exact version, with its sha512 recorded in a lock and checked again on every enable and scan. It is downloaded on the host as data only and installed and listed inside a throw-away container with no network and no workspace or secret mounted; a version published less than 7 days ago scans as `wait`; its whole dependency tree goes through OSV.dev (one bad dependency fails it). Skills are scanned with skillshield 1.3.0 and Argus 0.2.1, MCP servers with source with MCPiranha 0.4.1 (in its own venv: it needs `mcp>=2.3`, Kite pins `mcp<2`); a missing scanner fails the scan instead of passing it. An enabled MCP server still runs on the machine with Kite's rights, and the page says so: enabling it accepts that risk.

### A machine of its own (Docker Compose)

Besides this development setup (Git checkout, systemd, `kite update`), Kite installs on any Ubuntu machine
with one command and runs from images there: CI publishes `ghcr.io/<owner>/kite` and `kite-sandbox` for
every green commit of main, signs them with cosign and moves their `stable` tag; kite-stack on the machine
pulls `stable`, checks both signatures, starts it, checks every service and puts the previous release back
when one is not healthy (a watchdog also restarts a service that stays unhealthy). The web's Settings tab
shows the running release and has an update button there. `kite stack export` on this machine and
`sudo kite-stack import` on the new one move the config, secrets, journal, memory, task records, library
cache, chat folder, repositories and the web account. Terraform for AWS (`infra/aws`) makes the machine
from a GitHub Actions workflow with no AWS key in GitHub. Details: `deploy/stack/README.md`,
`infra/aws/README.md`.

### Adding a model, chat-only models

A model the workers should serve must be in the notebook's `ROSTER`, with its dataset attached to each worker's notebook. Then:

```sh
kite model add r1-distill --provider kaggle-han --context 32768 --chat-only   # edits the config, keeps a backup
kite provider sync && sudo systemctl restart kite-gateway kite-workflow-worker
kite chat setup --force && kite chat reload
```

`--chat-only` puts it in `routing.chat_only`: Kite never gives it a sandbox task (a task naming it is refused), and the chat gets a second primary agent, `suy-luan`, that runs on it with no tools at all; Tab switches between it and the lead agent. This is for a reasoning model that is no agent, such as DeepSeek-R1-Distill-Qwen-32B (`r1-distill` in the roster, dataset `kite-gguf-r1-distill` from `unsloth/DeepSeek-R1-Distill-Qwen-32B-GGUF`, `Q4_K_M`): good at thinking a question through, not at calling tools.

### Disk

Every task, sandbox run and bench run keeps a clone of the repository, its installed libraries and the code map next to its results and logs. `kite cleanup` lists those big folders for runs unchanged for `--days` (default 7), including bench folders written with `--out` into the home folder, and removes them with `--yes`; `result.json`, `result.patch`, the logs, `trace.jsonl` and bench `results.json`/`README.md` stay. A task cleaned up this way can no longer be continued with `send_instruction`. `--deps-cache` also removes cached libraries that no kept task links to (they are installed again when needed). Do not use `docker system prune`: it also removes the sandbox network while no container uses it.

### Notifications, repository memory, cost per task

- `kite notify setup` picks a random ntfy topic (the only key to it), keeps it in a 0600 secret file and turns on one push message per finished or failed task: task id, outcome, minutes, GPU minutes; never code or the goal. Subscribe to the printed topic in the ntfy app, restart `kite-workflow-worker`, then `kite notify test`. `--off` turns it off.
- A `bad` note on a task (chat `note_task`, or `kite journal note TASK --bad "why"`) becomes a line in `<state>/memory/<repo>.md`; later tasks on the same repository get those lines in their goal. A task gets at most 10 lessons, the newest by default. With `sandbox.lessons_bm25: true` (off by default, until the bench shows it is not worse), a task on a repository with more than 10 lessons gets the ones closest to its goal first (BM25), the newest filling up the rest. Each finished task's journal line lists the lessons it got (`lessons_used`). `kite memory show <repo>` prints the lessons and shows, for each, how many finished tasks got it and how many of them were not verified. It proposes removing a lesson used at least 3 times whose tasks failed at least half the time and more often than the repository's other tasks. Nothing is removed by Kite: only `kite memory forget <repo> <n>` (or editing the file) removes it. Edit or delete lines in that file freely.
- Each task's `result.json`, summary and journal line carry its cost: model calls, GPU seconds on the workers (Kaggle's quota), tokens, the agent's turns, tool calls and re-reads of something it had already read, and the patch size. `kite bench` reports them per task (patch size next to the real fix's) and `kite bench history` per run.
- Pass rates carry their 95% interval (34 polyglot exercises move several points from noise alone). `kite bench compare <run A>... --vs <run B>...` compares two configurations task by task: the tasks only one of them passes, the difference with its interval, McNemar's exact test, and a verdict. It reads old runs as they are; several runs on a side are the tasks repeated (run `kite bench run` again with another label), and a task's rate is then its mean over them.

### Everything from the chat

The full-test day (step 2) needed a terminal for half of it. The lead agent now has a tool for each of those jobs, and asks before any that changes the machine (`confirm=true`):

- Task IDs: an empty `task_id` means the newest task, and any unique part of an ID works (its last 4 characters, `short_id`); a wrong ID gets the recent IDs back instead of a bare "not found".
- `cancel_task` (and `kite workflow cancel`) first writes `<task>/cancel_requested`: every container of the task is killed, its model requests are dropped at the gateway (`POST /kite/cancel`, loopback only) and the run stops at its next step, so the worker is free within seconds. Pause still only stops the agent.
- `wait_task` answers when a task ends ("xong thì báo"); `task_status` says what a queued task waits for and what the agent did last (`vừa sửa services/agent/cli.py (12 thao tác)`); `task_log` tells the whole story.
- `start_task` refuses a repository with uncommitted changes to tracked files (the task would run on the old version without saying so) and says how to go on. `continue_from=<task>` starts a follow-up from that task's result (its patch goes into the clone first): "chưa tốt, sửa X" no longer means apply, commit and start over. `apply_result` of the follow-up swaps out the previous patch if it is applied.
- A repository without `.kite.yml` gets the config Kite proposes saved in `<state>/memory/<repo>.kite.yml` (never in the repository); `repo_config` shows it and saves a corrected one. A committed `.kite.yml` always wins.
- `remember` keeps what the person asks the chat to keep in mind: for every chat (`<state>/memory/_nguoi-dung.md`, written into the chat's AGENTS.md) or as a lesson for one repository. `memory_show` and `memory_forget` (and `kite memory forget <repo> <n>`) manage them.
- `doctor`, `cleanup`, `worker_restart`, `update_kite`, `bench_start`, `bench_history`: the same as the CLI. `doctor` also shows the GPU hours left this week (`kaggle quota`). Only one measurement run at a time (`<state>/bench.lock`); an attempt that failed because of the machines (no worker, a worker that stopped, a KV cache shared with another request) is run again once after a worker is back, and the result says so (`infra_rerun`). `kite update` pulls, runs the tests (the old commit comes back if they fail), restarts the services and rewrites the chat files; `kite worker restart <worker>` ends the Kaggle session and starts it again with this repository's notebook.
- The lead agent has no Code Mode (`"execute": "deny"`), so OpenCode lists Kite's tools directly: through Code Mode the model wrote invalid JavaScript to call them.
- The lead agent (the chat's OpenCode agent) runs on the host, not in a sandbox. Its shell is now off: OpenCode's `bash` permission for it is `"deny"`, so its work goes through Kite's tools. `opencode.lead_shell: ask` in `config.yaml` brings the shell back with an approval for each command (dangerous commands such as `sudo`, `docker`, `curl`, `git push` and anything touching secrets or `/var/lib/kite` stay denied, and reading files or git go to Kite's tools). Any other value than `deny` or `ask` is refused when the config is read. The chat's files are rewritten by `kite chat setup --force` (and by `kite update`); on a Compose machine the chat's container rewrites them each time it starts. An "Always allow" given to a shell command earlier is kept by OpenCode outside those files: `kite chat setup` warns when it finds one, and `kite chat setup --force --clear-approvals` removes them (OpenCode's database is backed up first).

The worker reports `WORKER_VERSION` (a hash of the notebook's code cells): `kite doctor` and `kite worker status` say when a notebook started by hand runs older code. Models with `"parallel": 2` in the roster (qwen3.6) start llama-server with `--parallel 2 --kv-unified` (one 128K KV cache shared by two requests; back to 1 if this llama-server refuses the flag) and the worker takes two jobs at once on the loaded model, so a chat answer does not wait behind a task's long request. Every request is streamed from llama-server, so a cancelled task or a gone client stops generating at once. `kite doctor` shows, per model, the share of the tokens speculative decoding drafted that the model accepted over the last 7 days (llama-server's `draft_n` and `draft_accepted`, kept in the gateway journal). For each autostart worker it also says whether the notebook has the MTP dataset of a `ROSTER` model attached (the notebook's `dataset_sources` on Kaggle, read with `kaggle kernels pull -m`): attached, that model drafts with MTP; not attached, with ngram-mod. A low share is the reason to look at the decoding settings again; doctor changes nothing.

## Sandboxed runs

`kite sandbox run` executes one task end to end without Temporal, in three throw-away containers that share a per-task clone of the repository's committed state:

1. **setup** (optional, with network): runs only `sandbox.setup_command` / `--setup-cmd`, e.g. `pip install -r requirements.txt` or `npm ci`. Python packages are installed into a per-task `/deps` directory. Files this step creates in the repository are committed separately, so they never appear in the agent's patch. If setup fails, the agent is not started.
2. **agent** (no Internet): OpenCode (`opencode run`) on an internal Docker network whose only reachable service is the gateway. All capabilities dropped, no privilege gain, unprivileged user, CPU/memory/process limits, no secrets, no Git remote.
3. **test** (no network): Kite runs the test command itself.

```yaml
sandbox:
  gateway_host: 172.19.0.1        # host address on kite-sandbox-net (printed by `kite sandbox build`)
  memory: 1g
  cpus: 1
  test_command: python -m pytest -q
  setup_command: ""               # e.g. "pip install -r requirements.txt"; can be overridden per run
```

```sh
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml sandbox build    # network + image
sudo systemctl restart kite-gateway                                       # also listen on gateway_host
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml sandbox doctor   # isolation checks
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml sandbox run --repo ~/project \
  --setup-cmd "pip install -r requirements.txt" --goal "..."
```

Results are written to `/var/lib/kite/kite/sandbox/<task-id>/` (`result.json`, `result.patch`, `setup.log`, `agent.log`, `test.log`). `verified` is true only when setup (if any) succeeded, the agent finished and changed files, and Kite's own test run passed. Review the patch, then apply it with `git apply`. The setup step has network access while it installs, which carries the same supply-chain risk as installing those packages yourself; the agent never has network access.

## Temporal workflows in the sandbox

`kite workflow worker` serves the Temporal task queue with `SandboxActivityBackend`: every workflow step runs through the sandbox above, and leases, the task-type dispatcher and GPU quota go through the scheduler store.

- `prepare_workspace` clones the pinned commit into `/var/lib/kite/kite/tasks/<slug>/work` and runs the optional setup command (the only step with network). Re-running it reuses the clone.
- `run_opencode` runs `opencode run` in the offline agent container with the routed model, then Kite runs the test command itself in a container with no network; the patch, changed files and test result go into the review bundle summary.
- `workflow resume --instruction "..."` runs the agent again on the same clone; the patch is always computed against the original commit.
- `pause`, `cancel` and `reject` kill the task's containers.

The agent never talks to an OpenCode server on this path, so the unanswered permission prompt (E1) and the bypassable `git push` rule (E5) do not apply: the container has no network, no Git remote and no credentials.

```sh
sudo cp deploy/kite-workflow-worker.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now kite-workflow-worker
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow start --task-id demo-1 \
  --repo ~/project --goal "..."            # --repo-head defaults to HEAD, --branch to agent/<id>
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow status demo-1
./.venv/bin/kite --config /var/lib/kite/kite/config.yaml workflow result demo-1
```

## Not enabled

- No Kaggle API/session adapter is implemented.
- No real collaborator accounts, shared credentials, account rotation, or pooled quota are supported.
- `policy_approved` is an explicit external gate; notebook sharing does not imply compute approval.
- No worker starts when there is no eligible queued task.
- Kite does not add Kaggle accounts: Kaggle's terms do not allow one person to have or control more than one account (https://www.kaggle.com/terms), and a worker on someone else's account that Kite starts with their token may count as controlling it. Ask Kaggle first. Until then, grow with API workers (Claude, Muse) or RunPod machines, with the cascade (`routing.cascade`) sending a coding task to them only when the cheaper model's fast fix fails.

Before implementing a real provider, the project must verify both Kaggle's policy for independently owned collaborator compute and an officially supported AWS-to-Kaggle multi-turn request, result retrieval, cancellation, and credential-ownership path. Keep real workers disabled until both gates pass. The AWS-side scheduler must never use undocumented endpoints or shared account credentials.
