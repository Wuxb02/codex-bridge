---
name: codex-bridge
description: >-
  Delegates tasks to a local Codex CLI session bound 1:1 to the current
  Antigravity conversation and working directory. Uses `codex queue` + a
  rollout watcher (macOS native kqueue, polling on Windows/Linux) for active
  sessions, or `codex exec -C <cwd>` for new/idle
  sessions, with user confirmation before rotating sessions on semantic shifts,
  staleness, or large rollout size. Use when the user asks to command, delegate
  to, or communicate with Codex.
---

# Codex Bridge (1:1 Conversation-Isolated Codex Delegation)

Delegate prompts to a local Codex session whose working directory matches the
current Antigravity workspace, with **1:1 isolation per Antigravity
conversation**, and receive verified results asynchronously.

## Session Isolation & Rotation Rules

1. **Default 1:1 isolation**: Always pass both `--project "<WORKSPACE_DIR>"`
   and `--session-key "<CONVERSATION_ID>"` (the current Antigravity Conversation
   ID).
   - Within the **same Antigravity conversation**, subsequent delegations reuse
     the same bound Codex `thread_id`.
   - A **new Antigravity conversation** automatically starts a fresh Codex
     session bound to `--project` (no cross-talk), unless the user explicitly
     provides `--thread <UUID>`.
2. **Semantic boundary (ask user before rotating)**:
   - If the user's new request is an unrelated feature/module or the previous
     Codex thread went off-track, **ask the user first** whether to start a new
     Codex session (`--new`) or continue in the existing one.
3. **Staleness / rollout size (ask user before rotating)**:
   - Before reusing a bound session, `codex_bridge.py` checks if it has been
     idle `> 24h` (`--max-idle-hours`) or its rollout JSONL exceeds `5 MB`
     (`--max-size-mb`).
   - If triggered, the script exits with code `3` and
     `status: confirm_new_session` (without sending the message). **Ask the
     user** whether to start a new session (re-run with `--new`) or keep
     reusing the existing one (re-run with `--force-reuse`).
4. **Summary Handoff when rotating on the same task**:
   - A new Codex session (`--new`) starts with an empty conversation history
     (it only sees files already on disk).
   - When opening a new Codex session for the **same ongoing task** (e.g.,
     continuing a bug fix after rotating a stale/large thread), distill the
     previous session's key findings (goal, confirmed root cause, modified
     files, current status, next TODOs) into a concise summary and pass
     `--handoff "<SUMMARY>"` (or `--handoff-file <PATH>`).
5. **Forking a session (`--fork`, user-requested ONLY)**:
   - **NEVER** trigger `--fork` proactively on your own.
   - Only use `--fork` when the user explicitly asks to fork a Codex session.
   - Forks `--thread <UUID>` (or the current conversation's bound thread if
     `--thread` is omitted) via `codex exec fork` into a new `thread_id` that
     inherits the full prior history, and updates the binding to the new
     `thread_id`.
6. **Deleting a session (`--delete <UUID>`, explicit user specification ONLY)**:
   - Deletion is permanent (`codex delete --force <UUID>`).
   - **ONLY ONE trigger path**: the user must explicitly specify which single
     Codex session (`thread_id`) to delete.
   - **NEVER** delete a session proactively, automatically, or in bulk. If the
     user has not named a specific `thread_id`, list the conversation's
     sessions with `--list-current` first and ask which one to delete.

## Helper Script

- [codex_bridge.py](./scripts/codex_bridge.py)

## Workflow

### 1. Dispatch & Await Asynchronously

Run `codex_bridge.py` via `run_command` with **`WaitMsBeforeAsync: 2000`** and
**`NotificationTimeoutSeconds: 180`**:

```bash
python3 ~/.gemini/config/skills/codex-bridge/scripts/codex_bridge.py \
  --project "<CURRENT_WORKSPACE_DIR>" \
  --session-key "<CURRENT_CONVERSATION_ID>" \
  --message "<PROMPT>" \
  --timeout 180
```

Useful flags:
- `--thread <UUID>`: target a specific Codex session explicitly.
- `--new`: start a new Codex session bound to `--project` (after user confirms or requests it).
- `--fork`: fork `--thread <UUID>` (or the currently bound thread) into a new session via `codex exec fork`. **Only use when the user explicitly asks to fork.**
- `--handoff "<SUMMARY>"` / `--handoff-file <PATH>`: prepend a concise handoff summary when starting a new session for an ongoing task.
- `--force-reuse`: reuse an existing bound session even if staleness/size check triggered (after user confirms).
- `--message-file <PATH>`: read multi-line/complex prompts from a file.
- `--list`: list recent/active Codex sessions with their `cwd` and rollout size.
- `--list-current`: list all Codex sessions associated with the current `(--project, --session-key)` conversation (marking `[CURRENT]`).
- `--list-delegated`: list Codex sessions delegated via `codex-bridge` in the current `--project` directory by default (add `--all-projects` when the user explicitly asks for all projects).
- `--delete <UUID>`: permanently delete a single Codex session via `codex delete --force` and clean up `bindings.json`. **Only use when the user explicitly specifies that exact session to delete.**
- `--bind <UUID>` / `--unbind`: manually bind or unbind `(--project, --session-key)`.

### 2. Wait for the Matched Turn

- If the command exits immediately with code `3` (`status: confirm_new_session`),
  do **not** retry automatically—ask the user whether to open a new Codex
  session (`--new`) or reuse the old one (`--force-reuse`).
- Otherwise, once `run_command` backgrounds the task, briefly inform the user
  and **stop calling tools**. Antigravity will automatically wake you when
  `codex_bridge.py` finishes and prints `=== CODEX RESULT ===`.

- If queued work returns `status: timeout`, say that it was queued but its
  completion could not be verified. It may still run. Do **not** resubmit
  automatically or present any other turn's message as its result.

### 3. Present the Result

- When listing sessions for the user (e.g., "查询会话列表"), default to
  showing **only** sessions delegated via `codex-bridge` under the **current
  working directory** (`--list-delegated --project "<CURRENT_WORKSPACE_DIR>"`).
  Only add `--all-projects` if the user explicitly asks for all projects, and
  only use `--list` if the user explicitly asks for non-delegated local Codex
  sessions. Do **not** expose internal CLI flags in the user-facing response.
- When relaying a Codex task result (`--- MESSAGE ---`), **always append** a
  single metadata line at the end of every reply in this exact format:

`thread_id: <thread_id> | mode: <mode> | 耗时: <seconds>s`

(If `forked_from` is present, you may optionally note it alongside `mode`.)
