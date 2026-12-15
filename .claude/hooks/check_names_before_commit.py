"""PreToolUse hook (Bash): run tools/check_client_names.py --staged before `git commit`.

Exit 0 lets the call through; exit 2 blocks it (the only blocking code in Claude Code), so a checker failure and any
crash of this hook both exit 2. The command is read from the hook JSON on stdin at tool_input.command.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    command = json.loads(sys.stdin.read())["tool_input"]["command"]
    # shortcut: only a command that starts with `git commit` is checked, not `cd x && git commit`; widen if agents chain
    if not command.lstrip().startswith("git commit"):
        return 0
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2])
    r = subprocess.run([sys.executable, str(root / "tools" / "check_client_names.py"), "--staged"],
                       cwd=root, capture_output=True, text=True, timeout=240)
    if r.returncode != 0:
        sys.stderr.write(f"check_client_names.py failed (exit {r.returncode}); commit blocked.\n{r.stdout}{r.stderr}")
        return 2
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except BaseException as exc:      # any crash must block the commit, never let it through
        sys.stderr.write(f"check_names_before_commit hook crashed; commit blocked: {exc!r}\n")
        code = 2
    sys.exit(code)
