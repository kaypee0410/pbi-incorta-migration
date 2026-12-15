"""Agent guardrails: .claude/settings.json denies reads of client folders, and the commit hook blocks a commit when
tools/check_client_names.py fails or the hook itself crashes (exit 2 is the only code that blocks in Claude Code)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = ROOT / ".claude" / "settings.json"
HOOK = ROOT / ".claude" / "hooks" / "check_names_before_commit.py"
CLIENT_FOLDERS = ["samples", "outputs", "decisions", "docs/private", "tests/private", "tests/corpus/_golden"]


def _run_hook(stdin: str, project_dir: Path = ROOT) -> subprocess.CompletedProcess:
    assert HOOK.is_file(), f"missing hook {HOOK}"     # else `python <missing file>` exits 2 and passes by accident
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project_dir)}
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True, env=env,
                          timeout=60)


def _bash(command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})


def test_deny_list_covers_client_folders():
    deny = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]["deny"]
    for folder in CLIENT_FOLDERS:
        assert f"Read(./{folder}/**)" in deny


def test_hook_allows_non_commit():
    assert _run_hook(_bash("ls")).returncode == 0


def test_hook_blocks_when_checker_fails(tmp_path):
    stub = tmp_path / "tools" / "check_client_names.py"
    stub.parent.mkdir()
    stub.write_text("import sys\nprint('1 hit(s)')\nsys.exit(1)\n", encoding="utf-8")
    r = _run_hook(_bash("git commit -m test"), project_dir=tmp_path)
    assert r.returncode == 2
    assert "1 hit(s)" in r.stderr


def test_hook_blocks_on_crash():
    assert _run_hook("this is not json").returncode == 2
