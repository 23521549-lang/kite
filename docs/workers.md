# Workers in Kite — providers, lifecycle, spending caps, and connection tests

> **Scope.** This document describes how Kite's **workers** are configured and operated: the
> provider catalog, creating/editing/deleting a worker through the web UI and the CLI, the three
> worker families (Kaggle pull workers, API relay workers including Meta Muse through a local
> sidecar, and rented RunPod machines), the **spending cap** and **spend ledger** mechanics, how
> worker readiness is derived, and what the connection test proves.
>
> **Sources.** Every number, URL, price, and command in this document was read from the code in
> this repository: `poc/kaggle_worker/web/presets.py` (catalog), `poc/kaggle_worker/web/workers.py`
> and `poc/kaggle_worker/web/workers_api.py` (web writes and probes), `poc/kaggle_worker/web/app.py`
> (routes), `poc/kaggle_worker/cli.py` (`kite worker …`), `poc/kaggle_worker/gateway.py`,
> `poc/kaggle_worker/relay.py`, `poc/kaggle_worker/spend_ledger.py`, `poc/kaggle_worker/launcher.py`,
> `poc/kaggle_worker/pods.py`, `poc/kaggle_worker/web/muse_sidecar.py`, and
> `poc/kaggle_worker/kaggle_model_worker.ipynb`. Where this document and the code disagree, the
> code wins and the disagreement is a defect to report to the **lead agent**.
>
> Related documents: [Architecture](architecture.md) · [Deployment](deployment.md) ·
> [Security](security.md) · [Development](development.md) ·
> [Bench standard v2](bench-standard-v2.md) · [README](../README.md)

## 1. Concepts

A **worker** is a model-serving endpoint Kite can send work to. The **lead agent** (the chat model
the owner talks to) never calls a model provider directly: it hands tasks to Kite's gateway, and
the gateway queues each request for a worker that serves the requested model. A task runs inside a
sandbox bound to an **environment** (a repository the owner registered) and belongs to the
**session** that started it; the worker only ever sees model requests, never the owner's working
tree. When a task finishes, its patch comes back as a review bundle. No worker ever pushes or
merges: applying or committing a patch is an **approval gate** action that requires a one-time
**confirmation code** bound to (action, task, patch SHA-256), valid for 15 minutes and consumed on
first use (`poc/kaggle_worker/confirm.py`). Owner corrections become **lessons**, and approved
**knowledge** documents are distilled from them; lessons and knowledge are context for future
tasks, not worker configuration, and are covered in [Architecture](architecture.md).

There are two worker mechanics, and every brand in §2 maps onto one of them:

| Mechanic | Adapter in `config.yaml` | How it works | Brands |
|---|---|---|---|
| Pull worker | `pull` | The worker process runs next to the model server (a Kaggle notebook), heartbeats the gateway, long-polls for jobs, and posts results back. | Kaggle |
| Relay worker | `relay` | The worker lives inside the gateway process. For each job it calls the provider itself: an OpenAI-compatible `/chat/completions` endpoint (`kind: openai`) or Anthropic's Messages API (`kind: anthropic`). | OpenAI, DeepSeek, xAI, Groq, OpenRouter, Together AI, Mistral AI, Google Gemini, Anthropic, Meta (Muse), RunPod, and any custom OpenAI-compatible endpoint |

A RunPod worker is a relay worker with a `relay.pod` block: the relay talks to the model server on
the pod through RunPod's HTTPS proxy, and a pod controller starts and stops the machine (§6). A
Meta Muse worker is a relay worker of `kind: openai` whose base URL is the local CLIProxyAPI
sidecar (§5); it is created with the dedicated type `muse`, not with the generic API-key form.

Because pull and relay workers share one gateway queue, job selection, task-to-worker stickiness,
retries, and the journal behave the same for every provider. Two selection layers exist and should
not be confused:

- **Gateway job picking** (`gateway.py`) decides which connected worker takes a queued request. It
  prefers the worker that already has the requested model loaded, keeps a task on the worker that
  served its previous request (warm KV cache), and applies the free-first rule of §7.3.
- **Scheduler routing** (`routing.py`, `select_worker`) decides which worker a *task* is leased to
  before it runs. A worker is eligible only when it is enabled and provider-ready, has the required
  role and capabilities, its status observation is at most 300 seconds old by default, its owner is
  authorized with an approved policy, the owner's remaining GPU quota covers the task's estimate,
  and neither the worker nor the owner is at its concurrency limit. With a model policy, each
  (worker, model) pair scores `quality(task_type, model) − λ · swap_seconds(worker, model)`;
  without one, the least-loaded eligible worker wins.

## 2. Provider catalog

The web form's brand grid is driven by `PROVIDER_PRESETS` in `poc/kaggle_worker/web/presets.py`,
served at `GET /api/workers/presets` (alias of `GET /api/provider-presets`). Picking a brand
prefills the base URL, a few well-known models, and reference prices so the owner does not type an
OpenAI-compatible address from memory. The catalog is static data: **Kite never fetches prices or
model lists from a provider to fill this table**, and the prices below are never a billing source —
the gateway prices every call from the worker's own `relay.price` in `config.yaml` (§7).

Price semantics, exactly as the code defines them:

- Prices are **USD per 1M tokens**: `price_in` (prompt), `price_out` (completion), and where a
  preset carries one, `price_cached` (prompt tokens read from the provider's cache).
- **A price of 0 means "not filled in".** The owner must enter the real price from the provider's
  pricing page before the spending caps mean anything. A worker created with a non-zero price but
  no cap produces a warning ("paid worker without a daily or monthly spending cap") at creation
  time, in both the web and the CLI.
- Catalog dates: most presets carry `catalog_date: 2026-11-25`; the Anthropic and Meta presets were
  re-read against the providers' pricing and model pages on `2026-11-27`. Model line-ups move
  fast; treat every row as a starting point the owner can edit, and re-check the provider's page
  before relying on a number.

### 2.1 The twelve brands

| Brand | Type | Base URL | Model | Price in (USD/1M) | Price cached (USD/1M) | Price out (USD/1M) | Context (tokens) |
|---|---|---|---|---:|---:|---:|---:|
| OpenAI | openai | `https://api.openai.com/v1` | `gpt-5` | 1.25 | — | 10.00 | 400,000 |
| OpenAI | openai | `https://api.openai.com/v1` | `gpt-4o` | 2.50 | — | 10.00 | 128,000 |
| OpenAI | openai | `https://api.openai.com/v1` | `gpt-4o-mini` | 0.15 | — | 0.60 | 128,000 |
| DeepSeek | openai | `https://api.deepseek.com/v1` | `deepseek-chat` | 0 (fill in) | — | 0 (fill in) | 128,000 |
| DeepSeek | openai | `https://api.deepseek.com/v1` | `deepseek-reasoner` | 0 (fill in) | — | 0 (fill in) | 128,000 |
| xAI (Grok) | openai | `https://api.x.ai/v1` | `grok-4` | 3.00 | — | 15.00 | 256,000 |
| xAI (Grok) | openai | `https://api.x.ai/v1` | `grok-code-fast-1` | 0.20 | — | 1.50 | 256,000 |
| Groq | openai | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` | 0.59 | — | 0.79 | 128,000 |
| Groq | openai | `https://api.groq.com/openai/v1` | `openai/gpt-oss-120b` | 0.15 | — | 0.75 | 128,000 |
| OpenRouter | openai | `https://openrouter.ai/api/v1` | `deepseek/deepseek-chat` | 0 (fill in) | — | 0 (fill in) | 128,000 |
| OpenRouter | openai | `https://openrouter.ai/api/v1` | `openai/gpt-4o` | 0 (fill in) | — | 0 (fill in) | 128,000 |
| OpenRouter | openai | `https://openrouter.ai/api/v1` | `anthropic/claude-sonnet-4.5` | 0 (fill in) | — | 0 (fill in) | 200,000 |
| OpenRouter | openai | `https://openrouter.ai/api/v1` | `google/gemini-2.5-flash` | 0 (fill in) | — | 0 (fill in) | 1,000,000 |
| Together AI | openai | `https://api.together.xyz/v1` | `meta-llama/Llama-3.3-70B-Instruct-Turbo` | 0.88 | — | 0.88 | 128,000 |
| Together AI | openai | `https://api.together.xyz/v1` | `Qwen/Qwen2.5-Coder-32B-Instruct` | 0 (fill in) | — | 0 (fill in) | 128,000 |
| Mistral AI | openai | `https://api.mistral.ai/v1` | `mistral-large-latest` | 2.00 | — | 6.00 | 128,000 |
| Mistral AI | openai | `https://api.mistral.ai/v1` | `codestral-latest` | 0.30 | — | 0.90 | 256,000 |
| Mistral AI | openai | `https://api.mistral.ai/v1` | `mistral-small-latest` | 0.10 | — | 0.30 | 128,000 |
| Google Gemini | openai | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-2.5-pro` | 1.25 | — | 10.00 | 1,000,000 |
| Google Gemini | openai | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-2.5-flash` | 0.30 | — | 2.50 | 1,000,000 |
| Anthropic (Claude) | anthropic | `https://api.anthropic.com` | `claude-opus-5-5` | 4.00 | 0.20 | 20.00 | 1,000,000 |
| Anthropic (Claude) | anthropic | `https://api.anthropic.com` | `claude-sonnet-5-5` | 2.00 | 0.10 | 10.00 | 1,000,000 |
| Anthropic (Claude) | anthropic | `https://api.anthropic.com` | `claude-haiku-5-5` | 0.50 | 0.05 | 2.50 | 1,000,000 |
| Anthropic (Claude) | anthropic | `https://api.anthropic.com` | `claude-fable-5-2` | 8.00 | 0.20 | 40.00 | 1,000,000 |
| Meta (Muse) | openai | `https://api.meta.ai/v1` | `muse-spark-1.3` | 1.25 | 0.15 | 4.25 | 1,048,576 |
| Meta (Muse) | openai | `https://api.meta.ai/v1` | `muse-wonder-1.0` | 4.00 | 0.20 | 20.00 | 1,048,576 |
| Kaggle | kaggle (pull) | — (worker connects to the gateway) | Roster models, §4.1 | 0 (free; GPU quota) | — | 0 (free; GPU quota) | Per model, §4.1 |
| RunPod | runpod (relay + pod) | `https://<pod-id>-<port>.proxy.runpod.net/v1` (derived) | Whatever the pod's server serves | — (per-hour billing) | — | — (per-hour billing) | Set by the pod's server |

Brand notes carried in the catalog, restated:

- **DeepSeek** prices are deliberately left at 0: they move with promotions and peak-hour pricing.
- **OpenRouter** prices are left at 0 because the price depends on the model and the upstream
  host behind it; one key reaches many providers' models.
- **Together AI** runs open models; the Qwen2.5-Coder row has no reference price filled in.
- **Mistral** `-latest` names track the newest release automatically.
- **Gemini** is reached through Google's OpenAI-compatible endpoint; the Pro price rises for very
  long prompts.
- **Anthropic** uses its own Messages API, not the OpenAI shape (`anthropic-version: 2026-10-21`
  in `relay.py`). The Haiku 5.5 row carries the price tier for prompts over 100,000 tokens — a
  deliberately high estimate; shorter prompts cost five times less, and the relay prices a worker
  with the single price pair it was configured with, so a Haiku worker whose prompts often pass
  100k tokens should be configured with the higher tier. Fable 5.2 is a Covered Model: Anthropic
  retains its data for 30 days.
- **Meta (Muse)** preset rows are the direct Meta Model API reference prices (preview,
  OpenAI-compatible). They are **not** what a Kite Muse worker charges: a Muse worker created in
  Kite runs through the local CLIProxyAPI sidecar on the owner's Muse subscription at 0 per token
  (§5). The preset exists so the brand grid can reach Meta; only Standard models are listed —
  `-contributor` models, under which Meta may train on the owner's code, are refused by config
  validation.
- **Kaggle** costs no money; it spends the owner's weekly GPU quota (§4.3).
- **RunPod** is billed per hour while the pod runs, not per token (§6.3).

A relay whose base-URL host matches no preset is shown as a custom endpoint naming its host;
a relay with a pod is always branded RunPod, and a relay at the
sidecar address is always branded Meta (Muse). Brand is derived at read time (`brand_for` in
`workers.py`) and never stored in config.

## 3. Creating, editing, and deleting workers

### 3.1 `config.yaml` is the single source of truth

Workers live in the `providers` list of `config.yaml`. The web UI and `kite worker …` read and
write the same file, so both always show the same workers. Every write follows the same
discipline (`web/workers.py`, `cli.py`):

1. The new config is validated with `validate_config` **before** any key file is written — a typo
   costs nothing.
2. A backup is kept next to the config as `config.yaml.bak-<YYYYMMDD-HHMMSS-microseconds>`.
3. The config is replaced atomically (unique temp file, `os.replace`) at mode 0600.
4. Keys never enter `config.yaml`. Each key is its own file under `secrets/` beside the config
   (`api_key_<id>`, `runpod_api_key_<id>`, `kaggle_api_token_<id>`, `worker_token_<id>`), mode
   0600 in a 0700 directory, referenced as `file:<path>`. Through the web layer the file content is
   sealed with AES-256-GCM under the web key (`kite-sealed:v1:` prefix); the CLI writes the legacy
   plaintext form, which the web layer re-seals on first read. A key value is never returned to
   the browser after creation, never logged, and never placed in a URL (a base URL containing
   userinfo is refused; a key containing control characters such as a stray newline is refused at
   write time because it could never ride an HTTP header).
5. A secret typed for the wrong worker kind is refused, never silently dropped or stored on
   another worker.

Worker ids must match `^[a-z][a-z0-9-]{1,62}$` (lowercase letters, digits, `-`, starting with a
letter; e.g. `kaggle-han`, `openrouter`, `runpod-a100`). Model names may carry an upstream mapping
`name=provider-model-id`: Kite routes by `name`, the provider is called with `provider-model-id`
(stored in `relay.upstream`).

**A change takes effect only when the gateway restarts**, because the gateway loads workers at
startup. Create, update, and delete therefore return `restart_needed: true`, and the web layer
keeps a durable pending record (`gateway_restart.json` beside the config): the set of workers the
gateway last loaded, reconciled against the enabled set in config. The pending flag survives page
reloads and gateway downtime; it clears when the gateway answers with a loaded set matching the
config, or when the owner toggles a worker back to the state the gateway is already running.
Deleting a worker also removes its key files that no remaining worker references.

### 3.2 Through the web UI

The Worker page creates workers in modals: a brand-picker modal ("Create worker — choose brand"),
then a per-brand create modal; editing opens a configuration modal for the existing worker. Kaggle
creation is a two-step modal (Step 1 shows the worker token to paste into Kaggle Secrets, §4.2;
Step 2 collects the worker fields including the GPU-quota hours, default 30). The Meta form is a
device-code login form bound to the sidecar (§5.2), not a generic API-key form.

Endpoints (`web/app.py`, `web/workers_api.py`; all require an owner session):

| Endpoint | Effect |
|---|---|
| `GET /api/workers` | Worker rows merged from config, gateway status, and spend against caps; includes `restart_needed` and per-worker `gateway_state` (§8). |
| `POST /api/workers` | Create a worker. Body `type` is one of `kaggle`, `openai`, `anthropic`, `runpod`, `muse`. Returns the creation report (`added`, `type`, `backup`, `restart_needed: true`, plus kind-specific next steps). A duplicate id is **409**; other validation failures are 400. |
| `PATCH /api/workers/{worker_id}` | Edit a worker. Unknown worker → **404**. Returns `updated`, the sorted `fields`, `backup`, `restart_needed: true`. |
| `DELETE /api/workers/{worker_id}` | Delete a worker and its unreferenced key files. Unknown worker → **404**. Returns `removed`, `secret_files_removed`, `backup`, `restart_needed: true`. |
| `POST /api/providers/test` | Connection test (§9). Saves nothing. |
| `GET /api/workers/presets` | The brand catalog of §2 (alias of `GET /api/provider-presets`). |
| `POST /api/workers/kaggle/token` | Mint a Kaggle worker token before the worker exists (§4.2). |
| `POST /api/workers/{worker_id}/start` · `/stop` | Start/stop: for API relays this flips the gateway switch; for Kaggle/RunPod it wakes/stops the machine. |
| `POST /api/workers/{worker_id}/auto` | Toggle autostart for the worker. |
| `POST /api/workers/{worker_id}/auto-click` | Toggle "Kite presses Save Version itself" (Kaggle only, §4.4). |
| `POST /api/workers/{worker_id}/browser` | Open the worker's notebook in Kite's own browser (Kaggle only). |
| `POST /api/system/restart` | Restart gateway services to apply config changes (§3.4). |

Editable fields via PATCH are exactly: `enabled`, `label`, `models`, `concurrency`, `base_url`,
`price_in`, `price_out`, `price_cached`, `daily_cap`, `monthly_cap`, `price_hour`, `idle_minutes`,
`gpu_hours` (Kaggle quota), `kernel`, `via`, and the secret fields `api_key`, `runpod_api_key`,
`kaggle_api_token`. An empty secret field means "keep the stored key"; an empty cap field removes
the cap. A Muse worker's `base_url`, prices, and `api_key` are not editable through PATCH — its
address is the sidecar by definition, its price is 0 on the subscription, and its key is Kite's
sidecar client key; its label, models (Standard only), caps, and concurrency remain editable. A
RunPod worker's `base_url` likewise cannot diverge from the proxy address derived from pod id and
port: a different address would send the pod's key to another host, so it is refused.

Default concurrency: Kaggle 1, API relays 2, RunPod 2 through the web form (the CLI's
`add-runpod` defaults to 4). Default idle timeout: 30 minutes for both Kaggle notebooks and
RunPod pods. Default pod port: 8000.

### 3.3 Through the CLI

The CLI edits the same `config.yaml` with the same validate-then-backup discipline; keys are read
with `getpass` (no echo) into 0600 files, and an existing key file is reused (and tightened to
0600) instead of overwritten. After a CLI change, restart the gateway (`sudo systemctl restart
kite-gateway`, as the commands themselves print) and verify with `kite worker status`.

```bash
# Kaggle pull worker: copy an existing pull worker's models and settings.
# --owner is required: GPU quota is counted per owner. --like picks the template
# (default: the first pull worker).
kite worker add kaggle-an --owner an --like kaggle-han
kite worker token kaggle-an            # mint the worker token (printed once)
kite worker rotate-token kaggle-an     # rotate the long-lived token; update the Kaggle Secret

# API relay worker (OpenAI-compatible or Anthropic). Asks for the API key without echo.
# --model may repeat; NAME=PROVIDER_MODEL maps Kite's name to the provider's id.
kite worker add-api openrouter --kind openai \
  --base-url https://openrouter.ai/api/v1 \
  --model deepseek/deepseek-chat \
  --price-in 0.27 --price-out 1.10 \
  --daily-cap 2 --monthly-cap 30 --concurrency 2

kite worker add-api claude --kind anthropic \
  --model claude-sonnet-5-5 \
  --price-in 2 --price-cached 0.1 --price-out 10 \
  --daily-cap 5 --monthly-cap 100
# Anthropic extras: --max-tokens (default 32768; 8192 for other kinds),
# --stream/--no-stream (default on for Anthropic, off otherwise),
# --fast (fast mode for Opus 5.5 / Fable 5.2 at twice the price — give it its
# own model name and the fast prices), --context (context window told to
# OpenCode). OpenAI-kind extra: --responses (Responses API; measure with
# kite bench first). --no-key: the endpoint needs no key (a local server).

# RunPod worker: an existing pod serving an OpenAI-compatible API (§6).
# Asks for the RunPod API key (pods:write) and the model server's key.
kite worker add-runpod runpod-a100 --pod-id <pod-id> --port 8000 \
  --model qwen3-coder-next --price-hour 1.19 \
  --idle-minutes 30 --daily-cap 10 --monthly-cap 200 --concurrency 4

# Kaggle autostart: let Kite run the notebook when work arrives (§4.4).
kite worker autostart kaggle-han --kernel <kaggle-user>/<notebook-slug> \
  --idle-minutes 30 --token per-launch --via browser --notebook stub
kite worker autostart kaggle-han --kernel <kaggle-user>/<notebook-slug> --off
```

Day-to-day operation:

```bash
kite worker status [--json]     # connected workers and autostart state, from the gateway
kite worker spend               # today/month per API worker, against its spending caps
kite worker start <id> [--model M] [--force]   # start the Kaggle notebook / pod now
kite worker stop <id>           # finish the current job, then end the session / stop the pod
kite worker restart <id> [--model M] [--wait-minutes 20]  # end the Kaggle session, start again
kite worker stub <id>           # print the bootstrap cell for the Kaggle notebook (§4.2)
kite worker browser <id> [--auto-click on|off] [--close]  # Kite's browser for kaggle.com
kite worker warm <id> --days 1-5 --from 08:00 --to 18:00 --min-quota-hours 5
                                # keep an autostart worker up in a weekday window
                                # (Asia/Bangkok) while weekly GPU quota remains
kite worker warm <id> --off
```

There is no `kite worker remove` command: deletion is a web operation (`DELETE /api/workers/{id}`),
which also cleans up key files. Disabling is `enabled: false` in config (web PATCH) followed by a
gateway restart.

### 3.4 Restarting the gateway to apply changes

`POST /api/system/restart` accepts `{"services": ["kite-gateway"], "force": false}` (the default
body). Only `kite-gateway` and `kite-workflow-worker` may be restarted this way; any other service
name is a 400. Duplicate service names are collapsed to one restart each.

The restart is gated on running work:

- If any task is currently leased (running), the endpoint answers **409** naming the task ids —
  restarting would cut the task off. `force: true` overrides: the owner explicitly accepts
  cutting whatever is running.
- If the running-task state cannot be read, the endpoint **fails closed with 409** (never a
  silent pass, never a bare 500) — unless `force` is set, in which case it proceeds and logs a
  warning. The check reads the scheduler store's leased tasks directly, so a long-running task
  older than the 50 newest tasks still gates the restart.
- If the machine does not permit the web layer to restart services, the endpoint answers 501.
- A restart engine failure is reported as a structured `{ok: false, services, error}` report the
  UI can show, not a 500.

## 4. Kaggle workers

A Kaggle worker is a pull worker: the notebook `poc/kaggle_worker/kaggle_model_worker.ipynb` runs
`llama-server` (llama.cpp, GGUF models) on Kaggle's GPU and a pull-worker loop beside it. The
worker heartbeats the gateway every 20 seconds by default, long-polls `GET /worker/jobs`, loads
the requested model if needed, serves the request against the loopback server, and posts the
result back. No tunnel or public URL is opened on the Kaggle side; the notebook connects out to
the gateway's public `/worker/*` address.

### 4.1 The notebook and the model roster

The notebook has **22 cells (11 Markdown, 11 code)**, organized as: GPU/disk check; build
`llama-server` (CUDA `sm_75` for T4, pinned llama.cpp ref `9048bad`, prebuilt binary preferred);
roster and task definition; model selection from attached datasets; `llama-server` startup on
`127.0.0.1:8080` only; an optional context-measurement cell (off by default); task execution;
result export for manual runs; worker mode (the pull-worker loop plus the Kaggle Secrets read);
and a stop cell. In worker mode the notebook loads the model the gateway asks for first, skips the
sample task, and ends the session after `idle_minutes` without a job.

Models come from **GGUF datasets attached to the notebook** (Add Input on Kaggle). The roster in
the notebook is:

| Roster name | Kaggle dataset | Source repo (GGUF) | Quant | Context |
|---|---|---|---|---:|
| `qwen3.6` | `kite-gguf-qwen3-6` (or `kite-gguf-qwen3-6-mtp`) | `unsloth/Qwen3.6-35B-A3B-GGUF` | `UD-Q4_K_M` | 131,072 |
| `devstral` | `kite-gguf-devstral` | `unsloth/Devstral-Small-2-24B-Instruct-2512-GGUF` | `Q4_K_M` | 65,536 |
| `gemma4-26b` | `kite-gguf-gemma4-26b` | `unsloth/gemma-4-26B-A4B-it-GGUF` | `UD-Q4_K_M` | 131,072 |
| `gemma4-12b` | `kite-gguf-gemma4-12b` | `unsloth/gemma-4-12b-it-qat-GGUF` | `UD-Q4_K_XL` | 65,536 |
| `qwen3-coder-next` | `kite-gguf-qwen3-coder-next` | `unsloth/Qwen3-Coder-Next-GGUF` | `UD-Q3_K_XL` | 32,768 |
| `qwen3-coder-30b` | `kite-gguf-qwen3-coder-30b` | `unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF` | `Q4_K_M` | 65,536 |
| `r1-distill` | `kite-gguf-r1-distill` | `unsloth/DeepSeek-R1-Distill-Qwen-32B-GGUF` | `Q4_K_M` | 32,768 |

`r1-distill` is a reasoning model for chat only (no reliable tool calling); it is marked
`chat_only` in routing and never receives a sandbox task. Adding a model to a pull worker is
`kite model add <roster-name> --provider <worker> …`, which requires the model's dataset to be
attached on Kaggle first. If a dataset is not attached, model preparation fails with an explicit
"dataset not attached" error rather than downloading anything.

### 4.2 The worker token and Kaggle Secrets

The gateway authenticates a pull worker by a bearer token; it stores only the token's SHA-256
digest. The owner pastes the token into Kaggle under **Add-ons → Secrets** with the exact name
`KITE_WORKER_TOKEN`, enables it for the notebook, and the notebook reads it through
`kaggle_secrets.UserSecretsClient`.

The web creation flow mints the token before the worker exists, because Step 1 of the modal must
show it:

1. `POST /api/workers/kaggle/token` mints a token, returns it **exactly once**, and keeps only
   its SHA-256 digest with the mint time. A mint not redeemed within **24 hours** lapses; at most
   10 pending mints are kept (the oldest lapses beyond that).
2. The owner pastes the token into Kaggle Secrets as `KITE_WORKER_TOKEN`.
3. Step 2 creates the worker with `POST /api/workers {"type": "kaggle", "worker_token": …}`. The
   token is verified against the stored digest (constant-time) and consumed only after the config
   write succeeds, so a refused creation (bad kernel, duplicate id) can be retried with the same
   token. An unminted or already-used token is refused.
4. The owner pastes the bootstrap cell (`kite worker stub <id>`) into the notebook once — one
   code cell replacing the old cells, keeping the inputs/datasets, GPU T4 x2, Internet, and the
   Secret — then presses **Save Version → Save & Run All → Save**. From then on every run
   downloads the newest worker code from Kite; the cell never needs re-pasting after an update.
   (Pushing the repository's full notebook instead is the `full` autostart option, §4.4.)
5. Restart the gateway (§3.4) so it loads the new worker.

The CLI path is equivalent: `kite worker add …` creates the worker and its token file, then
`kite worker token <id>` prints the token once for the Kaggle Secret. `kite worker rotate-token
<id>` replaces a long-lived token and prints the new one once, with instructions to update the
Secret; rotate whenever a token may have leaked.

### 4.3 GPU quota

Kaggle's free GPU allowance is a weekly quota (30 GPU-hours per week at the time of writing).
Kite mirrors it per worker as `quota.gpu_seconds`: the web form's Step 2 defaults it to **30
hours (108,000 seconds)** and lets the owner change it (`gpu_hours`); when the field is not sent,
a new worker inherits its template worker's quota. Quota is counted **per owner**, so two workers
on one Kaggle account share one allowance — that is why `kite worker add` requires `--owner`.
Quota is consumed by tasks (each task carries a GPU-seconds estimate) and the scheduler refuses
work the remaining quota cannot cover (§1). The `warm` window (§3.3) additionally refuses to
pre-start a notebook once the week's remaining GPU hours — read from `kaggle quota` — fall below
the owner's threshold. A Kaggle session ends at 12 hours regardless; `launch.max_hours` defaults
to 11.5 and may not exceed 12.

### 4.4 Autostart

With a `launch` block in its provider config, Kite starts the notebook itself instead of waiting
for the owner. Autostart triggers when a request reaches the gateway and no connected worker
serves its model, when the chat opens, or when `kite worker start <id>` runs. Configuration
(`kite worker autostart`, or the web form's kernel fields; a Kaggle API token is required and
stored as `kaggle_api_token_<id>`):

| Field | Default | Meaning |
|---|---|---|
| `kernel` | required | `<kaggle-user>/<notebook-slug>` from the notebook URL. |
| `idle_minutes` | 30 | A notebook Kite started ends after this long without a job, so quota is not spent idle. |
| `token` | `per-launch` | Token mode, below. |
| `via` | `api` | `api`: push a new version through the Kaggle API. `browser`: open the notebook in Kite's own browser. |
| `notebook` | `stub` | What a push sends: the one-cell bootstrap (`stub`) or this repository's full notebook (`full`). |
| `max_hours` | 11.5 | Planned run length; also sets the per-launch token expiry. Maximum 12. |
| `model` | — | Model to load first when nothing asks for one. |

Token modes:

- **`per-launch`** (default): Kite writes a fresh token into the pushed notebook. The gateway
  accepts it only until `max_hours + 30 minutes` after the launch (expiry = launch time +
  `max_hours`·3600 + 1800 s); it stores only the token's SHA-256 digest and expiry, persisted so
  a gateway restart still accepts a run in flight. Each launch replaces the previous per-launch
  token for that worker.
- **`kaggle-secret`**: the notebook keeps using its long-lived `KITE_WORKER_TOKEN` Secret, which
  never expires on its own. Kaggle may not attach Secrets to a version pushed through its API; in
  that case the run fails at the worker cell and `kite worker status` shows it. Runs saved on
  kaggle.com (the `browser` path) do receive Secrets.

Start paths:

- **`via: api`** pulls the owner's notebook metadata (attached datasets and settings stay as set
  in the Kaggle UI), substitutes the notebook with `KITE_LAUNCH` filled in (requested model,
  gateway address, token), and pushes it as a new version that runs on GPU T4 x2 — the API
  equivalent of Save & Run All. Kaggle can queue API-pushed runs for hours; after 180 seconds in
  the queue Kite notifies the owner that pressing Save Version on kaggle.com starts immediately.
- **`via: browser`** opens the notebook editor in Kite's own browser (Chromium/Playwright on the
  Kite machine). With the owner's per-worker "Kite presses it itself" switch **off** (the
  default), the owner presses **Save Version → Save & Run All → Save**; the start waits in state
  `waiting` for up to 3,600 seconds. With the switch **on**, Kite presses the three buttons
  itself. Kaggle's terms forbid automated access outside its API: enabling the switch is the
  owner's decision and risk, and the UI and CLI both say so at the switch.

