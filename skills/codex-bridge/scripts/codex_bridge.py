#!/usr/bin/env python3
"""
codex_bridge.py - Clean CLI bridge for Gemini (Antigravity) to orchestrate GPT (Codex CLI).

v0.3.0 Architecture:
- Default backend (`daemon`) connects over RFC 6455 WebSocket on AF_UNIX to the official shared
  local `codex app-server --managed-daemon` (`codex app-server daemon version` -> `socketPath`).
  * Native `source = vscode` threads visible in `codex agents` (LIVE!), ChatGPT Desktop, and iOS.
  * True mid-turn supervision and control: `steer` (`turn/steer`), `interrupt` (`turn/interrupt`),
    `active` (`thread/loaded/list` + `thread/read`), and `open` (`codex://threads/<id>`).
  * Automatically starts the daemon if needed, and falls back gracefully to `stdio` app-server.
- Projectless default: omitting `--cwd` creates `~/Documents/Codex/YYYY-MM-DD/<slug>` (matching
  ChatGPT Desktop so iOS Remote Control shows standalone chats, not inside a folder).
- Difficulty-to-model presets (`easy`/`standard`/`hard`/`visual`), default effort = `max`.
- Streams concise live progress lines to stderr while archiving full JSONL traces on disk.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import fcntl
import json
import os
import re
import select
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

BRIDGE_VERSION = "0.3.2"
EXIT_THREAD_LOCKED = 42
BRIDGE_HOME = Path.home() / ".gemini" / "antigravity" / "codex-bridge"
STATE_FILE = BRIDGE_HOME / "state.json"
USER_CONFIG_FILE = BRIDGE_HOME / "config.json"
RUNS_DIR = BRIDGE_HOME / "runs"
FALLBACK_SCRATCH_ROOT = BRIDGE_HOME / "scratch"
DESKTOP_SCRATCH_ROOT = Path.home() / "Documents" / "Codex"
CODEX_HOME = Path.home() / ".codex"
CODEX_STATE_DB = CODEX_HOME / "state_5.sqlite"
CODEX_LOCK_DIR = CODEX_HOME / "thread-writer-locks"
CODEX_GLOBAL_STATE = CODEX_HOME / ".codex-global-state.json"

DEFAULT_TIER_MODELS: dict[str, str | None] = {
    "easy": "gpt-6-luna",
    "luna": "gpt-6-luna",
    "standard": "gpt-6.2-sol",
    "sol": "gpt-6.2-sol",
    "hard": "gpt-6.2-sol",
    "visual": "gpt-6.1-terra",
    "terra": "gpt-6.1-terra",
    "astra": "gpt-6.2-astra",  # explicit opt-in only
    "config": None,
}

# Models that cap reasoning effort at 'max' (do not accept 'ultra')
MODELS_MAX_EFFORT_CAP = {"gpt-6-luna", "gpt-5.6-luna"}

VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "config")
VALID_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
VALID_BACKENDS = ("daemon", "stdio", "exec")


def load_user_config() -> tuple[dict[str, str | None], str, Path]:
    tiers = dict(DEFAULT_TIER_MODELS)
    default_effort = "max"
    scratch_root = Path(os.environ.get("CODEX_SCRATCH_ROOT") or DESKTOP_SCRATCH_ROOT).expanduser()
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
                if isinstance(cfg.get("scratch_root"), str) and cfg["scratch_root"].strip():
                    scratch_root = Path(cfg["scratch_root"]).expanduser()
        except Exception:
            pass
    return tiers, default_effort, scratch_root


TIER_MODELS = dict(DEFAULT_TIER_MODELS)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def ensure_dirs() -> None:
    BRIDGE_HOME.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)


def progress(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[codex-rider {ts}] {msg}", file=sys.stderr, flush=True)


def slugify_scratch_name(label: str | None, title: str | None) -> str:
    raw = (label or title or "").strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")
    if len(slug) > 40:
        slug = slug[:40].rstrip("-_")
    if not slug:
        slug = f"chat-{dt.datetime.now().strftime('%H%M%S')}"
    return slug


def check_scratch_root_accessible(root: Path) -> bool:
    try:
        if root.exists():
            os.listdir(root)
            return os.access(root, os.W_OK | os.X_OK)
        parent = root.parent
        if parent.exists():
            os.listdir(parent)
            return os.access(parent, os.W_OK | os.X_OK)
        return False
    except OSError:
        return False


def allocate_scratch_dir(
    label: str | None,
    title: str | None,
    dry_run: bool = False,
) -> tuple[Path, list[str]]:
    _, _, preferred_root = load_user_config()
    notes: list[str] = []
    date_str = dt.datetime.now().strftime("%Y-%m-%d")
    base_slug = slugify_scratch_name(label, title)

    def pick_unique(day_dir: Path) -> Path:
        cand = day_dir / base_slug
        if not cand.exists():
            return cand
        for idx in range(2, 100):
            cand = day_dir / f"{base_slug}-{idx}"
            if not cand.exists():
                return cand
        return day_dir / f"{base_slug}-{dt.datetime.now().strftime('%H%M%S')}"

    if check_scratch_root_accessible(preferred_root):
        day_dir = preferred_root / date_str
        if dry_run:
            target = pick_unique(day_dir) if day_dir.exists() else (day_dir / base_slug)
            return target, notes
        try:
            day_dir.mkdir(parents=True, exist_ok=True)
            target = pick_unique(day_dir)
            target.mkdir(parents=True, exist_ok=True)
            return target.resolve(), notes
        except OSError as exc:
            notes.append(
                f"Could not create scratch dir under {preferred_root} ({exc}); "
                f"falling back to {FALLBACK_SCRATCH_ROOT}."
            )
    else:
        notes.append(
            f"No macOS permission to access {preferred_root} "
            "(enable Antigravity under System Settings -> Privacy & Security -> Files & Folders -> Documents); "
            f"fell back to {FALLBACK_SCRATCH_ROOT}."
        )

    fb_day = FALLBACK_SCRATCH_ROOT / date_str
    if dry_run:
        target = pick_unique(fb_day) if fb_day.exists() else (fb_day / base_slug)
        return target, notes
    fb_day.mkdir(parents=True, exist_ok=True)
    target = pick_unique(fb_day)
    target.mkdir(parents=True, exist_ok=True)
    return target.resolve(), notes


def parse_semver(version_text: str) -> tuple[int, int, int, int]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(-alpha|-beta|-rc)?", version_text)
    if not m:
        return (0, 0, 0, 0)
    is_stable = 0 if m.group(4) else 1
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), is_stable)


def probe_codex_version(path: str) -> tuple[str, tuple[int, int, int, int]] | None:
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
        out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and out:
            return out, parse_semver(out)
    except Exception:
        return None
    return None


def find_codex_bin() -> tuple[str, str]:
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
            found.append((semver, -idx, p, ver_str))

    if not found:
        raise RuntimeError(
            "No working Codex CLI binary found. Checked PATH, ~/.local/bin/codex, "
            "~/.codex/packages/app-server-daemon/current/bin/codex, and ChatGPT.app."
        )

    found.sort(reverse=True)
    _, _, best_path, best_ver = found[0]
    return best_path, best_ver


def query_daemon_info(codex_bin: str) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [codex_bin, "app-server", "daemon", "version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
            return json.loads(proc.stdout.strip())
    except Exception:
        pass
    return None


def ensure_daemon_socket(codex_bin: str, auto_start: bool = True) -> tuple[str | None, dict[str, Any] | None]:
    info = query_daemon_info(codex_bin)
    if info and info.get("status") == "running" and info.get("socketPath") and os.path.exists(info["socketPath"]):
        return info["socketPath"], info
    if not auto_start:
        return None, info
    try:
        subprocess.run([codex_bin, "app-server", "daemon", "start"], capture_output=True, text=True, timeout=15)
        info = query_daemon_info(codex_bin)
        if info and info.get("status") == "running" and info.get("socketPath") and os.path.exists(info["socketPath"]):
            return info["socketPath"], info
    except Exception:
        pass
    return None, info


def deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def parse_config_overrides_to_dict(items: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            continue
        key, raw_val = item.split("=", 1)
        key = key.strip()
        raw_val = raw_val.strip()
        try:
            parsed = tomllib.loads(f"{key} = {raw_val}")
            deep_merge(out, parsed)
        except Exception:
            # Fallback: treat raw value as literal string
            parsed = tomllib.loads(f"{key} = {json.dumps(raw_val)}")
            deep_merge(out, parsed)
    return out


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


def git_toplevel(cwd: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    except Exception:
        pass
    return None


def is_lock_file_held(lock_path: Path) -> bool:
    """Non-destructively probe whether another process holds an exclusive flock on lock_path."""
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+b") as fp:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        # If we cannot open read-write, try read-only shared/exclusive probe fallback
        try:
            with lock_path.open("rb") as fp:
                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True
        except OSError:
            return False


def get_daemon_loaded_thread_ids(codex_bin: str) -> set[str]:
    sock_path, _ = ensure_daemon_socket(codex_bin, auto_start=False)
    if not sock_path:
        return set()
    try:
        with DaemonWebSocketClient(sock_path) as client:
            client.initialize()
            data = client.request("thread/loaded/list", {}, timeout=5.0).get("data") or []
            return {str(x) for x in data}
    except Exception:
        return set()


def inspect_thread_lock(thread_id: str, codex_bin: str, backend: str) -> dict[str, Any]:
    lock_path = CODEX_LOCK_DIR / f"{thread_id}.lock"
    held = is_lock_file_held(lock_path)
    if not held:
        return {"locked": False, "lock_path": str(lock_path), "held_by": None}
    if backend == "daemon":
        loaded = get_daemon_loaded_thread_ids(codex_bin)
        if thread_id in loaded:
            return {"locked": True, "lock_path": str(lock_path), "held_by": "shared-daemon"}
    return {"locked": True, "lock_path": str(lock_path), "held_by": "external"}


def format_thread_locked_message(thread_id: str, lock_path: str, detail: str | None = None) -> str:
    lines = [
        f"[THREAD_LOCKED] Thread {thread_id} has an active writer lock held by another process (typically ChatGPT Desktop).",
        f"Lock file : {lock_path}",
    ]
    if detail:
        lines.append(f"Detail    : {detail}")
    lines += [
        "POLICY: Do NOT silently start a new thread.",
        "Ask the user to choose:",
        "  1) Manually quit ChatGPT Desktop (Cmd+Q) so the original thread can be resumed directly, OR",
        "  2) Explicitly allow starting a new thread / forking instead.",
    ]
    return "\n".join(lines)


def fetch_sibling_thread_names(
    cwd: Path,
    limit: int = 15,
    exclude_thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent sibling thread titles from the same project/directory in ~/.codex/state_5.sqlite."""
    if not CODEX_STATE_DB.exists():
        return []
    norm_cwd = str(cwd.resolve())
    roots: set[str] = {norm_cwd}
    top = git_toplevel(cwd)
    if top is not None:
        roots.add(str(top))

    # Also check ChatGPT Desktop local-projects to include sibling roots belonging to the same project
    if CODEX_GLOBAL_STATE.exists():
        try:
            gstate = json.loads(CODEX_GLOBAL_STATE.read_text(encoding="utf-8"))
            lprojs = gstate.get("local-projects")
            if isinstance(lprojs, dict):
                for proj in lprojs.values():
                    if not isinstance(proj, dict):
                        continue
                    rpaths = proj.get("rootPaths") or []
                    norm_rpaths = [str(Path(r).expanduser().resolve()) for r in rpaths if isinstance(r, str)]
                    if any(norm_cwd == rp or norm_cwd.startswith(rp + os.sep) for rp in norm_rpaths):
                        roots.update(norm_rpaths)
        except Exception:
            pass

    conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        clauses: list[str] = []
        params: list[Any] = []
        for r in sorted(roots):
            clauses.append("(cwd = ? OR cwd LIKE ?)")
            params.extend([r, r + os.sep + "%"])
        where = [
            "source NOT LIKE '{%'",
            "archived = 0",
            f"({' OR '.join(clauses)})",
        ]
        if exclude_thread_id:
            where.append("id != ?")
            params.append(exclude_thread_id)
        params.append(limit)
        sql = (
            "SELECT id, COALESCE(NULLIF(TRIM(name), ''), '') AS name, "
            "substr(title, 1, 60) AS fallback_title, cwd, "
            "datetime(updated_at, 'unixepoch', 'localtime') AS updated "
            f"FROM threads WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT ?"
        )
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for r in rows:
        display = (r["name"] or r["fallback_title"] or "").replace("\n", " ").strip()
        if not display:
            continue
        results.append(
            {
                "id": r["id"],
                "name": r["name"] or None,
                "display_title": display,
                "cwd": r["cwd"],
                "updated": r["updated"],
            }
        )
    return results


