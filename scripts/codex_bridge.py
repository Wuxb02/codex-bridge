#!/usr/bin/env python3
"""
Codex Bridge:
- Lists recent/active Codex sessions with their bound cwd (`--list`).
- Default 1:1 isolation per Antigravity conversation:
  Binds `(project_dir, session_key)` -> `thread_id` in `bindings.json`.
  - Same Antigravity conversation reuses its bound Codex thread.
  - A new Antigravity conversation gets a fresh Codex thread bound to
    `--project` (default: os.getcwd()), unless `--thread` is explicitly given.
- Before reusing an existing bound thread, checks staleness (TTL, default 24h)
  and rollout file size (default 5 MB). If exceeded (and neither `--new` nor
  `--force-reuse` is passed), exits with code 3 (`status: confirm_new_session`)
  so the agent asks the user whether to start a new Codex session or keep reusing.
- Transport:
  - `[ACTIVE]` session (has writer lock): `codex queue` + rollout watcher
    (macOS kqueue / 其他平台轮询).
  - `[idle]` or newly created session: `codex exec` / `codex exec resume`.
"""

import argparse
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from uuid import uuid4

UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
BINDINGS_PATH = Path(__file__).resolve().parent.parent / "bindings.json"
DEFAULT_MAX_IDLE_HOURS = 24.0
DEFAULT_MAX_SIZE_MB = 5.0


def get_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def normalize_dir(path: str) -> str:
    # normcase 统一 Windows 路径大小写与分隔符，避免同一目录生成多个绑定键
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


def resolve_codex_bin() -> str:
    """定位 codex 可执行文件：Windows 下 npm 安装的 codex 为 codex.cmd。"""
    codex_bin = shutil.which("codex")
    if not codex_bin:
        raise FileNotFoundError("未找到 codex 命令，请先安装 Codex CLI")
    return codex_bin


def make_binding_key(project_dir: str, session_key: Optional[str]) -> str:
    norm = normalize_dir(project_dir)
    if session_key:
        return f"{norm}::{session_key}"
    return norm


