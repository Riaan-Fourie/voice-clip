"""Runs the shell-level cases for the `voiceclip` command, its SwiftBar item and
its installer (Jarvis #1107) as part of the pytest suite.

The cases live in `tests/voiceclip_cmd_cases.sh` for the same reason the watchdog
cases do: they need a sandboxed `$HOME`, fake app processes and a stubbed
`launchctl`, all far more natural in bash than in pytest.
"""

import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CASES = os.path.join(HERE, "voiceclip_cmd_cases.sh")


def test_scripts_parse():
    for rel in ("scripts/voiceclip", "scripts/install-control.sh",
                "scripts/swiftbar/voiceclip-closed.10s.sh"):
        subprocess.run(["bash", "-n", os.path.join(REPO, rel)], check=True)


def test_voiceclip_command_cases():
    proc = subprocess.run(["bash", CASES, REPO], capture_output=True, text=True,
                          timeout=120)
    assert proc.returncode == 0, f"voiceclip cases failed:\n{proc.stdout}\n{proc.stderr}"
    assert "failed=0" in proc.stdout, proc.stdout
