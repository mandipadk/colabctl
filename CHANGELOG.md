# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and the project aims to adhere to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.0] - 2026-12-23

Colab access through Google's official API, automatic release of idle runtimes, and sessions that
last beyond an hour.

### Added

- **Official Colab API.** The new `api` transport creates runtimes through Google's public API.
  The new default, `auto`, uses it and falls back to the `colab` tool when the account has no
  quota project. `COLABCTL_TRANSPORT` and `-t` override it.
- **Getting a GPU.** Accelerator ladders move on when a machine is not available, and `--wait 30m`
  keeps trying. `--high-mem` asks for more memory, `new --runtime-version` pins the Colab image,
  and `colabctl gpus` lists what the plan allows.
- **Automatic release.** `--autostop`, `--max-lifetime`, and `colabctl autostop` make a runtime
  release itself, even when the local machine is offline.
- **Live `doctor`.** It checks the login, API access, GPUs, sessions, and compute units, and gives
  the fix for each problem. `--offline` keeps it local.
- **`run` brings its environment:** script arguments after `--`, `--req`, `--env`, `--upload`,
  `--download`, and `--name`. `exec` gains `--file` and `--env`.
- **Folder transfer** in `upload` and `download -r`.
- `job resume` runs a job that has ended again on a new runtime.
- `--json` for `new`, `sessions`, `status`, `gpus`, `quota`, and `doctor`; `colabctl --version`.
- MCP: `check_account` and `set_autostop`; ladders, waiting, and automatic release for
  `allocate_runtime` and `submit_job`.

### Changed

- The default transport is `auto` instead of `cli`. Existing `cli` sessions keep working.
- Detached jobs no longer need the `native` transport.
- `status` exits with 1 when the session is not running.
- `gc --release-orphans` asks before stopping unknown runtimes, and never touches runtimes of the
  `colab` tool or another transport.
- The `colab` tool installed with colabctl is preferred over another one on `PATH`, and 0.8 or
  newer is required.
- The `cli`, `sdk`, and `mcp` extras include the `native` dependencies.
- A runtime that is to be released at the end of a program also releases itself after an idle hour,
  in case the program never gets there.
- `--auth` with anything but `adc` uses the `cli` transport, the only one with other logins.
- Relative remote paths are under `/content`, and new kernels start there, as in a notebook.

### Fixed

- Several processes can share one session. Each used to get its own kernel, so variables were
  missing and `interrupt` stopped the wrong one.
- `--timeout` interrupts the code instead of leaving it running, and the output so far is kept.
- A dropped connection no longer hangs a call or loses its result.
- Sessions keep working past the first hour, when the runtime's access token expires: also after
  the computer slept, and during a transfer that takes longer.
- A dead kernel is reported, and the next call starts a new one.
- Long output is streamed by the `cli` transport, which also stopped after five minutes.
- Refused allocations say why: none available, not on the plan, or too many running. A server
  error during allocation can no longer leave an unknown runtime behind.
- Interrupting an allocation releases the runtime being created.
- Finished jobs are never run again, and two processes never restart the same job. If a runtime
  released itself before anyone looked, the job is reported as `LOST`. Results and logs are saved
  locally and stay readable after the runtime is gone. A job that fails to start releases its
  runtime.
- `run --download` also fetches files after a timeout or a crash.
- Warnings, such as moving on to another accelerator, are shown instead of being dropped.
- File names with spaces or special characters, and downloads that were cut short.
- `status` no longer reports a released runtime as idle.
- Python errors print as a normal traceback.
- The Agent Skill listed options that do not exist.

## [0.5.0] - 2026-06-29

Distribution and polish: cross-platform locking, a documentation site, and public project
governance.

### Added

- **Real documentation site** — Material for MkDocs with an API reference auto-generated from the
  package's own docstrings + type hints (`mkdocstrings`). Worked **examples are executed when the
  docs build** (`markdown-exec`), so a stale snippet fails CI. Auto-deploys to GitHub Pages on
  push to `main`.
