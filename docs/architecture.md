# Architecture

colabctl separates interactive runtimes from batch jobs. Callers can use one developer-facing
surface while each provider keeps its own allocation, execution, status, and cleanup behavior.

## Layers

```text
               Python SDK · CLI · MCP server
                            │
          ┌─────────────────┴─────────────────┐
    TransportAdapter                       Backend
    interactive runtimes                   batch jobs
          │                                  │
    api · cli · native · browser colab · modal · vertex · hf
                                  kaggle · runpod · vast
                                             │
                                      BackendRouter

        auth · secrets · state · cost · audit · observability
```

`TransportAdapter` models a warm interactive runtime: allocate it, execute code, transfer files,
inspect it, and release it. `Backend` models a batch job: submit, inspect status, fetch logs,
collect a result, and cancel. Colab implements both shapes.

## Colab transports

- `api` creates and releases runtimes through Google's official Colab API. Code runs over the
  runtime's Jupyter kernel, and files move through its Jupyter server.
- `cli` drives Google's `google-colab-cli`, which ships with the `cli` extra.
- `native` creates runtimes through the `/tun/m/*` protocol that the Colab website uses and shares
  everything else with `api`. It is disabled until the user sets `COLABCTL_ENABLE_NATIVE=1` or
  opts in through the Python API.
- `browser` connects through Colab's MCP tools in a logged-in tab. It serves interactive browser
  workflows and has narrower allocation and teardown support.
- `auto`, the default, creates runtimes with `api`, or with `cli` if the account cannot use the
  API. It sends work on an existing session to the transport that created it.

## Allocation

A refusal is sorted by what would change it. *Not on this plan* drops that accelerator from the
list. *Not available right now* moves to the next choice, and the whole list is retried while
`wait` lasts. *Too many runtimes* and login problems are raised at once.

A request that times out may still have created a runtime. The official API is asked again with
the same request identifier, which returns that runtime instead of making another; `native` first
looks for a runtime with the same notebook identifier. If the client is interrupted while it
waits, it releases what it asked for.

## Automatic release

`autostop` starts a small process on the runtime. It asks the local Jupyter server when a kernel
was last active, checks for running detached jobs, and releases the runtime from the inside when
the limit passes. If it cannot tell whether the runtime is idle, it does nothing. File transfers
are invisible to the kernel, so the client marks the runtime as in use while they run. Runtimes
that are to be released at the end of a program get a one-hour limit, in case the program dies
first.

## Persistent local state

The state store records sessions, detached jobs, audit entries, and spend estimates in an
atomic, lock-guarded JSON document. A runtime created by one process can be attached or stopped
by another process. Reconciliation compares local records with the provider's live assignments,
and garbage collection can remove stale records or release untracked runtimes when requested.

Environment values passed to a job by name are read again when it starts and are not recorded;
values written on the command line are.

Credentials do not belong in the state document. colabctl keeps them in the OS keychain or an
encrypted file when those stores are configured.

## Detached jobs

The detached Colab backend launches the user's code as a supervised operating-system process on
the runtime. The Jupyter kernel starts and monitors that process, but the process continues after
the client disconnects.

The local record stores the job specification and runtime identity. When `status` or `result`
observes that a resumable job lost its runtime, colabctl can allocate another runtime and relaunch
the specification. The application remains responsible for writing checkpoints to external
storage and restoring them on startup. A lock lets only one process relaunch a job. If the runtime
may have released itself, because one of its own limits had time to pass since the job was last
seen running, the job may have finished: it becomes `LOST` and is only run again by `job resume`.
Recovery currently depends on a later client poll, and
runtime-local log bytes can be lost with the runtime.

## Routing and costs

`BackendRouter` filters providers by accelerator capability and can try them in an explicit
order. Automatic fallback re-executes the job, so callers must restrict it to idempotent
workloads. The cost catalog can order candidates and filter them by a catalog hourly price.

Catalog prices and the local spend ledger are estimates. They do not replace provider invoices
or account for every storage, egress, concurrency, and delayed-billing charge.

## Data movement

The `api` and `native` transports move files through the runtime's Jupyter contents and files APIs. Uploads
use chunks, and downloads use HTTP ranges. Drive helpers can move checkpoints between the
runtime and a user-owned Drive location without routing the bytes through the local client.

## Provider boundaries

Every backend owns its provider client and converts provider states into the common job model.
Tests inject fake HTTP, GraphQL, SDK, and command clients so the full suite remains hermetic. The
public support level of each adapter appears in [Backends](backends.md) and the
[public roadmap](https://github.com/mandipadk/colabctl/blob/main/ROADMAP.md).
