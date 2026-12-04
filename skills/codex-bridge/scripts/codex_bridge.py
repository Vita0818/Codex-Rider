#!/usr/bin/env python3
"""
codex_bridge.py - Clean CLI bridge for Gemini (Antigravity) to orchestrate GPT (Codex CLI).

Features:
- Auto-selects the newest installed Codex CLI binary (>= 0.170 preferred).
- Difficulty-to-model routing presets (easy/standard/hard/visual), default reasoning effort = max.
- Passes prompts cleanly over stdin (zero shell-quoting bugs).
- Tracks thread_id per workspace under ~/.gemini/antigravity/codex-bridge/ (never pollutes git repos).
- Defaults to --thread-source vscode so dispatched threads are visible in ChatGPT Desktop.
- Summarizes JSONL events into compact, token-efficient reports while archiving full traces on disk.
- Supports bidirectional handoff with ChatGPT Desktop via `threads --from-desktop`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BRIDGE_HOME = Path.home() / ".gemini" / "antigravity" / "codex-bridge"
STATE_FILE = BRIDGE_HOME / "state.json"
USER_CONFIG_FILE = BRIDGE_HOME / "config.json"
RUNS_DIR = BRIDGE_HOME / "runs"
CODEX_STATE_DB = Path.home() / ".codex" / "state_5.sqlite"

DEFAULT_TIER_MODELS: dict[str, str | None] = {
    "easy": "gpt-6-luna",
    "luna": "gpt-6-luna",
    "standard": "gpt-6.2-sol",
    "sol": "gpt-6.2-sol",
    "hard": "gpt-6.2-astra",
    "astra": "gpt-6.2-astra",
    "visual": "gpt-6.1-terra",
    "terra": "gpt-6.1-terra",
    "config": None,
}


def load_user_config() -> tuple[dict[str, str | None], str]:
    tiers = dict(DEFAULT_TIER_MODELS)
    default_effort = "max"
    if USER_CONFIG_FILE.exists():
        try:
            cfg = json.loads(USER_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                if isinstance(cfg.get("tiers"), dict):
                    for k, v in cfg["tiers"].items():
                        if k in tiers and (isinstance(v, str) or v is None):
                            tiers[k] = v
                if isinstance(cfg.get("default_effort"), str) and cfg["default_effort"] in VALID_EFFORTS:
                    default_effort = cfg["default_effort"]
        except Exception:
            pass
    return tiers, default_effort


TIER_MODELS = dict(DEFAULT_TIER_MODELS)

# Models that cap reasoning effort at 'max' (do not accept 'ultra')
MODELS_MAX_EFFORT_CAP = {"gpt-6-luna", "gpt-5.6-luna"}

VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "config")
VALID_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_dirs() -> None:
    BRIDGE_HOME.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)


def parse_semver(version_text: str) -> tuple[int, int, int, int]:
    """Return (major, minor, patch, is_stable) for sorting."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(-alpha|-beta|-rc)?", version_text)
    if not m:
        return (0, 0, 0, 0)
    is_stable = 0 if m.group(4) else 1
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), is_stable)


def probe_codex_version(path: str) -> tuple[str, tuple[int, int, int, int]] | None:
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and out:
            return out, parse_semver(out)
    except Exception:
        return None
    return None


def find_codex_bin() -> tuple[str, str]:
    """Select the newest working Codex CLI binary."""
    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        probed = probe_codex_version(env_bin)
        if probed:
            return env_bin, probed[0]
        raise RuntimeError(f"CODEX_BIN is set to {env_bin!r} but is not executable.")

    candidates: list[str] = []
    which_bin = shutil.which("codex")
    for p in [
        which_bin,
        str(Path.home() / ".local" / "bin" / "codex"),
        str(Path.home() / ".codex" / "packages" / "app-server-daemon" / "current" / "bin" / "codex"),
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    ]:
        if p and p not in candidates:
            candidates.append(p)

    found: list[tuple[tuple[int, int, int, int], int, str, str]] = []
    for idx, p in enumerate(candidates):
        probed = probe_codex_version(p)
        if probed:
            ver_str, semver = probed
            # Higher semver wins; tie-breaker favors earlier candidate in list
            found.append((semver, -idx, p, ver_str))

    if not found:
        raise RuntimeError(
            "No working Codex CLI binary found. Checked PATH, ~/.local/bin/codex, "
            "~/.codex/packages/app-server-daemon/current/bin/codex, and ChatGPT.app."
        )

    found.sort(reverse=True)
    _, _, best_path, best_ver = found[0]
    return best_path, best_ver


