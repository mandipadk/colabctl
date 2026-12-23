---
name: colabctl
description: >-
  Durable, cost-aware GPU orchestration over Google Colab and Modal/Vertex/Hugging
  Face/Kaggle/RunPod/Vast via the colabctl CLI and MCP server. Use when the user wants to run
  Python code or notebooks on a remote GPU, allocate or attach a Colab runtime, submit durable
  detached or auto-resuming jobs, check Colab compute-unit quota, compare GPU $/hr cost across
  backends, track spend, route to the cheapest or a spot backend, or manage remote sessions
  and file transfers. Covers run/exec, job run/status/logs/result, notebook run,
  sessions, autostop, doctor, quota, cost/spend/spot-risk, and auth.
allowed-tools: Bash(colabctl:*), Bash(colabctl-mcp:*)
metadata:
  project: colabctl
---

# colabctl — remote GPU orchestration

colabctl runs code, notebooks, and durable batch jobs on remote GPUs — primarily Google Colab,
plus Modal, Vertex AI, Hugging Face Jobs, Kaggle, RunPod, and Vast.ai — from the terminal, the
Python SDK, or an MCP server. Its differentiator is **durability**: a detached job runs as a
supervised process on the runtime and **auto-resumes from its checkpoint** if the runtime is
reclaimed, so long training survives Colab's idle/lifetime limits.

## How to drive it (pick the right surface)

1. **If the `colabctl` MCP server is connected, prefer its tools** for allocate/run/job
   operations — they return structured JSON you can chain. See `references/mcp-tools.md` for the
   tool↔command map.
2. **Otherwise use the `colabctl` CLI** via Bash (pre-approved here).
3. **Always confirm exact flags** with `colabctl <command> --help` before running — the CLI is
   the source of truth and evolves; do not assume flags.

## Command map

- **Interactive runtimes:** `run` (allocate → run a file → release), `new` (allocate and leave
  running), `exec -s NAME` (run code; variables persist), `sessions`, `status`, `stop`,
  `upload`, `download`, `interrupt`, `autostop`, `gpus`, `gc`.
- **Durable batch jobs:** `job run [--detach] [--resumable]`, `job status`,
  `job logs [--follow]`, `job result`, `job history`, `job cancel`, `job list`, `job gc`,
  `job rm`, `job backends`.
- **Notebooks:** `notebook run nb.ipynb --param k=v --gpu T4 [--out executed.ipynb]`
  (papermill-style parameterized execution).
- **Cost & spend:** `cost --gpu A100 [--spot] [--live]` (per-backend $/hr, cheapest first),
  `spend` (USD ledger), `spot-risk` (interruption-rate reference). Cost flags on `job run`:
  `--cheapest`, `--max-price`, `--budget`, `--spot`, `--allow a,b,c`.
- **When something fails:** `doctor` first. Then `quota`, `auth login|status|scopes`,
  `update`.

## Getting a GPU

1. **Ask for a ladder, not one GPU:** `--gpu A100,L4,T4` takes the first one available.
2. **Add `--wait 30m`** when a specific GPU matters.
3. **Always add `--autostop`** so that a forgotten runtime does not keep using the user's compute
   units: `30m` for `new`, longer (`2h`) for `job run --detach`, because a job whose runtime
   released itself before you collected the result ends up `LOST`. Do not `job resume` a `LOST` job
   before checking whether it finished; that runs it again.

What a refusal means:

| Error code | Meaning | Do |
|---|---|---|
| `CAPACITY_UNAVAILABLE` | None available now, or many were started recently | Ladder or `--wait`; do not retry in a loop |
| `ACCELERATOR_UNAVAILABLE` | The plan does not include it | Choose from `colabctl gpus` |
| `TOO_MANY_ASSIGNMENTS` | The account runs as many as it may | `colabctl sessions`, ask the user which to stop |
| `API_ACCESS` | No quota project for the official API | Follow the fix in `colabctl doctor` |

**Never stop a runtime you did not start** (`stop`, `gc --release-orphans`) without asking: it
may be the user's open notebook or another agent's work.

## Key concepts (load `references/commands.md` for full detail)

- **Transports** (`-t`): leave it out. The default uses Google's official Colab API, or Google's
  `colab` tool if the API is not set up.
- **Backends** (`--backend` / `--allow`): colab, modal, vertex, hf, kaggle, runpod, vast. The
  router fails over across `--allow` backends on infra errors and (with `--cheapest`/`--spot`)
  routes by cost; spot preemption fails over too.
- **Durable jobs:** add `--detach --resumable` so a reclaimed runtime auto-resumes from the
  workload's own checkpoint; poll later from any shell with `job status/logs/result`.
- **Long code:** anything over a few minutes belongs in a detached job, not `exec`.
- **Cost safety:** `--max-price` (per-job $/hr ceiling) and `--budget` (cumulative USD cap) are
  **fail-closed** — they refuse to launch rather than overspend.

## When to reach for what

- "Run this on a GPU / in Colab" → `colabctl run file.py --gpu A100,L4,T4` (or MCP `run_file`).
- "Run it with my data and get the model back" → add `--upload data --download outputs`.
- "Train for hours without babysitting" → `colabctl job run train.py --gpu A100,L4 --wait 1h
  --detach --resumable --autostop 2h`, then poll `job status`/`job result`.
- "Cheapest place to run an A100" → `colabctl cost --gpu A100 --live`; then
  `job run ... --allow colab,modal,runpod,vast --cheapest --budget 5`.
- "Run a parameterized notebook" → `colabctl notebook run nb.ipynb --param epochs=10 --gpu T4`.

For the complete command catalog see `references/commands.md`; for end-to-end worked flows see
`examples/recipes.md`; for the MCP-tool mapping see `references/mcp-tools.md`.
