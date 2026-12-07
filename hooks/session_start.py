#!/usr/bin/env python3
"""Claude Code / Claude Desktop SessionStart hook for Codex-Rider.

Reads rules/AGENTS.md, adapts host-assistant wording cleanly for Claude,
and emits hookSpecificOutput.additionalContext so the collaboration protocol
is active ONLY while the Codex-Rider plugin is enabled.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    plugin_root = Path(__file__).resolve().parent.parent
    rules_file = plugin_root / "rules" / "AGENTS.md"
    bridge_script = plugin_root / "skills" / "codex-bridge" / "scripts" / "codex_bridge.py"

    if not rules_file.exists():
        return 0

    text = rules_file.read_text(encoding="utf-8")
    # Adapt host-assistant labels cleanly for Claude without duplicating rules/AGENTS.md
    replacements = [
        ("You (Gemini)", "You (Claude)"),
        ("Keep with Gemini", "Keep with Claude"),
        ("Antigravity plugins/tools", "Claude plugins/tools"),
    ]
    for src, dst in replacements:
        text = text.replace(src, dst)

    text += f"\n\nBridge script path for this installation: `{bridge_script}`\n"

    payload = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