Launch states reported to the web UI and `kite worker status` are `idle`, `launching`, `waiting`
(for a manual Save Version), `starting`, `alive`, and `error`, with the Kaggle-side status
(`queued`, `running`, …), elapsed seconds, the failure count, and a link to the notebook editor.

**Failure circuit-breaker.** A run that stops before the worker connects increments the worker's
consecutive-failure count; a successful connection resets it to 0. At **2 consecutive failures**
(`MAX_FAILURES = 2`) Kite stops autostarting that worker — pushing again would fail the same way —
and the status explains that the owner should fix the cause and start the worker manually
(`kite worker start <id> --force`, or the web start with force). A recent `error` state also
suppresses immediate retries for a cooldown unless forced.

## 5. Meta Muse through the CLIProxyAPI sidecar

Meta's Muse models are served to Kite by **CLIProxyAPI**, an upstream open-source binary
(`router-for-me/CLIProxyAPI`, MIT) running beside Kite as a sidecar. Kite does not vendor or
re-implement it: Kite writes its config, starts and stops it, checks its health, and launches its
Meta login. To the gateway a Muse worker is an ordinary OpenAI-compatible relay at the sidecar's
loopback address, so no gateway code path is special-cased for it.

### 5.1 Pinned binary and config

| Item | Value (from `web/muse_sidecar.py`) |
|---|---|
| Pinned release | CLIProxyAPI **8.1.8** (2026-11-27) |
| Linux amd64 asset | `CLIProxyAPI_8.1.8_linux_amd64.tar.gz`, SHA-256 `3043da238fe86cd336dc8d30eed727a0ce3e0d30c7f9ee014a50576b2f11c6c8` |
| Linux arm64 SHA-256 | `e0e3da2c044b26639165970d4486650477fd39ec492351542c3dc354944f8b41` |
| Listen address | `127.0.0.1:8317` (loopback only) |
| Base URL for workers | `http://127.0.0.1:8317/v1` |
| Models | `muse-spark-1.3`, `muse-wonder-1.0` (Standard only) |
| Worker price | 0 per token — calls ride the owner's Muse subscription |

