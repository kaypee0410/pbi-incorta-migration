"""PreToolUse hook (Bash): run tools/check_client_names.py --staged before `git commit`, also when chained.

Exit 0 lets the call through; exit 2 blocks it (the only blocking code in Claude Code), so a checker failure and any
crash of this hook both exit 2. The command is read from the hook JSON on stdin at tool_input.command.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


SEGMENTS = re.compile(r"&&|\|\||;|\||\n")
COMMIT = re.compile(r"""git\s+(?:-C\s+(?:"[^"]*"|'[^']*'|\S+)\s+)?commit(?:\s|$)""")


def is_commit(command: str) -> bool:
    """True when any segment of a chained command starts with `git commit` or `git -C <path> commit`."""
    return any(COMMIT.match(seg.strip()) for seg in SEGMENTS.split(command))


def main() -> int:
    command = json.loads(sys.stdin.read())["tool_input"]["command"]
    if not is_commit(command):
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