- **Project governance** — `SECURITY.md` (private vulnerability reporting + the secret-handling
  guarantees a report is measured against), `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1), and
  Dependabot (weekly grouped Python + GitHub Actions updates).

### Changed

- **Cross-platform (Windows-safe) file locking.** The durable state store and encrypted secret
  store now guard their read-modify-write with the cross-platform `filelock` package instead of
  POSIX `fcntl.flock`, which **silently no-op'd off-POSIX** — making concurrent `colabctl`
  invocations on Windows a last-writer-wins corruption risk. `filelock` (zero transitive deps) is
  now a core dependency. The `FileLock` API is unchanged; it gains a `timeout` and always locks
  exclusively (the POSIX shared-read mode is dropped — reads are rare and fast for single-user
  tooling).

## [0.4.1] - 2026-06-25

Patch over 0.4.0.

### Fixed

- **Experiment tracking no longer crashes when no secret store is available.** On a headless
  machine with no OS keyring backend, `default_secret_store().get` raised `NoKeyringError`, so a
  tracked run (`@remote(track=…)` / `job run --track`) crashed instead of running. A
  missing/broken secret backend now **fails open** — no credential found → run the workload
  without tracking (W&B → `WANDB_MODE=disabled`).
- **Tolerate Colab's new `ineligibleGpus` ccu-info field.** The additive field is surfaced as
  `CcuInfo.ineligible_gpus` and in `colabctl quota` (`GPUs (n/a):`). The scheduled
  compatibility check detected the shape change, and its reviewed baseline was updated.

## [0.4.0] - 2026-06-25

Agent-native delivery + the production-trust layer: durable jobs that agents recognize as MCP
Tasks, coded errors, one-shot tools, an audit ledger, `colabctl doctor`, structured logging,
and W&B/MLflow/Hydra integration. (Test suite 813 → 861.)

### Added

- **MCP Tasks-shaped durable jobs.** Detached-job MCP responses now carry a `taskId` (= job id)
  and a `status` in the SEP-1686 vocabulary (`working`/`completed`/`failed`/`cancelled`), so
  agents treat colabctl's VM-durable jobs as MCP Tasks — the durability primitive that survives
  the agent's context *and* the server. (Tasks-shaped now; native `task=True` deferred until the
  experimental lifecycle stabilizes.)
- **Coded errors across the MCP/SDK boundary.** Every error carries a stable `code`, a
  `category`, and a `remediation` hint (`to_dict()`), surfaced through the MCP tools — agents
  branch on the code (e.g. `QUOTA_EXCEEDED` → try another backend) instead of parsing strings.
- **One-shot agent tools** `run_once` / `run_file` — collapse allocate→run→teardown into one
  MCP call.
- **Append-only lifecycle+cost audit ledger** + `colabctl audit` — a chronological trail of
  submit/auto-resume/run events with `$` + ids, the forensic record behind the durability and
  cost-safety guarantees.
- **`colabctl doctor`** + an MCP `health_check` tool — offline preflight checks (ADC creds, the
  `colab` binary, configured backends, state-store health, agent skill) that answer "why won't
  this run" before you burn time.
- **Structured JSON logging + correlation IDs** — `configure_logging(json_logs=True)` /
  `COLABCTL_LOG_JSON=1`, a `correlation_context` that tags every log line with `job_id`/
  incarnation (greppable across a 12h cross-reassignment job), and a thin `set_event_sink` hook
  for an OpenTelemetry exporter (no otel dependency).
- **Experiment tracking — W&B + MLflow** via `@remote(track="wandb"|"mlflow")`, `job run
  --track`, and MCP `submit_job track=`. Credentials come from the secret store and are injected
  as env (never baked into pickled code); autolog is enabled on the runtime; the run is tagged
  with the job id; and the run id/URL is captured into the audit ledger (two-way lineage). Creds
  are re-resolved on auto-resume — never persisted in state.
- **`colabctl-hydra-launcher`** (separate distribution) — `hydra/launcher=colab` runs each
  Hydra `--multirun` job as a durable detached colabctl job, fanning a sweep across runtimes.

### Changed

- `JobSpec.env` is now threaded into the detached runner (previously ignored) — a general fix
  that also carries the tracking env. `StoredJob` persists the user env + tracker name (never
  credentials).

## [0.3.7] - 2026-06-25

Spot-tier support and an Agent Skill so AI agents can discover and drive colabctl.

### Added

- **Vast.ai backend** (`--backend vast`) — a bid-marketplace GPU backend (raw `/api/v0` over
  httpx, no SDK). Searches host offers filtered by reliability, picks the cheapest, and
  bid-launches a spot/interruptible instance (`--spot`, needs a `--max-price` bid; fail-closed).
  Now the cheapest A100/spot in the price table, so cost routing prefers it.
- **Spot preemption recovery** — preemption (which Vast gives *no* warning for; detected via the
  `actual_status`/`intended_status` tuple) raises a retriable error *after* tearing the host
  down, so the existing bounded router failover re-bids on the next candidate or falls back to
  on-demand for idempotent jobs. RunPod's uncleared bid takes the same path.
- **Agent Skill + `colabctl skill install`** — ships a Claude Code Agent Skill (bundled in the
  wheel) so an AI agent *discovers* colabctl and knows which commands/examples to use — the
  know-how layer that complements the MCP server's typed tools. `colabctl skill install
  [--user|--project] [--force]` / `status` / `uninstall` copies it into `~/.claude/skills/`
  (Claude Code doesn't scan site-packages); version-stamped, with an opt-out first-run hint
  (`COLABCTL_NO_SKILL_HINT`). Added `AGENTS.md` for contributors.

## [0.3.6] - 2026-06-24

Cost-aware routing to the cheapest qualifying catalog entry, spot support, and an out-of-box
install fix.

### Added

- **Cheapest-first cost routing.** A backend-neutral price model (`colabctl.cost`: `GpuPrice`
  rows, a `PriceSource` chain, a `PriceCatalog` facade) over a hand-maintained static table.
  `job run --cheapest --allow colab,modal,runpod` orders candidates by `$/hr` and composes
  with the existing capability/failover routing.
- **Fail-closed budget caps** (OpenRouter `max_price` semantics — a guarantee, not a
  preference): `--max-price` (per-job `$/hr` ceiling) and `--budget` (cumulative USD cap read
  from the persisted ledger, so a restart/auto-resume can't reset spend and slip past it). If
  nothing qualifies, it **refuses to launch** — never silently picks a pricier backend.
- **Cross-backend USD spend ledger** + `colabctl spend`; each cost-routed run records an
  estimated `SpendRecord`, so spend is auditable and the cumulative cap has live data.
- **`colabctl cost [--gpu A100] [--spot] [--live]`** — dry-run price estimator, cheapest-first.
  `--live` overlays a cached, plausibility-guarded **ComputePrices** market feed (the static
  table stays the deterministic, offline-safe routing floor and the fallback).
- **`colabctl spot-risk`** — per-accelerator spot interruption-rate + savings from AWS's free
  Spot Advisor feed (directional reference; H100 <5% … T4 >20%).
- **RunPod spot tier** — `--spot` bids via the GraphQL `podRentInterruptable` path (the SDK
  has no bid param) with a fail-closed max bid; advertises `supports_spot`/`prepaid_wallet`/
  `preempt_notice_seconds`.

### Fixed

- **`colabctl[all]` now works out of the box.** The default `cli` transport drives Google's
  `colab` binary, but colabctl never shipped it — a fresh `uv tool install "colabctl[all]"`
  couldn't run until you *separately* installed google-colab-cli. Now `google-colab-cli` is
  bundled in the `cli`/`all` extras, and the transport resolves `colab` from colabctl's own
  environment (uv-tool installs a dependency's script into the venv but not onto PATH). A
  genuinely missing binary now yields an actionable error pointing at the fix + the binary-free
  `-t native`/`-t browser` transports.

### Changed

- **Requires Python 3.12+** (google-colab-cli's floor). Live price feeds degrade
  cached → static so a feed outage never breaks routing; aggregator unit-error rows (e.g. a
  per-minute price mislabeled hourly) are dropped by per-accelerator plausibility floors.

## [0.3.5] - 2026-06-24

Durability + credibility release. A native **headless keep-alive** that actually works, the
failover/auto-resume/`@remote` claims made real and bulletproof, crash-safe checkpoints, and
the notebook runner finally reachable. (Test suite 708 → 758.)

### Added

- **Headless token-auth keep-alive (native).** The native transport keeps a runtime alive
  with the tunnel ping (`GET /tun/m/<endpoint>/keep-alive/?authuser=0` + `X-Colab-Tunnel:
  Google`, the google-colab-cli recipe) — no browser tab, no kernel needed. Live-validated
  to hold a runtime **100+ minutes past idle** with zero activity; `Capabilities.keepalive`
  is now `True`. (Colab's hard 12/24h cap still applies, so durable long jobs rely on
  checkpoint + auto-resume regardless.)
- **Opt-in cross-backend failover** — `colabctl job run --backend colab --allow colab,modal,
  vertex` (and MCP `run_job(allow=…)`) route through the capability router, so a Colab outage
  degrades to the next backend. (Wires what was previously dead code.)
- **`colabctl notebook run nb.ipynb --param k=v --gpu T4 [--detach] [--out executed.ipynb]`**
  and an MCP `run_notebook` tool — papermill-style parameterized execution on a remote GPU,
  emitting an executed `.ipynb` artifact. (The runner existed but was unreachable.)
- **`@remote(requirements=[…], env={…})`** — declare pip deps + env on the runtime; cloudpickle
  is pinned to the host version (fixes the by-value-pickle skew). Remote exceptions now
  **re-raise as native Python objects** locally, with the remote traceback attached.
- **Durable-job observability**: a state-transition event log + `colabctl job history`;
  `colabctl job gc` (reconcile dead jobs to FAILED, prune terminal records past a TTL) and
  `colabctl job rm`.
- **`colabctl update`** — self-upgrade to the latest PyPI release (auto-detects uv-tool vs pip).
- Friendly missing-extra errors on a bare install; the scheduled compatibility check reports
  failures through a GitHub issue.

### Fixed

- **Bounded auto-resume.** A flapping runtime no longer re-allocates paid GPUs forever — a
  hard incarnation cap + exponential backoff + a terminal `FAILED` state (the worst cost
  footgun, closed).
- **Crash-safe checkpoint versioning.** Runtime-direct Drive uploads are now two-phase +
  end-to-end MD5-verified (temp blob → verify → promote), so a crash or a corrupt upload can
  never destroy the last-good checkpoint (was overwrite-in-place with a size-only check).
- **Process liveness.** A runner killed without writing an exit code (OOM/SIGKILL) now
  resolves to `FAILED` instead of lying `RUNNING` forever.
- **Atomic, locked secret writes.** `EncryptedFileSecretStore` was a bare `write_text` that
  corrupted *all* secrets on a crash; it now writes via temp-file + `fsync` + `os.replace`
  under a lock (extracted to a shared `colabctl.fsutil`).
- **Log stitching.** Auto-resume no longer silently resets the log to zero — `logs`/`result`
  show a continuous, attributable view with incarnation boundary markers.
- **Streaming `run`/`exec`** so long interactive runs no longer look hung.
- Ship `py.typed` (the `Typing :: Typed` classifier was unbacked); single-source `__version__`.

## [0.3.0] - 2026-06-11

This release added persistent cross-process sessions, detached runtime processes, poll-triggered
job relaunch, real-size data movement, runtime-direct Drive helpers, authentication commands,
and a browser transport. (Test suite 555 → 708.)

### Added

- **Persistent state store** (`~/.colabctl/state.json`, atomic write + `flock`): sessions
  and jobs are durable across processes. A runtime created in one process is **attachable**
  from another (`colabctl attach`), `stop` is truthful, and `colabctl gc` reclaims orphans.
  Corruption is quarantined and the on-disk schema is versioned.
- **Detached jobs** — submit long work that outlives your client. Jobs run as a supervised
  stdlib process on the VM (the kernel is a *control plane*, not the data plane), so a
  dropped websocket costs a reconnect, not the job. `colabctl job run --detach`, with
  `status` / `logs -f` (resumes exactly after a disconnect) / `result` / `cancel` / `list`,
  mirrored in the SDK and MCP server (`submit_job`, `job_status`, `job_logs`, `job_result`,
  `cancel_job`).
- **Auto-resume** (`--resumable`): a later job poll can detect a reclaimed runtime, allocate a
  replacement, and relaunch the stored workload. The workload restores its own external
  checkpoint.
- **Runtime-direct file transfer** over the Jupyter contents/files REST API — chunked
  upload, ranged streaming download (with fallback) — so real-size inputs/outputs move
  without the kernel in the data path (`gpu.upload()` / `gpu.download()`).
- **Runtime-direct Drive checkpoints** — the VM uploads model state straight to **your**
  Google Drive (resumable upload, ranged restore), no client memory/bandwidth in the path,
  wired into the lifecycle manager for automatic restore on re-assignment. A short-lived
  token is injected to a `0600` file on the VM; the ADC quota project is auto-detected.
- **Auth UX** — `colabctl auth login` (runs the gcloud ADC login with the exact scopes
  colabctl needs), `auth status` (account · scopes · Drive quota project · what to fix, via
  tokeninfo introspection), and `auth scopes` (prints the manual command).
- **Quota & spend guard** — `colabctl quota` shows the compute-unit balance, burn rate, and
  runway; a pre-allocation **spend guard** refuses to burn a zero-balance account (override
  with `--yes`), and a 412 on allocation hints at `gc`.
- **Allocation ladder** — `allocate(gpu="A100,L4,T4")` / `--gpu A100,L4,T4` tries each
  accelerator in turn.
- **Browser transport** (`-t browser`) — drives a Colab notebook through Colab's own
  (live-captured) **ColabMCP** tools via a logged-in tab; the one sanctioned path that keeps
  its runtime alive (genuine cell activity in the authenticated session). Wired into the CLI
  and SDK transport selectors.
- **Interrupt / reconnect / output cap** — `gpu.interrupt()` stops a runaway cell without
  losing the VM; the native websocket auto-reconnects; kernel stream output is bounded.
- **Custom-transport compatibility canary** — a scheduled GitHub Action fingerprints the
  upstream Colab protocol and checks allocation, execution, transfer, and teardown.

### Changed

- Repository URLs standardized to `github.com/mandipadk/colabctl`.
- Documentation refreshed for cross-process sessions, detached jobs, data transfer, and each
  transport's keep-alive behavior.

## [0.2.0] - 2026-06-08

Hardening release. An intensive adversarial + property-based stress sweep across
**every** subsystem (the test suite grew 271 → 555) found and fixed a class of
edge-case bugs; the public API is unchanged.

### Added

- **RunPod** IaaS backend (ephemeral GPU pods) and a **papermill-style notebook
  adapter** (`run_notebook` / `run_notebook_job` — parameter injection, cell-by-cell
  on a session or as a batch job).
- **Integration test rig** (`COLABCTL_INTEGRATION=1`) that drives the native kernel
  against a real local Jupyter server — offline-validates the kernel exec + streaming.
- **Docs:** per-backend ToS/cost matrix (`docs/backends.md`) and a deployment/operations
  guide (`docs/deployment.md`).
- **Property-based test suites** (hypothesis) covering the marshalling, parsing, quoting,
  and escaping boundaries across the SDK, transports, and backends.

### Fixed

- **Secrets (keyring):** a value literally starting with the chunk-manifest marker, or an
  account name shaped like an internal chunk key, could corrupt reads — both are now
  namespaced so neither can collide.
- **Routing:** `BackendRouter` raised a bare `KeyError` for an unregistered name in
  `order` and let duplicate names make failover re-run the same backend — now a clear
  `ConfigurationError` and de-duplicated, with omitted backends kept reachable.
- **Notebook:** invalid/keyword parameter names produced a confusing remote `SyntaxError`
  (now a clear local `ConfigurationError`), and a null/missing cell source injected the
  literal string `"None"` as code (now skipped).
- **Browser bridge:** a malformed `variant` from the frontend raised an unhandled
  `ValueError` (now defaults safely, matching accelerator/status handling), and a clean
  peer disconnect left in-flight JSON-RPC calls hanging until their timeout (now fails
  fast).
- **Native client:** a malformed assignment response (no `endpoint`) raised `KeyError` and
  a non-JSON `200` body raised `json.JSONDecodeError` — both now surface as typed
  `ColabctlError`s (`AllocationError` / `TransportError`).
- **SDK:** `ColabSession.__aexit__` could mask a user's exception when cleanup also failed;
  runtime release is now best-effort while an exception is already propagating (and still
  surfaces a release failure on a clean exit).
- **File transfer:** the base64 decoders (kernel download + `@remote` result) now use
  `validate=True`, so a corrupt payload fails loudly instead of decoding partially.

### Changed

- The runtime-lifecycle keep-alive loop now logs unexpected errors instead of swallowing
  them silently (e.g. a bug in a user checkpoint hook is now visible).
- Verified (property tests) that all backend script builders shell-quote user code so it
  cannot break out of the `python -c`/`bash -lc` argument, and that every backend's
  provider-state→`JobState` map is exhaustive over the real provider enums.

## [0.1.0] - 2026-06-08

First public release. Programmatic Google Colab control plus a multi-backend job API.

### Added

- **Transports** behind a single `TransportAdapter` contract:
  - `cli` — wraps the official `google-colab-cli` (sanctioned default), with a
    golden-tested stdout parser pinned to v0.5.7.
  - `native` — custom, opt-in `/tun/m/*` client and Jupyter-websocket kernel. Both transports
    were checked against real Colab Pro.
- **Auth**: ADC-led providers and shared scope constants.
- **Secrets** — one `SecretStore` contract over keyring (chunked), an encrypted file
  (headless/CI), and an in-memory store.
- **SDK** — `ColabClient` / `ColabSession` (async, context-managed) and the `@remote`
  decorator (ship a local function to a GPU via cloudpickle).
- **CLI** — `colabctl` (Typer): `run`, `exec`, `new`, `sessions`, `status`, `stop`,
  `upload`, `download`, `keepalive`, and `job run` / `job backends`.
- **MCP server** — `colabctl-mcp` (FastMCP) exposing 9 tools (interactive + batch-job)
  so AI agents can drive Colab, Modal, and Vertex.
- **Provider abstraction** — `Backend` (submit/status/logs/result/cancel) + a
  capability-routing `BackendRouter` with infra failover, plus the **Colab**,
  **Modal** (live-validated), **Vertex AI**, **Hugging Face Jobs**, and **Kaggle**
  backends, wired into the CLI (`colabctl job …`) and MCP.
- **Browser-bridge transport** (colab-mcp model) — JSON-RPC relay over a local
  WebSocket; human-in-the-loop, needs live validation.
- **Runtime-lifecycle manager** — best-effort keep-alive ticks + proactive checkpoint
  + automatic re-assign/restore on idle reclamation.
- **Drive sync** — `DriveSync` (durable My-Drive file sync via user-OAuth) + lifecycle
  checkpoint/restore hooks.
- **Observability** — namespaced logging + a reusable `retry_async` (exponential
  backoff that never retries terminal quota/entitlement errors).
- **Spend guard** — `cap_timeout` enforces a hard billable-time ceiling on paid
  backends (wired into Modal).

### Known limitations

- The Colab RuntimeService keep-alive RPC is unusable under token auth (live-confirmed);
  long jobs rely on kernel activity + checkpoint/re-assign instead.
- Vertex stdout is in Cloud Logging (not captured); `result` returns state + a log link.
- Vertex / Hugging Face / Kaggle backends and the browser-bridge are not yet
  live-validated (no accounts in CI); their logic is unit-tested against fakes.
- This release did not include RunPod, Vast.ai, hyperscaler backends, a papermill notebook
  adapter, a `jupyter_http_over_ws` integration test rig, a billing watchdog, or a docs site.

[Unreleased]: https://github.com/mandipadk/colabctl/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/mandipadk/colabctl/releases/tag/v0.1.0