Installation verifies the archive's SHA-256 against the published hash and refuses a mismatch; a
different version must bring its own published hash — the pinned hash is never reused for another
version. The config is the release's v8 nested layout (`config-version: 8`): server on
127.0.0.1:8317 with discovery off; management remote access off, empty management secret, control
panel disabled; the Muse workers' client keys under `access.api-keys`; the OAuth token store at
`<state_dir>/muse-sidecar/auth` (a config already on disk wins — the manager reads the auth dir
back from it). The client key is Kite's own credential authenticating the gateway to the sidecar;
it is **not** the owner's Meta credential, which lives only in the sidecar's auth dir.

### 5.2 Device-code login (first press bootstraps everything)

Login is the OAuth 2.0 device-code flow (RFC 8628 shape): the sidecar prints a verification link
and a user code; the owner opens the link in a browser and approves; Meta mints the subscription
credential into the auth dir. The routes the form drives (`web/workers_api.py`):

| Route | Effect |
|---|---|
| `POST /api/workers/muse/login` | Start `--meta-login` in the background (202 with the login state). On the **first** press this is also the bootstrap: with no config standing, Kite mints the sidecar client key, writes the v8 config, and starts the sidecar before the login runs — so the first "Log in to Meta" press works before any Muse worker exists. The route then re-starts the sidecar aligned to existing Muse workers' keys, best-effort (a start failure never fails the login itself). |
| `GET /api/workers/muse/login` | Poll the login state (link, code, status). |
| `GET /api/workers/muse/health` | Whether the sidecar reports a logged-in Meta account (and its email when the token store carries one). |
| `GET /api/workers/muse/sidecar/key` | The client key the form prefills. Before any login and with no worker it answers `api_key: null, configured: false` — a usable empty state, not an error. The read is audited; the key is never logged. |
| `GET /api/workers/muse/sidecar` | Sidecar status (installed, pinned version, running). |
| `POST /api/workers/muse/sidecar/start` | Align the config's `access.api-keys` to the Muse workers' keys (read from their 0600 secret files, never from the browser) and start; restarts when the accepted keys changed. With neither a worker nor a stored config it refuses 409 — log in first. |
| `POST /api/workers/muse/sidecar/stop` | Stop the sidecar. |

