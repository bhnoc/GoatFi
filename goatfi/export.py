"""Append-as-you-go session export: one CSV + one JSONL per session, flushed after every row.

PSKs are never written: rows come from APTestResult.to_flat_dict (no credentials), and any
strings passed as `redact` (e.g. the configured PSKs) are masked if they appear in a detail.
"""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from goatfi.models import APTestResult, Band, ScanResult, Security, Verdict

_REDACTED = "***"


def _columns() -> list[str]:
    dummy = APTestResult(target=ScanResult(bssid="00:00:00:00:00:00", ssid="", freq_mhz=0, channel=0,
                                           band=Band.GHZ_2_4, signal_dbm=0.0, security=Security.OPEN))
    return list(dummy.to_flat_dict().keys())


_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(v):
    """Neutralise spreadsheet formulas in attacker-influenced text (CSV only; JSONL stays raw)."""
    if isinstance(v, str) and v.startswith(_FORMULA_LEAD):
        return "'" + v
    return v


def _chown_to_invoker(path) -> None:
    """When run via sudo, hand the file back to the invoking user (best effort)."""
    try:
        if os.geteuid() == 0 and os.environ.get("SUDO_UID"):
            os.chown(path, int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID") or -1))
    except (OSError, ValueError):
        pass


def _open_private(path: Path, **kw):
    """Append-open with mode 0600 (contains MACs/IPs/SSIDs); chown to SUDO_UID when newly created."""
    new = not path.exists()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if new:
        _chown_to_invoker(path)
    return os.fdopen(fd, "a", encoding="utf-8", **kw)


class SessionExporter:
    def __init__(self, output_dir: str | os.PathLike, session_name: Optional[str] = None,
                 redact: Iterable[Optional[str]] = ()):
        self.output_dir = Path(output_dir).expanduser()
        made = not self.output_dir.exists()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if made:
            _chown_to_invoker(self.output_dir)
        base = session_name or f"goatfi-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        self.csv_path = self.output_dir / f"{base}.csv"
        self.jsonl_path = self.output_dir / f"{base}.jsonl"
        self._secrets = sorted({s for s in redact if s}, key=len, reverse=True)
        self._columns = _columns()
        new_csv = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        self._csv_f = _open_private(self.csv_path, newline="")
        self._jsonl_f = _open_private(self.jsonl_path)
        self._writer = csv.DictWriter(self._csv_f, fieldnames=self._columns, extrasaction="ignore")
        if new_csv:
            self._writer.writeheader()
            self._csv_f.flush()
        self._counts: dict[str, int] = {v.value: 0 for v in Verdict if v != Verdict.RUNNING}
        self.rows = 0

    def _scrub(self, v):
        if isinstance(v, str) and self._secrets:
            for s in self._secrets:
                v = v.replace(s, _REDACTED)
        return v

    def write(self, result: APTestResult) -> None:
        """Append one finished result to both files and flush (survives a crash / pulled battery)."""
        row = {k: self._scrub(v) for k, v in result.to_flat_dict().items()}
        self._writer.writerow({k: _csv_safe(v) for k, v in row.items()})
        self._csv_f.flush()
        self._jsonl_f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._jsonl_f.flush()
        for f in (self._csv_f, self._jsonl_f):
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        self.rows += 1
        key = result.verdict.value
        self._counts[key] = self._counts.get(key, 0) + 1

    append = write

    def summary(self) -> dict[str, int]:
        """Counts by verdict value: {'GOOD': n, 'GOOD*': n, 'BAD': n, 'SKIPPED': n}."""
        return dict(self._counts)

    def close(self) -> None:
        for f in (self._csv_f, self._jsonl_f):
            try:
                f.close()
            except OSError:
                pass

    def __enter__(self) -> "SessionExporter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
