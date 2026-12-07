---
name: codex-bridge
description: >-
  Orchestrate local GPT execution via Codex CLI (`codex_bridge.py`). Use whenever
  delegating coding, refactoring, debugging, deep codebase investigation, code review,
  or continuing/inspecting ChatGPT Desktop Codex threads.
---

# Codex Bridge Runbook

Use [codex_bridge.py](./scripts/codex_bridge.py) to dispatch work to local Codex CLI, track thread IDs per workspace, and collect compact summaries without polluting git repositories or burning Antigravity context.

```bash
# Works across Claude Code / Claude Desktop and Antigravity
BRIDGE="${CLAUDE_PLUGIN_ROOT:+$CLAUDE_PLUGIN_ROOT/skills/codex-bridge/scripts/codex_bridge.py}"
[ -f "$BRIDGE" ] || BRIDGE="$HOME/.claude/skills/codex-rider/skills/codex-bridge/scripts/codex_bridge.py"
[ -f "$BRIDGE" ] || BRIDGE="$HOME/.gemini/config/plugins/codex-rider/skills/codex-bridge/scripts/codex_bridge.py"
```

## Model Tiers (All Default to Effort: `max` Unless Specified)

Pick `--tier` from **Sol / Terra / Luna** by task type. **Do NOT use `astra` unless the user explicitly asks for Astra.**

| Tier | Model | Context | Default Effort | Use For |
| :--- | :--- | :--- | :--- | :--- |
| `easy` / `luna` | `gpt-6-luna` | 272K | `max` | Small single-file edits, quick helper scripts, minor config tweaks, lightweight checks |
| `standard` / `sol` *(default)* | `gpt-6.2-sol` | 500K | `max` | Primary engine: feature work, multi-file edits, large-repo reading, complex debugging, architecture, code reviews |
| `visual` / `terra` | `gpt-6.1-terra` | 500K | `max` | Screenshot-driven UI/layout diagnosis (`-i /path/to/img.png`) & visual/multimodal tasks |
| `astra` *(explicit opt-in ONLY)* | `gpt-6.2-astra` | 272K | `max` | **ONLY** when the user explicitly requests Astra |
| `config` | *(inherit `~/.codex/config.toml`)* | — | `config` | Follow user's Codex desktop defaults untouched |

> **Sol subagent delegation**: When dispatching multi-step or complex tasks to `gpt-6.2-sol`, include in the brief:
> `Subagent Policy: You may delegate self-contained routine/exploration subtasks to gpt-6-luna subagents and visual/UI subtasks to gpt-6.1-terra subagents. Do NOT use gpt-6.2-astra.`

## Core Commands

Always pipe multi-line briefs over stdin (`<<'EOF'`) to avoid shell-escaping bugs.

### 1. Start a New Thread (`start`)

**Projectless / free-chat web research or general Q&A (omit `--cwd`!):**