def augment_prompt_with_sibling_naming(prompt_text: str, siblings: list[dict[str, Any]]) -> str:
    named = [s["name"] for s in siblings if s.get("name")]
    sample = (named or [s["display_title"] for s in siblings])[:12]
    if not sample:
        return prompt_text
    sample_str = ", ".join(repr(x) for x in sample)
    return (
        prompt_text.rstrip()
        + "\n\n[Session Naming Instruction]\n"
        + f"Recent sibling sessions in this project are named: {sample_str}.\n"
        + "Match this project's exact naming convention (e.g., version sequence, short lab/module tag, or concise style) "
        + "for the current session, and output one final standalone line at the very end of your response in the exact format:\n"
        + "CODEX_SESSION_TITLE: <concise matching title>"
    )


def extract_codex_session_title(message: str) -> tuple[str | None, str]:
    """Extract and strip a trailing `CODEX_SESSION_TITLE: ...` line if Codex emitted one."""
    if not message:
        return None, message
    lines = message.splitlines()
    for idx in range(len(lines) - 1, max(-1, len(lines) - 6), -1):
        m = re.match(r"^\s*(?:[-*]\s*)?`?CODEX_SESSION_TITLE`?\s*[:：]\s*(.+?)\s*$", lines[idx])
        if m:
            title = m.group(1).strip().strip("`\"'“”")
            remaining = "\n".join(lines[:idx] + lines[idx + 1 :]).strip()
            return (title[:80] if title else None), remaining
    return None, message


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


def update_active_turn_marker(thread_id: str, turn_id: str | None, cwd: Path, label: str | None, title: str | None) -> None:
    state = load_state()
    entry = state["threads"].get(thread_id, {"thread_id": thread_id, "cwd": str(cwd.resolve())})
    if turn_id:
        entry["active_turn_id"] = turn_id
        entry["active_since"] = now_iso()
    else:
        entry.pop("active_turn_id", None)
        entry.pop("active_since", None)
    if label:
        entry.setdefault("label", label)
    if title:
        entry["title"] = title
    entry["updated_at"] = now_iso()
    state["threads"][thread_id] = entry
    state["global_latest"] = thread_id
    save_state(state)


def resolve_model_and_effort(
    tier: str | None,
    model_override: str | None,
    effort: str | None,
    is_new_thread: bool,
) -> tuple[str | None, str | None, list[str]]:
    tiers, default_effort, _ = load_user_config()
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


def resolve_thread_id(state: dict[str, Any], thread_ref: str | None, cwd: Path | None) -> str:
    threads: dict[str, Any] = state.get("threads", {})

    if not thread_ref:
        # Prefer an actively running thread if no cwd was specified
        if cwd is None:
            active_entries = [
                (meta.get("active_since", ""), tid)
                for tid, meta in threads.items()
                if meta.get("active_turn_id")
            ]
            if active_entries:
                active_entries.sort(reverse=True)
                return active_entries[0][1]
        if cwd is not None:
            norm_cwd = str(cwd.resolve())
            latest = state.get("workspace_latest", {}).get(norm_cwd)
            if latest:
                return latest
        fallback = state.get("scratch_latest") or state.get("global_latest")
        if cwd is None and fallback:
            return fallback
        raise RuntimeError(
            f"No tracked Codex thread for workspace {cwd}. "
            "Pass --thread <thread_id_or_label> or run `threads --from-desktop`."
        )

    if thread_ref in threads or re.fullmatch(r"[0-9a-fA-F-]{32,36}", thread_ref):
        return thread_ref

    prefix_matches = [tid for tid in threads if tid.startswith(thread_ref)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    label_matches = [
        (meta.get("updated_at", ""), tid)
        for tid, meta in threads.items()
        if meta.get("label") == thread_ref
    ]
    if label_matches:
        label_matches.sort(reverse=True)
        return label_matches[0][1]

    if CODEX_STATE_DB.exists() and re.fullmatch(r"[0-9a-fA-F-]{6,35}", thread_ref):
        try:
            conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT id FROM threads WHERE id LIKE ? ORDER BY updated_at DESC LIMIT 2",
                (thread_ref + "%",),
            ).fetchall()
            conn.close()
            if len(rows) == 1:
                return rows[0][0]
        except Exception:
            pass

    return thread_ref


def make_env() -> dict[str, str]:
    env = os.environ.copy()
    if env.get("TERM") in (None, "", "dumb"):
        env["TERM"] = "xterm-256color"
    return env