Operational details: the pinned binary issues one device code valid for 600 seconds; the manager
rotates it every 60 seconds by restarting `--meta-login` so the form always shows a fresh code,
and a login attempt times out after 300 seconds. Orphaned `--meta-login` processes left by a Kite
restart are retired before a new login spawns, so exactly one device flow stands.

Health is judged on two independent evidences — a listed Muse model, or a credential document in
the auth dir. A sidecar that answers `200 {"data":[]}` (verified live on 2026-12-02) is reported
as **not logged in**, never as a login; that live run also confirmed the key checks (401 without
or with a wrong key, 200 with the client key) on 127.0.0.1:8317.

Creating the worker is then `POST /api/workers {"type": "muse", …}`: it adopts the sidecar key
the form prefilled (or Kite generates one, at least 24 characters), stores it as the worker's
sealed `api_key_<id>` file, defaults to both Standard models, and prices the worker at 0 per
token. A supplied base URL other than the sidecar's is refused — a Muse worker is sidecar-bound
by definition. Restart the gateway (§3.4) and the worker serves like any other relay. Optional
daily/monthly spending caps can still be set on a Muse worker; at price 0 they never bind, but
the cap machinery is identical.

## 6. RunPod workers (rented GPU machines)

### 6.1 Ownership boundary

