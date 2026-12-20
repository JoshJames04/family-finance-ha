"""Issue #131 — backup is only real when restored: the scripted
seed→snapshot→wipe→restore→equality cycle runs inside the backend CI
job via this wrapper (and standalone via `scripts/verify_restore.py`).
"""
from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import verify_restore
from scripts.verify_restore import verify_restore_cycle


def test_full_dataset_cycle(tmp_path: Path) -> None:
    report = verify_restore_cycle(tmp_path / "cycle")
    assert report["ok"] is True
    assert report["rows"] > 20  # the seed actually populated tables


@pytest.mark.parametrize("report", [
    {"ok": False, "tables": 64, "rows": 23},
    {"tables": 64, "rows": 23},
    {"ok": True, "tables": 64, "rows": 0},
    {"ok": True, "tables": True, "rows": 23},
])
def test_release_gate_rejects_failed_or_incomplete_reports(monkeypatch, report) -> None:
    root = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setitem(sys.modules, "verify_restore", verify_restore)
    monkeypatch.setattr(verify_restore, "verify_restore_cycle", lambda _: report)
    gate = runpy.run_path(str(root / "tools" / "release_gate.py"))
    assert gate["check_restore"]()[0] == gate["FAIL"]


def test_invalid_snapshot_stops_before_wipe(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(verify_restore.backup, "verify_snapshot", lambda _: False)
    with pytest.raises(RuntimeError, match="integrity_check"):
        verify_restore_cycle(tmp_path)
    assert (tmp_path / "verify.db").exists()


def test_failed_integrity_check_under_optimisation(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-O", "-c", """
from pathlib import Path
import sys
from scripts import verify_restore
verify_restore.integrity_check = lambda _: False
verify_restore.verify_restore_cycle(Path(sys.argv[1]))
""", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=90,
    )
    assert result.returncode != 0
    assert "RuntimeError: integrity_check post-restore" in result.stderr


def test_dataset_difference_fails_verification(tmp_path: Path, monkeypatch) -> None:
    results = iter([{"accounts": [(1,)]}, {"accounts": [(2,)]}])
    monkeypatch.setattr(verify_restore, "dump_all", lambda _: next(results))
    with pytest.raises(RuntimeError, match="dataset mismatch"):
        verify_restore_cycle(tmp_path)