def build_sandbox_policy(sandbox: str, cwd: Path, add_dirs: list[str] | None = None) -> dict[str, Any]:
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": False}
    if sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    roots = [str(cwd.resolve())]
    for d in add_dirs or []:
        p = str(Path(d).expanduser().resolve())
        if p not in roots:
            roots.append(p)
    return {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": False}


def resolve_approval_settings(sandbox: str | None, no_approve_for_me: bool) -> tuple[str | None, str | None]:
    if sandbox is None:
        return None, None
    if sandbox == "read-only":
        return "never", None
    if no_approve_for_me:
        return "on-request", "user"
    return "on-request", "auto_review"


def build_user_inputs(prompt_text: str, images: list[str] | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for img in images or []:
        items.append({"type": "localImage", "path": str(Path(img).expanduser().resolve())})
    return items


# ---------------------------------------------------------------------------
# Unified App-Server JSON-RPC 2.0 Base + Transports (Daemon AF_UNIX WS & Stdio)
# ---------------------------------------------------------------------------

class BaseAppServerClient:
    """Shared JSON-RPC 2.0 protocol logic for both Daemon WebSocket and Stdio transports."""

    def __init__(self, jsonl_log_path: Path | None) -> None:
        self.jsonl_log_path = jsonl_log_path
        self._next_id = 1
        self._log_fp: Any = None
        self.buffered_notifications: list[dict[str, Any]] = []

    def _open_log(self) -> None:
        if self.jsonl_log_path is not None:
            ensure_dirs()
            self._log_fp = self.jsonl_log_path.open("w", encoding="utf-8")

    def _close_log(self) -> None:
        if self._log_fp is not None:
            try:
                self._log_fp.close()
            except Exception:
                pass
            self._log_fp = None

    def _log_line(self, raw_text: str) -> None:
        if self._log_fp is not None:
            self._log_fp.write(raw_text if raw_text.endswith("\n") else raw_text + "\n")
            self._log_fp.flush()

    @property
    def stderr_lines(self) -> list[str]:
        return []

    def _send(self, payload: dict[str, Any]) -> None:
        raise NotImplementedError

    def _read_message(self, deadline: float | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method", "")
        progress(f"declining unexpected interactive request: {method}")
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32000,
                    "message": f"codex-rider non-interactive bridge cannot answer server request '{method}'",
                },
            }
        )

    def request(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            msg = self._read_message(deadline=deadline)
            if "method" in msg and "id" in msg:
                self._handle_server_request(msg)
                continue
            if "id" in msg and msg["id"] == req_id:
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    raise RuntimeError(
                        f"JSON-RPC {method} error ({err.get('code')}): {err.get('message')}"
                    )
                return msg.get("result") or {}
            self.buffered_notifications.append(msg)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "codex-rider",
                    "title": "Codex-Rider (Antigravity Bridge)",
                    "version": BRIDGE_VERSION,
                }
            },
            timeout=30.0,
        )
        self.notify("initialized", {})
        return res

    def wait_for_turn(
        self,
        thread_id: str,
        turn_id: str | None,
        timeout: int | None,
    ) -> dict[str, Any]:
        deadline = (time.monotonic() + timeout) if timeout else None
        agent_messages: list[str] = []
        review_texts: list[str] = []
        commands: list[dict[str, Any]] = []
        file_changes: list[str] = []
        fatal_errors: list[str] = []
        warnings: list[str] = []
        usage: dict[str, Any] | None = None
        turn_status: str = "inProgress"
        active_turn_id = turn_id

        def process_notification(msg: dict[str, Any]) -> bool:
            nonlocal usage, turn_status, active_turn_id
            method = msg.get("method", "")
            params = msg.get("params") or {}

            # On shared daemon, filter strictly to our target threadId!
            ev_tid = params.get("threadId")
            if ev_tid and ev_tid != thread_id:
                return False

            if method == "turn/started":
                t = params.get("turn") or {}
                if not active_turn_id and t.get("id"):
                    active_turn_id = t["id"]
                return False

            if method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage") or {}
                total = tu.get("total")
                if isinstance(total, dict):
                    usage = {
                        "input_tokens": total.get("inputTokens"),
                        "cached_input_tokens": total.get("cachedInputTokens"),
                        "output_tokens": total.get("outputTokens"),
                        "reasoning_output_tokens": total.get("reasoningOutputTokens"),
                    }
                return False

            if method == "item/completed":
                item = params.get("item") or {}
                itype = item.get("type", "")
                if itype == "agentMessage":
                    text = item.get("text")
                    if text:
                        agent_messages.append(text)
                elif itype == "exitedReviewMode":
                    rev = item.get("review")
                    if rev:
                        review_texts.append(rev)
                elif itype == "userMessage":
                    # Show if someone steered the turn mid-flight!
                    content = item.get("content") or []
                    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                    joined = " ".join(t.strip() for t in texts if t.strip())
                    if joined and len(agent_messages) + len(commands) > 0:
                        progress(f"steered mid-turn: {joined[:90]}")
                elif itype == "commandExecution":
                    cmd_str = item.get("command", "")
                    ec = item.get("exitCode")
                    commands.append(
                        {
                            "command": cmd_str,
                            "exit_code": ec,
                            "status": item.get("status", ""),
                        }
                    )
                    short_cmd = cmd_str.replace("\n", " ")[:90]
                    progress(f"cmd [exit={ec}]: {short_cmd}")
                elif itype == "fileChange":
                    changes = item.get("changes")
                    if isinstance(changes, list):
                        for ch in changes:
                            if isinstance(ch, dict):
                                p = ch.get("path") or ch.get("file") or ""
                                k = ch.get("kind") or ch.get("type") or ""
                                if isinstance(k, dict):
                                    k = k.get("type") or str(k)
                                if p:
                                    entry = f"{k}: {p}" if k else p
                                    file_changes.append(entry)
                                    progress(f"file_change: {entry}")
                            elif isinstance(ch, str):
                                file_changes.append(ch)
                elif itype == "reasoning":
                    summary = item.get("summary")
                    if isinstance(summary, list) and summary:
                        first = summary[-1]
                        if isinstance(first, str) and first.strip():
                            progress(f"thinking: {first.strip()[:90]}")
                return False

            if method == "error":
                err = params.get("error") or {}
                emsg = err.get("message") if isinstance(err, dict) else str(err)
                will_retry = bool(params.get("willRetry", False))
                if emsg:
                    if will_retry:
                        warnings.append(emsg)
                    else:
                        fatal_errors.append(emsg)
                        progress(f"error: {emsg[:120]}")
                return False

            if method in ("warning", "configWarning"):
                wmsg = params.get("message") or str(params)
                if wmsg:
                    warnings.append(wmsg)
                return False

            if method == "turn/completed":
                t = params.get("turn") or {}
                if active_turn_id and t.get("id") and t.get("id") != active_turn_id:
                    return False
                turn_status = t.get("status", "completed")
                terr = t.get("error")
                if isinstance(terr, dict) and terr.get("message"):
                    fatal_errors.append(terr["message"])
                for it in t.get("items") or []:
                    if not isinstance(it, dict):
                        continue
                    if it.get("type") == "agentMessage" and it.get("text"):
                        if not agent_messages or agent_messages[-1] != it["text"]:
                            agent_messages.append(it["text"])
                    elif it.get("type") == "exitedReviewMode" and it.get("review"):
                        if not review_texts or review_texts[-1] != it["review"]:
                            review_texts.append(it["review"])
                return True

            return False

        pending = list(self.buffered_notifications)
        self.buffered_notifications.clear()
        for msg in pending:
            if process_notification(msg):
                return self._pack_turn(
                    thread_id, turn_status, agent_messages, review_texts, commands, file_changes, fatal_errors, warnings, usage
                )

        while True:
            msg = self._read_message(deadline=deadline)
            if "method" in msg and "id" in msg:
                self._handle_server_request(msg)
                continue
            if process_notification(msg):
                break

        return self._pack_turn(
            thread_id, turn_status, agent_messages, review_texts, commands, file_changes, fatal_errors, warnings, usage
        )

    @staticmethod
    def _pack_turn(
        thread_id: str,
        turn_status: str,
        agent_messages: list[str],
        review_texts: list[str],
        commands: list[dict[str, Any]],
        file_changes: list[str],
        fatal_errors: list[str],
        warnings: list[str],
        usage: dict[str, Any] | None,
    ) -> dict[str, Any]:
        final_text = ""
        if review_texts:
            final_text = review_texts[-1].strip()
        elif agent_messages:
            final_text = agent_messages[-1].strip()
        return {
            "thread_id": thread_id,
            "turn_status": turn_status,
            "last_message": final_text,
            "commands": commands,
            "file_changes": sorted(set(file_changes)),
            "fatal_errors": fatal_errors,
            "warnings": warnings,
            "usage": usage,
        }


class DaemonWebSocketClient(BaseAppServerClient):
    """RFC 6455 WebSocket client over AF_UNIX to the shared local Codex app-server daemon."""

    def __init__(self, socket_path: str, jsonl_log_path: Path | None = None) -> None:
        super().__init__(jsonl_log_path)
        self.socket_path = socket_path
        self.sock: socket.socket | None = None
        self._rx = bytearray()

    def __enter__(self) -> "DaemonWebSocketClient":
        self._open_log()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10.0)
        s.connect(self.socket_path)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET / HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        s.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                s.close()
                raise RuntimeError("EOF during WebSocket handshake with Codex daemon")
            buf += chunk
        header, extra = buf.split(b"\r\n\r\n", 1)
        status_line = header.splitlines()[0].decode("ascii", "replace")
        if "101" not in status_line:
            s.close()
            raise RuntimeError(f"Codex daemon rejected WebSocket upgrade: {status_line}")

        self._rx.extend(extra)
        s.settimeout(None)
        self.sock = s
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.sock is not None:
            try:
                self._ws_send_frame(0x8, b"")  # graceful CLOSE
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        self._close_log()

    def _ws_send_frame(self, opcode: int, data: bytes) -> None:
        assert self.sock is not None
        mask = os.urandom(4)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

    def _send(self, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False)
        self._ws_send_frame(0x1, text.encode("utf-8"))

    def _read_exact(self, n: int, deadline: float | None) -> bytes:
        assert self.sock is not None
        while len(self._rx) < n:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out waiting for Codex daemon WebSocket frame")
                rlist, _, _ = select.select([self.sock], [], [], min(rem, 1.0))
                if not rlist:
                    continue
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("Codex daemon WebSocket closed unexpectedly (EOF)")
            self._rx.extend(chunk)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def _read_message(self, deadline: float | None = None) -> dict[str, Any]:
        frag_buf = bytearray()
        in_frag = False

        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else None
            payload = self._read_exact(length, deadline)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # PING -> reply with PONG immediately
                try:
                    self._ws_send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode == 0x8:  # CLOSE
                raise RuntimeError("Codex daemon closed WebSocket connection")

            if opcode == 0x1:  # TEXT
                if fin:
                    text = payload.decode("utf-8", "replace")
                    self._log_line(text)
                    s = text.strip()
                    if s.startswith("{"):
                        try:
                            return json.loads(s)
                        except Exception:
                            continue
                else:
                    frag_buf = bytearray(payload)
                    in_frag = True
            elif opcode == 0x0 and in_frag:  # CONTINUATION
                frag_buf.extend(payload)
                if fin:
                    in_frag = False
                    text = frag_buf.decode("utf-8", "replace")
                    frag_buf.clear()
                    self._log_line(text)
                    s = text.strip()
                    if s.startswith("{"):
                        try:
                            return json.loads(s)
                        except Exception:
                            continue