The owner creates the pod **once** in RunPod's console: a GPU, an image serving an
OpenAI-compatible API (vLLM `vllm serve <model> --host 0.0.0.0 --port 8000 --api-key …`, or
llama-server), the model port exposed as HTTP, and a volume so the model is not re-downloaded at
each start. **Kite never creates or deletes pods.** It only switches the existing pod on and off
through RunPod's REST API v2 (`POST /v2/pods/{id}/action` with `start`/`stop`, `GET
/v2/pods/{id}`; v1 retired 1 Dec 2026) and reaches the model server through RunPod's HTTPS proxy
at `https://<pod-id>-<port>.proxy.runpod.net/v1`. That proxy address is derived from pod id and
port and is the only base URL a RunPod worker may have (§3.2). The RunPod API key (permission
`pods:write`) lives in a 0600 file and is sent only to `api.runpod.io`; the model server's own
key, when the server requires one, is a separate secret. A 409 from RunPod on start/stop is
treated as "already in that state" and the flow continues.

### 6.2 Start and stop

- **Start** when a request for one of the pod's models arrives and no worker serves it and no free
  autostart worker (Kaggle) could, or on `kite worker start <id>`. Kite asks RunPod to start the
  pod, polls every 10 seconds until RunPod reports it running and the model server answers
  `GET /models`, and only then does the relay worker take jobs. Starting is refused up front when
  the worker is already over its spending cap.
- **Stop** when `idle_minutes` (default 30) pass without a job, when the daily or monthly spending
  cap is reached (checked every 30 seconds, with an owner notification), on `kite worker stop
  <id>`, or when a start has not finished within `start_timeout` (default 900 seconds, minimum
  60) — a broken pod must not bill all day. A pod that RunPod reports stopped mid-start is also
  abandoned as a failed start.
- **Adoption**: if Kite restarts while the pod is running, the pod controller takes the running
  pod over, restarts its idle clock, and resumes billing from the durable cursor (below), so the
  hours the gateway was down are counted too.

Pod states surfaced to the UI are `off`, `starting`, `up`, `stopping`, and `error`, with the last
RunPod status (`RUNNING`, `EXITED`, …), the hourly price in force, and a console link. The relay
streams answers for pods (RunPod's proxy closes a request that sends nothing for 100 seconds), and
the relay timeout for a pod worker is 1,800 seconds.

### 6.3 Billing

Cost is hours running × hourly price — the owner's `price_hour` when set, else the price RunPod
reports for the pod. Accruals flush to the spend ledger every 600 seconds and on stop, and each
flush saves a billing cursor (the timestamp billing has been counted up to) in the spend store;
adoption after a gateway restart resumes from that cursor. Caps work exactly as for token-billed
relays (§7): a capped pod is stopped and not restarted until the cap window resets.

## 7. Spending caps and the spend ledger

### 7.1 Reserve, then settle

Every paid relay request is priced twice (`relay.py`):

1. **Reserve.** Before the provider is called, the request's estimated maximum cost is held
   against the worker's daily and monthly spending caps. The estimate prices the prompt at
   roughly 4 characters per token (messages plus tools, deliberately generous) at the higher of
   the input and cache-write prices, plus the completion bounded by the request's `max_tokens`
   clamped to the worker's ceiling (8,192 by default, 32,768 for Anthropic), times `n` for
   multi-answer requests — all over 1,000,000. The check and the hold are one synchronous step
   (settled + held + estimate must not pass either cap), so concurrent requests cannot together
   overspend a cap by more than their own estimates. A request whose estimate alone would pass a
   cap is refused before any money moves. Reservations live in memory (a gateway restart releases
   them, correctly — the requests they held died with the process) and are forgotten after 7,800
   seconds.
2. **Settle.** After the answer, the hold settles at the real cost computed from the provider's
   reported usage: fresh prompt tokens at `price_in`, cache-read tokens at `price_cached`
   (defaulting to `price_in`), cache-written tokens at the cache-write price (Anthropic: 1.25×
   input for a 5-minute cache, 2× for 1 hour, unless configured), completion tokens at
   `price_out` — all per 1M. **When the provider reports no usage, or usage that cannot be
   trusted** (missing counts, strings, negatives, non-finite values, no prompt tokens at all),
   **the hold settles at the full estimate, never at zero** — the provider still charged for the
   answer; it just did not say how much. The same full-estimate settlement applies when a stream
   breaks mid-answer or the client cancels after generation began. Only when the provider was
   never charged (the call failed before generation) is the hold released without counting.

Caps are enforced twice: `over_cap` on settled money gates whether the worker takes new jobs at
all (checked on its heartbeat cycle), and `reserve` gates each paid request. A worker that
reaches a cap stops taking jobs — the queue goes to other workers — and the owner is notified
once. A non-finite cap fails closed (treated as already reached), because a NaN comparison would
never bind. When the *provider's own* spend limit answers (its console limit, not Kite's), the
worker is held until 00:00 UTC and retried after.

