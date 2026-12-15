"""PreToolUse hook (Bash): run tools/check_client_names.py --staged before `git commit`, also when chained, and block
a search that walks the whole working tree, client folders included (grep -r/-R/--recursive, rg --no-ignore/-u,
findstr /s); git grep and the built-in search tool skip the git-ignored folders.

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


WRAPPERS = {"timeout", "env", "nice", "xargs", "command"}     # their own options and numbers are skipped too


def _words(segment: str) -> tuple[str, list[str]]:
    """The program a segment runs (basename, lower case, wrappers skipped) and the words after it."""
    words = segment.split()
    while words and (Path(words[0]).name.lower() in WRAPPERS or words[0].startswith("-") or words[0].isdigit()
                     or "=" in words[0]):
        words = words[1:]
    return (Path(words[0]).name.lower().removesuffix(".exe"), words[1:]) if words else ("", [])


def _short(words: list[str], letters: str) -> bool:
    """A short-option cluster (-rn, -uu) that holds one of the letters."""
    return any(re.fullmatch(r"-[A-Za-z0-9]+", w) and set(w[1:]) & set(letters) for w in words)


def is_tree_search(command: str) -> bool:
    """True when any segment greps recursively, runs rg without its ignore files, or runs findstr /s."""
    for seg in SEGMENTS.split(command):
        prog, args = _words(seg.strip())
        if prog in ("grep", "egrep", "fgrep") and (_short(args, "rR") or any(
                a in ("--recursive", "--dereference-recursive") for a in args)):
            return True
        if prog == "rg" and (_short(args, "u") or any(a.startswith(("--no-ignore", "--unrestricted")) for a in args)):
            return True
        if prog == "findstr" and any(a.lower() == "/s" for a in args):
            return True
    return False


def is_commit(command: str) -> bool:
    """True when any segment of a chained command starts with `git commit` or `git -C <path> commit`."""
    return any(COMMIT.match(seg.strip()) for seg in SEGMENTS.split(command))


def main() -> int:
    command = json.loads(sys.stdin.read())["tool_input"]["command"]
    if is_tree_search(command):
        sys.stderr.write("Recursive search over the working tree reaches client folders; blocked. "
                         "Use git grep or the built-in search tool.\n")
        return 2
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
    except BaseException as exc:      # any crash must block the command, never let it through
        sys.stderr.write(f"check_names_before_commit hook crashed; command blocked: {exc!r}\n")
        code = 2
    sys.exit(code)
