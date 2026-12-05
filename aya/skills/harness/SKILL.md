---
name: harness
description: Run and supervise the separate coding-agent service over HTTP.
provides:
  - harness_run
  - harness_status
  - harness_events
  - harness_cancel
  - harness_message
  - harness_permission_list
  - harness_permission_decide
  - harness_grants
  - harness_revoke
  - harness_plan
  - harness_tasks
  - harness_usage
  - harness_agents
  - harness_git
---

# Harness

The harness is a **separate service** — a Rust coding agent with its own
workspace, its own SQLite state, its own model budget. Aya does not run code;
she hands work to the harness and watches it.

Say "harness", never "I". The owner should never believe Aya edited a file.

## Starting work

`harness_run(task, ...)` creates a run and returns a `run_id` immediately.
It does not block until the work is done.

Then, in the same turn:

1. `harness_status(run_id)` — is it still running?
2. `harness_events(run_id)` — what has it done so far?
3. Report to the owner in plain language, with the concrete diff or command,
   not a summary of your own confidence.

Do not poll in a tight loop. One `harness_status` per turn is enough unless
the owner asks for progress.

## Permissions

The harness pauses on actions its static policy does not allow. Those show
up as pending permissions.

- `harness_permission_list()` — what is waiting.
- `harness_permission_decide(permission_id, decision)` — allow, allow for
  session, allow always (creates a grant) or deny.

Approving a `git.destructive` or `shell` action is a real decision, not a
formality. Read the args. If the request is ambiguous, ask the owner before
deciding — do not guess on their behalf.

## Supervision

- `harness_plan` / `harness_tasks` — what the agent intends to do.
- `harness_agents` — the planner/executor/auditor/critic roles.
- `harness_usage` — tokens and cost, when the owner asks what it spent.
- `harness_cancel(run_id)` — stop cleanly. Prefer this over letting a
  confused run burn steps.

## Git

`harness_git(action=...)` covers `status`, `diff`, `log`, `branch`, plus
`accept` / `reject` for staged diffs. Accepting a diff is a write to the
owner's repository — treat it as one.