### 7.2 Windows and durability

Cap windows are **UTC**: the daily cap resets at 00:00 UTC, the monthly cap on day 1 UTC. The
ledger counts USD per worker per UTC day and month (`_day`/`_month` use `gmtime`). Negative or
non-finite amounts are never counted — spend does not run backwards and NaN is not money.

Settled amounts are durable: each charge is appended to a small SQLite store (`spend.sqlite3`,
WAL mode, `spend_ledger.py`), and the day/month totals are rebuilt from it at startup. The
journal keeps its human-readable `spend` lines; pre-existing journal lines are imported into the
store exactly once, so deleting or damaging the journal no longer resets caps to zero. The web UI
shows per-worker `today_usd`/`month_usd` against the caps, `GET /api/spend` aggregates by day,
and `kite worker spend` prints the same table in the terminal. RunPod hourly billing (§6.3)
settles into the same ledger, so token and machine costs share one set of caps.

### 7.3 Free workers go first

While a free worker that can take a job is up, a paid worker leaves the job alone for **5 seconds**
(`free_first_seconds = 5.0` in `gateway.py`): in job picking, a paid worker skips a job younger
than 5 seconds when another non-paid worker is alive, not draining, not stopped, and serves the
job's model. Two exceptions keep correctness over thrift: a job pinned to the paid worker, and a
job whose affinity owner is that worker (the follow-up request of a task already running there,
whose KV cache is warm). After 5 seconds the paid worker may take the job — free-first is a
preference window, not a block. "Paid" means a relay with a non-zero price or a pod; Kaggle
workers and zero-priced relays (including Muse on the subscription) are free for this rule.

## 8. Worker state: what READY means

The gateway does not publish a status enum for workers. Its status report (`GET /status` on the
gateway, surfaced through `GET /api/workers`) carries booleans and counters derived from
heartbeats:

| Field | Derivation |
|---|---|
| `alive` | `ready` **and** `now − last_seen ≤ heartbeat_timeout_seconds` |
| `busy` | The worker currently holds at least one job (`running` is the count) |
| `slots` | The worker's concurrency slots |
| `loaded_model` / `cached_models` | As reported in the heartbeat payload |
| `draining` | The worker is finishing its jobs and taking no new ones |
| `seconds_since_heartbeat` | `now − last_seen`, rounded to 0.1 s |
| `stop_requested` | An owner stop is in force for the session holding the worker |

**READY, precisely:** a worker is ready to take work when its latest heartbeat payload carries
`ready: true` and that heartbeat is no older than `heartbeat_timeout_seconds` — **90 seconds by
default** (`gateway.heartbeat_timeout_seconds`, minimum 10). That conjunction is the `alive`
field, and job assignment additionally requires not draining, a free slot, and no stop in force.
A worker that is heartbeating but still loading a model is *present* (connected and staying) but
not *alive* in this sense: queued requests for its models keep waiting instead of failing, and
autostart treats it as coming. A worker silent for more than the heartbeat timeout has its
in-flight jobs requeued (or failed after the attempt limit; a job whose answer already streamed
to the client is failed rather than retried).

Two vocabularies exist and must not be conflated:

- `protocol.py` defines a `WorkerStatus` enum (`STARTING`, `READY`, `BUSY`, `STOPPED`, `FAILED`)
  for scheduler worker profiles — the dispatcher's view of a worker.
- The **gateway has no `OFFLINE`/`BUSY` enum**: its status is the derived booleans above. There is
  no "offline" value to read; absence of a fresh heartbeat *is* the offline signal, and `busy` is
  a boolean, not a state.

The web layer adds its own reading discipline on top: each worker row carries `gateway_state` —
`loaded` or `not_loaded` when the gateway answered with a usable worker list, and `unknown` when
the gateway did not answer or answered unusably. `unknown` affirms nothing about the gateway
side; the row still shows config and spend, and `restart_needed` (§3.1) is computed from the last
observed loaded set so it stays correct while the gateway is down. Malformed gateway fields
(NaN heartbeats, string counters, foreign keys) are normalized to the row contract, never copied
verbatim into the page.

## 9. Connection test: what it proves

`POST /api/providers/test` runs `test_connection` (`web/workers.py`) against exactly the address,
key, and models typed in the form. It saves nothing. The whole probe has a 20-second timeout.
For API workers it is a **two-tier** test:

1. **List models.** `GET <base>/models` (Anthropic: `GET <base>/v1/models` with `x-api-key` and
   `anthropic-version` headers; other kinds: `Authorization: Bearer <key>` when a key is typed).
   A non-200 answer, or a body that is not a model list, fails the test with the provider's
   (key-redacted) error text. At most 50 model ids are kept from the listing.
2. **Probe one chat token.** `_chat_probe` sends the smallest possible chat call — `max_tokens: 1`,
   one user message `"ping"` — to `/chat/completions` (Anthropic: `/v1/messages`) for the typed
   model (or the first listed model when none is typed). It records `latency_ms` and whether the
   provider reported token `usage` (`usage_reported`) — without usage, Kite can only settle later
   calls at the full estimate (§7.1), so the form surfaces it. A failed probe never undoes a
   successful listing: the result stays `ok: true` with `model_ok: false` and the reason in
   `chat_detail`.

### 9.1 The three model verdicts

The result carries `model_verdict` for the probed model (`model_tested`), separating what the
probe actually proved:

| Verdict | Meaning | Form behavior |
|---|---|---|
| `ok` | The model answered the 1-token probe. | Green success. |
| `inconclusive` | The attempt proved nothing about the model: timeout, network error, HTTP 5xx, 429, 401/403, or a 4xx whose body never mentions the model. A retry might work. | **Yellow warning; saving is allowed.** |
| `unusable` | The model is proven unusable: the typed model is absent from a complete listing (fewer than 50 models listed, so the listing was not truncated), **or** the probe was refused with HTTP 400/404 whose error body names the model (`model_not_found`, invalid model, a model `not_found_error`). | **Red; the save button is locked** until a probed field (model, base URL, key, kernel/token, pod fields) is edited, which clears the result and unlocks saving. |