def load_bindings() -> dict:
    if not BINDINGS_PATH.is_file():
        return {}
    try:
        return json.loads(BINDINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_binding(project_dir: str, session_key: Optional[str], thread_id: str) -> None:
    bindings = load_bindings()
    key = make_binding_key(project_dir, session_key)
    existing = bindings.get(key) if isinstance(bindings.get(key), dict) else {}
    history = list(existing.get("history") or [])
    prev_tid = existing.get("thread_id")
    if prev_tid and prev_tid not in history:
        history.append(prev_tid)
    if thread_id not in history:
        history.append(thread_id)
    bindings[key] = {
        "thread_id": thread_id,
        "history": history,
        "project_dir": normalize_dir(project_dir),
        "session_key": session_key or "",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    BINDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    BINDINGS_PATH.write_text(
        json.dumps(bindings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def remove_thread_from_bindings(thread_id: str) -> None:
    bindings = load_bindings()
    changed = False
    for key, entry in list(bindings.items()):
        if not isinstance(entry, dict):
            continue
        hist = [t for t in (entry.get("history") or []) if t != thread_id]
        if hist != (entry.get("history") or []):
            entry["history"] = hist
            changed = True
        if entry.get("thread_id") == thread_id:
            entry["thread_id"] = ""
            changed = True
        if not entry.get("thread_id") and not entry.get("history"):
            del bindings[key]
            changed = True
    if changed:
        BINDINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        BINDINGS_PATH.write_text(
            json.dumps(bindings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


def remove_binding(project_dir: str, session_key: Optional[str]) -> bool:
    bindings = load_bindings()
    key = make_binding_key(project_dir, session_key)
    if key in bindings:
        del bindings[key]
        BINDINGS_PATH.write_text(
            json.dumps(bindings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return True
    return False


def get_active_thread_ids(codex_home: Path) -> set[str]:
    locks_dir = codex_home / "thread-writer-locks"
    active = set()
    if locks_dir.is_dir():
        for p in locks_dir.glob("*.lock"):
            active.add(p.stem)
    return active


def read_session_meta(rollout_path: Path) -> dict:
    try:
        with open(rollout_path, "r", encoding="utf-8") as f:
            first_line = f.readline()
        if not first_line:
            return {}
        obj = json.loads(first_line)
        if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
            return obj["payload"]
    except Exception:
        pass
    return {}


def scan_sessions(codex_home: Path) -> list[dict]:
    active_ids = get_active_thread_ids(codex_home)
    pattern = str(codex_home / "sessions" / "**" / "rollout-*.jsonl")
    files = glob.glob(pattern, recursive=True)
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)

    sessions = []
    seen = set()
    for path_str in files:
        p = Path(path_str)
        m = UUID_RE.search(p.name)
        tid = m.group(1) if m else "unknown"
        if tid in seen:
            continue
        seen.add(tid)
        meta = read_session_meta(p)
        cwd = meta.get("cwd") or ""
        sessions.append(
            {
                "thread_id": tid,
                "active": tid in active_ids,
                "cwd": cwd,
                "mtime": p.stat().st_mtime,
                "size_bytes": p.stat().st_size,
                "rollout_path": str(p),
            }
        )
    return sessions


def list_sessions(codex_home: Path, limit: int = 15) -> int:
    sessions = scan_sessions(codex_home)
    if not sessions:
        print(f"No rollout files found under {codex_home / 'sessions'}")
        return 0

    for s in sessions[:limit]:
        status = "[ACTIVE]" if s["active"] else "[idle]  "
        mtime = datetime.fromtimestamp(s["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
        size_kb = s["size_bytes"] / 1024.0
        cwd = s["cwd"] or "(unknown cwd)"
        print(f"{status} {s['thread_id']}  {mtime}  {size_kb:7.1f}KB  cwd={cwd}")
    return 0


def list_current_sessions(
    project_dir: str, session_key: Optional[str], codex_home: Path
) -> int:
    key = make_binding_key(project_dir, session_key)
    entry = load_bindings().get(key)
    if not isinstance(entry, dict):
        print(f"No Codex sessions recorded for {key}")
        return 0

    current_tid = entry.get("thread_id") or ""
    history = list(entry.get("history") or [])
    if current_tid and current_tid not in history:
        history.append(current_tid)

    if not history:
        print(f"No Codex sessions recorded for {key}")
        return 0

    by_tid = {s["thread_id"]: s for s in scan_sessions(codex_home)}
    for tid in reversed(history):
        cur_mark = "[CURRENT]" if tid == current_tid else "         "
        info = by_tid.get(tid)
        if info:
            status = "[ACTIVE]" if info["active"] else "[idle]  "
            mtime = datetime.fromtimestamp(info["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
            size_kb = info["size_bytes"] / 1024.0
            cwd = info["cwd"] or "(unknown cwd)"
            print(f"{cur_mark} {status} {tid}  {mtime}  {size_kb:7.1f}KB  cwd={cwd}")
        else:
            print(f"{cur_mark} [missing] {tid}  (rollout not found)")
    return 0


def list_all_delegated_sessions(
    codex_home: Path, project_dir: Optional[str] = None, all_projects: bool = False
) -> int:
    bindings = load_bindings()
    if not bindings:
        print("No delegated Codex sessions recorded in bindings.json")
        return 0

    target_dir = normalize_dir(project_dir) if (project_dir and not all_projects) else None
    by_tid = {s["thread_id"]: s for s in scan_sessions(codex_home)}
    rows = []
    for key, entry in bindings.items():
        if not isinstance(entry, dict):
            continue
        current_tid = entry.get("thread_id") or ""
        entry_dir = normalize_dir(entry.get("project_dir") or key.split("::", 1)[0])
        if target_dir and entry_dir != target_dir:
            continue
        session_key = entry.get("session_key") or "(default)"
        history = list(entry.get("history") or [])
        if current_tid and current_tid not in history:
            history.append(current_tid)
        for tid in history:
            info = by_tid.get(tid)
            mtime = info["mtime"] if info else 0.0
            rows.append(
                {
                    "tid": tid,
                    "is_current": tid == current_tid,
                    "project_dir": entry_dir,
                    "session_key": session_key,
                    "info": info,
                    "mtime": mtime,
                }
            )

    if not rows:
        if target_dir:
            print(f"No delegated Codex sessions recorded for {target_dir}")
        else:
            print("No delegated Codex sessions recorded in bindings.json")
        return 0

    rows.sort(key=lambda r: r["mtime"], reverse=True)
    for r in rows:
        cur_mark = "[CURRENT]" if r["is_current"] else "         "
        info = r["info"]
        if info:
            status = "[ACTIVE]" if info["active"] else "[idle]  "
            mtime_str = datetime.fromtimestamp(info["mtime"]).strftime("%Y-%m-%d %H:%M:%S")
            size_kb = info["size_bytes"] / 1024.0
            print(
                f"{cur_mark} {status} {r['tid']}  {mtime_str}  {size_kb:7.1f}KB  "
                f"conv={r['session_key']}  cwd={r['project_dir']}"
            )
        else:
            print(
                f"{cur_mark} [missing] {r['tid']}  "
                f"conv={r['session_key']}  cwd={r['project_dir']}"
            )
    return 0


def delete_session(thread_id: str) -> int:
    if not UUID_RE.fullmatch(thread_id):
        print(f"[codex_bridge] Invalid session UUID: {thread_id}", file=sys.stderr)
        return 1
    proc = subprocess.run(
        [resolve_codex_bin(), "delete", "--force", thread_id],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"[codex_bridge] codex delete failed (rc={proc.returncode}):", file=sys.stderr)
        if proc.stdout:
            print(proc.stdout, file=sys.stderr)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)
        return proc.returncode
    remove_thread_from_bindings(thread_id)
    print(f"Deleted Codex session {thread_id} and cleaned up bindings.")
    return 0


def find_rollout_file(thread_id: str, codex_home: Path) -> Optional[Path]:
    pattern = str(codex_home / "sessions" / "**" / f"rollout-*{thread_id}*.jsonl")
    matches = glob.glob(pattern, recursive=True)
    if not matches:
        return None
    matches.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return Path(matches[0])


def check_session_health(
    rollout_path: Optional[Path], max_idle_hours: float, max_size_mb: float
) -> tuple[bool, list[str], dict]:
    """Returns (needs_confirm, reasons, metrics)."""
    if not rollout_path or not rollout_path.is_file():
        return False, [], {}
    st = rollout_path.stat()
    idle_hours = max(0.0, (time.time() - st.st_mtime) / 3600.0)
    size_mb = st.st_size / (1024.0 * 1024.0)
    reasons = []
    if max_idle_hours > 0 and idle_hours > max_idle_hours:
        reasons.append(f"idle for {idle_hours:.1f}h (threshold: {max_idle_hours:.1f}h)")
    if max_size_mb > 0 and size_mb > max_size_mb:
        reasons.append(f"rollout size {size_mb:.2f}MB (threshold: {max_size_mb:.2f}MB)")
    metrics = {
        "idle_hours": round(idle_hours, 2),
        "size_mb": round(size_mb, 2),
        "rollout_path": str(rollout_path),
    }
    return bool(reasons), reasons, metrics


def compose_message_with_handoff(message: str, handoff_text: str) -> str:
    handoff_text = (handoff_text or "").strip()
    if not handoff_text:
        return message
    return f"[Handoff Context from Previous Codex Session]\n{handoff_text}\n\n[Current Task]\n{message}"


class RolloutReader:
    """增量读取 rollout JSONL，解析 Codex 响应事件。"""

    def __init__(self, rollout_path: Path, start_offset: int, queued_message: str):
        self.rollout_path = rollout_path
        self.offset = start_offset
        self.partial = b""
        self.queued_message = queued_message
        self.current_turn_id: Optional[str] = None
        self.seen_user_message = False
        self.matched_turn = False

    def poll(self) -> Optional[dict]:
        with open(self.rollout_path, "rb") as f:
            f.seek(self.offset)
            chunk = f.read()
        if not chunk:
            return None
        self.offset += len(chunk)

        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()

        for raw in lines:
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue

            kind = payload.get("type")
            turn_id = payload.get("turn_id")
            if kind in ("task_started", "turn_started"):
                self.current_turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
                self.seen_user_message = False
                self.matched_turn = False
            elif kind == "user_message" and self.current_turn_id:
                # Only a fresh turn with exactly our submitted input can be matched.
                # A second user input may have steered the turn; don't attribute the
                # resulting answer to this dispatch alone.
                if turn_id is None or turn_id == self.current_turn_id:
                    self.matched_turn = (
                        not self.seen_user_message and payload.get("message") == self.queued_message
                    )
                    self.seen_user_message = True
            elif kind in ("task_complete", "turn_complete", "turn_aborted", "task_failed", "error"):
                if not self.current_turn_id or turn_id != self.current_turn_id:
                    continue
                matched = self.matched_turn
                self.current_turn_id = None
                self.matched_turn = False
                if not matched:
                    continue
                if kind in ("task_complete", "turn_complete"):
                    # A terminal event can describe a failed turn, not just success.
                    error = payload.get("error")
                    if error is not None:
                        detail = error.get("message") if isinstance(error, dict) else None
                        return {
                            "status": "task_failed",
                            "turn_id": turn_id,
                            "duration_ms": payload.get("duration_ms"),
                            "message": (detail if isinstance(detail, str) and detail.strip()
                                        else "Codex reported a terminal error for the queued turn."),
                        }
                    message = payload.get("last_agent_message")
                    return {
                        "status": "completed",
                        "turn_id": turn_id,
                        "duration_ms": payload.get("duration_ms"),
                        "message": message if isinstance(message, str) else "",
                    }
                return {"status": kind, "turn_id": turn_id, "payload": payload, "message": ""}
        return None


def _watch_rollout_kqueue(reader: RolloutReader, timeout: float) -> dict:
    fd = os.open(str(reader.rollout_path), os.O_RDONLY)
    kq = select.kqueue()
    fflags = (
        select.KQ_NOTE_WRITE
        | select.KQ_NOTE_EXTEND
        | select.KQ_NOTE_ATTRIB
        | select.KQ_NOTE_RENAME
    )
    kev = select.kevent(
        fd,
        filter=select.KQ_FILTER_VNODE,
        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
        fflags=fflags,
    )

    deadline = time.monotonic() + timeout
    try:
        kq.control([kev], 0, 0)
        while True:
            result = reader.poll()
            if result is not None:
                return result

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout", "message": QUEUE_TIMEOUT_MESSAGE}

            kq.control(None, 1, min(remaining, 5.0))
    finally:
        kq.close()
        os.close(fd)


def _watch_rollout_poll(reader: RolloutReader, timeout: float, interval: float = 0.3) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        result = reader.poll()
        if result is not None:
            return result

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "timeout", "message": QUEUE_TIMEOUT_MESSAGE}

        time.sleep(min(interval, remaining))


QUEUE_TIMEOUT_MESSAGE = (
    "The task was queued, but its completion could not be verified. "
    "Check the Codex session before retrying; the task may still run."
)


def watch_rollout(
    rollout_path: Path, start_offset: int, timeout: float, queued_message: str
) -> dict:
    reader = RolloutReader(rollout_path, start_offset, queued_message)
    if hasattr(select, "kqueue"):
        return _watch_rollout_kqueue(reader, timeout)
    return _watch_rollout_poll(reader, timeout)


def run_codex_exec(
    project_dir: str,
    session_key: Optional[str],
    message: str,
    timeout: float,
    resume_thread_id: Optional[str] = None,
    fork_source_id: Optional[str] = None,
    as_json: bool = False,
) -> tuple[int, dict]:
    norm_dir = normalize_dir(project_dir)
    t0 = time.monotonic()
    codex_bin = resolve_codex_bin()

    with tempfile.NamedTemporaryFile(prefix="codex_last_msg_", suffix=".txt", delete=False) as tf:
        last_msg_path = Path(tf.name)

    if fork_source_id:
        cmd = [
            codex_bin,
            "exec",
            "fork",
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(last_msg_path),
            fork_source_id,
            message,
        ]
        mode_desc = f"forking thread {fork_source_id} via codex exec fork"
        mode_name = "exec_fork"
    elif resume_thread_id:
        cmd = [
            codex_bin,
            "exec",
            "resume",
            resume_thread_id,
            "--json",
            "-o",
            str(last_msg_path),
            message,
        ]
        mode_desc = f"resuming thread {resume_thread_id} via codex exec resume"
        mode_name = "exec_resume"
    else:
        cmd = [
            codex_bin,
            "exec",
            "-C",
            norm_dir,
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(last_msg_path),
            message,
        ]
        mode_desc = f"creating new thread bound to {norm_dir} via codex exec"
        mode_name = "exec_new"

    if not as_json:
        print(f"[codex_bridge] {mode_desc}...", flush=True)

    try:
        proc = subprocess.run(
            cmd,
            cwd=norm_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        last_msg_path.unlink(missing_ok=True)
        return 2, {
            "status": "timeout",
            "thread_id": resume_thread_id,
            "cwd": norm_dir,
            "message": "",
        }

    duration_ms = int((time.monotonic() - t0) * 1000)
    thread_id = resume_thread_id
    fallback_messages = []

    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue

        if not thread_id:
            tid = ev.get("thread_id") or ev.get("session_id")
            if not tid and isinstance(ev.get("payload"), dict):
                tid = ev["payload"].get("thread_id") or ev["payload"].get("session_id")
            if tid:
                thread_id = tid

        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            fallback_messages.append(item["text"])

    final_msg = ""
    if last_msg_path.is_file():
        final_msg = last_msg_path.read_text(encoding="utf-8").strip()
        last_msg_path.unlink(missing_ok=True)
    if not final_msg and fallback_messages:
        final_msg = fallback_messages[-1]

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        return proc.returncode, {
            "status": "error",
            "thread_id": thread_id,
            "cwd": norm_dir,
            "duration_ms": duration_ms,
            "message": final_msg or err,
        }

    if thread_id:
        save_binding(norm_dir, session_key, thread_id)

    return 0, {
        "status": "completed",
        "mode": mode_name,
        "thread_id": thread_id,
        "forked_from": fork_source_id,
        "cwd": norm_dir,
        "duration_ms": duration_ms,
        "message": final_msg,
    }


def print_result(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print("\n=== CODEX RESULT ===")
    print(f"status: {result.get('status')}")
    if result.get("mode"):
        print(f"mode: {result.get('mode')}")
    if result.get("thread_id"):
        print(f"thread_id: {result.get('thread_id')}")
    if result.get("forked_from"):
        print(f"forked_from: {result.get('forked_from')}")
    if result.get("cwd"):
        print(f"cwd: {result.get('cwd')}")
    if result.get("turn_id"):
        print(f"turn_id: {result.get('turn_id')}")
    if result.get("duration_ms") is not None:
        print(f"duration_ms: {result.get('duration_ms')}")
    if result.get("reasons"):
        print(f"reasons: {'; '.join(result['reasons'])}")
    print("--- MESSAGE ---")
    print(result.get("message", ""))


def main() -> int:
    # Windows 管道/重定向输出默认使用本地编码，统一为 UTF-8 避免中文输出异常
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description="Delegate tasks to a Codex session with 1:1 Antigravity conversation isolation."
    )
    parser.add_argument("--list", action="store_true", help="List recent/active Codex sessions with cwd")
    parser.add_argument(
        "--list-current",
        action="store_true",
        help="List all Codex sessions associated with the current (--project, --session-key) conversation",
    )
    parser.add_argument(
        "--list-delegated",
        action="store_true",
        help="List Codex sessions delegated via codex-bridge (filtered to --project by default; pass --all-projects for all)",
    )
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="With --list-delegated, include delegated sessions across all project directories",
    )
    parser.add_argument(
        "--delete",
        metavar="THREAD_ID",
        help="Permanently delete a specific Codex session UUID via `codex delete --force`. ONLY use when the user explicitly specifies which session to delete.",
    )
    parser.add_argument("--limit", type=int, default=15, help="Max sessions for --list (default: 15)")
    parser.add_argument("--project", default=os.getcwd(), help="Project directory (default: current cwd)")
    parser.add_argument(
        "--session-key",
        help="Isolation key for 1:1 binding (pass current Antigravity Conversation ID)",
    )
    parser.add_argument("--thread", help="Explicit Codex threadId (UUID)")
    parser.add_argument("--new", action="store_true", help="Force creating a new Codex session bound to --project")
    parser.add_argument(
        "--fork",
        action="store_true",
        help="Fork an existing Codex session (--thread or current bound thread) into a new session. ONLY use when explicitly requested by the user.",
    )
    parser.add_argument(
        "--force-reuse",
        action="store_true",
        help="Bypass staleness/size confirmation and reuse the existing bound session",
    )
    parser.add_argument(
        "--max-idle-hours",
        type=float,
        default=DEFAULT_MAX_IDLE_HOURS,
        help=f"Prompt for confirmation if idle > N hours (default: {DEFAULT_MAX_IDLE_HOURS})",
    )
    parser.add_argument(
        "--max-size-mb",
        type=float,
        default=DEFAULT_MAX_SIZE_MB,
        help=f"Prompt for confirmation if rollout > N MB (default: {DEFAULT_MAX_SIZE_MB})",
    )
    parser.add_argument("--bind", metavar="THREAD_ID", help="Bind (--project, --session-key) to THREAD_ID and exit")
    parser.add_argument("--unbind", action="store_true", help="Remove binding for (--project, --session-key) and exit")
    parser.add_argument("--message", help="Prompt message to send")
    parser.add_argument("--message-file", help="Read prompt message from a UTF-8 file")
    parser.add_argument("--handoff", help="Concise handoff summary to prepend when starting a new session")
    parser.add_argument("--handoff-file", help="Read handoff summary from a UTF-8 file")
    parser.add_argument("--timeout", type=float, default=300.0, help="Timeout in seconds (default: 300)")
    parser.add_argument("--queue", action="store_true", help="Force using `codex queue` + kqueue")
    parser.add_argument("--resume", action="store_true", help="Pass --resume when using `codex queue`")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output result as JSON")
    args = parser.parse_args()

    codex_home = get_codex_home()
    project_dir = normalize_dir(args.project)

    if args.list:
        return list_sessions(codex_home, args.limit)

    if args.list_current:
        return list_current_sessions(project_dir, args.session_key, codex_home)

    if args.list_delegated:
        return list_all_delegated_sessions(codex_home, project_dir, args.all_projects)

    if args.delete:
        return delete_session(args.delete)

    if args.bind:
        save_binding(project_dir, args.session_key, args.bind)
        print(f"Bound {make_binding_key(project_dir, args.session_key)} -> {args.bind}")
        return 0

    if args.unbind:
        removed = remove_binding(project_dir, args.session_key)
        key = make_binding_key(project_dir, args.session_key)
        print(f"Unbound {key}" if removed else f"No binding found for {key}")
        return 0

    if args.message_file:
        message = Path(args.message_file).read_text(encoding="utf-8")
    elif args.message is not None:
        message = args.message
    else:
        parser.error("Either --message or --message-file is required")

    # Build optional handoff context (useful when rotating to a new Codex session on the same task)
    handoff_text = ""
    if args.handoff_file:
        handoff_text = Path(args.handoff_file).read_text(encoding="utf-8").strip()
    elif args.handoff:
        handoff_text = args.handoff.strip()

    if handoff_text:
        message = compose_message_with_handoff(message, handoff_text)

    # 1. Explicit --fork: fork an existing session into a new thread (ONLY when user explicitly requests fork)
    if args.fork:
        source_tid = args.thread
        if not source_tid:
            binding = load_bindings().get(make_binding_key(project_dir, args.session_key))
            if isinstance(binding, dict) and binding.get("thread_id"):
                source_tid = binding["thread_id"]
        if not source_tid:
            print(
                "[codex_bridge] --fork requires --thread <UUID> or an existing bound session for this conversation.",
                file=sys.stderr,
            )
            return 1
        rc, result = run_codex_exec(
            project_dir, args.session_key, message, args.timeout, None, source_tid, args.as_json
        )
        print_result(result, args.as_json)
        return rc

    # 2. Explicit --new: always create a fresh session bound to (project_dir, session_key)
    if args.new:
        rc, result = run_codex_exec(
            project_dir, args.session_key, message, args.timeout, None, None, args.as_json
        )
        print_result(result, args.as_json)
        return rc

    # 2. Resolve thread_id: explicit --thread -> 1:1 binding for (project_dir, session_key)
    thread_id = args.thread
    from_binding = False
    if not thread_id:
        binding = load_bindings().get(make_binding_key(project_dir, args.session_key))
        if isinstance(binding, dict) and binding.get("thread_id"):
            thread_id = binding["thread_id"]
            from_binding = True

    # 3. No existing thread for this conversation -> auto-create bound to project_dir
    if not thread_id:
        rc, result = run_codex_exec(
            project_dir, args.session_key, message, args.timeout, None, None, args.as_json
        )
        print_result(result, args.as_json)
        return rc

    # 4. Health check (staleness / rollout size) before reusing a bound thread
    rollout_path = find_rollout_file(thread_id, codex_home)
    if from_binding and not args.force_reuse:
        needs_confirm, reasons, metrics = check_session_health(
            rollout_path, args.max_idle_hours, args.max_size_mb
        )
        if needs_confirm:
            result = {
                "status": "confirm_new_session",
                "thread_id": thread_id,
                "cwd": project_dir,
                "reasons": reasons,
                "metrics": metrics,
                "message": (
                    f"Bound Codex thread {thread_id} triggered health check "
                    f"({'; '.join(reasons)}). Ask the user whether to start a new "
                    f"Codex session (--new) or continue reusing (--force-reuse)."
                ),
            }
            print_result(result, args.as_json)
            return 3

    active_ids = get_active_thread_ids(codex_home)
    is_active = thread_id in active_ids

    # 5. Active session -> codex queue + macOS kqueue
    if is_active or args.queue:
        if not rollout_path:
            print(
                f"[codex_bridge] No rollout JSONL found for threadId={thread_id}",
                file=sys.stderr,
            )
            return 1
        start_offset = rollout_path.stat().st_size
        # The CLI acknowledges a queue entry, not a rollout turn ID. Tag this
        # exact submission so identical prompts and concurrent dispatches cannot
        # be mistaken for it. Verify the tag only in a user_message event.
        queued_message = f"{message}\n\n[Codex Bridge request ID: {uuid4()}]"
        cmd = [resolve_codex_bin(), "queue", "--thread", thread_id, "--message", queued_message]
        if args.resume:
            cmd.append("--resume")

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            print(f"[codex_bridge] codex queue failed (rc={proc.returncode}):", file=sys.stderr)
            if proc.stdout:
                print(proc.stdout, file=sys.stderr)
            if proc.stderr:
                print(proc.stderr, file=sys.stderr)
            return proc.returncode

        if not args.as_json:
            print(
                f"[codex_bridge] Queued message to thread {thread_id}; waiting for the matching turn...",
                flush=True,
            )

        result = watch_rollout(rollout_path, start_offset, args.timeout, queued_message)
        result["mode"] = "queue_kqueue"
        result["thread_id"] = thread_id
        result["cwd"] = project_dir
        save_binding(project_dir, args.session_key, thread_id)
        print_result(result, args.as_json)
        return 0 if result.get("status") == "completed" else 2

    # 6. Idle session -> codex exec resume
    rc, result = run_codex_exec(
        project_dir, args.session_key, message, args.timeout, thread_id, None, args.as_json
    )
    print_result(result, args.as_json)
    return rc


if __name__ == "__main__":
    sys.exit(main())