class StdioAppServerClient(BaseAppServerClient):
    """Fallback standalone `codex app-server --listen stdio://` child process client."""

    def __init__(
        self,
        codex_bin: str,
        cwd: Path,
        extra_configs: list[str],
        jsonl_log_path: Path | None,
        stderr_log_path: Path | None,
    ) -> None:
        super().__init__(jsonl_log_path)
        self.codex_bin = codex_bin
        self.cwd = cwd
        self.extra_configs = extra_configs
        self.stderr_log_path = stderr_log_path
        self.proc: subprocess.Popen[str] | None = None
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None

    def __enter__(self) -> "StdioAppServerClient":
        self._open_log()
        cmd = [self.codex_bin, "-c", "suppress_unstable_features_warning=true"]
        for cfg in self.extra_configs:
            cmd += ["-c", cfg]
        cmd += ["app-server", "--listen", "stdio://"]

        self.proc = subprocess.Popen(
            cmd,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=make_env(),
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()
        return self

    def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr_lines.append(line.rstrip("\n"))

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.proc is not None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=4)
                except Exception:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)
        if self._stderr_lines and self.stderr_log_path is not None:
            self.stderr_log_path.write_text("\n".join(self._stderr_lines) + "\n", encoding="utf-8")
        self._close_log()

    @property
    def stderr_lines(self) -> list[str]:
        return list(self._stderr_lines)

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read_message(self, deadline: float | None = None) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for codex app-server response")
                rlist, _, _ = select.select([fd], [], [], min(remaining, 1.0))
                if not rlist:
                    if self.proc.poll() is not None:
                        raise RuntimeError(f"codex app-server exited unexpectedly (code={self.proc.returncode})")
                    continue
            line = self.proc.stdout.readline()
            if not line:
                rc = self.proc.poll()
                tail = "\n".join(self._stderr_lines[-8:])
                raise RuntimeError(f"codex app-server EOF (exit={rc}): {tail}")
            self._log_line(line)
            s = line.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                return json.loads(s)
            except Exception:
                continue


def open_app_server_client(
    backend: str,
    codex_bin: str,
    cwd: Path,
    extra_configs: list[str],
    jsonl_log_path: Path | None,
    stderr_log_path: Path | None,
    notes: list[str],
) -> tuple[BaseAppServerClient, str]:
    if backend == "daemon":
        sock_path, _ = ensure_daemon_socket(codex_bin, auto_start=True)
        if sock_path:
            return DaemonWebSocketClient(sock_path, jsonl_log_path), "daemon"
        notes.append("Shared Codex daemon unavailable; fell back to standalone stdio app-server.")
    return StdioAppServerClient(codex_bin, cwd, extra_configs, jsonl_log_path, stderr_log_path), "stdio"


def run_app_server_action(
    action: str,
    backend: str,
    codex_bin: str,
    codex_ver: str,
    cwd: Path,
    model: str | None,
    effort: str | None,
    sandbox: str | None,
    no_approve_for_me: bool,
    ephemeral: bool,
    extra_configs: list[str],
    add_dirs: list[str] | None,
    images: list[str] | None,
    prompt_text: str | None,
    source_thread_id: str | None,
    review_target: dict[str, Any] | None,
    label: str | None,
    title: str | None,
    codex_name: bool,
    notes: list[str],
    timeout: int | None,
    last_msg_path: Path,
    jsonl_log_path: Path,
) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    stderr_log_path = jsonl_log_path.with_suffix(".stderr.log")
    approval_policy, approvals_reviewer = resolve_approval_settings(sandbox, no_approve_for_me)

    startup_configs = list(extra_configs)
    if action == "review" and effort:
        startup_configs.append(f'model_reasoning_effort="{effort}"')
    config_dict = parse_config_overrides_to_dict(startup_configs)
    config_dict.setdefault("suppress_unstable_features_warning", True)

    thread_id = source_thread_id
    thread_source = "vscode"
    thread_name = title or label
    turn_result: dict[str, Any] = {}
    returncode = 0
    exc_errors: list[str] = []
    stderr_tail: list[str] = []
    actual_backend = backend

    try:
        client_obj, actual_backend = open_app_server_client(
            backend=backend,
            codex_bin=codex_bin,
            cwd=cwd,
            extra_configs=startup_configs,
            jsonl_log_path=jsonl_log_path,
            stderr_log_path=stderr_log_path,
            notes=notes,
        )
        with client_obj as client:
            client.initialize()

            if action == "start":
                th_params: dict[str, Any] = {"cwd": str(cwd), "ephemeral": ephemeral}
                if model:
                    th_params["model"] = model
                if sandbox:
                    th_params["sandbox"] = sandbox
                if approval_policy:
                    th_params["approvalPolicy"] = approval_policy
                if approvals_reviewer:
                    th_params["approvalsReviewer"] = approvals_reviewer
                if config_dict:
                    th_params["config"] = config_dict
                res = client.request("thread/start", th_params, timeout=30.0)
                th = res.get("thread") or {}
                thread_id = th.get("id")
                thread_source = str(th.get("source") or "vscode")
                progress(
                    f"started thread {thread_id} "
                    f"(backend={actual_backend}, source={thread_source}, model={model or 'config'}, effort={effort or 'config'})"
                )

            elif action == "resume":
                assert source_thread_id is not None
                th_params = {"threadId": source_thread_id, "cwd": str(cwd)}
                if model:
                    th_params["model"] = model
                if sandbox:
                    th_params["sandbox"] = sandbox
                if approval_policy:
                    th_params["approvalPolicy"] = approval_policy
                if approvals_reviewer:
                    th_params["approvalsReviewer"] = approvals_reviewer
                if config_dict:
                    th_params["config"] = config_dict
                res = client.request("thread/resume", th_params, timeout=30.0)
                th = res.get("thread") or {}
                thread_id = th.get("id") or source_thread_id
                thread_source = str(th.get("source") or "vscode")
                progress(f"resumed thread {thread_id} (backend={actual_backend}, source={thread_source})")

            elif action == "fork":
                assert source_thread_id is not None
                th_params = {"threadId": source_thread_id, "cwd": str(cwd), "ephemeral": ephemeral}
                if model:
                    th_params["model"] = model
                if sandbox:
                    th_params["sandbox"] = sandbox
                if approval_policy:
                    th_params["approvalPolicy"] = approval_policy
                if approvals_reviewer:
                    th_params["approvalsReviewer"] = approvals_reviewer
                if config_dict:
                    th_params["config"] = config_dict
                res = client.request("thread/fork", th_params, timeout=30.0)
                th = res.get("thread") or {}
                thread_id = th.get("id")
                thread_source = str(th.get("source") or "vscode")
                progress(f"forked thread {source_thread_id[:8]} -> {thread_id} (backend={actual_backend})")

            elif action == "review":
                th_params = {
                    "cwd": str(cwd),
                    "ephemeral": ephemeral,
                    "sandbox": "read-only",
                    "approvalPolicy": "never",
                }
                if model:
                    th_params["model"] = model
                if config_dict:
                    th_params["config"] = config_dict
                res = client.request("thread/start", th_params, timeout=30.0)
                th = res.get("thread") or {}
                thread_id = th.get("id")
                thread_source = str(th.get("source") or "vscode")
                progress(f"started review thread {thread_id} (backend={actual_backend}, model={model or 'config'})")

            assert thread_id is not None

            # Set clean sidebar title for codex agents / ChatGPT Desktop / iOS
            if not ephemeral and thread_name and (action in ("start", "fork", "review") or title):
                try:
                    client.request(
                        "thread/name/set",
                        {"threadId": thread_id, "name": thread_name},
                        timeout=15.0,
                    )
                    progress(f"named thread: {thread_name}")
                except Exception as name_exc:
                    notes.append(f"thread/name/set skipped: {name_exc}")

            if action == "review":
                assert review_target is not None
                rev_res = client.request(
                    "review/start",
                    {"threadId": thread_id, "delivery": "inline", "target": review_target},
                    timeout=30.0,
                )
                turn_id = (rev_res.get("turn") or {}).get("id")
            else:
                assert prompt_text is not None
                turn_params: dict[str, Any] = {
                    "threadId": thread_id,
                    "cwd": str(cwd),
                    "input": build_user_inputs(prompt_text, images),
                }
                if model:
                    turn_params["model"] = model
                if effort:
                    turn_params["effort"] = effort
                if sandbox:
                    turn_params["sandboxPolicy"] = build_sandbox_policy(sandbox, cwd, add_dirs)
                if approval_policy:
                    turn_params["approvalPolicy"] = approval_policy
                if approvals_reviewer:
                    turn_params["approvalsReviewer"] = approvals_reviewer
                t_res = client.request("turn/start", turn_params, timeout=30.0)
                turn_id = (t_res.get("turn") or {}).get("id")

            if not ephemeral:
                update_active_turn_marker(thread_id, turn_id, cwd, label, thread_name)

            try:
                turn_result = client.wait_for_turn(thread_id=thread_id, turn_id=turn_id, timeout=timeout)
            finally:
                if not ephemeral:
                    update_active_turn_marker(thread_id, None, cwd, label, thread_name)

            # If Codex was asked to propose a sibling-consistent session title, apply it via thread/name/set!
            if codex_name and not ephemeral:
                extracted_title, cleaned_msg = extract_codex_session_title(turn_result.get("last_message") or "")
                if extracted_title:
                    turn_result["last_message"] = cleaned_msg
                    thread_name = extracted_title
                    try:
                        client.request(
                            "thread/name/set",
                            {"threadId": thread_id, "name": extracted_title},
                            timeout=15.0,
                        )
                        progress(f"named thread (from Codex sibling style): {extracted_title}")
                    except Exception as name_exc:
                        notes.append(f"post-turn thread/name/set skipped: {name_exc}")

            stderr_tail = client.stderr_lines[-12:]
            progress(f"turn finished: status={turn_result.get('turn_status')} ({round(time.monotonic() - t0, 1)}s)")

    except TimeoutError as exc:
        returncode = 124
        exc_errors.append(str(exc))
    except Exception as exc:
        err_str = str(exc)
        if action == "resume" and any(k in err_str.lower() for k in ("writer lock", "thread-writer-locks", "locked by", "lock file")):
            returncode = EXIT_THREAD_LOCKED
            exc_errors.append(
                format_thread_locked_message(
                    thread_id or "(unknown)",
                    str(CODEX_LOCK_DIR / f"{thread_id}.lock"),
                    detail=err_str,
                )
            )
        else:
            returncode = 1
            exc_errors.append(err_str)

    duration = round(time.monotonic() - t0, 2)
    last_message = turn_result.get("last_message") or ""
    if last_message:
        last_msg_path.write_text(last_message + "\n", encoding="utf-8")

    fatal_errors = list(turn_result.get("fatal_errors") or []) + exc_errors
    warnings = list(turn_result.get("warnings") or [])
    turn_status = turn_result.get("turn_status", "failed" if returncode != 0 else "completed")
    succeeded = (returncode == 0) and (turn_status in ("completed", "interrupted")) and (not fatal_errors)
    if turn_status == "interrupted":
        notes.append("Turn was interrupted before normal completion.")
    if not succeeded and returncode == 0:
        returncode = 1

    result = {
        "ok": succeeded,
        "backend": actual_backend,
        "action": action,
        "turn_status": turn_status,
        "exit_code": returncode,
        "duration_sec": duration,
        "thread_id": thread_id,
        "cwd": str(cwd.resolve()),
        "model": model,
        "effort": effort,
        "sandbox": sandbox,
        "thread_source": thread_source,
        "label": label,
        "title": thread_name,
        "codex_bin": codex_bin,
        "codex_version": codex_ver,
        "notes": notes,
        "usage": turn_result.get("usage"),
        "commands_run": turn_result.get("commands") or [],
        "file_changes": turn_result.get("file_changes") or [],
        "git_status": git_status_short(cwd),
        "errors": fatal_errors,
        "warnings": warnings,
        "stderr_tail": stderr_tail,
        "last_message": last_message,
        "last_message_file": str(last_msg_path),
        "jsonl_log_file": str(jsonl_log_path),
        "stderr_log_file": str(stderr_log_path) if stderr_log_path.exists() else None,
    }
    return returncode, result


