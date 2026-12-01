from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "check_repo_hygiene.py"


def _run_gate(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_repo_hygiene_passes_on_repository() -> None:
    proc = _run_gate()
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "0 violations" in proc.stdout


def test_repo_hygiene_flags_all_violation_categories_with_actionable_fixes(tmp_path: Path) -> None:
    sample = tmp_path / "dirty.txt"
    sample.write_text(
        "\n".join(
            [
                "path_leak = '" + "/" + "home" + "/alice/work'",
                "lan_ip = '" + "192." + "168.10.25'",
                "token = '" + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2'",
                "trace = '" + "orca_" + "session_id:1234'",
                "copy = 'This provides " + "seam" + "less integration for teams.'",
            ]
        ),
        encoding="utf-8",
    )

    proc = _run_gate(str(sample))
    assert proc.returncode == 1
    for expected_rule, expected_line in [
        ("local-abs-path", ":1:"),
        ("private-lan-ip", ":2:"),
        ("secret-material", ":3:"),
        ("internal-orchestration-trace", ":4:"),
        ("ai-marketing-slop", ":5:"),
    ]:
        assert expected_rule in proc.stderr
        assert expected_line in proc.stderr
    assert "Fix:" in proc.stderr


def test_repo_hygiene_permits_loopback_and_rfc5737_ips(tmp_path: Path) -> None:
    clean = tmp_path / "clean.py"
    clean.write_text(
        "\n".join(
            [
                'API_HOST = "127.0.0.1"',
                'LOCAL = "localhost"',
                'TEST_NET = "192.0.2.42"',
                'DOC_NET = "198.51.100.7"',
                'ALT_NET = "203.0.113.9"',
            ]
        ),
        encoding="utf-8",
    )

    proc = _run_gate(str(clean))
    assert proc.returncode == 0, f"stderr={proc.stderr}"