Omitting `--cwd` automatically creates a projectless scratch folder under `~/Documents/Codex/YYYY-MM-DD/<slug>` (matching ChatGPT Desktop's native convention so iOS Remote Control does NOT wrap it in a folder):

```bash
python3 "$BRIDGE" start \
  --tier easy \
  --sandbox read-only \
  --search \
  --title "对标 Qwen4-35B-A3B 跑分" \
  --label "qwen4-benchmark" <<'EOF'
Goal:
...
EOF
```

**Code editing / fixing / testing in a specific repository (`workspace-write`, default):**

```bash
python3 "$BRIDGE" start \
  --cwd /path/to/repo \
  --tier standard \
  --title "简洁的中文会话标题" \
  --label "short-task-slug" <<'EOF'
Goal:
<exact outcome>

Scope & Anchors:
- Target files/modules: ...

Hard Constraints & Non-Goals:
- Do NOT modify ...
- Preserve existing ...

Verification:
- Run <exact test/build command> and confirm exit 0.

Report Back:
- Modified files, verification commands & results, and any residual risks or assumptions.
EOF
```

**Deep codebase investigation / root-cause analysis (`read-only` — guaranteed no edits):**

```bash
python3 "$BRIDGE" start \
  --cwd /path/to/repo \
  --tier standard \
  --sandbox read-only \
  --title "排查 xxx 根因" \
  --label "investigate-xyz" <<'EOF'
Goal:
Investigate why <symptom> happens and propose concrete fix options. Do NOT edit files.

Evidence Required:
- Cite exact file paths, symbol names, and line numbers.
- State what is verified vs inferred.
EOF
```

**Visual / UI inspection with screenshot (`-i`):**

```bash
python3 "$BRIDGE" start \
  --cwd /path/to/repo \
  --tier visual \
  --sandbox read-only \
  -i /abs/path/to/screenshot.png \
  --label "ui-audit" <<'EOF'
Inspect the attached screenshot against the styling/layout code and identify exact CSS/layout causes.
EOF
```

**High-risk refactor in isolated Git worktree:** add `--worktree`.

### 2. Follow Up on the Same Thread (`resume`)

Omit `--thread` to automatically resume the latest tracked thread for `--cwd`, or pass `--thread <uuid|prefix|label>`. Model and effort are inherited unless explicitly overridden (e.g., escalating to `--tier hard`).

```bash
python3 "$BRIDGE" resume \
  --cwd /path/to/repo \
  --thread <thread_id_or_label> <<'EOF'
Adjustment:
Keep the line width as implemented, but reduce paragraph spacing slightly (e.g., from 1.4em to 1.15em). Re-verify and confirm no other styles changed.
EOF
```

### 3. Explore an Alternative Branch (`fork`)

```bash
python3 "$BRIDGE" fork \
  --cwd /path/to/repo \
  --thread <source_thread_id> \
  --label "alt-approach" <<'EOF'
Try an alternative approach using ... without touching the original thread.
EOF
```

### 4. Non-Interactive Code Review (`review`)

Defaults to `--tier standard` (`gpt-6.2-sol`, `max`) and `read-only` sandbox:

```bash
python3 "$BRIDGE" review --cwd /path/to/repo --uncommitted
python3 "$BRIDGE" review --cwd /path/to/repo --base main
python3 "$BRIDGE" review --cwd /path/to/repo --commit <sha>
```

### 5. Live Mid-Turn Control & Supervision (`steer` / `interrupt` / `active` / `open`)

Because `codex_bridge.py` runs on the shared local Codex daemon by default, the user can watch or take over any active run live in `codex agents`, and Gemini can intervene mid-turn without waiting for completion:

```bash
# List threads currently loaded / running on the shared daemon
python3 "$BRIDGE" active

# Redirect an actively running turn mid-flight (non-destructive `turn/steer`)
python3 "$BRIDGE" steer --thread <thread_id_or_prefix> --message "不要修改 CSS 字号，只调段落间距"

# Stop a runaway turn immediately (`turn/interrupt`)
python3 "$BRIDGE" interrupt --thread <thread_id_or_prefix>

# Open a thread directly in ChatGPT Desktop (`codex://threads/<id>`)
python3 "$BRIDGE" open --thread <thread_id_or_prefix>
```

### 6. Inspect Tracked or ChatGPT Desktop Threads (`threads` / `rename` / `doctor`)

```bash
# Threads started through this bridge
python3 "$BRIDGE" threads --cwd /path/to/repo

# Recent threads from ChatGPT Desktop (~/.codex/state_5.sqlite) for seamless takeover
python3 "$BRIDGE" threads --from-desktop --limit 10

# Inspect sibling session titles in a project before naming a new thread
python3 "$BRIDGE" siblings --cwd /path/to/repo

# Rename an existing Codex thread in ChatGPT Desktop sidebar
python3 "$BRIDGE" rename --thread <thread_id_or_prefix> --title "新的简洁标题"

# Quick health check (selected codex binary, version, login, daemon)
python3 "$BRIDGE" doctor
```

## Execution & Safety Rules

1. **Long-running async calls**: Codex `max`/`ultra` turns frequently run 1–10+ minutes. In Antigravity, run `codex_bridge.py` with `WaitMsBeforeAsync: 10000` and `NotificationTimeoutSeconds: 300` (or `600` for large refactors) and wait for reactive wakeup — never poll in a loop. In Claude Code / Claude Desktop, run long commands in background (`run_in_background`) or with a generous timeout rather than polling rapidly.
2. **Shared daemon, live supervision, workspace & naming**: By default (`--backend daemon`), `codex_bridge.py` connects over RFC 6455 WebSocket on `AF_UNIX` to the shared local `codex app-server --managed-daemon`, which:
   - Streams threads **LIVE in `codex agents`** (terminal TUI command center) and enables real-time **`steer`** / **`interrupt`** mid-turn from Antigravity;
   - Natively persists sessions with `source = vscode` so they appear in **ChatGPT Desktop** and **iOS Remote Control**, while streaming live progress lines to stderr;
   - Automatically starts the daemon if needed and falls back to `--backend stdio` if unavailable.
   - **Omit `--cwd`** for projectless / web-research / standalone tasks so they live under `~/Documents/Codex/YYYY-MM-DD/<slug>` (showing as standalone chats on iOS instead of inside a folder); pass `--cwd /path/to/repo` only for real project/repo work.
   - **Project sibling naming**: When starting a new thread inside a project (`--cwd /path/to/repo`), check sibling session names via `codex_bridge.py siblings --cwd /path/to/repo` and match their exact naming style (e.g., `v0.16.36`, `Lab6 报告`) — or pass `--codex-name` (automatically enabled when `--cwd` is set and `--title` is omitted) so Codex inspects the project's sibling titles alongside repo context and emits `CODEX_SESSION_TITLE: ...`, which `codex_bridge.py` automatically applies via `thread/name/set`. For projectless chats, always pass a crisp `--title` (in the user's language, 4–14 chars). Add `--search` whenever the task needs live web search. Use `--backend exec` only for `--worktree` or legacy CLI fallback, and `--ephemeral` only for throwaway runs.
3. **Writer-lock guard (HARD RULE — exit code 42)**: Before resuming, `codex_bridge.py` probes `~/.codex/thread-writer-locks/<thread_id>.lock`. If another process (typically ChatGPT Desktop) holds the lock, `resume` aborts with `[THREAD_LOCKED]` (exit code `42`). **NEVER silently fall back to `start` to open a new thread!** Immediately ask the user whether to:
   - manually quit ChatGPT Desktop (`Cmd+Q`) so the original thread can be resumed cleanly, OR
   - explicitly allow opening a new thread / forking instead.
   (Also never send concurrent messages to a thread actively streaming in ChatGPT Desktop.)
4. **Full traces**: Every run archives raw JSONL events and full final output under `~/.gemini/antigravity/codex-bridge/runs/`. Only read those files if the compact stdout summary lacks a detail you need.
5. **Translate results**: After Codex finishes, inspect the summary (and optionally run a quick `git diff --stat` if unsure) and report back to the user in clear, concise human language.
