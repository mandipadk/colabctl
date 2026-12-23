# colabctl command catalog

Full reference for the `colabctl` CLI. Always verify exact flags with `colabctl <cmd> --help`
(this file is a map; the CLI is authoritative). Global option: `-t/--transport {auto|api|cli|native|browser}`.
Commands marked † also print JSON with `--json`.

## Contents
- Interactive runtimes
- Durable batch jobs
- Notebooks
- Cost & spend
- Quota, auth, maintenance
- Backends & accelerators

## Interactive runtimes

| Command | What it does |
|---|---|
| `colabctl run FILE --gpu A100,L4,T4 [-- ARGS]` | Allocate, run a local `.py` file, release. Script arguments go after `--`. |
| `… --req PKG --env KEY[=VALUE] --upload LOCAL[:REMOTE] --download REMOTE[:LOCAL]` | Packages, variables and files for `run`; each repeatable. `--keep` leaves the runtime running. |
| `colabctl new --gpu T4 -s NAME` † | Allocate a runtime and leave it running. |
| `… --wait 30m --high-mem --autostop 30m --max-lifetime 6h` | For `run`, `new` and `job run`: keep trying; more memory; release when idle or too old. |
| `colabctl exec -s NAME [-c CODE \| -f FILE] [--timeout S]` | Run code (else from stdin). Variables persist between calls. |
| `colabctl sessions` † / `status NAME` † | List every runtime on the account / show one (exit 1 if not running). |
| `colabctl stop NAME...` | Release runtimes. |
| `colabctl upload NAME LOCAL REMOTE` / `download NAME REMOTE LOCAL [-r]` | Move a file or folder; relative remote paths are under `/content`. |
| `colabctl interrupt NAME` | Stop the running code, keep the runtime. |
| `colabctl autostop NAME --idle 1h \| --max-lifetime 6h \| --off` | Change automatic release on a running session. |
| `colabctl gpus` † | Accelerators Colab offers, and which the plan allows. |
| `colabctl gc [--release-orphans]` | Drop dead records, report unknown runtimes; stopping them needs confirmation. |

## Durable batch jobs (the durability moat)

`colabctl job ...` runs batch jobs across backends. A **detached** job runs as a supervised
process on the runtime; with `--resumable` it **auto-resumes from its own checkpoint** if the
runtime is reclaimed (bounded by an incarnation cap to avoid cost runaway).

| Command | What it does |
|---|---|
| `colabctl job run FILE --backend colab --gpu A100 [--detach] [--resumable]` | Run a job; `--detach` returns an id immediately. |
| `colabctl job run ... --allow colab,modal,vertex` | Fail over across backends on infra errors (idempotent jobs only). |
| `colabctl job run ... --cheapest --max-price 3 --budget 10 --spot` | Cost-routed: cheapest qualifying backend, fail-closed caps, spot tier. |
| `colabctl job status ID` | Current state (cross-process). |
| `colabctl job logs ID [--follow]` | Print/stream logs (stitched across auto-resume incarnations). |
| `colabctl job result ID` | Wait for completion, print the result. |
| `colabctl job history ID` | State-transition timeline (when/why each change, which incarnation). |
| `colabctl job resume ID` | Run an ended job again on a new runtime; for `LOST` jobs whose work is really missing. |
| `colabctl job cancel ID` | Cancel a running detached job. |
| `colabctl job list` | List detached jobs in the local state store. |
| `colabctl job gc [--ttl-hours N] [--no-reconcile]` | Reconcile dead jobs → FAILED or LOST; prune stale terminal records. |
| `colabctl job rm ID` | Delete one job record (does not touch the runtime). |
| `colabctl job backends` | List backends and their capabilities. |

## Notebooks

| Command | What it does |
|---|---|
| `colabctl notebook run nb.ipynb --param k=v --gpu T4 [--detach] [--out executed.ipynb]` | Papermill-style parameterized notebook execution on a remote GPU; emits an executed `.ipynb`. |

## Cost and spend

| Command | What it does |
|---|---|
| `colabctl cost --gpu A100 [--spot] [--allow ...] [--live]` | Per-backend `$/hr`, cheapest first. `--live` overlays the cached market feed; default is the offline static table. |
| `colabctl spend [--days N]` | Cross-backend estimated USD spend ledger. |
| `colabctl spot-risk [--gpu A100]` | Per-accelerator spot interruption-rate + savings (AWS reference, directional). |

`job run` cost flags: `--cheapest` (route by price), `--spot` (prefer interruptible tier),
`--max-price N` (per-job $/hr ceiling, fail-closed), `--budget N` (cumulative USD cap, fail-closed),
`--allow a,b,c` (candidate/failover set).

## Quota, auth, maintenance

| Command | What it does |
|---|---|
| `colabctl doctor [--offline]` † | Find out why something will not run, with the fix for each problem. |
| `colabctl quota` † | Colab compute-unit balance, burn rate, runway, entitled accelerators. |
| `colabctl auth login` / `auth status` / `auth scopes` | Set up / inspect Colab/Drive ADC credentials. |
| `colabctl update [--check]` | Upgrade colabctl to the latest PyPI release (auto-detects uv-tool vs pip). |
| `colabctl version` | Print the version. |

## Backends & accelerators

- **Backends:** `colab` (default), `modal`, `vertex`, `hf`, `kaggle`, `runpod`, `vast`.
  RunPod and Vast offer a **spot/interruptible** tier (`--spot`, needs a `--max-price` bid).
- **Accelerators (`--gpu`):** `T4`, `L4`, `G4`, `A100`, `H100`, `V5E1`, `V6E1`, `cpu`, or a
  comma-separated ladder. Not every backend has every accelerator — `colabctl cost --gpu X`
  shows coverage.
- **Transports (`-t`):** `auto` (default: `api`, else `cli`), `api` (official Colab API), `cli`
  (Google's `colab` tool), `native` (the website's protocol, opt-in with
  `COLABCTL_ENABLE_NATIVE=1`), `browser` (logged-in Colab tab). `COLABCTL_TRANSPORT` sets the
  default. `interrupt` needs `api` or `native`.