Edge rule at the listing cap: when exactly 50 models are listed, the typed model might sit beyond
the cut, so absence proves nothing — the chat probe decides instead of the listing. Editing a
field the test did not probe (label, caps, prices) keeps the displayed result; editing a probed
field clears it. A plain connection failure (no listing at all) carries no model verdict and does
not lock saving by itself — the form shows the failure, and the verdict machinery engages only
once a model was actually probed. (For compatibility, a backend answer without `model_verdict`
is read from `model_ok`: false → `inconclusive`, true → `ok`.)

### 9.2 Per-kind probes

- **OpenAI-compatible / Anthropic**: the two tiers above. The base URL must be `http(s)://…`
  without embedded userinfo; an Anthropic base URL ending in `/v1` is normalized because the
  probe appends `/v1/…` itself. Keys with control characters are refused with the real reason
  instead of escaping as a 500.
- **Meta (Muse)**: probed at the loopback sidecar with its own state table — no key yet (log in
  first; nothing is called), sidecar unreachable, HTTP 401 (wrong client key), 200 with no Muse
  model listed (not logged in to Meta; no chat call is made), typed model not among the listed
  Muse models (`unusable`), otherwise the same 1-token probe. A non-loopback base URL is refused
  so the sidecar key never leaves the machine.
- **RunPod**: reads the pod through the RunPod API (`GET /v2/pods/{id}`) and reports its status
  and hourly cost. It does not start the pod or call the model server.
- **Kaggle**: asks the Kaggle CLI for the kernel's status using the typed kernel
  (`<user>/<slug>`) and Kaggle API token.

Every upstream error body is treated as untrusted: the presented key is redacted to `***` before
any text reaches the form, the journal, or an audit record.

## 10. Troubleshooting

| Symptom | Likely cause and check |
|---|---|
| Worker saved but never appears as loaded | The gateway has not restarted since the change: `restart_needed` is set (§3.1). Restart via `POST /api/system/restart` or `sudo systemctl restart kite-gateway`. |
| Restart answers 409 | A task is leased/running, or the task state could not be read (fail-closed). Wait for the task, or restart with `force: true` accepting the cut (§3.4). |
| `gateway_state: unknown` on every row | The gateway is not answering (or answering unusably). Config and spend still render; check the gateway service, then re-read. |
| Kaggle worker connects, then drops after ~90 s | Heartbeats stopped: the notebook session ended, the model server died, or the session was stopped on Kaggle. Check the notebook log and `kite worker status` (`seconds_since_heartbeat`). |
| Kaggle autostart no longer tries | Two consecutive runs stopped before connecting (`failures: 2`). Fix the cause named in the launch detail (commonly a missing dataset or Secret), then `kite worker start <id> --force` (§4.4). |
| Autostart run queued for hours | Kaggle queues API-pushed runs. Open the notebook and press Save Version, or switch the worker to `via: browser` (§4.4). |
| Worker takes no jobs, reason mentions a cap | The daily/monthly spending cap is reached on settled money, or a reservation would pass it. `kite worker spend` shows the totals; caps reset 00:00 UTC / day 1 UTC (§7.2). |
| Spend jumps by the full estimate | The provider reported no (trustworthy) usage for that call, so it settled at the estimate (§7.1). Check `usage_reported` in the connection test (§9). |
| Muse test says "not logged in" | The sidecar lists no Muse model. Complete the device-code login (§5.2); a 200 with an empty model list is not a login. |
| Muse test answers 401 | The client key does not match the sidecar config. Re-run the login bootstrap or `POST /api/workers/muse/sidecar/start` to realign keys (§5.2). |
| RunPod pod starts, then stops by itself | Start timeout (model server never answered within `start_timeout`), idle timeout, or cap — the pod status `detail` names which (§6.2). |
| Test verdict `unusable` on a model that exists | The typed name differs from the provider's id. Use `name=provider-model-id` mapping, or pick the id from the listing the test returned (§9.1). |
| Test verdict `inconclusive` repeatedly | Network, rate limit, or provider 5xx — nothing about the model is proven. Saving is allowed; retry the test, and check the provider's status before blaming the key (§9.1). |

## 11. Security notes

- Keys are 0600 files, sealed at rest through the web layer, referenced from config by path only,
  and redacted from every error, log, journal line, and audit record. Worker tokens are stored as
  SHA-256 digests; per-launch Kaggle tokens expire with the run (§4.4). See
  [Security](security.md) for the full model.
- A worker's output is untrusted input to Kite: patches return as review bundles, and only the
  owner's **confirmation code** at the **approval gate** applies or commits them (§1). Workers
  never hold GitHub credentials for pushing; see [Architecture](architecture.md).
- The Muse sidecar binds loopback only, with its management surface disabled (§5.1); the Kaggle
  model server binds loopback inside the notebook (§4.1); the RunPod key goes only to
  `api.runpod.io` (§6.1). Deployment hardening for the gateway's public `/worker/*` surface is in
  [Deployment](deployment.md).

## 12. Code map

| Concern | File |
|---|---|
| Brand catalog, reference prices | `poc/kaggle_worker/web/presets.py` |
| Worker reads/writes, restart-pending state, connection tests | `poc/kaggle_worker/web/workers.py` |
| Muse sidecar routes, Kaggle token route, presets alias | `poc/kaggle_worker/web/workers_api.py` |
| HTTP routes (workers, restart, spend) | `poc/kaggle_worker/web/app.py` |
| Form modal, verdict presentation | `web/src/pages/WorkerForm.tsx`, `web/src/pages/testResultLogic.ts` |
| CLI (`kite worker …`) | `poc/kaggle_worker/cli.py` |
| Gateway queue, heartbeat readiness, free-first | `poc/kaggle_worker/gateway.py` |
| Relay calls, reserve/settle, cap enforcement | `poc/kaggle_worker/relay.py` |
| Durable spend store, pod billing cursors | `poc/kaggle_worker/spend_ledger.py` |
| Kaggle autostart, per-launch tokens, failure breaker | `poc/kaggle_worker/launcher.py` |
| Kaggle notebook, model roster | `poc/kaggle_worker/kaggle_model_worker.ipynb` |
| Pull-worker loop | `poc/kaggle_worker/pull_worker.py` |
| RunPod client and pod controller | `poc/kaggle_worker/pods.py` |
| CLIProxyAPI sidecar lifecycle and login | `poc/kaggle_worker/web/muse_sidecar.py` |
| Scheduler routing and eligibility | `poc/kaggle_worker/routing.py` |
| Config schema and validation | `poc/kaggle_worker/config.py` |
| Confirmation codes (approval gate) | `poc/kaggle_worker/confirm.py` |

Quality of a worker's models is measured, not asserted: see [Bench standard v2](bench-standard-v2.md)
for how bench results become routing scores, and [Development](development.md) for running the
test suites that pin the behaviors described here.