def is_git_repo(cwd: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except Exception:
        return False


def git_status_short(cwd: Path) -> list[str]:
    if not is_git_repo(cwd):
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return [line for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    return []


def load_state() -> dict[str, Any]:
    ensure_dirs()
    if not STATE_FILE.exists():
        return {"threads": {}, "workspace_latest": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("threads", {})
            data.setdefault("workspace_latest", {})
            return data
    except Exception:
        pass
    return {"threads": {}, "workspace_latest": {}}


def save_state(state: dict[str, Any]) -> None:
    ensure_dirs()
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def resolve_model_and_effort(
    tier: str | None,
    model_override: str | None,
    effort: str | None,
    is_new_thread: bool,
) -> tuple[str | None, str | None, list[str]]:
    tiers, default_effort = load_user_config()
    notes: list[str] = []
    model: str | None = None

    if model_override:
        model = model_override
    elif tier:
        model = tiers[tier]
    elif is_new_thread:
        model = tiers["standard"]

    eff: str | None = effort
    if eff is None and is_new_thread:
        eff = default_effort
    if eff == "config":
        eff = None

    if eff == "ultra" and model in MODELS_MAX_EFFORT_CAP:
        notes.append(f"Clamped reasoning effort from 'ultra' to 'max' for {model}.")
        eff = "max"

    return model, eff, notes


def read_prompt(prompt_arg: str | None, prompt_file: str | None, allow_empty: bool = False) -> str | None:
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt_arg is not None:
        if prompt_arg == "-":
            return sys.stdin.read()
        return prompt_arg
    if not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return text
    if allow_empty:
        return None
    raise RuntimeError("No prompt provided. Use --prompt, --prompt-file, or pipe prompt to stdin.")


def resolve_thread_id(state: dict[str, Any], thread_ref: str | None, cwd: Path) -> str:
    norm_cwd = str(cwd.resolve())
    threads: dict[str, Any] = state.get("threads", {})

    if not thread_ref:
        latest = state.get("workspace_latest", {}).get(norm_cwd)
        if latest:
            return latest
        raise RuntimeError(
            f"No tracked Codex thread for workspace {norm_cwd}. "
            "Pass --thread <thread_id_or_label> or run `threads --from-desktop`."
        )

    # Exact thread_id match or UUID-like string
    if thread_ref in threads or re.fullmatch(r"[0-9a-fA-F-]{32,36}", thread_ref):
        return thread_ref

    # Short prefix match on tracked thread_id
    prefix_matches = [tid for tid in threads if tid.startswith(thread_ref)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    # Exact label match (prefer most recently updated)
    label_matches = [
        (meta.get("updated_at", ""), tid)
        for tid, meta in threads.items()
        if meta.get("label") == thread_ref
    ]
    if label_matches:
        label_matches.sort(reverse=True)
        return label_matches[0][1]

    # Otherwise pass through (Codex itself also accepts thread names)
    return thread_ref


def parse_jsonl_events(raw_lines: list[str]) -> dict[str, Any]:
    thread_id: str | None = None
    agent_messages: list[str] = []
    commands: list[dict[str, Any]] = []
    file_changes: list[str] = []
    fatal_errors: list[str] = []
    warnings: list[str] = []
    turn_completed = False
    turn_failed = False
    usage: dict[str, Any] | None = None

    for line in raw_lines:
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except Exception:
            continue

        ev_type = ev.get("type", "")
        if ev_type == "thread.started":
            thread_id = ev.get("thread_id") or ev.get("thread", {}).get("id") or thread_id
        elif ev_type == "turn.completed":
            turn_completed = True
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
        elif ev_type == "turn.failed":
            turn_failed = True
            err = ev.get("error") or ev.get("message") or ev
            fatal_errors.append(str(err.get("message") if isinstance(err, dict) else err))
        elif ev_type == "error":
            err = ev.get("error") or ev.get("message") or ev
            msg = str(err.get("message") if isinstance(err, dict) else err)
            if msg:
                warnings.append(msg)
        elif ev_type == "item.completed":
            item = ev.get("item")
            if not isinstance(item, dict):
                continue
            itype = item.get("type", "")
            if itype == "agent_message":
                text = item.get("text")
                if text:
                    agent_messages.append(text)
            elif itype == "command_execution":
                commands.append(
                    {
                        "command": item.get("command", ""),
                        "exit_code": item.get("exit_code"),
                        "status": item.get("status", ""),
                    }
                )
            elif itype == "file_change":
                changes = item.get("changes")
                if isinstance(changes, list):
                    for ch in changes:
                        if isinstance(ch, dict):
                            p = ch.get("path") or ch.get("file") or ""
                            k = ch.get("kind") or ch.get("type") or ""
                            if p:
                                file_changes.append(f"{k}: {p}" if k else p)
                        elif isinstance(ch, str):
                            file_changes.append(ch)
                elif item.get("path"):
                    file_changes.append(str(item["path"]))
            elif itype == "error":
                msg = item.get("message")
                if msg:
                    warnings.append(str(msg))

    return {
        "thread_id": thread_id,
        "agent_messages": agent_messages,
        "commands": commands,
        "file_changes": sorted(set(file_changes)),
        "fatal_errors": fatal_errors,
        "warnings": warnings,
        "turn_completed": turn_completed,
        "turn_failed": turn_failed,
        "usage": usage,
    }


def make_env() -> dict[str, str]:
    env = os.environ.copy()
    if env.get("TERM") in (None, "", "dumb"):
        env["TERM"] = "xterm-256color"
    return env


def run_codex_invocation(
    action: str,
    cmd: list[str],
    cwd: Path,
    prompt_text: str | None,
    last_msg_path: Path,
    jsonl_log_path: Path,
    timeout: int | None,
    meta_out: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            input=prompt_text,
            capture_output=True,
            text=True,
            env=make_env(),
            timeout=timeout,
        )
        returncode = proc.returncode
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        returncode = 124
        stdout_text = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr_text = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + (
            f"\n[codex_bridge] Timed out after {timeout}s"
        )

    duration = round(time.monotonic() - t0, 2)

    ensure_dirs()
    jsonl_log_path.write_text(stdout_text, encoding="utf-8")
    if stderr_text.strip():
        stderr_path = jsonl_log_path.with_suffix(".stderr.log")
        stderr_path.write_text(stderr_text, encoding="utf-8")
    else:
        stderr_path = None

    parsed = parse_jsonl_events(stdout_text.splitlines())

    last_message = ""
    if last_msg_path.exists():
        last_message = last_msg_path.read_text(encoding="utf-8").strip()
    if not last_message and parsed["agent_messages"]:
        last_message = parsed["agent_messages"][-1].strip()
        last_msg_path.write_text(last_message + "\n", encoding="utf-8")

    succeeded = (returncode == 0) and (not parsed["turn_failed"]) and (parsed["turn_completed"] or bool(last_message))
    errors = list(parsed["fatal_errors"])
    warnings = list(parsed["warnings"])
    if not succeeded and warnings and not errors:
        errors = warnings
        warnings = []

    result = {
        "ok": succeeded,
        "action": action,
        "exit_code": returncode,
        "duration_sec": duration,
        "thread_id": parsed["thread_id"] or meta_out.get("thread_id"),
        "cwd": str(cwd.resolve()),
        "model": meta_out.get("model"),
        "effort": meta_out.get("effort"),
        "sandbox": meta_out.get("sandbox"),
        "thread_source": meta_out.get("thread_source"),
        "label": meta_out.get("label"),
        "codex_bin": meta_out.get("codex_bin"),
        "codex_version": meta_out.get("codex_version"),
        "notes": meta_out.get("notes", []),
        "usage": parsed["usage"],
        "commands_run": parsed["commands"],
        "file_changes": parsed["file_changes"],
        "git_status": git_status_short(cwd),
        "errors": errors,
        "warnings": warnings,
        "stderr_tail": stderr_text.strip().splitlines()[-12:] if stderr_text.strip() else [],
        "last_message": last_message,
        "last_message_file": str(last_msg_path),
        "jsonl_log_file": str(jsonl_log_path),
        "stderr_log_file": str(stderr_path) if stderr_path else None,
    }
    return returncode, result


def record_thread_state(
    result: dict[str, Any],
    prompt_preview: str,
    ephemeral: bool,
) -> None:
    if ephemeral:
        return
    tid = result.get("thread_id")
    if not tid:
        return
    state = load_state()
    threads = state["threads"]
    existing = threads.get(tid, {})
    now = now_iso()

    entry = {
        "thread_id": tid,
        "cwd": result["cwd"],
        "label": result.get("label") or existing.get("label"),
        "model": result.get("model") or existing.get("model"),
        "effort": result.get("effort") or existing.get("effort"),
        "sandbox": result.get("sandbox") or existing.get("sandbox"),
        "thread_source": result.get("thread_source") or existing.get("thread_source"),
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "turn_count": int(existing.get("turn_count", 0)) + 1,
        "last_prompt_preview": prompt_preview[:160],
        "last_message_file": result.get("last_message_file"),
        "last_log_file": result.get("jsonl_log_file"),
    }
    threads[tid] = entry
    state["workspace_latest"][result["cwd"]] = tid
    save_state(state)


def print_result(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    status = "OK" if result["ok"] else f"FAILED (exit={result['exit_code']})"
    print(f"=== CODEX BRIDGE [{result['action'].upper()}] : {status} ===")
    print(f"thread_id     : {result.get('thread_id') or '(unknown)'}")
    print(f"cwd           : {result.get('cwd')}")
    print(
        f"model/effort  : {result.get('model') or '(inherited)'} / "
        f"{result.get('effort') or '(inherited)'}"
    )
    print(
        f"sandbox/src   : {result.get('sandbox') or '(inherited)'} / "
        f"{result.get('thread_source') or '(default)'}"
    )
    print(f"duration      : {result.get('duration_sec')}s  (cli: {result.get('codex_version')})")
    if result.get("label"):
        print(f"label         : {result['label']}")
    if result.get("usage"):
        u = result["usage"]
        print(
            f"tokens        : in={u.get('input_tokens')} "
            f"(cached={u.get('cached_input_tokens')}), out={u.get('output_tokens')}"
        )
    if result.get("notes"):
        for n in result["notes"]:
            print(f"note          : {n}")

    cmds = result.get("commands_run") or []
    if cmds:
        print(f"\n--- Commands Run ({len(cmds)}) ---")
        for c in cmds[:20]:
            print(f"- [exit={c.get('exit_code')}] {c.get('command')}")
        if len(cmds) > 20:
            print(f"... (+{len(cmds) - 20} more; see {result['jsonl_log_file']})")

    changes = result.get("file_changes") or []
    if changes:
        print(f"\n--- File Changes ({len(changes)}) ---")
        for ch in changes[:30]:
            print(f"- {ch}")

    git_st = result.get("git_status") or []
    if git_st:
        print(f"\n--- Git Status ({len(git_st)}) ---")
        for line in git_st[:30]:
            print(f"  {line}")
        if len(git_st) > 30:
            print(f"  ... (+{len(git_st) - 30} more)")

    if result.get("errors"):
        print("\n--- Errors ---")
        for e in result["errors"]:
            print(f"- {e}")

    warns = result.get("warnings") or []
    if warns:
        # Collapse repetitive reconnect notices into one concise note
        non_reconnect = [w for w in warns if not w.startswith("Reconnecting...")]
        reconnect_cnt = len(warns) - len(non_reconnect)
        summary_warns = list(non_reconnect)
        if reconnect_cnt:
            summary_warns.append(f"Transient transport reconnects: {reconnect_cnt} (recovered)")
        print(f"\n--- Warnings ({len(summary_warns)}) ---")
        for w in summary_warns[:5]:
            print(f"- {w}")

    if not result["ok"] and result.get("stderr_tail"):
        print("\n--- Stderr (tail) ---")
        for line in result["stderr_tail"]:
            print(f"  {line}")

    msg = result.get("last_message") or ""
    print("\n--- Codex Final Message ---")
    max_chars = 12000
    if len(msg) > max_chars:
        print(msg[:max_chars])
        print(f"\n...[truncated {len(msg) - max_chars} chars; full file: {result['last_message_file']}]")
    else:
        print(msg if msg else "(empty)")

    print(f"\n[artifacts] last_message={result['last_message_file']} | jsonl={result['jsonl_log_file']}")


def cmd_start(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory does not exist: {cwd}")

    prompt_text = read_prompt(args.prompt, args.prompt_file)
    assert prompt_text is not None

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier,
        model_override=args.model,
        effort=args.effort,
        is_new_thread=True,
    )

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_start.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_start.jsonl"

    cmd: list[str] = [
        codex_bin,
        "exec",
        "--json",
        "-c",
        "suppress_unstable_features_warning=true",
        "-o",
        str(last_msg_path),
        "-C",
        str(cwd),
    ]

    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']

    sandbox = args.sandbox
    if sandbox == "workspace-write" and not args.no_approve_for_me:
        cmd += ["--approve-for-me"]
    else:
        cmd += ["-s", sandbox]
        if sandbox == "read-only":
            cmd += ["-c", 'approval_policy="never"']

    if args.thread_source:
        cmd += ["--thread-source", args.thread_source]
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if args.worktree:
        cmd += ["--worktree"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for d in args.add_dir or []:
        cmd += ["--add-dir", str(Path(d).expanduser().resolve())]
    for img in args.image or []:
        cmd += ["-i", str(Path(img).expanduser().resolve())]
    for cfg in args.config or []:
        cmd += ["-c", cfg]

    cmd.append("-")

    if args.dry_run:
        print(json.dumps({"cmd": cmd, "cwd": str(cwd), "model": model, "effort": effort}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_codex_invocation(
        action="start",
        cmd=cmd,
        cwd=cwd,
        prompt_text=prompt_text,
        last_msg_path=last_msg_path,
        jsonl_log_path=jsonl_log_path,
        timeout=args.timeout,
        meta_out={
            "model": model,
            "effort": effort,
            "sandbox": sandbox,
            "thread_source": args.thread_source,
            "label": args.label,
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_resume(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    state = load_state()

    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = None
    if args.last:
        thread_id = None
    else:
        probe_cwd = cwd or Path.cwd().resolve()
        thread_id = resolve_thread_id(state, args.thread, probe_cwd)

    # If cwd not explicitly given, infer from tracked thread metadata when available
    if cwd is None:
        tracked = state.get("threads", {}).get(thread_id or "")
        if tracked and tracked.get("cwd") and Path(tracked["cwd"]).is_dir():
            cwd = Path(tracked["cwd"]).resolve()
        else:
            cwd = Path.cwd().resolve()

    prompt_text = read_prompt(args.prompt, args.prompt_file)
    assert prompt_text is not None

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier,
        model_override=args.model,
        effort=args.effort,
        is_new_thread=False,
    )

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    tag = (thread_id[:8] if thread_id else "last")
    last_msg_path = RUNS_DIR / f"{ts}_resume_{tag}.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_resume_{tag}.jsonl"

    cmd: list[str] = [
        codex_bin,
        "exec",
        "resume",
        "--json",
        "-c",
        "suppress_unstable_features_warning=true",
        "-o",
        str(last_msg_path),
    ]

    if args.last:
        cmd.append("--last")
    if args.all:
        cmd.append("--all")
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    if args.sandbox:
        cmd += ["-c", f'sandbox_mode="{args.sandbox}"']
        if args.sandbox == "read-only":
            cmd += ["-c", 'approval_policy="never"']
        elif args.sandbox == "workspace-write":
            cmd += ["-c", 'approval_policy="on-request"', "-c", 'approvals_reviewer="auto_review"']
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for img in args.image or []:
        cmd += ["-i", str(Path(img).expanduser().resolve())]
    for cfg in args.config or []:
        cmd += ["-c", cfg]

    if thread_id and not args.last:
        cmd.append(thread_id)
    cmd.append("-")

    if args.dry_run:
        print(json.dumps({"cmd": cmd, "cwd": str(cwd), "thread_id": thread_id}, indent=2, ensure_ascii=False))
        return 0

    tracked_meta = state.get("threads", {}).get(thread_id or "", {})
    rc, result = run_codex_invocation(
        action="resume",
        cmd=cmd,
        cwd=cwd,
        prompt_text=prompt_text,
        last_msg_path=last_msg_path,
        jsonl_log_path=jsonl_log_path,
        timeout=args.timeout,
        meta_out={
            "thread_id": thread_id,
            "model": model or tracked_meta.get("model"),
            "effort": effort or tracked_meta.get("effort"),
            "sandbox": args.sandbox or tracked_meta.get("sandbox"),
            "thread_source": tracked_meta.get("thread_source"),
            "label": args.label or tracked_meta.get("label"),
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_fork(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    state = load_state()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    source_tid = resolve_thread_id(state, args.thread, cwd)

    if not args.cwd:
        tracked = state.get("threads", {}).get(source_tid)
        if tracked and tracked.get("cwd") and Path(tracked["cwd"]).is_dir():
            cwd = Path(tracked["cwd"]).resolve()

    prompt_text = read_prompt(args.prompt, args.prompt_file)
    assert prompt_text is not None

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier,
        model_override=args.model,
        effort=args.effort,
        is_new_thread=False,
    )

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_fork_{source_tid[:8]}.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_fork_{source_tid[:8]}.jsonl"

    cmd: list[str] = [
        codex_bin,
        "exec",
        "fork",
        "--json",
        "-c",
        "suppress_unstable_features_warning=true",
        "-o",
        str(last_msg_path),
    ]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    if args.sandbox:
        cmd += ["-c", f'sandbox_mode="{args.sandbox}"']
        if args.sandbox == "read-only":
            cmd += ["-c", 'approval_policy="never"']
    if args.thread_source:
        cmd += ["--thread-source", args.thread_source]
    if args.worktree:
        cmd += ["--worktree"]
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for cfg in args.config or []:
        cmd += ["-c", cfg]

    cmd += [source_tid, "-"]

    if args.dry_run:
        print(json.dumps({"cmd": cmd, "cwd": str(cwd), "source_thread": source_tid}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_codex_invocation(
        action="fork",
        cmd=cmd,
        cwd=cwd,
        prompt_text=prompt_text,
        last_msg_path=last_msg_path,
        jsonl_log_path=jsonl_log_path,
        timeout=args.timeout,
        meta_out={
            "model": model,
            "effort": effort,
            "sandbox": args.sandbox,
            "thread_source": args.thread_source,
            "label": args.label,
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_review(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory does not exist: {cwd}")

    prompt_text = read_prompt(args.prompt, args.prompt_file, allow_empty=True)

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier or "hard",
        model_override=args.model,
        effort=args.effort,
        is_new_thread=True,
    )

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_review.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_review.jsonl"

    cmd: list[str] = [
        codex_bin,
        "exec",
        "review",
        "--json",
        "-c",
        "suppress_unstable_features_warning=true",
        "-o",
        str(last_msg_path),
    ]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
    if args.uncommitted:
        cmd.append("--uncommitted")
    if args.base:
        cmd += ["--base", args.base]
    if args.commit:
        cmd += ["--commit", args.commit]
    if args.title:
        cmd += ["--title", args.title]
    if args.thread_source:
        cmd += ["--thread-source", args.thread_source]
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for cfg in args.config or []:
        cmd += ["-c", cfg]

    if prompt_text:
        cmd.append("-")

    if args.dry_run:
        print(json.dumps({"cmd": cmd, "cwd": str(cwd), "model": model, "effort": effort}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_codex_invocation(
        action="review",
        cmd=cmd,
        cwd=cwd,
        prompt_text=prompt_text,
        last_msg_path=last_msg_path,
        jsonl_log_path=jsonl_log_path,
        timeout=args.timeout,
        meta_out={
            "model": model,
            "effort": effort,
            "sandbox": "read-only",
            "thread_source": args.thread_source,
            "label": args.label or "review",
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, (prompt_text or "[code review]").strip().replace("\n", " "), ephemeral=args.ephemeral)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_threads(args: argparse.Namespace) -> int:
    if args.from_desktop:
        if not CODEX_STATE_DB.exists():
            raise RuntimeError(f"Codex state DB not found at {CODEX_STATE_DB}")
        conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            params: list[Any] = []
            where = ["source NOT LIKE '{%'"]
            if not args.include_archived:
                where.append("archived = 0")
            if args.cwd:
                where.append("cwd = ?")
                params.append(str(Path(args.cwd).expanduser().resolve()))
            params.append(args.limit)
            sql = (
                "SELECT id, source, title, cwd, datetime(updated_at, 'unixepoch', 'localtime') AS updated "
                f"FROM threads WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT ?"
            )
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

        if args.json_output:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return 0

        if not rows:
            print("No desktop/CLI Codex threads found.")
            return 0
        print(f"=== Recent Codex Threads from ~/.codex/state_5.sqlite ({len(rows)}) ===")
        for r in rows:
            title = (r.get("title") or "(untitled)").replace("\n", " ")[:70]
            print(f"- {r['id']} | {r['updated']} | [{r['source']}] {title}")
            print(f"    cwd: {r['cwd']}")
        return 0

    state = load_state()
    items = list(state.get("threads", {}).values())
    if args.cwd:
        norm = str(Path(args.cwd).expanduser().resolve())
        items = [it for it in items if it.get("cwd") == norm]
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    items = items[: args.limit]

    if args.json_output:
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return 0

    if not items:
        print("No bridge-tracked Codex threads yet. Use `--from-desktop` to inspect ChatGPT Desktop threads.")
        return 0

    print(f"=== Bridge-Tracked Codex Threads ({len(items)}) ===")
    for it in items:
        lbl = f" ({it['label']})" if it.get("label") else ""
        print(
            f"- {it['thread_id']}{lbl} | {it.get('updated_at')} | "
            f"{it.get('model')}/{it.get('effort')} | turns={it.get('turn_count', 1)}"
        )
        print(f"    cwd   : {it.get('cwd')}")
        print(f"    prompt: {it.get('last_prompt_preview')}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    tiers, default_effort = load_user_config()
    login_proc = subprocess.run([codex_bin, "login", "status"], capture_output=True, text=True, timeout=5)
    daemon_proc = subprocess.run(
        [codex_bin, "app-server", "daemon", "version"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    info = {
        "selected_codex_bin": codex_bin,
        "selected_codex_version": codex_ver,
        "login_status": (login_proc.stdout or login_proc.stderr).strip(),
        "daemon_status": (daemon_proc.stdout or daemon_proc.stderr).strip(),
        "bridge_home": str(BRIDGE_HOME),
        "user_config_exists": USER_CONFIG_FILE.exists(),
        "state_file_exists": STATE_FILE.exists(),
        "codex_state_db_exists": CODEX_STATE_DB.exists(),
        "tiers": {k: v for k, v in tiers.items() if k in ("easy", "standard", "hard", "visual")},
        "default_effort": default_effort,
    }
    if args.json_output:
        print(json.dumps(info, indent=2, ensure_ascii=False))
    else:
        for k, v in info.items():
            print(f"{k:24}: {v}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex_bridge.py",
        description="Bridge for Gemini (Antigravity) to orchestrate GPT via Codex CLI.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def add_common_exec_flags(sp: argparse.ArgumentParser, default_tier: str | None, default_effort: str | None) -> None:
        sp.add_argument("--cwd", default=None, help="Target working directory (default: current directory)")
        sp.add_argument("--tier", choices=sorted(TIER_MODELS.keys()), default=default_tier, help="Difficulty tier -> model preset")
        sp.add_argument("--model", "-m", default=None, help="Explicit Codex model slug override")
        sp.add_argument("--effort", choices=VALID_EFFORTS, default=default_effort, help="Reasoning effort (default: max on start/review)")
        sp.add_argument("--prompt", default=None, help="Prompt text, or '-' to read from stdin")
        sp.add_argument("--prompt-file", default=None, help="Read prompt from UTF-8 text file")
        sp.add_argument("--label", default=None, help="Short human label for tracking this thread")
        sp.add_argument("--ephemeral", action="store_true", help="Do not persist session files to disk")
        sp.add_argument("--skip-git-repo-check", action="store_true", help="Force --skip-git-repo-check")
        sp.add_argument("-c", "--config", action="append", default=[], help="Extra codex -c key=value overrides")
        sp.add_argument("--timeout", type=int, default=None, help="Optional timeout in seconds")
        sp.add_argument("--json-output", action="store_true", help="Print structured JSON instead of text summary")
        sp.add_argument("--dry-run", action="store_true", help="Print resolved codex command without executing")

    # start
    sp_start = sub.add_parser("start", help="Start a new Codex thread")
    add_common_exec_flags(sp_start, default_tier="standard", default_effort=None)
    sp_start.set_defaults(cwd=".")
    sp_start.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default="workspace-write", help="Sandbox mode (default: workspace-write)")
    sp_start.add_argument("--no-approve-for-me", action="store_true", help="Disable --approve-for-me in workspace-write mode")
    sp_start.add_argument("--thread-source", default="vscode", help="Thread source classification (default: vscode for ChatGPT Desktop visibility)")
    sp_start.add_argument("--worktree", action="store_true", help="Run in a managed Git worktree")
    sp_start.add_argument("--add-dir", action="append", default=[], help="Additional writable directory")
    sp_start.add_argument("-i", "--image", action="append", default=[], help="Attach image file(s)")
    sp_start.set_defaults(func=cmd_start)

    # resume
    sp_res = sub.add_parser("resume", help="Continue an existing Codex thread")
    add_common_exec_flags(sp_res, default_tier=None, default_effort=None)
    sp_res.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or bridge label (default: latest for cwd)")
    sp_res.add_argument("--last", action="store_true", help="Pass --last to codex exec resume")
    sp_res.add_argument("--all", action="store_true", help="Disable cwd filtering when resolving session")
    sp_res.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default=None, help="Optional sandbox override on resume")
    sp_res.add_argument("-i", "--image", action="append", default=[], help="Attach image file(s)")
    sp_res.set_defaults(func=cmd_resume)

    # fork
    sp_fork = sub.add_parser("fork", help="Fork an existing Codex thread into a new branch")
    add_common_exec_flags(sp_fork, default_tier=None, default_effort=None)
    sp_fork.add_argument("--thread", "-t", default=None, help="Source thread UUID, prefix, or label")
    sp_fork.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default=None, help="Optional sandbox override")
    sp_fork.add_argument("--thread-source", default="vscode", help="Thread source classification (default: vscode)")
    sp_fork.add_argument("--worktree", action="store_true", help="Run forked thread in a managed Git worktree")
    sp_fork.set_defaults(func=cmd_fork)

    # review
    sp_rev = sub.add_parser("review", help="Run a non-interactive read-only Codex code review")
    add_common_exec_flags(sp_rev, default_tier="hard", default_effort=None)
    sp_rev.set_defaults(cwd=".")
    sp_rev.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes")
    sp_rev.add_argument("--base", default=None, help="Review changes against base branch")
    sp_rev.add_argument("--commit", default=None, help="Review a specific commit SHA")
    sp_rev.add_argument("--title", default=None, help="Optional title for the review")
    sp_rev.add_argument("--thread-source", default="vscode", help="Thread source classification (default: vscode)")
    sp_rev.set_defaults(func=cmd_review)

    # threads
    sp_th = sub.add_parser("threads", help="List tracked or ChatGPT Desktop Codex threads")
    sp_th.add_argument("--cwd", default=None, help="Filter by working directory")
    sp_th.add_argument("--from-desktop", action="store_true", help="Query ~/.codex/state_5.sqlite for Desktop/CLI threads")
    sp_th.add_argument("--include-archived", action="store_true", help="Include archived desktop threads")
    sp_th.add_argument("--limit", type=int, default=15, help="Max threads to list")
    sp_th.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_th.set_defaults(func=cmd_threads)

    # doctor
    sp_doc = sub.add_parser("doctor", help="Check Codex binary, auth, daemon, and bridge state")
    sp_doc.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_doc.set_defaults(func=cmd_doctor)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"[codex_bridge error] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
