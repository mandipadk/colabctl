# colabctl MCP tools ↔ CLI commands

The `colabctl-mcp` server exposes these tools (bare names; if multiple MCP servers are
connected, confirm the colabctl server is the one providing them). Prefer the MCP tool over the
CLI when the server is connected — it returns structured JSON you can chain. If no colabctl MCP
server is connected, use the equivalent CLI command instead.

## Interactive runtimes

| MCP tool | Args | CLI equivalent |
|---|---|---|
| `check_account` | — | `colabctl gpus` and `quota` |
| `health_check` | — | `colabctl doctor` |
| `allocate_runtime` | `gpu="T4"` (or a ladder), `name?`, `wait_minutes?`, `high_memory?`, `autostop_minutes?`, `max_lifetime_minutes?` | `colabctl new -s NAME --gpu ...` |
| `run_code` | `session`, `code`, `timeout?` | `colabctl exec -s NAME --code ...` |
| `run_once` | `code`, `gpu="T4"`, `timeout?` | — (allocate→run→release, one call) |
| `run_file` | `path`, `gpu="T4"`, `timeout?` | `colabctl run FILE` |
| `list_runtimes` | — | `colabctl sessions` |
| `runtime_status` | `session` | `colabctl status NAME` |
| `upload_file` | `session`, `local_path`, `remote_path` | `colabctl upload NAME LOCAL REMOTE` |
| `download_file` | `session`, `remote_path`, `local_path`, `folder?` | `colabctl download NAME REMOTE LOCAL [-r]` |
| `interrupt_runtime` | `session` | `colabctl interrupt NAME` |
| `set_autostop` | `session`, `idle_minutes?`, `max_lifetime_minutes?` | `colabctl autostop NAME ...` |
| `stop_runtime` | `session` | `colabctl stop NAME` |

## Jobs (one-shot + detached/durable)

| MCP tool | Args | CLI equivalent |
|---|---|---|
| `run_job` | `backend`, `code`, `gpu`, `requirements?`, `timeout?`, `allow?` | `colabctl job run ... --backend B --gpu G [--allow ...]` |
| `run_notebook` | `path`, `backend?`, `gpu`, `parameters?`, `requirements?` | `colabctl notebook run nb.ipynb --param k=v --gpu G` |
| `list_backends` | — | `colabctl job backends` |
| `submit_job` | `code`, `gpu`, `requirements?`, `timeout?`, `resumable?`, `track?`, `wait_minutes?`, `high_memory?`, `autostop_minutes=120` | `colabctl job run ... --detach [--resumable]` |
| `job_status` | `job_id` | `colabctl job status ID` |
| `job_logs` | `job_id`, `offset?` | `colabctl job logs ID` |
| `job_result` | `job_id` | `colabctl job result ID` |
| `cancel_job` | `job_id` | `colabctl job cancel ID` |

## Notes

- **Durable jobs are MCP Tasks-shaped:** `submit_job`/`job_status`/`job_result` return a
  `taskId` (= the job id) and a `status` in the MCP Tasks vocabulary
  (`working`/`completed`/`failed`/`cancelled`). Poll `job_status` until `status` is terminal.
  A `failed` job with state `LOST` may in fact have finished: read its `error` first.
  The job survives the agent's context and the MCP server (auto-resumes on reclaim).
- **Errors are coded:** a failed tool surfaces a stable `code`, `category`, and `remediation`
  hint — branch on the code (e.g. `QUOTA_EXCEEDED` → try another backend) rather than the text.
- `run_once`/`run_file` collapse allocate→run→teardown into one call (quick work); `run_job`
  runs synchronously and returns the result; `submit_job` is the durable detached path.
- Cost flags (`--cheapest`, `--max-price`, `--budget`, `--spot`) currently live on the **CLI**
  `job run`; for cost-routed runs prefer the CLI even when MCP is connected.
- Exact tool argument names can change — if a tool call is rejected, re-read the MCP tool schema
  the server advertises rather than trusting this table.