# ---------------------------------------------------------------------------
# Fallback `codex exec` CLI Backend (for `--worktree` or `--backend exec`)
# ---------------------------------------------------------------------------

def parse_exec_jsonl_events(raw_lines: list[str]) -> dict[str, Any]:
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


def run_exec_invocation(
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

    parsed = parse_exec_jsonl_events(stdout_text.splitlines())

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
        "backend": "exec",
        "action": action,
        "exit_code": returncode,
        "duration_sec": duration,
        "thread_id": parsed["thread_id"] or meta_out.get("thread_id"),
        "cwd": str(cwd.resolve()),
        "model": meta_out.get("model"),
        "effort": meta_out.get("effort"),
        "sandbox": meta_out.get("sandbox"),
        "thread_source": "exec",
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


# ---------------------------------------------------------------------------
# State & Output Helpers
# ---------------------------------------------------------------------------

def record_thread_state(
    result: dict[str, Any],
    prompt_preview: str,
    ephemeral: bool,
    is_scratch: bool = False,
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

    scratch_flag = bool(is_scratch or existing.get("is_scratch"))
    entry = {
        "thread_id": tid,
        "cwd": result["cwd"],
        "is_scratch": scratch_flag,
        "label": result.get("label") or existing.get("label"),
        "title": result.get("title") or existing.get("title"),
        "model": result.get("model") or existing.get("model"),
        "effort": result.get("effort") or existing.get("effort"),
        "sandbox": result.get("sandbox") or existing.get("sandbox"),
        "backend": result.get("backend") or existing.get("backend"),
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
    state["global_latest"] = tid
    if scratch_flag:
        state["scratch_latest"] = tid
    save_state(state)


def print_result(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return

    status = "OK" if result["ok"] else f"FAILED (exit={result['exit_code']})"
    if result.get("turn_status") == "interrupted":
        status = "INTERRUPTED"
    print(f"=== CODEX BRIDGE [{result['action'].upper()}] : {status} ===")
    print(f"thread_id     : {result.get('thread_id') or '(unknown)'}")
    print(f"cwd           : {result.get('cwd')}")
    print(
        f"model/effort  : {result.get('model') or '(inherited)'} / "
        f"{result.get('effort') or '(inherited)'}"
    )
    print(
        f"sandbox/src   : {result.get('sandbox') or '(inherited)'} / "
        f"{result.get('thread_source') or '(default)'} (backend: {result.get('backend')})"
    )
    print(f"duration      : {result.get('duration_sec')}s  (cli: {result.get('codex_version')})")
    if result.get("label"):
        print(f"label         : {result['label']}")
    if result.get("title"):
        print(f"title         : {result['title']}")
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


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------

def cmd_start(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    prompt_text = read_prompt(args.prompt, args.prompt_file)
    assert prompt_text is not None

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier,
        model_override=args.model,
        effort=args.effort,
        is_new_thread=True,
    )

    is_scratch = bool(args.scratch or not args.cwd)
    if is_scratch:
        cwd, scratch_notes = allocate_scratch_dir(args.label, args.title, dry_run=args.dry_run)
        notes.extend(scratch_notes)
    else:
        cwd = Path(args.cwd).expanduser().resolve()
        if not cwd.is_dir():
            raise RuntimeError(f"Working directory does not exist: {cwd}")

    backend = args.backend
    if args.worktree and backend != "exec":
        backend = "exec"
        notes.append("Switched to 'exec' backend because --worktree is a CLI-only option.")

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_start.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_start.jsonl"

    extra_configs = list(args.config or [])
    if args.search:
        extra_configs.append('web_search="live"')

    # Project sibling naming: when working inside a real project (`not is_scratch`) and either
    # `--codex-name` was requested OR `--title` was omitted, inspect sibling session titles so
    # Codex names the session matching the project's exact convention.
    use_codex_name = bool(args.codex_name or (not is_scratch and not args.title))
    sibling_samples: list[dict[str, Any]] = []
    if use_codex_name and not is_scratch:
        sibling_samples = fetch_sibling_thread_names(cwd, limit=15)
        if sibling_samples:
            prompt_text = augment_prompt_with_sibling_naming(prompt_text, sibling_samples)
            notes.append(f"Injected {len(sibling_samples)} project sibling session names for consistent naming.")
        else:
            use_codex_name = False

    if backend in ("daemon", "stdio"):
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "backend": backend,
                        "action": "start",
                        "cwd": str(cwd),
                        "model": model,
                        "effort": effort,
                        "sandbox": args.sandbox,
                        "title": args.title or args.label,
                        "codex_name": use_codex_name,
                        "sibling_names_sample": [s["display_title"] for s in sibling_samples[:8]],
                        "search": args.search,
                        "ephemeral": args.ephemeral,
                        "images": args.image,
                        "add_dir": args.add_dir,
                        "notes": notes,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        rc, result = run_app_server_action(
            action="start",
            backend=backend,
            codex_bin=codex_bin,
            codex_ver=codex_ver,
            cwd=cwd,
            model=model,
            effort=effort,
            sandbox=args.sandbox,
            no_approve_for_me=args.no_approve_for_me,
            ephemeral=args.ephemeral,
            extra_configs=extra_configs,
            add_dirs=args.add_dir,
            images=args.image,
            prompt_text=prompt_text,
            source_thread_id=None,
            review_target=None,
            label=args.label,
            title=args.title,
            codex_name=use_codex_name,
            notes=notes,
            timeout=args.timeout,
            last_msg_path=last_msg_path,
            jsonl_log_path=jsonl_log_path,
        )
        record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral, is_scratch=is_scratch)
        print_result(result, as_json=args.json_output)
        return rc

    # Fallback: exec backend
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

    if args.sandbox == "workspace-write" and not args.no_approve_for_me:
        cmd += ["--approve-for-me"]
    else:
        cmd += ["-s", args.sandbox]
        if args.sandbox == "read-only":
            cmd += ["-c", 'approval_policy="never"']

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
    for cfg in extra_configs:
        cmd += ["-c", cfg]
    cmd.append("-")

    if args.dry_run:
        print(json.dumps({"backend": "exec", "cmd": cmd, "cwd": str(cwd)}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_exec_invocation(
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
            "sandbox": args.sandbox,
            "label": args.label,
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral, is_scratch=is_scratch)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_resume(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    state = load_state()

    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = None
    if not args.last:
        thread_id = resolve_thread_id(state, args.thread, cwd)

    if cwd is None:
        tracked = state.get("threads", {}).get(thread_id or "")
        if tracked and tracked.get("cwd") and Path(tracked["cwd"]).is_dir():
            cwd = Path(tracked["cwd"]).resolve()
        elif thread_id and CODEX_STATE_DB.exists():
            try:
                conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
                row = conn.execute("SELECT cwd FROM threads WHERE id = ?", (thread_id,)).fetchone()
                conn.close()
                if row and row[0] and Path(row[0]).is_dir():
                    cwd = Path(row[0]).resolve()
            except Exception:
                pass
        if cwd is None:
            cwd = Path.cwd().resolve()

    prompt_text = read_prompt(args.prompt, args.prompt_file)
    assert prompt_text is not None

    model, effort, notes = resolve_model_and_effort(
        tier=args.tier,
        model_override=args.model,
        effort=args.effort,
        is_new_thread=False,
    )

    backend = args.backend
    if args.last and backend in ("daemon", "stdio"):
        if CODEX_STATE_DB.exists():
            try:
                conn = sqlite3.connect(f"file:{CODEX_STATE_DB}?mode=ro", uri=True)
                row = conn.execute(
                    "SELECT id FROM threads WHERE source NOT LIKE '{%' AND archived = 0 ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
                conn.close()
                if row:
                    thread_id = row[0]
            except Exception:
                pass
        if not thread_id:
            backend = "exec"

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    tag = thread_id[:8] if thread_id else "last"
    last_msg_path = RUNS_DIR / f"{ts}_resume_{tag}.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_resume_{tag}.jsonl"
    tracked_meta = state.get("threads", {}).get(thread_id or "", {})

    extra_configs = list(args.config or [])
    if args.search:
        extra_configs.append('web_search="live"')

    # Preflight writer-lock guard: if another process (e.g. ChatGPT Desktop) holds the flock,
    # STOP immediately with EXIT_THREAD_LOCKED (42) so the agent NEVER silently opens a new thread!
    if thread_id and not args.dry_run:
        lock_info = inspect_thread_lock(thread_id, codex_bin, backend)
        if lock_info["held_by"] == "external":
            msg = format_thread_locked_message(thread_id, lock_info["lock_path"])
            if args.json_output:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error_code": "THREAD_LOCKED",
                            "exit_code": EXIT_THREAD_LOCKED,
                            "thread_id": thread_id,
                            "lock_path": lock_info["lock_path"],
                            "message": msg,
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            else:
                print(msg, file=sys.stderr)
            return EXIT_THREAD_LOCKED

    if backend in ("daemon", "stdio"):
        assert thread_id is not None
        if args.dry_run:
            lock_info = inspect_thread_lock(thread_id, codex_bin, backend)
            print(
                json.dumps(
                    {
                        "backend": backend,
                        "action": "resume",
                        "thread_id": thread_id,
                        "cwd": str(cwd),
                        "model": model,
                        "effort": effort,
                        "sandbox": args.sandbox,
                        "title": args.title,
                        "search": args.search,
                        "lock_check": lock_info,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        rc, result = run_app_server_action(
            action="resume",
            backend=backend,
            codex_bin=codex_bin,
            codex_ver=codex_ver,
            cwd=cwd,
            model=model,
            effort=effort,
            sandbox=args.sandbox,
            no_approve_for_me=args.no_approve_for_me,
            ephemeral=args.ephemeral,
            extra_configs=extra_configs,
            add_dirs=None,
            images=args.image,
            prompt_text=prompt_text,
            source_thread_id=thread_id,
            review_target=None,
            label=args.label or tracked_meta.get("label"),
            title=args.title,
            codex_name=False,
            notes=notes,
            timeout=args.timeout,
            last_msg_path=last_msg_path,
            jsonl_log_path=jsonl_log_path,
        )
        if not result.get("model"):
            result["model"] = tracked_meta.get("model")
        if not result.get("effort"):
            result["effort"] = tracked_meta.get("effort")
        if not result.get("sandbox"):
            result["sandbox"] = tracked_meta.get("sandbox")
        record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral)
        print_result(result, as_json=args.json_output)
        return rc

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
    for cfg in extra_configs:
        cmd += ["-c", cfg]
    if thread_id and not args.last:
        cmd.append(thread_id)
    cmd.append("-")

    if args.dry_run:
        print(json.dumps({"backend": "exec", "cmd": cmd, "cwd": str(cwd)}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_exec_invocation(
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
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    source_tid = resolve_thread_id(state, args.thread, cwd)
    src_scratch = bool(state.get("threads", {}).get(source_tid, {}).get("is_scratch"))

    if cwd is None:
        tracked = state.get("threads", {}).get(source_tid)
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

    backend = args.backend
    if args.worktree and backend != "exec":
        backend = "exec"
        notes.append("Switched to 'exec' backend because --worktree is a CLI-only option.")

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_fork_{source_tid[:8]}.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_fork_{source_tid[:8]}.jsonl"

    extra_configs = list(args.config or [])
    if args.search:
        extra_configs.append('web_search="live"')

    use_codex_name = bool(args.codex_name or (not src_scratch and not args.title))
    sibling_samples: list[dict[str, Any]] = []
    if use_codex_name and not src_scratch:
        sibling_samples = fetch_sibling_thread_names(cwd, limit=15)
        if sibling_samples:
            prompt_text = augment_prompt_with_sibling_naming(prompt_text, sibling_samples)
            notes.append(f"Injected {len(sibling_samples)} project sibling session names for consistent naming.")
        else:
            use_codex_name = False

    if backend in ("daemon", "stdio"):
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "backend": backend,
                        "action": "fork",
                        "source_thread": source_tid,
                        "cwd": str(cwd),
                        "model": model,
                        "effort": effort,
                        "sandbox": args.sandbox,
                        "title": args.title or args.label,
                        "codex_name": use_codex_name,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        rc, result = run_app_server_action(
            action="fork",
            backend=backend,
            codex_bin=codex_bin,
            codex_ver=codex_ver,
            cwd=cwd,
            model=model,
            effort=effort,
            sandbox=args.sandbox,
            no_approve_for_me=args.no_approve_for_me,
            ephemeral=args.ephemeral,
            extra_configs=extra_configs,
            add_dirs=None,
            images=None,
            prompt_text=prompt_text,
            source_thread_id=source_tid,
            review_target=None,
            label=args.label,
            title=args.title,
            codex_name=use_codex_name,
            notes=notes,
            timeout=args.timeout,
            last_msg_path=last_msg_path,
            jsonl_log_path=jsonl_log_path,
        )
        record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral, is_scratch=src_scratch)
        print_result(result, as_json=args.json_output)
        return rc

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
    if args.worktree:
        cmd += ["--worktree"]
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for cfg in extra_configs:
        cmd += ["-c", cfg]
    cmd += [source_tid, "-"]

    if args.dry_run:
        print(json.dumps({"backend": "exec", "cmd": cmd, "cwd": str(cwd)}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_exec_invocation(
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
            "label": args.label,
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, prompt_text.strip().replace("\n", " "), ephemeral=args.ephemeral, is_scratch=src_scratch)
    print_result(result, as_json=args.json_output)
    return rc


def cmd_review(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise RuntimeError(f"Working directory does not exist: {cwd}")

    prompt_text = read_prompt(args.prompt, args.prompt_file, allow_empty=True)
    model, effort, notes = resolve_model_and_effort(
        tier=args.tier or "standard",
        model_override=args.model,
        effort=args.effort,
        is_new_thread=True,
    )

    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ensure_dirs()
    last_msg_path = RUNS_DIR / f"{ts}_review.last.md"
    jsonl_log_path = RUNS_DIR / f"{ts}_review.jsonl"

    extra_configs = list(args.config or [])
    if args.search:
        extra_configs.append('web_search="live"')

    if args.backend in ("daemon", "stdio"):
        if args.base:
            target: dict[str, Any] = {"type": "baseBranch", "branch": args.base}
        elif args.commit:
            target = {"type": "commit", "sha": args.commit}
            if args.title:
                target["title"] = args.title
        elif prompt_text:
            target = {"type": "custom", "instructions": prompt_text}
        else:
            target = {"type": "uncommittedChanges"}

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "backend": args.backend,
                        "action": "review",
                        "cwd": str(cwd),
                        "model": model,
                        "effort": effort,
                        "target": target,
                        "title": args.title or args.label or f"Code Review ({cwd.name})",
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        rc, result = run_app_server_action(
            action="review",
            backend=args.backend,
            codex_bin=codex_bin,
            codex_ver=codex_ver,
            cwd=cwd,
            model=model,
            effort=effort,
            sandbox="read-only",
            no_approve_for_me=False,
            ephemeral=args.ephemeral,
            extra_configs=extra_configs,
            add_dirs=None,
            images=None,
            prompt_text=None,
            source_thread_id=None,
            review_target=target,
            label=args.label or "review",
            title=args.title or args.label or f"Code Review ({cwd.name})",
            codex_name=False,
            notes=notes,
            timeout=args.timeout,
            last_msg_path=last_msg_path,
            jsonl_log_path=jsonl_log_path,
        )
        record_thread_state(result, (prompt_text or f"[review: {target['type']}]").strip().replace("\n", " "), ephemeral=args.ephemeral)
        print_result(result, as_json=args.json_output)
        return rc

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
    if args.ephemeral:
        cmd += ["--ephemeral"]
    if not is_git_repo(cwd) or args.skip_git_repo_check:
        cmd += ["--skip-git-repo-check"]
    for cfg in extra_configs:
        cmd += ["-c", cfg]
    if prompt_text:
        cmd.append("-")

    if args.dry_run:
        print(json.dumps({"backend": "exec", "cmd": cmd, "cwd": str(cwd)}, indent=2, ensure_ascii=False))
        return 0

    rc, result = run_exec_invocation(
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
            "label": args.label or "review",
            "codex_bin": codex_bin,
            "codex_version": codex_ver,
            "notes": notes,
        },
    )
    record_thread_state(result, (prompt_text or "[code review]").strip().replace("\n", " "), ephemeral=args.ephemeral)
    print_result(result, as_json=args.json_output)
    return rc


def resolve_active_turn_id(client: BaseAppServerClient, thread_id: str, state: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Query daemon for authoritative in-progress turn ID, falling back to state.json."""
    try:
        res = client.request("thread/read", {"threadId": thread_id, "includeTurns": True}, timeout=15.0)
        th = res.get("thread") or {}
        turns = th.get("turns") or []
        for t in reversed(turns):
            if isinstance(t, dict) and t.get("status") == "inProgress" and t.get("id"):
                return t["id"], th
        if turns and isinstance(turns[-1], dict):
            return None, th
    except Exception:
        th = {}
    fallback = state.get("threads", {}).get(thread_id, {}).get("active_turn_id")
    return fallback, th


def cmd_steer(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_bin()
    state = load_state()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = resolve_thread_id(state, args.thread, cwd)
    msg_text = read_prompt(args.message, args.message_file)
    assert msg_text is not None

    sock_path, _ = ensure_daemon_socket(codex_bin, auto_start=False)
    if not sock_path:
        raise RuntimeError("Shared Codex daemon is not running; `steer` requires a live daemon-backed thread.")

    with DaemonWebSocketClient(sock_path) as client:
        client.initialize()
        turn_id, th = resolve_active_turn_id(client, thread_id, state)
        if not turn_id:
            status = (th.get("status") or {}).get("type", "unknown")
            raise RuntimeError(
                f"Thread {thread_id} has no in-progress turn to steer (status={status}). "
                "Use `resume` to send a follow-up turn instead."
            )
        res = client.request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": build_user_inputs(msg_text, args.image),
            },
            timeout=15.0,
        )
    if args.json_output:
        print(json.dumps({"ok": True, "thread_id": thread_id, "turn_id": turn_id, "result": res}, indent=2, ensure_ascii=False))
    else:
        print(f"Steered active turn {turn_id} on thread {thread_id}.")
    return 0


def cmd_interrupt(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_bin()
    state = load_state()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = resolve_thread_id(state, args.thread, cwd)

    sock_path, _ = ensure_daemon_socket(codex_bin, auto_start=False)
    if not sock_path:
        raise RuntimeError("Shared Codex daemon is not running; `interrupt` requires a live daemon-backed thread.")

    with DaemonWebSocketClient(sock_path) as client:
        client.initialize()
        turn_id, th = resolve_active_turn_id(client, thread_id, state)
        if not turn_id:
            status = (th.get("status") or {}).get("type", "unknown")
            raise RuntimeError(f"Thread {thread_id} has no active turn to interrupt (status={status}).")
        res = client.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=15.0)
    if args.json_output:
        print(json.dumps({"ok": True, "thread_id": thread_id, "turn_id": turn_id, "result": res}, indent=2, ensure_ascii=False))
    else:
        print(f"Interrupted active turn {turn_id} on thread {thread_id}.")
    return 0


def cmd_active(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_bin()
    sock_path, _ = ensure_daemon_socket(codex_bin, auto_start=False)
    if not sock_path:
        print("Shared Codex daemon is not running.")
        return 0

    items: list[dict[str, Any]] = []
    with DaemonWebSocketClient(sock_path) as client:
        client.initialize()
        loaded = client.request("thread/loaded/list", {}, timeout=15.0).get("data") or []
        for tid in loaded:
            try:
                th = client.request("thread/read", {"threadId": tid, "includeTurns": True}, timeout=10.0).get("thread") or {}
                turns = th.get("turns") or []
                active_turn = next((t.get("id") for t in reversed(turns) if isinstance(t, dict) and t.get("status") == "inProgress"), None)
                items.append(
                    {
                        "thread_id": tid,
                        "name": th.get("name") or th.get("preview") or "(untitled)",
                        "status": (th.get("status") or {}).get("type"),
                        "active_turn_id": active_turn,
                        "cwd": th.get("cwd"),
                        "turns": len(turns),
                    }
                )
            except Exception as exc:
                items.append({"thread_id": tid, "error": str(exc)})

    if args.json_output:
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return 0
    if not items:
        print("No loaded threads currently active on the shared Codex daemon.")
        return 0
    print(f"=== Loaded Threads on Shared Codex Daemon ({len(items)}) ===")
    for it in items:
        if "error" in it:
            print(f"- {it['thread_id']} | error: {it['error']}")
            continue
        name = str(it["name"]).replace("\n", " ")[:60]
        turn_tag = f" | active_turn={it['active_turn_id'][:8]}" if it.get("active_turn_id") else ""
        print(f"- {it['thread_id']} | status={it['status']}{turn_tag} | {name}")
        print(f"    cwd: {it.get('cwd')}")
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    state = load_state()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = resolve_thread_id(state, args.thread, cwd)
    url = f"codex://threads/{thread_id}"
    if sys.platform == "darwin":
        subprocess.run(["open", url], check=True)
        print(f"Opened {url} in Desktop app.")
    else:
        print(url)
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    codex_bin, _ = find_codex_bin()
    state = load_state()
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    thread_id = resolve_thread_id(state, args.thread, cwd)
    notes: list[str] = []
    client_obj, actual_backend = open_app_server_client(
        backend="daemon",
        codex_bin=codex_bin,
        cwd=cwd or Path.cwd(),
        extra_configs=[],
        jsonl_log_path=None,
        stderr_log_path=None,
        notes=notes,
    )
    with client_obj as client:
        client.initialize()
        client.request("thread/name/set", {"threadId": thread_id, "name": args.title}, timeout=15.0)
    if thread_id in state.get("threads", {}):
        state["threads"][thread_id]["title"] = args.title
        state["threads"][thread_id]["updated_at"] = now_iso()
        save_state(state)
    print(f"Renamed thread {thread_id} -> {args.title} (via {actual_backend})")
    return 0


def cmd_siblings(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    items = fetch_sibling_thread_names(cwd, limit=args.limit)
    if args.json_output:
        print(json.dumps(items, indent=2, ensure_ascii=False))
        return 0
    if not items:
        print(f"No sibling sessions found for project {cwd}.")
        return 0
    print(f"=== Sibling Sessions in Project {cwd} ({len(items)}) ===")
    for it in items:
        print(f"- {it['display_title']}  ({it['id'][:8]} | {it['updated']})")
    return 0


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
                "SELECT id, source, originator, COALESCE(NULLIF(name, ''), title) AS display_title, cwd, "
                "datetime(updated_at, 'unixepoch', 'localtime') AS updated "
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
            title = (r.get("display_title") or "(untitled)").replace("\n", " ")[:70]
            orig = f"/{r['originator']}" if r.get("originator") else ""
            lock_tag = " [LOCKED]" if is_lock_file_held(CODEX_LOCK_DIR / f"{r['id']}.lock") else ""
            print(f"- {r['id']} | {r['updated']} | [{r['source']}{orig}]{lock_tag} {title}")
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
        src = it.get("thread_source") or "?"
        bk = it.get("backend") or "?"
        active_tag = " [RUNNING]" if it.get("active_turn_id") else ""
        print(
            f"- {it['thread_id']}{lbl}{active_tag} | {it.get('updated_at')} | "
            f"{it.get('model')}/{it.get('effort')} | {bk}/{src} | turns={it.get('turn_count', 1)}"
        )
        print(f"    cwd   : {it.get('cwd')}")
        print(f"    prompt: {it.get('last_prompt_preview')}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    codex_bin, codex_ver = find_codex_bin()
    tiers, default_effort, scratch_root = load_user_config()
    scratch_ok = check_scratch_root_accessible(scratch_root)
    login_proc = subprocess.run([codex_bin, "login", "status"], capture_output=True, text=True, timeout=5)
    daemon_info = query_daemon_info(codex_bin)
    daemon_ws_ok = False
    if daemon_info and daemon_info.get("socketPath") and os.path.exists(daemon_info["socketPath"]):
        try:
            with DaemonWebSocketClient(daemon_info["socketPath"]) as c:
                c.initialize()
                daemon_ws_ok = True
        except Exception:
            daemon_ws_ok = False

    info = {
        "bridge_version": BRIDGE_VERSION,
        "default_backend": "daemon (shared local app-server -> live in `codex agents` + `steer`/`interrupt` + `source=vscode`)",
        "selected_codex_bin": codex_bin,
        "selected_codex_version": codex_ver,
        "login_status": (login_proc.stdout or login_proc.stderr).strip(),
        "daemon_running": bool(daemon_info and daemon_info.get("status") == "running"),
        "daemon_socket": daemon_info.get("socketPath") if daemon_info else None,
        "daemon_ws_handshake_ok": daemon_ws_ok,
        "bridge_home": str(BRIDGE_HOME),
        "desktop_scratch_root": str(scratch_root),
        "desktop_scratch_accessible": scratch_ok,
        "user_config_exists": USER_CONFIG_FILE.exists(),
        "state_file_exists": STATE_FILE.exists(),
        "codex_state_db_exists": CODEX_STATE_DB.exists(),
        "tiers": {
            "easy/luna": tiers.get("easy"),
            "standard/sol": tiers.get("standard"),
            "visual/terra": tiers.get("visual"),
            "astra (explicit only)": tiers.get("astra"),
        },
        "default_effort": default_effort,
    }
    if args.json_output:
        print(json.dumps(info, indent=2, ensure_ascii=False))
    else:
        for k, v in info.items():
            print(f"{k:28}: {v}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex_bridge.py",
        description="Bridge for Gemini (Antigravity) to orchestrate GPT via shared Codex app-server daemon.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def add_common_exec_flags(sp: argparse.ArgumentParser, default_tier: str | None) -> None:
        sp.add_argument("--cwd", default=None, help="Target working directory (omit on `start` for projectless ~/Documents/Codex scratch dir)")
        sp.add_argument("--backend", choices=VALID_BACKENDS, default="daemon", help="Backend: daemon (shared, default), stdio (isolated app-server), or exec")
        sp.add_argument("--tier", choices=sorted(TIER_MODELS.keys()), default=default_tier, help="Difficulty tier -> model preset")
        sp.add_argument("--model", "-m", default=None, help="Explicit Codex model slug override")
        sp.add_argument("--effort", choices=VALID_EFFORTS, default=None, help="Reasoning effort (default: max on start/review; inherited on resume/fork)")
        sp.add_argument("--prompt", default=None, help="Prompt text, or '-' to read from stdin")
        sp.add_argument("--prompt-file", default=None, help="Read prompt from UTF-8 text file")
        sp.add_argument("--label", default=None, help="Short slug label for bridge tracking")
        sp.add_argument("--title", default=None, help="Human-readable sidebar title (via thread/name/set)")
        sp.add_argument("--search", action="store_true", help="Enable live web search (web_search=\"live\")")
        sp.add_argument("--ephemeral", action="store_true", help="Do not persist session files to disk")
        sp.add_argument("--skip-git-repo-check", action="store_true", help="Force --skip-git-repo-check (exec backend)")
        sp.add_argument("-c", "--config", action="append", default=[], help="Extra codex key=value config overrides")
        sp.add_argument("--timeout", type=int, default=None, help="Optional timeout in seconds")
        sp.add_argument("--json-output", action="store_true", help="Print structured JSON instead of text summary")
        sp.add_argument("--dry-run", action="store_true", help="Print resolved invocation without executing")

    # start
    sp_start = sub.add_parser("start", help="Start a new Codex thread")
    add_common_exec_flags(sp_start, default_tier="standard")
    sp_start.add_argument("--scratch", action="store_true", help="Force projectless scratch dir under ~/Documents/Codex/YYYY-MM-DD/<slug>")
    sp_start.add_argument("--codex-name", action="store_true", help="Pass project sibling session names to Codex and let Codex name this session consistently (auto-enabled in projects when --title is omitted)")
    sp_start.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default="workspace-write", help="Sandbox mode (default: workspace-write)")
    sp_start.add_argument("--no-approve-for-me", action="store_true", help="Disable auto_review approval routing in workspace-write mode")
    sp_start.add_argument("--worktree", action="store_true", help="Run in a managed Git worktree (uses exec backend)")
    sp_start.add_argument("--add-dir", action="append", default=[], help="Additional writable directory")
    sp_start.add_argument("-i", "--image", action="append", default=[], help="Attach local image file(s)")
    sp_start.set_defaults(func=cmd_start)

    # resume
    sp_res = sub.add_parser("resume", help="Continue an existing Codex thread")
    add_common_exec_flags(sp_res, default_tier=None)
    sp_res.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or bridge label (default: latest for cwd/scratch)")
    sp_res.add_argument("--last", action="store_true", help="Resume the most recent thread")
    sp_res.add_argument("--all", action="store_true", help="Disable cwd filtering (exec backend)")
    sp_res.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default=None, help="Optional sandbox override on resume")
    sp_res.add_argument("--no-approve-for-me", action="store_true", help="Disable auto_review approval routing")
    sp_res.add_argument("-i", "--image", action="append", default=[], help="Attach local image file(s)")
    sp_res.set_defaults(func=cmd_resume)

    # fork
    sp_fork = sub.add_parser("fork", help="Fork an existing Codex thread into a new branch")
    add_common_exec_flags(sp_fork, default_tier=None)
    sp_fork.add_argument("--thread", "-t", default=None, help="Source thread UUID, prefix, or label")
    sp_fork.add_argument("--codex-name", action="store_true", help="Pass project sibling session names to Codex for consistent naming (auto-enabled in projects when --title is omitted)")
    sp_fork.add_argument("--sandbox", "-s", choices=VALID_SANDBOXES, default=None, help="Optional sandbox override")
    sp_fork.add_argument("--no-approve-for-me", action="store_true", help="Disable auto_review approval routing")
    sp_fork.add_argument("--worktree", action="store_true", help="Run forked thread in a managed Git worktree (uses exec backend)")
    sp_fork.set_defaults(func=cmd_fork)

    # review
    sp_rev = sub.add_parser("review", help="Run a non-interactive read-only Codex code review")
    add_common_exec_flags(sp_rev, default_tier="standard")
    sp_rev.set_defaults(cwd=".")
    sp_rev.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes")
    sp_rev.add_argument("--base", default=None, help="Review changes against base branch")
    sp_rev.add_argument("--commit", default=None, help="Review a specific commit SHA")
    sp_rev.set_defaults(func=cmd_review)

    # steer
    sp_st = sub.add_parser("steer", help="Inject mid-turn guidance into an actively running daemon thread (`turn/steer`)")
    sp_st.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or label (default: currently running thread)")
    sp_st.add_argument("--cwd", default=None, help="Optional workspace directory for lookup")
    sp_st.add_argument("--message", "-m", default=None, help="Steering text (or '-' for stdin)")
    sp_st.add_argument("--message-file", default=None, help="Read steering text from UTF-8 file")
    sp_st.add_argument("-i", "--image", action="append", default=[], help="Attach local image file(s)")
    sp_st.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_st.set_defaults(func=cmd_steer)

    # interrupt
    sp_int = sub.add_parser("interrupt", help="Stop an actively running turn immediately (`turn/interrupt`)")
    sp_int.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or label (default: currently running thread)")
    sp_int.add_argument("--cwd", default=None, help="Optional workspace directory for lookup")
    sp_int.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_int.set_defaults(func=cmd_interrupt)

    # active
    sp_act = sub.add_parser("active", help="List threads currently loaded / running on the shared Codex daemon")
    sp_act.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_act.set_defaults(func=cmd_active)

    # open
    sp_open = sub.add_parser("open", help="Open a thread directly in ChatGPT Desktop via codex://threads/<id>")
    sp_open.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or label (default: latest)")
    sp_open.add_argument("--cwd", default=None, help="Optional workspace directory for lookup")
    sp_open.set_defaults(func=cmd_open)

    # rename
    sp_ren = sub.add_parser("rename", help="Set/update the sidebar title of a Codex thread")
    sp_ren.add_argument("--thread", "-t", default=None, help="Thread UUID, prefix, or bridge label")
    sp_ren.add_argument("--cwd", default=None, help="Workspace directory if resolving latest thread")
    sp_ren.add_argument("--title", required=True, help="New human-readable title")
    sp_ren.set_defaults(func=cmd_rename)

    # siblings
    sp_sib = sub.add_parser("siblings", help="List recent sibling session titles in the same project to match naming style")
    sp_sib.add_argument("--cwd", required=True, help="Project directory")
    sp_sib.add_argument("--limit", type=int, default=15, help="Max sibling threads to list")
    sp_sib.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_sib.set_defaults(func=cmd_siblings)

    # threads
    sp_th = sub.add_parser("threads", help="List tracked or ChatGPT Desktop Codex threads")
    sp_th.add_argument("--cwd", default=None, help="Filter by working directory")
    sp_th.add_argument("--from-desktop", action="store_true", help="Query ~/.codex/state_5.sqlite for Desktop/CLI threads")
    sp_th.add_argument("--include-archived", action="store_true", help="Include archived desktop threads")
    sp_th.add_argument("--limit", type=int, default=15, help="Max threads to list")
    sp_th.add_argument("--json-output", action="store_true", help="Output JSON")
    sp_th.set_defaults(func=cmd_threads)

    # doctor
    sp_doc = sub.add_parser("doctor", help="Check Codex binary, auth, shared daemon WS handshake, and bridge state")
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
